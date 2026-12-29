# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side DeepCapture against a register model of fcapz_dcb and a
fake memory read through a fake EJTAG-AXI bridge."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fcapz import cli
from fcapz import dcb
from fcapz.dcb import (
    DeepCapture,
    DeepCaptureConfig,
    DeepCaptureError,
    check_counter,
)

ST_BUSY, ST_ARMED, ST_TRIG, ST_DONE = 1, 2, 4, 8
ST_PEND, ST_FULL, ST_OVF, ST_AXIERR = 16, 32, 64, 128
ST_ABORT, ST_CFGERR, ST_REJECT = 256, 512, 1024


class FakeRecorder:
    """Register model of fcapz_dcb: settings, commands answered at once,
    and a run that the test ends with :meth:`finish`."""

    def __init__(self, sample_w=16, axi_data_w=32, burst_len=16, addr_w=32):
        self.sample_w = sample_w
        self.axi_data_w = axi_data_w
        self.burst_len = burst_len
        self.addr_w = addr_w
        self.regs = {0x18: 0, 0x1C: 0, 0x20: 0, 0x24: 0, 0x28: 0,
                     0x2C: 3, 0x30: 1}
        self.status = 0
        self.trig_idx = 0
        self.end_idx = 0
        self.run_count = 0
        self.berr = (0, 0)
        self.writes: list[tuple[int, int]] = []
        self.chains: list[int] = []
        self.armed_with: dict | None = None
        self.connected = False
        self.closed = False

    # Transport surface ------------------------------------------------
    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True

    @contextmanager
    def slot_scope(self, selection, *, chain=None):
        assert selection is None
        self.chains.append(chain)
        yield

    def read_reg(self, addr):
        if addr == 0x00:
            return (0 << 24) | (5 << 16) | 0x4443
        if addr == 0x08:
            return self.status
        if addr == 0x0C:
            return self.sample_w
        if addr == 0x10:
            return self.axi_data_w | (self.burst_len << 16) | (4 << 28)
        if addr == 0x14:
            return 512
        if addr == 0x2C:
            return self.regs[0x2C] | (15 << 16)
        if addr == 0x34:
            return self.addr_w
        if addr in (0x40, 0x44):
            return (self.trig_idx >> (0 if addr == 0x40 else 32)) & 0xFFFFFFFF
        if addr in (0x48, 0x4C):
            return (self.end_idx >> (0 if addr == 0x48 else 32)) & 0xFFFFFFFF
        if addr == 0x50:
            return self.berr[0]
        if addr == 0x54:
            return self.berr[1]
        if addr == 0x58:
            return self.run_count
        return self.regs.get(addr, 0)

    def write_reg(self, addr, value):
        self.writes.append((addr, value))
        if addr != 0x04:
            self.regs[addr] = value
            return
        sticky = self.status & ST_CFGERR
        if value & 2:                      # ABORT
            if self.status & ST_BUSY:
                self.status = (self.status & ~ST_REJECT) | ST_ABORT
                self.finish(self.end_idx, aborted=True)
            else:
                self.status |= ST_REJECT
        elif value & 1:                    # ARM
            size = self.regs[0x20] | (self.regs[0x24] << 32)
            base = self.regs[0x18] | (self.regs[0x1C] << 32)
            ok = (size and not size & (size - 1)
                  and size >= self.burst_len * self.axi_data_w // 8
                  and not base & (size - 1))
            if self.status & ST_BUSY:
                self.status |= ST_REJECT
            elif not ok:
                self.status |= ST_REJECT | ST_CFGERR
            else:
                self.status = ST_BUSY | ST_ARMED
                self.armed_with = {"base": base, "size": size}
                sticky = 0
        elif value & 4:                    # TRIGGER
            if self.status & ST_ARMED:
                self.status = (self.status & ~(ST_ARMED | ST_REJECT)) | ST_TRIG
            else:
                self.status |= ST_REJECT
        self.status |= sticky

    # Test control -------------------------------------------------------
    def finish(self, end_idx, *, trig_idx=None, flags=0, aborted=False):
        size = self.armed_with["size"] if self.armed_with else 0
        cap = size // (self.sample_w // 8) if size else 0
        st = ST_DONE | flags
        if trig_idx is not None:
            st |= ST_TRIG
            self.trig_idx = trig_idx
        if aborted:
            st |= ST_ABORT
        if cap and end_idx >= cap:
            st |= ST_FULL
        self.status = st
        self.end_idx = end_idx
        self.run_count += 1


class FakeMemory:
    """Byte memory behind a fake bridge; records every read."""

    def __init__(self, size=1 << 20, stream=True):
        self.mem = bytearray(size)
        self.has_stream = stream
        self.reads: list[tuple[str, int, int]] = []
        self.attached = False
        self.closed = False

    def attach(self):
        self.attached = True

    def close(self):
        self.closed = True

    def _words(self, addr, n):
        assert addr % 4 == 0 and n > 0
        assert addr + 4 * n <= len(self.mem), "read past the memory"
        return [int.from_bytes(self.mem[addr + 4 * i:addr + 4 * i + 4], "little")
                for i in range(n)]

    def stream_read(self, addr, n):
        self.reads.append(("stream", addr, n))
        return self._words(addr, n)

    def burst_read_range(self, addr, n):
        self.reads.append(("burst", addr, n))
        return self._words(addr, n)

    def fill_ring(self, base, size, sb, end_idx, mask):
        """Store run samples 0..end_idx-1 as the recorder would (sample k
        holds k & mask)."""
        for k in range(max(0, end_idx - size // sb), end_idx):
            off = (k * sb) % size
            self.mem[base + off:base + off + sb] = (k & mask).to_bytes(sb, "little")


def make(sample_w=16, *, mem_size=1 << 20, stream=True, **kw):
    t = FakeRecorder(sample_w=sample_w, **kw)
    m = FakeMemory(mem_size, stream=stream)
    rec = DeepCapture(t, axi=m)
    rec.connect()
    return rec, t, m


class AttachTests(unittest.TestCase):
    def test_attach_reads_geometry(self):
        rec, t, m = make()
        info = rec.probe()
        self.assertEqual(info["sample_width"], 16)
        self.assertEqual(info["burst_bytes"], 64)
        self.assertEqual(info["align_max"], 15)
        self.assertEqual(info["version_minor"], 5)
        self.assertTrue(m.attached)
        self.assertEqual(set(t.chains), {2})

    def test_wrong_core_raises_and_closes(self):
        t = FakeRecorder()
        t.read_reg = lambda addr: 0x0005494C  # an ELA's "LA"
        m = FakeMemory()
        rec = DeepCapture(t, axi=m)
        with self.assertRaisesRegex(RuntimeError, "no fcapz_dcb on chain 2"):
            rec.connect()
        self.assertTrue(m.closed)

    def test_close_goes_through_the_bridge(self):
        rec, t, m = make()
        rec.close()
        self.assertTrue(m.closed)
        self.assertFalse(t.closed)
        t2 = FakeRecorder()
        rec2 = DeepCapture(t2)
        rec2.connect()
        rec2.close()
        self.assertTrue(t2.closed)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.rec, self.t, self.m = make()

    def test_check_config_refuses_what_the_core_refuses(self):
        bad = [
            dict(base=0, size=0x3000, posttrigger=1),        # not a power of two
            dict(base=0, size=32, posttrigger=1),            # under one burst
            dict(base=0x800, size=0x1000, posttrigger=1),    # misaligned base
            dict(base=1 << 32, size=0x1000, posttrigger=1),  # outside the bus
            dict(base=0, size=0x1000, posttrigger=1 << 32),  # too many
            dict(base=0, size=0x1000, posttrigger=1, align=16),
        ]
        for kw in bad:
            with self.subTest(**kw), self.assertRaises(ValueError):
                self.rec.check_config(DeepCaptureConfig(**kw))
        self.rec.check_config(DeepCaptureConfig(base=0x1000, size=0x1000, posttrigger=5))

    def test_configure_writes_every_setting(self):
        self.rec.configure(DeepCaptureConfig(base=0x4000, size=0x4000, posttrigger=777,
                                             align=2, trigger_in=False))
        self.assertEqual(self.rec.settings(), {
            "base": 0x4000, "size": 0x4000, "posttrigger": 777, "align": 2,
            "trigger_in": 0})

    def test_align_none_keeps_the_core_value(self):
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.assertNotIn(0x2C, [a for a, _ in self.t.writes])

    def test_refused_arm_raises_with_the_reason(self):
        self.t.regs[0x20] = 0x3000  # written by another tool: refused
        with self.assertRaisesRegex(DeepCaptureError, "bad settings"):
            self.rec.arm()

    def test_arm_while_running(self):
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.rec.arm()
        with self.assertRaisesRegex(DeepCaptureError, "run is in progress"):
            self.rec.arm()
        self.rec.arm(abort_running=True)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ARMED), ST_BUSY | ST_ARMED)

    def test_trigger_needs_an_armed_run(self):
        with self.assertRaisesRegex(DeepCaptureError, "TRIGGER refused"):
            self.rec.trigger()

    def test_force_trigger_forces_an_armed_run(self):
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.rec.arm()
        self.assertTrue(self.rec.force_trigger())
        self.assertIn((0x04, 4), self.t.writes)

    def test_force_trigger_skips_a_run_that_already_triggered(self):
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.rec.arm()
        self.t.status = ST_BUSY | ST_TRIG          # trigger_in got there first
        self.assertFalse(self.rec.force_trigger())
        self.assertNotIn((0x04, 4), self.t.writes)
        self.t.finish(100, trig_idx=98)
        self.assertFalse(self.rec.force_trigger())  # the run has ended
        self.assertNotIn((0x04, 4), self.t.writes)

    def test_force_trigger_losing_the_race_inside_the_command(self):
        # trigger_in fires between the status read and the TRIGGER write:
        # the core refuses TRIGGER, and the run is still good.
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.rec.arm()
        orig = self.t.write_reg

        def trigger_in_first(addr, value):
            if addr == 0x04 and value == 4:
                self.t.status = ST_BUSY | ST_TRIG
            orig(addr, value)
        self.t.write_reg = trigger_in_first
        self.assertFalse(self.rec.force_trigger())
        self.assertTrue(self.t.status & ST_REJECT)

    def test_force_trigger_still_refuses_without_a_run(self):
        with self.assertRaisesRegex(DeepCaptureError, "TRIGGER refused"):
            self.rec.force_trigger()

    def test_capture_survives_trigger_in_winning_the_race(self):
        rec, t, m = make()
        orig = t.write_reg

        def arm_then_trigger_in(addr, value):
            orig(addr, value)
            if addr == 0x04 and value == 1:        # ARM: trigger_in fires at once
                m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                t.finish(3000, trig_idx=2989)
        t.write_reg = arm_then_trigger_in
        res = rec.capture(DeepCaptureConfig(base=0, size=0x1000, posttrigger=10),
                          force_trigger_after=0, timeout=1.0)
        self.assertEqual(res.trig_idx, 2989)
        self.assertNotIn((0x04, 4), t.writes)

    def test_cmd_pending_that_never_clears(self):
        self.t.status = ST_PEND
        orig = self.t.write_reg
        self.t.write_reg = lambda a, v: orig(a, v) if a != 4 else None
        with self.assertRaisesRegex(DeepCaptureError, "never answered"):
            self.rec._command(1, "ARM", timeout=0.05)

    def test_results_need_done(self):
        with self.assertRaisesRegex(DeepCaptureError, "no completed run"):
            self.rec.results()


class ReadbackTests(unittest.TestCase):
    def run_and_read(self, sample_w, base, size, end_idx, *, stream=True, **win):
        sb = sample_w // 8
        rec, t, m = make(sample_w, mem_size=base + size + 0x1000,
                         stream=stream, axi_data_w=max(32, sample_w))
        rec.configure(DeepCaptureConfig(base=base, size=size, posttrigger=10))
        rec.arm()
        mask = (1 << sample_w) - 1
        m.fill_ring(base, size, sb, end_idx, mask)
        trig = win.pop("trig_idx", None)
        t.finish(end_idx, trig_idx=trig)
        res = rec.read_result(**win)
        for kind, addr, n in m.reads:
            self.assertGreaterEqual(addr, base)
            self.assertLessEqual(addr + 4 * n, base + size, "read past the ring")
        return res, m, mask

    def test_every_width_wraps_and_starts_mid_word(self):
        for sample_w in (8, 16, 32, 64, 128):
            sb = sample_w // 8
            size = max(0x400, 16 * sb * 4)
            cap = size // sb
            end = 5 * cap + 3                   # oldest held sample is mid-word
            with self.subTest(sample_w=sample_w):
                res, m, mask = self.run_and_read(sample_w, 0x2000 * 4, size, end)
                self.assertEqual(res.first, end - cap)
                self.assertEqual(len(res.samples), cap)
                self.assertEqual(res.samples[0], (end - cap) & mask)
                self.assertIsNone(check_counter(res.samples, sample_w))

    def test_window_around_trigger_across_the_ring_end(self):
        size, sb = 0x1000, 2
        cap = size // sb
        end = 3 * cap + 1001
        trig = end - 11                         # posttrigger 10
        # Ring slot of the trigger is near its start: the window crosses the end.
        res, m, mask = self.run_and_read(16, 0x10000, size, end, trig_idx=trig,
                                         pre=1500, post=5)
        self.assertEqual(res.first, trig - 1500)
        self.assertEqual(len(res.samples), 1506)
        self.assertEqual(res.samples[1500], trig & mask)
        self.assertIsNone(check_counter(res.samples, 16))
        self.assertGreater(len(m.reads), 1)     # split at the ring's end

    def test_window_is_clipped_to_what_the_ring_holds(self):
        res, m, mask = self.run_and_read(16, 0, 0x1000, 3000, trig_idx=2989,
                                         pre=10_000, post=10_000)
        self.assertEqual(res.first, 3000 - 2048)
        self.assertEqual(len(res.samples), 2048)

    def test_short_run_holds_everything_from_zero(self):
        res, m, mask = self.run_and_read(16, 0, 0x1000, 100)
        self.assertEqual(res.first, 0)
        self.assertEqual(res.samples, list(range(100)))
        self.assertNotIn("ring_full", [k for k, v in res.flags.items() if v])

    def test_untriggered_pre_counts_back_from_the_end(self):
        res, m, mask = self.run_and_read(16, 0, 0x1000, 5000, pre=9, post=100)
        self.assertIsNone(res.trig_idx)
        self.assertEqual(res.samples, list(range(4990, 5000)))  # 9 before the last, and it

    def test_absolute_range(self):
        res, m, mask = self.run_and_read(8, 0, 0x400, 2000, first=1501, count=7)
        self.assertEqual(res.samples, [k & 0xFF for k in range(1501, 1508)])

    def test_burst_reads_without_streaming(self):
        res, m, mask = self.run_and_read(16, 0, 0x1000, 3000, stream=False)
        self.assertEqual({k for k, _, _ in m.reads}, {"burst"})
        self.assertIsNone(check_counter(res.samples, 16))

    def test_deep_read_is_chunked_with_progress(self):
        rec, t, m = make(16, mem_size=1 << 20)
        rec.configure(DeepCaptureConfig(base=0, size=1 << 19, posttrigger=1))
        rec.arm()
        m.fill_ring(0, 1 << 19, 2, 300_000, 0xFFFF)
        t.finish(300_000)
        seen = []
        with mock.patch.object(dcb, "READ_CHUNK_WORDS", 4096):
            res = rec.read_result(progress=lambda d, n: seen.append((d, n)))
        self.assertTrue(all(n <= 4096 for _, _, n in m.reads))
        self.assertEqual(seen[-1], (1 << 19, 1 << 19))
        self.assertIsNone(check_counter(res.samples, 16))

    def test_run_ring_survives_later_setting_writes(self):
        rec, t, m = make(16, mem_size=0x20000)
        rec.configure(DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=1))
        rec.arm()
        m.fill_ring(0x8000, 0x1000, 2, 3000, 0xFFFF)
        t.finish(3000)
        rec.configure(DeepCaptureConfig(base=0x10000, size=0x4000, posttrigger=1))
        res = rec.read_result()
        self.assertEqual(res.capacity, 2048)
        self.assertEqual(res.samples[0], 3000 - 2048)
        # A new controller (another process) falls back to the register file.
        fresh = DeepCapture(t, axi=m)
        fresh.attach()
        self.assertEqual(fresh.run_ring(), (0x10000, 0x4000))

    def test_axi_offset(self):
        rec, t, m = make(16, mem_size=0x20000)
        rec.axi_offset = 0x10000
        rec.configure(DeepCaptureConfig(base=0x0, size=0x1000, posttrigger=1))
        rec.arm()
        m.fill_ring(0x10000, 0x1000, 2, 100, 0xFFFF)
        t.finish(100)
        self.assertEqual(rec.read_result().samples, list(range(100)))

    def test_save_raw_streams_the_stored_bytes(self):
        rec, t, m = make(16, mem_size=0x10000)
        rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        rec.arm()
        m.fill_ring(0, 0x1000, 2, 5000, 0xFFFF)
        t.finish(5000)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "run.bin"
            n = rec.save_raw(p, 4000, 1000)
            data = p.read_bytes()
        self.assertEqual(n, 2000)
        self.assertEqual(dcb._unpack(data, 16), list(range(4000, 5000)))


class ResultTests(unittest.TestCase):
    def test_problems_and_exports(self):
        rec, t, m = make(16, mem_size=0x10000)
        rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        rec.arm()
        m.fill_ring(0, 0x1000, 2, 50, 0xFFFF)
        t.berr = (3, 2)
        t.finish(50, trig_idx=20, flags=ST_AXIERR | ST_OVF)
        res = rec.read_result()
        self.assertTrue(res.axi_err and res.overflow)
        self.assertEqual(res.berr_first, "SLVERR")
        self.assertEqual(len(res.problems), 2)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            side = res.write_bin(d / "r.bin")
            meta = json.loads(side.read_text())
            self.assertEqual(meta["count"], 50)
            self.assertIn("axi_err", meta["flags"])
            res.write_csv(d / "r.csv")
            rows = (d / "r.csv").read_text().splitlines()
            self.assertEqual(rows[21], "20,20,1")
            res.write_vcd(d / "r.vcd")
            vcd = (d / "r.vcd").read_text()
            self.assertIn("#20\nb10100 s\n1t", vcd)
            self.assertIn("#21\nb10101 s\n0t", vcd)
            res.write_json(d / "r.json")
            self.assertEqual(json.loads((d / "r.json").read_text())["samples"],
                             list(range(50)))


class CliTests(unittest.TestCase):
    """The dcb-* commands on the register model, through cli.main."""

    def setUp(self):
        self.t = FakeRecorder()
        self.m = FakeMemory(0x20000)
        patches = [
            mock.patch.object(cli, "_make_transport", return_value=self.t),
            mock.patch.object(cli, "EjtagAxiController", return_value=self.m),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, *argv):
        with mock.patch("sys.stdout") as out, mock.patch("sys.stderr") as err:
            rc = cli.main(["--no-broker", *argv])
        text = "".join(c.args[0] for c in out.write.call_args_list)
        etext = "".join(c.args[0] for c in err.write.call_args_list)
        return rc, text, etext

    def test_arm_then_read_in_separate_processes(self):
        rc, out, _ = self.run_cli("dcb-arm", "--base", "0x8000", "--size", "0x1000",
                                  "--posttrigger", "10")
        self.assertEqual(rc, 0, out)
        self.assertIn("armed", out)
        self.m.fill_ring(0x8000, 0x1000, 2, 9000, 0xFFFF)
        self.t.finish(9000, trig_idx=8989)
        rc, out, _ = self.run_cli("dcb-status")
        st = json.loads(out)
        self.assertIn("done", st["flags"])
        self.assertEqual(st["result"]["trig_idx"], 8989)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "w.csv"
            rc, out, err = self.run_cli("dcb-read", "--out", str(p), "--pre", "5",
                                        "--post", "3")
            self.assertEqual(rc, 0, err)
            rows = p.read_text().splitlines()[1:]
        self.assertEqual([int(r.split(",")[0]) for r in rows], list(range(8984, 8993)))
        self.assertTrue(self.m.closed)

    def test_capture_forced_bin_and_axi_error_exit(self):
        def arm_then_finish(addr, value, orig=self.t.write_reg):
            orig(addr, value)
            if addr == 4 and value == 4:     # TRIGGER: the run ends
                self.m.fill_ring(0, 0x1000, 2, 4000, 0xFFFF)
                self.t.berr = (1, 3)
                self.t.finish(4000, trig_idx=3989, flags=ST_AXIERR)
        self.t.write_reg = arm_then_finish
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.bin"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--no-trigger-in", "--force-trigger-after", "0", "--all", "--out", str(p))
            data = p.read_bytes()
            meta = json.loads((Path(d) / "c.bin.json").read_text())
        self.assertEqual(rc, 1)
        self.assertIn("AXI write error", err)
        self.assertEqual(dcb._unpack(data, 16), list(range(4000 - 2048, 4000)))
        self.assertEqual(meta["count"], 2048)
        self.assertEqual(meta["berr_first"], "DECERR")
        self.assertIn((0x30, 0), self.t.writes)

    def test_capture_when_trigger_in_beats_the_forced_trigger(self):
        def arm_then_trigger_in(addr, value, orig=self.t.write_reg):
            orig(addr, value)
            if addr == 4 and value == 1:     # ARM: trigger_in fires at once
                self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, trig_idx=2989)
        self.t.write_reg = arm_then_trigger_in
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.bin"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--force-trigger-after", "0", "--all", "--out", str(p))
            self.assertEqual(rc, 0, err)
            self.assertTrue(p.exists())
        self.assertIn("not forced", out)
        self.assertNotIn((0x04, 4), self.t.writes)

    def test_trigger_that_left_the_ring_is_an_error(self):
        self.run_cli("dcb-arm", "--base", "0", "--size", "0x1000",
                     "--posttrigger", "5000")
        self.m.fill_ring(0, 0x1000, 2, 9001, 0xFFFF)
        self.t.finish(9001, trig_idx=4000)          # 5000 after it: 2048 held
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "w.bin"
            rc, out, err = self.run_cli("dcb-read", "--out", str(p),
                                        "--pre", "10", "--post", "10")
            self.assertEqual(rc, 1)
            self.assertIn("nothing to save", err)
            self.assertIn("6953..9000", err)
            self.assertFalse(p.exists())
            # The default window reaches into the ring: saved, with a warning.
            rc, out, err = self.run_cli("dcb-read", "--out", str(p))
            self.assertEqual(rc, 0, err)
            self.assertIn("no longer in the ring", err)
            self.assertEqual(len(p.read_bytes()), 2 * (9001 - 6953))
            rc, out, err = self.run_cli("dcb-read", "--out", str(p), "--all")
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(p.read_bytes()), 4096)

    def test_read_before_done_fails(self):
        rc, out, err = self.run_cli("dcb-read", "--out", "x.bin")
        self.assertEqual(rc, 1)
        self.assertIn("no completed run", err)

    def test_bad_settings_are_refused_before_the_core(self):
        rc, out, err = self.run_cli("dcb-arm", "--base", "0x800", "--size", "0x1000",
                                    "--posttrigger", "1")
        self.assertEqual(rc, 1)
        self.assertIn("not aligned", err)
        self.assertNotIn(4, [a for a, _ in self.t.writes])

    def test_dcb_commands_refuse_the_broker(self):
        with mock.patch("sys.stderr"):
            rc = cli.main(["--broker", "dcb-probe"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
