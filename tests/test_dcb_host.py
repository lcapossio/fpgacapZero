# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side DeepCapture against a register model of fcapz_dcb and a
fake memory read through a fake EJTAG-AXI bridge."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fcapz import cli
from fcapz import dcb
from fcapz.analyzer import CaptureConfig, TriggerConfig
from fcapz.capture_profile import write_capture_profile_file
from fcapz.dcb import (
    DeepCapture,
    DeepCaptureConfig,
    DeepCaptureError,
    RunEndedError,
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
        self.features = 1
        # The launched ARM: RUN_TAG and RUN_* (set when the seam takes ARM).
        self.run = {"tag": 0, "base": 0, "size": 0, "post": 0, "align": 3, "trig": 1}
        # CTRL writes keep only the command bits [2:0]; ctrl has them whole.
        self.writes: list[tuple[int, int]] = []
        self.ctrl: list[int] = []
        self.chains: list[int] = []
        self.armed_with: dict | None = None
        self.connected = False
        self.closed = False
        self.lock_depth = 0

    # Transport surface ------------------------------------------------
    @contextmanager
    def _held(self):
        self.lock_depth += 1
        try:
            yield
        finally:
            self.lock_depth -= 1

    def transaction_lock(self):
        return self._held()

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
        if addr == 0x5C:
            return self.features
        run = self.run
        if addr == 0x60:
            return run["tag"]
        if addr in (0x64, 0x68):
            return (run["base"] >> (0 if addr == 0x64 else 32)) & 0xFFFFFFFF
        if addr in (0x6C, 0x70):
            return (run["size"] >> (0 if addr == 0x6C else 32)) & 0xFFFFFFFF
        if addr == 0x74:
            return run["post"]
        if addr == 0x78:
            return run["align"] | (run["trig"] << 8)
        return self.regs.get(addr, 0)

    def write_reg(self, addr, value):
        if addr != 0x04:
            self.writes.append((addr, value))
            self.regs[addr] = value
            return
        self.writes.append((addr, value & 7))
        self.ctrl.append(value)
        sticky = self.status & ST_CFGERR
        tag = value >> 16
        if value & 6 and value & 8 and tag != self.run["tag"]:   # IF_TAG, other run
            self.status |= ST_REJECT
        elif value & 2:                    # ABORT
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
                self.run = {"tag": tag, "base": base, "size": size,
                            "post": self.regs[0x28], "align": self.regs[0x2C] & 0xFF,
                            "trig": self.regs[0x30] & 1}
                sticky = 0
        elif value & 4:                    # TRIGGER
            if self.status & ST_ARMED:
                self.status = (self.status & ~(ST_ARMED | ST_REJECT)) | ST_TRIG
            else:
                self.status |= ST_REJECT
        self.status |= sticky

    # Test control -------------------------------------------------------
    def other_controller_arms(self, tag=0x0BAD, base=0x40000, size=0x1000):
        """Another session's run starts (its settings, its tag)."""
        self.status = ST_BUSY | ST_ARMED
        self.armed_with = {"base": base, "size": size}
        self.run = dict(self.run, tag=tag, base=base, size=size)

    def flushing(self):
        """An overflow being flushed to memory: busy, not armed, not done."""
        self.status = ST_BUSY | ST_FULL | ST_OVF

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


class FakeEla:
    """The Analyzer surface DeepCapture.arm_with_ela uses, logging every
    call into *log*, the list the recorder's CTRL writes go to as well."""

    def __init__(self, log, *, ext=True, width=16, depth=1024, on_arm=None,
                 wide=False, stages=1, transport=None):
        self.log = log
        self.ext = ext
        self.width = width
        self.depth = depth
        self.on_arm = on_arm
        self.wide = wide
        self.stages = stages
        self.transport = transport   # if given, every call checks its lock is held
        self.config = None
        self.done = False
        self.armed = False
        self.bscan_chain = 1
        self.instance = None
        self.unlocked: list[str] = []

    def _locked(self, name):
        if self.transport is not None and not self.transport.lock_depth:
            self.unlocked.append(name)

    def attach(self):
        self.log.append("ela attach")

    def probe(self):
        self._locked("probe")
        return {"sample_width": self.width, "depth": self.depth,
                "has_ext_trigger": self.ext, "has_wide_trigger": self.wide,
                "trig_stages": self.stages}

    def configure(self, cfg):
        self._locked("configure")
        self.log.append("ela configure")
        self.config = cfg

    def force_idle(self):
        self._locked("force_idle")
        self.log.append("ela force_idle")

    def arm(self):
        self._locked("arm")
        self.log.append("ela arm")
        if self.on_arm is not None:
            self.on_arm()
        self.armed = True

    def status(self):
        return {"armed": self.armed and not self.done, "done": self.done}

    def wait_done(self, timeout=10.0):
        return self.done

    def capture(self, timeout=10.0):
        return mock.Mock(samples=[0x1234] * 3)

    def write_json(self, result, out):
        Path(out).write_text(json.dumps({"samples": result.samples}))

    def close(self, **kw):
        self.log.append("ela close")


def log_ctrl(t, log):
    """Log the recorder's CTRL commands into *log*."""
    orig = t.write_reg
    names = {1: "dcb ARM", 2: "dcb ABORT", 4: "dcb TRIGGER"}

    def write(addr, value):
        if addr == 0x04:
            log.append(names.get(value & 7, f"dcb CTRL {value}"))
        orig(addr, value)
    t.write_reg = write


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
            if addr == 0x04 and value & 7 == 4:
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
            if addr == 0x04 and value & 7 == 1:        # ARM: trigger_in fires at once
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
        # A new controller (another process) reads the run's own ring too
        # (RUN_BASE / RUN_SIZE), not the register file's.
        fresh = DeepCapture(t, axi=m)
        fresh.attach()
        self.assertEqual(fresh.run_ring(), (0x8000, 0x1000))
        self.assertEqual(fresh.read_result().samples[0], 3000 - 2048)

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


class PairedTests(unittest.TestCase):
    """DeepCapture.arm_with_ela / capture_with_ela on the register model."""

    def setUp(self):
        self.rec, self.t, self.m = make()
        self.log: list[str] = []
        log_ctrl(self.t, self.log)
        self.cfg = DeepCaptureConfig(base=0, size=0x1000, posttrigger=10)
        self.ecfg = CaptureConfig(pretrigger=0, posttrigger=0, sample_width=16, depth=1024,
                                  trigger=TriggerConfig("value_match", 0x1234, 0xFFFF))

    def ela_triggers(self, end=3000, trig=2989):
        def fire():
            self.m.fill_ring(0, 0x1000, 2, end, 0xFFFF)
            self.t.finish(end, trig_idx=trig)
        return fire

    def test_the_ela_is_idled_before_and_armed_after_the_recorder(self):
        ela = FakeEla(self.log)
        self.rec.arm_with_ela(self.cfg, ela, self.ecfg)
        self.assertEqual(self.log, ["ela configure", "ela force_idle", "dcb ARM", "ela arm"])
        self.assertIs(ela.config, self.ecfg)
        self.t.finish(100, trig_idx=89)
        res = self.rec.results()
        self.assertEqual(res.run["align"], 3)
        self.assertEqual(res.run["trigger_in"], 1)
        self.assertEqual(res.run["tag"], self.rec.run_tag)
        self.assertEqual(res.armed_with["ela"]["config"]["trigger_value"], 0x1234)
        self.assertEqual(res.armed_with["ela"]["chain"], 1)

    def test_refusals_arm_nothing(self):
        cases = [
            (FakeEla(self.log, ext=False), self.cfg, self.ecfg, "no trigger_out"),
            (FakeEla(self.log), DeepCaptureConfig(base=0, size=0x1000, posttrigger=10,
                                                  trigger_in=False),
             self.ecfg, "trigger_in"),
            (FakeEla(self.log), self.cfg,
             CaptureConfig(pretrigger=0, posttrigger=0, sample_width=16, depth=1024,
                           trigger=TriggerConfig("value_match", 1, 1), startup_arm=True),
             "startup_arm"),
        ]
        for ela, cfg, ecfg, why in cases:
            with self.subTest(why), self.assertRaisesRegex(DeepCaptureError, why):
                self.rec.arm_with_ela(cfg, ela, ecfg)
        self.assertEqual(self.log, [])
        with self.assertRaisesRegex(ValueError, "not aligned"):
            self.rec.arm_with_ela(DeepCaptureConfig(base=0x800, size=0x1000, posttrigger=1),
                                  FakeEla(self.log), self.ecfg)
        self.assertEqual(self.log, [])

    def test_wait_full_arms_the_ela_once_the_ring_has_filled(self):
        reads = {"n": 0}
        orig = self.t.read_reg

        def read(addr):
            if addr == 0x08 and self.t.status & ST_BUSY and not self.t.status & ST_FULL:
                reads["n"] += 1
                if reads["n"] == 3:
                    self.t.status |= ST_FULL
                    self.log.append("ring full")
            return orig(addr)
        self.t.read_reg = read
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg, wait_full=True)
        self.assertEqual(self.log, ["ela configure", "ela force_idle", "dcb ARM",
                                    "ring full", "ela arm"])

    def test_wait_full_that_never_fills_leaves_the_ela_unarmed(self):
        with self.assertRaisesRegex(TimeoutError, "ELA is not armed"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg,
                                  wait_full=True, timeout=0.05)
        self.assertNotIn("ela arm", self.log)

    def test_capture_with_ela(self):
        ela = FakeEla(self.log, on_arm=self.ela_triggers())
        ela.done = True
        res, eres = self.rec.capture_with_ela(self.cfg, ela, self.ecfg, read_ela=True,
                                              pre=5, post=3)
        self.assertEqual(res.trig_idx, 2989)
        self.assertEqual(res.samples, list(range(2984, 2993)))
        self.assertEqual(eres.samples, [0x1234] * 3)
        self.assertEqual(res.armed_with["ela"]["config"]["trigger_mask"], 0xFFFF)
        self.assertNotIn("ela close", self.log)

    def test_capture_with_ela_that_never_triggers(self):
        with self.assertRaisesRegex(TimeoutError, "still going and the ELA is armed"):
            self.rec.capture_with_ela(self.cfg, FakeEla(self.log), self.ecfg, timeout=0.05)
        # The forced trigger is the fallback; the ELA's capture is then not read.
        orig = self.t.write_reg

        def trigger_ends_the_run(addr, value):
            orig(addr, value)
            if addr == 0x04 and value & 7 == 4:
                self.ela_triggers()()
        self.t.write_reg = trigger_ends_the_run
        res, eres = self.rec.capture_with_ela(
            self.cfg, FakeEla(self.log), self.ecfg, abort_running=True,
            force_trigger_after=0, read_ela=True, ela_timeout=0.01, timeout=0.05)
        self.assertIsNone(eres)
        self.assertIn("dcb TRIGGER", self.log)
        self.assertTrue(res.flags["triggered"])

    # ---- review fixes ---------------------------------------------------
    def busy(self):
        """Another run in progress, armed with other settings."""
        self.t.status = ST_BUSY | ST_ARMED
        self.t.armed_with = {"base": 0x8000, "size": 0x1000}
        self.t.writes.clear()

    def test_a_run_in_progress_is_refused_before_anything_changes(self):
        self.busy()
        ela = FakeEla(self.log)
        with self.assertRaisesRegex(DeepCaptureError, "in progress"):
            self.rec.arm_with_ela(self.cfg, ela, self.ecfg)
        self.assertEqual(self.log, [])
        self.assertEqual(self.t.writes, [])     # no setting written
        with self.assertRaisesRegex(DeepCaptureError, "in progress"):
            self.rec.start(self.cfg)
        self.assertEqual(self.t.writes, [])

    def test_abort_running_aborts_once_the_ela_takes_its_config(self):
        self.busy()
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg, abort_running=True)
        self.assertEqual(self.log, ["ela configure", "dcb ABORT", "ela force_idle",
                                    "dcb ARM", "ela arm"])

    def test_the_whole_sequence_holds_the_transport_lock(self):
        reads = {"n": 0}
        orig = self.t.read_reg

        def read(addr):
            if addr == 0x08 and self.t.status & ST_BUSY:
                reads["n"] += 1
                if reads["n"] == 3:
                    self.t.status |= ST_FULL
                if self.t.lock_depth == 0:
                    reads["unlocked"] = True
            return orig(addr)
        self.t.read_reg = read
        ela = FakeEla(self.log, transport=self.t)
        self.rec.arm_with_ela(self.cfg, ela, self.ecfg, wait_full=True)
        self.assertEqual(ela.unlocked, [])
        self.assertNotIn("unlocked", reads)     # nor the ring-full wait
        self.assertEqual(self.t.lock_depth, 0)

    def test_metadata_is_built_before_anything_is_armed(self):
        with mock.patch("fcapz.capture_profile.capture_profile_from_config",
                        side_effect=ValueError("bad probe spec")):
            with self.assertRaisesRegex(ValueError, "bad probe spec"):
                self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.assertEqual(self.log, [])

    def test_a_failed_ela_arm_aborts_the_recorder_run(self):
        def fail():
            raise RuntimeError("the ELA's core manager changed")
        with self.assertRaisesRegex(DeepCaptureError,
                                    "core manager changed.*run was aborted") as cm:
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=fail), self.ecfg)
        self.assertIsInstance(cm.exception.__cause__, RuntimeError)
        self.assertEqual(self.log[-2:], ["ela arm", "dcb ABORT"])
        res = self.rec.results()                # the aborted run
        self.assertNotIn("ela", res.armed_with)

    def test_a_failed_abort_says_the_run_may_still_be_going(self):
        def fail():
            raise RuntimeError("link lost")
        orig = self.t.write_reg

        def no_abort(addr, value):
            if addr == 0x04 and value & 7 == 2:
                raise OSError("cable unplugged")
            orig(addr, value)
        self.t.write_reg = no_abort
        with self.assertRaisesRegex(DeepCaptureError, "may still be going"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=fail), self.ecfg)

    def test_a_link_timeout_in_the_ela_arm_is_not_reported_as_a_ring_fill(self):
        def fail():
            raise TimeoutError("JTAG read timed out")
        with self.assertRaisesRegex(DeepCaptureError,
                                    "arming the ELA failed.*JTAG read timed out") as cm:
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=fail), self.ecfg)
        self.assertNotIn("ELA is not armed", str(cm.exception))
        self.assertEqual(self.log[-1], "dcb ABORT")

    def test_ctrl_c_before_the_ela_arm_aborts_the_run(self):
        def interrupt():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=interrupt),
                                  self.ecfg)
        self.assertEqual(self.log[-1], "dcb ABORT")

    def test_wait_full_timeout_aborts_the_run(self):
        with self.assertRaisesRegex(TimeoutError, "ELA is not armed.*run was aborted"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg,
                                  wait_full=True, timeout=0.05)
        self.assertEqual(self.log[-1], "dcb ABORT")
        self.assertFalse(self.t.status & ST_BUSY)

    def test_a_run_that_ends_before_the_ela_arm_is_kept(self):
        for wait_full in (True, False):
            with self.subTest(wait_full=wait_full):
                self.log.clear()
                orig = self.t.write_reg

                def overflow_at_arm(addr, value):
                    orig(addr, value)
                    if addr == 0x04 and value & 7 == 1:   # overflows before filling
                        self.t.finish(100, flags=ST_OVF)
                self.t.write_reg = overflow_at_arm
                with self.assertRaisesRegex(RunEndedError, "overflow"):
                    self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg,
                                          wait_full=wait_full)
                self.t.write_reg = orig
                self.assertNotIn("ela arm", self.log)
                self.assertNotIn("dcb ABORT", self.log)
                self.assertTrue(self.rec.results().overflow)

    def test_a_later_run_by_another_controller_is_not_read_as_ours(self):
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.m.fill_ring(0, 0x1000, 2, 100, 0xFFFF)
        self.t.finish(100, trig_idx=89)
        self.assertIn("ela", self.rec.results().armed_with)
        # Another controller runs the recorder on another ring.
        other = DeepCapture(self.t, axi=self.m)
        other.connect()
        other.start(DeepCaptureConfig(base=0x4000, size=0x1000, posttrigger=10))
        for k in range(2048):
            self.m.mem[0x4000 + 2 * k:0x4000 + 2 * k + 2] = (0x8000 + k).to_bytes(2, "little")
        self.t.finish(2048, trig_idx=2000)
        res = self.rec.read_result(pre=1, post=1)
        self.assertEqual(res.armed_with, {})
        self.assertEqual(self.rec.run_ring(), (0x4000, 0x1000))
        self.assertEqual(res.samples, [0x8000 + 1999, 0x8000 + 2000, 0x8000 + 2001])

    def test_reconnect_forgets_the_run(self):
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.rec.connect()
        self.t.finish(100, trig_idx=89)
        self.assertEqual(self.rec.results().armed_with, {})

    def test_results_do_not_share_the_cached_settings(self):
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.t.finish(100, trig_idx=89)
        first = self.rec.results()
        first.armed_with["ela"]["config"]["trigger_value"] = 99
        self.assertEqual(self.rec.results().armed_with["ela"]["config"]["trigger_value"],
                         0x1234)

    def test_bad_waits_are_refused_before_arming(self):
        for kw in ({"force_trigger_after": 10.0, "timeout": 10.0},
                   {"force_trigger_after": -1.0},
                   {"force_trigger_after": float("nan")},
                   {"timeout": float("inf")},
                   {"ela_timeout": -1.0}):
            with self.subTest(kw), self.assertRaises(ValueError):
                self.rec.capture_with_ela(self.cfg, FakeEla(self.log), self.ecfg, **kw)
        self.assertEqual(self.log, [])
        self.assertNotIn((0x04, 1), self.t.writes)

    def test_a_run_that_ends_early_skips_the_force_delay(self):
        ela = FakeEla(self.log, on_arm=self.ela_triggers())
        t0 = time.monotonic()
        res, _ = self.rec.capture_with_ela(self.cfg, ela, self.ecfg,
                                           force_trigger_after=5.0, timeout=10.0,
                                           pre=1, post=1)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertNotIn("dcb TRIGGER", self.log)
        self.assertEqual(res.trig_idx, 2989)

    def test_the_ela_wait_comes_before_the_slow_read(self):
        ela = FakeEla(self.log, on_arm=self.ela_triggers())
        ela.done = True
        seen = []
        orig = ela.wait_done

        def wait_done(timeout=10.0):
            seen.append(len(self.m.reads))
            return orig(timeout)
        ela.wait_done = wait_done
        self.rec.capture_with_ela(self.cfg, ela, self.ecfg, read_ela=True, pre=1, post=1)
        self.assertEqual(seen, [0])

    def test_timeout_message_reports_the_ela_state(self):
        ela = FakeEla(self.log)
        ela.done = True       # finished its capture; the recorder's run goes on
        with self.assertRaisesRegex(TimeoutError, "ELA has finished its capture"):
            self.rec.capture_with_ela(self.cfg, ela, self.ecfg, timeout=0.05)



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
            if addr == 4 and value & 7 == 4:     # TRIGGER: the run ends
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
        polls = []
        orig_r = self.t.read_reg

        def arm_then_trigger_in(addr, value, orig=self.t.write_reg):
            orig(addr, value)
            if addr == 4 and value & 7 == 1:     # ARM: trigger_in fires at once
                self.t.status = ST_BUSY | ST_TRIG
                polls.append(0)

        def read(addr):
            if addr == 0x08 and polls:
                polls[0] += 1
                if polls[0] == 5:            # the post-trigger ends a little later
                    self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                    self.t.finish(3000, trig_idx=2989)
            return orig_r(addr)
        self.t.write_reg = arm_then_trigger_in
        self.t.read_reg = read
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.bin"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--force-trigger-after", "0", "--all", "--out", str(p))
            self.assertEqual(rc, 0, err)
            self.assertTrue(p.exists())
        self.assertIn("the run had already triggered: not forced", out)
        self.assertNotIn((0x04, 4), self.t.writes)

    def test_forced_trigger_after_the_run_ended(self):
        # The run ends (here at the arm) before the force is due: no force,
        # and no claim that trigger_in fired.
        def arm_then_end(addr, value, orig=self.t.write_reg):
            orig(addr, value)
            if addr == 4 and value & 7 == 1:
                self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, trig_idx=2989)
        self.t.write_reg = arm_then_end
        with tempfile.TemporaryDirectory() as d:
            t0 = time.monotonic()
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--force-trigger-after", "5", "--all", "--out", str(Path(d) / "c.bin"))
            took = time.monotonic() - t0
        self.assertEqual(rc, 0, err)
        self.assertLess(took, 2.0)      # the 5 s force delay is not slept
        self.assertNotIn("not forced", out)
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

    def paired_cli(self, on_arm=True, done=True):
        log: list[str] = []
        log_ctrl(self.t, log)

        def fire():
            self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
            self.t.finish(3000, trig_idx=2989)
        ela = FakeEla(log, on_arm=fire if on_arm else None)
        ela.done = done
        made = []

        def factory(transport, chain=1, instance=None):
            self.assertIs(transport, self.t)
            made.append((chain, instance))
            return ela
        p = mock.patch.object(cli, "Analyzer", side_effect=factory)
        p.start()
        self.addCleanup(p.stop)
        return ela, log, made

    def test_capture_with_an_ela_trigger_value(self):
        ela, log, made = self.paired_cli()
        with tempfile.TemporaryDirectory() as d:
            p, ep = Path(d) / "c.bin", Path(d) / "e.json"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-trigger-value", "0x1234", "--ela-chain", "3",
                "--pre", "5", "--post", "3", "--out", str(p), "--ela-out", str(ep))
            self.assertEqual(rc, 0, err)
            meta = json.loads((Path(d) / "c.bin.json").read_text())
            self.assertEqual(json.loads(ep.read_text())["samples"], [0x1234] * 3)
            self.assertEqual(dcb._unpack(p.read_bytes(), 16), list(range(2984, 2993)))
        self.assertEqual(made, [(3, None)])
        self.assertEqual(log, ["ela attach", "ela configure", "ela force_idle",
                               "dcb ARM", "ela arm"])
        trig = ela.config.trigger
        self.assertEqual((trig.mode, trig.value, trig.mask), ("value_match", 0x1234, 0xFFFF))
        self.assertEqual((ela.config.pretrigger, ela.config.posttrigger), (0, 0))
        self.assertIn("ALIGN 3", out)
        self.assertIn("ELA on chain 3 armed after it: value_match 0x1234/0xFFFF", out)
        self.assertEqual(meta["armed_with"]["ela"]["config"]["trigger_value"], 0x1234)

    def test_ela_profile_with_an_override(self):
        ela, log, _ = self.paired_cli()
        with tempfile.TemporaryDirectory() as d:
            prof = Path(d) / "trig.json"
            write_capture_profile_file(prof, {"trigger_mode": "edge_detect",
                                              "trigger_value": 0x10, "trigger_mask": 0xF0,
                                              "pretrigger": 4, "posttrigger": 6})
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-profile", str(prof), "--ela-trigger-mask", "0xFF",
                "--out", str(Path(d) / "c.bin"))
        self.assertEqual(rc, 0, err)
        trig = ela.config.trigger
        self.assertEqual((trig.mode, trig.value, trig.mask), ("edge_detect", 0x10, 0xFF))
        self.assertEqual((ela.config.pretrigger, ela.config.posttrigger), (4, 6))

    def test_dcb_arm_with_an_ela_then_read(self):
        ela, log, _ = self.paired_cli(on_arm=False)
        rc, out, err = self.run_cli("dcb-arm", "--base", "0", "--size", "0x1000",
                                    "--posttrigger", "10", "--ela-trigger-value", "7")
        self.assertEqual(rc, 0, err)
        self.assertEqual(log[-2:], ["dcb ARM", "ela arm"])
        self.assertNotIn("ela close", log)

    def test_paired_run_that_never_ends(self):
        self.paired_cli(on_arm=False, done=False)
        rc, out, err = self.run_cli(
            "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
            "--ela-trigger-value", "7", "--timeout", "0.05", "--out", "x.bin")
        self.assertEqual(rc, 1)
        self.assertIn("still going and the ELA is armed", err)

    def test_ela_out_when_the_ela_did_not_finish(self):
        self.paired_cli(done=False)
        with tempfile.TemporaryDirectory() as d:
            ep = Path(d) / "e.json"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-trigger-value", "7", "--out", str(Path(d) / "c.bin"),
                "--ela-out", str(ep))
            self.assertFalse(ep.exists())
        self.assertEqual(rc, 1)
        self.assertIn("did not complete", err)

    def test_ela_options_that_do_not_go_together(self):
        cases = [
            (["--ela-trigger-value", "1", "--no-trigger-in"], "needs trigger_in"),
            (["--wait-full"], "need --ela-profile or --ela-trigger-value"),
            (["--ela-trigger-mask", "0xF"], "need --ela-profile or --ela-trigger-value"),
        ]
        for extra, why in cases:
            with self.subTest(extra):
                rc, out, err = self.run_cli("dcb-capture", "--base", "0", "--size",
                                            "0x1000", "--posttrigger", "10",
                                            "--out", "x.bin", *extra)
                self.assertEqual(rc, 2)
                self.assertIn(why, err)
        self.assertEqual(self.t.writes, [])

    def test_dcb_commands_refuse_the_broker(self):
        with mock.patch("sys.stderr"):
            rc = cli.main(["--broker", "dcb-probe"])
        self.assertEqual(rc, 2)



class PairedCliReviewTests(unittest.TestCase):
    """dcb-arm / dcb-capture with an ELA: option checks and failure paths."""

    setUp = CliTests.setUp
    run_cli = CliTests.run_cli
    paired_cli = CliTests.paired_cli

    def ela_cli(self, **kw):
        ela, log, _ = self.paired_cli(on_arm=False)
        for k, v in kw.items():
            setattr(ela, k, v)
        return ela, log

    def assert_untouched(self, log):
        self.assertEqual([e for e in log if e != "ela attach"], [])
        self.assertNotIn((0x04, 1), self.t.writes)

    def test_wide_trigger_default_mask_covers_every_bit(self):
        ela, log = self.ela_cli(width=64, wide=True, stages=1)
        rc, out, err = self.run_cli(
            "dcb-arm", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
            "--ela-trigger-value", "0x100000007")
        self.assertEqual(rc, 0, err)
        self.assertEqual(ela.config.trigger.mask, (1 << 64) - 1)
        self.assertEqual(ela.config.trigger.value, 0x100000007)

    def test_wide_default_mask_reaches_the_real_analyzer(self):
        # The real Analyzer on the host-stack register model: the default mask
        # must program the upper mask word, not only the low 32 bits.
        import argparse

        from fcapz import analyzer as an
        from fcapz.analyzer import Analyzer
        from test_host_stack import FakeTransport

        t = FakeTransport()
        t.regs[0x000C] = 64                  # SAMPLE_W
        t.regs[0x003C] = 0x0001_0161         # FEATURES: TRIG_STAGES=1, HAS_EXT
        t.regs[0x00E0] = 0x3_01FF | (1 << 18)  # COMPARE_CAPS with WIDE_TRIG
        ela = Analyzer(t)
        ela.connect()
        args = argparse.Namespace(ela_trigger_value=0x1_0000_0007, ela_trigger_mask=None,
                                  ela_trigger_mode=None, ela_profile=None)
        cfg = cli._dcb_ela_config(args, ela.probe(), None)
        writes = []
        orig = t.write_reg

        def spy(addr, value):
            writes.append((addr, value))
            orig(addr, value)
        t.write_reg = spy
        ela.configure(cfg)
        pairs = list(zip(writes, writes[1:]))
        self.assertIn(((an._ADDR_WIDE_SEL, (1 << 4) | 1), (an._ADDR_WIDE_DATA, 0xFFFF_FFFF)),
                      pairs)
        self.assertIn(((an._ADDR_WIDE_SEL, (1 << 4) | 0), (an._ADDR_WIDE_DATA, 1)), pairs)

    def test_a_value_wider_than_the_compare_is_refused(self):
        for kw in ({"width": 64, "wide": False}, {"width": 64, "wide": True, "stages": 4}):
            with self.subTest(kw):
                self.t.writes.clear()
                ela, log = self.ela_cli(**kw)
                rc, out, err = self.run_cli(
                    "dcb-arm", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                    "--ela-trigger-value", "0x100000007")
                self.assertEqual(rc, 2)
                self.assertIn("wider than the 32 bits", err)
                self.assert_untouched(log)

    def test_trigger_overrides_with_a_sequence_profile_are_refused(self):
        ela, log = self.ela_cli()
        with tempfile.TemporaryDirectory() as d:
            prof = Path(d) / "seq.json"
            write_capture_profile_file(prof, {"trigger_sequence": [
                {"value_a": 7, "mask_a": 0xFFFF, "is_final": True}]})
            rc, out, err = self.run_cli(
                "dcb-arm", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-profile", str(prof), "--ela-trigger-value", "42")
        self.assertEqual(rc, 2)
        self.assertIn("trigger sequence", err)
        self.assertFalse(self.t.connected)
        self.assert_untouched(log)

    def test_ela_out_cannot_overwrite_the_capture(self):
        ela, log = self.ela_cli()
        with tempfile.TemporaryDirectory() as d:
            for out, ela_out, what in (("x.json", "x.json", "is --out"),
                                       ("x.bin", "x.bin.json", "metadata file")):
                with self.subTest(out=out):
                    rc, _, err = self.run_cli(
                        "dcb-capture", "--base", "0", "--size", "0x1000",
                        "--posttrigger", "10", "--ela-trigger-value", "7",
                        "--out", str(Path(d) / out), "--ela-out", str(Path(d) / ela_out))
                    self.assertEqual(rc, 2)
                    self.assertIn(what, err)
        self.assertFalse(self.t.connected)
        self.assert_untouched(log)

    def test_force_delay_must_be_shorter_than_the_timeout(self):
        rc, _, err = self.run_cli(
            "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
            "--force-trigger-after", "30", "--out", "x.bin")
        self.assertEqual(rc, 2)
        self.assertIn("shorter than --timeout", err)
        self.assertFalse(self.t.connected)
        for bad in ("-1", "nan", "inf"):
            with self.subTest(bad), self.assertRaises(SystemExit):
                self.run_cli("dcb-capture", "--base", "0", "--size", "0x1000",
                             "--force-trigger-after", bad, "--out", "x.bin")

    def test_dcb_arm_wait_full_takes_a_timeout_and_aborts_on_it(self):
        ela, log = self.ela_cli()
        t0 = time.monotonic()
        rc, out, err = self.run_cli(
            "dcb-arm", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
            "--ela-trigger-value", "7", "--wait-full", "--timeout", "0.05")
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertEqual(rc, 1)
        self.assertIn("ring did not fill in 0.05 s", err)
        self.assertIn("run was aborted", err)
        self.assertEqual(log[-1], "dcb ABORT")

    def test_overflow_during_wait_full_is_an_error_not_success(self):
        ela, log = self.ela_cli()
        orig = self.t.write_reg

        def overflow_at_arm(addr, value):
            orig(addr, value)
            if addr == 0x04 and value & 7 == 1:
                self.t.finish(100, flags=ST_OVF)
        self.t.write_reg = overflow_at_arm
        rc, out, err = self.run_cli(
            "dcb-arm", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
            "--ela-trigger-value", "7", "--wait-full")
        self.assertEqual(rc, 1)
        self.assertIn("overflow", err)
        self.assertIn("dcb-read saves it", err)
        self.assertNotIn("ela arm", log)

    def test_unpaired_arm_refuses_a_run_in_progress_untouched(self):
        self.t.status = ST_BUSY | ST_ARMED
        rc, out, err = self.run_cli(
            "dcb-arm", "--base", "0x4000", "--size", "0x1000", "--posttrigger", "10")
        self.assertEqual(rc, 1)
        self.assertIn("in progress", err)
        self.assertEqual([w for w in self.t.writes if w[0] != 0x04], [])


class RunTagTests(unittest.TestCase):
    """Round 2: run tags keep each session to its own run (H1-H5, M1-M4, L1)."""

    setUp = PairedTests.setUp
    ela_triggers = PairedTests.ela_triggers

    def interrupt_after_arm(self, exc):
        """The first STATUS read after an accepted ARM raises *exc*."""
        orig_w, orig_r = self.t.write_reg, self.t.read_reg
        state = {"armed": False}

        def write(addr, value):
            orig_w(addr, value)
            if addr == 0x04 and value & 7 == 1:
                state["armed"] = True

        def read(addr):
            if addr == 0x08 and state["armed"]:
                state["armed"] = False
                raise exc
            return orig_r(addr)
        self.t.write_reg, self.t.read_reg = write, read

    def test_an_image_without_run_tags_is_refused(self):
        t = FakeRecorder()
        t.features = 0
        with self.assertRaisesRegex(RuntimeError, "no run tags"):
            DeepCapture(t).attach()

    def test_arm_tags_the_run_and_commands_carry_the_tag(self):
        self.rec.start(self.cfg)
        tag = self.rec.run_tag
        self.assertTrue(0 < tag <= 0xFFFF)
        self.assertEqual(self.t.ctrl[-1], 1 | tag << 16)
        self.assertTrue(self.rec.force_trigger())
        self.assertEqual(self.t.ctrl[-1], 4 | 8 | tag << 16)
        self.rec.abort()
        self.assertEqual(self.t.ctrl[-1], 2 | 8 | tag << 16)

    def test_cleanup_never_aborts_another_controllers_run(self):
        # H1: our run overflows while the ELA is armed, another controller
        # starts a run, then our ELA arm fails.
        def fail():
            self.t.finish(50, flags=ST_OVF)
            self.t.other_controller_arms()
            raise OSError("link lost")
        with self.assertRaisesRegex(DeepCaptureError, "nothing was aborted"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=fail), self.ecfg)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)
        self.assertNotIn("dcb ABORT", self.log)

    def test_an_abort_refused_for_another_run_says_so(self):
        # The other run starts between the ownership look and the ABORT.
        def fail():
            raise OSError("link lost")
        orig = self.t.write_reg

        def write(addr, value):
            if addr == 0x04 and value & 7 == 2:
                self.t.other_controller_arms()
            orig(addr, value)
        ela = FakeEla(self.log, on_arm=fail)
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "left alone"):
            self.rec.arm_with_ela(self.cfg, ela, self.ecfg)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)

    def test_a_lost_arm_answer_aborts_the_run(self):
        # H2: ARM was taken, but reading its answer failed.
        for exc, kind in ((TimeoutError("link"), DeepCaptureError),
                          (KeyboardInterrupt(), KeyboardInterrupt)):
            with self.subTest(kind=kind.__name__):
                self.rec, self.t, self.m = make()
                self.log.clear()
                log_ctrl(self.t, self.log)
                self.interrupt_after_arm(exc)
                ela = FakeEla(self.log)
                with self.assertRaises(kind):
                    self.rec.arm_with_ela(self.cfg, ela, self.ecfg)
                self.assertFalse(ela.armed)
                self.assertEqual(self.log[-1], "dcb ABORT")
                self.assertTrue(self.t.status & ST_ABORT)

    def test_start_holds_the_lock_and_settles_a_pending_command(self):
        # H3: another controller's ARM still in flight (busy=0) lands.
        reads = {"n": 0}
        orig_r, orig_w = self.t.read_reg, self.t.write_reg

        def read(addr):
            if addr == 0x08 and reads["n"] < 3:
                reads["n"] += 1
                if reads["n"] == 3:
                    self.t.other_controller_arms()
                return ST_PEND
            return orig_r(addr)
        self.t.read_reg = read
        self.t.writes.clear()
        with self.assertRaisesRegex(DeepCaptureError, "in progress"):
            self.rec.start(self.cfg)
        self.assertEqual(self.t.writes, [])
        self.t.read_reg = orig_r
        self.t.status = 0
        unlocked = []

        def write(addr, value):
            if not self.t.lock_depth:
                unlocked.append(addr)
            orig_w(addr, value)
        self.t.write_reg = write
        self.rec.start(self.cfg)
        self.assertEqual(unlocked, [])

    def test_settings_changed_before_the_arm_abort_our_run(self):
        # H3: another controller rewrote the base between configure and ARM.
        orig = self.t.write_reg

        def write(addr, value):
            if addr == 0x04 and value & 7 == 1:
                orig(0x18, 0x4000)
            orig(addr, value)
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, r"base 0x4000 \(not 0x0\).*aborted"):
            self.rec.start(self.cfg)
        self.assertTrue(self.t.status & ST_ABORT)

    def test_an_arm_refused_for_another_run_leaves_its_ring_readable(self):
        # H3: the other run started after our look; its ring stays known.
        orig = self.t.write_reg

        def write(addr, value):
            if addr == 0x18:
                self.t.other_controller_arms(base=0x4000)
            orig(addr, value)
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "ARM refused"):
            self.rec.start(self.cfg)
        self.assertEqual(self.rec.run_ring(), (0x4000, 0x1000))

    def test_a_reset_and_a_reused_run_count_do_not_pass_as_ours(self):
        # H4: our run 1, a core reset, then another controller's run 1.
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        tag = self.rec.run_tag
        self.t.finish(100, trig_idx=89)
        self.assertIn("ela", self.rec.results().armed_with)
        self.t.run_count = 0
        self.t.other_controller_arms(base=0x4000)
        self.t.finish(2048, trig_idx=2000)
        self.assertEqual(self.t.run_count, 1)
        res = self.rec.results()
        self.assertEqual(res.armed_with, {})
        self.assertEqual(res.run["base"], 0x4000)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.results(expect_tag=tag)

    def test_a_replacement_run_during_the_ela_wait_is_not_returned(self):
        # H5: another controller re-arms and finishes while we wait for the ELA.
        ela = FakeEla(self.log, on_arm=self.ela_triggers())

        def wait_done(timeout=10.0):
            self.t.other_controller_arms(base=0x4000)
            self.t.finish(2048, trig_idx=2000)
            return True
        ela.wait_done = wait_done
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.capture_with_ela(self.cfg, ela, self.ecfg, read_ela=True)

    def test_a_rearm_during_the_readback_is_reported(self):
        self.rec.start(self.cfg)
        self.ela_triggers()()
        orig = self.m.stream_read

        def stream_read(addr, n):
            self.t.other_controller_arms()
            return orig(addr, n)
        self.m.stream_read = stream_read
        with self.assertRaisesRegex(DeepCaptureError, "re-armed or reset"):
            self.rec.read_result(pre=2, post=2)

    def test_an_overflow_still_flushing_is_not_armed_against(self):
        # M1: STATUS 0x61 (busy, ring_full, overflow; not done), then done.
        reads = {"n": 0}
        orig_w, orig_r = self.t.write_reg, self.t.read_reg

        def write(addr, value):
            orig_w(addr, value)
            if addr == 0x04 and value & 7 == 1:
                self.t.flushing()
                reads["n"] = 0

        def read(addr):
            if addr == 0x08 and self.t.status == ST_BUSY | ST_FULL | ST_OVF:
                reads["n"] += 1
                if reads["n"] > 4:
                    self.t.finish(2048, flags=ST_OVF)
            return orig_r(addr)
        self.t.write_reg, self.t.read_reg = write, read
        for wait_full in (False, True):
            with self.subTest(wait_full=wait_full):
                with self.assertRaisesRegex(RunEndedError, "overflow"):
                    self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg,
                                          wait_full=wait_full)
                self.assertNotIn("ela arm", self.log)
                self.assertNotIn("dcb ABORT", self.log)

    def test_a_flush_that_never_ends_is_an_error_and_aborted(self):
        orig = self.t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x04 and value & 7 == 1:
                self.t.flushing()
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "stopped waiting for its trigger"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.assertNotIn("ela arm", self.log)

    def test_a_run_triggered_before_the_ela_arm_is_an_error(self):
        orig = self.t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x04 and value & 7 == 1:
                self.t.status = ST_BUSY | ST_TRIG
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "triggered before the ELA"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.assertEqual(self.log[-1], "dcb ABORT")

    def test_no_trigger_after_the_deadline(self):
        # M2: the poll wakes late, past both the force time and the deadline.
        self.rec.start(DeepCaptureConfig(base=0, size=0x1000, posttrigger=10))
        self.rec._arm_time = time.monotonic() - 1.0
        ended, forced = self.rec.wait_run(0.01, force_trigger_after=0.005)
        self.assertEqual((ended, forced), (False, None))
        self.assertNotIn((0x04, 4), self.t.writes)

    def test_the_waits_count_from_the_arm(self):
        self.rec.start(self.cfg)
        self.rec._arm_time = time.monotonic() - 60.0
        t0 = time.monotonic()
        self.assertEqual(self.rec.wait_run(30.0), (False, None))
        self.assertLess(time.monotonic() - t0, 10.0)

    def test_a_ring_full_after_the_deadline_is_a_timeout(self):
        orig_r = self.t.read_reg
        t_arm = {}
        orig_w = self.t.write_reg

        def write(addr, value):
            orig_w(addr, value)
            if addr == 0x04 and value & 7 == 1:
                t_arm["t"] = time.monotonic()

        def read(addr):
            v = orig_r(addr)
            if addr == 0x08 and "t" in t_arm and time.monotonic() - t_arm["t"] > 0.02:
                v |= ST_FULL
            return v
        self.t.write_reg, self.t.read_reg = write, read
        with self.assertRaisesRegex(TimeoutError, "did not fill"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg,
                                  wait_full=True, timeout=0.01)

    def test_an_ela_failure_keeps_the_recorder_result(self):
        # M3 (API): the recorder's run is returned inside the error.
        ela = FakeEla(self.log, on_arm=self.ela_triggers())

        def wait_done(timeout=10.0):
            raise RuntimeError("slot reset")
        ela.wait_done = wait_done
        with self.assertRaises(dcb.ElaCaptureError) as cm:
            self.rec.capture_with_ela(self.cfg, ela, self.ecfg, read_ela=True,
                                      pre=1, post=1)
        self.assertEqual(cm.exception.result.trig_idx, 2989)
        self.assertEqual(len(cm.exception.result.samples), 3)

    def test_an_ela_config_refused_leaves_the_running_run_alone(self):
        # M4: abort_running aborts only once the ELA has taken its settings.
        self.t.other_controller_arms()
        ela = FakeEla(self.log)

        def configure(cfg):
            raise ValueError("pre+post+1 exceeds configured depth")
        ela.configure = configure
        with self.assertRaisesRegex(ValueError, "depth"):
            self.rec.arm_with_ela(self.cfg, ela, self.ecfg, abort_running=True)
        self.assertNotIn("dcb ABORT", self.log)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)

    def test_the_abort_running_abort_names_the_run_it_saw(self):
        self.t.other_controller_arms(tag=0x0BAD)
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg, abort_running=True)
        aborts = [v for v in self.t.ctrl if v & 7 == 2]
        self.assertEqual(aborts, [2 | 8 | 0x0BAD << 16])

    def test_the_ela_slot_is_read_under_the_lock(self):
        # L1
        seen = []

        class Ela(FakeEla):
            @property
            def instance(inner):
                seen.append(self.t.lock_depth)
                return None

            @instance.setter
            def instance(inner, value):
                pass
        self.rec.arm_with_ela(self.cfg, Ela(self.log), self.ecfg)
        self.assertTrue(seen and all(seen))


class BoardSequenceTests(unittest.TestCase):
    """The exact sequences examples/kv260_dcb/test_hw_dcb.py runs."""

    def setUp(self):
        self.rec, self.t, self.m = make()
        orig = self.t.write_reg

        def write(addr, value):      # a forced trigger ends the run at once
            orig(addr, value)
            if addr == 0x04 and value & 7 == 4 and self.t.status & ST_TRIG:
                self.m.fill_ring(0x8000, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, trig_idx=2989)
        self.t.write_reg = write

    def test_forced_capture_names_its_run(self):
        for _ in range(2):
            res = self.rec.capture(
                DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=10,
                                  trigger_in=False),
                force_trigger_after=0.02, timeout=5.0)
            self.assertEqual((res.run["tag"], res.run["base"], res.run["size"]),
                             (self.rec.run_tag, 0x8000, 0x1000))

    def test_a_refused_abort_then_our_abort(self):
        self.rec.configure(DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=0,
                                             trigger_in=False))
        self.rec.arm()
        self.m.fill_ring(0x8000, 0x1000, 2, 3000, 0xFFFF)
        self.t.end_idx = 3000
        with self.assertRaises(DeepCaptureError):
            self.rec._command(dcb.CMD_ABORT, "ABORT", 1.0, tag=self.rec.run_tag ^ 0x8000)
        self.assertTrue(self.rec.status() & 0x1)
        self.rec.abort()
        self.assertTrue(self.rec.wait_done(timeout=5.0))
        res = self.rec.read_result()
        self.assertTrue(res.aborted)
        self.assertEqual(res.run["tag"], self.rec.run_tag)

    def test_the_cleanup_abort_stops_any_run(self):
        # After an abandoned arm, or with another tag running, the test's
        # cleanup still stops the recorder.
        for forget in (True, False):
            with self.subTest(forget=forget):
                self.rec.start(DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=10))
                if forget:
                    self.rec._forget_run()
                self.t.other_controller_arms()
                self.rec.abort(any_run=True)
                self.assertTrue(self.rec.wait_done(timeout=1.0))


class Round2CliTests(unittest.TestCase):
    """Round 2: the CLI side (M3, M5, L2) and the run guard on dcb-read."""

    setUp = CliTests.setUp
    run_cli = CliTests.run_cli
    paired_cli = CliTests.paired_cli

    def test_an_ela_status_failure_still_saves_the_recorder_run(self):
        ela, log, _ = self.paired_cli()

        def wait_done(timeout=10.0):
            raise RuntimeError("the ELA's slot was reset")
        ela.wait_done = wait_done
        with tempfile.TemporaryDirectory() as d:
            p, ep = Path(d) / "c.bin", Path(d) / "e.json"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-trigger-value", "0x1234", "--pre", "2", "--post", "2",
                "--out", str(p), "--ela-out", str(ep))
            self.assertEqual(rc, 1)
            self.assertTrue(p.exists())
            self.assertFalse(ep.exists())
        self.assertIn("slot was reset", err)
        self.assertIn("saved samples", out)

    @unittest.skipUnless(cli.os.name == "nt", "Windows path forms")
    def test_an_extended_length_alias_of_out_is_refused(self):
        self.paired_cli()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d).resolve() / "c.json"
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-trigger-value", "0x1234", "--out", str(p),
                "--ela-out", "\\\\?\\" + str(p))
        self.assertEqual(rc, 2)
        self.assertIn("is --out", err)

    def test_a_hard_link_to_out_is_refused(self):
        self.paired_cli()
        with tempfile.TemporaryDirectory() as d:
            p, link = Path(d) / "c.json", Path(d) / "e.json"
            p.write_text("{}")
            try:
                cli.os.link(p, link)
            except OSError:
                self.skipTest("no hard links here")
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-trigger-value", "0x1234", "--out", str(p), "--ela-out", str(link))
        self.assertEqual(rc, 2)
        self.assertIn("is --out", err)

    def test_the_ela_output_is_checked_again_once_out_exists(self):
        ela, log, _ = self.paired_cli()
        with tempfile.TemporaryDirectory() as d:
            p, ep = Path(d) / "c.json", Path(d) / "e.json"
            real = cli._dcb_out_clash
            calls = []

            def clash(args):
                calls.append(1)
                return None if len(calls) == 1 else "--ela-out e.json is --out"
            with mock.patch.object(cli, "_dcb_out_clash", side_effect=clash):
                rc, out, err = self.run_cli(
                    "dcb-capture", "--base", "0", "--size", "0x1000",
                    "--posttrigger", "10", "--ela-trigger-value", "0x1234",
                    "--pre", "1", "--post", "1", "--out", str(p), "--ela-out", str(ep))
            self.assertIsNotNone(real)
            self.assertEqual(rc, 1)
            self.assertTrue(p.exists())
            self.assertFalse(ep.exists())
        self.assertEqual(len(calls), 2)

    def test_an_unreadable_profile_is_a_clean_error(self):
        # L2
        self.paired_cli()
        with mock.patch.object(cli, "_read_capture_profile_ref",
                               side_effect=PermissionError(13, "denied", "gui.toml")):
            rc, out, err = self.run_cli(
                "dcb-arm", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--ela-profile", "fast")
        self.assertEqual(rc, 2)
        self.assertIn("cannot read capture profile fast", err)
        self.assertNotIn((0x04, 1), self.t.writes)

    def test_dcb_read_reports_a_rearm_during_the_read(self):
        self.run_cli("dcb-arm", "--base", "0x8000", "--size", "0x1000",
                     "--posttrigger", "10")
        self.m.fill_ring(0x8000, 0x1000, 2, 3000, 0xFFFF)
        self.t.finish(3000, trig_idx=2989)
        orig = self.m.stream_read

        def stream_read(addr, n):
            self.t.other_controller_arms()
            return orig(addr, n)
        self.m.stream_read = stream_read
        with tempfile.TemporaryDirectory() as d:
            rc, out, err = self.run_cli("dcb-read", "--out", str(Path(d) / "w.csv"),
                                        "--pre", "1", "--post", "1")
        self.assertEqual(rc, 1)
        self.assertIn("re-armed or reset", err)

    def test_dcb_abort_ends_whatever_run_is_going(self):
        self.t.other_controller_arms()
        rc, out, err = self.run_cli("dcb-abort")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.t.status & ST_ABORT)
        self.assertEqual(self.t.ctrl[-1], 2)

    def test_status_shows_the_launched_run(self):
        self.run_cli("dcb-arm", "--base", "0x8000", "--size", "0x1000",
                     "--posttrigger", "10")
        self.t.regs[0x18] = 0x4000          # the register file moves on
        rc, out, _ = self.run_cli("dcb-status")
        st = json.loads(out)
        self.assertEqual(st["run"]["base"], 0x8000)
        self.assertEqual(st["settings"]["base"], 0x4000)


if __name__ == "__main__":
    unittest.main()
