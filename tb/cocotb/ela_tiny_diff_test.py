# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Differential test: fcapz_ela_tiny against the fcapz_ela build it stands for.

Runs on tb/cocotb/fcapz_ela_tiny_diff.v, which puts both cores on the same
inputs.  Random register traffic (the subset of the register map both cores
build) and random probe patterns drive them; every sample clock and every
JTAG clock the capture state of the two must be identical, and so must every
register read, up to the readback bits the tiny core leaves out.

The traffic follows the host's command rule: no ARM or RESET while STATUS[4]
says the previous one is still crossing.  Outside that rule the cores may
differ for a clock (fcapz_ela stages part of the snapshot one clock earlier).
"""

from __future__ import annotations

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge, Timer

ADDR_VERSION = 0x0000
ADDR_CTRL = 0x0004
ADDR_STATUS = 0x0008
ADDR_SAMPLE_W = 0x000C
ADDR_DEPTH = 0x0010
ADDR_PRETRIG = 0x0014
ADDR_POSTTRIG = 0x0018
ADDR_CAPTURE_LEN = 0x001C
ADDR_TRIG_MODE = 0x0020
ADDR_TRIG_VALUE = 0x0024
ADDR_TRIG_MASK = 0x0028
ADDR_BURST_PTR = 0x002C
ADDR_FEATURES = 0x003C
ADDR_NUM_CHAN = 0x00A4
ADDR_NUM_SEGMENTS = 0x00B8
ADDR_SEG_STATUS = 0x00BC
ADDR_SEG_START = 0x00C8
ADDR_STARTUP_ARM = 0x00D8
ADDR_COMPARE_CAPS = 0x00E0
ADDR_DATA_BASE = 0x0100
# COMPARE_CAPS bits the tiny core leaves out on purpose: DATA_OFFSET (20) and
# CAPTURE_GEN (21).  The host falls back to its older capture handshake.
CAPS_NOT_IN_TINY = (1 << 20) | (1 << 21)


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)), 0)


SAMPLE_W = env_int("ELA_PARAM_SAMPLE_W", 8)
DEPTH = env_int("ELA_PARAM_DEPTH", 16)
STARTUP_ARM = env_int("ELA_PARAM_STARTUP_ARM", 0)
SAMPLE_MASK = (1 << SAMPLE_W) - 1
LEN_W = DEPTH.bit_length()  # $clog2(DEPTH + 1) for a power-of-two DEPTH
LEN_MASK = (1 << LEN_W) - 1

# Readback bits the tiny core keeps; registers not listed must read the same.
USED_BITS = {
    ADDR_PRETRIG: LEN_MASK,
    ADDR_POSTTRIG: LEN_MASK,
    ADDR_TRIG_MODE: 0x3,
    ADDR_TRIG_VALUE: SAMPLE_MASK,
    ADDR_TRIG_MASK: SAMPLE_MASK,
    ADDR_COMPARE_CAPS: 0xFFFF_FFFF & ~CAPS_NOT_IN_TINY,
}
COMMON_READS = (
    ADDR_VERSION, ADDR_STATUS, ADDR_SAMPLE_W, ADDR_DEPTH, ADDR_CAPTURE_LEN,
    ADDR_FEATURES, ADDR_NUM_CHAN, ADDR_NUM_SEGMENTS, ADDR_SEG_STATUS, ADDR_SEG_START,
    ADDR_STARTUP_ARM, *USED_BITS,
    # Read by Analyzer.probe/configure; 0 means "not built" on both cores.
    0x00C4, 0x00CC, 0x00D0,  # TIMESTAMP_W, RLE_W, PROBE_MUX_W
)

# Capture state compared every sample clock: (fcapz_ela name, fcapz_ela_tiny name).
SAMPLE_STATE = (
    ("armed", "armed"), ("triggered", "triggered"), ("done", "done"),
    ("overflow", "overflow"), ("wr_ptr", "wr_ptr"), ("trig_ptr", "trig_ptr"),
    ("start_ptr", "start_ptr"), ("capture_len", "capture_len"),
    ("pre_count", "pre_count"), ("post_left", "post_left"),
    ("pretrig_len", "pretrig_len"), ("posttrig_len", "posttrig_len"),
    ("trig_value", "trig_value"), ("trig_mask", "trig_mask"),
)
JTAG_STATE = (
    ("rb_done_jtag", "rb_done_jtag"), ("rb_capture_len_jtag", "rb_capture_len_jtag"),
    ("rb_start_ptr_jtag", "rb_start_ptr_jtag"), ("ctrl_cmd_busy", "ctrl_cmd_busy"),
)


class Mismatch:
    def __init__(self) -> None:
        self.first: str | None = None
        # Rising edges seen in fcapz_ela, so a run that never reaches the
        # interesting states fails instead of passing vacuously.
        self.events = {"armed": 0, "triggered": 0, "done": 0, "overflow": 0,
                       "sample_resets": 0}

    def check(self, what: str, full: int, tiny: int) -> None:
        if full != tiny and self.first is None:
            self.first = f"{what}: fcapz_ela {full:#x}, fcapz_ela_tiny {tiny:#x}"


async def _sample_monitor(dut, mism: Mismatch) -> None:
    full, tiny = dut.u_full, dut.u_tiny
    edges = ("armed", "triggered", "done", "overflow")
    prev = {name: 0 for name in edges}
    while True:
        await RisingEdge(dut.sample_clk)
        await ReadOnly()
        if int(dut.sample_rst.value):
            continue
        for name in edges:
            cur = int(getattr(full, name).value)
            if cur and not prev[name]:
                mism.events[name] += 1
            prev[name] = cur
        t = cocotb.utils.get_sim_time("ns")
        for fname, tname in SAMPLE_STATE:
            mism.check(f"{t} ns {fname}", int(getattr(full, fname).value),
                       int(getattr(tiny, tname).value))
        we_full = int(full.mem_we_a_ram.value)
        mism.check(f"{t} ns RAM write enable", we_full, int(tiny.mem_we_a.value))
        if we_full:
            mism.check(f"{t} ns RAM write address", int(full.mem_addr_a.value),
                       int(tiny.wr_ptr.value))
            mism.check(f"{t} ns RAM write data", int(full.mem_din_a_ram.value),
                       int(tiny.probe_in.value))
        mism.check(f"{t} ns armed_out", int(dut.full_armed.value), int(dut.tiny_armed.value))


async def _jtag_monitor(dut, mism: Mismatch) -> None:
    full, tiny = dut.u_full, dut.u_tiny
    # The RAM read is registered: burst_rd_data answers the address of the
    # clock before.  Compare it only when that address was a burst address;
    # on the first burst clock it answers whatever the window left on the
    # read port, which jtag_burst_read discards (load_cnt 0).
    burst_addr_prev = False
    while True:
        await RisingEdge(dut.jtag_clk)
        await ReadOnly()
        if int(dut.jtag_rst.value):
            continue
        t = cocotb.utils.get_sim_time("ns")
        for fname, tname in JTAG_STATE:
            mism.check(f"{t} ns {fname}", int(getattr(full, fname).value),
                       int(getattr(tiny, tname).value))
        mism.check(f"{t} ns burst_start", int(dut.full_burst_start.value),
                   int(dut.tiny_burst_start.value))
        # fcapz_ela echoes BURST_PTR[31] here even without timestamps;
        # jtag_burst_read ignores it in such a build.  The tiny core has no
        # timestamps and holds it at 0.
        mism.check(f"{t} ns tiny burst_timestamp", 0, int(dut.tiny_burst_timestamp.value))
        mism.check(f"{t} ns burst_start_ptr", int(dut.full_burst_start_ptr.value),
                   int(dut.tiny_burst_start_ptr.value))
        if burst_addr_prev:
            mism.check(f"{t} ns burst_rd_data", int(dut.full_burst_rd_data.value),
                       int(dut.tiny_burst_rd_data.value))
        burst_addr_prev = bool(int(dut.burst_rd_active.value))


async def _probe_driver(dut, rng: random.Random) -> None:
    value = 0
    while True:
        mode = rng.choice(("counter", "random", "hold", "toggle", "sparse"))
        bit = rng.randrange(SAMPLE_W)
        for _ in range(rng.randint(4, 60)):
            if mode == "counter":
                value = (value + 1) & SAMPLE_MASK
            elif mode == "random":
                value = rng.getrandbits(SAMPLE_W)
            elif mode == "toggle":
                value ^= 1 << bit
            elif mode == "sparse" and rng.random() < 0.1:
                value = rng.getrandbits(SAMPLE_W)
            dut.probe_in.value = value
            await RisingEdge(dut.sample_clk)


class Bus:
    def __init__(self, dut, mism: Mismatch) -> None:
        self.dut = dut
        self.mism = mism

    async def write(self, addr: int, data: int) -> None:
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_addr.value = addr
        self.dut.jtag_wdata.value = data & 0xFFFF_FFFF
        self.dut.jtag_wr_en.value = 1
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_wr_en.value = 0

    async def read(self, addr: int) -> int:
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_addr.value = addr
        self.dut.jtag_rd_en.value = 1
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_rd_en.value = 0
        for _ in range(4):
            await RisingEdge(self.dut.jtag_clk)
        full = int(self.dut.full_rdata.value)
        tiny = int(self.dut.tiny_rdata.value)
        self.mism.check(f"read {addr:#06x}", full & USED_BITS.get(addr, 0xFFFF_FFFF), tiny)
        return full

    async def command(self, ctrl: int) -> None:
        """ARM / RESET the way a host does: once STATUS[4] is clear."""
        for _ in range(400):
            if not await self.read(ADDR_STATUS) & 0x10:
                break
        else:
            raise AssertionError("STATUS[4] never cleared")
        await self.write(ADDR_CTRL, ctrl)


def _random_len(rng: random.Random) -> int:
    r = rng.random()
    if r < 0.08:
        return rng.randint(DEPTH, DEPTH + 2)        # oversize: overflow path
    if r < 0.3:
        return rng.choice((0, 1, 2))
    return rng.randint(0, DEPTH - 1)


def _random_mask(rng: random.Random) -> int:
    return rng.choice((
        SAMPLE_MASK, 0, 1 << rng.randrange(SAMPLE_W), rng.getrandbits(SAMPLE_W),
        rng.getrandbits(32),
    ))


async def _run(dut, *, seed: int, sample_period_ns: int, ops: int) -> None:
    rng = random.Random(seed)
    mism = Mismatch()
    cocotb.start_soon(Clock(dut.sample_clk, sample_period_ns, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    dut.probe_in.value = 0
    dut.jtag_wr_en.value = 0
    dut.jtag_rd_en.value = 0
    dut.jtag_addr.value = 0
    dut.jtag_wdata.value = 0
    dut.burst_rd_active.value = 0
    dut.burst_rd_addr.value = 0
    for _ in range(4):
        await RisingEdge(dut.sample_clk)
    dut.sample_rst.value = 0
    for _ in range(2):
        await RisingEdge(dut.jtag_clk)
    dut.jtag_rst.value = 0
    cocotb.start_soon(_sample_monitor(dut, mism))
    cocotb.start_soon(_jtag_monitor(dut, mism))
    cocotb.start_soon(_probe_driver(dut, rng))
    bus = Bus(dut, mism)

    for _ in range(ops):
        r = rng.random()
        if r < 0.30:
            addr = rng.choice((ADDR_PRETRIG, ADDR_POSTTRIG, ADDR_TRIG_MODE,
                               ADDR_TRIG_VALUE, ADDR_TRIG_MASK))
            data = {
                ADDR_PRETRIG: _random_len(rng),
                ADDR_POSTTRIG: _random_len(rng),
                ADDR_TRIG_MODE: rng.randrange(4),
                ADDR_TRIG_VALUE: rng.getrandbits(32),
                ADDR_TRIG_MASK: _random_mask(rng),
            }[addr]
            await bus.write(addr, data)
        elif r < 0.33:
            await bus.write(ADDR_STARTUP_ARM, int(rng.random() < 0.5))
        elif r < 0.48:
            await bus.command(rng.choice((0x1, 0x1, 0x1, 0x2, 0x3)))
        elif r < 0.68:
            await bus.read(rng.choice(COMMON_READS))
        elif r < 0.88:
            # Window words, inside and past the capture.
            for _ in range(rng.randint(1, 6)):
                await bus.read(ADDR_DATA_BASE + 4 * rng.randrange(DEPTH + 2))
        elif r < 0.93:
            # Any data: the start pointer comes from the capture, not from it.
            await bus.write(ADDR_BURST_PTR, rng.choice((0, rng.getrandbits(32))))
            dut.burst_rd_active.value = 1
            for _ in range(rng.randint(2, 8)):
                dut.burst_rd_addr.value = rng.randrange(DEPTH)
                await RisingEdge(dut.jtag_clk)
            await bus.read(ADDR_DATA_BASE)  # a burst blocks the window: both 0
            dut.burst_rd_active.value = 0
        elif r < 0.95:
            # A reset of sample_rst alone, between commands: with STARTUP_ARM
            # the core re-arms from its reset values, not the last snapshot.
            for _ in range(400):
                if not await bus.read(ADDR_STATUS) & 0x10:
                    break
            await RisingEdge(dut.sample_clk)
            dut.sample_rst.value = 1
            for _ in range(rng.randint(1, 3)):
                await RisingEdge(dut.sample_clk)
            dut.sample_rst.value = 0
            mism.events["sample_resets"] += 1
        else:
            for _ in range(rng.randint(1, 80)):
                await RisingEdge(dut.sample_clk)
        assert mism.first is None, mism.first

    # Drain: let the last command land and compare the settled state.
    for _ in range(200):
        await RisingEdge(dut.sample_clk)
    for addr in COMMON_READS:
        await bus.read(addr)
    assert mism.first is None, mism.first
    dut._log.info(f"events: {mism.events}")
    floor = {"armed": 20, "triggered": 10, "done": 10, "overflow": 1, "sample_resets": 3}
    thin = {k: v for k, v in mism.events.items() if v < floor[k]}
    assert not thin, f"stimulus too thin: {mism.events}"


@cocotb.test()
async def tiny_matches_full_core_at_power_up(dut):
    """Runs first, before any clock or reset: the configuration-time values both cores
    set, so a STARTUP_ARM bitstream comes up armed without a reset pulse."""
    await Timer(1, "ns")  # let the configuration-time values settle
    for name in ("startup_arm_pending", "jtag_startup_arm", "armed", "triggered", "done",
                 "startup_pend_sync1", "startup_pend_sync2"):
        full = str(getattr(dut.u_full, name).value)
        tiny = str(getattr(dut.u_tiny, name).value)
        assert full in ("0", "1") and full == tiny, (name, full, tiny)
    assert str(dut.u_tiny.startup_arm_pending.value) == str(STARTUP_ARM)


@cocotb.test()
async def tiny_matches_full_core(dut):
    """Sample clock a little faster than the JTAG clock."""
    await _run(dut, seed=(SAMPLE_W << 20) | (DEPTH << 4) | STARTUP_ARM,
               sample_period_ns=10, ops=900)


@cocotb.test()
async def tiny_matches_full_core_slow_sample(dut):
    """Sample clock several times slower than the JTAG clock, so commands
    and settings cross on few sample edges."""
    await _run(dut, seed=0x5A5A ^ ((SAMPLE_W << 20) | (DEPTH << 4) | STARTUP_ARM),
               sample_period_ns=67, ops=1000)

