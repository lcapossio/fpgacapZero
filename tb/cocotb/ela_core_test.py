# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import atexit
import json
import os
import random
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.handle import IntegerObject
from cocotb.triggers import First, ReadOnly, RisingEdge, Timer
from cocotb.types import Array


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
ADDR_SQ_MODE = 0x0030
ADDR_SQ_VALUE = 0x0034
ADDR_SQ_MASK = 0x0038
ADDR_FEATURES = 0x003C
ADDR_SEQ_BASE = 0x0040
ADDR_CHAN_SEL = 0x00A0
ADDR_NUM_CHAN = 0x00A4
ADDR_PROBE_SEL = 0x00AC
ADDR_DECIM = 0x00B0
ADDR_TRIG_EXT = 0x00B4
ADDR_NUM_SEGMENTS = 0x00B8
ADDR_SEG_STATUS = 0x00BC
ADDR_SEG_SEL = 0x00C0
ADDR_SEG_START = 0x00C8
ADDR_TIMESTAMP_W = 0x00C4
ADDR_PROBE_MUX_W = 0x00D0
ADDR_TRIG_DELAY = 0x00D4
ADDR_STARTUP_ARM = 0x00D8
ADDR_TRIG_HOLDOFF = 0x00DC
ADDR_COMPARE_CAPS = 0x00E0
ADDR_WIDE_SEL = 0x00E4
ADDR_WIDE_DATA = 0x00F0
ADDR_DATA_OFFSET = 0x00F4
ADDR_CAPTURE_GEN = 0x00F8
ADDR_RLE_CTRL = 0x00A8
ADDR_RLE_W = 0x00CC
ADDR_RLE_POST_CLKS = 0x0090
ADDR_STREAM_CTRL = 0x0094
ADDR_STREAM_RELEASE = 0x0098
ADDR_STREAM_DATA = 0x009C
ADDR_STREAM_STATUS = 0x00FC
ADDR_DATA_BASE = 0x0100


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)), 0)


SAMPLE_W = env_int("ELA_PARAM_SAMPLE_W", 8)
DEPTH = env_int("ELA_PARAM_DEPTH", 16)
INPUT_PIPE = env_int("ELA_PARAM_INPUT_PIPE", 0)
TRIG_STAGES = env_int("ELA_PARAM_TRIG_STAGES", 1)
DUAL_COMPARE = env_int("ELA_PARAM_DUAL_COMPARE", 1)
DECIM_EN = env_int("ELA_PARAM_DECIM_EN", 0)
STOR_QUAL = env_int("ELA_PARAM_STOR_QUAL", 0)
EXT_TRIG_EN = env_int("ELA_PARAM_EXT_TRIG_EN", 0)
# An external trigger_in pulse marks the probe sample driven alongside it: the
# core matches trigger_in to the probe path, and builds one input stage when
# INPUT_PIPE = 0 so that path is as long as the 2-FF synchronizer.
EXT_TRIG_MARK_OFFSET = 0
# Probe-path register stages the core actually builds (see PROBE_PIPE in RTL).
PROBE_PIPE = INPUT_PIPE if INPUT_PIPE or not EXT_TRIG_EN else 1
TIMESTAMP_W = env_int("ELA_PARAM_TIMESTAMP_W", 0)
NUM_SEGMENTS = env_int("ELA_PARAM_NUM_SEGMENTS", 1)
NUM_CHANNELS = env_int("ELA_PARAM_NUM_CHANNELS", 1)
PROBE_MUX_W = env_int("ELA_PARAM_PROBE_MUX_W", 0)
STOR_QUAL = env_int("ELA_PARAM_STOR_QUAL", 0)
# Register that selects the probe slice / channel latched on arm.
SEL_ADDR = 0x00AC if PROBE_MUX_W else 0x00A0  # ADDR_PROBE_SEL / ADDR_CHAN_SEL
WORDS_PER_SAMPLE = (SAMPLE_W + 31) // 32
TS_WORDS = (TIMESTAMP_W + 31) // 32 if TIMESTAMP_W > 0 else 0
RLE_W = env_int("ELA_PARAM_RLE_W", 0)
# Words per entry in the timestamp DATA window, which also carries run counts.
AUX_WORDS = ((TIMESTAMP_W or RLE_W) + 31) // 32
ADDR_TS_DATA_BASE = ADDR_DATA_BASE + DEPTH * WORDS_PER_SAMPLE * 4


class ElaFunctionalCoverage:
    def __init__(self) -> None:
        self.bins = {
            "version": 0,
            "identity": 0,
            "features": 0,
            "register_roundtrip": 0,
            "reset": 0,
            "arm": 0,
            "value_trigger": 0,
            "edge_trigger": 0,
            "overflow": 0,
            "oversize_length": 0,
            "oversize_length_sum": 0,
            "posttrigger_at_depth": 0,
            "decim_zero": 0,
            "decim_every4": 0,
            "decimation": 0,
            "external_trigger_disabled": 0,
            "external_trigger_or": 0,
            "external_trigger_and": 0,
            "trigger_out": 0,
            "timestamp": 0,
            "timestamp_decim": 0,
            "timestamp_48": 0,
            "segments": 0,
            "segmented_single_pulse_stall": 0,
            "segmented_rearm_pulses": 0,
            "probe_mux": 0,
            "probe_mux_slice0": 0,
            "channel_switch": 0,
            "channel_switch_edge": 0,
            "channel_switch_history": 0,
            "rearm_restart": 0,
            "trigger_delay": 0,
            "trigger_delay_zero": 0,
            "startup_arm": 0,
            "trigger_holdoff": 0,
            "input_pipe": 0,
            "input_pipe_holdoff_ext": 0,
            "full_depth": 0,
            "early_pretrigger": 0,
            "wide_sample": 0,
            "wide_trigger": 0,
            "sequencer": 0,
            "user1_disabled": 0,
            "rel_compare": 0,
            "storage_qualifier": 0,
            "burst_start": 0,
            "burst_blocks_user1": 0,
            "rolling_prehistory": 0,
            "rolling_rearm_history": 0,
            "randomized_value_capture": 0,
            "trigger_alignment": 0,
            "rle": 0,
            "rle_saturation": 0,
            "rle_off": 0,
            "rle_burst": 0,
            "rle_prearm": 0,
            "rle_segments": 0,
            "rle_post_clks": 0,
            "stream_raw": 0,
            "stream_ring": 0,
        }

    def hit(self, name: str) -> None:
        self.bins[name] += 1

    def write(self) -> None:
        path = os.environ.get("ELA_COCOTB_COVERAGE_JSON")
        if not path:
            return
        covered = sum(1 for count in self.bins.values() if count)
        payload = {
            "run": os.environ.get("ELA_COCOTB_RUN", "manual"),
            "covered_bins": covered,
            "total_bins": len(self.bins),
            "percent": round((covered / len(self.bins)) * 100.0, 2),
            "bins": self.bins,
        }
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(payload, indent=2) + "\n")


FUNCTIONAL_COVERAGE = ElaFunctionalCoverage()
atexit.register(FUNCTIONAL_COVERAGE.write)


class ElaDriver:
    def __init__(self, dut) -> None:
        self.dut = dut

    async def start(self, *, sample_period_ns: int = 10) -> None:
        cocotb.start_soon(Clock(self.dut.sample_clk, sample_period_ns, unit="ns").start())
        cocotb.start_soon(Clock(self.dut.jtag_clk, 14, unit="ns").start())
        self.dut.sample_rst.value = 1
        self.dut.jtag_rst.value = 1
        self.dut.probe_in.value = 0
        self.dut.trigger_in.value = 0
        self.dut.jtag_wr_en.value = 0
        self.dut.jtag_rd_en.value = 0
        self.dut.jtag_addr.value = 0
        self.dut.jtag_wdata.value = 0
        if hasattr(self.dut, "burst_rd_active"):
            self.dut.burst_rd_active.value = 0
        self.dut.burst_rd_addr.value = 0
        await self.wait_sample(4)
        self.dut.sample_rst.value = 0
        await self.wait_jtag(2)
        self.dut.jtag_rst.value = 0
        await self.wait_jtag(4)

    async def wait_sample(self, cycles: int) -> None:
        for _ in range(cycles):
            await RisingEdge(self.dut.sample_clk)

    async def wait_jtag(self, cycles: int) -> None:
        for _ in range(cycles):
            await RisingEdge(self.dut.jtag_clk)

    async def write(self, addr: int, data: int) -> None:
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_addr.value = addr
        self.dut.jtag_wdata.value = data
        self.dut.jtag_wr_en.value = 1
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_wr_en.value = 0

    async def read(self, addr: int) -> int:
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_addr.value = addr
        self.dut.jtag_rd_en.value = 1
        await RisingEdge(self.dut.jtag_clk)
        self.dut.jtag_rd_en.value = 0
        await self.wait_jtag(8)
        return int(self.dut.jtag_rdata.value)

    async def reset_core(self) -> None:
        await self.write(ADDR_CTRL, 0x2)
        await self.wait_sample(10)

    async def arm(self) -> None:
        await self.write(ADDR_CTRL, 0x1)
        await self.wait_armed()
        FUNCTIONAL_COVERAGE.hit("arm")

    async def wait_armed(self, timeout_cycles: int = 80) -> None:
        for _ in range(timeout_cycles):
            await self.wait_sample(1)
            if int(self.dut.armed_out.value):
                return
        status = await self.read(ADDR_STATUS)
        raise AssertionError(f"arm did not reach sample domain, status=0x{status:08x}")

    async def wait_done(self, timeout_cycles: int = 200) -> int:
        status = 0
        for _ in range(timeout_cycles):
            await self.wait_sample(1)
            status = await self.read(ADDR_STATUS)
            if status & 0x4:
                return status
        raise AssertionError(f"capture did not complete, last status=0x{status:08x}")

    async def drive_counter(self, cycles: int, *, start: int = 0, mask: int | None = None) -> None:
        if mask is None:
            mask = (1 << min(SAMPLE_W, 32)) - 1
        value = start & mask
        self.dut.probe_in.value = value
        for _ in range(cycles):
            await RisingEdge(self.dut.sample_clk)
            value = (value + 1) & mask
            self.dut.probe_in.value = value

    async def configure_value_capture(
        self,
        *,
        pre: int,
        post: int,
        value: int,
        mask: int = 0xFF,
    ) -> None:
        await self.write(ADDR_PRETRIG, pre)
        await self.write(ADDR_POSTTRIG, post)
        await self.write(ADDR_TRIG_MODE, 1)
        await self.write(ADDR_TRIG_VALUE, value)
        await self.write(ADDR_TRIG_MASK, mask)

    async def read_samples(
        self, count: int, *, base: int = ADDR_DATA_BASE, stride: int = 1
    ) -> list[int]:
        return [await self.read(base + i * 4 * stride) for i in range(count)]


async def _stream_event_monitor(dut) -> None:
    """stream_ev_q is high exactly while stream_w_pub, stream_r,
    stream_session or stream_lost differs from its value a clock earlier
    (the change detect it replaces compared 88 bits of copies)."""
    regs = (dut.stream_w_pub, dut.stream_r, dut.stream_session, dut.stream_lost)
    prev = None
    while True:
        # A reset changes the registers without an event, between two sample
        # clock edges too.
        await First(RisingEdge(dut.sample_clk), RisingEdge(dut.sample_rst))
        await ReadOnly()
        if int(dut.sample_rst.value):
            prev = None
            continue
        cur = tuple(int(r.value) for r in regs)
        if prev is not None:
            want = int(cur != prev)
            got = int(dut.stream_ev_q.value)
            assert got == want, f"stream_ev_q={got}, ring registers {prev} -> {cur}"
        prev = cur


async def setup(dut, *, sample_period_ns: int = 10) -> ElaDriver:
    ela = ElaDriver(dut)
    await ela.start(sample_period_ns=sample_period_ns)
    if NUM_SEGMENTS > 1:
        cocotb.start_soon(_stream_event_monitor(dut))
    return ela


async def free_running_counter(dut, *, start: int = 0) -> None:
    """Drive probe_in with a counter that advances every sample clock, so any
    captured window must count up by exactly one per stored sample."""
    value = start
    while True:
        dut.probe_in.value = value & 0xFF
        await RisingEdge(dut.sample_clk)
        value += 1


def counter_steps(window: list[int]) -> list[int]:
    return [(window[i] - window[i - 1]) & 0xFF for i in range(1, len(window))]


@cocotb.test()
async def identity_registers(dut):
    ela = await setup(dut)
    version = await ela.read(0x0000)
    assert version & 0xFFFF == 0x4C41
    FUNCTIONAL_COVERAGE.hit("version")
    assert await ela.read(ADDR_SAMPLE_W) == SAMPLE_W
    assert await ela.read(ADDR_DEPTH) == DEPTH
    FUNCTIONAL_COVERAGE.hit("identity")


@cocotb.test()
async def features_registers(dut):
    ela = await setup(dut)
    features = await ela.read(ADDR_FEATURES)
    assert ((features >> 16) & 0xFF) == env_int("ELA_PARAM_NUM_SEGMENTS", 1)
    assert bool(features & 0x20) == bool(env_int("ELA_PARAM_DECIM_EN", 0))
    assert bool(features & 0x40) == bool(env_int("ELA_PARAM_EXT_TRIG_EN", 0))
    assert bool(features & 0x80) == bool(TIMESTAMP_W)
    FUNCTIONAL_COVERAGE.hit("features")


@cocotb.test()
async def register_roundtrip(dut):
    ela = await setup(dut)
    await ela.write(ADDR_TRIG_VALUE, 0xDEAD_BEEF)
    assert await ela.read(ADDR_TRIG_VALUE) == 0xDEAD_BEEF
    await ela.write(ADDR_TRIG_MASK, 0x5A5A_5A5A)
    assert await ela.read(ADDR_TRIG_MASK) == 0x5A5A_5A5A
    FUNCTIONAL_COVERAGE.hit("register_roundtrip")


@cocotb.test()
async def value_mask_registers_read_back_32_bits(dut):
    """Every comparator value / mask register reads back its reset value and
    then all 32 written bits, whatever SAMPLE_W, without aliasing another
    (below 32 bits the upper bits are kept in a small memory)."""
    ela = await setup(dut)
    regs = {ADDR_TRIG_VALUE: 0, ADDR_TRIG_MASK: 0xFFFF_FFFF}
    if STOR_QUAL:
        regs.update({ADDR_SQ_VALUE: 0, ADDR_SQ_MASK: 0})
    fixed = {}
    if TRIG_STAGES > 1:
        for s in range(TRIG_STAGES):
            base = ADDR_SEQ_BASE + s * 20
            regs.update({base + 4: 0, base + 8: 0xFFFF_FFFF})
            if DUAL_COMPARE:
                regs.update({base + 12: 0, base + 16: 0xFFFF_FFFF})
            else:
                fixed.update({base + 12: 0, base + 16: 0xFFFF_FFFF})
    for addr, want in {**regs, **fixed}.items():
        got = await ela.read(addr)
        assert got == want, f"reset {addr:#06x}: {got:#010x}, want {want:#010x}"
    # TRIG_MASK (reset all ones) stays unwritten: the written-since-reset
    # bit is per entry, so it must keep reading its reset value.
    untouched = ADDR_TRIG_MASK
    written = {untouched: regs[untouched]}
    for i, addr in enumerate(regs):
        if addr == untouched:
            continue
        written[addr] = (0x9E37_79B9 * (i + 1)) & 0xFFFF_FFFF
        await ela.write(addr, written[addr])
    for addr, want in {**written, **fixed}.items():
        got = await ela.read(addr)
        assert got == want, f"{addr:#06x}: {got:#010x}, want {want:#010x}"


@cocotb.test()
async def value_capture(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=2, post=3, value=8)
    await ela.arm()
    await ela.drive_counter(13)
    status = await ela.wait_done()
    assert status & 0x2 and status & 0x4 and not (status & 0x9)
    assert await ela.read(ADDR_CAPTURE_LEN) == 6
    assert (await ela.read(ADDR_DATA_BASE + 2 * 4)) & 0xFF == 8
    FUNCTIONAL_COVERAGE.hit("value_trigger")


@cocotb.test()
async def burst_active_blocks_user1_data_window(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=0, post=1, value=9)
    await ela.arm()
    await ela.drive_counter(16)
    assert await ela.wait_done() & 0x4

    normal = await ela.read(ADDR_DATA_BASE)
    assert (normal & 0xFF) == 9

    ela.dut.burst_rd_active.value = 1
    ela.dut.burst_rd_addr.value = 0
    blocked = await ela.read(ADDR_DATA_BASE)
    assert blocked == 0

    ela.dut.burst_rd_active.value = 0
    unblocked = await ela.read(ADDR_DATA_BASE)
    assert (unblocked & 0xFF) == 9
    FUNCTIONAL_COVERAGE.hit("burst_blocks_user1")


@cocotb.test()
async def randomized_value_capture(dut):
    ela = await setup(dut)
    rng = random.Random((SAMPLE_W << 16) | DEPTH)
    sample_mask = (1 << min(SAMPLE_W, 32)) - 1

    for _ in range(6):
        await ela.reset_core()
        pre = rng.randint(0, min(4, DEPTH // 2))
        post = rng.randint(0, min(4, DEPTH - pre - 1))
        start = rng.randint(0, 9)
        trigger_offset = rng.randint(pre + 1, pre + 8)
        value = (start + trigger_offset) & sample_mask

        await ela.configure_value_capture(pre=pre, post=post, value=value, mask=sample_mask)
        await ela.arm()
        await ela.drive_counter(trigger_offset + post + 8, start=start, mask=sample_mask)
        assert await ela.wait_done(250) & 0x4

        capture_len = pre + post + 1
        assert await ela.read(ADDR_CAPTURE_LEN) == capture_len
        expected = [((value - pre + i) & sample_mask) for i in range(capture_len)]
        got = [(word & sample_mask) for word in await ela.read_samples(capture_len)]
        assert got == expected

    FUNCTIONAL_COVERAGE.hit("randomized_value_capture")


@cocotb.test()
async def edge_capture(dut):
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, 1)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 2)
    await ela.write(ADDR_TRIG_VALUE, 0)
    await ela.write(ADDR_TRIG_MASK, 0x01)
    await ela.arm()
    ela.dut.probe_in.value = 0
    await ela.wait_sample(3)
    ela.dut.probe_in.value = 1
    await ela.wait_sample(1)
    ela.dut.probe_in.value = 3
    await ela.wait_sample(1)
    assert await ela.wait_done() & 0x6 == 0x6
    FUNCTIONAL_COVERAGE.hit("edge_trigger")


@cocotb.test()
async def both_mode_fires_on_value_or_change(dut):
    """TRIG_MODE 3 ("both") is value_match OR edge_detect, with or without
    comparator B: a steady sample equal to the value triggers, and so does a
    change under the mask while the value never matches."""
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_TRIG_MODE, 3)
    await ela.write(ADDR_TRIG_VALUE, 0x5A)
    await ela.write(ADDR_TRIG_MASK, 0xFF)
    ela.dut.probe_in.value = 0x5A
    await ela.wait_sample(4)
    await ela.arm()
    assert await ela.wait_done() & 0x4, "steady matching value did not trigger"

    await ela.reset_core()
    ela.dut.probe_in.value = 0x00
    await ela.wait_sample(4)
    await ela.arm()
    await ela.wait_sample(20)
    status = await ela.read(ADDR_STATUS)
    assert not status & 0x6, f"steady non-matching value triggered, status=0x{status:x}"
    ela.dut.probe_in.value = 0x01
    assert await ela.wait_done() & 0x4, "change under the mask did not trigger"


@cocotb.test()
async def overflow_and_reset(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=8, post=8, value=5)
    await ela.arm()
    await ela.drive_counter(20)
    status = 0
    for _ in range(120):
        await ela.wait_sample(1)
        status = await ela.read(ADDR_STATUS)
        if status & 0x8:
            break
    assert status & 0x8, f"overflow bit did not set: 0x{status:08x}"
    FUNCTIONAL_COVERAGE.hit("overflow")
    await ela.reset_core()
    status = await ela.read(ADDR_STATUS)
    assert status == 0
    FUNCTIONAL_COVERAGE.hit("reset")


@cocotb.test()
async def oversize_length_is_reported_not_truncated(dut):
    """A length of DEPTH must raise overflow, not wrap around.

    The host rejects pre+post+1 > depth, so this is only reachable by a JTAG
    master writing the register directly -- which is exactly what the overflow
    flag is for.  DEPTH is the first value that needs more bits than a sample
    pointer, so a core that narrows the length to pointer width sees 0 here,
    computes a small capture_len and reports no overflow at all.

    Scoped deliberately to DEPTH rather than "DEPTH or more": a value at or
    above 2**LEN_W exceeds the length field in *both* cores and wraps in both,
    so that is agreed behaviour rather than a defect.
    """
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, DEPTH)
    await ela.write(ADDR_POSTTRIG, 0)
    assert await ela.read(ADDR_PRETRIG) == DEPTH, "register readback must keep the full write"
    await ela.arm()
    # overflow latches in the arm block from pretrig_len_stage, so poll rather
    # than assume the CDC has settled by any particular sample -- the sibling
    # overflow_and_reset test polls for the same reason.
    status = 0
    for _ in range(120):
        await ela.wait_sample(1)
        status = await ela.read(ADDR_STATUS)
        if status & 0x8:
            break
    assert status & 0x8, (
        f"pretrigger={DEPTH} with depth={DEPTH} must set overflow, got 0x{status:08x}"
    )
    FUNCTIONAL_COVERAGE.hit("oversize_length")


@cocotb.test()
async def oversize_length_sum_still_reports_overflow(dut):
    """pre=DEPTH, post=DEPTH-1 overflows the *sum*, not just one field.

    pre+post+1 is 2*DEPTH here, which needs one bit more than a length field
    holds. A core that computes the overflow comparison at length width wraps
    that sum to 0 and clears overflow -- reporting the request as fine. The
    sibling test above uses post=0 and cannot catch this.
    """
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, DEPTH)
    await ela.write(ADDR_POSTTRIG, DEPTH - 1)
    await ela.arm()
    status = 0
    for _ in range(120):
        await ela.wait_sample(1)
        status = await ela.read(ADDR_STATUS)
        if status & 0x8:
            break
    assert status & 0x8, (
        f"pre={DEPTH} post={DEPTH - 1} (sum {2 * DEPTH}) must set overflow, "
        f"got 0x{status:08x}"
    )
    FUNCTIONAL_COVERAGE.hit("oversize_length_sum")


@cocotb.test()
async def posttrigger_at_depth_still_completes(dut):
    """A posttrigger of DEPTH must still terminate the capture.

    The post-trigger counter is loaded from posttrig_len, so it needs the same
    width as a length: one bit narrower cannot hold DEPTH.
    """
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, DEPTH)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 0)
    await ela.write(ADDR_TRIG_MASK, 0)
    await ela.arm()
    await ela.drive_counter(4 * DEPTH + 16)
    status = 0
    for _ in range(4 * DEPTH + 120):
        await ela.wait_sample(1)
        status = await ela.read(ADDR_STATUS)
        if status & 0x4:
            break
    assert status & 0x4, (
        f"posttrigger={DEPTH} never completed, last status=0x{status:08x}"
    )
    FUNCTIONAL_COVERAGE.hit("posttrigger_at_depth")


@cocotb.test()
async def decimation_and_external_trigger(dut):
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 3)
    assert await ela.read(ADDR_DECIM) == 3
    await ela.configure_value_capture(pre=0, post=3, value=8)
    await ela.arm()
    await ela.drive_counter(32)
    assert await ela.wait_done(250) & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 4
    FUNCTIONAL_COVERAGE.hit("decimation")

    await ela.reset_core()
    await ela.write(ADDR_TRIG_EXT, 1)
    await ela.configure_value_capture(pre=0, post=2, value=0xEE)
    await ela.arm()
    await ela.wait_sample(5)
    ela.dut.trigger_in.value = 1
    await ela.wait_sample(1)
    ela.dut.trigger_in.value = 0
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("external_trigger_or")

    await ela.reset_core()
    await ela.write(ADDR_TRIG_EXT, 2)
    await ela.configure_value_capture(pre=0, post=2, value=3)
    await ela.arm()
    await ela.drive_counter(8)
    assert not (await ela.read(ADDR_STATUS) & 0x2)
    ela.dut.probe_in.value = 3
    ela.dut.trigger_in.value = 1
    await ela.wait_sample(1)
    ela.dut.trigger_in.value = 0
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("external_trigger_and")


@cocotb.test()
async def decimation_zero_and_every4(dut):
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=0, post=3, value=3)
    await ela.arm()
    await ela.drive_counter(16)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 4
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 3
    FUNCTIONAL_COVERAGE.hit("decim_zero")

    await ela.reset_core()
    await ela.write(ADDR_DECIM, 3)
    await ela.configure_value_capture(pre=0, post=2, value=8)
    await ela.arm()
    await ela.drive_counter(40)
    assert await ela.wait_done(250) & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 3
    FUNCTIONAL_COVERAGE.hit("decim_every4")


@cocotb.test()
async def external_trigger_disabled(dut):
    ela = await setup(dut)
    await ela.write(ADDR_TRIG_EXT, 0)
    assert await ela.read(ADDR_TRIG_EXT) == 0
    await ela.configure_value_capture(pre=0, post=2, value=0xEE)
    await ela.arm()
    ela.dut.trigger_in.value = 1
    await ela.wait_sample(12)
    ela.dut.trigger_in.value = 0
    status = await ela.read(ADDR_STATUS)
    assert not (status & 0x6)
    FUNCTIONAL_COVERAGE.hit("external_trigger_disabled")


@cocotb.test()
async def trigger_out_pulse(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=0, post=1, value=3)
    await ela.arm()
    seen = 0
    for i in range(20):
        await RisingEdge(ela.dut.sample_clk)
        ela.dut.probe_in.value = i
        if int(ela.dut.trigger_out.value):
            seen += 1
    assert seen == 1
    FUNCTIONAL_COVERAGE.hit("trigger_out")


@cocotb.test()
async def timestamp_capture(dut):
    ela = await setup(dut)
    assert await ela.read(ADDR_TIMESTAMP_W) == TIMESTAMP_W
    await ela.configure_value_capture(pre=1, post=2, value=8)
    await ela.arm()
    await ela.drive_counter(30)
    assert await ela.wait_done(250) & 0x4
    ts0 = await ela.read(ADDR_TS_DATA_BASE)
    ts1 = await ela.read(ADDR_TS_DATA_BASE + 4)
    assert ts1 > ts0
    FUNCTIONAL_COVERAGE.hit("timestamp")


@cocotb.test()
async def timestamp_decimation_gap(dut):
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 1)
    await ela.configure_value_capture(pre=1, post=2, value=7)
    await ela.arm()
    await ela.drive_counter(30)
    assert await ela.wait_done(250) & 0x4
    ts0 = await ela.read(ADDR_TS_DATA_BASE)
    ts1 = await ela.read(ADDR_TS_DATA_BASE + 4)
    assert ts1 - ts0 >= 2
    FUNCTIONAL_COVERAGE.hit("timestamp_decim")


@cocotb.test()
async def timestamp_48_upper_word(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=1, post=2, value=8)
    await ela.arm()
    await ela.drive_counter(30, start=0)
    assert await ela.wait_done(250) & 0x4
    low = await ela.read(ADDR_TS_DATA_BASE)
    high = await ela.read(ADDR_TS_DATA_BASE + 4)
    assert low != 0
    assert high == 0
    FUNCTIONAL_COVERAGE.hit("timestamp_48")


@cocotb.test()
async def segmented_capture(dut):
    ela = await setup(dut)
    assert await ela.read(ADDR_NUM_SEGMENTS) == 4
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=0, post=3, value=3, mask=0x03)
    await ela.arm()
    await ela.drive_counter(80)
    status = await ela.wait_done(300)
    seg_status = await ela.read(ADDR_SEG_STATUS)
    assert status & 0x4
    assert seg_status & 0x8000_0000
    FUNCTIONAL_COVERAGE.hit("segments")


@cocotb.test()
async def soft_reset_clears_segment_metadata(dut):
    """A soft reset after a finished segmented capture refreshes CAPTURE_LEN
    and SEG_START. seg_count wraps to 0 on the last segment, so the reset
    doesn't change it; the refresh comes from done falling."""
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=0, post=1, value=3, mask=0x03)
    counter = cocotb.start_soon(free_running_counter(dut))
    await ela.arm()
    assert await ela.wait_done(300) & 0x4
    counter.cancel()
    await ela.write(ADDR_SEG_SEL, NUM_SEGMENTS - 1)
    assert await ela.read(ADDR_CAPTURE_LEN) == 2
    assert await ela.read(ADDR_SEG_START) != 0
    await ela.reset_core()
    await ela.wait_jtag(10)
    assert await ela.read(ADDR_CAPTURE_LEN) == 0
    assert await ela.read(ADDR_SEG_START) == 0


@cocotb.test()
async def capture_gen_counts_restarts(dut):
    """CAPTURE_GEN counts the CTRL writes that arm or reset the core and the
    releases of the register-side reset, nothing else: not the capture, not
    segment re-arms, not other register writes (BUG-246)."""
    ela = await setup(dut)
    assert await ela.read(ADDR_COMPARE_CAPS) & (1 << 21)
    gen = await ela.read(ADDR_CAPTURE_GEN)
    assert gen >> 16 == 0
    for ctrl in (0x1, 0x2, 0x3):
        await ela.write(ADDR_CTRL, ctrl)
        gen += 1
        assert await ela.read(ADDR_CAPTURE_GEN) == gen, f"CTRL {ctrl:#x}"
    await ela.write(ADDR_CTRL, 0)
    await ela.write(ADDR_PRETRIG, 2)
    await ela.write(ADDR_SEG_SEL, 0)
    assert await ela.read(ADDR_CAPTURE_GEN) == gen
    await ela.reset_core()
    gen += 1

    # One arm, every segment of one capture: one count.
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=0, post=3, value=3, mask=0x03)
    counter = cocotb.start_soon(free_running_counter(dut))
    await ela.arm()
    assert await ela.wait_done(300) & 0x4
    counter.cancel()
    assert await ela.read(ADDR_CAPTURE_GEN) == gen + 1
    gen += 1

    # The register-side reset clears the registers, not the count; its
    # release counts once.
    dut.jtag_rst.value = 1
    await ela.wait_jtag(3)
    dut.jtag_rst.value = 0
    await ela.wait_jtag(2)
    assert await ela.read(ADDR_CAPTURE_GEN) == gen + 1
    gen += 1

    # A release and an arm write in the same cycle count two: each can start
    # a capture.
    dut.jtag_rst.value = 1
    await ela.wait_jtag(3)
    await RisingEdge(dut.jtag_clk)
    dut.jtag_rst.value = 0
    dut.jtag_addr.value = ADDR_CTRL
    dut.jtag_wdata.value = 0x1
    dut.jtag_wr_en.value = 1
    await RisingEdge(dut.jtag_clk)
    dut.jtag_wr_en.value = 0
    await ela.wait_jtag(2)
    assert await ela.read(ADDR_CAPTURE_GEN) == (gen + 2) & 0xFFFF
    await ela.reset_core()


@cocotb.test()
async def segment_restart_keeps_the_first_sample(dut):
    """The first sample after a segment completes can trigger the next one.
    With pretrigger 0, post 3 and a trigger on low bits == 3, every segment's
    first sample matches, so the windows tile the counter with no gap."""
    ela = await setup(dut)
    await ela.configure_value_capture(pre=0, post=3, value=3, mask=0x03)
    counter = cocotb.start_soon(free_running_counter(dut))
    await ela.arm()
    assert await ela.wait_done(300) & 0x4
    counter.cancel()
    firsts = []
    for seg in range(NUM_SEGMENTS):
        await ela.write(ADDR_SEG_SEL, seg)
        window = [s & 0xFF for s in await ela.read_samples(4)]
        assert counter_steps(window) == [1, 1, 1], f"segment {seg} window {window}"
        firsts.append(window[0])
    assert counter_steps(firsts) == [4] * (NUM_SEGMENTS - 1), f"segment starts {firsts}"
    FUNCTIONAL_COVERAGE.hit("segments")


def _slices(*values: int) -> int:
    """Pack per-slice/channel probe values, slice 0 in the low bits."""
    return sum((v & ((1 << SAMPLE_W) - 1)) << (i * SAMPLE_W) for i, v in enumerate(values))


async def _slices_counter(dut) -> None:
    """Slice 0 counts with bit 7 clear, slice 1 the same count with it set."""
    value = 0
    while True:
        dut.probe_in.value = _slices(value & 0x7F, (value & 0x7F) | 0x80)
        await RisingEdge(dut.sample_clk)
        value += 1


@cocotb.test()
async def channel_switch_ignores_old_channel_samples(dut):
    """After an arm that switches channel, samples of the old channel still in
    the probe pipeline must not reach the new trigger configuration."""
    ela = await setup(dut)
    dut.probe_in.value = _slices(5, 7)
    await ela.wait_sample(12)  # slice 0, selected since reset, fills the pipe
    await ela.write(SEL_ADDR, 1)
    await ela.configure_value_capture(pre=0, post=0, value=5)
    await ela.arm()
    await ela.wait_sample(30)
    status = await ela.read(ADDR_STATUS)
    assert not status & 0x6, f"old-channel sample triggered, status=0x{status:x}"
    dut.probe_in.value = _slices(5, 5)
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("channel_switch")


@cocotb.test()
async def channel_switch_is_not_an_edge(dut):
    """The step from the old channel's last sample to the new channel's first
    is not an edge on the probe."""
    ela = await setup(dut)
    dut.probe_in.value = _slices(0x00, 0xFF)
    await ela.wait_sample(12)
    await ela.write(SEL_ADDR, 1)
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_TRIG_MODE, 2)  # changed, under the mask
    await ela.write(ADDR_TRIG_VALUE, 0)
    await ela.write(ADDR_TRIG_MASK, 0x01)
    await ela.arm()
    await ela.wait_sample(30)
    status = await ela.read(ADDR_STATUS)
    assert not status & 0x6, f"channel switch read as an edge, status=0x{status:x}"
    dut.probe_in.value = _slices(0x00, 0xFE)
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("channel_switch_edge")


@cocotb.test()
async def channel_switch_drops_old_prearm_history(dut):
    """Single-segment cores keep rolling pre-arm history in the old channel; an
    arm that switches channel must re-earn the pre-trigger window from the new
    one, so every captured sample is a new-channel (bit 7 set) sample."""
    ela = await setup(dut)
    counter = cocotb.start_soon(_slices_counter(dut))
    # A capture on slice 0 latches pre=6; the soft reset then returns to idle,
    # where the prefill rolls slice-0 history and earns the pre-trigger credit.
    await ela.configure_value_capture(pre=6, post=1, value=0, mask=0)
    await ela.arm()
    assert await ela.wait_done() & 0x4
    await ela.reset_core()
    await ela.wait_sample(40)
    await ela.write(SEL_ADDR, 1)
    await ela.configure_value_capture(pre=6, post=1, value=0x80, mask=0x80)
    await ela.arm()
    assert await ela.wait_done() & 0x4
    counter.cancel()
    window = [s & 0xFF for s in await ela.read_samples(8)]
    assert all(s & 0x80 for s in window), f"old-channel samples in window {window}"
    steps = [(window[i] - window[i - 1]) & 0x7F for i in range(1, len(window))]
    assert steps == [1] * 7, f"window {window}"
    FUNCTIONAL_COVERAGE.hit("channel_switch_history")


@cocotb.test()
async def channel_switch_rearm_drops_old_credit(dut):
    """A re-arm that switches channel while the capture is still earning its
    pre-trigger window must not keep the old channel's credit, the sample
    stored on the re-arm edge included."""
    ela = await setup(dut)
    counter = cocotb.start_soon(_slices_counter(dut))
    # Slice 0 never has bit 7 set, so this capture keeps filling its window.
    await ela.configure_value_capture(pre=12, post=1, value=0x80, mask=0x80)
    await ela.write(SEL_ADDR, 0)
    await ela.arm()
    await ela.write(SEL_ADDR, 1)  # the arm above is still earning its window
    await ela.arm()
    assert await ela.wait_done() & 0x4
    counter.cancel()
    window = [s & 0xFF for s in await ela.read_samples(14)]
    assert all(s & 0x80 for s in window), f"old-channel samples in window {window}"
    steps = [(window[i] - window[i - 1]) & 0x7F for i in range(1, len(window))]
    assert steps == [1] * 13, f"window {window}"
    FUNCTIONAL_COVERAGE.hit("channel_switch_history")


@cocotb.test()
async def rearm_mid_capture_restarts_cleanly(dut):
    """An ARM that lands while a capture is running restarts it on that clock:
    the running capture must not commit a trigger, complete, or move the write
    pointer over the restart, and STATUS.done must report only the new
    capture.  The re-arm is swept across the running capture (and the jtag /
    sample clock phases) so it meets every edge of it."""
    ela = await setup(dut)
    counter = cocotb.start_soon(free_running_counter(dut))
    # The old trigger matches once per 16 samples, so the swept re-arm meets
    # every clock of the old capture, post=0's write-free completion clock
    # included.
    for pre, post in ((1, 2), (2, 0)):
        size = pre + post + 1
        for phase in range(72):
            await ela.reset_core()
            await ela.configure_value_capture(pre=pre, post=post, value=1, mask=0x0F)
            if STOR_QUAL:
                # Qualifier that keeps every counter sample (bit 0 always
                # changes), so any hole in the window is the core's.
                await ela.write(ADDR_SQ_MODE, 9)  # CHANGED
                await ela.write(ADDR_SQ_VALUE, 0)
                await ela.write(ADDR_SQ_MASK, 0x01)
            await ela.arm()
            await ela.wait_sample(phase % 24)
            await ela.write(ADDR_TRIG_VALUE, 3)
            await ela.arm()
            assert await ela.wait_done(400) & 0x4, f"post {post} phase {phase}: no done"
            for seg in range(NUM_SEGMENTS):
                await ela.write(ADDR_SEG_SEL, seg)
                await ela.read(ADDR_SEG_SEL)
                window = [s & 0xFF for s in await ela.read_samples(size)]
                where = f"post {post} phase {phase} segment {seg} window {window}"
                assert counter_steps(window) == [1] * (size - 1), where
                assert window[pre] & 0x0F == 3, f"old trigger: {where}"
    counter.cancel()
    FUNCTIONAL_COVERAGE.hit("rearm_restart")


@cocotb.test()
async def soft_reset_drops_idle_prefill_credit(dut):
    """A soft reset during idle prefill restarts the ring and its pre-trigger
    credit.  With registered storage qualification the reset also drops the
    next sample, so credit kept across it would splice the window."""
    ela = await setup(dut)
    counter = cocotb.start_soon(free_running_counter(dut))
    pre = 96
    await ela.configure_value_capture(pre=pre, post=0, value=0, mask=0)
    await ela.write(ADDR_SQ_MODE, 9)  # CHANGED on bit 0: keeps every sample
    await ela.write(ADDR_SQ_MASK, 0x01)
    await ela.arm()  # latch pre and the qualifier
    await ela.reset_core()  # idle prefill, pre_count still below pre
    await ela.wait_sample(20)
    await ela.write(ADDR_SQ_MODE, 0)  # the next arm has no qualifier bubble
    await ela.write(ADDR_CTRL, 0x2)
    await ela.arm()
    assert await ela.wait_done(400) & 0x4
    counter.cancel()
    window = [s & 0xFF for s in await ela.read_samples(pre + 1)]
    assert counter_steps(window) == [1] * pre, f"window {window}"
    FUNCTIONAL_COVERAGE.hit("rearm_restart")


@cocotb.test()
async def probe_mux_slice_selection(dut):
    ela = await setup(dut)
    assert await ela.read(ADDR_PROBE_MUX_W) == 32
    await ela.write(ADDR_PROBE_SEL, 0)
    await ela.configure_value_capture(pre=0, post=2, value=0xAA)
    await ela.arm()
    ela.dut.probe_in.value = 0x33_22_11_00
    await ela.wait_sample(3)
    ela.dut.probe_in.value = 0x33_22_11_AA
    await ela.wait_sample(4)
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("probe_mux_slice0")

    await ela.reset_core()
    await ela.write(ADDR_PROBE_SEL, 2)
    assert await ela.read(ADDR_PROBE_SEL) == 2
    await ela.configure_value_capture(pre=0, post=2, value=0xFF)
    await ela.arm()
    ela.dut.probe_in.value = 0x33_00_11_AA
    await ela.wait_sample(3)
    ela.dut.probe_in.value = 0x33_FF_11_AA
    await ela.wait_sample(4)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 0xFF
    await ela.write(ADDR_PROBE_SEL, 3)
    assert await ela.read(ADDR_PROBE_SEL) == 3
    FUNCTIONAL_COVERAGE.hit("probe_mux")


@cocotb.test()
async def trigger_delay_startup_and_holdoff(dut):
    ela = await setup(dut)
    await ela.write(ADDR_TRIG_DELAY, 0)
    await ela.configure_value_capture(pre=2, post=3, value=8)
    await ela.arm()
    await ela.drive_counter(20)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 6
    assert await ela.read(ADDR_DATA_BASE + 2 * 4) & 0xFF == 8
    FUNCTIONAL_COVERAGE.hit("trigger_delay_zero")

    await ela.reset_core()
    await ela.write(ADDR_TRIG_DELAY, 4)
    assert await ela.read(ADDR_TRIG_DELAY) == 4
    await ela.configure_value_capture(pre=2, post=3, value=8)
    await ela.arm()
    await ela.drive_counter(24)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 6
    assert await ela.read(ADDR_DATA_BASE + 2 * 4) & 0xFF == 12
    FUNCTIONAL_COVERAGE.hit("trigger_delay")

    await ela.write(ADDR_STARTUP_ARM, 1)
    await ela.reset_core()
    await ela.wait_sample(12)
    assert await ela.read(ADDR_STATUS) & 0x1
    ela.dut.probe_in.value = 0
    await ela.drive_counter(12)
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("startup_arm")

    await ela.write(ADDR_TRIG_HOLDOFF, 4)
    assert await ela.read(ADDR_TRIG_HOLDOFF) == 4
    await ela.reset_core()
    # Holdoff counts cycles at the comparator; the probe pipeline lets earlier
    # counter values reach it after the window, so pick one still inside.
    await ela.configure_value_capture(pre=0, post=2, value=3 - PROBE_PIPE)
    await ela.arm()
    await ela.drive_counter(16)
    status = await ela.read(ADDR_STATUS)
    assert not (status & 0x6)
    await ela.reset_core()
    await ela.configure_value_capture(pre=0, post=2, value=6)
    await ela.arm()
    await ela.drive_counter(20)
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("trigger_holdoff")


@cocotb.test()
async def ctrl_cmd_busy_clears_after_the_arm(dut):
    """STATUS[4] (ARM / RESET in flight) must not clear before the command
    has armed the core: for ARM, its arm latch; for RESET with STARTUP_ARM,
    the startup arm one sample clock later.  A slow sample clock opens the
    window where a host would otherwise replace the snapshot early."""
    ela = await setup(dut, sample_period_ns=200)
    await ela.configure_value_capture(pre=0, post=2, value=0xFF)
    ela.dut.probe_in.value = 0
    for ctrl, startup_arm in ((0x1, 0), (0x2, 1)):
        await ela.write(ADDR_STARTUP_ARM, startup_arm)
        await ela.write(ADDR_CTRL, 0x2)
        for _ in range(200):
            if not await ela.read(ADDR_STATUS) & 0x10:
                break
        await ela.write(ADDR_CTRL, ctrl)
        status = await ela.read(ADDR_STATUS)
        assert status & 0x10, f"STATUS[4] not set after CTRL 0x{ctrl:x}: 0x{status:x}"
        for _ in range(200):
            status = await ela.read(ADDR_STATUS)
            if not status & 0x10:
                break
        else:
            raise AssertionError(f"STATUS[4] stuck after CTRL 0x{ctrl:x}")
        assert status & 0x1, (
            f"STATUS[4] cleared before CTRL 0x{ctrl:x} armed: status=0x{status:x}"
        )
    await ela.write(ADDR_STARTUP_ARM, 0)


@cocotb.test()
async def boot_startup_arm_holds_status4(dut):
    """A STARTUP_ARM=1 core leaves reset with a startup arm still to come,
    which reads the *_hold snapshot: STATUS[4] stays set until it happens,
    even while the sample clock has not started."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    dut.sample_clk.value = 0
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    dut.probe_in.value = 0
    dut.trigger_in.value = 0
    dut.jtag_wr_en.value = 0
    dut.jtag_rd_en.value = 0
    dut.jtag_addr.value = 0
    dut.jtag_wdata.value = 0
    if hasattr(dut, "burst_rd_active"):
        dut.burst_rd_active.value = 0
    dut.burst_rd_addr.value = 0
    ela = ElaDriver(dut)
    await ela.wait_jtag(4)
    dut.sample_rst.value = 0
    await ela.wait_jtag(2)
    dut.jtag_rst.value = 0
    # Read at once: the bit must be set from the first jtag_clk after reset.
    for _ in range(3):
        status = await ela.read(ADDR_STATUS)
        assert status & 0x10, f"STATUS[4] clear before the startup arm: 0x{status:x}"
        assert not status & 0x1
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    for _ in range(50):
        status = await ela.read(ADDR_STATUS)
        if not status & 0x10:
            break
    else:
        raise AssertionError("STATUS[4] stuck after the sample clock started")
    # The reset trigger mask matches anything, so the arm may have triggered
    # and finished already: armed, triggered or done all show it happened.
    assert status & 0x7, f"STATUS[4] cleared before the startup arm: 0x{status:x}"


@cocotb.test()
async def input_pipe_captures(dut):
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=0, post=0, value=0)
    await ela.arm()
    await ela.drive_counter(1200)
    assert await ela.wait_done(400) & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 1
    assert await ela.read(ADDR_SEG_STATUS) & 0x8000_0000

    await ela.reset_core()
    await ela.configure_value_capture(pre=50, post=100, value=64)
    await ela.arm()
    await ela.drive_counter(1400)
    assert await ela.wait_done(500) & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 151
    FUNCTIONAL_COVERAGE.hit("input_pipe")


@cocotb.test()
async def input_pipe_holdoff_late_ext_pulse(dut):
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 0)
    await ela.write(ADDR_TRIG_MASK, 0)
    await ela.write(ADDR_TRIG_EXT, 2)
    await ela.write(ADDR_TRIG_HOLDOFF, 4)
    await ela.wait_sample(12)
    await ela.arm()
    ela.dut.trigger_in.value = 0
    for cycle in range(320):
        ela.dut.probe_in.value = cycle & 0xFF
        in_pulse = any(start <= cycle <= start + 15 for start in (20, 90, 160, 230))
        ela.dut.trigger_in.value = 1 if in_pulse else 0
        await RisingEdge(ela.dut.sample_clk)
    ela.dut.trigger_in.value = 0
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 3
    assert await ela.read(ADDR_SEG_STATUS) & 0x8000_0000
    FUNCTIONAL_COVERAGE.hit("input_pipe_holdoff_ext")


@cocotb.test()
async def full_depth_capture(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=2, post=5, value=4)
    await ela.arm()
    await ela.drive_counter(20)
    await ela.wait_sample(40)
    assert await ela.read(ADDR_STATUS) & 0x4
    data = await ela.read_samples(3)
    assert data[0] & 0xFF == 2
    assert data[2] & 0xFF == 4
    FUNCTIONAL_COVERAGE.hit("full_depth")


@cocotb.test()
async def decimated_trigger_anchor(dut):
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 3)
    await ela.configure_value_capture(pre=0, post=1, value=0x13)
    await ela.arm()
    await ela.drive_counter(40)
    assert await ela.wait_done(250) & 0x4
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 0x13
    FUNCTIONAL_COVERAGE.hit("decimation")


@cocotb.test()
async def early_pretrigger_waits_for_fill(dut):
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 3)
    await ela.configure_value_capture(pre=2, post=2, value=1)
    await ela.arm()
    await ela.drive_counter(290)
    await ela.wait_sample(40)
    assert await ela.read(ADDR_STATUS) & 0x4
    data = await ela.read_samples(3)
    assert data[0] & 0xFF == 251
    assert data[1] & 0xFF == 255
    assert data[2] & 0xFF == 1
    FUNCTIONAL_COVERAGE.hit("early_pretrigger")


@cocotb.test()
async def sequencer_count_target_one(dut):
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_SEQ_BASE + 0, 0x0000_1000)
    await ela.write(ADDR_SEQ_BASE + 4, 7)
    await ela.write(ADDR_SEQ_BASE + 8, 0xFF)
    await ela.arm()
    await ela.drive_counter(16)
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("sequencer")


@cocotb.test()
async def wide_sample_readback(dut):
    ela = await setup(dut)
    sample = 0x1111_2222_3333
    await ela.configure_value_capture(pre=0, post=0, value=0x33, mask=0xFF)
    await ela.arm()
    ela.dut.probe_in.value = sample
    await ela.wait_sample(8)
    assert await ela.wait_done() & 0x4
    low = await ela.read(ADDR_DATA_BASE)
    high = await ela.read(ADDR_DATA_BASE + 4)
    assert low == 0x2222_3333
    assert high == 0x0000_1111
    FUNCTIONAL_COVERAGE.hit("wide_sample")


@cocotb.test()
async def narrow_comparators_ignore_upper_bits(dut):
    """Above 32 bits, sequencer comparators A and B only see the low 32 bits
    (their value/mask registers are 32 bits wide): a change confined to the
    upper bits never fires CHANGED, a change in bit 0 does."""
    assert SAMPLE_W > 32
    ela = await setup(dut)
    upper = ((1 << SAMPLE_W) - 1) ^ 0xFFFF_FFFF
    for name, cfg, regs in (
        ("A", 0x0000_1008, (ADDR_SEQ_BASE + 4, ADDR_SEQ_BASE + 8)),
        ("B", 0x0000_1180, (ADDR_SEQ_BASE + 12, ADDR_SEQ_BASE + 16)),
    ):
        await ela.write(ADDR_CTRL, 0x2)
        await ela.wait_sample(8)
        await ela.write(ADDR_PRETRIG, 0)
        await ela.write(ADDR_POSTTRIG, 0)
        await ela.write(ADDR_SEQ_BASE + 0, cfg)  # final, CHANGED on A or B
        await ela.write(regs[0], 0)
        await ela.write(regs[1], 0xFFFF_FFFF)
        ela.dut.probe_in.value = 0
        await ela.arm()
        await ela.wait_sample(4)
        for i in range(16):
            ela.dut.probe_in.value = upper if i % 2 == 0 else 0
            await RisingEdge(ela.dut.sample_clk)
        await ela.wait_sample(6)
        status = await ela.read(ADDR_STATUS)
        assert not status & 0x4, f"{name}: fired on upper bits only, status={status:#x}"
        ela.dut.probe_in.value = 1
        assert await ela.wait_done() & 0x4, f"{name}: bit 0 change did not fire"


@cocotb.test()
async def deep_timestamp_base_does_not_alias_data(dut):
    """A deep wide core puts the timestamp window base past 0xFFFF.  Every
    16-bit register address is then below it, so DATA window reads must
    return sample words, never timestamps (a base compared as 16 bits wraps
    onto ADDR_DATA_BASE).  COMPARE_CAPS bit 19 advertises the full-width
    compare."""
    assert TIMESTAMP_W > 0 and ADDR_TS_DATA_BASE > 0xFFFF
    ela = await setup(dut)
    assert await ela.read(ADDR_COMPARE_CAPS) & (1 << 19)
    words = [0xA500_0033] + [0xA500_0000 | (i << 16) | 0x5A5A for i in range(1, WORDS_PER_SAMPLE)]
    sample = sum(w << (32 * i) for i, w in enumerate(words))
    await ela.configure_value_capture(pre=0, post=2, value=0x33, mask=0xFF)
    await ela.arm()
    ela.dut.probe_in.value = sample
    await ela.wait_sample(8)
    assert await ela.wait_done() & 0x4
    for idx in (0, 2):
        base = ADDR_DATA_BASE + idx * WORDS_PER_SAMPLE * 4
        got = [await ela.read(base + 4 * i) for i in range(WORDS_PER_SAMPLE)]
        assert got == words, f"sample {idx}: {[hex(w) for w in got]}"


@cocotb.test()
async def data_offset_moves_the_window(dut):
    """DATA_OFFSET moves every DATA / timestamp window read by its value in
    words: the DATA words, then the timestamp words, then 0."""
    assert TIMESTAMP_W == 32
    ela = await setup(dut)
    assert await ela.read(ADDR_COMPARE_CAPS) & (1 << 20)
    await ela.configure_value_capture(pre=1, post=4, value=8)
    await ela.arm()
    await ela.drive_counter(30)
    assert await ela.wait_done(250) & 0x4
    data = [await ela.read(ADDR_DATA_BASE + 4 * i) for i in range(6)]
    ts = [await ela.read(ADDR_TS_DATA_BASE + 4 * i) for i in range(6)]
    assert [d & 0xFF for d in data] == list(range(7, 13))
    total = DEPTH * (WORDS_PER_SAMPLE + 1)

    await ela.write(ADDR_DATA_OFFSET, 2)
    assert await ela.read(ADDR_DATA_OFFSET) == 2
    assert [await ela.read(ADDR_DATA_BASE + 4 * i) for i in range(4)] == data[2:6]
    # The timestamp window's own addresses move too.
    assert await ela.read(ADDR_TS_DATA_BASE) == ts[2]
    # Into the timestamp window from the DATA window's addresses.
    await ela.write(ADDR_DATA_OFFSET, DEPTH * WORDS_PER_SAMPLE + 1)
    assert [await ela.read(ADDR_DATA_BASE + 4 * i) for i in range(3)] == ts[1:4]
    # Past both windows: 0, however large the offset. DATA_OFFSET reads back as
    # written, so only the window shows an offset that wrapped around.
    past = [1 << bit for bit in range(32) if 1 << bit >= total]
    for offset in (total, total + 7, *past, 0xFFFF_FFFF):
        await ela.write(ADDR_DATA_OFFSET, offset)
        assert await ela.read(ADDR_DATA_OFFSET) == offset
        assert await ela.read(ADDR_DATA_BASE) == 0
    await ela.write(ADDR_DATA_OFFSET, 0)
    assert [await ela.read(ADDR_DATA_BASE + 4 * i) for i in range(6)] == data

    # A host that never writes DATA_OFFSET arms or resets before reading, and
    # either clears an offset another session left (BUG-236).
    for ctrl in (0x2, 0x1, 0x3):
        await ela.write(ADDR_DATA_OFFSET, 5)
        await ela.write(ADDR_CTRL, ctrl)
        assert await ela.read(ADDR_DATA_OFFSET) == 0, f"CTRL {ctrl:#x} kept DATA_OFFSET"
    # The window moves back with it, before anything writes DATA_OFFSET again.
    ela.dut.probe_in.value = 0x55
    for ctrl in (0x2, 0x1, 0x3):
        await ela.write(ADDR_DATA_OFFSET, total)
        assert await ela.read(ADDR_DATA_BASE) == 0
        await ela.write(ADDR_CTRL, ctrl)
        await ela.wait_jtag(40)
        assert await ela.read(ADDR_DATA_BASE) != 0, f"CTRL {ctrl:#x} left the window moved"
    # Other CTRL writes leave it.
    await ela.write(ADDR_DATA_OFFSET, 5)
    await ela.write(ADDR_CTRL, 0)
    assert await ela.read(ADDR_DATA_OFFSET) == 5
    await ela.write(ADDR_DATA_OFFSET, 0)


@cocotb.test()
async def data_offset_reaches_deep_timestamps(dut):
    """256 x 2048: no 16-bit address reaches the timestamp window (0x10100);
    DATA_OFFSET does."""
    assert TIMESTAMP_W > 0 and ADDR_TS_DATA_BASE > 0xFFFF
    ela = await setup(dut)
    await ela.configure_value_capture(pre=0, post=3, value=0x33, mask=0xFF)
    await ela.arm()
    ela.dut.probe_in.value = 0x33
    await ela.wait_sample(8)
    assert await ela.wait_done() & 0x4
    await ela.write(ADDR_DATA_OFFSET, DEPTH * WORDS_PER_SAMPLE)
    ts = [await ela.read(ADDR_DATA_BASE + 4 * i) for i in range(4)]
    await ela.write(ADDR_DATA_OFFSET, 0)
    assert [b - a for a, b in zip(ts, ts[1:])] == [1, 1, 1], ts
    # A sample word read through the offset matches its window address.
    await ela.write(ADDR_DATA_OFFSET, 2 * WORDS_PER_SAMPLE)
    moved = await ela.read(ADDR_DATA_BASE)
    await ela.write(ADDR_DATA_OFFSET, 0)
    assert moved == await ela.read(ADDR_DATA_BASE + 2 * WORDS_PER_SAMPLE * 4)


@cocotb.test()
async def wide_trigger_upper_bit(dut):
    """WIDE_TRIG: program comparator A above bit 31 through the WIDE window and
    prove the trigger fires on a high bit the 32-bit register path can't reach.

    Runs against both the Verilog and VHDL ELA (HDL parity for WIDE_TRIG)."""
    ela = await setup(dut)
    caps = await ela.read(ADDR_COMPARE_CAPS)
    assert caps & (1 << 18), f"WIDE_TRIG not advertised: caps=0x{caps:08x}"

    bit = 35                      # word 1, offset 3 — unreachable via the 32-bit path
    word, off = bit // 32, bit % 32
    assert bit < SAMPLE_W and word < WORDS_PER_SAMPLE
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 0)          # low 32 bits: value 0 …
    await ela.write(ADDR_TRIG_MASK, 0)           # … masked out (don't care)
    await ela.write(ADDR_WIDE_SEL, word << 4)    # word 1, value slot
    await ela.write(ADDR_WIDE_DATA, 1 << off)
    await ela.write(ADDR_WIDE_SEL, (word << 4) | 1)  # word 1, mask slot
    await ela.write(ADDR_WIDE_DATA, 1 << off)
    assert await ela.read(ADDR_WIDE_SEL) == ((word << 4) | 1)
    assert await ela.read(ADDR_WIDE_DATA) == env_int("ELA_PARAM_BUILD_ID", 0)

    # Control: every low bit set but the trigger bit clear -> must not fire.
    await ela.arm()
    ela.dut.probe_in.value = (1 << 32) - 1
    await ela.wait_sample(12)
    status = await ela.read(ADDR_STATUS)
    assert not (status & 0x4), f"false trigger with bit {bit} clear: 0x{status:08x}"

    # Assert the high bit -> must fire (still armed from above).
    ela.dut.probe_in.value = 1 << bit
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("wide_trigger")


@cocotb.test()
async def config_minimal(dut):
    ela = await setup(dut)
    assert await ela.read(ADDR_FEATURES) == 0x0001_0101
    assert await ela.read(ADDR_COMPARE_CAPS) == 0x007A_01C3
    disabled_regs = (
        ADDR_SQ_MODE, ADDR_SQ_VALUE, ADDR_SQ_MASK,
        ADDR_CHAN_SEL, ADDR_DECIM, ADDR_TRIG_EXT,
        ADDR_SEG_SEL, ADDR_PROBE_SEL,
    )
    for addr in disabled_regs:
        await ela.write(addr, 0xFFFF)
        assert await ela.read(addr) == 0
    assert await ela.read(ADDR_SEG_STATUS) == 0x8000_0000
    FUNCTIONAL_COVERAGE.hit("identity")


@cocotb.test()
async def config_user1_disabled(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=1, post=2, value=5)
    await ela.arm()
    await ela.drive_counter(20)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_DATA_BASE) == 0
    # No window, so no DATA_OFFSET either.
    assert not await ela.read(ADDR_COMPARE_CAPS) & (1 << 20)
    await ela.write(ADDR_DATA_OFFSET, 5)
    assert await ela.read(ADDR_DATA_OFFSET) == 0
    FUNCTIONAL_COVERAGE.hit("user1_disabled")


@cocotb.test()
async def sequencer_mode9_never_fires(dut):
    """Compare mode 9 (EQ or CHANGED) belongs to the single-stage comparator
    behind TRIG_MODE 3.  A sequencer stage written with it by a raw register
    write never fires, even with a zero mask (everything equal)."""
    ela = await setup(dut)
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_SEQ_BASE + 0, 0x0000_1009)   # final stage, A only, mode 9
    await ela.write(ADDR_SEQ_BASE + 4, 0)
    await ela.write(ADDR_SEQ_BASE + 8, 0)
    ela.dut.probe_in.value = 0
    await ela.arm()
    for value in (0, 0, 1, 2, 2, 3):
        ela.dut.probe_in.value = value
        await ela.wait_sample(4)
    status = await ela.read(ADDR_STATUS)
    assert not status & 0x6, f"sequencer mode 9 fired, status=0x{status:x}"


@cocotb.test()
async def config_rel_compare(dut):
    ela = await setup(dut)
    assert await ela.read(ADDR_COMPARE_CAPS) == 0x007A_01FF
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_SEQ_BASE + 0, 0x0000_1002)
    await ela.write(ADDR_SEQ_BASE + 4, 10)
    await ela.write(ADDR_SEQ_BASE + 8, 0xFF)
    await ela.arm()
    ela.dut.probe_in.value = 0x20
    for _ in range(40):
        await RisingEdge(ela.dut.sample_clk)
        if int(ela.dut.probe_in.value) > 0:
            ela.dut.probe_in.value = int(ela.dut.probe_in.value) - 1
    assert await ela.wait_done() & 0x4
    FUNCTIONAL_COVERAGE.hit("rel_compare")


@cocotb.test()
async def config_rel_compare_modes(dut):
    """LT, GT, LEQ and GEQ each trigger on the first sample that meets them,
    through the sequencer's relational comparator (one < plus ==)."""
    ela = await setup(dut)
    value = 0x40
    cases = (
        (2, range(0x50, 0x30, -1), 0x3F),  # LT
        (3, range(0x30, 0x50), 0x41),      # GT
        (4, range(0x50, 0x30, -1), 0x40),  # LEQ
        (5, range(0x30, 0x50), 0x40),      # GEQ
    )
    for mode, ramp, want in cases:
        await ela.write(ADDR_CTRL, 0x2)
        await ela.wait_sample(8)
        await ela.write(ADDR_PRETRIG, 0)
        await ela.write(ADDR_POSTTRIG, 1)
        await ela.write(ADDR_SEQ_BASE + 0, 0x0000_1000 | mode)
        await ela.write(ADDR_SEQ_BASE + 4, value)
        await ela.write(ADDR_SEQ_BASE + 8, 0xFF)
        ela.dut.probe_in.value = ramp[0]
        await ela.arm()
        await ela.wait_sample(4)
        for v in ramp:
            ela.dut.probe_in.value = v
            await RisingEdge(ela.dut.sample_clk)
        assert await ela.wait_done() & 0x4, f"mode {mode}: no trigger"
        first = (await ela.read_samples(1))[0] & 0xFF
        assert first == want, f"mode {mode}: trigger sample {first:#x}, want {want:#x}"


@cocotb.test()
async def config_combo_sq_segments(dut):
    ela = await setup(dut)
    features = await ela.read(ADDR_FEATURES)
    assert features & 0x10
    assert ((features >> 16) & 0xFF) == 4
    assert await ela.read(ADDR_COMPARE_CAPS) == 0x00FB_01FF  # bit 23: segment ring
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_SQ_MODE, 2)  # NEQ
    await ela.write(ADDR_SQ_VALUE, 0)
    await ela.write(ADDR_SQ_MASK, 1)
    await ela.write(ADDR_SEQ_BASE + 0, 0x0000_1306)
    await ela.write(ADDR_SEQ_BASE + 4, 0)
    await ela.write(ADDR_SEQ_BASE + 8, 0xFF)
    await ela.write(ADDR_SEQ_BASE + 12, 0)
    await ela.write(ADDR_SEQ_BASE + 16, 0xFF)
    await ela.arm()
    await ela.drive_counter(80)
    assert await ela.read(ADDR_CAPTURE_LEN) == 3
    assert await ela.read(ADDR_SEG_STATUS) & 0x1
    FUNCTIONAL_COVERAGE.hit("storage_qualifier")
    FUNCTIONAL_COVERAGE.hit("segments")


@cocotb.test()
async def burst_start_register(dut):
    ela = await setup(dut)
    await ela.configure_value_capture(pre=0, post=1, value=3)
    await ela.arm()
    await ela.drive_counter(12)
    assert await ela.wait_done() & 0x4
    before = int(ela.dut.burst_start.value)
    await ela.write(ADDR_BURST_PTR, 0)
    await ela.wait_jtag(1)
    after = int(ela.dut.burst_start.value)
    assert before != after
    FUNCTIONAL_COVERAGE.hit("burst_start")


@cocotb.test()
async def segmented_single_pulse_stalls(dut):
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 0)
    await ela.write(ADDR_TRIG_MASK, 0)
    await ela.write(ADDR_TRIG_EXT, 2)
    await ela.write(ADDR_TRIG_HOLDOFF, 4)
    await ela.wait_sample(12)
    await ela.arm()
    ela.dut.trigger_in.value = 0
    for cycle in range(220):
        ela.dut.probe_in.value = cycle & 0xFF
        ela.dut.trigger_in.value = 1 if 8 <= cycle <= 11 else 0
        await RisingEdge(ela.dut.sample_clk)
    ela.dut.trigger_in.value = 0
    await ela.wait_sample(40)
    status = await ela.read(ADDR_STATUS)
    seg_status = await ela.read(ADDR_SEG_STATUS)
    assert not (status & 0x4)
    assert not (seg_status & 0x8000_0000)
    assert seg_status & 0x3 == 1
    FUNCTIONAL_COVERAGE.hit("segmented_single_pulse_stall")


@cocotb.test()
async def segmented_rearm_pulses_complete(dut):
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 0)
    await ela.write(ADDR_TRIG_MASK, 0)
    await ela.write(ADDR_TRIG_EXT, 2)
    await ela.write(ADDR_TRIG_HOLDOFF, 4)
    await ela.wait_sample(12)
    await ela.arm()
    ela.dut.trigger_in.value = 0
    for cycle in range(320):
        ela.dut.probe_in.value = cycle & 0xFF
        in_pulse = any(start <= cycle <= start + 3 for start in (8, 80, 152, 224))
        ela.dut.trigger_in.value = 1 if in_pulse else 0
        await RisingEdge(ela.dut.sample_clk)
    ela.dut.trigger_in.value = 0
    assert await ela.wait_done() & 0x4
    seg_status = await ela.read(ADDR_SEG_STATUS)
    assert seg_status & 0x8000_0000
    FUNCTIONAL_COVERAGE.hit("segmented_rearm_pulses")


@cocotb.test()
async def rolling_prehistory_and_rearm(dut):
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 8)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 255)
    await ela.write(ADDR_TRIG_MASK, 0xFF)
    await ela.write(ADDR_TRIG_EXT, 1)
    ela.dut.probe_in.value = 0
    await ela.drive_counter(24)
    await ela.arm()
    ela.dut.trigger_in.value = 0
    for cycle in range(40):
        await RisingEdge(ela.dut.sample_clk)
        ela.dut.probe_in.value = (int(ela.dut.probe_in.value) + 1) & 0xFF
        ela.dut.trigger_in.value = 1 if 2 <= cycle <= 4 else 0
    await ela.wait_sample(40)
    assert await ela.read(ADDR_STATUS) & 0x4
    first = await ela.read_samples(10)
    assert first[0] & 0xFF == 24
    # The pulse spans probe values 27..29.  The idle history already holds
    # the pre-trigger window when the arm lands (BUG-336), so the first of
    # them is the marked sample; the probe sits at 24 while the arm crosses.
    assert first[8] & 0xFF == 27
    assert first[9] & 0xFF == 28
    FUNCTIONAL_COVERAGE.hit("rolling_prehistory")

    ela.dut.probe_in.value = 80
    ela.dut.trigger_in.value = 0
    await ela.drive_counter(6, start=80)
    await ela.arm()
    for cycle in range(40):
        await RisingEdge(ela.dut.sample_clk)
        ela.dut.probe_in.value = (int(ela.dut.probe_in.value) + 1) & 0xFF
        ela.dut.trigger_in.value = 1 if 2 <= cycle <= 4 else 0
    await ela.wait_sample(40)
    assert await ela.read(ADDR_STATUS) & 0x4
    # Writes were frozen for the whole readout of the first capture, so the
    # rolling history has a hole in it.  The core must re-earn pretrig_len
    # fresh samples before a trigger can commit, which makes the second
    # window one contiguous run holding nothing from before the re-arm.
    second = await ela.read_samples(11)
    window = [s & 0xFF for s in second]
    # The probe is only advanced by the loop below, so it sits at 86 for the
    # few sample clocks the JTAG arm write takes: a held value is faithful
    # data, not a seam.  A splice shows up as a *gap* -- a step of neither 0
    # nor 1 -- so that is what to forbid.
    steps = [(window[i] - window[i - 1]) & 0xFF for i in range(1, len(window))]
    assert all(d in (0, 1) for d in steps), (
        f"second capture window is spliced: {window} (steps {steps})"
    )
    # drive_counter(6, start=80) leaves the probe at 86 when arm() is issued,
    # so the floor is 86: a floor of 80 would admit the pre-arm samples 80..85
    # this is meant to exclude, and the pre-fix window started at ~31.
    assert window[0] >= 86, (
        f"second capture window reaches back before the re-arm: {window} "
        f"(first capture ended at {first[9] & 0xFF})"
    )
    FUNCTIONAL_COVERAGE.hit("rolling_rearm_history")


# -- Verilog/VHDL parity regressions ------------------------------------------
# Each of these checks the captured window itself, not just completion: the
# divergences they cover all completed normally and returned the wrong data.


@cocotb.test()
async def segmented_windows_are_contiguous(dut):
    """Arming must restart segment 0 at address 0 even while idle prefill is
    storing; otherwise segment 0 mixes pre-arm samples into its window."""
    ela = await setup(dut)
    await ela.configure_value_capture(pre=2, post=1, value=0, mask=0)
    counter = cocotb.start_soon(free_running_counter(dut))
    await ela.wait_sample(30)
    await ela.arm()
    assert await ela.wait_done(300) & 0x4
    counter.cancel()
    for seg in range(4):
        await ela.write(ADDR_SEG_SEL, seg)
        window = [s & 0xFF for s in await ela.read_samples(4)]
        assert counter_steps(window) == [1, 1, 1], f"segment {seg} window {window}"
    FUNCTIONAL_COVERAGE.hit("segments")


@cocotb.test()
async def sequencer_final_stage_counts_to_target(dut):
    """A final stage with count target 2 triggers on its second hit."""
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_SEQ_BASE + 0, (2 << 16) | 0x1000)  # final, target 2, EQ
    await ela.write(ADDR_SEQ_BASE + 4, 3)
    await ela.write(ADDR_SEQ_BASE + 8, 0x03)
    await ela.arm()
    await ela.drive_counter(32)
    assert await ela.wait_done() & 0x4
    # Hits at 3 and 7; the second one is the trigger sample.
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 7
    FUNCTIONAL_COVERAGE.hit("sequencer")


async def _final_stage_hits_after_holdoff(ela, target: int, hits: tuple[int, ...]) -> int | None:
    """Arm a final stage matching low nibble 3 behind an 8-cycle holdoff and put
    its hits at the given sample cycles after arm.  Every sample carries its
    cycle number in the high nibble; returns that of the trigger sample, or
    None if the capture never triggered."""
    dut = ela.dut
    await ela.reset_core()
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_SEQ_BASE + 0, (target << 16) | 0x1000)  # final, EQ
    await ela.write(ADDR_SEQ_BASE + 4, 3)
    await ela.write(ADDR_SEQ_BASE + 8, 0x0F)
    await ela.write(ADDR_TRIG_HOLDOFF, 8)
    dut.probe_in.value = 0
    await ela.arm()
    for cycle in range(40):
        dut.probe_in.value = ((cycle & 0xF) << 4) | (3 if cycle in hits else 0)
        await RisingEdge(dut.sample_clk)
    dut.probe_in.value = 0
    if not await ela.read(ADDR_STATUS) & 0x4:
        return None
    return (await ela.read(ADDR_DATA_BASE) & 0xFF) >> 4


@cocotb.test()
async def sequencer_next_stage_ignores_previous_stage_match(dut):
    """Stage 0 matches 5 and advances to stage 1, which matches 7.  A second 5
    straight after the first is a stage-0 match only; it must not fire the
    final stage."""
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 0)
    await ela.write(ADDR_SEQ_BASE + 0, 1 << 10)  # EQ, next stage 1
    await ela.write(ADDR_SEQ_BASE + 4, 5)
    await ela.write(ADDR_SEQ_BASE + 8, 0xFF)
    await ela.write(ADDR_SEQ_BASE + 20, 0x1000)  # EQ, final
    await ela.write(ADDR_SEQ_BASE + 24, 7)
    await ela.write(ADDR_SEQ_BASE + 28, 0xFF)
    dut.probe_in.value = 0
    await ela.arm()
    for cycle in range(40):
        dut.probe_in.value = 5 if cycle in (10, 11) else 0
        await RisingEdge(dut.sample_clk)
    await ela.wait_sample(8)
    assert not await ela.read(ADDR_STATUS) & 0x6, "a stage-0 match fired stage 1"
    for cycle in range(8):
        dut.probe_in.value = 7 if cycle == 2 else 0
        await RisingEdge(dut.sample_clk)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 7
    FUNCTIONAL_COVERAGE.hit("sequencer")


def _seq_reference(stages: list[dict], symbols: list[int]) -> int | None:
    """Cycle reference for the trigger sequencer on EQ predicates.

    Each sample is checked against the stage active when that sample is
    decided.  Returns the index of the sample that fires the final stage, or
    None.  Mirrors the RTL priority: a final stage's hit with its count
    reached triggers; a non-final one advances (count reset); any other stage
    hit only counts; a miss keeps the count.
    """
    state = 0
    counter = 0
    for i, sym in enumerate(symbols):
        st = stages[state]
        a = sym == st["va"]
        b = sym == st["vb"] if DUAL_COMPARE else False
        hit = (a, b, a and b, a or b)[st["combine"] if DUAL_COMPARE else 0]
        if not hit:
            continue
        reached = st["count"] == 0 or counter + 1 >= st["count"]
        if st["final"] and reached:
            return i
        if reached:
            state, counter = st["next"], 0
        else:
            counter += 1
    return None


@cocotb.test()
async def sequencer_matches_cycle_reference(dut):
    """Random sequencer programs against the cycle reference: adjacent-stage
    matches, identical adjacent predicates, backward jumps, self-loops, counts
    and A/B combine.  Symbols 1..3 sit in the low nibble (EQ, mask 0x0F); the
    high nibble carries the sample index so the stored trigger sample names
    the sample that fired."""
    ela = await setup(dut)
    rng = random.Random(0x5E9 + INPUT_PIPE * 31 + TRIG_STAGES)
    lead = 8 + INPUT_PIPE
    fired = 0
    for trial in range(30):
        stages = []
        for idx in range(TRIG_STAGES):
            stages.append({
                "va": rng.randint(1, 3),
                "vb": rng.randint(1, 3),
                "combine": rng.randint(0, 3),
                "next": rng.randrange(TRIG_STAGES),
                "final": rng.random() < (0.5 if idx else 0.15),
                "count": rng.choice((0, 1, 1, 2, 3)),
            })
        if not any(st["final"] for st in stages):
            stages[rng.randrange(TRIG_STAGES)]["final"] = True
        symbols = [rng.choice((0, 1, 2, 3)) for _ in range(24)]
        expected = _seq_reference(stages, symbols)

        await ela.reset_core()
        await ela.write(ADDR_PRETRIG, 0)
        await ela.write(ADDR_POSTTRIG, 0)
        for idx, st in enumerate(stages):
            cfg = ((st["combine"] << 8) | (st["next"] << 10)  # modes A/B = 0 (EQ)
                   | (int(st["final"]) << 12) | (st["count"] << 16))
            base = ADDR_SEQ_BASE + idx * 20
            await ela.write(base + 0, cfg)
            await ela.write(base + 4, st["va"])
            await ela.write(base + 8, 0x0F)
            await ela.write(base + 12, st["vb"])
            await ela.write(base + 16, 0x0F)
        dut.probe_in.value = 0
        await ela.arm()
        for _ in range(lead):
            await RisingEdge(dut.sample_clk)
        for i, sym in enumerate(symbols):
            dut.probe_in.value = ((i & 0xF) << 4) | sym
            await RisingEdge(dut.sample_clk)
        dut.probe_in.value = 0
        await ela.wait_sample(8 + INPUT_PIPE)
        status = await ela.read(ADDR_STATUS)
        program = (stages, symbols)
        if expected is None:
            assert not status & 0x6, f"trial {trial}: fired, reference did not: {program}"
            continue
        fired += 1
        assert status & 0x4, f"trial {trial}: reference fires at {expected}: {program}"
        got = await ela.read(ADDR_DATA_BASE) & 0xFF
        want = ((expected & 0xF) << 4) | symbols[expected]
        assert got == want, f"trial {trial}: stored 0x{got:02x}, want 0x{want:02x}: {program}"
    assert fired >= 8, f"only {fired} of 30 random programs fired"
    FUNCTIONAL_COVERAGE.hit("sequencer")


@cocotb.test()
async def sequencer_counts_first_hit_after_holdoff(dut):
    """A hit that can trigger a count-1 final stage is also counted by a
    count-2 one.  With INPUT_PIPE >= 1 the hit that first clears the holdoff
    was compared while the holdoff still ran; the count must follow the
    registered hit, as the trigger does."""
    ela = await setup(dut)
    # Find the first cycle after arm at which a single hit triggers.
    for first in range(24):
        anchor = await _final_stage_hits_after_holdoff(ela, 1, (first,))
        if anchor is not None:
            break
    else:
        raise AssertionError("no single hit triggered within 24 cycles of arm")
    assert first > 0, "the holdoff did not hold off the first hit"
    latency = (anchor - first) & 0xF
    # Count 2 with its first hit on that cycle: the second hit triggers.
    second = first + 5
    anchor = await _final_stage_hits_after_holdoff(ela, 2, (first, second))
    assert anchor is not None, f"hit at cycle {first} was not counted"
    assert anchor == (second + latency) & 0xF, (first, second, latency, anchor)
    FUNCTIONAL_COVERAGE.hit("sequencer")


@cocotb.test()
async def input_pipe_depth_sets_capture_latency(dut):
    """An external pulse marks the probe sample driven alongside it at every
    INPUT_PIPE depth, including 0."""
    ela = await setup(dut)
    await ela.write(ADDR_TRIG_EXT, 1)  # OR: the external pulse alone triggers
    await ela.configure_value_capture(pre=0, post=3, value=0xFF, mask=0xFF)
    dut.trigger_in.value = 0
    await ela.arm()
    pulse_at = 40
    for cycle in range(64):
        dut.probe_in.value = cycle
        dut.trigger_in.value = 1 if cycle == pulse_at else 0
        await RisingEdge(dut.sample_clk)
    dut.trigger_in.value = 0
    assert await ela.wait_done() & 0x4
    window = [s & 0xFF for s in await ela.read_samples(4)]
    dut._log.info("INPUT_PIPE=%d pulse at %d window %s", INPUT_PIPE, pulse_at, window)
    assert counter_steps(window) == [1, 1, 1], window
    assert window[0] == pulse_at + EXT_TRIG_MARK_OFFSET, window


@cocotb.test()
async def input_pipe_keeps_the_write_queued_at_arm(dut):
    """The input pipe is a delay, not a filter: the sample queued for the RAM
    on the arm edge must still be written, as it is with INPUT_PIPE=0, or the
    pre-trigger history keeps a stale word where it should have gone."""
    ela = await setup(dut)
    await ela.write(ADDR_PRETRIG, 10)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 1)
    await ela.write(ADDR_TRIG_VALUE, 0xFF)
    await ela.write(ADDR_TRIG_MASK, 0xFF)
    await ela.write(ADDR_TRIG_EXT, 1)
    counter = cocotb.start_soon(free_running_counter(dut))
    # pretrig_len is latched on arm, so idle prefill only builds usable history
    # once an earlier arm has latched it: capture once, soft-reset, then let
    # the idle core refill the pre-trigger window from before the next arm.
    dut.trigger_in.value = 1
    await ela.arm()
    assert await ela.wait_done() & 0x4
    dut.trigger_in.value = 0
    await ela.reset_core()
    await ela.wait_sample(30)
    # Held across the arm so the trigger commits within a few samples of it,
    # which puts the arm edge inside the pre-trigger window.
    dut.trigger_in.value = 1
    await ela.arm()
    await ela.wait_sample(4)
    dut.trigger_in.value = 0
    assert await ela.wait_done() & 0x4
    counter.cancel()
    window = [s & 0xFF for s in await ela.read_samples(13)]
    assert counter_steps(window) == [1] * 12, f"window has a stale word: {window}"


async def _counter_window(ela, *, pre: int, post: int, value: int, cycles: int = 120) -> list[int]:
    """Capture a free-running 8-bit counter triggered on ``value``."""
    await ela.configure_value_capture(pre=pre, post=post, value=value)
    await ela.arm()
    await ela.drive_counter(cycles)
    assert await ela.wait_done() & 0x4
    return [s & 0xFF for s in await ela.read_samples(pre + post + 1)]


@cocotb.test()
async def trigger_marks_the_matched_sample(dut):
    """samples[pretrig] is the sample the trigger compare matched, at every
    INPUT_PIPE depth, with trigger delay, storage qualification, decimation
    and the external trigger in AND mode."""
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)

    window = await _counter_window(ela, pre=4, post=3, value=0x40)
    assert window[4] == 0x40 and counter_steps(window) == [1] * 7, window

    await ela.reset_core()
    await ela.write(ADDR_TRIG_DELAY, 3)
    window = await _counter_window(ela, pre=4, post=3, value=0x40)
    assert window[4] == 0x43 and counter_steps(window) == [1] * 7, window
    await ela.write(ADDR_TRIG_DELAY, 0)

    if STOR_QUAL:
        # Store odd samples only (NEQ against bit 0 clear).
        await ela.reset_core()
        await ela.write(ADDR_SQ_MODE, 2)  # NEQ
        await ela.write(ADDR_SQ_VALUE, 0)
        await ela.write(ADDR_SQ_MASK, 1)
        window = await _counter_window(ela, pre=3, post=3, value=0x41)
        assert window[3] == 0x41 and counter_steps(window) == [2] * 6, window
        await ela.write(ADDR_SQ_MODE, 0)
        FUNCTIONAL_COVERAGE.hit("storage_qualifier")

    if DECIM_EN:
        # The commit force-stores the anchor whatever phase the divider has.
        await ela.reset_core()
        await ela.write(ADDR_DECIM, 3)
        window = await _counter_window(ela, pre=2, post=2, value=0x41)
        assert window[2] == 0x41, window
        await ela.write(ADDR_DECIM, 0)
        FUNCTIONAL_COVERAGE.hit("decimation")

    if EXT_TRIG_EN:
        # AND: the compare matches 0x30..0x3F; the pulse picks one of them.
        await ela.reset_core()
        await ela.write(ADDR_TRIG_EXT, 2)
        await ela.configure_value_capture(pre=2, post=2, value=0x30, mask=0xF0)
        dut.trigger_in.value = 0
        await ela.arm()
        pulse_at = 0x36 - EXT_TRIG_MARK_OFFSET
        for cycle in range(96):
            dut.probe_in.value = cycle
            dut.trigger_in.value = 1 if cycle == pulse_at else 0
            await RisingEdge(dut.sample_clk)
        dut.trigger_in.value = 0
        assert await ela.wait_done() & 0x4
        window = [s & 0xFF for s in await ela.read_samples(5)]
        assert window[2] == 0x36 and counter_steps(window) == [1] * 4, window
        await ela.write(ADDR_TRIG_EXT, 0)
        FUNCTIONAL_COVERAGE.hit("external_trigger_and")

    FUNCTIONAL_COVERAGE.hit("trigger_alignment")


@cocotb.test()
async def config_written_after_arm_does_not_reach_armed_capture(dut):
    """Arm latches decimation and trigger mode from their synchronised copies.
    With the sample clock slower than JTAG, a write landing just after ARM is
    still unsynchronised when arm takes effect and must not apply to it."""
    ela = await setup(dut, sample_period_ns=30)
    await ela.write(ADDR_TRIG_EXT, 0)
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=0, post=2, value=0, mask=0)
    dut.trigger_in.value = 0

    if DECIM_EN:
        await ela.wait_sample(4)
        await ela.write(ADDR_CTRL, 0x1)  # ARM
        await ela.write(ADDR_DECIM, 3)  # would store every 4th sample
        await ela.drive_counter(20)
        assert await ela.wait_done() & 0x4
        window = [s & 0xFF for s in await ela.read_samples(3)]
        assert counter_steps(window) == [1, 1], f"late decimation applied: {window}"
        await ela.write(ADDR_DECIM, 0)
        await ela.reset_core()

    await ela.wait_sample(4)
    await ela.write(ADDR_CTRL, 0x1)  # ARM
    await ela.write(ADDR_TRIG_EXT, 2)  # AND with trigger_in, which stays low
    await ela.drive_counter(20)
    assert await ela.wait_done() & 0x4, "late external-trigger mode applied"
    assert await ela.read(ADDR_TRIG_EXT) == 2

async def _arm_right_after(ela, addr: int, value: int) -> None:
    """Write `addr` and then ARM within one sample period, so both writes
    cross into the sample domain on the same sample_clk edge."""
    await RisingEdge(ela.dut.sample_clk)
    await ela.write(addr, value)
    await ela.write(ADDR_CTRL, 0x1)
    await ela.wait_armed()


@cocotb.test()
async def arm_takes_the_settings_written_before_it(dut):
    """ARM snapshots the settings in the JTAG domain, so a setting written
    right before ARM applies to that capture and one written right after it
    does not, even with a sample clock slow enough that both writes cross on
    the same sample_clk edge."""
    ela = await setup(dut, sample_period_ns=1000)
    await ela.configure_value_capture(pre=0, post=2, value=0, mask=0)
    await _arm_right_after(ela, ADDR_POSTTRIG, 5)
    await ela.drive_counter(12)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 6, "POSTTRIG written before ARM not applied"
    await RisingEdge(dut.sample_clk)
    await ela.write(ADDR_CTRL, 0x1)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.wait_armed()
    await ela.drive_counter(12)
    assert await ela.wait_done() & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == 6, "POSTTRIG written after ARM applied"

    if RLE_W and NUM_SEGMENTS == 1:
        # A clock limit written right before ARM ends the window as one
        # that had settled does.
        await ela.write(ADDR_POSTTRIG, 5)
        await ela.write(ADDR_RLE_CTRL, 1)

        async def limited_capture(race: bool) -> int:
            await ela.write(ADDR_RLE_POST_CLKS, 0)
            if race:
                await _arm_right_after(ela, ADDR_RLE_POST_CLKS, 2)
            else:
                await ela.write(ADDR_RLE_POST_CLKS, 2)
                await ela.arm()
            await ela.drive_counter(12)
            assert await ela.wait_done() & 0x4
            return await ela.read(ADDR_CAPTURE_LEN)

        settled = await limited_capture(race=False)
        assert settled < 6, settled
        assert await limited_capture(race=True) == settled
        # A limit written right after ARM waits for the next capture.
        await ela.write(ADDR_RLE_POST_CLKS, 0)
        await RisingEdge(dut.sample_clk)
        await ela.write(ADDR_CTRL, 0x1)
        await ela.write(ADDR_RLE_POST_CLKS, 2)
        await ela.wait_armed()
        await ela.drive_counter(12)
        assert await ela.wait_done() & 0x4
        assert await ela.read(ADDR_CAPTURE_LEN) == 6, "clock limit written after ARM applied"
        await ela.write(ADDR_RLE_POST_CLKS, 0)
        await ela.write(ADDR_RLE_CTRL, 0)
        FUNCTIONAL_COVERAGE.hit("rle_post_clks")


@cocotb.test()
async def startup_arm_written_just_before_reset_rearms(dut):
    """A soft reset re-arms from the STARTUP_ARM it snapshots, also when the
    two writes cross on the same sample_clk edge."""
    ela = await setup(dut, sample_period_ns=1000)
    await ela.write(ADDR_STARTUP_ARM, 0)
    await ela.reset_core()
    assert not int(dut.armed_out.value)
    await RisingEdge(dut.sample_clk)
    await ela.write(ADDR_STARTUP_ARM, 1)
    await ela.write(ADDR_CTRL, 0x2)
    await ela.wait_armed()
    await RisingEdge(dut.sample_clk)
    await ela.write(ADDR_STARTUP_ARM, 0)
    await ela.write(ADDR_CTRL, 0x2)
    await ela.wait_sample(10)
    assert not int(dut.armed_out.value), "STARTUP_ARM = 0 written before reset not applied"


async def _arm_offset_after_soft_reset(ela, decim_during_reset: int, phase: int) -> int:
    """Soft-reset a decimating capture `phase` samples after arm, let the idle
    prefill run, then arm a match-anything capture.  Returns how far past the
    arm the trigger sample sits, which is short only if the prefill built
    pre-trigger history."""
    dut = ela.dut
    await ela.reset_core()
    await ela.write(ADDR_DECIM, decim_during_reset)
    await ela.configure_value_capture(pre=10, post=1, value=1, mask=0xFF)
    dut.probe_in.value = 0  # never 1: this capture is still running at reset
    await ela.arm()
    await ela.wait_sample(phase)
    await ela.reset_core()
    await ela.write(ADDR_DECIM, 0)
    await ela.configure_value_capture(pre=10, post=1, value=0, mask=0)
    counter = cocotb.start_soon(free_running_counter(dut))
    await ela.wait_sample(40)  # idle prefill
    await ela.arm()
    armed_at = int(dut.probe_in.value)
    assert await ela.wait_done() & 0x4
    counter.cancel()
    window = [s & 0xFF for s in await ela.read_samples(12)]
    assert counter_steps(window) == [1] * 11, window
    return ((window[10] - armed_at + 128) & 0xFF) - 128  # signed


@cocotb.test()
async def soft_reset_does_not_stall_decimated_prefill(dut):
    """A soft reset mid-decimation must leave the idle prefill running, as it
    does after a reset taken with the decimation counter at zero."""
    ela = await setup(dut)
    expected = await _arm_offset_after_soft_reset(ela, 0, 0)
    assert expected < 10, f"no pre-arm history even without decimation ({expected})"
    for phase in range(4):  # ratio 3: covers every decimation counter value
        offset = await _arm_offset_after_soft_reset(ela, 3, phase)
        assert offset == expected, (phase, offset, expected)


@cocotb.test()
async def trigger_out_pulses_once_with_trigger_delay(dut):
    """trigger_out is one pulse per trigger even while the trigger delay
    counts down and the hit stays high."""
    ela = await setup(dut)
    await ela.write(ADDR_TRIG_DELAY, 4)
    await ela.configure_value_capture(pre=0, post=1, value=3)
    dut.probe_in.value = 0
    await ela.arm()
    high = []
    for cycle in range(30):
        dut.probe_in.value = 3 if 5 <= cycle < 15 else 0  # hit held 10 cycles
        await RisingEdge(dut.sample_clk)
        if int(dut.trigger_out.value):
            high.append(cycle)
    assert await ela.wait_done() & 0x4
    assert len(high) == 1, f"trigger_out high on cycles {high}"
    await ela.write(ADDR_TRIG_DELAY, 0)


# ---- Run-length capture (RLE_W > 0) ------------------------------------------

RLE_TRIGGER = 0xF0  # never produced by _rle_stream, so it marks one run


def _rle_stream(seed: int, runs: int, *, max_run: int = 6, trigger_at: int | None = None,
                trigger_run: int = 3) -> list[int]:
    """Per-clock probe values: ``runs`` runs of random values (0..0xEF) and
    random lengths 1..max_run, adjacent runs different.  ``trigger_at`` puts
    a run of RLE_TRIGGER at that run index."""
    rng = random.Random(seed)
    stream: list[int] = []
    prev = None
    for i in range(runs):
        if i == trigger_at:
            value, length = RLE_TRIGGER, trigger_run
        else:
            value = rng.randrange(0xF0)
            while value == prev:
                value = rng.randrange(0xF0)
            length = rng.randint(1, max_run)
        stream += [value] * length
        prev = value
    return stream


async def _drive_stream(dut, stream: list[int], hold: int) -> None:
    for value in stream:
        dut.probe_in.value = value
        await RisingEdge(dut.sample_clk)
    dut.probe_in.value = hold


async def _rle_entries(ela, count: int) -> tuple[list[int], list[int]]:
    """Read ``count`` entries and their run counts through the DATA window."""
    entries = [s & 0xFF for s in await ela.read_samples(count)]
    ctrl = await ela.read(ADDR_RLE_CTRL)
    await ela.write(ADDR_RLE_CTRL, ctrl | 0x2)
    counts = await ela.read_samples(count, base=ADDR_TS_DATA_BASE, stride=AUX_WORDS)
    await ela.write(ADDR_RLE_CTRL, ctrl & 0x1)
    return entries, counts


def _is_sublist(part: list[int], whole: list[int]) -> bool:
    n = len(part)
    return any(whole[i:i + n] == part for i in range(len(whole) - n + 1))


def _check_rle_window(entries, counts, stream, *, pre: int, splits: tuple[int, ...] = ()):
    """The entries expand to a contiguous stretch of the driven clocks.

    A new entry has a new value unless the previous one saturated, it is the
    trigger entry, or it is listed in ``splits`` (an arm inside the window)."""
    rle_max = (1 << RLE_W) - 1
    assert all(0 <= c <= rle_max for c in counts), counts
    assert counts[-1] == 0, f"last entry must end the capture: {counts}"
    expanded = [v for v, c in zip(entries, counts) for _ in range(c + 1)]
    assert _is_sublist(expanded, stream), (entries, counts)
    for i in range(1, len(entries)):
        if entries[i] == entries[i - 1]:
            assert counts[i - 1] == rle_max or i == pre or i in splits, (i, entries, counts)


async def _rle_capture(ela, stream, *, pre: int, post: int, lead: int = 4):
    """One capture (single segment) of ``stream`` triggered on RLE_TRIGGER."""
    await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
    ela.dut.probe_in.value = 0
    await ela.arm()
    await _drive_stream(ela.dut, stream, hold=stream[-1])
    assert await ela.wait_done(400) & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == pre + post + 1
    entries, counts = await _rle_entries(ela, pre + post + 1)
    return entries, counts, [0] * lead + stream


@cocotb.test()
async def rle_registers(dut):
    """RLE_W reads the parameter; RLE_CTRL holds two bits; arm and reset
    clear bit 1 only."""
    ela = await setup(dut)
    assert await ela.read(ADDR_RLE_W) == RLE_W
    assert await ela.read(ADDR_RLE_CTRL) == 0
    await ela.write(ADDR_RLE_CTRL, 0xFFFF_FFFF)
    assert await ela.read(ADDR_RLE_CTRL) == 0x3
    await ela.write(ADDR_CTRL, 0x2)
    assert await ela.read(ADDR_RLE_CTRL) == 0x1
    await ela.write(ADDR_RLE_CTRL, 0x3)
    await ela.arm()
    assert await ela.read(ADDR_RLE_CTRL) == 0x1
    # RLE_POST_CLKS keeps min(32, LEN_W + RLE_W) bits.
    post_clk_w = min(32, DEPTH.bit_length() + RLE_W)
    assert await ela.read(ADDR_RLE_POST_CLKS) == 0
    await ela.write(ADDR_RLE_POST_CLKS, 0xFFFF_FFFF)
    assert await ela.read(ADDR_RLE_POST_CLKS) == (1 << post_clk_w) - 1
    await ela.write(ADDR_RLE_POST_CLKS, 0)
    FUNCTIONAL_COVERAGE.hit("rle")


@cocotb.test()
async def rle_entries_expand_to_the_driven_clocks(dut):
    """With RLE on, each entry is a run: the entries expand to the clocks the
    probe drove, the trigger opens its own entry, and the last entry ends the
    capture.  With timestamps, each entry starts count + 1 clocks after the
    previous one."""
    if NUM_SEGMENTS > 1:
        return  # one capture of one segment
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    for seed in range(6):
        await ela.reset_core()
        pre, post = 3 + seed % 3, 4 + seed % 2
        stream = _rle_stream(seed, 40, trigger_at=12)
        entries, counts, clocks = await _rle_capture(ela, stream, pre=pre, post=post)
        _check_rle_window(entries, counts, clocks, pre=pre)
        assert entries[pre] == RLE_TRIGGER and entries[pre - 1] != RLE_TRIGGER
        assert counts[pre] == 2, counts  # the 3-clock trigger run
        if TIMESTAMP_W:
            await ela.write(ADDR_RLE_CTRL, 1)
            ts = await ela.read_samples(pre + post + 1, base=ADDR_TS_DATA_BASE,
                                        stride=AUX_WORDS)
            steps = [(ts[i + 1] - ts[i]) & 0xFFFF_FFFF for i in range(len(ts) - 1)]
            assert steps == [c + 1 for c in counts[:-1]], (ts, counts)
    FUNCTIONAL_COVERAGE.hit("rle")


@cocotb.test()
async def rle_changing_every_clock_then_holding(dut):
    """A value that changes every clock stores one entry per clock, then a
    hold extends the last one.  Under INPUT_PIPE the new entry's write and the
    next clock's extend must land in order."""
    if NUM_SEGMENTS > 1:
        return  # one capture of one segment
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    hold, held = 0x33, min(9, 1 << RLE_W)
    stream = (list(range(1, 9)) + [RLE_TRIGGER] + list(range(0x40, 0x46)) + [hold] * held +
              [0x50, 0x51])
    entries, counts, clocks = await _rle_capture(ela, stream, pre=4, post=8)
    _check_rle_window(entries, counts, clocks, pre=4)
    assert entries == [5, 6, 7, 8, RLE_TRIGGER, 0x40, 0x41, 0x42, 0x43, 0x44, 0x45, hold, 0x50]
    assert counts == [0] * 11 + [held - 1, 0], counts
    FUNCTIONAL_COVERAGE.hit("rle")


@cocotb.test()
async def rle_trigger_delay_splits_the_run(dut):
    """A trigger committed in the middle of a run (trigger delay) opens its
    own entry, so the trigger sample's time stays exact."""
    if NUM_SEGMENTS > 1:
        return  # one capture of one segment
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    await ela.write(ADDR_TRIG_DELAY, 2)
    stream = [1, 2, 3, 4] + [RLE_TRIGGER] * 6 + [5, 6, 7]
    entries, counts, clocks = await _rle_capture(ela, stream, pre=2, post=2)
    await ela.write(ADDR_TRIG_DELAY, 0)
    _check_rle_window(entries, counts, clocks, pre=2)
    assert entries == [4, RLE_TRIGGER, RLE_TRIGGER, 5, 6], (entries, counts)
    assert counts == [0, 1, 3, 0, 0], counts
    FUNCTIONAL_COVERAGE.hit("rle")


@cocotb.test()
async def rle_count_saturates_into_a_new_entry(dut):
    """A run longer than 2**RLE_W clocks continues in a new entry with the
    same value."""
    if RLE_W > 8 or NUM_SEGMENTS > 1:
        return  # runs of 2**RLE_W clocks take too long to drive; one segment
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    run = 1 << RLE_W
    stream = [1, 2, 3] + [7] * (2 * run + 3) + [RLE_TRIGGER] * 2 + [9] * (run + 1) + [10, 11]
    entries, counts, clocks = await _rle_capture(ela, stream, pre=3, post=3)
    _check_rle_window(entries, counts, clocks, pre=3)
    assert entries == [7, 7, 7, RLE_TRIGGER, 9, 9, 10], (entries, counts)
    assert counts == [run - 1, run - 1, 2, 1, run - 1, 0, 0], counts
    FUNCTIONAL_COVERAGE.hit("rle_saturation")


@cocotb.test()
async def rle_off_stores_every_clock(dut):
    """An RLE core with RLE_CTRL[0] clear, or with decimation on, stores one
    entry per stored sample and every count reads 0."""
    if NUM_SEGMENTS > 1:
        return  # one capture of one segment
    ela = await setup(dut)
    stream = [5] * 6 + [RLE_TRIGGER] + [6] * 6
    for rle_ctrl, decim in ((0, 0), (1, 1)):
        if decim and not DECIM_EN:
            continue
        await ela.reset_core()
        await ela.write(ADDR_RLE_CTRL, rle_ctrl)
        await ela.write(ADDR_DECIM, decim)
        await ela.configure_value_capture(pre=2, post=2, value=RLE_TRIGGER)
        await ela.arm()
        await _drive_stream(dut, stream, hold=6)
        assert await ela.wait_done() & 0x4
        entries, counts = await _rle_entries(ela, 5)
        assert counts == [0] * 5, (rle_ctrl, decim, counts)
        assert entries == [5, 5, RLE_TRIGGER, 6, 6], (rle_ctrl, decim, entries)
    await ela.write(ADDR_DECIM, 0)
    FUNCTIONAL_COVERAGE.hit("rle_off")


@cocotb.test()
async def rle_counts_burst_on_the_timestamp_lane(dut):
    """BURST_PTR[31:30] = 3 puts the run counts on the burst timestamp lane;
    bit 31 alone keeps timestamps."""
    if NUM_SEGMENTS > 1:
        return  # one capture of one segment
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    stream = [1] * 3 + [2] * 5 + [RLE_TRIGGER] * 4 + [3] * 2 + [4, 5]
    entries, counts, _ = await _rle_capture(ela, stream, pre=2, post=2)
    start = await ela.read(ADDR_SEG_START)

    async def burst_lane(ptr_word: int) -> list[int]:
        await ela.write(ADDR_BURST_PTR, ptr_word)
        dut.burst_rd_active.value = 1
        lane = []
        for i in range(5):
            dut.burst_rd_addr.value = (start + i) % DEPTH
            await ela.wait_jtag(2)
            lane.append(int(dut.burst_rd_ts_data.value))
        dut.burst_rd_active.value = 0
        return lane

    assert entries == [1, 2, RLE_TRIGGER, 3, 4], entries
    assert await burst_lane(0xC000_0000) == counts == [2, 4, 3, 1, 0]
    if TIMESTAMP_W:
        ts = await burst_lane(0x8000_0000)
        assert [ts[i + 1] - ts[i] for i in range(4)] == [c + 1 for c in counts[:-1]], ts
    FUNCTIONAL_COVERAGE.hit("rle_burst")


@cocotb.test()
async def rle_prearm_history_is_entries(dut):
    """After a soft reset the idle ring stores entries too, so an early
    trigger takes its pre-trigger window from that history.  The arm splits
    the run held across it into two entries."""
    if NUM_SEGMENTS > 1 or RLE_W < 8:
        return  # no pre-arm history with segments; the held run must not saturate
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    await ela.configure_value_capture(pre=5, post=2, value=RLE_TRIGGER)
    await ela.arm()          # takes RLE on (this arm voids the history)
    await ela.reset_core()   # back to idle, RLE still on
    history = _rle_stream(11, 14)
    runs: list[list[int]] = []
    for value in history:
        if runs and runs[-1][0] == value:
            runs[-1][1] += 1
        else:
            runs.append([value, 1])
    held = history[-1]
    await _drive_stream(dut, history, hold=held)
    await ela.write(ADDR_CTRL, 0x1)
    await ela.wait_armed()
    await _drive_stream(dut, [held] * 3 + [RLE_TRIGGER] * 2 + [0xE1] * 2 + [0xE2, 0xE3],
                        hold=0xE3)
    assert await ela.wait_done(400) & 0x4
    entries, counts = await _rle_entries(ela, 8)
    assert entries[3:6] == [held, held, RLE_TRIGGER], (entries, counts)
    assert [[v, c + 1] for v, c in zip(entries[:3], counts[:3])] == runs[-4:-1], (
        entries, counts, runs)
    assert counts[5:] == [1, 1, 0], counts
    FUNCTIONAL_COVERAGE.hit("rle_prearm")


@cocotb.test()
async def rle_segments_start_new_entries(dut):
    """Each segment's window is runs of that segment only: its first entry
    is new even when the value held across the segment boundary."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    pre, post = 1, 2
    stream: list[int] = []
    for seg in range(NUM_SEGMENTS):
        stream += _rle_stream(20 + seg, 6, max_run=4, trigger_at=3)
    await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
    dut.probe_in.value = 0
    await ela.arm()
    await _drive_stream(dut, stream, hold=stream[-1])
    assert await ela.wait_done(800) & 0x4
    clocks = [0] * 4 + stream
    for seg in range(NUM_SEGMENTS):
        await ela.write(ADDR_SEG_SEL, seg)
        entries, counts = await _rle_entries(ela, pre + post + 1)
        _check_rle_window(entries, counts, clocks, pre=pre)
        assert entries[pre] == RLE_TRIGGER, (seg, entries)
    await ela.write(ADDR_SEG_SEL, 0)
    FUNCTIONAL_COVERAGE.hit("rle_segments")


# ---- Run-length capture: post-trigger clock limit (RLE_POST_CLKS) ----------

def _runs(values: list[int]) -> list[list[int]]:
    out: list[list[int]] = []
    for v in values:
        if out and out[-1][0] == v:
            out[-1][1] += 1
        else:
            out.append([v, 1])
    return out


def _clock_limit_model(values: list[int], commit: int, *, pre: int, post: int,
                       n: int) -> list[list[int]]:
    """[value, count] entries of a capture of ``values`` (one per clock) whose
    trigger commits at clock ``commit``: ``pre`` whole runs before it, then
    entries until the ``post``-th post-trigger entry opens or clock ``n``
    after the commit, whichever comes first (n = 0: no clock limit).  Runs
    must stay below 2**RLE_W clocks."""
    entries = [[v, c - 1] for v, c in _runs(values[:commit])][-pre:]
    window: list[list[int]] = []
    for clk, v in enumerate(values[commit:]):
        if clk == 0 or v != window[-1][0]:
            window.append([v, 0])
            if len(window) - 1 == post:
                break
        else:
            window[-1][1] += 1
        if n and clk == n:
            break
    return entries + window


async def _check_ts_steps(ela, counts: list[int]) -> None:
    """With timestamps, each entry starts count + 1 clocks after the last."""
    if not TIMESTAMP_W:
        return
    ts = await ela.read_samples(len(counts), base=ADDR_TS_DATA_BASE, stride=AUX_WORDS)
    steps = [(ts[i + 1] - ts[i]) & 0xFFFF_FFFF for i in range(len(ts) - 1)]
    assert steps == [c + 1 for c in counts[:-1]], (ts, counts)


@cocotb.test()
async def rle_clock_limit_ends_the_window(dut):
    """RLE_POST_CLKS = N ends the post-trigger window on clock N after the
    trigger commit (clock 0) when that comes before the posttrigger-th
    entry.  CAPTURE_LEN reports the entries stored, and the last entry
    keeps the clocks it got, also when the stop clock extends it."""
    if NUM_SEGMENTS > 1:
        return  # one capture of one segment
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    pre, post = 2, 4
    stream = ([0x11] * 2 + [0x12] * 3 + [RLE_TRIGGER] * 3 + [0x21] + [0x22] * 4 +
              [0x23] * 2 + [0x24] + [0x25] * 3)
    values = [0] * 4 + stream
    # N: 1 and 2 stop inside the trigger run, 3 on a new entry, 6 inside a
    # run, 10 with the entry limit on the same clock, 50 after it, 0 = off.
    # Then a trigger delay of 1 moves clock 0 one clock into the run.
    for n, delay in ((1, 0), (2, 0), (3, 0), (6, 0), (10, 0), (50, 0), (0, 0), (3, 1)):
        await ela.write(ADDR_RLE_POST_CLKS, n)
        await ela.write(ADDR_TRIG_DELAY, delay)
        assert await ela.read(ADDR_RLE_POST_CLKS) == n
        await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
        dut.probe_in.value = 0
        await ela.arm()
        await _drive_stream(dut, stream, hold=stream[-1])
        assert await ela.wait_done(400) & 0x4
        commit = values.index(RLE_TRIGGER) + delay
        expect = _clock_limit_model(values, commit, pre=pre, post=post, n=n)
        length = await ela.read(ADDR_CAPTURE_LEN)
        assert length == len(expect), (n, delay, length, expect)
        entries, counts = await _rle_entries(ela, length)
        assert [[v, c] for v, c in zip(entries, counts)] == expect, (n, delay, entries, counts)
        if n and length < pre + post + 1:
            # The clock limit won: the window from the commit is N + 1 clocks.
            assert sum(c + 1 for c in counts[pre:]) == n + 1, (n, counts)
        await _check_ts_steps(ela, counts)
    await ela.write(ADDR_RLE_POST_CLKS, 0)
    await ela.write(ADDR_TRIG_DELAY, 0)
    FUNCTIONAL_COVERAGE.hit("rle_post_clks")


@cocotb.test()
async def rle_clock_limit_needs_rle(dut):
    """With RLE off the clock limit does nothing: every clock is an entry."""
    if NUM_SEGMENTS > 1:
        return
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 0)
    await ela.write(ADDR_RLE_POST_CLKS, 2)
    pre, post = 2, 6
    stream = [1, 2, 3, RLE_TRIGGER] + [7] * 10
    await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
    dut.probe_in.value = 0
    await ela.arm()
    await _drive_stream(dut, stream, hold=7)
    assert await ela.wait_done(400) & 0x4
    assert await ela.read(ADDR_CAPTURE_LEN) == pre + post + 1
    samples = [s & 0xFF for s in await ela.read_samples(pre + post + 1)]
    assert samples == [2, 3, RLE_TRIGGER] + [7] * post, samples
    await ela.write(ADDR_RLE_POST_CLKS, 0)
    FUNCTIONAL_COVERAGE.hit("rle_post_clks")


@cocotb.test()
async def rle_clock_limit_per_segment(dut):
    """Each segment ends on its own limit, so segments hold different entry
    counts; CAPTURE_LEN reports the one SEG_SEL selects."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut)
    await ela.write(ADDR_RLE_CTRL, 1)
    pre, post, n = 1, 3, 4
    # The trigger run takes clocks 0-2.  Clock 3 opens the first post entry;
    # clock 4 (the limit) opens the second one (4 entries) or extends the
    # first (3).  The last segment is short, so the earlier, longer ones
    # must not be cut to its length.
    tails = ([[0x31], [0x32] * 3], [[0x61], [0x62]],
             [[0x51] * 2, [0x52]], [[0x41] * 3, [0x42] * 2])
    segs: list[list[int]] = []
    for s in range(NUM_SEGMENTS):
        a, b, c = 0x70 + s, 0x80 + s, 0x90 + s
        tail = [v for run in tails[s % len(tails)] for v in run]
        segs.append([a] * 2 + [b] * 2 + [RLE_TRIGGER] * 3 + tail + [c] * 2)
    await ela.write(ADDR_RLE_POST_CLKS, n)
    await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
    dut.probe_in.value = 0
    await ela.arm()
    await _drive_stream(dut, [v for seg in segs for v in seg], hold=0)
    assert await ela.wait_done(800) & 0x4
    lengths = []
    for s, seg in enumerate(segs):
        expect = _clock_limit_model(seg, seg.index(RLE_TRIGGER), pre=pre, post=post, n=n)
        await ela.write(ADDR_SEG_SEL, s)
        length = await ela.read(ADDR_CAPTURE_LEN)
        assert length == len(expect), (s, length, expect)
        entries, counts = await _rle_entries(ela, length)
        assert [[v, c] for v, c in zip(entries, counts)] == expect, (s, entries, counts)
        lengths.append(length)
    assert len(set(lengths)) > 1, lengths
    await ela.write(ADDR_SEG_SEL, 0)
    await ela.write(ADDR_RLE_POST_CLKS, 0)
    FUNCTIONAL_COVERAGE.hit("rle_post_clks")

@cocotb.test()
async def rle_segment_lengths_need_the_clock_limit(dut):
    """Per-segment lengths are read back only for a capture with a clock
    limit.  Mid-capture, an unfinished segment then reads 0; without a limit
    every segment reads the capture length, as on a core without them."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut)
    pre, post = 1, 3
    seg = [0x71] * 2 + [0x81] * 2 + [RLE_TRIGGER] * 3 + [0x31] + [0x32] * 3 + [0x91] * 2

    async def first_segment_only(rle_ctrl: int, n: int) -> None:
        await ela.write(ADDR_RLE_CTRL, rle_ctrl)
        await ela.write(ADDR_RLE_POST_CLKS, n)
        await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
        dut.probe_in.value = 0
        await ela.arm()
        await _drive_stream(dut, seg, hold=0)
        await ela.wait_sample(20)
        assert not await ela.read(ADDR_STATUS) & 0x4

    async def lengths() -> list[int]:
        out = []
        for s in range(NUM_SEGMENTS):
            await ela.write(ADDR_SEG_SEL, s)
            out.append(await ela.read(ADDR_CAPTURE_LEN))
        await ela.write(ADDR_SEG_SEL, 0)
        return out

    # A full limited capture: every segment ends short, at 4 entries.
    await ela.write(ADDR_RLE_CTRL, 1)
    await ela.write(ADDR_RLE_POST_CLKS, 4)
    await ela.configure_value_capture(pre=pre, post=post, value=RLE_TRIGGER)
    dut.probe_in.value = 0
    await ela.arm()
    await _drive_stream(dut, seg * NUM_SEGMENTS, hold=0)
    assert await ela.wait_done(800) & 0x4
    assert await lengths() == [4] * NUM_SEGMENTS
    # Mid-capture, segments not yet done read 0, not the last capture's.
    await first_segment_only(1, 4)
    limited = await lengths()
    assert limited == [4] + [0] * (NUM_SEGMENTS - 1), limited
    # No limit (RLE on, N = 0; RLE off with N set): the capture length.
    for rle_ctrl, n in ((1, 0), (0, 4)):
        await first_segment_only(rle_ctrl, n)
        assert await lengths() == [pre + post + 1] * NUM_SEGMENTS, (rle_ctrl, n)
    # A limited capture again.
    await first_segment_only(1, 4)
    assert await lengths() == limited
    await ela.write(ADDR_RLE_POST_CLKS, 0)
    await ela.write(ADDR_RLE_CTRL, 0)
    FUNCTIONAL_COVERAGE.hit("rle_post_clks")


# ---- Continuous capture (segment ring) --------------------------------------

STREAM_SEG_DEPTH = DEPTH // max(NUM_SEGMENTS, 1)


class StreamHost:
    """The host side of the segment ring, as the Python API drives it."""

    def __init__(self, ela: ElaDriver) -> None:
        self.ela = ela
        self.read_seq = 0

    async def start(self, *, raw: bool, pre: int = 0, post: int | None = None,
                    value: int = 0, mask: int = 0) -> None:
        ela = self.ela
        if post is None:
            post = STREAM_SEG_DEPTH - 1
        await ela.configure_value_capture(pre=pre, post=post, value=value, mask=mask)
        await ela.write(ADDR_STREAM_CTRL, 0x3 if raw else 0x1)
        await ela.arm()
        self.read_seq = 0

    async def field(self, index: int) -> int:
        ctrl = await self.ela.read(ADDR_STREAM_CTRL)
        await self.ela.write(ADDR_STREAM_CTRL, (ctrl & 0x3) | (index << 4))
        return await self.ela.read(ADDR_STREAM_DATA)

    async def completed(self) -> tuple[int, int]:
        word = await self.field(0)
        return word >> 24, word & 0xFFFFFF

    async def released(self) -> int:
        return await self.field(1)

    async def lost(self) -> int:
        return await self.field(2)

    async def status(self) -> int:
        return await self.ela.read(ADDR_STREAM_STATUS)

    async def read_window(self, seq: int, length: int) -> tuple[list[int], bool]:
        await self.ela.write(ADDR_SEG_SEL, seq % NUM_SEGMENTS)
        gap = bool(await self.status() & 0x20)
        samples = [s & 0xFF for s in await self.ela.read_samples(length)]
        return samples, gap

    async def release(self, session: int, through: int) -> None:
        await self.ela.write(ADDR_STREAM_RELEASE, ((session & 0xFF) << 24) | (through & 0xFFFFFF))
        for _ in range(100):
            if not await self.status() & 0x1:
                await self.ela.wait_jtag(12)  # the new snapshot reaches JTAG
                return
        raise AssertionError("release never acknowledged")

    async def next_windows(self, length: int, timeout: int = 4000):
        """Read every window completed so far, release them, and return
        [(seq, samples, gap)]."""
        out = []
        for _ in range(timeout):
            session, done = await self.completed()
            if done != self.read_seq:
                break
            await self.ela.wait_sample(4)
        else:
            raise AssertionError(f"no window after seq {self.read_seq}")
        while self.read_seq != done:
            samples, gap = await self.read_window(self.read_seq, length)
            out.append((self.read_seq, samples, gap))
            self.read_seq += 1
        await self.release(session, self.read_seq)
        return out


def stream_steps(values: list[int]) -> set[int]:
    return {(values[i] - values[i - 1]) & 0xFF for i in range(1, len(values))}


@cocotb.test()
async def stream_caps_and_registers(dut):
    """Segmented builds advertise the ring in COMPARE_CAPS[23]; STREAM_CTRL
    reads back."""
    ela = await setup(dut)
    caps = await ela.read(ADDR_COMPARE_CAPS)
    assert (caps >> 23) & 1 == (1 if NUM_SEGMENTS > 1 else 0), hex(caps)
    await ela.write(ADDR_STREAM_CTRL, 0x23)
    expect = 0x23 if NUM_SEGMENTS > 1 else 0
    assert await ela.read(ADDR_STREAM_CTRL) == expect
    if NUM_SEGMENTS > 1:
        status = await ela.read(ADDR_STREAM_STATUS)
        assert status & 0x1F == 0, hex(status)


@cocotb.test()
async def stream_raw_blocks_are_gapless(dut):
    """Raw blocks: concatenated across segment boundaries and ring laps, the
    windows hold every decimated sample once, in order."""
    ela = await setup(dut)
    decim = 63 if DECIM_EN else 0
    step = decim + 1
    await ela.write(ADDR_DECIM, decim)
    host = StreamHost(ela)
    counter = cocotb.start_soon(free_running_counter(dut))
    await host.start(raw=True)
    seen = []
    while len(seen) < 3 * NUM_SEGMENTS:
        seen.extend(await host.next_windows(STREAM_SEG_DEPTH))
    counter.cancel()
    assert [w[0] for w in seen] == list(range(len(seen)))
    assert not any(w[2] for w in seen), "a window was marked as following a wait"
    stream = [v for w in seen for v in w[1]]
    assert stream_steps(stream) == {step & 0xFF}, f"steps {stream_steps(stream)} in {stream}"
    assert await host.lost() == 0
    assert not await ela.read(ADDR_STATUS) & 0x4, "the ring must not report done"
    FUNCTIONAL_COVERAGE.hit("stream_raw")


@cocotb.test()
async def stream_waits_for_release_and_counts_loss(dut):
    """With every segment unread the ring waits: nothing is overwritten, the
    lost count grows, and the first window after the wait is marked."""
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)
    host = StreamHost(ela)
    counter = cocotb.start_soon(free_running_counter(dut))
    await host.start(raw=True)
    await ela.wait_sample(DEPTH * 4)
    session, done = await host.completed()
    assert done == NUM_SEGMENTS, done
    assert await host.status() & 0x8, "not waiting with every segment full"
    before = [await host.read_window(seg, STREAM_SEG_DEPTH) for seg in range(NUM_SEGMENTS)]
    lost0 = await host.lost()
    await ela.wait_sample(200)
    after = [await host.read_window(seg, STREAM_SEG_DEPTH) for seg in range(NUM_SEGMENTS)]
    assert before == after, "an unreleased segment was overwritten"
    lost1 = await host.lost()
    assert lost1 > lost0 > 0, (lost0, lost1)
    first = [v for w in before for v in w[0]]
    assert stream_steps(first) == {1}, first
    await host.release(session, 2)
    assert await host.released() == 2
    done = 0
    for _ in range(400):
        _, done = await host.completed()
        if done >= NUM_SEGMENTS + 2:
            break
        await ela.wait_sample(2)
    assert done == NUM_SEGMENTS + 2, done
    windows = [await host.read_window(seq, STREAM_SEG_DEPTH)
               for seq in (NUM_SEGMENTS, NUM_SEGMENTS + 1)]
    counter.cancel()
    assert windows[0][1], "the window after the wait is not marked"
    assert not windows[1][1], "only the first window after the wait is marked"
    resumed = windows[0][0] + windows[1][0]
    assert stream_steps(resumed) == {1}, resumed
    # It resumed after a gap, not where the last window before the wait ended.
    assert (resumed[0] - first[-1]) & 0xFF != 1
    FUNCTIONAL_COVERAGE.hit("stream_ring")


@cocotb.test()
async def stream_waits_again_after_many_laps(dut):
    """The ring's fill count wraps with the window counters: after several
    laps it still waits with every segment unread, refuses a release past
    the completed windows, and resumes on a release."""
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)
    host = StreamHost(ela)
    counter = cocotb.start_soon(free_running_counter(dut))
    await host.start(raw=True)
    while host.read_seq < 5 * NUM_SEGMENTS + 1:
        await host.next_windows(STREAM_SEG_DEPTH)
    read = host.read_seq
    await ela.wait_sample(DEPTH * 4)
    session, done = await host.completed()
    assert done == read + NUM_SEGMENTS, (read, done)
    assert await host.status() & 0x8, "not waiting with every segment full"
    await host.release(session, done + 1)
    assert await host.released() == read, "a release past the completed windows was taken"
    await host.release(session, read + 1)
    assert await host.released() == read + 1
    for _ in range(400):
        _, done = await host.completed()
        if done == read + NUM_SEGMENTS + 1:
            break
        await ela.wait_sample(2)
    assert done == read + NUM_SEGMENTS + 1, done
    await ela.wait_sample(DEPTH)
    assert (await host.completed())[1] == done, "one release made room for one window"
    counter.cancel()


@cocotb.test()
async def stream_release_is_checked(dut):
    """Releases for another session, or past the completed windows, are
    refused; a repeat is accepted; ARM starts a new session."""
    ela = await setup(dut)
    host = StreamHost(ela)
    counter = cocotb.start_soon(free_running_counter(dut))
    await host.start(raw=True)
    await ela.wait_sample(DEPTH * 3)
    session, done = await host.completed()
    assert done == NUM_SEGMENTS
    await host.release((session + 1) & 0xFF, 1)
    assert await host.released() == 0
    assert await host.status() & 0x10
    await host.release(session, done + 1)
    assert await host.released() == 0
    await host.release(session, 1)
    assert await host.released() == 1
    await host.release(session, 1)
    assert await host.released() == 1
    await ela.arm()
    await ela.wait_jtag(20)
    new_session, _ = await host.completed()
    assert new_session == (session + 1) & 0xFF
    status = await host.status()
    assert status & 0x40, "STREAM_STATUS[6]: the state shown is from after the arm"
    assert (status >> 8) & 0xFF == new_session, hex(status)
    assert await host.released() == 0
    assert not await host.status() & 0x10, "ARM clears the refused-release flag"
    counter.cancel()


@cocotb.test()
async def stream_triggered_windows_keep_coming(dut):
    """Triggered ring: more windows than segments, each with its trigger
    sample at index PRETRIG."""
    ela = await setup(dut)
    await ela.write(ADDR_DECIM, 0)
    host = StreamHost(ela)
    counter = cocotb.start_soon(free_running_counter(dut))
    pre, post = 1, 2
    await host.start(raw=False, pre=pre, post=post, value=0x00, mask=0x0F)
    seen = []
    while len(seen) < 2 * NUM_SEGMENTS + 1:
        seen.extend(await host.next_windows(pre + post + 1))
    counter.cancel()
    assert [w[0] for w in seen] == list(range(len(seen)))
    for seq, window, _gap in seen:
        assert window[pre] & 0x0F == 0, f"window {seq} {window}"
        assert counter_steps(window) == [1] * (pre + post), f"window {seq} {window}"
    FUNCTIONAL_COVERAGE.hit("stream_ring")


@cocotb.test()
async def stream_off_keeps_segments_terminal(dut):
    """Without STREAM_CTRL a segmented capture still stops after the last
    segment, as before."""
    ela = await setup(dut)
    await ela.write(ADDR_STREAM_CTRL, 0)
    await ela.configure_value_capture(pre=0, post=STREAM_SEG_DEPTH - 1, value=0, mask=0)
    counter = cocotb.start_soon(free_running_counter(dut))
    await ela.arm()
    assert await ela.wait_done(400) & 0x4
    counter.cancel()
    assert await ela.read(ADDR_STREAM_STATUS) & 0x2 == 0


async def _read_at_n2(dut, addr: int) -> int:
    """Read the seam exactly as fcapz_axil_regbus does: jtag_rd_en for one
    cycle, then take jtag_rdata two edges later. The address is changed right
    after the request edge, so the reply must not depend on it afterwards."""
    await RisingEdge(dut.jtag_clk)
    dut.jtag_addr.value = addr
    dut.jtag_rd_en.value = 1
    await RisingEdge(dut.jtag_clk)
    dut.jtag_rd_en.value = 0
    dut.jtag_addr.value = ADDR_DATA_BASE
    await RisingEdge(dut.jtag_clk)
    await ReadOnly()
    return int(dut.jtag_rdata.value)


@cocotb.test()
async def data_window_sweep(dut):
    """Read every word of the data and timestamp windows at the exact N+2
    reply cycle. Word k of sample i must be its own chunk of that sample, and
    samples past CAPTURE_LEN must read zero. A sample of 3, 5 or 7 words
    exercises the constant-divide index math (rtl dw_div_k)."""
    ela = await setup(dut)
    # Fill all but the last two samples: every in-range index is checked, and
    # the tail still checks the zeroing past CAPTURE_LEN.
    length = DEPTH - 2
    pre, trig = length // 2, 0x40
    post = length - pre - 1

    def sample_words(count: int) -> list[int]:
        return [(k << 24) | (count & 0xFFFFFF) for k in range(WORDS_PER_SAMPLE)]

    async def drive() -> None:
        count = 0
        while True:
            words = sample_words(count)
            value = sum(w << (32 * k) for k, w in enumerate(words))
            dut.probe_in.value = value & ((1 << SAMPLE_W) - 1)
            await RisingEdge(dut.sample_clk)
            count += 1

    await ela.configure_value_capture(pre=pre, post=post, value=trig, mask=0xFF)
    await ela.arm()
    driver = cocotb.start_soon(drive())
    assert await ela.wait_done(400) & 0x4
    driver.cancel()
    assert await ela.read(ADDR_CAPTURE_LEN) == length

    # Every word of the window: in range, then zero for the unused samples.
    for w in range(DEPTH * WORDS_PER_SAMPLE):
        idx, chunk = divmod(w, WORDS_PER_SAMPLE)
        got = await _read_at_n2(dut, ADDR_DATA_BASE + 4 * w)
        if idx < length:
            want = sample_words(trig - pre + idx)[chunk]
            want &= (1 << min(32, SAMPLE_W - 32 * chunk)) - 1
        else:
            want = 0
        assert got == want, (
            f"data word {w} (sample {idx}, chunk {chunk}): 0x{got:08x} != 0x{want:08x}")

    if TS_WORDS:
        ts = []
        for w in range(DEPTH * TS_WORDS):
            idx, chunk = divmod(w, TS_WORDS)
            got = await _read_at_n2(dut, ADDR_TS_DATA_BASE + 4 * w)
            if idx >= length:
                assert got == 0, f"ts word {w} past the capture: 0x{got:08x}"
            elif chunk == 0:
                ts.append(got)
            else:
                assert got == 0, f"ts word {w}: a short run has no upper word, got 0x{got:08x}"
        steps = [(ts[i] - ts[i - 1]) & 0xFFFFFFFF for i in range(1, len(ts))]
        assert steps == [1] * (length - 1), f"timestamps {ts}"
    FUNCTIONAL_COVERAGE.hit("wide_sample")


# -- Resets of one clock domain (BUG-336) -------------------------------------
# A reset of sample_rst alone, or of jtag_rst alone, must leave the two
# domains agreeing on the commands and snapshots in flight: no replayed ARM,
# RESET or stream release, and no DONE left over from before the reset.  The
# parity of earlier commands decides whether a stale toggle looks like an
# edge, so each case runs with an odd and an even count.


async def _cmd_settle(ela: ElaDriver, what: str = "STATUS[4]") -> int:
    for _ in range(200):
        status = await ela.read(ADDR_STATUS)
        if not status & 0x10:
            return status
    raise AssertionError(f"{what} did not clear")


async def _pulse_sample_rst(ela: ElaDriver) -> None:
    await RisingEdge(ela.dut.sample_clk)
    ela.dut.sample_rst.value = 1
    await ela.wait_sample(3)
    ela.dut.sample_rst.value = 0


async def _pulse_jtag_rst(ela: ElaDriver) -> None:
    await RisingEdge(ela.dut.jtag_clk)
    ela.dut.jtag_rst.value = 1
    await ela.wait_jtag(3)
    ela.dut.jtag_rst.value = 0


async def _count_arms(dut, counts: list[int]) -> None:
    prev = 0
    while True:
        await RisingEdge(dut.sample_clk)
        await ReadOnly()
        cur = int(dut.armed_out.value)
        if cur and not prev:
            counts[0] += 1
        prev = cur


async def _configure_never_fires(ela: ElaDriver) -> None:
    # Change detection with mask 0 never fires: an armed core stays armed.
    await ela.write(ADDR_PRETRIG, 0)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 2)
    await ela.write(ADDR_TRIG_MASK, 0)


@cocotb.test()
async def sample_reset_alone_does_not_replay_an_arm(dut):
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    dut.probe_in.value = 0
    await _configure_never_fires(ela)
    arms = [0]
    cocotb.start_soon(_count_arms(dut, arms))
    for total in (1, 2, 3):  # the arm toggle is odd, even, odd
        await ela.write(ADDR_CTRL, 0x1)
        await _cmd_settle(ela)
        assert arms[0] == 1, f"ARM {total}: {arms[0]} arms seen"
        arms[0] = 0
        await _pulse_sample_rst(ela)
        await ela.wait_sample(30)
        status = await _cmd_settle(ela, "STATUS[4] after the sample reset")
        assert arms[0] == 0, f"after {total} ARMs a sample reset replayed an arm"
        assert not status & 0x1, f"armed after a sample reset: 0x{status:x}"


@cocotb.test()
async def jtag_reset_alone_does_not_replay_an_arm(dut):
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    dut.probe_in.value = 0
    arms = [0]
    cocotb.start_soon(_count_arms(dut, arms))
    for total in (1, 2, 3):
        await _configure_never_fires(ela)
        await ela.write(ADDR_CTRL, 0x1)
        await _cmd_settle(ela)
        # Two RESETs: idle again, the reset toggle back where it was.
        for _ in range(2):
            await ela.write(ADDR_CTRL, 0x2)
            await _cmd_settle(ela)
        assert arms[0] == 1, f"ARM {total}: {arms[0]} arms seen"
        arms[0] = 0
        await _pulse_jtag_rst(ela)
        await ela.wait_sample(30)
        await _cmd_settle(ela, "STATUS[4] after the JTAG reset")
        assert arms[0] == 0, f"after {total} ARMs a JTAG reset replayed an arm"


@cocotb.test()
async def sample_reset_alone_clears_done(dut):
    """DONE and CAPTURE_LEN describe the buffer; a sample-side reset starts
    the buffer over, so neither may survive it, whatever the number of
    snapshots that crossed before."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    for captures in (1, 2, 3):
        await ela.configure_value_capture(pre=0, post=2, value=0, mask=0)
        for _ in range(captures):
            await ela.write(ADDR_CTRL, 0x1)
            await _cmd_settle(ela)
            await ela.wait_done()
        await _pulse_sample_rst(ela)
        await ela.wait_sample(30)
        status = await _cmd_settle(ela, "STATUS[4] after the sample reset")
        assert not status & 0x4, (
            f"DONE still set after a sample reset ({captures} captures): 0x{status:x}"
        )
        assert await ela.read(ADDR_CAPTURE_LEN) == 0


@cocotb.test()
async def sample_reset_alone_does_not_replay_a_release(dut):
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut)
    stream = StreamHost(ela)
    await stream.start(raw=False)
    session = (await stream.status() >> 8) & 0xFF
    await stream.release(session, 0)  # the release toggle is now odd
    await _pulse_sample_rst(ela)
    strobes = 0
    for _ in range(30):
        await RisingEdge(dut.sample_clk)
        await ReadOnly()
        if int(dut.rel_req_sync2.value) != int(dut.rel_req_sync3.value):
            strobes += 1
    assert strobes == 0, "a sample reset replayed a stream release"


@cocotb.test()
async def first_arm_uses_the_idle_history(dut):
    """The ring fills from reset, so the first ARM's trigger needs no fresh
    pre-trigger samples: it lands where it lands after a soft reset, whose
    idle prefill had a pre-trigger length to count to."""
    ela = await setup(dut)
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    pre = 6

    async def arm_offset() -> int:
        await ela.configure_value_capture(pre=pre, post=1, value=0, mask=0)
        counter = cocotb.start_soon(free_running_counter(dut))
        await ela.wait_sample(DEPTH + 10)  # idle history
        await ela.write(ADDR_CTRL, 0x1)
        await ela.wait_armed()
        armed_at = int(dut.probe_in.value)
        assert await ela.wait_done() & 0x4
        counter.cancel()
        window = [s & 0xFF for s in await ela.read_samples(pre + 2)]
        assert counter_steps(window) == [1] * (pre + 1), window
        return ((window[pre] - armed_at + 128) & 0xFF) - 128

    first = await arm_offset()
    await ela.write(ADDR_CTRL, 0x2)  # idle again, pretrig_len now latched
    await _cmd_settle(ela)
    after_soft_reset = await arm_offset()
    assert first == after_soft_reset, (
        f"first arm waited for pre-trigger samples: offset {first}, "
        f"{after_soft_reset} after a soft reset"
    )


@cocotb.test()
async def ctrl_arm_and_reset_together_resets_then_arms(dut):
    """CTRL=3 is RESET followed by ARM, whatever order the two crossings
    would arrive in, and STATUS[4] covers both."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut, sample_period_ns=60)
    dut.probe_in.value = 0
    await _configure_never_fires(ela)
    for _ in range(3):
        await ela.write(ADDR_CTRL, 0x3)
        status = await _cmd_settle(ela)
        assert status & 0x1, f"CTRL=3 left the core idle: 0x{status:x}"
        assert not status & 0x6, f"CTRL=3: 0x{status:x}"


async def _current_session(stream: StreamHost) -> int:
    """The session of the latest ARM, once STREAM_STATUS[6] says the
    snapshot is from after it."""
    for _ in range(100):
        status = await stream.status()
        if status & 0x40:
            return (status >> 8) & 0xFF
    raise AssertionError("STREAM_STATUS[6] never set")


def _idle_inputs(dut, probe: int = 0) -> None:
    dut.probe_in.value = probe
    dut.trigger_in.value = 0
    dut.jtag_wr_en.value = 0
    dut.jtag_rd_en.value = 0
    dut.jtag_addr.value = 0
    dut.jtag_wdata.value = 0
    if hasattr(dut, "burst_rd_active"):
        dut.burst_rd_active.value = 0
    dut.burst_rd_addr.value = 0


@cocotb.test()
async def ctrl_write_right_after_reset_is_kept(dut):
    """A CTRL=1 right after the reset, before any other write, arms: no
    reset of the handshake outlasts the reset itself."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    _idle_inputs(dut, 0)
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    ela = ElaDriver(dut)
    await ela.wait_sample(4)
    dut.sample_rst.value = 0
    await RisingEdge(dut.jtag_clk)
    dut.jtag_rst.value = 0
    # The reset settings match a probe of 0 and store one sample.
    await ela.write(ADDR_CTRL, 0x1)
    status = await ela.wait_done()
    assert status & 0x4, f"ARM lost: 0x{status:x}"


@cocotb.test()
async def jtag_reset_during_ctrl3_keeps_its_settings(dut):
    """A reset of jtag_rst alone while a CTRL=3 crosses: the re-arm, if it
    runs, takes the settings that write took, so a capture that never fires
    never completes (BUG-336)."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    dut.probe_in.value = 0
    bad = []
    for delay in range(14):
        await _configure_never_fires(ela)
        await ela.write(ADDR_PRETRIG, 6)
        await ela.write(ADDR_CTRL, 0x3)
        await ela.wait_sample(delay)
        await _pulse_jtag_rst(ela)
        await ela.wait_sample(60)
        status = await _cmd_settle(ela, f"STATUS[4], delay {delay}")
        if status & 0x6 or int(dut.done.value):
            bad.append((delay, hex(status)))
        await ela.write(ADDR_CTRL, 0x2)
        await _cmd_settle(ela)
    assert not bad, f"a capture completed after CTRL=3 + jtag_rst: {bad}"


@cocotb.test()
async def command_in_flight_at_sample_reset_is_dropped(dut):
    """An ARM or CTRL=3 still crossing when sample_rst pulses over sample
    clock edges, alone or with jtag_rst, is dropped, and one already taken is
    cleared: the core is idle afterwards either way.  STATUS[4] clears."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    dut.probe_in.value = 0
    bad = []
    for both in (False, True):
        for ctrl in (0x1, 0x3):
            for delay in range(7):
                await _configure_never_fires(ela)
                await ela.write(ADDR_CTRL, ctrl)
                await ela.wait_sample(delay)
                dut.sample_rst.value = 1
                if both:
                    dut.jtag_rst.value = 1
                await ela.wait_sample(2)
                dut.sample_rst.value = 0
                if both:
                    await ela.wait_jtag(2)
                    dut.jtag_rst.value = 0
                await ela.wait_sample(30)
                status = await _cmd_settle(ela, f"STATUS[4], ctrl {ctrl} delay {delay}")
                tag = (both, ctrl, delay, hex(status))
                if status & 0x7 or int(dut.done.value):
                    bad.append(tag)
                await ela.write(ADDR_CTRL, 0x2)
                await _cmd_settle(ela)
    assert not bad, f"(both resets, CTRL, delay, STATUS): {bad}"


@cocotb.test()
async def release_in_flight_at_sample_reset_is_dropped(dut):
    """A stream release still crossing when sample_rst pulses is dropped,
    not refused: the reset ended its session, and no release error stays."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut)
    stream = StreamHost(ela)
    bad = []
    for delay in range(5):
        await stream.start(raw=False)
        session = await _current_session(stream)
        await ela.write(ADDR_STREAM_RELEASE, (session << 24) | 0)
        await ela.wait_sample(delay)
        dut.sample_rst.value = 1
        await ela.wait_sample(2)
        dut.sample_rst.value = 0
        await ela.wait_sample(30)
        for _ in range(100):
            if not await stream.status() & 0x1:
                break
        else:
            bad.append((delay, "release never acknowledged"))
        if int(dut.stream_rel_err.value):
            bad.append((delay, "release error"))
    assert not bad, bad


async def _gated_clock(signal, gate: dict, half_ns: float) -> None:
    """A clock that stops low while gate["run"] is false."""
    signal.value = 0
    while True:
        await Timer(half_ns, unit="ns")
        if gate["run"]:
            signal.value = 1
        await Timer(half_ns, unit="ns")
        signal.value = 0


async def _setup_gated(dut, *, sample_half_ns: float = 5, probe: int = 0):
    """setup(), with each clock behind a gate the test opens and closes."""
    _idle_inputs(dut, probe)
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    sample, jtag = {"run": True}, {"run": True}
    cocotb.start_soon(_gated_clock(dut.sample_clk, sample, sample_half_ns))
    cocotb.start_soon(_gated_clock(dut.jtag_clk, jtag, 7))
    ela = ElaDriver(dut)
    await ela.wait_sample(4)
    dut.sample_rst.value = 0
    await ela.wait_jtag(2)
    dut.jtag_rst.value = 0
    await ela.wait_jtag(4)
    if NUM_SEGMENTS > 1:
        cocotb.start_soon(_stream_event_monitor(dut))
    return ela, sample, jtag


async def _stop(clk, gate: dict) -> None:
    await RisingEdge(clk)
    gate["run"] = False
    await Timer(20, unit="ns")


@cocotb.test()
async def capture_gen_counts_a_reset_with_the_register_clock_stopped(dut):
    """A register-side reset that comes and goes with jtag_clk stopped, as
    between two UART scans, counts once in CAPTURE_GEN."""
    ela, _, jtag = await _setup_gated(dut)
    gen = await ela.read(ADDR_CAPTURE_GEN)
    for resets in (1, 2):  # without an edge between them two count as one
        await _stop(dut.jtag_clk, jtag)
        for _ in range(resets):
            dut.sample_rst.value = 1
            dut.jtag_rst.value = 1
            await Timer(50, unit="ns")
            dut.sample_rst.value = 0
            dut.jtag_rst.value = 0
            await Timer(50, unit="ns")
        jtag["run"] = True
        await ela.wait_jtag(4)
        gen += 1
        assert await ela.read(ADDR_CAPTURE_GEN) == gen & 0xFFFF
        assert await ela.read(ADDR_CAPTURE_GEN) == gen & 0xFFFF


@cocotb.test()
async def full_reset_between_sample_edges_drops_the_command(dut):
    """A full reset that no sample clock edge falls in still drops an ARM or
    CTRL=3 on its way: its settings are gone, so running it would capture
    with zeroed ones.  A segmented build still reports a current session
    afterwards, and no release error."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela, sample, _ = await _setup_gated(dut)
    arms = [0]
    cocotb.start_soon(_count_arms(dut, arms))
    bad = []
    for ctrl in (0x1, 0x3):
        for edges in range(4):  # sample edges between the write and the reset
            await _configure_never_fires(ela)
            await _stop(dut.sample_clk, sample)
            arms[0] = 0
            await ela.write(ADDR_CTRL, ctrl)
            await ela.wait_jtag(1)
            for _ in range(edges):
                sample["run"] = True
                await _stop(dut.sample_clk, sample)
            dut.sample_rst.value = 1
            dut.jtag_rst.value = 1
            await Timer(30, unit="ns")
            dut.sample_rst.value = 0
            await ela.wait_jtag(2)
            dut.jtag_rst.value = 0
            await ela.wait_jtag(4)
            sample["run"] = True
            await ela.wait_sample(40)
            status = await _cmd_settle(ela, f"STATUS[4], CTRL {ctrl}, {edges} edges")
            if arms[0] or status & 0x7 or await ela.read(ADDR_CAPTURE_LEN):
                bad.append((ctrl, edges, arms[0], hex(status)))
            if NUM_SEGMENTS > 1:
                stream = await ela.read(ADDR_STREAM_STATUS)
                if stream & 0x51 != 0x40:
                    bad.append((ctrl, edges, "STREAM_STATUS", hex(stream)))
            # The next command is taken.
            await _configure_never_fires(ela)
            await ela.write(ADDR_CTRL, 0x1)
            status = await _cmd_settle(ela)
            if not status & 0x1:
                bad.append((ctrl, edges, "next ARM lost", hex(status)))
            await ela.write(ADDR_CTRL, 0x2)
            await _cmd_settle(ela)
    assert not bad, f"(CTRL, sample edges, arms, STATUS): {bad}"


@cocotb.test()
async def sample_reset_between_edges_keeps_a_later_command(dut):
    """An ARM or CTRL=3 that reaches the sample side only after a reset of
    sample_rst alone runs once, with the settings its write took."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela, sample, _ = await _setup_gated(dut)
    arms = [0]
    cocotb.start_soon(_count_arms(dut, arms))
    for ctrl in (0x1, 0x3):
        await _configure_never_fires(ela)
        await _stop(dut.sample_clk, sample)
        arms[0] = 0
        await ela.write(ADDR_CTRL, ctrl)
        await ela.wait_jtag(1)
        dut.sample_rst.value = 1
        await Timer(30, unit="ns")
        dut.sample_rst.value = 0
        await Timer(30, unit="ns")
        sample["run"] = True
        await ela.wait_sample(40)
        status = await _cmd_settle(ela)
        assert arms[0] == 1 and status & 0x7 == 0x1, (
            f"CTRL {ctrl}: {arms[0]} arms, STATUS=0x{status:x}"
        )
        await ela.write(ADDR_CTRL, 0x2)
        await _cmd_settle(ela)


@cocotb.test()
async def no_snapshot_is_sent_during_a_sample_reset(dut):
    """The readback snapshot's valid bit leaves its reset with hold_rst, so
    no snapshot may be sent while sample_rst is asserted or on the first
    clock after it.  After that the reset state is sent if only the sample
    side was reset, since jtag_clk still shows the capture before it, and not
    after a reset of both domains, except on a segmented core
    (STREAM_STATUS[6])."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    for both in (False, True):
        await ela.configure_value_capture(pre=0, post=4, value=0, mask=0)
        await ela.write(ADDR_CTRL, 0x1)
        await ela.wait_done()
        await ela.wait_sample(20)  # the handshake is over
        level = int(dut.rb_meta_toggle_sample.value)
        dut.sample_rst.value = 1
        dut.jtag_rst.value = int(both)
        await ela.wait_sample(6)
        dut.jtag_rst.value = 0  # released first: hold_rst ends under sample_rst
        for _ in range(12):
            await RisingEdge(dut.sample_clk)
            await ReadOnly()
            assert int(dut.rb_meta_toggle_sample.value) == level, "sent during sample_rst"
        await Timer(1, unit="ns")
        dut.sample_rst.value = 0
        await RisingEdge(dut.sample_clk)
        await ReadOnly()
        assert int(dut.rb_meta_toggle_sample.value) == level, "sent right after sample_rst"
        await ela.wait_sample(30)
        sent = int(dut.rb_meta_toggle_sample.value) != level
        expected = not both or NUM_SEGMENTS > 1
        assert sent == expected, f"both resets: {both}, reset state sent: {sent}"
        await ela.wait_jtag(10)
        assert await ela.read(ADDR_STATUS) & 0x4 == 0
        assert await ela.read(ADDR_CAPTURE_LEN) == 0


@cocotb.test()
async def full_reset_drops_the_snapshot_in_flight(dut):
    """A capture that completes while TCK is idle leaves its snapshot
    waiting.  After a full reset the host never sees that DONE or
    CAPTURE_LEN, with the sample clock running or stopped, and the next
    capture is reported."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela, sample, jtag = await _setup_gated(dut, sample_half_ns=100, probe=0x5A)
    for stop_sample in (False, True):
        await ela.configure_value_capture(pre=0, post=4, value=0, mask=0)
        await ela.write(ADDR_CTRL, 0x1)
        await ela.wait_jtag(2)
        await _stop(dut.jtag_clk, jtag)
        await ela.wait_sample(30)
        assert int(dut.done.value), "the capture did not complete"
        dut.sample_rst.value = 1
        dut.jtag_rst.value = 1
        await ela.wait_sample(3)
        dut.sample_rst.value = 0
        if stop_sample:
            await _stop(dut.sample_clk, sample)
        else:
            await ela.wait_sample(3)
        jtag["run"] = True
        await ela.wait_jtag(2)
        dut.jtag_rst.value = 0
        for _ in range(20):
            seen = (await ela.read(ADDR_STATUS), await ela.read(ADDR_CAPTURE_LEN))
            assert not seen[0] & 0x4 and seen[1] == 0, (
                f"the capture before the reset shows: STATUS=0x{seen[0]:x} "
                f"LEN={seen[1]}, sample clock {'stopped' if stop_sample else 'running'}"
            )
            if NUM_SEGMENTS > 1 and stop_sample:
                stream = await ela.read(ADDR_STREAM_STATUS)
                assert not stream & 0x40, f"stale snapshot is current: 0x{stream:x}"
        sample["run"] = True
        await _cmd_settle(ela)
        await ela.configure_value_capture(pre=0, post=2, value=0, mask=0)
        await ela.write(ADDR_CTRL, 0x1)
        await ela.wait_done()
        if NUM_SEGMENTS == 1:
            assert await ela.read(ADDR_CAPTURE_LEN) == 3


@cocotb.test()
async def boot_done_survives_a_dropped_snapshot(dut):
    """STARTUP_ARM=1: the capture that follows a full reset is reported even
    when the snapshot from before the reset was still waiting for TCK."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    ela, _, jtag = await _setup_gated(dut, probe=0x5A)
    await ela.wait_done()  # the first boot capture
    await ela.configure_value_capture(pre=0, post=4, value=0, mask=0)
    await ela.write(ADDR_CTRL, 0x1)
    await ela.wait_jtag(2)
    await _stop(dut.jtag_clk, jtag)
    await ela.wait_sample(40)
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    await ela.wait_sample(3)
    dut.sample_rst.value = 0
    await ela.wait_sample(40)  # the second boot capture completes, unreported
    jtag["run"] = True
    await ela.wait_jtag(2)
    dut.jtag_rst.value = 0
    lengths = set()
    for _ in range(20):
        status = await ela.read(ADDR_STATUS)
        lengths.add((status >> 2 & 1, await ela.read(ADDR_CAPTURE_LEN)))
    assert (1, 1) in lengths, f"the boot capture is not reported: {lengths}"
    assert all(length != 5 for _, length in lengths), f"stale capture: {lengths}"


@cocotb.test()
async def boot_done_survives_a_dropped_command(dut):
    """STARTUP_ARM=1: the boot capture after a full reset is reported even
    when the reset drops a command whose toggle arrives as that capture
    completes: the snapshot then has to carry the new toggle level."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    ela, sample, _ = await _setup_gated(dut, probe=0x5A)
    await ela.wait_done()  # the first boot capture
    bad = []
    for ctrl in (0x1, 0x2, 0x3):
        for edges in range(4):  # between the write and the reset
            await ela.configure_value_capture(pre=0, post=4, value=0, mask=0)
            await _stop(dut.sample_clk, sample)
            await ela.write(ADDR_CTRL, ctrl)
            await ela.wait_jtag(1)
            for _ in range(edges):
                sample["run"] = True
                await _stop(dut.sample_clk, sample)
            dut.sample_rst.value = 1
            dut.jtag_rst.value = 1
            await Timer(30, unit="ns")
            dut.sample_rst.value = 0
            await ela.wait_jtag(2)
            dut.jtag_rst.value = 0
            await ela.wait_jtag(4)
            sample["run"] = True
            await ela.wait_sample(60)
            status = await _cmd_settle(ela)
            length = await ela.read(ADDR_CAPTURE_LEN)
            if not status & 0x4 or length != 1:
                bad.append((ctrl, edges, hex(status), length))
    assert not bad, f"(CTRL, sample edges, STATUS, CAPTURE_LEN): {bad}"


@cocotb.test()
async def jtag_reset_lets_a_crossing_arm_run(dut):
    """A reset of jtag_rst alone loses no ARM: one still crossing runs once,
    with the settings its write took."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut, sample_period_ns=60)
    dut.probe_in.value = 0
    arms = [0]
    cocotb.start_soon(_count_arms(dut, arms))
    bad = []
    for delay in range(6):
        await _configure_never_fires(ela)
        arms[0] = 0
        await ela.write(ADDR_CTRL, 0x1)
        await ela.wait_jtag(1 + 3 * delay)
        await _pulse_jtag_rst(ela)
        await ela.wait_sample(30)
        status = await _cmd_settle(ela)
        if arms[0] != 1 or status & 0x7 != 0x1:
            bad.append((delay, arms[0], hex(status)))
        await ela.write(ADDR_CTRL, 0x2)
        await _cmd_settle(ela)
    assert not bad, f"(delay, arms, STATUS): {bad}"


@cocotb.test()
async def jtag_reset_lets_a_crossing_release_run(dut):
    """A reset of jtag_rst alone keeps the stream release it finds in
    flight, session and sequence number included."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut, sample_period_ns=200)
    stream = StreamHost(ela)
    bad = []
    for delay in range(4):
        await stream.start(raw=False)
        session = await _current_session(stream)
        for _ in range(200):
            if int(dut.stream_w_pub.value) >= 1:
                break
            await ela.wait_sample(1)
        await ela.write(ADDR_STREAM_RELEASE, (session << 24) | 1)
        await ela.wait_jtag(1 + 8 * delay)
        await _pulse_jtag_rst(ela)
        await ela.wait_sample(20)
        taken, refused = int(dut.stream_r.value), int(dut.stream_rel_err.value)
        if taken != 1 or refused:
            bad.append((delay, taken, refused))
        await ela.write(ADDR_CTRL, 0x2)
        await _cmd_settle(ela)
    assert not bad, f"(delay, released through, error): {bad}"


@cocotb.test()
async def release_after_a_sample_reset_is_refused(dut):
    """A stream release that reaches the sample side only after a reset of
    sample_rst alone is refused: the reset ended the session it names."""
    if NUM_SEGMENTS < 2:
        return
    ela, sample, _ = await _setup_gated(dut)
    stream = StreamHost(ela)
    await stream.start(raw=False)
    session = await _current_session(stream)
    await _stop(dut.sample_clk, sample)
    await ela.write(ADDR_STREAM_RELEASE, (session << 24) | 0)
    await ela.wait_jtag(1)
    dut.sample_rst.value = 1
    await Timer(30, unit="ns")
    dut.sample_rst.value = 0
    await Timer(30, unit="ns")
    sample["run"] = True
    await ela.wait_sample(60)
    status = await ela.read(ADDR_STREAM_STATUS)
    assert status & 0x13 == 0x10, f"STREAM_STATUS=0x{status:x}"


@cocotb.test()
async def full_reset_drops_a_crossing_release(dut):
    """A stream release on its way through a full reset is dropped, not
    refused, however few sample edges the reset lasts."""
    if NUM_SEGMENTS < 2:
        return
    ela, sample, _ = await _setup_gated(dut)
    stream = StreamHost(ela)
    bad = []
    for edges in range(4):  # between the write and the reset
        await stream.start(raw=False)
        session = await _current_session(stream)
        await _stop(dut.sample_clk, sample)
        await ela.write(ADDR_STREAM_RELEASE, (session << 24) | 0)
        await ela.wait_jtag(1)
        for _ in range(edges):
            sample["run"] = True
            await _stop(dut.sample_clk, sample)
        dut.sample_rst.value = 1
        dut.jtag_rst.value = 1
        await Timer(30, unit="ns")
        dut.sample_rst.value = 0
        await ela.wait_jtag(2)
        dut.jtag_rst.value = 0
        await ela.wait_jtag(4)
        sample["run"] = True
        await ela.wait_sample(40)
        status = await ela.read(ADDR_STREAM_STATUS)
        if status & 0x5F != 0x40 or int(dut.stream_rel_err.value):
            bad.append((edges, hex(status)))
    assert not bad, f"(sample edges, STREAM_STATUS): {bad}"


@cocotb.test()
async def dropped_arm_leaves_a_current_stream_status(dut):
    """STREAM_STATUS[6] comes back after a reset that drops an ARM, at every
    point of its crossing: a host waiting for it must not time out."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut, sample_period_ns=200)
    dut.probe_in.value = 0
    bad = []
    for both in (True, False):
        for delay in range(6):
            await _configure_never_fires(ela)
            await ela.write(ADDR_CTRL, 0x1)
            await ela.wait_sample(delay)
            dut.sample_rst.value = 1
            if both:
                dut.jtag_rst.value = 1
            await ela.wait_sample(1)
            dut.sample_rst.value = 0
            if both:
                await ela.wait_jtag(2)
                dut.jtag_rst.value = 0
            await ela.wait_sample(30)
            await _cmd_settle(ela)
            status = await ela.read(ADDR_STREAM_STATUS)
            if not status & 0x40:
                bad.append((both, delay, hex(status)))
            await ela.write(ADDR_CTRL, 0x2)
            await _cmd_settle(ela)
    assert not bad, f"(both resets, delay, STREAM_STATUS): {bad}"


@cocotb.test()
async def handshakes_realign_after_a_full_reset(dut):
    """Whatever level a toggle starts at (a flow without initial values),
    a reset of both domains brings each handshake back in step: no command
    runs, STATUS[4] clears, and later commands and releases are taken."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    ela = await setup(dut)
    dut.probe_in.value = 0
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    await ela.wait_jtag(1)
    # GHDL keeps a deposited signal at its value until the next event on its
    # driver, so the deposit stands in for an unknown start on Icarus only.
    if "ghdl" not in cocotb.SIM_NAME.lower():
        dut.arm_toggle_jtag.value = 1
        dut.reset_toggle_jtag.value = 1
        dut.rb_meta_toggle_sample.value = 1
        if NUM_SEGMENTS > 1:
            dut.jtag_rel_req.value = 1
    await ela.wait_sample(8)
    dut.sample_rst.value = 0
    await ela.wait_jtag(2)
    dut.jtag_rst.value = 0
    arms = [0]
    cocotb.start_soon(_count_arms(dut, arms))
    await ela.wait_sample(30)
    status = await _cmd_settle(ela, "STATUS[4] after the full reset")
    assert arms[0] == 0 and not status & 0x7, f"a command ran: 0x{status:x}"
    await _configure_never_fires(ela)
    await ela.write(ADDR_CTRL, 0x1)
    status = await _cmd_settle(ela)
    assert status & 0x1 and arms[0] == 1, f"ARM after the reset: 0x{status:x}"
    if NUM_SEGMENTS > 1:
        stream = StreamHost(ela)
        await stream.start(raw=False)
        await stream.release(await _current_session(stream), 0)
        assert not int(dut.stream_rel_err.value), "release refused"


@cocotb.test()
async def jtag_reset_done_describes_the_buffer(dut):
    """After a reset of jtag_rst alone the buffer still holds the capture,
    so the next snapshot shows DONE and CAPTURE_LEN for it again, with the
    same samples."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut)
    dut.probe_in.value = 0x3C
    await ela.configure_value_capture(pre=0, post=2, value=0, mask=0)
    await ela.write(ADDR_CTRL, 0x1)
    await _cmd_settle(ela)
    await ela.wait_done()
    before = await ela.read_samples(3)
    await _pulse_jtag_rst(ela)
    await ela.wait_sample(40)
    await _cmd_settle(ela)
    assert not await ela.read(ADDR_STATUS) & 0x4, "DONE right after the JTAG reset"
    # A refused release (streaming is off) changes the stream state, so the
    # sample side sends a new snapshot.
    await ela.write(ADDR_STREAM_RELEASE, 0)
    await ela.wait_sample(40)
    status = await ela.read(ADDR_STATUS)
    length = await ela.read(ADDR_CAPTURE_LEN)
    assert status & 0x4 and length == 3, f"STATUS=0x{status:x} LEN={length}"
    assert await ela.read_samples(3) == before


@cocotb.test()
async def ctrl3_stream_session_is_the_armed_one(dut):
    """CTRL=3 with the ring on: the first STREAM_STATUS that reports the
    current session (bit 6) names the session the ring runs in, not one of
    the reset between."""
    if NUM_SEGMENTS < 2:
        return
    ela = await setup(dut, sample_period_ns=400)
    await ela.configure_value_capture(pre=0, post=3, value=0, mask=0)
    await ela.write(ADDR_STREAM_CTRL, 0x1)
    for _ in range(3):
        await ela.write(ADDR_CTRL, 0x3)
        first = None
        dut.jtag_addr.value = ADDR_STREAM_STATUS
        dut.jtag_rd_en.value = 1
        for _ in range(3000):  # the read data, on every JTAG clock
            await RisingEdge(dut.jtag_clk)
            await ReadOnly()
            st = int(dut.jtag_rdata.value)
            if st & 0x40:
                first = st
                break
        await RisingEdge(dut.jtag_clk)
        dut.jtag_rd_en.value = 0
        assert first is not None, "bit 6 never set"
        await ela.wait_sample(40)
        later = await ela.read(ADDR_STREAM_STATUS)
        assert (first >> 8) & 0xFF == (later >> 8) & 0xFF, (
            f"first current session {first >> 8 & 0xFF}, ring runs {later >> 8 & 0xFF}"
        )
    await ela.write(ADDR_STREAM_CTRL, 0x0)
    await ela.write(ADDR_CTRL, 0x2)
    await _cmd_settle(ela)


@cocotb.test()
async def first_arm_history_has_no_reset_padding(dut):
    """With a probe pipe, the pipe holds its reset value for a few clocks
    after sample_rst: the first arm's history never contains it."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0):
        return
    _idle_inputs(dut, 0x5A)
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    ela = ElaDriver(dut)
    # Reset the sample side over a few edges, then stop its clock until the
    # ARM has been written.
    for _ in range(4):
        dut.sample_clk.value = 1
        await Timer(5, unit="ns")
        dut.sample_clk.value = 0
        await Timer(5, unit="ns")
    dut.sample_rst.value = 0
    await ela.wait_jtag(2)
    dut.jtag_rst.value = 0
    await ela.wait_jtag(4)
    await ela.configure_value_capture(pre=6, post=0, value=0, mask=0)
    await ela.write(ADDR_CTRL, 0x1)
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    assert (await ela.wait_done()) & 0x4
    window = [s & 0xFF for s in await ela.read_samples(7)]
    assert window == [0x5A] * 7, [hex(s) for s in window]


@cocotb.test()
async def boot_done_survives_a_late_jtag_reset(dut):
    """STARTUP_ARM=1 and jtag_rst released after the boot capture has
    completed: its snapshot, sent while jtag_rst was held, is copied after."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    _idle_inputs(dut, 0x5A)
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    ela = ElaDriver(dut)
    await ela.wait_sample(4)
    dut.sample_rst.value = 0
    await ela.wait_sample(40)  # the boot capture completes here
    dut.jtag_rst.value = 0
    await ela.wait_jtag(20)
    status = await ela.read(ADDR_STATUS)
    length = await ela.read(ADDR_CAPTURE_LEN)
    assert status & 0x4 and length == 1, f"STATUS=0x{status:x} LEN={length}"
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 0x5A


@cocotb.test()
async def boot_capture_without_reset_reads_back(dut):
    """STARTUP_ARM=1 with no reset pulse at all: the boot capture runs from
    the configuration-time values and reads back without X (BUG-338)."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    dut.sample_rst.value = 0
    dut.jtag_rst.value = 0
    dut.probe_in.value = 0x5A
    dut.trigger_in.value = 0
    dut.jtag_wr_en.value = 0
    dut.jtag_rd_en.value = 0
    dut.jtag_addr.value = 0
    dut.jtag_wdata.value = 0
    if hasattr(dut, "burst_rd_active"):
        dut.burst_rd_active.value = 0
    dut.burst_rd_addr.value = 0
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    ela = ElaDriver(dut)
    status = await ela.wait_done()
    assert not status & 0x10, f"boot capture: 0x{status:x}"
    assert await ela.read(ADDR_CAPTURE_LEN) == 1
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 0x5A
    # A manual ARM before any reset takes the power-up settings, which are
    # the reset ones: lengths 0, EQ 0 with the mask all ones, so it waits
    # for a 0.  The sequencer's value / mask tables have no power-up value
    # (RAM-inferred): with TRIG_STAGES > 1 they need a write or a reset first.
    if env_int("ELA_PARAM_TRIG_STAGES", 1) > 1:
        # Stage 0 starts final, as after a reset.
        assert await ela.read(ADDR_SEQ_BASE) == 0x0000_1000
        return
    await ela.write(ADDR_CTRL, 0x1)
    await _cmd_settle(ela, "STATUS[4] after the manual ARM")
    await ela.wait_sample(40)
    status = await ela.read(ADDR_STATUS)
    assert status & 0x5 == 0x1, f"manual ARM at 0x5A: 0x{status:x}"
    dut.probe_in.value = 0
    status = await ela.wait_done()
    assert await ela.read(ADDR_CAPTURE_LEN) == 1, f"manual ARM: 0x{status:x}"
    assert await ela.read(ADDR_DATA_BASE) == 0
    # So does the arm that follows a soft reset (STARTUP_ARM=1).
    dut.probe_in.value = 0x5A
    await ela.wait_sample(10)
    await ela.write(ADDR_CTRL, 0x2)
    await _cmd_settle(ela, "STATUS[4] after the soft reset")
    await ela.wait_sample(40)
    status = await ela.read(ADDR_STATUS)
    assert status & 0x5 == 0x1, f"soft reset at 0x5A: 0x{status:x}"
    dut.probe_in.value = 0
    await ela.wait_done()


@cocotb.test()
async def boot_capture_outlives_sample_clk(dut):
    """STARTUP_ARM=1: the boot capture reads back when sample_clk stops before
    jtag_clk first runs, at power-up without a reset and after a full reset.
    An earlier snapshot of the idle state would wait for both clocks.  Not for
    segmented builds: they send one per segment."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    _idle_inputs(dut, 0x5A)
    dut.sample_rst.value = 0
    dut.jtag_rst.value = 0
    sample, jtag = {"run": False}, {"run": False}
    cocotb.start_soon(_gated_clock(dut.sample_clk, sample, 5))
    cocotb.start_soon(_gated_clock(dut.jtag_clk, jtag, 7))
    ela = ElaDriver(dut)
    await Timer(20, unit="ns")
    for what in ("power-up", "full reset"):
        sample["run"] = True
        await ela.wait_sample(40)  # the boot capture completes here
        await _stop(dut.sample_clk, sample)
        jtag["run"] = True
        await ela.wait_jtag(10)
        status = await ela.read(ADDR_STATUS)
        length = await ela.read(ADDR_CAPTURE_LEN)
        assert status & 0x4 and length == 1, f"{what}: STATUS=0x{status:x} LEN={length}"
        assert await ela.read(ADDR_DATA_BASE) & 0xFF == 0x5A, what
        await _stop(dut.jtag_clk, jtag)
        # Between clock edges, so only the asynchronous resets act.
        dut.sample_rst.value = 1
        dut.jtag_rst.value = 1
        await Timer(20, unit="ns")
        dut.sample_rst.value = 0
        dut.jtag_rst.value = 0
        await Timer(20, unit="ns")


@cocotb.test()
async def boot_capture_waits_for_the_external_trigger(dut):
    """STARTUP_ARM=1 with DEFAULT_TRIG_EXT=2 (AND): the boot capture of a core
    that was never reset stays armed until trigger_in goes high."""
    _idle_inputs(dut, 0x5A)
    dut.sample_rst.value = 0
    dut.jtag_rst.value = 0
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    ela = ElaDriver(dut)
    await ela.wait_sample(60)
    status = await ela.read(ADDR_STATUS)
    assert status & 0x7 == 0x1, f"trigger_in low: STATUS=0x{status:x}"
    dut.trigger_in.value = 1
    await ela.wait_done()
    assert await ela.read(ADDR_CAPTURE_LEN) == 1
    assert await ela.read(ADDR_DATA_BASE) & 0xFF == 0x5A


@cocotb.test()
async def boot_capture_needs_few_sample_clocks(dut):
    """STARTUP_ARM=1: with jtag_clk running, the boot capture after a full
    reset is reported even if sample_clk stops soon after it.  Neither the
    idle state nor a command the reset dropped may take the handshake first."""
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    ela, sample, _ = await _setup_gated(dut, sample_half_ns=7, probe=0x5A)
    await ela.wait_done()
    # The command arrives with the capture itself unless the probe is
    # registered; the level it leaves then takes a second snapshot.
    clocks = 8 if env_int("ELA_PARAM_INPUT_PIPE", 0) else 11
    bad = []
    for ctrl in (None, 0x1, 0x2, 0x3):
        await ela.wait_sample(20)  # the handshake is over
        await _stop(dut.sample_clk, sample)
        if ctrl is not None:
            await ela.write(ADDR_CTRL, ctrl)
            await ela.wait_jtag(4)
        dut.sample_rst.value = 1
        dut.jtag_rst.value = 1
        await Timer(30, unit="ns")
        dut.sample_rst.value = 0
        dut.jtag_rst.value = 0
        await ela.wait_jtag(4)
        sample["run"] = True
        await ela.wait_sample(clocks - 1)
        await _stop(dut.sample_clk, sample)
        await ela.wait_jtag(10)
        status = await ela.read(ADDR_STATUS)
        length = await ela.read(ADDR_CAPTURE_LEN)
        if not status & 0x4 or length != 1:
            bad.append((ctrl, hex(status), length))
        sample["run"] = True
    assert not bad, f"(CTRL, STATUS, CAPTURE_LEN): {bad}"


@cocotb.test()
async def first_segmented_arm_is_reported(dut):
    """Segmented: the first ARM after power-up, with no reset, starts a
    session and sets STREAM_STATUS[6] within the sample clocks it takes
    after a full reset, with 0 to 4 of them before the write."""
    _idle_inputs(dut, 0x5A)
    dut.sample_rst.value = 0
    dut.jtag_rst.value = 0
    sample = {"run": False}
    cocotb.start_soon(_gated_clock(dut.sample_clk, sample, 7))
    cocotb.start_soon(_gated_clock(dut.jtag_clk, {"run": True}, 7))
    ela = ElaDriver(dut)
    await ela.wait_jtag(2)
    bad = []
    for what, idle in (("power-up", 0), *(("full reset", n) for n in range(5))):
        await ela.configure_value_capture(pre=0, post=4, value=0xFF, mask=0xFF)
        for _ in range(idle):
            sample["run"] = True
            await _stop(dut.sample_clk, sample)
        await ela.write(ADDR_CTRL, 0x1)
        await ela.wait_jtag(4)
        assert await ela.read(ADDR_STREAM_STATUS) & 0x40 == 0, what
        sample["run"] = True
        await ela.wait_sample(9)  # _stop() lets a tenth through
        await _stop(dut.sample_clk, sample)
        await ela.wait_jtag(10)
        stream = await ela.read(ADDR_STREAM_STATUS)
        status = await ela.read(ADDR_STATUS)
        # Armed, not done, the command no longer crossing; session 1.
        if not stream & 0x40 or stream >> 8 & 0xFF != 1 or status & 0x15 != 0x1:
            bad.append((what, idle, hex(stream), hex(status)))
        sample["run"] = True
        await ela.wait_sample(20)
        await _stop(dut.sample_clk, sample)
        dut.sample_rst.value = 1
        dut.jtag_rst.value = 1
        await Timer(20, unit="ns")
        dut.sample_rst.value = 0
        dut.jtag_rst.value = 0
        await ela.wait_jtag(2)
    assert not bad, f"(after, idle clocks, STREAM_STATUS, STATUS): {bad}"


@cocotb.test()
async def burst_start_without_reset(dut):
    """The burst outputs are defined from power-up: each BURST_PTR write
    toggles burst_start, which a burst reader compares with the last one."""
    _idle_inputs(dut)
    dut.sample_rst.value = 0
    dut.jtag_rst.value = 0
    cocotb.start_soon(Clock(dut.sample_clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 14, unit="ns").start())
    ela = ElaDriver(dut)
    await ela.wait_jtag(2)
    assert str(dut.burst_start.value) == "0"
    assert str(dut.burst_timestamp.value) == "0"
    for expected in ("1", "0"):
        await ela.write(ADDR_BURST_PTR, 0)
        await ela.wait_jtag(2)
        assert str(dut.burst_start.value) == expected


def _leaves(path: str, value):
    """(path, text) of every element of a value, through nested arrays."""
    if isinstance(value, (Array, list, tuple)):
        for i, element in enumerate(value):
            yield from _leaves(f"{path}[{i}]", element)
    else:
        yield path, str(value)


def _signal_values(handle) -> dict[str, str]:
    """Every signal under handle, array elements apart, by path."""
    values = {}
    for child in handle:
        try:
            if not hasattr(child, "value"):  # a generate block or instance
                values.update(_signal_values(child))
                continue
            if isinstance(child, IntegerObject) and "GHDL" not in cocotb.SIM_NAME:
                continue  # a loop variable
            values.update(_leaves(child._path.lower(), child.value))
        except Exception:  # noqa: BLE001 - not readable in this simulator
            continue
    return values


def _is_defined(text: str) -> bool:
    return not set(text.upper()) & set("XUZW-")


# Written over JTAG, with a reset value and no power-up value: Libero maps
# them to RAM and rejects one (MF682).  The rest only reads them.
SEQ_TABLES = ("jtag_seq_value_a", "jtag_seq_mask_a", "jtag_seq_value_b", "jtag_seq_mask_b")
POWER_UP_EXEMPT = (*SEQ_TABLES, *(f"{name}_w" for name in SEQ_TABLES),
                   "seq_rd_word", "jtag_rdata_mux")


@cocotb.test()
async def power_up_state_is_the_reset_state(dut):
    """A reset of both domains with no clock running changes no signal, nor
    gives a value to one that had none (POWER_UP_EXEMPT apart).  ECP5, Gowin,
    Nexus and Cyclone V flip-flops cannot power up to one value and reset
    asynchronously to the other.  GHDL does not list arrays of vectors;
    sim/run_yosys_synth.py compares those in VHDL."""
    for name in ("sample_clk", "jtag_clk", "sample_rst", "jtag_rst", "probe_in",
                 "trigger_in", "jtag_wr_en", "jtag_rd_en", "jtag_addr", "jtag_wdata",
                 "burst_rd_addr", "burst_rd_active"):
        if hasattr(dut, name):
            getattr(dut, name).value = 0
    await Timer(1, "ns")
    before = _signal_values(dut)
    # Not an empty comparison: these differed once.
    compared = {path.split(".")[-1].split("[")[0] for path, text in before.items()
                if _is_defined(text)}
    expected = {"jtag_trig_mode", "jtag_trig_mask", "trig_mask", "sample_rst_guard",
                "post_left_zero", "burst_start", "burst_timestamp"}
    if cocotb.top._name.lower() == "fcapz_ela" and "GHDL" not in cocotb.SIM_NAME:
        expected |= {"wide_ma", "seq_mask_a", "seq_mask_b"}  # arrays
    assert expected <= compared, f"not compared: {expected - compared}"
    if env_int("ELA_PARAM_EXT_TRIG_EN", 0):
        mode = env_int("ELA_PARAM_DEFAULT_TRIG_EXT", 0)
        for name in ("jtag_trig_ext", "trig_ext_stage"):
            assert str(getattr(dut, name).value) == f"{mode:02b}", name
    dut.sample_rst.value = 1
    dut.jtag_rst.value = 1
    await Timer(1, "ns")
    dut.sample_rst.value = 0
    dut.jtag_rst.value = 0
    await Timer(1, "ns")
    after = _signal_values(dut)
    assert before.keys() == after.keys()
    exempt = {path for path in before
              if path.split(".")[-1].split("[")[0] in POWER_UP_EXEMPT}
    changed = {path: (value, after[path]) for path, value in before.items()
               if path not in exempt and after[path] != value}
    # The exempt tables have no power-up value, in either language.
    tables = {path: before[path] for path in exempt
              if path.split(".")[-1].split("[")[0] in SEQ_TABLES
              and set(before[path]) & set("01")}
    if env_int("ELA_PARAM_TRIG_STAGES", 1) > 1 and "GHDL" not in cocotb.SIM_NAME:
        found = {path.split(".")[-1].split("[")[0] for path in exempt}
        built = SEQ_TABLES if env_int("ELA_PARAM_DUAL_COMPARE", 1) else SEQ_TABLES[:2]
        assert set(built) <= found, f"tables not found: {set(built) - found}"
    dut._log.info("compared %d signals, %d of them undefined, %d exempt", len(before) - len(exempt),
                  sum(not _is_defined(text) for text in before.values()), len(exempt))
    assert not changed, f"power-up value, value after a reset: {changed}"
    assert not tables, f"has a power-up value: {tables}"


# -- fcapz_ela_tiny -----------------------------------------------------------
# Run by `run_cocotb_ela.py --core tiny`, which also runs the shared tests
# above that the tiny core must pass unchanged.  The tiny core's own contract:
# what it reports, and the registers it leaves out or narrows.

TINY_LEN_W = (DEPTH).bit_length()  # $clog2(DEPTH + 1) for a power-of-two DEPTH


def _tiny_only() -> None:
    assert os.environ.get("ELA_CORE") == "tiny", "fcapz_ela_tiny test run on another core"


@cocotb.test()
async def tiny_identity_and_caps(dut):
    """The tiny core reports one trigger stage, one channel and segment, the
    compare caps of fcapz_ela built with every option off, and none of the
    optional window features (DATA_OFFSET, CAPTURE_GEN, wide trigger, stream
    ring)."""
    _tiny_only()
    ela = await setup(dut)
    assert await ela.read(0x0000) & 0xFFFF == 0x4C41
    assert await ela.read(ADDR_FEATURES) == 0x0001_0101
    assert await ela.read(ADDR_COMPARE_CAPS) == 0x004A_01C3
    assert await ela.read(ADDR_NUM_CHAN) == 1
    assert await ela.read(ADDR_NUM_SEGMENTS) == 1
    assert await ela.read(ADDR_SEG_STATUS) == 0x8000_0000
    for addr in (ADDR_TIMESTAMP_W, ADDR_PROBE_MUX_W, ADDR_RLE_W):
        assert await ela.read(addr) == 0, f"{addr:#06x}"


@cocotb.test()
async def tiny_unbuilt_registers_read_zero(dut):
    """Registers of features the tiny core does not build ignore writes and
    read 0, CTRL included; a write to them changes no capture."""
    _tiny_only()
    ela = await setup(dut)
    unbuilt = (
        ADDR_CTRL, ADDR_SQ_MODE, ADDR_SQ_VALUE, ADDR_SQ_MASK, ADDR_CHAN_SEL,
        ADDR_PROBE_SEL, ADDR_DECIM, ADDR_TRIG_EXT, ADDR_SEG_SEL, ADDR_TRIG_DELAY,
        ADDR_TRIG_HOLDOFF, ADDR_WIDE_SEL, ADDR_DATA_OFFSET, ADDR_CAPTURE_GEN,
        ADDR_RLE_CTRL, ADDR_RLE_POST_CLKS, ADDR_STREAM_CTRL, ADDR_STREAM_RELEASE,
        ADDR_STREAM_DATA, ADDR_STREAM_STATUS, ADDR_SEQ_BASE, ADDR_SEQ_BASE + 4,
    )
    for addr in unbuilt:
        if addr != ADDR_CTRL:
            await ela.write(addr, 0xFFFF_FFFC)  # never ARM / RESET via CTRL
        assert await ela.read(addr) == 0, f"{addr:#06x} reads back"
    # Trigger delay / decimation writes above must not reach a capture.
    window = await _counter_window(ela, pre=2, post=2, value=0x40)
    assert window == [0x3E, 0x3F, 0x40, 0x41, 0x42], window


@cocotb.test()
async def tiny_config_readback_keeps_used_bits(dut):
    """Configuration registers read back the bits the core uses -- the low
    SAMPLE_W bits of TRIG_VALUE / TRIG_MASK, the low LEN_W bits of PRETRIG /
    POSTTRIG, TRIG_MODE[1:0], STARTUP_ARM[0] -- and their reset values."""
    _tiny_only()
    ela = await setup(dut)
    sample_mask = (1 << SAMPLE_W) - 1
    len_mask = (1 << TINY_LEN_W) - 1
    resets = {
        ADDR_PRETRIG: 0, ADDR_POSTTRIG: 0, ADDR_TRIG_MODE: 1,
        ADDR_TRIG_VALUE: 0, ADDR_TRIG_MASK: sample_mask,
        ADDR_STARTUP_ARM: env_int("ELA_PARAM_STARTUP_ARM", 0),
    }
    for addr, want in resets.items():
        got = await ela.read(addr)
        assert got == want, f"reset {addr:#06x}: {got:#x}, want {want:#x}"
    kept = {
        ADDR_PRETRIG: len_mask, ADDR_POSTTRIG: len_mask, ADDR_TRIG_MODE: 0x3,
        ADDR_TRIG_VALUE: sample_mask, ADDR_TRIG_MASK: sample_mask,
        ADDR_STARTUP_ARM: 0x1,
    }
    for pattern in (0xFFFF_FFFF, 0xA5C3_5A3C):
        for addr in kept:
            await ela.write(addr, pattern)
        for addr, used in kept.items():
            got = await ela.read(addr)
            assert got == pattern & used, f"{addr:#06x}: {got:#x}, want {pattern & used:#x}"
    await ela.write(ADDR_STARTUP_ARM, 0)


@cocotb.test()
async def tiny_window_reads_zero_past_capture(dut):
    """Before any capture the whole DATA window reads 0; after one, words
    0..CAPTURE_LEN-1 are the samples, oldest first, and every word past them
    reads 0 up to the end of the window."""
    _tiny_only()
    ela = await setup(dut)
    for i in (0, 1, DEPTH - 1):
        assert await ela.read(ADDR_DATA_BASE + 4 * i) == 0, f"word {i} before capture"
    sample_mask = (1 << SAMPLE_W) - 1
    pre, post = 1, 1
    await ela.configure_value_capture(pre=pre, post=post, value=5 & sample_mask,
                                      mask=sample_mask)
    await ela.arm()
    await ela.drive_counter(24, mask=sample_mask)
    assert await ela.wait_done() & 0x4
    n = pre + post + 1
    assert await ela.read(ADDR_CAPTURE_LEN) == n
    got = [await ela.read(ADDR_DATA_BASE + 4 * i) for i in range(n)]
    want = [(5 - pre + i) & sample_mask for i in range(n)]
    assert got == want, f"window {got}, want {want}"
    for i in sorted({n, n + 1, DEPTH - 1}):
        if i < DEPTH:
            assert await ela.read(ADDR_DATA_BASE + 4 * i) == 0, f"word {i} past the capture"


@cocotb.test()
async def tiny_power_up_values(dut):
    """Before any clock or reset the core already holds the values fcapz_ela
    sets at configuration: idle, and a startup arm pending if STARTUP_ARM."""
    _tiny_only()
    await Timer(1, "ns")  # let the configuration-time values settle
    startup = env_int("ELA_PARAM_STARTUP_ARM", 0)
    expect = {"armed": 0, "triggered": 0, "done": 0,
              "startup_arm_pending": startup, "jtag_startup_arm": startup}
    for name, value in expect.items():
        got = str(getattr(dut, name).value)
        assert got == str(value), (name, got, value)


@cocotb.test()
async def tiny_sample_reset_startup_arms_from_reset_values(dut):
    """STARTUP_ARM=1: after a reset of sample_rst alone the startup arm takes
    the reset values (lengths 0, EQ mode), as fcapz_ela's *_stage registers
    hold them, not the settings snapshotted by the last ARM."""
    _tiny_only()
    if env_int("ELA_PARAM_STARTUP_ARM", 0) == 0:
        return
    ela = await setup(dut)
    dut.probe_in.value = 0

    async def settle() -> None:
        for _ in range(200):
            if not await ela.read(ADDR_STATUS) & 0x10:
                return
        raise AssertionError("STATUS[4] did not clear")

    await settle()
    # Change detection with mask 0 never fires: the core stays armed.
    await ela.write(ADDR_PRETRIG, 2)
    await ela.write(ADDR_POSTTRIG, 2)
    await ela.write(ADDR_TRIG_MODE, 2)
    await ela.write(ADDR_TRIG_MASK, 0)
    for _ in range(2):  # two ARMs: the arm toggle is back at 0
        await ela.write(ADDR_CTRL, 0x1)
        await settle()
    await ela.wait_sample(20)
    assert not await ela.read(ADDR_STATUS) & 0x4, "change capture with mask 0 completed"

    await RisingEdge(dut.sample_clk)
    dut.sample_rst.value = 1
    await ela.wait_sample(2)
    dut.sample_rst.value = 0
    status = await ela.wait_done()
    assert not status & 0x8, f"overflow, status=0x{status:08x}"
    assert await ela.read(ADDR_CAPTURE_LEN) == 1
