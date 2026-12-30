# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""cocotb bench for fcapz_ela_deep, the ELA recording into external memory.

The probe bus carries the sample-clock cycle number (as in the fcapz_dcb
bench), so the recorded trigger sample says exactly which sample the ELA's
trigger decision committed on.  The checks: the recorded trigger sample is
the one the ELA's compare matched, for every input pipeline depth, and the
TRIG_DELAY-th after it with a delay; one ARM of the recorder arms the ELA,
and an ARM it refuses does not; the ELA triggers only the run that armed it;
the wait-for-full option holds the trigger off until the ring is full; ELA
settings writes count in the recorder's SEQ; ELA CTRL writes are dropped.

Parameters come from DCB_PARAM_* and ELA_PARAM_* (sim/run_cocotb_ela_deep.py).
"""

from __future__ import annotations

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from dcb_test import (
    BASE_LO,
    CMD_ABORT,
    CMD_ARM,
    CTRL,
    MASK,
    SB,
    SLOW,
    ST_ABORT,
    ST_ARMED,
    ST_CFGERR,
    ST_FULL,
    ST_REJECT,
    ST_TRIG,
    STATUS,
    VERSION,
    Bench,
)

INPUT_PIPE = int(os.environ.get("ELA_PARAM_INPUT_PIPE", "0"))
SAMPLE_W = int(os.environ.get("DCB_PARAM_SAMPLE_W", "32"))

PAGE = 0x7F00
FEATURES, RUN_GEN, SEQ, ARM_IF = 0x5C, 0x60, 0x7C, 0x88
ELA_VERSION, ELA_CTRL, ELA_STATUS = 0x0000, 0x0004, 0x0008
ELA_PRETRIG, ELA_POSTTRIG = 0x0014, 0x0018
ELA_TRIG_MODE, ELA_TRIG_VALUE, ELA_TRIG_MASK = 0x0020, 0x0024, 0x0028
ELA_TRIG_DELAY, ELA_TRIG_HOLDOFF, ELA_CAPS = 0x00D4, 0x00DC, 0x00E0
ELA_ARMED = 1
ELA_BUSY = 0x7          # armed, triggered, done
MODE_EQ, MODE_CHANGED = 1, 2
CAPS_HAS_DEEP = 1 << 24


class DeepBench(Bench):
    """The fcapz_dcb bench, its recorder registers moved to the 0x7F00 page."""

    probe_override: int | None = None

    async def _probe(self) -> None:
        d = self.dut
        while True:
            await FallingEdge(d.sample_clk)
            self.cycle += 1
            v = self.cycle if self.probe_override is None else self.probe_override
            d.probe_in.value = v & MASK
            d.trigger_in.value = 0

    async def start(self) -> None:
        d = self.dut
        s, a, j = self.periods or (10.0 * SLOW, 8.0, 31.0)
        cocotb.start_soon(Clock(d.sample_clk, s, unit="ns").start())
        cocotb.start_soon(Clock(d.axi_clk, a, unit="ns").start())
        cocotb.start_soon(Clock(d.jtag_clk, j, unit="ns").start())
        d.probe_in.value = 0
        d.trigger_in.value = 0
        d.jtag_wr_en.value = 0
        d.jtag_rd_en.value = 0
        d.jtag_addr.value = 0
        d.jtag_wdata.value = 0
        d.sample_rst.value = 1
        d.axi_rst.value = 1
        d.jtag_rst.value = 1
        cocotb.start_soon(self.slave.run())
        cocotb.start_soon(self._probe())
        await Timer(200, unit="ns")
        d.sample_rst.value = 0
        d.axi_rst.value = 0
        d.jtag_rst.value = 0
        await self.wait_ready()

    async def wr(self, addr: int, data: int) -> None:
        await super().wr(PAGE + addr, data)

    async def rd(self, addr: int) -> int:
        return await super().rd(PAGE + addr)

    async def ewr(self, addr: int, data: int) -> None:
        await Bench.wr(self, addr, data)

    async def erd(self, addr: int) -> int:
        return await Bench.rd(self, addr)

    async def ela_trigger(self, value: int, mask: int = MASK, mode: int = MODE_EQ,
                          delay: int = 0, holdoff: int = 0) -> None:
        await self.ewr(ELA_PRETRIG, 0)
        await self.ewr(ELA_POSTTRIG, 0)
        await self.ewr(ELA_TRIG_MODE, mode)
        await self.ewr(ELA_TRIG_VALUE, value & MASK)
        await self.ewr(ELA_TRIG_MASK, mask & MASK)
        await self.ewr(ELA_TRIG_DELAY, delay)
        await self.ewr(ELA_TRIG_HOLDOFF, holdoff)

    async def wait_status(self, bits: int, limit: int = 4000) -> int:
        for _ in range(limit):
            st = await self.rd(STATUS)
            if st & bits == bits:
                return st
        raise AssertionError(f"STATUS never showed {bits:#x} (last {st:#x})")

    async def until_cycle(self, cycle: int) -> None:
        while self.cycle < cycle:
            await FallingEdge(self.dut.sample_clk)


async def new_deep(dut, **kw) -> DeepBench:
    bench = DeepBench(dut, **kw)
    await bench.start()
    return bench


async def run_and_check(b: DeepBench, post: int, want: int | None, *,
                        wait_full: bool = False) -> dict:
    """ARM, wait for the run, check the window and the trigger sample."""
    await b.configure(post, align=0, trig_en=3 if wait_full else 1)
    st = await b.arm()
    assert not st & (ST_REJECT | ST_CFGERR), f"ARM refused, STATUS={st:#x}"
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_TRIG, f"no trigger, STATUS={r['status']:#x}"
    assert r["end_idx"] == r["trig_idx"] + post + 1, r
    b.check_slave()
    b.check_window(r["end_idx"])
    got = b.slave.sample(r["trig_idx"])
    r["trig_value"] = got
    if want is not None:
        assert got == want & MASK, (
            f"trigger sample {r['trig_idx']} holds {got:#x}, the ELA matched {want & MASK:#x}")
    return r


# ---------------------------------------------------------------------------
@cocotb.test()
async def identity(dut):
    b = await new_deep(dut)
    assert await b.erd(ELA_VERSION) & 0xFFFF == 0x4C41, "ELA VERSION is not LA"
    assert await b.erd(ELA_CAPS) & CAPS_HAS_DEEP, "COMPARE_CAPS bit 24 (deep) clear"
    assert await b.rd(VERSION) & 0xFFFF == 0x4443, "recorder VERSION is not DC"
    assert await b.rd(FEATURES) & 0x6 == 0x6, "recorder FEATURES lacks SEQ or wait-full"
    assert await b.erd(ELA_STATUS) & ELA_ARMED == 0


@cocotb.test()
async def trigger_sample_is_the_matched_one(dut):
    b = await new_deep(dut)
    for post in (40, 0):
        v = b.cycle + 600
        await b.ela_trigger(v)
        await run_and_check(b, post, v)


@cocotb.test()
async def trigger_delay_marks_the_delayed_sample(dut):
    b = await new_deep(dut)
    for delay in (1, 7):
        v = b.cycle + 600
        await b.ela_trigger(v, delay=delay)
        await run_and_check(b, 25, v + delay)


@cocotb.test()
async def edge_trigger_marks_the_changed_sample(dut):
    b = await new_deep(dut)
    await b.ela_trigger(0, mask=1 << 4, mode=MODE_CHANGED)
    r = await run_and_check(b, 10, None)
    v = r["trig_value"]
    assert ((v ^ (v - 1)) >> 4) & 1, f"trigger sample {v:#x} is not where bit 4 changes"


@cocotb.test()
async def first_eligible_clock_is_recorded(dut):
    # A compare that always matches commits on the ELA's first armed clock;
    # the recorder is running by then, so the trigger is the one it records.
    b = await new_deep(dut)
    await b.ela_trigger(0, mask=0)
    r = await run_and_check(b, 5, None)
    assert r["trig_idx"] < 12, f"trigger only at sample {r['trig_idx']}"


@cocotb.test()
async def wait_full_holds_the_trigger_until_the_ring_is_full(dut):
    b = await new_deep(dut)
    cap = b.slave.size // SB
    period = 256
    # Low 8 bits only: matches every 256 samples, from the first.
    await b.ela_trigger(0x10, mask=period - 1)
    r = await run_and_check(b, 30, None)
    assert r["trig_idx"] < period + 12, f"no-wait trigger at {r['trig_idx']}"
    assert r["trig_value"] & 0xFF == 0x10
    assert not r["status"] & ST_FULL
    r = await run_and_check(b, 30, None, wait_full=True)
    assert cap <= r["trig_idx"] < cap + period + 12, (
        f"wait-full trigger at {r['trig_idx']}, ring of {cap}")
    assert r["trig_value"] & 0xFF == 0x10
    assert r["status"] & ST_FULL


@cocotb.test()
async def a_refused_arm_never_arms_the_ela(dut):
    b = await new_deep(dut)
    await b.ela_trigger(0, mask=0)
    await b.configure(10, align=0, size=0)
    st = await b.arm()
    assert st & ST_CFGERR, f"bad ring accepted, STATUS={st:#x}"
    for _ in range(20):
        assert await b.erd(ELA_STATUS) & ELA_BUSY == 0, "ELA armed by a refused ARM"


@cocotb.test()
async def ela_ctrl_writes_are_dropped(dut):
    b = await new_deep(dut)
    await b.ela_trigger(b.cycle + 30000)
    await b.ewr(ELA_CTRL, 1)
    for _ in range(20):
        assert await b.erd(ELA_STATUS) & ELA_BUSY == 0, "ELA CTRL ARM went through"
    await b.ela_trigger(0, mask=0)
    await b.ewr(ELA_CTRL, 1)
    for _ in range(20):
        assert await b.erd(ELA_STATUS) & ELA_BUSY == 0, "ELA CTRL ARM went through"


@cocotb.test()
async def ela_writes_count_in_seq(dut):
    b = await new_deep(dut)
    await b.ela_trigger(b.cycle + 5000)
    await b.configure(10, align=0)
    gen0 = await b.rd(RUN_GEN)
    seq = await b.rd(SEQ)
    await b.ewr(ELA_TRIG_VALUE, 123)
    assert await b.rd(SEQ) == seq + 1, "an ELA write did not step SEQ"
    await b.wr(ARM_IF, seq)
    st = await b.wait_cmd()
    assert st & ST_REJECT, f"ARM_IF at a stale SEQ accepted, STATUS={st:#x}"
    assert await b.rd(RUN_GEN) == gen0
    assert await b.erd(ELA_STATUS) & ELA_ARMED == 0
    await b.wr(ARM_IF, await b.rd(SEQ))
    st = await b.wait_cmd()
    assert not st & ST_REJECT, f"ARM_IF at the current SEQ refused, STATUS={st:#x}"
    await b.wait_status(ST_ARMED)
    await b.wr(CTRL, CMD_ABORT)
    await b.wait_done()


@cocotb.test()
async def an_aborted_runs_ela_never_triggers_the_next_run(dut):
    b = await new_deep(dut)
    cap = b.slave.size // SB
    # Run 1: armed (no wait), its trigger far ahead, then aborted.  The ELA
    # stays armed with that trigger.
    v1 = b.cycle + cap // 2 + 400
    await b.ela_trigger(v1)
    await b.configure(10, align=0)
    await b.arm()
    for _ in range(50):
        if await b.erd(ELA_STATUS) & ELA_ARMED:
            break
    else:
        raise AssertionError("ELA never armed")
    await b.wr(CTRL, CMD_ABORT)
    st = await b.wait_done()
    assert st & ST_ABORT
    # Run 2 waits for a full ring; run 1's trigger value comes by during
    # the fill, while the ELA still holds run 1's arm.  Only run 2's
    # trigger, after the fill, may count.
    v2 = b.cycle + cap + 1500
    assert v1 < b.cycle + cap
    await b.ela_trigger(v2)
    r = await run_and_check(b, 20, v2, wait_full=True)
    assert r["status"] & ST_FULL
    assert b.cycle > v1


@cocotb.test()
async def back_to_back_runs_each_take_their_own_trigger(dut):
    b = await new_deep(dut)
    for k in range(3):
        v = b.cycle + 500 + 37 * k
        await b.ela_trigger(v, delay=k)
        await run_and_check(b, 15 + k, v + k)
    assert await b.rd(BASE_LO) == b.slave.base & 0xFFFFFFFF


@cocotb.test()
async def an_old_ela_arm_cannot_trigger_while_the_new_run_arms(dut):
    # Between the clock a run starts and the clock it arms the ELA, an ELA
    # still armed by an aborted run compares with that run's settings.  Put
    # that run's trigger value on the probe for one clock around then: the
    # new run must not take it.  Where the window falls depends on the input
    # pipeline, so sweep the clock; the test counts only if at least one
    # attempt made the old ELA fire inside the window.
    b = await new_deep(dut)
    hits = 0
    for delay in range(8):
        v1 = (b.cycle + 40000) & MASK
        await b.ela_trigger(v1)
        await b.configure(10, align=0)
        await b.arm()
        for _ in range(50):
            if await b.erd(ELA_STATUS) & ELA_ARMED:
                break
        else:
            raise AssertionError("ELA never armed")
        await b.wr(CTRL, CMD_ABORT)
        await b.wait_done()
        v2 = b.cycle + 900
        await b.ela_trigger(v2)
        await b.configure(10, align=0)
        stale = []

        async def jam(delay=delay, v1=v1) -> None:
            # From the ARM request rising on the JTAG side, ahead of the
            # sample clock's synchronizer.
            req = dut.u_dcb.cmd_req
            while True:
                await RisingEdge(dut.sample_clk)
                if int(req.value):
                    break
            for _ in range(delay):
                await RisingEdge(dut.sample_clk)
            b.probe_override = v1
            await RisingEdge(dut.sample_clk)
            b.probe_override = None

        async def watch(stale=stale) -> None:
            while True:
                await RisingEdge(dut.sample_clk)
                if (int(dut.tap_trigger.value) and int(dut.dcb_armed.value)
                        and not int(dut.ela_ours.value)):
                    stale.append(b.cycle)

        cocotb.start_soon(jam())
        watcher = cocotb.start_soon(watch())
        b.slave.mem[:] = bytearray([0xA5]) * b.slave.size
        await b.wr(CTRL, CMD_ARM)
        await b.wait_done()
        watcher.kill()
        hits += bool(stale)
        r = await b.results()
        assert r["status"] & ST_TRIG
        got = b.slave.sample(r["trig_idx"])
        assert got == v2 & MASK, (
            f"delay {delay}: trigger sample {got:#x} at {r['trig_idx']}: "
            f"the aborted run's {v1:#x}?")
    dut._log.info("stale ELA trigger inside the arming window in %d of 8 attempts", hits)
    assert hits, "the aborted run's ELA never fired in the arming window"
