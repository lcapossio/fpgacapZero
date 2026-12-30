# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side DeepCapture against a register model of fcapz_dcb and a
fake memory read through a fake EJTAG-AXI bridge."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from contextlib import contextmanager
from dataclasses import fields, replace
from pathlib import Path
from unittest import mock

from fcapz import cli
from fcapz import dcb
from fcapz.analyzer import CaptureConfig, TriggerConfig
from fcapz.capture_profile import write_capture_profile_file
from fcapz.dcb import (
    DEEP_ELA_REG_BASE,
    DeepCapture,
    DeepCaptureConfig,
    DeepCaptureError,
    DeepCaptureRun,
    RunEndedError,
    check_counter,
)

ST_BUSY, ST_ARMED, ST_TRIG, ST_DONE = 1, 2, 4, 8
ST_PEND, ST_FULL, ST_OVF, ST_AXIERR = 16, 32, 64, 128
ST_ABORT, ST_CFGERR, ST_REJECT = 256, 512, 1024
ST_RESETTING = 2048


class FakeRecorder:
    """Register model of fcapz_dcb: settings, SEQ and the conditional
    commands, commands answered at once, and a run that the test ends with
    :meth:`finish`.  SEQ steps as in the RTL: a settings or OWNER write,
    a launched command, its answer, a run's results."""

    def __init__(self, sample_w=16, axi_data_w=32, burst_len=16, addr_w=32):
        self.sample_w = sample_w
        self.axi_data_w = axi_data_w
        self.burst_len = burst_len
        self.addr_w = addr_w
        self.regs = {0x18: 0, 0x1C: 0, 0x20: 0, 0x24: 0, 0x28: 0,
                     0x2C: 3, 0x30: 1, 0x80: 0}
        self.status = 0
        self.trig_idx = 0
        self.end_idx = 0
        self.run_count = 0
        self.berr = (0, 0)
        self.features = 2
        self.seq = 0x1000
        # The launched ARM: RUN_GEN, RUN_OWNER and RUN_* (zero before one).
        self.run = {"gen": 0, "owner": 0, "base": 0, "size": 0, "post": 0,
                    "align": 0, "trig": 0}
        self.flush = False          # ending (S_FLUSH / S_END): ABORT refused
        # Every write; CTRL keeps only its command bits.  cmds names every
        # command written, launched or not.
        self.writes: list[tuple[int, int]] = []
        self.cmds: list[str] = []
        self.chains: list[int] = []
        self.armed_with: dict | None = None
        self.connected = False
        self.closed = False
        self.lock_depth = 0
        # Called with (addr, value) before a write takes effect, and with
        # addr after a read: another controller's moves.
        self.before_write = None
        self.after_read = None
        self.nack_next_arm = False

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
        value = self._read(addr)
        if self.after_read is not None:
            self.after_read(addr)
        return value

    def _read(self, addr):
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
        if addr == 0x7C:
            return self.seq
        run = self.run
        if addr == 0x60:
            return run["gen"]
        if addr == 0x84:
            return run["owner"]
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
        if self.before_write is not None:
            self.before_write(addr, value)
        cmd = {0x04: None, 0x88: "ARM_IF", 0x8C: "ABORT_IF", 0x90: "TRIGGER_IF"}
        if addr not in cmd:
            self.writes.append((addr, value))
            if addr in self.regs:          # settings and OWNER (others: ignored)
                self.regs[addr] = value
                self.seq = (self.seq + 1) & 0xFFFFFFFF
            return
        if addr == 0x04:
            value &= 7
            name = ("ABORT" if value & 2 else "ARM" if value & 1
                    else "TRIGGER" if value & 4 else None)
            ok = True
        else:
            name = cmd[addr]
            ok = (value == self.seq if addr == 0x88
                  else value == self.run["gen"] and self.run["gen"] != 0)
        self.writes.append((addr, value))
        if name is None:
            return
        self.cmds.append(name)
        self.status &= ~ST_REJECT
        kind = name.split("_")[0]
        size = self.regs[0x20] | (self.regs[0x24] << 32)
        base = self.regs[0x18] | (self.regs[0x1C] << 32)
        good = (size and not size & (size - 1)
                and size >= self.burst_len * self.axi_data_w // 8
                and not base & (size - 1))
        if kind == "ARM" and good:
            self.status &= ~ST_CFGERR       # cfg_err is the last ARM's
        if not ok:
            self.status |= ST_REJECT
        elif kind == "ARM":
            if self.status & ST_BUSY or self.seq == 0xFFFFFFFF:   # busy, or gen 0
                self.status |= ST_REJECT
            elif not good:
                self.status |= ST_REJECT | ST_CFGERR
            else:
                self.seq = (self.seq + 1) & 0xFFFFFFFF                                   # launched
                self.status = ST_BUSY | ST_ARMED
                self.flush = False
                self.armed_with = {"base": base, "size": size}
                self.run = {"gen": self.seq, "owner": self.regs[0x80], "base": base,
                            "size": size, "post": self.regs[0x28],
                            "align": self.regs[0x2C] & 0xFF, "trig": self.regs[0x30] & 3}
                self.seq = (self.seq + 1) & 0xFFFFFFFF                                   # answered
                if self.nack_next_arm:     # named, then refused by the capture side
                    self.nack_next_arm = False
                    self.status = ST_REJECT
        else:
            self.seq = (self.seq + 1) & 0xFFFFFFFF                                       # launched
            if kind == "ABORT":
                if self.status & ST_BUSY and not self.flush:
                    self.status |= ST_ABORT
                    self.finish(self.end_idx, aborted=True)
                else:
                    self.status |= ST_REJECT
            elif self.status & ST_ARMED:                        # TRIGGER
                self.status = (self.status & ~ST_ARMED) | ST_TRIG
            else:
                self.status |= ST_REJECT
            self.seq = (self.seq + 1) & 0xFFFFFFFF                                       # answered

    # Test control -------------------------------------------------------
    def other_controller_arms(self, base=0x40000, size=0x1000, owner=0x0BAD0BAD):
        """Another session's run starts (its settings, its OWNER), with a
        plain ARM."""
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.status = ST_BUSY | ST_ARMED
        self.flush = False
        self.armed_with = {"base": base, "size": size}
        self.run = dict(self.run, gen=self.seq, owner=owner, base=base, size=size)
        self.seq = (self.seq + 1) & 0xFFFFFFFF

    def other_controller_writes(self, addr=0x28, value=0x77):
        """Another session writes a setting."""
        self.regs[addr] = value
        self.seq = (self.seq + 1) & 0xFFFFFFFF

    def flushing(self):
        """An overflow being flushed to memory: busy, not armed, not done."""
        self.status = ST_BUSY | ST_FULL | ST_OVF
        self.flush = True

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
        self.flush = False
        self.end_idx = end_idx
        self.run_count += 1
        self.seq = (self.seq + 1) & 0xFFFFFFFF                                           # results


class LockingRecorder(FakeRecorder):
    """A transport that can lock the scan chain (like XsdbTransport)."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.chain_locked = False
        self.lock_log: list[str] = []

    def jtag_lock(self, timeout_ms=5000):
        assert not self.chain_locked
        self.chain_locked = True
        self.lock_log.append("lock")

    def jtag_unlock(self):
        self.chain_locked = False
        self.lock_log.append("unlock")

    def write_reg(self, addr, value):
        self.lock_log.append(f"w{addr:02X}{'*' if self.chain_locked else ''}")
        super().write_reg(addr, value)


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


def trig_cmds(t):
    return [c for c in t.cmds if c.startswith("TRIGGER")]


def arm_cmds(t):
    return [c for c in t.cmds if c.startswith("ARM")]


def log_ctrl(t, log):
    """Log the recorder's CTRL commands into *log*."""
    orig = t.write_reg
    names = {1: "dcb ARM", 2: "dcb ABORT", 4: "dcb TRIGGER"}
    conditional = {0x88: "dcb ARM", 0x8C: "dcb ABORT", 0x90: "dcb TRIGGER"}

    def write(addr, value):
        if addr == 0x04:
            log.append(names.get(value & 7, f"dcb CTRL {value}"))
        elif addr in conditional:
            log.append(conditional[addr])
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
            "trigger_in": 0, "wait_full": 0})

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
        self.assertIn("TRIGGER_IF", self.t.cmds)

    def test_force_trigger_skips_a_run_that_already_triggered(self):
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.rec.arm()
        self.t.status = ST_BUSY | ST_TRIG          # trigger_in got there first
        self.assertFalse(self.rec.force_trigger())
        self.assertEqual(trig_cmds(self.t), [])
        self.t.finish(100, trig_idx=98)
        self.assertFalse(self.rec.force_trigger())  # the run has ended
        self.assertEqual(trig_cmds(self.t), [])

    def test_force_trigger_losing_the_race_inside_the_command(self):
        # trigger_in fires between the status read and the TRIGGER write:
        # the core refuses TRIGGER, and the run is still good.
        self.rec.configure(DeepCaptureConfig(base=0, size=0x1000, posttrigger=1))
        self.rec.arm()
        orig = self.t.write_reg

        def trigger_in_first(addr, value):
            if addr == 0x90:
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
            if addr == 0x88:        # ARM: trigger_in fires at once
                m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                t.finish(3000, trig_idx=2989)
        t.write_reg = arm_then_trigger_in
        res = rec.capture(DeepCaptureConfig(base=0, size=0x1000, posttrigger=10),
                          force_trigger_after=0, timeout=1.0)
        self.assertEqual(res.trig_idx, 2989)
        self.assertEqual(trig_cmds(t), [])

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


class DeepElaFake(FakeRecorder):
    """An fcapz_ela_deep chain: the recorder's registers at 0x7F00 +
    offset; below, the ELA, whose writes step the recorder's SEQ and whose
    CTRL writes the wrapper drops.  *raw* logs every address used."""

    def __init__(self, *, deep=True, **kw):
        super().__init__(**kw)
        self.features = 6
        self.deep = deep
        self.raw: list[tuple[str, int]] = []
        self.ela_writes: list[tuple[int, int]] = []

    def read_reg(self, addr):
        self.raw.append(("r", addr))
        if addr >= DEEP_ELA_REG_BASE:
            return super().read_reg(addr - DEEP_ELA_REG_BASE)
        if addr == 0x00E0:
            return 0x0040_01FF | ((1 << 24) if self.deep else 0)
        return 0

    def write_reg(self, addr, value):
        self.raw.append(("w", addr))
        if addr >= DEEP_ELA_REG_BASE:
            return super().write_reg(addr - DEEP_ELA_REG_BASE, value)
        self.ela_writes.append((addr, value))
        self.seq = (self.seq + 1) & 0xFFFFFFFF


class EmbeddedEla(FakeEla):
    """An Analyzer on the deep ELA's chain: configure writes a register,
    as the real one does (stepping the recorder's SEQ)."""

    def __init__(self, log, t, **kw):
        super().__init__(log, depth=16, **kw)
        self.t = t

    def configure(self, cfg):
        super().configure(cfg)
        self.t.write_reg(0x0024, cfg.trigger.value)


class DeepElaTests(unittest.TestCase):
    """DeepCapture with reg_base on an fcapz_ela_deep chain."""

    def setUp(self):
        self.t = DeepElaFake()
        self.m = FakeMemory(1 << 20)
        self.rec = DeepCapture(self.t, chain=1, axi=self.m, reg_base=DEEP_ELA_REG_BASE)
        self.rec.connect()
        self.log: list[str] = []
        self.cfg = DeepCaptureConfig(base=0, size=0x1000, posttrigger=10)
        self.ecfg = CaptureConfig(pretrigger=0, posttrigger=0, sample_width=16, depth=16,
                                  trigger=TriggerConfig("value_match", 0x1234, 0xFFFF))

    def test_every_recorder_access_is_on_the_page(self):
        self.assertEqual(self.rec.probe()["reg_base"], 0x7F00)
        self.assertEqual(self.rec.probe()["has_wait_full"], 1)
        self.rec.start(self.cfg)
        self.assertTrue(self.t.raw)
        self.assertTrue(all(a >= 0x7F00 for _, a in self.t.raw), self.t.raw)
        self.assertEqual(self.t.chains, [1] * len(self.t.chains))

    def test_wait_full_is_trig_cfg_bit_1_and_read_back(self):
        cfg = replace(self.cfg, wait_full=True)
        self.rec.start(cfg)
        self.assertEqual(self.t.regs[0x30], 3)
        self.assertEqual(self.rec.settings()["wait_full"], 1)
        self.assertEqual(self.rec.run_settings()["wait_full"], 1)
        self.rec.configure(self.cfg)
        self.assertEqual(self.t.regs[0x30], 1)

    def test_wait_full_needs_the_feature(self):
        rec, t, _ = make()
        n = len(t.writes)
        with self.assertRaisesRegex(ValueError, "full ring"):
            rec.start(replace(self.cfg, wait_full=True))
        self.assertEqual(len(t.writes), n)

    def test_arm_embedded_writes_the_ela_then_arms_the_recorder(self):
        ela = EmbeddedEla(self.log, self.t)
        run = self.rec.arm_embedded(replace(self.cfg, wait_full=True), ela, self.ecfg)
        self.assertEqual(self.t.ela_writes, [(0x0024, 0x1234)])
        self.assertEqual(arm_cmds(self.t), ["ARM_IF"])
        self.assertIs(ela.config, self.ecfg)
        self.assertNotIn("ela arm", self.log)        # the recorder arms it
        self.assertNotIn("ela force_idle", self.log)
        self.assertTrue(run.armed_with["ela"]["embedded"])
        self.assertEqual(self.rec.run_settings()["wait_full"], 1)
        # No ELA register is written after the ARM_IF.
        last_arm = max(i for i, (k, a) in enumerate(self.t.raw)
                       if k == "w" and a == 0x7F88)
        self.assertFalse([a for k, a in self.t.raw[last_arm:] if k == "w" and a < 0x7F00])

    def test_a_write_between_settings_and_arm_refuses_it(self):
        ela = EmbeddedEla(self.log, self.t)
        orig = self.t.write_reg

        def other(addr, value):
            if addr == 0x7F88:                    # just before ARM_IF
                self.t.seq = (self.t.seq + 1) & 0xFFFFFFFF
            orig(addr, value)
        self.t.write_reg = other
        with self.assertRaises(DeepCaptureError):
            self.rec.arm_embedded(self.cfg, ela, self.ecfg)
        self.assertFalse(self.t.status & ST_BUSY)

    def test_refusals_touch_nothing(self):
        cases = [
            ("trigger_in", self.rec, replace(self.cfg, trigger_in=False), self.ecfg, {}),
            ("startup_arm", self.rec, self.cfg, replace(self.ecfg, startup_arm=True), {}),
            ("chain 2", self.rec, self.cfg, self.ecfg, {"bscan_chain": 2}),
        ]
        for why, rec, cfg, ecfg, attrs in cases:
            ela = EmbeddedEla(self.log, self.t)
            for k, v in attrs.items():
                setattr(ela, k, v)
            n = len([r for r in self.t.raw if r[0] == "w"])
            with self.subTest(why), self.assertRaisesRegex(DeepCaptureError, why):
                rec.arm_embedded(cfg, ela, ecfg)
            self.assertEqual(len([r for r in self.t.raw if r[0] == "w"]), n)
        self.assertEqual(self.log, [])

    def test_no_deep_ela_is_refused(self):
        for t, base in ((DeepElaFake(deep=False), DEEP_ELA_REG_BASE),
                        (DeepElaFake(), 0)):
            with self.subTest(base=base):
                rec = DeepCapture(t, chain=1, axi=self.m, reg_base=base)
                if base:
                    rec.connect()
                else:
                    rec._t.connect()
                with self.assertRaisesRegex(DeepCaptureError, "no fcapz_ela_deep"):
                    rec.arm_embedded(self.cfg, EmbeddedEla(self.log, t), self.ecfg)
                self.assertFalse(t.ela_writes)
                self.assertNotIn("ARM_IF", t.cmds)

    def test_capture_embedded(self):
        orig = self.t.read_reg

        def read(addr):
            if (addr == 0x7F08 and self.t.status & ST_ARMED and arm_cmds(self.t)):
                self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, trig_idx=2989)
            return orig(addr)
        self.t.read_reg = read
        res = self.rec.capture_embedded(self.cfg, EmbeddedEla(self.log, self.t),
                                        self.ecfg, pre=5, post=3)
        self.assertEqual(res.trig_idx, 2989)
        self.assertEqual(res.samples, list(range(2984, 2993)))
        self.assertTrue(res.armed_with["ela"]["embedded"])

    def test_capture_embedded_that_never_triggers(self):
        with self.assertRaisesRegex(TimeoutError, "did not end"):
            self.rec.capture_embedded(self.cfg, EmbeddedEla(self.log, self.t),
                                      self.ecfg, timeout=0.05)


class RealAnalyzerDeepElaTests(unittest.TestCase):
    """The real Analyzer and DeepCapture on a register model of an
    fcapz_ela_deep chain: ELA registers below 0x7F00 (depth 16, no DATA
    window, no core manager, CTRL writes dropped, each write stepping the
    recorder's SEQ), the recorder above."""

    CAPS = (0x1FF | 1 << 16 | 1 << 17 | 1 << 19 | 1 << 21 | 1 << 22 | 1 << 24)

    def make(self):
        from test_host_stack import FakeTransport

        rec_model = FakeRecorder()
        rec_model.features = 6
        ctrl_writes = []

        class DeepTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self._manager_regs = {}
                self.regs.update({0x000C: 16, 0x0010: 16, 0x003C: 0x0000_0001,
                                  0x00E0: RealAnalyzerDeepElaTests.CAPS, 0x0008: 0})

            def read_reg(self, addr):
                if addr >= DEEP_ELA_REG_BASE:
                    return rec_model.read_reg(addr - DEEP_ELA_REG_BASE)
                return super().read_reg(addr)

            def write_reg(self, addr, value):
                if addr >= DEEP_ELA_REG_BASE:
                    return rec_model.write_reg(addr - DEEP_ELA_REG_BASE, value)
                rec_model.seq = (rec_model.seq + 1) & 0xFFFFFFFF
                if addr == 0x0004:
                    ctrl_writes.append(value)          # dropped by the wrapper
                    return
                super().write_reg(addr, value)

        return DeepTransport(), rec_model, ctrl_writes

    def test_attach_configure_and_arm(self):
        from fcapz.analyzer import Analyzer

        t, rec_model, ctrl = self.make()
        rec = DeepCapture(t, chain=1, axi=FakeMemory(1 << 20), reg_base=DEEP_ELA_REG_BASE)
        rec.connect()
        ela = Analyzer(t, chain=1)
        ela.attach()
        info = ela.probe()
        self.assertEqual((info["sample_width"], info["depth"]), (16, 16))
        self.assertTrue(rec.is_deep_ela())
        ecfg = CaptureConfig(pretrigger=0, posttrigger=0, sample_width=16, depth=16,
                             trigger=TriggerConfig("value_match", 0x1234, 0xFFFF),
                             trigger_delay=7)
        run = rec.arm_embedded(DeepCaptureConfig(base=0, size=0x1000, posttrigger=10,
                                                 wait_full=True), ela, ecfg)
        self.assertEqual(arm_cmds(rec_model), ["ARM_IF"])
        self.assertEqual(rec_model.run["trig"], 3)
        self.assertEqual(ctrl, [], "configure wrote the ELA's CTRL")
        self.assertEqual(run.gen, rec_model.run["gen"])
        self.assertIn(0x1234, t.regs.values())

    def test_cli_capture_with_the_real_analyzer(self):
        t, rec_model, ctrl = self.make()
        m = FakeMemory(0x20000)
        orig = t.read_reg

        def read(addr):
            if (addr == 0x7F08 and rec_model.status & ST_ARMED and arm_cmds(rec_model)):
                m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                rec_model.finish(3000, trig_idx=2989)
            return orig(addr)
        t.read_reg = read
        with mock.patch.object(cli, "_make_transport", return_value=t), \
                mock.patch.object(cli, "EjtagAxiController", return_value=m), \
                tempfile.TemporaryDirectory() as d:
            rc, out, err = CliTests.run_cli(
                self, "dcb-capture", "--deep-ela", "--base", "0", "--size", "0x1000",
                "--posttrigger", "10", "--ela-trigger-value", "0x1234", "--wait-full",
                "--pre", "5", "--post", "3", "--out", str(Path(d) / "w.csv"))
        self.assertEqual(rc, 0, err)
        self.assertIn("armed by the recorder once the ring is full", out)
        self.assertEqual(ctrl, [])


class DeepElaCliTests(unittest.TestCase):
    """dcb-* --deep-ela, through cli.main."""

    def setUp(self):
        self.t = DeepElaFake()
        self.m = FakeMemory(0x20000)
        self.log: list[str] = []
        self.elas: list[tuple[int, EmbeddedEla]] = []

        def analyzer(transport, chain, instance=None):
            ela = EmbeddedEla(self.log, self.t)
            self.elas.append((chain, ela))
            return ela
        patches = [
            mock.patch.object(cli, "_make_transport", return_value=self.t),
            mock.patch.object(cli, "EjtagAxiController", return_value=self.m),
            mock.patch.object(cli, "Analyzer", side_effect=analyzer),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, *argv):
        return CliTests.run_cli(self, *argv)

    def finish_when_armed(self):
        orig = self.t.read_reg

        def read(addr):
            if addr == 0x7F08 and self.t.status & ST_ARMED and arm_cmds(self.t):
                self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, trig_idx=2989)
            return orig(addr)
        self.t.read_reg = read

    def test_capture_sets_the_elas_trigger_and_arms_only_the_recorder(self):
        self.finish_when_armed()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "w.csv"
            rc, out, err = self.run_cli(
                "dcb-capture", "--deep-ela", "--base", "0", "--size", "0x1000",
                "--posttrigger", "10", "--ela-trigger-value", "0x1234", "--wait-full",
                "--pre", "5", "--post", "3", "--out", str(p))
            self.assertEqual(rc, 0, err)
            rows = p.read_text().splitlines()[1:]
        self.assertEqual([int(r.split(",")[0]) for r in rows], list(range(2984, 2993)))
        self.assertIn("armed by the recorder once the ring is full", out)
        self.assertEqual([c for c, _ in self.elas], [1])
        self.assertEqual(self.elas[0][1].config.trigger.value, 0x1234)
        self.assertEqual(self.elas[0][1].config.depth, 16)
        self.assertIn((0x30, 3), self.t.writes)
        self.assertNotIn("ela arm", self.log)
        self.assertTrue(all(a >= 0x7F00 or a == 0xE0 or k == "w"
                            for k, a in self.t.raw))
        self.assertEqual(set(self.t.chains), {1})

    def test_option_errors(self):
        base = ["dcb-capture", "--deep-ela", "--base", "0", "--size", "0x1000",
                "--posttrigger", "10", "--ela-trigger-value", "1", "--out", "x.csv"]
        for extra, why in ((["--ela-chain", "2"], "not --ela-chain 2"),
                           (["--ela-out", "e.json"], "no capture of its own")):
            with self.subTest(why):
                rc, _, err = self.run_cli(*base, *extra)
                self.assertEqual(rc, 2)
                self.assertIn(why, err)
        self.assertEqual(self.t.writes, [])

    def test_wait_full_without_an_ela_trigger(self):
        rc, out, err = self.run_cli("dcb-arm", "--deep-ela", "--base", "0", "--size",
                                    "0x1000", "--posttrigger", "10", "--wait-full")
        self.assertEqual(rc, 0, err)
        self.assertIn((0x30, 3), self.t.writes)
        self.assertEqual(self.elas, [])
        rc, _, err = CliTests.run_cli(self, "dcb-arm", "--base", "0", "--size", "0x1000",
                                      "--posttrigger", "10", "--wait-full")
        self.assertEqual(rc, 2)
        self.assertIn("--wait-full need", err)

    def test_probe_reads_the_page(self):
        rc, out, err = self.run_cli("dcb-probe", "--deep-ela")
        self.assertEqual(rc, 0, err)
        info = json.loads(out)
        self.assertEqual((info["chain"], info["reg_base"]), (1, 0x7F00))
        self.assertEqual(info["settings"]["wait_full"], 0)

    def test_not_a_deep_ela(self):
        self.t.deep = False
        rc, _, err = self.run_cli("dcb-arm", "--deep-ela", "--base", "0", "--size",
                                  "0x1000", "--posttrigger", "10")
        self.assertEqual(rc, 1)
        self.assertIn("no fcapz_ela_deep", err)
        self.assertNotIn("ARM_IF", self.t.cmds)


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
        self.assertEqual(res.run["gen"], self.rec.run.gen)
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
        with self.assertRaisesRegex(TimeoutError, "still going .* and the ELA is armed"):
            self.rec.capture_with_ela(self.cfg, FakeEla(self.log), self.ecfg, timeout=0.05)
        # The forced trigger is the fallback; the ELA's capture is then not read.
        orig = self.t.write_reg

        def trigger_ends_the_run(addr, value):
            orig(addr, value)
            if addr == 0x90:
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
        self.t.other_controller_arms(base=0x8000, size=0x1000)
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
        # A force_idle that fails leaves the run in progress alone.
        self.assertEqual(self.log, ["ela configure", "ela force_idle", "dcb ABORT",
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
            if addr == 0x8C:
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
                    if addr == 0x88:   # overflows before filling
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
        self.assertEqual(arm_cmds(self.t), [])

    def test_a_run_that_ends_early_skips_the_force_delay(self):
        ela = FakeEla(self.log, on_arm=self.ela_triggers())
        t0 = time.monotonic()
        res, _ = self.rec.capture_with_ela(self.cfg, ela, self.ecfg,
                                           force_trigger_after=5.0, timeout=10.0,
                                           pre=1, post=1)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertNotIn("dcb TRIGGER", self.log)
        self.assertEqual(res.trig_idx, 2989)

    def test_the_recorder_is_read_before_the_ela_wait(self):
        # R3-M2: nothing the ELA does (a lost link) may cost the run.
        ela = FakeEla(self.log, on_arm=self.ela_triggers())
        ela.done = True
        seen = []
        orig = ela.wait_done

        def wait_done(timeout=10.0):
            seen.append(len(self.m.reads))
            return orig(timeout)
        ela.wait_done = wait_done
        self.rec.capture_with_ela(self.cfg, ela, self.ecfg, read_ela=True, pre=1, post=1)
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0], 0)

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
            if addr == 0x90:     # TRIGGER: the run ends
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
            if addr == 0x88:     # ARM: trigger_in fires at once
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
        self.assertEqual(trig_cmds(self.t), [])

    def test_forced_trigger_after_the_run_ended(self):
        # The run ends (here at the arm) before the force is due: no force,
        # and no claim that trigger_in fired.
        def arm_then_end(addr, value, orig=self.t.write_reg):
            orig(addr, value)
            if addr == 0x88:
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
        self.assertEqual(trig_cmds(self.t), [])

    def test_a_lost_force_and_an_overflow_end_say_so(self):
        # The TRIGGER_IF is lost and the run ends by overflow, untriggered:
        # not forced, saved, with the overflow warned about.
        def lose_then_overflow(addr, value, orig=self.t.write_reg):
            if addr == 0x90:
                self.m.fill_ring(0, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, flags=ST_OVF)
                return
            orig(addr, value)
        self.t.write_reg = lose_then_overflow
        with tempfile.TemporaryDirectory() as d:
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--no-trigger-in", "--force-trigger-after", "0", "--all",
                "--out", str(Path(d) / "c.bin"))
        self.assertIn("the run ended without a trigger", out)
        self.assertIn("not forced", out)
        self.assertIn("overflow", err)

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
        self.assertRegex(err, "still going .*; the ELA is armed")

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
        self.assertEqual(arm_cmds(self.t), [])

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
            if addr == 0x88:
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


class RunGenTests(unittest.TestCase):
    """Rounds 2-3: RUN_GEN keeps each session to its own run."""

    setUp = PairedTests.setUp
    ela_triggers = PairedTests.ela_triggers

    def interrupt_after_arm(self, exc):
        """The first STATUS read after an accepted ARM raises *exc*."""
        orig_w, orig_r = self.t.write_reg, self.t.read_reg
        state = {"armed": False}

        def write(addr, value):
            orig_w(addr, value)
            if addr == 0x88:
                state["armed"] = True

        def read(addr):
            if addr == 0x08 and state["armed"]:
                state["armed"] = False
                raise exc
            return orig_r(addr)
        self.t.write_reg, self.t.read_reg = write, read

    def test_an_image_without_seq_is_refused(self):
        for features in (0, 1):          # 1: the run-tag image of round 2
            with self.subTest(features=features):
                t = FakeRecorder()
                t.features = features
                with self.assertRaisesRegex(RuntimeError, "no SEQ"):
                    DeepCapture(t).attach()

    def test_arm_names_the_run_and_commands_carry_its_gen(self):
        seq = self.t.seq
        run = self.rec.start(self.cfg)
        arm_if = [v for a, v in self.t.writes if a == 0x88]
        self.assertEqual(len(arm_if), 1)
        self.assertGreater(arm_if[0], seq)           # read after the settings
        self.assertEqual(run.gen, arm_if[0] + 1)
        self.assertEqual((run.gen, run.owner), (self.t.run["gen"], self.t.run["owner"]))
        self.assertNotEqual(run.owner, 0)
        self.assertIs(self.rec.run, run)
        self.assertTrue(self.rec.force_trigger())
        self.assertEqual(self.t.writes[-1], (0x90, run.gen))
        self.rec.abort()
        self.assertEqual(self.t.writes[-1], (0x8C, run.gen))
        self.assertEqual(self.t.cmds, ["ARM_IF", "TRIGGER_IF", "ABORT_IF"])

    def test_cleanup_never_aborts_another_controllers_run(self):
        # H1: our run overflows while the ELA is armed, another controller
        # starts a run, then our ELA arm fails.
        def fail():
            self.t.finish(50, flags=ST_OVF)
            self.t.other_controller_arms()
            raise OSError("link lost")
        with self.assertRaisesRegex(DeepCaptureError, "another run.*left alone"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=fail), self.ecfg)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)
        self.assertNotIn("dcb ABORT", self.log)

    def test_an_abort_refused_for_another_run_says_so(self):
        # The other run starts between the ownership look and the ABORT.
        def fail():
            raise OSError("link lost")
        orig = self.t.write_reg

        def write(addr, value):
            if addr == 0x8C:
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

    def test_settings_changed_before_the_arm_refuse_it(self):
        # R3-H6: another controller rewrote the base after our look, before
        # the ARM: the core refuses the ARM, and nothing reaches the memory.
        def foreign(addr, value):
            if addr == 0x88:
                self.t.before_write = None
                self.t.other_controller_writes(0x18, 0x4000)
        self.t.before_write = foreign
        with self.assertRaisesRegex(DeepCaptureError,
                                    r"base 0x4000 \(not 0x0\).*nothing was armed"):
            self.rec.start(self.cfg)
        self.assertEqual(self.t.run["gen"], 0)
        self.assertIsNone(self.t.armed_with)
        self.assertEqual(self.t.cmds, ["ARM_IF"])
        self.assertIsNone(self.rec.run)

    def test_an_arm_refused_for_another_run_leaves_its_ring_readable(self):
        # H3: the other run started after our look; its ring stays known.
        orig = self.t.write_reg

        def write(addr, value):
            if addr == 0x18:
                self.t.other_controller_arms(base=0x4000)
            orig(addr, value)
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "another controller armed"):
            self.rec.start(self.cfg)
        self.assertEqual(self.rec.run_ring(), (0x4000, 0x1000))
        self.assertEqual(arm_cmds(self.t), [])

    def test_a_reset_and_a_reused_run_count_do_not_pass_as_ours(self):
        # H4: our run 1, a core reset, then another controller's run 1.
        run = self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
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
            self.rec.results(run=run)

    def test_a_replacement_run_during_the_ela_wait_cannot_reach_the_result(self):
        # Round 2 H5, R3-M2: the recorder's run is read before the ELA wait.
        ela = FakeEla(self.log, on_arm=self.ela_triggers())

        def wait_done(timeout=10.0):
            self.t.other_controller_arms(base=0x4000)
            self.t.finish(2048, trig_idx=2000)
            return True
        ela.wait_done = wait_done
        res, eres = self.rec.capture_with_ela(self.cfg, ela, self.ecfg, read_ela=True,
                                              pre=1, post=1)
        self.assertEqual((res.trig_idx, res.run["base"]), (2989, 0))
        self.assertEqual(res.run["gen"], self.rec.run.gen)
        self.assertIsNotNone(eres)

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
            if addr == 0x88:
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
            if addr == 0x88:
                self.t.flushing()
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "stopped waiting for its trigger"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.assertNotIn("ela arm", self.log)

    def test_a_run_triggered_before_the_ela_arm_is_an_error(self):
        orig = self.t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x88:
                self.t.status = ST_BUSY | ST_TRIG
        self.t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "triggered before the ELA"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.assertEqual(self.log[-1], "dcb ABORT")

    def test_no_trigger_after_the_deadline(self):
        # M2: the poll wakes late, past both the force time and the deadline.
        run = self.rec.start(DeepCaptureConfig(base=0, size=0x1000, posttrigger=10))
        late = replace(run, arm_time=time.monotonic() - 1.0)
        ended, forced = self.rec.wait_run(0.01, run=late, force_trigger_after=0.005)
        self.assertEqual((ended, forced), (False, None))
        self.assertEqual(trig_cmds(self.t), [])

    def test_the_waits_count_from_the_arm(self):
        run = self.rec.start(self.cfg)
        t0 = time.monotonic()
        late = replace(run, arm_time=t0 - 60.0)
        self.assertEqual(self.rec.wait_run(30.0, run=late), (False, None))
        self.assertLess(time.monotonic() - t0, 10.0)

    def test_a_ring_full_after_the_deadline_is_a_timeout(self):
        orig_r = self.t.read_reg
        t_arm = {}
        orig_w = self.t.write_reg

        def write(addr, value):
            orig_w(addr, value)
            if addr == 0x88:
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
        self.t.other_controller_arms()
        seen = self.t.run["gen"]
        self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg, abort_running=True)
        self.assertEqual([(a, v) for a, v in self.t.writes if a in (0x04, 0x8C)],
                         [(0x8C, seen)])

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


def raised_with_notes(test, exc_type, fn):
    """Run *fn*, which must raise *exc_type*: its text, its notes, and on
    Python 3.10 (no notes) the warnings that stand in for them."""
    with warnings.catch_warnings(record=True) as warned:
        warnings.simplefilter("always")
        with test.assertRaises(exc_type) as cm:
            fn()
    return " ".join([str(cm.exception), *getattr(cm.exception, "__notes__", []),
                     *(str(w.message) for w in warned)])


class ExclusivityTests(unittest.TestCase):
    """Round 3: SEQ, OWNER and the conditional commands make each session's
    ARM, commands and results its own, whatever other controllers do."""

    setUp = PairedTests.setUp
    ela_triggers = PairedTests.ela_triggers

    def second_session(self):
        rec = DeepCapture(self.t, axi=self.m)
        rec.attach()
        return rec

    def test_two_sessions_racing_to_arm_get_one_run(self):
        # Session B arms between A's look and A's ARM_IF.
        b = self.second_session()
        cfg_b = DeepCaptureConfig(base=0x4000, size=0x1000, posttrigger=5)

        def b_first(addr, value):
            if addr == 0x88:
                self.t.before_write = None
                b.start(cfg_b)
        self.t.before_write = b_first
        with self.assertRaisesRegex(DeepCaptureError, "another controller"):
            self.rec.start(self.cfg)
        self.assertIsNone(self.rec.run)
        self.assertEqual((b.run.gen, b.run.owner), (self.t.run["gen"], self.t.run["owner"]))
        self.assertEqual(self.t.run["base"], 0x4000)
        self.assertEqual(self.t.cmds, ["ARM_IF", "ARM_IF"])   # B's taken, A's refused

    def test_same_settings_still_one_owner(self):
        # B writes the very same settings, and its OWNER, after A's look:
        # A's ARM_IF is refused, A looks again (its own OWNER, the SEQ that
        # write made) and arms; B's look would now see A's OWNER.
        b = self.second_session()

        def b_writes(addr, value):
            if addr == 0x88:
                self.t.before_write = None
                b.configure(self.cfg)
                b._wr(0x80, 0xB0B)
        self.t.before_write = b_writes
        run = self.rec.start(self.cfg)
        self.assertEqual(self.t.cmds, ["ARM_IF", "ARM_IF"])
        self.assertEqual((run.gen, run.owner), (self.t.run["gen"], self.t.run["owner"]))
        self.assertNotEqual(run.owner, 0xB0B)

    def test_an_equal_owner_nonce_cannot_be_taken_for_this_one(self):
        # R4-M2: B writes the same OWNER nonce between A's OWNER write and
        # A's look; the look's SEQ is not the one A's write made: A writes
        # its OWNER again rather than arm on B's.
        nonces = iter([0x1234, 0x5678])
        orig = dcb.secrets.randbits
        dcb.secrets.randbits = lambda n: next(nonces)
        try:
            def b_same(addr, value):
                if addr == 0x80 and value == 0x1234:
                    self.t.before_write = None
                    orig_w(0x80, 0x1234)              # B's write, after A's
            orig_w = self.t.write_reg
            seen = []

            def write(addr, value):
                seen.append((addr, value))
                orig_w(addr, value)
                if self.t.before_write:
                    self.t.before_write(addr, value)
            self.t.before_write = b_same
            self.t.write_reg = write
            run = self.rec.start(self.cfg)
        finally:
            dcb.secrets.randbits = orig
        self.assertEqual(run.owner, 0x5678)
        self.assertEqual([v for a, v in seen if a == 0x88], [run.gen - 1])

    def test_settings_rewritten_unchanged_do_not_stop_the_arm(self):
        # Another session rewrites the same values (no ARM, no OWNER): the
        # first ARM_IF is refused, the second, at the new SEQ, launches.
        b = self.second_session()

        def b_writes(addr, value):
            if addr == 0x88:
                self.t.before_write = None
                b.configure(self.cfg)
        self.t.before_write = b_writes
        run = self.rec.start(self.cfg)
        self.assertEqual(self.t.cmds, ["ARM_IF", "ARM_IF"])
        self.assertEqual(run.gen, self.t.run["gen"])

    def test_a_refused_arm_keeps_the_run_this_session_owns(self):
        # R3-H1
        run = self.rec.start(self.cfg)
        with self.assertRaisesRegex(DeepCaptureError, "in progress"):
            self.rec.start(self.cfg)
        self.assertIs(self.rec.run, run)

        # Settings changed by another controller refuse the next ARM: the
        # session still holds its ended run.
        self.t.finish(10)

        def foreign(addr, value):
            if addr == 0x30:
                self.t.before_write = None
                self.t.other_controller_writes(0x28, 99)
        self.t.before_write = foreign
        with self.assertRaisesRegex(DeepCaptureError, "nothing was armed"):
            self.rec.start(self.cfg)
        self.assertIs(self.rec.run, run)
        self.assertEqual(self.rec.results(run=run).run["gen"], run.gen)

    def test_the_abort_running_abort_never_ends_a_replacement(self):
        # R3-H2: the run seen ends, and another controller arms a new one,
        # between the look and the ABORT_IF.
        self.t.other_controller_arms()

        def replaced(addr, value):
            if addr == 0x8C:
                self.t.before_write = None
                self.t.finish(10)
                self.t.other_controller_arms(base=0x4000)
        self.t.before_write = replaced
        with self.assertRaisesRegex(DeepCaptureError, "left alone"):
            self.rec.start(self.cfg, abort_running=True)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)
        self.assertEqual(self.t.run["base"], 0x4000)
        self.assertEqual(arm_cmds(self.t), [])

    def test_results_are_never_torn_between_two_runs(self):
        # R3-H3: another run is armed and ends while the results are read.
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)

        def rearm(addr):
            if addr == 0x48:
                self.t.after_read = None
                self.t.other_controller_arms(base=0x4000)
                self.t.finish(2048, trig_idx=2000)
        self.t.after_read = rearm
        res = self.rec.results()
        self.assertEqual((res.end_idx, res.trig_idx, res.run["base"]), (2048, 2000, 0x4000))
        self.assertEqual(res.armed_with, {})
        self.t.after_read = rearm
        self.t.run = dict(self.t.run, gen=run.gen, owner=run.owner, base=0)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.results(run=run)

    def test_a_snapshot_that_never_settles_gives_up(self):
        def busy_seq(addr):
            if addr == 0x7C:
                self.t.seq += 1
        self.t.after_read = busy_seq
        with self.assertRaisesRegex(DeepCaptureError, "kept changing"):
            self.rec.run_settings()

    def test_a_stale_handle_acts_on_nothing(self):
        # R3-H4: a thread holding the first run while the session re-arms.
        run1 = self.rec.start(self.cfg)
        self.t.finish(10)
        run2 = self.rec.start(self.cfg)
        self.assertNotEqual(run1.gen, run2.gen)
        self.t.cmds.clear()
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.force_trigger(run=run1)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.abort(run=run1)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.wait_run(1.0, run=run1, force_trigger_after=0)
        self.assertEqual(self.t.cmds, [])
        self.assertEqual(self.t.status & (ST_BUSY | ST_ARMED), ST_BUSY | ST_ARMED)
        # The second run's end is not the first's.
        self.t.finish(20)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.wait_run(1.0, run=run1)
        self.assertEqual(self.rec.wait_run(1.0, run=run2), (True, None))

    def test_the_gen_is_the_seq_plus_one_and_never_repeats(self):
        # R3-H5: 32 bits, one per ARM.
        gens = set()
        for _ in range(5):
            run = self.rec.start(self.cfg)
            self.assertEqual(run.gen, [v for a, v in self.t.writes if a == 0x88][-1] + 1)
            gens.add(run.gen)
            self.rec.abort()
        self.assertEqual(len(gens), 5)

    def test_a_dropped_command_is_written_again(self):
        # R3-M4: another controller's command in flight drops ours, and its
        # answer clears cmd_rejected: the state, not the flag, decides.
        run = self.rec.start(self.cfg)
        orig = self.t.write_reg
        dropped = []

        def drop_first(addr, value):
            if addr in (0x8C, 0x90) and addr not in dropped:
                dropped.append(addr)        # as the core does while one is pending
                self.t.status |= ST_REJECT
                return
            orig(addr, value)
        self.t.write_reg = drop_first
        self.assertTrue(self.rec.force_trigger(run=run))
        self.assertTrue(self.t.status & ST_TRIG)
        self.rec.abort(run=run)
        self.assertTrue(self.t.status & ST_ABORT)
        self.assertEqual(dropped, [0x90, 0x8C])

    def test_a_trigger_in_the_end_flags_gap_is_not_an_error(self):
        # busy falls a moment before done: wait for done, write nothing.
        run = self.rec.start(self.cfg)
        self.t.status = ST_FULL
        orig = self.t.read_reg
        state = {"n": 3}

        def read(addr):
            if addr == 0x08 and state["n"]:
                state["n"] -= 1
                if not state["n"]:
                    self.t.finish(100, trig_idx=89)
            return orig(addr)
        self.t.read_reg = read
        self.t.cmds.clear()
        self.assertFalse(self.rec.force_trigger(run=run))
        self.assertEqual(self.t.cmds, [])

    def test_a_trigger_that_never_takes_is_an_error(self):
        run = self.rec.start(self.cfg)
        orig = self.t.write_reg
        self.t.write_reg = lambda a, v: None if a == 0x90 else orig(a, v)
        with self.assertRaisesRegex(DeepCaptureError, "did not trigger"):
            self.rec.force_trigger(run=run, timeout=0.05)

    def test_a_forced_trigger_never_taken_in_wait_run_is_an_error(self):
        # Written and refused until its window closed: not "too late".
        run = self.rec.start(self.cfg)
        orig = self.t.write_reg

        def refuse(addr, value):
            if addr == 0x90:
                self.t.status |= ST_REJECT     # dropped: a command in flight
            else:
                orig(addr, value)
        self.t.write_reg = refuse
        late = replace(run, arm_time=time.monotonic() - 0.99)
        with self.assertRaisesRegex(DeepCaptureError, "TRIGGER refused: the run did not trigger"):
            self.rec.wait_run(1.0, run=late, force_trigger_after=0.98)

    def test_the_forced_trigger_never_waits_past_the_deadline(self):
        # R3-M1: the TRIGGER gets what is left before the deadline, no floor.
        run = self.rec.start(self.cfg)
        seen = []
        orig = self.rec._trigger_if

        def trig(r, deadline, **kw):
            seen.append(deadline - time.monotonic())
            return orig(r, deadline, **kw)
        self.rec._trigger_if = trig
        late = replace(run, arm_time=time.monotonic() - 0.095)
        self.rec.wait_run(0.1, run=late, force_trigger_after=0.09)
        self.assertEqual(len(seen), 1)
        self.assertLess(seen[0], 0.006)       # no 0.05 s floor

    def test_no_trigger_is_written_once_the_deadline_passed(self):
        # R4-M4: the checks before the TRIGGER_IF use up what was left.
        run = self.rec.start(self.cfg)
        reads = {"n": 0}

        def slow(addr):
            if addr == 0x84:
                reads["n"] += 1
                if reads["n"] == 2:            # the trigger's own check
                    time.sleep(0.03)
        self.t.after_read = slow
        self.t.cmds.clear()
        late = replace(run, arm_time=time.monotonic() - 0.035)
        self.assertEqual(self.rec.wait_run(0.05, run=late, force_trigger_after=0.03),
                         (False, None))
        self.assertEqual(self.t.cmds, [])

    def test_start_aborts_a_run_whose_answer_was_lost(self):
        # R3-M3: unpaired start, the ARM taken but its answer lost.
        for exc in (OSError("link"), KeyboardInterrupt()):
            with self.subTest(exc=type(exc).__name__):
                self.rec, self.t, self.m = make()
                RunGenTests.interrupt_after_arm(self, exc)
                text = raised_with_notes(
                    self, type(exc) if isinstance(exc, KeyboardInterrupt)
                    else DeepCaptureError, lambda: self.rec.start(self.cfg))
                self.assertIn("aborted", text)
                self.assertTrue(self.t.status & ST_ABORT)
                self.assertIsNone(self.rec.run)

    def test_ctrl_c_in_the_ring_fill_keeps_the_abort_note(self):
        # R3-M3: the abandon's outcome reaches the user after Ctrl-C.
        orig = self.t.read_reg
        state = {"n": 0}

        def read(addr):
            if addr == 0x08 and self.t.status & ST_BUSY:
                state["n"] += 1
                if state["n"] == 6:
                    raise KeyboardInterrupt
            return orig(addr)
        self.t.read_reg = read
        text = raised_with_notes(self, KeyboardInterrupt, lambda: self.rec.arm_with_ela(
            self.cfg, FakeEla(self.log), self.ecfg, wait_full=True))
        self.assertIn("aborted", text)
        self.assertTrue(self.t.status & ST_ABORT)

    def test_the_end_flags_before_done_are_a_run_that_ended(self):
        # Publication gap: busy falls a moment before done.
        orig_w, orig_r = self.t.write_reg, self.t.read_reg
        state = {"gap": 0}

        def write(addr, value):
            orig_w(addr, value)
            if addr == 0x88:
                self.t.status = ST_FULL | ST_OVF
                state["gap"] = 5      # past the ARM's answer and its check

        def read(addr):
            if addr == 0x08 and state["gap"]:
                state["gap"] -= 1
                if not state["gap"]:
                    self.t.finish(2048, flags=ST_OVF)
            return orig_r(addr)
        self.t.write_reg, self.t.read_reg = write, read
        with self.assertRaisesRegex(RunEndedError, "overflow"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)

    def test_a_ring_seen_full_only_after_the_deadline_is_a_timeout(self):
        # R3-M1: the fill wait's deadline is checked before ring_full.
        orig = self.t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x88:
                self.t.status |= ST_FULL
                time.sleep(0.05)      # past the deadline (coarse clocks too)
        self.t.write_reg = write
        with self.assertRaisesRegex(TimeoutError, "did not fill"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg,
                                  wait_full=True, timeout=0.01)
        self.assertNotIn("ela arm", self.log)

    def test_run_state_says_whose_run_it_is(self):
        run = self.rec.start(self.cfg)
        self.assertIn("still going", self.rec.run_state(run))
        self.t.finish(10)
        self.assertIn("has ended", self.rec.run_state(run))
        self.t.other_controller_arms()
        self.assertIn("another run", self.rec.run_state(run))
        self.assertNotIn("still going", self.rec.run_state(run))

    def test_the_result_appends_its_new_fields(self):
        names = [f.name for f in fields(dcb.DeepCaptureResult)]
        self.assertEqual(names[-3:], ["armed_with", "run", "session"])


class ChainLockTests(unittest.TestCase):
    """The scan chain is locked from the settings to the ARM, never longer."""

    def setUp(self):
        self.t = LockingRecorder()
        self.m = FakeMemory()
        self.rec = DeepCapture(self.t, axi=self.m)
        self.rec.connect()
        self.cfg = DeepCaptureConfig(base=0, size=0x1000, posttrigger=10)

    def test_start_locks_the_settings_through_the_arm(self):
        self.rec.start(self.cfg)
        log = self.t.lock_log
        self.assertEqual((log[0], log[-1]), ("lock", "unlock"))
        self.assertTrue(all(w.endswith("*") for w in log[1:-1]), log)
        self.assertIn("w88*", log)

    def test_the_ring_fill_and_the_ela_arm_are_unlocked(self):
        locked = []
        ela = FakeEla([], on_arm=lambda: locked.append(self.t.chain_locked))
        orig = self.t.read_reg

        def read(addr):
            if addr == 0x08 and self.t.status & ST_BUSY:
                locked.append(self.t.chain_locked)
                self.t.status |= ST_FULL
            return orig(addr)
        self.t.read_reg = read
        self.rec.arm_with_ela(self.cfg, ela, CaptureConfig(
            pretrigger=0, posttrigger=0, sample_width=16, depth=1024,
            trigger=TriggerConfig("value_match", 0x1234, 0xFFFF)), wait_full=True)
        self.assertTrue(locked)
        # Reads under the lock come from the ARM's own checks; the fill
        # wait and the ELA's arm come after the unlock.
        self.assertFalse(locked[-1])
        self.assertFalse(self.t.chain_locked)

    def test_the_abort_running_wait_is_not_under_the_lock(self):
        self.t.other_controller_arms()
        self.rec.start(self.cfg, abort_running=True)
        log = self.t.lock_log
        self.assertIn("w8C", log)                       # the abort, unlocked
        self.assertLess(log.index("w8C"), log.index("lock"))
        self.assertEqual(log.count("lock"), 1)
        self.assertIn("w88*", log)

    def test_a_run_armed_after_the_abort_is_refused_not_aborted(self):
        self.t.other_controller_arms()
        orig = self.t.jtag_lock

        def lock(timeout_ms=5000):
            self.t.other_controller_arms(base=0x4000)
            orig(timeout_ms)
        self.t.jtag_lock = lock
        with self.assertRaisesRegex(DeepCaptureError, "in progress"):
            self.rec.start(self.cfg, abort_running=True)
        self.assertEqual(self.t.cmds.count("ABORT_IF"), 1)
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)
        self.assertFalse(self.t.chain_locked)

    def test_a_refused_lock_writes_nothing(self):
        def refuse(timeout_ms=5000):
            raise RuntimeError("xsdb: jtag lock failed")
        self.t.jtag_lock = refuse
        self.t.writes.clear()
        with self.assertRaisesRegex(DeepCaptureError, "another JTAG client"):
            self.rec.start(self.cfg)
        self.assertEqual(self.t.writes, [])


class SidecarTests(unittest.TestCase):
    def test_the_clash_check_names_the_sidecar_the_writer_writes(self):
        # R3-M5: --out cap.bin/ writes cap.bin.json.
        import argparse
        with tempfile.TemporaryDirectory() as d:
            out = str(Path(d) / "cap.bin") + "/"
            args = argparse.Namespace(out=out, format=None,
                                      ela_out=str(Path(d) / "cap.bin.json"))
            self.assertEqual(dcb.sidecar_path(out), Path(d) / "cap.bin.json")
            self.assertIn("metadata file", cli._dcb_out_clash(args))


class Round4Tests(unittest.TestCase):
    """Astra round 4: what this session may claim as its own run."""

    setUp = PairedTests.setUp
    ela_triggers = PairedTests.ela_triggers

    def test_an_arm_the_capture_side_refused_is_not_a_run(self):
        # R4-H1: RUN_GEN and RUN_OWNER name it, but the capture side
        # refused it (a reset, or too little ALIGN history).
        self.t.nack_next_arm = True
        with self.assertRaisesRegex(DeepCaptureError,
                                    "refused by the capture side.*nothing was armed"):
            self.rec.start(self.cfg)
        self.assertIsNone(self.rec.run)
        self.assertEqual(self.t.cmds, ["ARM_IF"])          # nothing to abort

    def test_ctrl_c_right_after_the_arm_write_aborts(self):
        # R4-H2: the transport delivered the ARM_IF, then raised.
        orig = self.t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x88:
                self.t.write_reg = orig
                raise KeyboardInterrupt
        self.t.write_reg = write
        text = raised_with_notes(self, KeyboardInterrupt, lambda: self.rec.start(self.cfg))
        self.assertIn("aborted", text)
        self.assertTrue(self.t.status & ST_ABORT)
        self.assertIsNone(self.rec.run)

    def locking(self, fail_unlock):
        t = LockingRecorder()
        rec = DeepCapture(t, axi=FakeMemory())
        rec.connect()
        if fail_unlock:
            def unlock():
                t.chain_locked = False
                raise RuntimeError("xsdb: jtag unlock failed")
            t.jtag_unlock = unlock
        return rec, t

    def test_an_unlock_that_fails_after_the_arm_aborts(self):
        rec, t = self.locking(True)
        with self.assertRaisesRegex(DeepCaptureError, "unlock failed.*aborted"):
            rec.start(self.cfg)
        self.assertTrue(t.status & ST_ABORT)
        self.assertIsNone(rec.run)

    def test_an_unlock_failure_does_not_hide_the_error(self):
        rec, t = self.locking(True)
        t.other_controller_arms()
        text = raised_with_notes(self, DeepCaptureError, lambda: rec.start(self.cfg))
        self.assertIn("in progress", text)
        self.assertIn("unlock", text)

    def test_the_abort_an_arm_failure_calls_for_runs_unlocked(self):
        rec, t = self.locking(False)
        orig = t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x88:
                t.write_reg = orig
                raise OSError("link lost after the write")
        t.write_reg = write
        with self.assertRaisesRegex(DeepCaptureError, "link lost.*aborted"):
            rec.start(self.cfg)
        self.assertIn("w8C", t.lock_log)           # ABORT_IF, not under the lock
        self.assertNotIn("w8C*", t.lock_log)

    def test_a_handle_from_an_earlier_connection_is_refused(self):
        # R4-H3: a reloaded bitstream may name a new run with the same gen.
        run = self.rec.start(self.cfg)
        self.rec.attach()                          # reconnect
        self.t.cmds.clear()
        for act in (lambda: self.rec.abort(run=run),
                    lambda: self.rec.force_trigger(run=run),
                    lambda: self.rec.wait_run(1.0, run=run),
                    lambda: self.rec.results(run=run)):
            with self.assertRaisesRegex(DeepCaptureError, "earlier connection"):
                act()
        self.assertIn("earlier connection", self.rec.abandon(run))
        self.assertEqual(self.t.cmds, [])

    def test_a_handle_is_refused_after_connect_and_by_another_instance(self):
        run = self.rec.start(self.cfg)
        other = DeepCapture(self.t, axi=self.m)        # same core, no attach
        made = DeepCaptureRun(gen=run.gen, owner=run.owner, arm_time=0.0)
        for handle in (run, made):
            with self.assertRaisesRegex(DeepCaptureError, "earlier connection"):
                other.abort(run=handle)
        other.connect()
        with self.assertRaisesRegex(DeepCaptureError, "earlier connection"):
            other.abort(run=run)
        self.rec.connect()                             # reconnect
        with self.assertRaisesRegex(DeepCaptureError, "earlier connection"):
            self.rec.abort(run=run)
        with self.assertRaisesRegex(DeepCaptureError, "earlier connection"):
            self.rec.abort(run=made)                   # a hand-made handle
        self.assertEqual(self.t.cmds, ["ARM_IF"])

    def test_a_run_with_this_gen_but_another_owner_is_not_ours(self):
        run = self.rec.start(self.cfg)
        self.t.run = dict(self.t.run, owner=run.owner ^ 1)
        self.t.cmds.clear()
        for act in (lambda: self.rec.abort(run=run),
                    lambda: self.rec.force_trigger(run=run),
                    lambda: self.rec.wait_run(1.0, run=run)):
            with self.assertRaisesRegex(DeepCaptureError, "RUN_OWNER"):
                act()
        self.assertEqual(self.t.cmds, [])
        self.t.finish(10)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.results(run=run)

    def test_the_status_report_is_one_run(self):
        # R4-H4: run B is armed and ends while the report is read.
        self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)

        def rearm(addr):
            if addr == 0x48:
                self.t.after_read = None
                self.t.other_controller_arms(base=0x4000)
                self.t.finish(2048)
        self.t.after_read = rearm
        rep = self.rec.status_report()
        self.assertEqual(rep["run"]["base"], 0x4000)
        self.assertEqual(rep["result"].end_idx, 2048)
        self.assertIsNone(rep["result"].trig_idx)
        self.assertFalse(rep["status"] & ST_TRIG)

    def test_a_launched_arm_replaced_before_its_check_is_not_nothing(self):
        # R4-M1: our ARM ran and ended; another controller armed before
        # the check: not "nothing was armed", and its run is left alone.
        orig = self.t.write_reg

        def write(addr, value):
            orig(addr, value)
            if addr == 0x88:
                self.t.write_reg = orig
                self.t.finish(10)
                self.t.other_controller_arms(base=0x4000)
        self.t.write_reg = write
        with self.assertRaises(DeepCaptureError) as cm:
            self.rec.start(self.cfg)
        self.assertNotIn("nothing was armed", str(cm.exception))
        self.assertIn("replaced", str(cm.exception))
        self.assertEqual(self.t.cmds, ["ARM_IF"])
        self.assertEqual(self.t.status & (ST_BUSY | ST_ABORT), ST_BUSY)

    def test_seq_about_to_wrap_never_gives_gen_zero(self):
        # R4-M3: the OWNER write takes SEQ to 0xFFFFFFFE (gen 0xFFFFFFFF)
        # or to 0xFFFFFFFF, where the core refuses ARM (gen 0): the host
        # writes OWNER again rather than an ARM the core would refuse.
        self.rec.configure(self.cfg)
        for seq, gen in ((0xFFFF_FFFD, 0xFFFF_FFFF), (0xFFFF_FFFE, 1)):
            with self.subTest(seq=hex(seq)):
                self.t.status = 0
                self.t.seq = seq
                run = self.rec.arm()
                self.assertEqual((run.gen, self.t.run["gen"]), (gen, gen))
        self.assertNotIn((0x88, 0xFFFF_FFFF), self.t.writes)
        self.assertFalse(self.t.status & ST_REJECT)

    def test_timeouts_must_be_finite(self):
        # R4-M5
        for bad in (float("nan"), float("inf"), -1.0):
            with self.subTest(bad=bad):
                for call in (lambda: self.rec.arm(timeout=bad),
                             lambda: self.rec.wait_done(timeout=bad),
                             lambda: self.rec.wait_done(1.0, poll_interval=bad),
                             lambda: self.rec.abort(timeout=bad),
                             lambda: self.rec.force_trigger(timeout=bad),
                             lambda: self.rec.trigger(timeout=bad),
                             lambda: self.rec.wait_run(1.0, poll_interval=bad),
                             lambda: self.rec.arm_with_ela(self.cfg, FakeEla(self.log),
                                                           self.ecfg, timeout=bad)):
                    with self.assertRaises(ValueError):
                        call()
        self.assertEqual(self.t.cmds, [])

    def test_the_abort_running_abort_is_written_again_when_dropped(self):
        # R4-M6: a command in flight drops the first ABORT_IF.
        self.t.other_controller_arms()
        orig = self.t.write_reg
        dropped = []

        def drop_first(addr, value):
            if addr == 0x8C and not dropped:
                dropped.append(value)
                self.t.status |= ST_REJECT
                return
            orig(addr, value)
        self.t.write_reg = drop_first
        run = self.rec.start(self.cfg, abort_running=True)
        self.assertEqual(len(dropped), 1)
        self.assertEqual(self.t.cmds, ["ABORT_IF", "ARM_IF"])
        self.assertIs(self.rec.run, run)

    def test_a_run_that_ends_during_the_abandon_is_not_called_aborted(self):
        run = self.rec.start(self.cfg)
        orig = self.t.write_reg

        def ends_first(addr, value):
            if addr == 0x8C:
                self.t.write_reg = orig
                self.t.finish(50)                  # ended by itself
            orig(addr, value)
        self.t.write_reg = ends_first
        self.assertIn("ended by itself", self.rec.abandon(run))

    def test_the_paired_status_is_this_runs(self):
        # R4-M7: our run ends and another starts during the ELA's arm.
        def replaced():
            self.t.finish(10)
            self.t.other_controller_arms(base=0x4000)
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=replaced), self.ecfg)

    def test_an_early_end_then_a_new_run_is_not_this_ones(self):
        # R4-M7: the run ends before the ELA's arm, and another controller
        # arms before its end is read: not this run's RunEndedError.
        acc, wait_end = self.rec._accepted, self.rec._wait_end

        def accepted(run, st):
            st = acc(run, st)
            self.t.finish(100, flags=ST_OVF)
            return st

        def ended_then_rearmed(gen, timeout):
            end = wait_end(gen, timeout)
            self.t.other_controller_arms(base=0x4000)
            return end
        self.rec._accepted = accepted
        self.rec._wait_end = ended_then_rearmed
        with self.assertRaises(DeepCaptureError) as cm:
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)
        self.assertNotIsInstance(cm.exception, RunEndedError)
        self.assertIn("another run", str(cm.exception))

    def test_a_run_replaced_during_the_wait_is_not_waited_for(self):
        # Another controller's run starts and ends while this one is waited
        # for: wait_run must not report that run's end as this one's.
        run = self.rec.start(self.cfg)
        orig = self.t.read_reg
        state = {"n": 6}

        def read(addr):
            if addr == 0x08 and state["n"]:
                state["n"] -= 1
                if not state["n"]:
                    self.t.finish(10)
                    self.t.other_controller_arms(base=0x4000)
                    self.t.finish(20)
            return orig(addr)
        self.t.read_reg = read
        with self.assertRaisesRegex(DeepCaptureError, "another run"):
            self.rec.wait_run(1.0, run=run)

    def test_an_end_in_the_flags_gap_before_the_ela_is_a_run_end(self):
        # The run overflows before the ELA's arm, and busy falls a moment
        # before done: still this run's end, not an error.
        acc, orig = self.rec._accepted, self.t.read_reg
        state = {"n": 0}

        def accepted(run, st):
            st = acc(run, st)
            self.t.status = ST_FULL | ST_OVF          # flushed, done not yet out
            state["n"] = 3
            return st

        def read(addr):
            if addr == 0x08 and state["n"]:
                state["n"] -= 1
                if not state["n"]:
                    self.t.finish(2048, flags=ST_OVF)
            return orig(addr)
        self.rec._accepted = accepted
        self.t.read_reg = read
        with self.assertRaisesRegex(RunEndedError, "overflow"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log), self.ecfg)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_make_transport", return_value=self.t), \
                mock.patch.object(cli, "EjtagAxiController", return_value=self.m), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = cli.main(["--no-broker", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_the_cli_takes_align_from_the_arm_not_a_new_read(self):
        # R4-H5: a register read between the ARM and the force could fail.
        with mock.patch.object(DeepCapture, "run_settings",
                               side_effect=DeepCaptureError("kept changing")), \
                tempfile.TemporaryDirectory() as d:
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--no-trigger-in", "--force-trigger-after", "0", "--timeout", "0.2",
                "--out", str(Path(d) / "c.bin"))
        self.assertIn("ALIGN 3, run", out)
        self.assertIn("TRIGGER_IF", self.t.cmds)

    def test_a_failed_wait_in_the_cli_aborts_the_run(self):
        # R4-H5: an error between the ARM and the run's end ends the run.
        with mock.patch.object(DeepCapture, "wait_run",
                               side_effect=DeepCaptureError("kept changing")), \
                tempfile.TemporaryDirectory() as d:
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--out", str(Path(d) / "c.bin"))
        self.assertEqual(rc, 1)
        self.assertRegex(err, "kept changing.*aborted")
        self.assertTrue(self.t.status & ST_ABORT)

    def test_a_failed_print_after_the_arm_aborts_the_run(self):
        class Broken(io.StringIO):
            def write(self, text):
                if "armed" in text:
                    raise BrokenPipeError("stdout closed")
                return super().write(text)
        err = io.StringIO()
        with mock.patch.object(cli, "_make_transport", return_value=self.t), \
                mock.patch.object(cli, "EjtagAxiController", return_value=self.m), \
                mock.patch("sys.stdout", Broken()), mock.patch("sys.stderr", err), \
                tempfile.TemporaryDirectory() as d:
            rc = cli.main(["--no-broker", "dcb-capture", "--base", "0", "--size", "0x1000",
                           "--posttrigger", "10", "--out", str(Path(d) / "c.bin")])
        self.assertEqual(rc, 1)
        self.assertRegex(err.getvalue(), "stdout closed.*aborted")
        self.assertTrue(self.t.status & ST_ABORT)

    def test_dcb_read_refuses_an_endless_timeout(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--no-broker", "dcb-read", "--timeout", "inf", "--out", "x.bin"])


class Round5Tests(unittest.TestCase):
    """Astra round 5: identity through each write, settings traffic,
    the chain lock, RUN_GEN aliasing, deadlines, resets."""

    setUp = PairedTests.setUp

    def free_run(self):
        """A run nothing triggers but a forced TRIGGER."""
        return self.rec.start(DeepCaptureConfig(base=0, size=0x1000, posttrigger=10,
                                                trigger_in=False))

    def test_a_reattach_between_two_trigger_writes_stops_the_second(self):
        # R5-H1: the first TRIGGER_IF is dropped; while this thread sleeps
        # before the next, another reloads the bitstream, attaches, and a
        # run with this gen (another owner) starts.  The check under the
        # lock, right before the write, must see it.
        run = self.free_run()
        orig_before = self.t.before_write

        def drop(addr, value):
            if addr == 0x90:
                self.t.before_write = orig_before
                self.t.status = ST_BUSY             # not armed: refused
        self.t.before_write = drop
        real_sleep, state = time.sleep, {"done": False}

        def sleep(sec):
            if not state["done"]:
                state["done"] = True
                self.rec.attach()
                self.t.run = dict(self.t.run, owner=0x5EED)
                self.t.status = ST_BUSY | ST_ARMED
            real_sleep(sec)
        with mock.patch.object(dcb.time, "sleep", sleep), \
                self.assertRaisesRegex(DeepCaptureError, "earlier connection"):
            self.rec.force_trigger(run=run)
        self.assertTrue(state["done"])
        self.assertEqual(self.t.cmds.count("TRIGGER_IF"), 1)

    def test_attach_waits_for_a_guarded_write_on_another_thread(self):
        entered, release, order = threading.Event(), threading.Event(), []

        def hold():
            with self.rec._mu:
                entered.set()
                release.wait(2)
                order.append("write")
        self.rec._forget_run = lambda: None    # attach's own lock only
        th = threading.Thread(target=hold)
        th.start()
        entered.wait(2)
        at = threading.Thread(target=lambda: (self.rec.attach(), order.append("attach")))
        at.start()
        time.sleep(0.05)
        release.set()
        th.join(2)
        at.join(2)
        self.assertEqual(order, ["write", "attach"])

    def test_connect_waits_for_a_guarded_write_on_another_thread(self):
        entered, release, order = threading.Event(), threading.Event(), []
        orig = self.t.connect
        self.t.connect = lambda: (order.append("connect"), orig())

        def hold():
            with self.rec._mu:
                entered.set()
                release.wait(2)
                order.append("write")
        th = threading.Thread(target=hold)
        th.start()
        entered.wait(2)
        ct = threading.Thread(target=self.rec.connect)
        ct.start()
        time.sleep(0.05)
        release.set()
        th.join(2)
        ct.join(2)
        self.assertEqual(order, ["write", "connect"])

    def finished(self):
        run = self.rec.start(self.cfg)
        self.m.fill_ring(0, 0x1000, 2, 100, 0xFFFF)
        self.t.finish(100, trig_idx=89)
        return run

    def test_a_reattach_during_readback_is_caught(self):
        run = self.finished()
        orig = self.rec.read_samples

        def read(*a, **kw):
            out = orig(*a, **kw)
            self.rec.attach()
            return out
        self.rec.read_samples = read
        with self.assertRaisesRegex(DeepCaptureError, "attached again"):
            self.rec.read_result(run=run)

    def test_a_replacement_with_this_gen_during_readback_is_caught(self):
        run = self.finished()
        orig = self.rec.read_samples

        def read(*a, **kw):
            out = orig(*a, **kw)
            self.t.run = dict(self.t.run, owner=run.owner ^ 1)   # reloaded, re-run
            return out
        self.rec.read_samples = read
        with self.assertRaisesRegex(DeepCaptureError, "re-armed or reset"):
            self.rec.read_result(run=run)

    def test_settings_traffic_cannot_strand_a_run(self):
        # R5-H2: another controller writes settings without pause.
        run = self.free_run()
        self.t.after_read = lambda addr: (self.t.other_controller_writes()
                                          if addr == 0x7C else None)
        self.assertEqual(self.rec.wait_run(0.05, run=run), (False, None))
        self.assertIn("aborted", self.rec.abandon(run))
        self.assertTrue(self.t.status & ST_ABORT)

    def locking(self):
        t = LockingRecorder()
        rec = DeepCapture(t, axi=FakeMemory())
        rec.connect()
        return rec, t

    def test_an_interrupted_lock_is_released(self):
        # R5-H3: hw_server granted the lock, then Ctrl-C hit the reply wait.
        rec, t = self.locking()
        orig = t.jtag_lock

        def lock(timeout_ms=5000):
            orig(timeout_ms)
            raise KeyboardInterrupt
        t.jtag_lock = lock
        with self.assertRaises(KeyboardInterrupt):
            rec.start(self.cfg)
        self.assertFalse(t.chain_locked)
        self.assertEqual(t.lock_log[-1], "unlock")
        self.assertEqual(t.cmds, [])

    def test_an_interrupted_unlock_does_not_hide_the_error(self):
        rec, t = self.locking()
        t.other_controller_arms()

        def unlock():
            t.chain_locked = False
            raise KeyboardInterrupt
        t.jtag_unlock = unlock
        text = raised_with_notes(self, DeepCaptureError, lambda: rec.start(self.cfg))
        self.assertIn("in progress", text)
        self.assertIn("KeyboardInterrupt", text)

    def test_no_arm_is_named_like_the_last_run(self):
        # R5-M1: after a SEQ wrap the next RUN_GEN may equal the last one's.
        self.rec.configure(self.cfg)
        s = self.t.seq
        self.t.run = dict(self.t.run, gen=(s + 2) & 0xFFFFFFFF)
        self.t.status = ST_DONE
        run = self.rec.arm()
        self.assertEqual(run.gen, (s + 3) & 0xFFFFFFFF)
        self.assertEqual([w for w in self.t.writes if w[0] == 0x88], [(0x88, s + 2)])
        self.assertEqual(sum(1 for a, _ in self.t.writes if a == 0x80), 2)

    def test_a_trigger_held_up_by_the_transport_lock_is_not_late(self):
        # R5-M3: another thread holds the transaction lock past the deadline.
        run = self.free_run()
        lk = threading.RLock()
        self.t.transaction_lock = lambda: lk
        held, done = threading.Event(), threading.Event()

        def hold():
            with lk:
                held.set()
                time.sleep(0.3)
            done.set()
        th = threading.Thread(target=hold)
        th.start()
        held.wait(2)
        forced, _ = self.rec._trigger_if(run, time.monotonic() + 0.1, late_ok=True)
        th.join(2)
        self.assertIsNone(forced)
        self.assertNotIn("TRIGGER_IF", self.t.cmds)

    def test_the_force_counts_to_the_capture_deadline(self):
        # R5-M3: a slow check must not use up a budget of its own.
        run = self.free_run()
        seen = {}
        orig = self.rec._trigger_if

        def trig(r, deadline, **kw):
            seen.update(deadline=deadline, **kw)
            out = orig(r, deadline, **kw)
            self.t.finish(50, trig_idx=40)
            return out
        self.rec._trigger_if = trig
        self.assertEqual(self.rec.wait_run(5.0, run=run, force_trigger_after=0),
                         (True, True))
        self.assertEqual(seen, {"deadline": run.arm_time + 5.0, "late_ok": True})

    def test_a_plain_force_is_never_late(self):
        self.t.other_controller_arms()
        self.assertIsNone(self.rec._force_plain(time.monotonic() - 1))
        with self.assertRaisesRegex(DeepCaptureError, "not written"):
            self.rec.force_trigger(timeout=0)
        self.assertNotIn("TRIGGER", self.t.cmds)
        seen = []
        self.rec._force_plain = lambda deadline: seen.append(deadline) or None
        t0 = time.monotonic()
        self.rec.wait_run(0.2, force_trigger_after=0)
        self.assertAlmostEqual(seen[0], t0 + 0.2, delta=0.05)

    def test_a_reset_while_the_ela_is_armed_fails_the_paired_arm(self):
        # R5-M4: RUN_GEN survives a capture reset; done and busy do not.
        def reset():
            self.t.status = 0
        with self.assertRaisesRegex(DeepCaptureError, "reset while the ELA was armed"):
            self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=reset), self.ecfg)

    def test_a_paired_run_ending_right_after_the_ela_arm_is_kept(self):
        # Busy falls a moment before done: a run that triggers and ends at
        # once is read in that gap first, and is no reset.
        orig = self.t.read_reg
        state = {"gap": 0}

        def ends():
            self.t.status = ST_TRIG | ST_FULL          # flags out, done not yet
            state["gap"] = 3

        def read(addr):
            if addr == 0x08 and state["gap"]:
                state["gap"] -= 1
                if not state["gap"]:
                    self.t.finish(3000, trig_idx=2989)
            return orig(addr)
        self.t.read_reg = read
        run = self.rec.arm_with_ela(self.cfg, FakeEla(self.log, on_arm=ends), self.ecfg)
        self.assertTrue(run.status & ST_DONE)
        self.assertNotIn("dcb ABORT", self.log)

    def test_settings_traffic_after_the_arm_write_does_not_fail_the_arm(self):
        # The confirmation reads the run's identity, not SEQ.
        orig = self.t.before_write

        def churn(addr, value):
            if addr == 0x88:
                self.t.before_write = orig
                self.t.after_read = lambda a: (self.t.other_controller_writes(addr=0x30)
                                               if a == 0x7C else None)
        self.t.before_write = churn
        run = self.rec.start(self.cfg)
        self.assertEqual(self.rec.run, run)
        self.assertNotIn("ABORT_IF", self.t.cmds)

    def test_a_refused_or_failed_lock_is_released_too(self):
        rec, t = self.locking()
        orig = t.jtag_lock

        def lock(timeout_ms=5000):
            orig(timeout_ms)                         # granted, then the reply is lost
            raise RuntimeError("xsdb: reply timed out")
        t.jtag_lock = lock
        with self.assertRaisesRegex(DeepCaptureError, "another JTAG client.*timed out"):
            rec.start(self.cfg)
        self.assertFalse(t.chain_locked)

    def test_a_reset_as_the_run_ends_is_not_a_readable_end(self):
        run = self.rec.start(self.cfg)
        self.rec._wait_end = lambda gen, timeout: "done"
        self.t.status = 0                             # done seen, then a reset
        with self.assertRaisesRegex(DeepCaptureError, "reset as the run ended"):
            self.rec._run_ended_early(run, ST_OVF)

    def test_a_run_replaced_as_it_ends_is_not_read_as_its_end(self):
        run = self.rec.start(self.cfg)

        def ended(gen, timeout):
            self.t.finish(100, flags=ST_OVF)
            self.t.other_controller_arms()            # replaced right after
            return "done"
        self.rec._wait_end = ended
        with self.assertRaisesRegex(DeepCaptureError, "another"):
            self.rec._run_ended_early(run, ST_OVF)

    def test_an_arm_lost_to_a_reset_is_not_called_refused(self):
        run = self.rec.start(self.cfg)
        self.t.status = 0                             # no busy, no refusal
        with self.assertRaisesRegex(DeepCaptureError, "reset around this ARM.*may have"):
            self.rec._accepted(run, 0)
        self.t.status = ST_REJECT
        with self.assertRaisesRegex(DeepCaptureError, "refused.*nothing was armed"):
            self.rec._accepted(run, ST_REJECT)

    def test_sessions_do_not_repeat_across_processes(self):
        # R5-M5: a handle passed to another process is no handle there.
        code = ("from fcapz.dcb import DeepCapture; "
                "print(DeepCapture(object())._session)")
        env = dict(os.environ, PYTHONPATH=str(Path(dcb.__file__).resolve().parents[1]))
        out = {subprocess.run([sys.executable, "-c", code], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()
               for _ in range(2)}
        self.assertEqual(len(out), 2)
        self.assertNotIn("0", out)

    def test_abort_running_waits_out_a_run_ending_by_itself(self):
        # R5-M6: a run flushing its last samples refuses ABORT for 1.5 s.
        self.free_run()
        self.t.flushing()
        end = time.monotonic() + 1.5

        def read(addr):
            if self.t.flush and time.monotonic() >= end:
                self.t.finish(100)
        self.t.after_read = read
        run = self.rec.start(self.cfg, abort_running=True)
        self.assertEqual(self.rec.run, run)
        self.assertTrue(self.t.status & ST_BUSY)

    def test_a_run_replaced_after_ending_by_itself_is_not_called_aborted(self):
        run = self.free_run()
        self.rec._abort_if = lambda r, timeout, check=True: ST_DONE
        self.rec._wait_end = lambda gen, timeout: "replaced"
        msg = self.rec.abandon(run)
        self.assertIn("by itself or aborted", msg)

    def test_a_stale_cfg_err_does_not_stop_a_good_arm(self):
        # R5 low: an earlier bad ARM left cfg_err set; this ARM's first
        # ARM_IF is refused because SEQ moved.  It is tried again.
        self.t.write_reg(0x20, 3)                     # a size the core refuses
        self.t.write_reg(0x04, 1)
        self.assertTrue(self.t.status & ST_CFGERR)
        orig = self.t.before_write

        def moved(addr, value):
            if addr == 0x88:
                self.t.before_write = orig
                self.t.seq = (self.t.seq + 1) & 0xFFFFFFFF   # any SEQ event
        self.t.before_write = moved
        run = self.rec.start(self.cfg)
        self.assertEqual(self.t.cmds.count("ARM_IF"), 2)
        self.assertEqual(self.rec.run, run)

    def run_cli(self, *argv):
        return Round4Tests.run_cli(self, *argv)

    def test_the_cli_explains_a_late_run_with_its_own_status(self):
        # R5 low: a run armed since must not supply the explanation.
        def wait(rec, timeout, **kw):
            self.t.other_controller_arms()
            return False, None
        with mock.patch.object(DeepCapture, "wait_run", wait), \
                tempfile.TemporaryDirectory() as d:
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--timeout", "0.2", "--out", str(Path(d) / "c.bin"))
        self.assertEqual(rc, 1)
        self.assertRegex(err, "did not end in 0.2 s: the recorder holds another run")
        self.assertNotIn("still going", err)

    def test_the_cli_reads_not_forced_from_its_own_run(self):
        def wait(rec, timeout, **kw):
            self.t.other_controller_arms()
            return True, False
        with mock.patch.object(DeepCapture, "wait_run", wait), \
                tempfile.TemporaryDirectory() as d:
            rc, out, err = self.run_cli(
                "dcb-capture", "--base", "0", "--size", "0x1000", "--posttrigger", "10",
                "--force-trigger-after", "0", "--timeout", "0.2",
                "--out", str(Path(d) / "c.bin"))
        self.assertIn("the run had already triggered or ended: not forced", out)

    def test_run_state_checks_the_owner(self):
        run = self.free_run()
        self.t.run = dict(self.t.run, owner=run.owner ^ 1)
        self.assertIn("another run", self.rec.run_state(run))


class Round6Tests(unittest.TestCase):
    """Astra round 6."""

    setUp = PairedTests.setUp
    free_run = Round5Tests.free_run

    def test_a_handle_is_not_acted_on_once_seq_comes_round(self):
        # R6-H: SEQ wrapped to just short of the run's RUN_GEN; a new ARM
        # could take that name in the moment before the write.
        run = self.free_run()
        self.t.seq = (run.gen - 6) & 0xFFFFFFFF
        self.t.cmds.clear()
        for act in (lambda: self.rec.abort(run=run),
                    lambda: self.rec.force_trigger(run=run),
                    lambda: self.rec.wait_run(1.0, run=run)):
            with self.assertRaisesRegex(DeepCaptureError,
                                        r"too old.*abort\(any_run=True\)"):
                act()
        self.assertEqual(self.t.cmds, [])
        self.assertIn("abort(any_run=True)", self.rec.abandon(run))
        self.assertEqual(self.t.cmds, [])

    def test_a_read_back_is_refused_once_seq_comes_round(self):
        # A run read back while others armed round to its RUN_GEN: a newer
        # run of that name (same owner read earlier) can't be told from it,
        # unless RUN_COUNT shows that no run has ended since.
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)
        res = self.rec.results(run=run)
        self.t.seq = (run.gen - 6) & 0xFFFFFFFF
        self.rec.check_unchanged(res)               # an old run, still readable
        self.assertIn("come round", self.rec.run_state(run))
        self.t.run_count += 1                        # a namesake has ended since
        with self.assertRaisesRegex(DeepCaptureError, "another run has ended"):
            self.rec.check_unchanged(res)

    def test_a_plain_read_of_an_old_finished_run_is_kept(self):
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)
        self.t.seq = (run.gen - 6) & 0xFFFFFFFF
        fresh = DeepCapture(self.t, axi=self.m)
        fresh.attach()
        res = fresh.read_result()
        self.assertEqual(res.run["gen"], run.gen)

    def test_abort_running_names_an_old_run_too_old_not_replaced(self):
        run = self.free_run()
        self.t.seq = (run.gen - 6) & 0xFFFFFFFF
        other = DeepCapture(self.t, axi=self.m)
        other.attach()
        with self.assertRaisesRegex(DeepCaptureError, "too old.*dcb-abort"):
            other.start(self.cfg, abort_running=True)
        self.assertTrue(self.t.status & ST_BUSY)

    def test_a_lost_force_on_a_run_that_overflows_is_not_forced(self):
        # Every TRIGGER_IF vanishes and the run ends by overflow, untriggered.
        run = self.free_run()
        orig = self.t.write_reg

        def lose(addr, value):
            if addr == 0x90:
                self.t.status = ST_DONE | ST_OVF
            else:
                orig(addr, value)
        self.t.write_reg = lose
        ended, forced = self.rec.wait_run(1.0, run=run, force_trigger_after=0)
        self.assertTrue(ended)
        self.assertFalse(forced)

    def test_a_lost_force_on_a_run_that_overflows_later_is_not_forced(self):
        # As above, but the overflow comes after the reads that follow the
        # write: the next guarded check is the one that sees it.
        run = self.free_run()
        orig_w, real_sleep = self.t.write_reg, time.sleep
        state = {"wrote": False}

        def lose(addr, value):
            if addr == 0x90:
                state["wrote"] = True
            else:
                orig_w(addr, value)

        def sleep(sec):
            if state["wrote"]:                 # after the reads that follow it
                self.t.status = ST_DONE | ST_OVF
            real_sleep(sec)
        self.t.write_reg = lose
        with mock.patch.object(dcb.time, "sleep", sleep):
            ended, forced = self.rec.wait_run(1.0, run=run, force_trigger_after=0)
        self.assertTrue(ended)
        self.assertFalse(forced)

    def test_connect_never_takes_a_separate_readers_lock_under_ours(self):
        lk, theirs, seen = threading.RLock(), threading.RLock(), []
        self.t.transaction_lock = lambda: lk
        self.m.transaction_lock = lambda: theirs
        self.m.attach = lambda: seen.append(lk._is_owned())
        self.m.close = lambda: seen.append(lk._is_owned())
        self.rec.connect()
        self.rec.close()
        self.assertEqual(seen, [False, False])

    def test_a_caller_holding_the_transaction_lock_cannot_deadlock(self):
        # R6-M: thread 1 holds the transport's lock and calls abort; thread
        # 2 entered abort a moment before.
        run = self.free_run()
        lk = threading.RLock()
        self.t.transaction_lock = lambda: lk
        out = {}

        def t1():
            with lk:
                started.set()
                time.sleep(0.1)              # thread 2 is waiting by now
                out["t1"] = self.rec.abort(run=run)
        started = threading.Event()
        a = threading.Thread(target=t1, daemon=True)
        a.start()
        started.wait(2)
        b = threading.Thread(target=lambda: out.setdefault("t2", self.rec.status()),
                             daemon=True)
        c = threading.Thread(target=lambda: self.rec.abort(run=run), daemon=True)
        b.start()
        c.start()
        a.join(3)
        c.join(3)
        self.assertFalse(a.is_alive() or c.is_alive(), "deadlocked")
        self.assertTrue(out["t1"] & ST_ABORT)

    def test_resetting_wins_over_busy(self):
        # R6-M: busy outlives a reset's start by a sample clock: 0x803.
        run = self.rec.start(self.cfg)
        st = ST_RESETTING | ST_BUSY | ST_ARMED
        self.t.status = st
        with self.assertRaisesRegex(DeepCaptureError, "reset"):
            self.rec._accepted(run, st)
        with self.assertRaisesRegex(DeepCaptureError, "reset while the ELA"):
            self.rec._still_going(run)

    def test_a_force_lost_on_the_way_in_wait_run_is_an_error(self):
        # R6-M: every TRIGGER_IF vanishes, cmd_rejected stays clear.
        run = self.free_run()
        orig = self.t.write_reg
        self.t.write_reg = lambda a, v: None if a == 0x90 else orig(a, v)
        with self.assertRaisesRegex(DeepCaptureError, "not refused.*lost on the way"):
            self.rec.wait_run(0.2, run=run, force_trigger_after=0)

    def test_results_keep_the_connection_they_were_read_through(self):
        # R6-M: an attach while the results are read.
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)
        orig = self.rec._read_results

        def read():
            out = orig()
            self.rec.attach()
            return out
        self.rec._read_results = read
        with self.assertRaisesRegex(DeepCaptureError, "attached again"):
            self.rec.results(run=run)

    def test_the_310_note_fallback_never_raises(self):
        class NoNotes:
            pass
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            dcb._note(NoNotes(), "unlocking failed too")   # no exception


class Round8Tests(unittest.TestCase):
    """Astra round 8."""

    setUp = PairedTests.setUp
    free_run = Round5Tests.free_run

    def test_a_reset_and_a_namesake_are_not_read_half_each(self):
        # After the read-back: a reset, then another controller's run of the
        # same RUN_GEN ends with the same RUN_COUNT.  Its owner differs; the
        # first owner read still shows the old one.
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)
        res = self.rec.results(run=run)
        self.t.seq = (run.gen - 6) & 0xFFFFFFFF
        self.t.run["owner"] ^= 0x5A5A5A5A            # the namesake's owner
        orig = self.t.read_reg
        stale = {"left": 1}

        def read(addr):
            if addr == 0x84 and stale["left"]:
                stale["left"] -= 1
                return run.owner                     # read before it changed
            return orig(addr)
        self.t.read_reg = read
        with self.assertRaisesRegex(DeepCaptureError, "re-armed or reset"):
            self.rec.check_unchanged(res)

    def test_nothing_is_armed_or_aborted_while_connect_attaches(self):
        old = self.free_run()
        self.t.cmds.clear()
        errors = []

        def attach():
            for act in (lambda: self.rec.start(self.cfg),
                        lambda: self.rec.abort(run=old)):
                try:
                    act()
                except DeepCaptureError as exc:
                    errors.append(str(exc))
        self.m.attach = attach
        self.rec.connect()
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("being connected again" in e for e in errors))
        self.assertNotIn("ARM_IF", self.t.cmds)
        self.assertNotIn("ABORT_IF", self.t.cmds)
        self.rec.start(self.cfg, abort_running=True)  # usable once it returns

    def test_a_reader_naming_no_lock_closes_after_a_guarded_write(self):
        # It may wrap this transport: its close must wait.
        entered, release, order = threading.Event(), threading.Event(), []
        self.m.close = lambda: order.append("close")

        def hold():
            with self.rec._guard():
                entered.set()
                release.wait(2)
                order.append("write")
        th = threading.Thread(target=hold)
        th.start()
        entered.wait(2)
        ct = threading.Thread(target=self.rec.close)
        ct.start()
        time.sleep(0.05)
        release.set()
        th.join(2)
        ct.join(2)
        self.assertEqual(order, ["write", "close"])


class Round9Tests(unittest.TestCase):
    """Astra round 9 (from its probes: its review was cut off)."""

    setUp = PairedTests.setUp

    def test_a_namesake_after_seq_came_all_the_way_round_is_refused(self):
        # SEQ comes all the way round, then a run with this run's RUN_GEN and
        # owner ends: SEQ is just past the name again, so only RUN_COUNT tells.
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)
        res = self.rec.results(run=run)
        self.t.seq = (run.gen - 1) & 0xFFFFFFFF
        self.t.other_controller_arms(base=0, size=0x1000, owner=run.owner)
        self.t.finish(300, trig_idx=289)
        self.assertEqual((self.t.run["gen"], self.t.run["owner"]), (run.gen, run.owner))
        with self.assertRaisesRegex(DeepCaptureError,
                                    r"another run has ended since this one \(RUN_COUNT"):
            self.rec.check_unchanged(res)

    def test_two_connects_at_once_refuse_arming_until_both_attach(self):
        other = threading.RLock()
        self.m.transaction_lock = lambda: other       # a reader on its own link
        entered, release = threading.Event(), threading.Event()

        def attach():
            if threading.current_thread().name == "slow":
                entered.set()
                release.wait(5)
        self.m.attach = attach
        slow = threading.Thread(name="slow", target=self.rec.connect)
        slow.start()
        self.assertTrue(entered.wait(2))
        try:
            self.rec.connect()
            with self.assertRaisesRegex(DeepCaptureError, "being connected again"):
                self.rec.start(self.cfg)
        finally:
            release.set()
            slow.join(5)
        self.assertEqual(self.rec._connecting, 0)
        run = self.rec.start(self.cfg)               # usable once both returned
        self.assertEqual(self.rec.run, run)

    def test_a_result_is_not_checked_while_connect_attaches(self):
        run = self.rec.start(self.cfg)
        self.t.finish(100, trig_idx=89)
        res = self.rec.results(run=run)
        errors = []

        def attach():
            try:
                self.rec.check_unchanged(res)
            except DeepCaptureError as exc:
                errors.append(str(exc))
        self.m.attach = attach
        self.rec.connect()
        self.assertEqual(len(errors), 1)
        self.assertIn("being connected again", errors[0])

    def test_a_reader_whose_lock_is_none_counts_as_sharing(self):
        self.m.transaction_lock = lambda: None
        self.assertFalse(self.rec._axi_independent())
        own = threading.RLock()
        self.m.transaction_lock = lambda: own
        self.assertTrue(self.rec._axi_independent())

class BoardSequenceTests(unittest.TestCase):
    """The exact sequences examples/kv260_dcb/test_hw_dcb.py runs."""

    def setUp(self):
        self.rec, self.t, self.m = make()
        orig = self.t.write_reg

        def write(addr, value):      # a forced trigger ends the run at once
            orig(addr, value)
            if addr == 0x90 and self.t.status & ST_TRIG:
                self.m.fill_ring(0x8000, 0x1000, 2, 3000, 0xFFFF)
                self.t.finish(3000, trig_idx=2989)
        self.t.write_reg = write

    def test_forced_capture_names_its_run(self):
        for _ in range(2):
            res = self.rec.capture(
                DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=10,
                                  trigger_in=False),
                force_trigger_after=0.02, timeout=5.0)
            self.assertEqual((res.run["gen"], res.run["base"], res.run["size"]),
                             (self.rec.run.gen, 0x8000, 0x1000))

    def test_a_refused_abort_then_our_abort(self):
        self.rec.configure(DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=0,
                                             trigger_in=False))
        self.rec.arm()
        self.m.fill_ring(0x8000, 0x1000, 2, 3000, 0xFFFF)
        self.t.end_idx = 3000
        self.rec._wr(dcb._ADDR_ABORT_IF, self.rec.run.gen ^ 0x8000_0000)
        st = self.rec._answer("ABORT", 1.0)
        self.assertEqual(st & (ST_REJECT | ST_BUSY | ST_ABORT), ST_REJECT | ST_BUSY)
        self.rec.abort()
        self.assertTrue(self.rec.wait_done(timeout=5.0))
        res = self.rec.read_result()
        self.assertTrue(res.aborted)
        self.assertEqual(res.run["gen"], self.rec.run.gen)

    def test_a_stale_arm_if_starts_nothing(self):
        res = self.rec.capture(
            DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=10, trigger_in=False),
            force_trigger_after=0.02, timeout=5.0)
        self.rec.configure(DeepCaptureConfig(base=0x8000, size=0x1000, posttrigger=0,
                                             trigger_in=False))
        gen0 = self.rec.run_settings()["gen"]
        seq = self.rec._rd(dcb._ADDR_SEQ)
        self.rec._wr(dcb._ADDR_POSTTRIG, 0)
        self.rec._wr(dcb._ADDR_ARM_IF, seq)
        st = self.rec._answer("ARM", 1.0)
        self.assertTrue(st & 0x400 and not st & 0x201, hex(st))
        self.assertEqual(self.rec.run_settings()["gen"], gen0)
        self.assertTrue(self.rec.status() & 0x8)
        self.assertEqual(self.rec.results().end_idx, res.end_idx)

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
        self.assertEqual(arm_cmds(self.t), [])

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
        self.assertEqual(self.t.cmds, ["ABORT"])      # plain: no run named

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
