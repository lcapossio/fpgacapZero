# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""cocotb bench for fcapz_dcb, the deep capture buffer.

The probe bus carries the sample-clock cycle number, so every stored sample
says which clock it came from: the scoreboard checks that the ring holds an
unbroken run of samples, that the sample stored with the trigger is the one
ALIGN clocks before the pulse, and that nothing outside the window was
written.  The AXI side is a Python write slave that checks the protocol
rules the recorder promises (aligned bursts inside the ring, no 4 KB
crossing, WLAST on the right beat, stable payloads under backpressure) and
can stall, delay responses and answer SLVERR.

Parameters come from DCB_PARAM_* (set by sim/run_cocotb_dcb.py).
"""

from __future__ import annotations

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, First, RisingEdge, Timer
from cocotb.utils import get_sim_time

SAMPLE_W = int(os.environ.get("DCB_PARAM_SAMPLE_W", "32"))
AXI_DATA_W = int(os.environ.get("DCB_PARAM_AXI_DATA_W", "128"))
BURST_LEN = int(os.environ.get("DCB_PARAM_BURST_LEN", "16"))
MAX_OUTSTANDING = int(os.environ.get("DCB_PARAM_MAX_OUTSTANDING", "4"))
FIFO_DEPTH = int(os.environ.get("DCB_PARAM_FIFO_DEPTH", "512"))
ALIGN_DEFAULT = int(os.environ.get("DCB_PARAM_ALIGN_DEFAULT", "3"))
ALIGN_MAX = int(os.environ.get("DCB_PARAM_ALIGN_MAX", "15"))

SB = SAMPLE_W // 8
SPB = AXI_DATA_W // SAMPLE_W
# The memory model must keep up with the samples in the tests that expect no
# overflow: slow the sample clock when a beat carries few samples or only one
# burst can be in flight.
SLOW = max(1, 2 // SPB) * (2 if MAX_OUTSTANDING == 1 else 1)
BEAT_BYTES = AXI_DATA_W // 8
BURST_BYTES = BURST_LEN * BEAT_BYTES
MASK = (1 << SAMPLE_W) - 1
FILL = 0xA5

# Register map
VERSION, CTRL, STATUS, R_SAMPLE_W, GEOMETRY, R_FIFO_DEPTH = 0x00, 0x04, 0x08, 0x0C, 0x10, 0x14
BASE_LO, BASE_HI, SIZE_LO, SIZE_HI = 0x18, 0x1C, 0x20, 0x24
POSTTRIG, ALIGN, TRIG_CFG, R_AXI_ADDR_W = 0x28, 0x2C, 0x30, 0x34
TRIG_IDX_LO, TRIG_IDX_HI, END_IDX_LO, END_IDX_HI = 0x40, 0x44, 0x48, 0x4C
BERR_COUNT, BERR_FIRST, RUN_COUNT = 0x50, 0x54, 0x58

ST_BUSY, ST_ARMED, ST_TRIG, ST_DONE, ST_PEND = 1, 2, 4, 8, 16
ST_FULL, ST_OVF, ST_AXIERR, ST_ABORT, ST_CFGERR, ST_REJECT = 32, 64, 128, 256, 512, 1024
ST_RESETTING, ST_LIMIT = 2048, 4096

CMD_ARM, CMD_ABORT, CMD_TRIG = 1, 2, 4


# ---------------------------------------------------------------------------
# AXI4 write slave with protocol checks
# ---------------------------------------------------------------------------
class AxiWriteSlave:
    def __init__(self, dut, base: int, size: int):
        self.dut = dut
        self.set_ring(base, size)
        self.aw_ready_p = 1.0
        self.w_ready_p = 1.0
        self.b_delay = (0, 0)
        self.stall_aw = False
        self.b_hold = False                 # answer no write responses
        self.aw_wait_w = False              # AWREADY only once WVALID is seen
        self.err_bursts: set[int] = set()   # burst numbers that answer SLVERR
        self.bursts = 0
        self.errors: list[str] = []
        self.max_outstanding_seen = 0
        self._reset_state()

    def set_ring(self, base: int, size: int) -> None:
        self.base, self.size = base, size
        self.mem = bytearray([FILL]) * size

    def _reset_state(self) -> None:
        self.aw_q: list[tuple[int, int]] = []     # accepted (addr, beats)
        self.w_cur = None                         # [addr, beats, done]
        self.w_q: list[tuple[int, int, int]] = [] # W beats not yet matched to an AW
        self.b_q: list[list[int]] = []            # [ready_cycle, resp]
        self.held_aw = None
        self.held_w = None
        self.cycle = 0

    def fail(self, msg: str) -> None:
        self.errors.append(f"cycle {self.cycle}: {msg}")

    async def run(self) -> None:
        d = self.dut
        d.m_axi_awready.value = 0
        d.m_axi_wready.value = 0
        d.m_axi_bvalid.value = 0
        d.m_axi_bresp.value = 0
        d.m_axi_bid.value = 0
        while True:
            await RisingEdge(d.axi_clk)
            self.cycle += 1
            if int(d.axi_rst.value):
                self._reset_state()
                d.m_axi_awready.value = 0
                d.m_axi_wready.value = 0
                d.m_axi_bvalid.value = 0
                continue

            awvalid, awready = int(d.m_axi_awvalid.value), int(d.m_axi_awready.value)
            wvalid, wready = int(d.m_axi_wvalid.value), int(d.m_axi_wready.value)
            bvalid = int(d.m_axi_bvalid.value)

            # ---- AW
            if awvalid:
                aw = (int(d.m_axi_awaddr.value), int(d.m_axi_awlen.value),
                      int(d.m_axi_awsize.value), int(d.m_axi_awburst.value))
                if self.held_aw is not None and self.held_aw != aw:
                    self.fail(f"AW changed while waiting: {self.held_aw} -> {aw}")
                if awready:
                    self._accept_aw(*aw)
                    self.held_aw = None
                else:
                    self.held_aw = aw
            elif self.held_aw is not None:
                self.fail("AWVALID dropped before AWREADY")
                self.held_aw = None

            # ---- W
            if wvalid:
                w = (int(d.m_axi_wdata.value), int(d.m_axi_wstrb.value),
                     int(d.m_axi_wlast.value))
                if self.held_w is not None and self.held_w != w:
                    self.fail("W payload changed while waiting")
                if wready:
                    self.w_q.append(w)
                    self.held_w = None
                else:
                    self.held_w = w
            elif self.held_w is not None:
                self.fail("WVALID dropped before WREADY")
                self.held_w = None

            while self.w_q and (self.w_cur is not None or self.aw_q):
                self._accept_w(*self.w_q.pop(0))
            if len(self.w_q) > 4 * BURST_LEN:
                self.fail("W ran far ahead of AW")

            # ---- B
            if bvalid:          # bready is tied high in the RTL
                if not int(d.m_axi_bready.value):
                    self.fail("BREADY low")
                self.b_q.pop(0)
            if self.b_q and self.b_q[0][0] <= self.cycle and not self.b_hold:
                d.m_axi_bvalid.value = 1
                d.m_axi_bresp.value = self.b_q[0][1]
            else:
                d.m_axi_bvalid.value = 0

            outstanding = len(self.aw_q) + (1 if self.w_cur else 0) + len(self.b_q)
            self.max_outstanding_seen = max(self.max_outstanding_seen, outstanding)

            aw_ok = not self.stall_aw and random.random() < self.aw_ready_p
            if self.aw_wait_w:
                aw_ok = aw_ok and (bool(self.w_q) or (wvalid and not wready))
            d.m_axi_awready.value = int(aw_ok)
            d.m_axi_wready.value = int(random.random() < self.w_ready_p)

    def _accept_aw(self, addr: int, awlen: int, awsize: int, awburst: int) -> None:
        beats = awlen + 1
        if awsize != (BEAT_BYTES.bit_length() - 1):
            self.fail(f"AWSIZE {awsize}")
        if awburst != 1:
            self.fail(f"AWBURST {awburst}")
        if addr % BEAT_BYTES:
            self.fail(f"unaligned AWADDR {addr:#x}")
        if addr % BURST_BYTES:
            self.fail(f"burst does not start on a burst boundary: {addr:#x}")
        end = addr + beats * BEAT_BYTES
        if (addr // 4096) != ((end - 1) // 4096):
            self.fail(f"burst crosses 4 KB: {addr:#x} + {beats} beats")
        if addr < self.base or end > self.base + self.size:
            self.fail(f"burst outside the ring: {addr:#x}..{end:#x}")
        if beats > BURST_LEN:
            self.fail(f"burst of {beats} beats > BURST_LEN")
        self.aw_q.append((addr, beats))

    def _accept_w(self, data: int, strb: int, last: int) -> None:
        if self.w_cur is None:
            addr, beats = self.aw_q.pop(0)
            self.w_cur = [addr, beats, 0]
        addr, beats, done = self.w_cur
        beat_addr = addr + done * BEAT_BYTES
        off = beat_addr - self.base
        for b in range(BEAT_BYTES):
            if (strb >> b) & 1 and 0 <= off + b < self.size:
                self.mem[off + b] = (data >> (8 * b)) & 0xFF
        done += 1
        if bool(last) != (done == beats):
            self.fail(f"WLAST={last} on beat {done}/{beats}")
        if done == beats:
            resp = 2 if self.bursts in self.err_bursts else 0
            self.bursts += 1
            delay = random.randint(*self.b_delay)
            self.b_q.append([self.cycle + 1 + delay, resp])
            self.w_cur = None
        else:
            self.w_cur[2] = done

    def sample(self, k: int) -> int:
        off = (k * SB) % self.size
        return int.from_bytes(self.mem[off:off + SB], "little")


# ---------------------------------------------------------------------------
# Bench
# ---------------------------------------------------------------------------
class Bench:
    def __init__(self, dut, base: int = 0x10000, size: int = 8192,
                 periods: tuple[float, float, float] | None = None):
        self.dut = dut
        self.slave = AxiWriteSlave(dut, base, size)
        self.cycle = 0          # sample-clock cycle, = value on probe_in
        self.periods = periods
        self.trig_at: int | None = None
        self.trig_hold = False

    async def start(self) -> None:
        d = self.dut
        s, a, j = self.periods or (10.0 * SLOW, 8.0, 31.0)
        cocotb.start_soon(Clock(d.sample_clk, s, unit="ns").start())
        cocotb.start_soon(Clock(d.axi_clk, a, unit="ns").start())
        cocotb.start_soon(Clock(d.jtag_clk, j, unit="ns").start())
        d.probe_in.value = 0
        d.trigger_in.value = 0
        d.seq_bump.value = 0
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

    async def wait_ready(self, limit: int = 2000) -> int:
        for _ in range(limit):
            st = await self.rd(STATUS)
            if not st & ST_RESETTING:
                return st
        raise AssertionError("capture side never left reset")

    async def _probe(self) -> None:
        d = self.dut
        while True:
            await FallingEdge(d.sample_clk)
            self.cycle += 1
            d.probe_in.value = self.cycle & MASK
            if self.trig_hold or (self.trig_at is not None and self.trig_at == self.cycle):
                d.trigger_in.value = 1
            else:
                d.trigger_in.value = 0

    # ---- register seam
    async def wr(self, addr: int, data: int) -> None:
        d = self.dut
        await FallingEdge(d.jtag_clk)
        d.jtag_addr.value = addr
        d.jtag_wdata.value = data & 0xFFFFFFFF
        d.jtag_wr_en.value = 1
        await FallingEdge(d.jtag_clk)
        d.jtag_wr_en.value = 0

    async def rd(self, addr: int) -> int:
        d = self.dut
        await FallingEdge(d.jtag_clk)
        d.jtag_addr.value = addr
        d.jtag_rd_en.value = 1
        await FallingEdge(d.jtag_clk)
        d.jtag_rd_en.value = 0
        await FallingEdge(d.jtag_clk)
        return int(d.jtag_rdata.value)

    async def rd64(self, lo: int) -> int:
        return await self.rd(lo) | (await self.rd(lo + 4) << 32)

    async def wait_cmd(self, limit: int = 400) -> int:
        for _ in range(limit):
            st = await self.rd(STATUS)
            if not st & ST_PEND:
                return st
        raise AssertionError("command never completed")

    async def configure(self, post: int, align: int | None = None, trig_en: int = 1,
                        base: int | None = None, size: int | None = None) -> None:
        base = self.slave.base if base is None else base
        size = self.slave.size if size is None else size
        await self.wr(BASE_LO, base & 0xFFFFFFFF)
        await self.wr(BASE_HI, base >> 32)
        await self.wr(SIZE_LO, size & 0xFFFFFFFF)
        await self.wr(SIZE_HI, size >> 32)
        await self.wr(POSTTRIG, post)
        await self.wr(ALIGN, ALIGN_DEFAULT if align is None else align)
        await self.wr(TRIG_CFG, trig_en)

    async def arm(self) -> int:
        self.slave.mem[:] = bytearray([FILL]) * self.slave.size
        await self.wr(CTRL, CMD_ARM)
        st = await self.wait_cmd()
        return st

    async def trigger_after(self, cycles: int) -> int:
        """Pulse trigger_in once, *cycles* sample clocks from now; return T."""
        self.trig_at = self.cycle + cycles
        while self.cycle <= self.trig_at:
            await FallingEdge(self.dut.sample_clk)
        return self.trig_at

    async def wait_done(self, limit: int = 20000) -> int:
        for _ in range(limit):
            st = await self.rd(STATUS)
            if st & ST_DONE and not st & (ST_BUSY | ST_PEND):
                return st
        raise AssertionError(f"run never finished, STATUS={st:#x}")

    def check_slave(self) -> None:
        assert not self.slave.errors, "AXI protocol errors:\n" + "\n".join(self.slave.errors[:10])
        assert self.slave.max_outstanding_seen <= MAX_OUTSTANDING, \
            f"{self.slave.max_outstanding_seen} bursts outstanding"

    async def results(self) -> dict:
        return {
            "status": await self.rd(STATUS),
            "trig_idx": await self.rd64(TRIG_IDX_LO),
            "end_idx": await self.rd64(END_IDX_LO),
            "berr": await self.rd(BERR_COUNT),
            "berr_first": await self.rd(BERR_FIRST),
            "runs": await self.rd(RUN_COUNT),
        }

    def check_window(self, end_idx: int, trig_idx: int | None = None,
                     trig_value: int | None = None) -> list[int]:
        """Check the ring holds an unbroken run of samples ending at end_idx."""
        cap = self.slave.size // SB
        first = max(0, end_idx - cap)
        vals = [self.slave.sample(k) for k in range(first, end_idx)]
        for i in range(1, len(vals)):
            assert (vals[i] - vals[i - 1]) & MASK == 1, (
                f"break at sample {first + i}: {vals[i - 1]:#x} -> {vals[i]:#x}")
        if end_idx < cap:
            tail = self.slave.mem[end_idx * SB:]
            bad = [i for i, b in enumerate(tail) if b != FILL]
            assert not bad, f"bytes written past the last sample at +{bad[0]}"
        if trig_idx is not None and trig_value is not None and trig_idx >= first:
            got = self.slave.sample(trig_idx)
            assert got == trig_value & MASK, (
                f"trigger sample {trig_idx} holds {got:#x}, want {trig_value & MASK:#x}")
        return vals


def needs_deposits() -> None:
    """End the test as passed on GHDL, before it writes the core's registers.

    GHDL keeps a deposited signal at its value until the next event on its
    driver, so a jump of a counter (to the sample limit, or to the last SEQ)
    sticks there and breaks every later test; the Verilog run covers these
    cases, and the formal parity manifest the VHDL twin."""
    if "ghdl" in (cocotb.SIM_NAME or "").lower():
        cocotb.pass_test("Verilog only: GHDL keeps a deposited signal")


async def new_bench(dut, **kw) -> Bench:
    bench = Bench(dut, **kw)
    await bench.start()
    return bench


async def triggered_run(b: Bench, pre_cycles: int, post: int, align: int = ALIGN_DEFAULT):
    await b.configure(post=post, align=align)
    st = await b.arm()
    assert st & ST_BUSY and st & ST_ARMED, f"not armed: {st:#x}"
    t = await b.trigger_after(pre_cycles)
    st = await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_TRIG and not r["status"] & (ST_OVF | ST_AXIERR | ST_ABORT), \
        f"STATUS {r['status']:#x}"
    assert r["end_idx"] == r["trig_idx"] + post + 1, r
    b.check_window(r["end_idx"], r["trig_idx"], t - align)
    b.check_slave()
    return r


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
@cocotb.test()
async def identity(dut):
    b = await new_bench(dut)
    assert await b.rd(VERSION) & 0xFFFF == 0x4443
    assert await b.rd(R_SAMPLE_W) == SAMPLE_W
    geo = await b.rd(GEOMETRY)
    assert geo & 0xFFFF == AXI_DATA_W
    assert (geo >> 16) & 0x1FF == BURST_LEN
    assert geo >> 28 == MAX_OUTSTANDING
    assert await b.rd(R_FIFO_DEPTH) == FIFO_DEPTH
    al = await b.rd(ALIGN)
    assert al & 0xFF == ALIGN_DEFAULT and (al >> 16) & 0xFF == ALIGN_MAX
    assert await b.rd(TRIG_CFG) == 1
    st = await b.rd(STATUS)
    assert st == 0, f"idle STATUS {st:#x}"
    # Before the first ARM (the first test of the simulation) no run is
    # named: RUN_GEN, RUN_OWNER, RUN_SIZE and RUN_CFG read 0.
    for addr in (0x60, 0x84, 0x6C, 0x70, 0x78):
        assert await b.rd(addr) == 0, f"{addr:#x} before the first ARM"


@cocotb.test()
async def trigger_without_wrap(dut):
    b = await new_bench(dut)
    cap = b.slave.size // SB
    r = await triggered_run(b, pre_cycles=cap // 4, post=cap // 8 + 3)
    assert r["end_idx"] < cap
    assert not r["status"] & ST_FULL


@cocotb.test()
async def trigger_after_wraps(dut):
    """Pretrigger history laps the ring several times; the last beat is partial."""
    b = await new_bench(dut)
    cap = b.slave.size // SB
    r = await triggered_run(b, pre_cycles=3 * cap + 17, post=cap // 3 + 1)
    assert r["status"] & ST_FULL
    assert r["end_idx"] > cap


@cocotb.test()
async def alignment_settings(dut):
    """Every ALIGN value stores the sample ALIGN clocks before the pulse."""
    b = await new_bench(dut)
    for align in sorted({0, 1, ALIGN_DEFAULT, ALIGN_MAX}):
        await triggered_run(b, pre_cycles=40 + align, post=5 + align, align=align)


@cocotb.test()
async def post_zero_and_first_sample_trigger(dut):
    b = await new_bench(dut)
    await b.configure(post=0)
    # Hold the trigger high from before ARM: the first sample is the trigger.
    b.trig_hold = True
    await b.arm()
    await b.wait_done()
    b.trig_hold = False
    r = await b.results()
    assert r["trig_idx"] == 0 and r["end_idx"] == 1, r
    b.check_window(r["end_idx"])
    b.check_slave()
    # post=0 with a pulse later on: the trigger sample is the last one stored.
    await triggered_run(b, pre_cycles=77, post=0)


@cocotb.test()
async def backpressure_and_back_to_back_runs(dut):
    """Random AW/W stalls and B delays, several runs, odd clock ratios."""
    random.seed(1234)
    b = await new_bench(dut, periods=(9.0 * max(1, 8 // SPB) * SLOW, 7.0, 23.0))
    b.slave.aw_ready_p = 0.4
    b.slave.w_ready_p = 0.6
    b.slave.b_delay = (0, 12)
    cap = b.slave.size // SB
    runs = 0
    for pre, post in ((50, 10), (cap + 5, 1), (2 * cap - 1, cap // 2), (7, 300)):
        await triggered_run(b, pre_cycles=pre, post=post)
        runs += 1
        assert await b.rd(RUN_COUNT) == runs


@cocotb.test()
async def outstanding_limit(dut):
    """With every write response held back, exactly MAX_OUTSTANDING bursts go out."""
    b = await new_bench(dut)
    b.slave.b_hold = True
    beats = (MAX_OUTSTANDING + 1) * BURST_LEN
    await b.configure(post=beats * SPB - 1, trig_en=0)
    await b.arm()
    await b.wr(CTRL, CMD_TRIG)
    await b.wait_cmd()
    await ClockCycles(dut.sample_clk, beats * SPB + 50)
    await ClockCycles(dut.axi_clk, 200)
    assert b.slave.bursts == MAX_OUTSTANDING, f"{b.slave.bursts} bursts sent with no BRESP"
    assert int(dut.m_axi_awvalid.value) == 0
    st = await b.rd(STATUS)
    assert st & ST_BUSY and not st & ST_DONE, f"{st:#x}"
    b.slave.b_hold = False
    await b.wait_done()
    r = await b.results()
    assert not r["status"] & ST_OVF
    b.check_window(r["end_idx"])
    b.check_slave()


@cocotb.test()
async def slow_axi_clock(dut):
    """axi_clk slower than sample_clk but wide enough to keep up."""
    if SPB < 2:
        return
    b = await new_bench(dut, periods=(5.0 * SLOW, 9.0, 29.0))
    cap = b.slave.size // SB
    await triggered_run(b, pre_cycles=2 * cap, post=cap // 2)


@cocotb.test()
async def overflow_ends_the_run(dut):
    """The memory stops accepting bursts: the run ends with good data only."""
    b = await new_bench(dut)
    cap = b.slave.size // SB
    await b.configure(post=10 * cap)
    await b.arm()
    await ClockCycles(dut.sample_clk, 50)
    b.slave.stall_aw = True
    t = await b.trigger_after(10)
    for _ in range(FIFO_DEPTH * (AXI_DATA_W // SAMPLE_W) + 200):
        await RisingEdge(dut.sample_clk)
    b.slave.stall_aw = False
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_OVF, f"STATUS {r['status']:#x}"
    if r["status"] & ST_TRIG:
        assert r["trig_idx"] < r["end_idx"], r
    b.check_window(r["end_idx"], r["trig_idx"], t - ALIGN_DEFAULT)
    b.check_slave()
    # A clean run afterwards
    await triggered_run(b, pre_cycles=100, post=50)


@cocotb.test()
async def write_errors_are_reported(dut):
    b = await new_bench(dut)
    b.slave.err_bursts = {2, 5}
    cap = b.slave.size // SB
    await b.configure(post=cap // 2)
    await b.arm()
    await b.trigger_after(cap)
    st = await b.rd(STATUS)
    assert st & ST_BUSY and st & ST_AXIERR, f"error not shown live: {st:#x}"
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_AXIERR
    assert r["berr"] == 2 and r["berr_first"] == 2, r
    b.check_slave()
    # A sample reset forgets them...
    dut.sample_rst.value = 1
    await ClockCycles(dut.sample_clk, 3)
    dut.sample_rst.value = 0
    st = await b.wait_ready()
    assert not st & (ST_AXIERR | ST_DONE), f"{st:#x}"
    # ...and so does the next run.
    b.slave.err_bursts = set()
    b.slave.bursts = 0
    r = await triggered_run(b, pre_cycles=40, post=40)
    assert r["berr"] == 0


@cocotb.test()
async def abort_and_force_trigger(dut):
    b = await new_bench(dut)
    cap = b.slave.size // SB
    # Abort without a trigger: what was taken is flushed.
    await b.configure(post=5, trig_en=0)
    await b.arm()
    b.trig_at = b.cycle + 20          # ignored: trigger_in disabled
    await ClockCycles(dut.sample_clk, 300)
    await b.wr(CTRL, CMD_ABORT)
    await b.wait_cmd()
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_ABORT and not r["status"] & ST_TRIG, f"{r['status']:#x}"
    assert 300 <= r["end_idx"] < cap
    b.check_window(r["end_idx"])
    b.check_slave()
    # Forced trigger
    await b.configure(post=33, trig_en=0)
    await b.arm()
    await ClockCycles(dut.sample_clk, 100)
    await b.wr(CTRL, CMD_TRIG)
    await b.wait_cmd()
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_TRIG and not r["status"] & ST_ABORT
    assert r["end_idx"] == r["trig_idx"] + 34
    b.check_window(r["end_idx"])
    # Arm then abort at once: an empty or tiny run still completes.
    await b.configure(post=5)
    b.slave.mem[:] = bytearray([FILL]) * b.slave.size
    await b.wr(CTRL, CMD_ARM)
    await b.wait_cmd()
    await b.wr(CTRL, CMD_ABORT)
    await b.wait_cmd()
    await b.wait_done()
    r = await b.results()
    b.check_window(r["end_idx"])
    b.check_slave()


@cocotb.test()
async def bad_settings_are_refused(dut):
    b = await new_bench(dut)
    for base, size in ((0x10000, 6000), (0x10000, BURST_BYTES // 2), (0x10100, 8192),
                       (0x10000, 0), (1 << 40, 8192)):
        await b.configure(post=1, base=base, size=size)
        await b.wr(CTRL, CMD_ARM)
        st = await b.wait_cmd()
        assert st & ST_CFGERR and not st & ST_BUSY, f"{base:#x}/{size}: {st:#x}"
    await b.configure(post=1, align=ALIGN_MAX + 1)
    await b.wr(CTRL, CMD_ARM)
    st = await b.wait_cmd()
    assert st & ST_CFGERR
    # A good ARM clears it.
    r = await triggered_run(b, pre_cycles=30, post=30)
    assert not r["status"] & ST_CFGERR


@cocotb.test()
async def sample_reset_mid_run_keeps_the_bus_clean(dut):
    """sample_rst while bursts are in flight: they finish, nothing new starts."""
    random.seed(99)
    b = await new_bench(dut)
    b.slave.aw_ready_p = 0.5
    b.slave.w_ready_p = 0.3
    b.slave.b_delay = (5, 30)
    cap = b.slave.size // SB
    await b.configure(post=cap)
    await b.arm()
    await ClockCycles(dut.sample_clk, cap // 2)
    dut.sample_rst.value = 1
    await ClockCycles(dut.axi_clk, 400)
    dut.sample_rst.value = 0
    await b.wait_ready()
    b.check_slave()
    assert b.slave.w_cur is None and not b.slave.aw_q, "a burst was left unfinished"
    st = await b.rd(STATUS)
    assert not st & (ST_BUSY | ST_DONE), f"STATUS after reset {st:#x}"
    b.slave.aw_ready_p = b.slave.w_ready_p = 1.0
    b.slave.b_delay = (0, 0)
    await triggered_run(b, pre_cycles=200, post=100)


@cocotb.test()
async def axi_reset_recovers(dut):
    b = await new_bench(dut)
    cap = b.slave.size // SB
    await b.configure(post=cap)
    await b.arm()
    await ClockCycles(dut.sample_clk, cap // 3)
    dut.axi_rst.value = 1
    await ClockCycles(dut.axi_clk, 10)
    dut.axi_rst.value = 0
    await b.wait_ready()
    st = await b.rd(STATUS)
    assert not st & (ST_BUSY | ST_DONE), f"STATUS after reset {st:#x}"
    await triggered_run(b, pre_cycles=150, post=60)


@cocotb.test()
async def jtag_reset_does_not_disturb_a_run(dut):
    b = await new_bench(dut)
    cap = b.slave.size // SB
    post = cap // 4
    await b.configure(post=post)
    await b.arm()
    await ClockCycles(dut.sample_clk, 100)
    dut.jtag_rst.value = 1
    await ClockCycles(dut.jtag_clk, 3)
    dut.jtag_rst.value = 0
    t = await b.trigger_after(cap)
    await b.wait_done()
    r = await b.results()
    assert r["end_idx"] == r["trig_idx"] + post + 1
    b.check_window(r["end_idx"], r["trig_idx"], t - ALIGN_DEFAULT)
    b.check_slave()


@cocotb.test()
async def commands_while_pending_are_dropped(dut):
    """A slow sample clock keeps a command in flight; a second one is dropped."""
    b = await new_bench(dut, periods=(97.0, 8.0, 5.0))
    await b.configure(post=8)
    await b.wr(CTRL, CMD_ARM)
    await b.wr(CTRL, CMD_ABORT)
    st = await b.rd(STATUS)
    assert st & ST_REJECT and st & ST_PEND, f"{st:#x}"
    st = await b.wait_cmd(limit=2000)
    assert st & ST_ARMED and st & ST_REJECT, f"{st:#x}"
    t = await b.trigger_after(30)
    await b.wait_done(limit=40000)
    r = await b.results()
    b.check_window(r["end_idx"], r["trig_idx"], t - ALIGN_DEFAULT)
    b.check_slave()


@cocotb.test()
async def short_sample_reset_pulse(dut):
    """A sample_rst pulse of one clock while bursts are stalled resets it all."""
    random.seed(7)
    b = await new_bench(dut)
    cap = b.slave.size // SB
    for when in (cap // 3, 37):
        b.slave.w_ready_p = 0.2
        b.slave.b_delay = (20, 40)
        await b.configure(post=cap)
        await b.arm()
        await ClockCycles(dut.sample_clk, when)
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 1
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 0
        st = await b.wait_ready()
        assert not st & (ST_BUSY | ST_DONE), f"{st:#x}"
        b.check_slave()
        assert b.slave.w_cur is None and not b.slave.aw_q and not b.slave.w_q, \
            "a burst was left unfinished"
        b.slave.w_ready_p = 1.0
        b.slave.b_delay = (0, 0)
        await triggered_run(b, pre_cycles=90, post=70)


@cocotb.test()
async def sample_reset_during_end_handshake(dut):
    """Reset while the last write responses are held back, then a clean run."""
    b = await new_bench(dut)
    await b.configure(post=20)
    await b.arm()
    b.slave.b_hold = True
    await b.trigger_after(60)
    await ClockCycles(dut.sample_clk, 80)
    st = await b.rd(STATUS)
    assert st & ST_BUSY and not st & ST_DONE, f"{st:#x}"
    dut.sample_rst.value = 1
    await ClockCycles(dut.sample_clk, 2)
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 50)
    b.slave.b_hold = False
    st = await b.wait_ready()
    assert not st & (ST_BUSY | ST_DONE), f"{st:#x}"
    b.check_slave()
    await triggered_run(b, pre_cycles=100, post=33)


@cocotb.test()
async def slave_waits_for_wvalid(dut):
    """A legal slave that raises AWREADY only after WVALID (AXI4 A3.3.1)."""
    b = await new_bench(dut)
    b.slave.aw_wait_w = True
    cap = b.slave.size // SB
    await triggered_run(b, pre_cycles=cap + 11, post=cap // 4 + 1)


@cocotb.test()
async def minimum_ring(dut):
    """A ring of one burst, lapped many times."""
    b = await new_bench(dut, size=BURST_BYTES)
    cap = BURST_BYTES // SB
    await triggered_run(b, pre_cycles=7 * cap + 3, post=cap // 2)
    await triggered_run(b, pre_cycles=5, post=3 * cap)


@cocotb.test()
async def high_address_ring(dut):
    """A ring above 4 GB when the address bus is wider than 32 bits."""
    aw = int(os.environ.get("DCB_PARAM_AXI_ADDR_W", "32"))
    if aw <= 32:
        return
    base = (1 << (aw - 1)) + 0x40000
    b = await new_bench(dut, base=base, size=4096)
    assert await b.rd(R_AXI_ADDR_W) == aw
    await triggered_run(b, pre_cycles=2000, post=300)


@cocotb.test()
async def forced_trigger_is_the_sample_taken(dut):
    """TRIGGER makes the sample taken as it executes the trigger sample."""
    b = await new_bench(dut)
    seen = []

    async def watch():
        while True:
            await RisingEdge(dut.sample_clk)
            if int(dut.cmd_trig.value):
                seen.append(int(dut.idx.value))

    task = cocotb.start_soon(watch())
    await b.configure(post=0, trig_en=0)
    await b.arm()
    await ClockCycles(dut.sample_clk, 123)
    await b.wr(CTRL, CMD_TRIG)
    st = await b.wait_cmd()
    assert not st & ST_REJECT, f"{st:#x}"
    await b.wait_done()
    task.cancel()
    r = await b.results()
    assert seen == [r["trig_idx"]], (seen, r)
    assert r["end_idx"] == r["trig_idx"] + 1
    b.check_window(r["end_idx"])
    # TRIGGER and ABORT with nothing running are rejected.
    for cmd in (CMD_TRIG, CMD_ABORT):
        await b.wr(CTRL, cmd)
        st = await b.wait_cmd()
        assert st & ST_REJECT and st & ST_DONE, f"{st:#x}"


@cocotb.test()
async def jtag_reset_during_a_command(dut):
    """jtag_rst while a command crosses neither loses it nor the next one."""
    b = await new_bench(dut, periods=(97.0, 8.0, 5.0))
    await b.configure(post=10, trig_en=0)
    await b.wr(CTRL, CMD_ARM)
    dut.jtag_rst.value = 1
    await ClockCycles(dut.jtag_clk, 2)
    dut.jtag_rst.value = 0
    st = await b.wait_cmd(limit=2000)
    assert st & ST_ARMED, f"{st:#x}"
    await b.wr(CTRL, CMD_TRIG)
    dut.jtag_rst.value = 1
    await ClockCycles(dut.jtag_clk, 2)
    dut.jtag_rst.value = 0
    await b.wait_cmd(limit=2000)
    await b.wr(CTRL, CMD_ABORT)        # the run may already be over
    await b.wait_cmd(limit=2000)
    st = await b.wait_done(limit=40000)
    r = await b.results()
    assert r["status"] & ST_TRIG, f"{r['status']:#x}"
    b.check_window(r["end_idx"])
    b.check_slave()


@cocotb.test()
async def commands_around_a_reset_are_never_silent(dut):
    """ARM during or just after a reset either runs or is reported rejected."""
    b = await new_bench(dut, periods=(97.0, 8.0, 5.0))
    await b.configure(post=10)
    # Written while the capture side is in reset.
    dut.sample_rst.value = 1
    await ClockCycles(dut.jtag_clk, 3)
    await b.wr(CTRL, CMD_ARM)
    dut.sample_rst.value = 0
    st = await b.wait_cmd(limit=4000)
    assert st & ST_REJECT and not st & ST_BUSY, f"{st:#x}"
    # Right after the reset the ALIGN history is not full yet.
    dut.sample_rst.value = 1
    await ClockCycles(dut.sample_clk, 2)
    dut.sample_rst.value = 0
    await b.wait_ready()
    await b.configure(post=10, align=ALIGN_MAX)
    await b.wr(CTRL, CMD_ARM)
    st = await b.wait_cmd(limit=4000)
    if ALIGN_MAX > 6:
        assert st & ST_REJECT and not st & ST_BUSY, f"{st:#x}"
    elif not st & ST_REJECT:
        # A short delay line can already be full: the ARM ran.
        await b.wr(CTRL, CMD_ABORT)
        await b.wait_cmd(limit=4000)
        await b.wait_done(limit=40000)
    await ClockCycles(dut.sample_clk, ALIGN_MAX + 2)
    await triggered_run(b, pre_cycles=40, post=10, align=ALIGN_MAX)
    assert not await b.rd(STATUS) & ST_REJECT


@cocotb.test()
async def run_ends_at_the_sample_limit(dut):
    needs_deposits()
    b = await new_bench(dut)
    await b.configure(post=5, trig_en=0)
    await b.arm()
    await ClockCycles(dut.sample_clk, 40)
    await FallingEdge(dut.sample_clk)
    # A run that had taken this many samples has filled the ring long ago:
    # ring_full is set on the take that reaches capacity, not recomputed.
    dut.idx.value = (1 << 48) - 30
    dut.ring_full.value = 1
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_LIMIT and not r["status"] & ST_TRIG, f"{r['status']:#x}"
    assert r["status"] & ST_FULL, f"{r['status']:#x}"
    assert r["end_idx"] == (1 << 48) - 1, r
    b.check_slave()
    r = await triggered_run(b, pre_cycles=30, post=30)
    assert not r["status"] & ST_LIMIT


# ---------------------------------------------------------------------------
# Round-2 review regressions
# ---------------------------------------------------------------------------
async def arm_until_accepted(b: Bench, tries: int = 8) -> int:
    """ARM, retrying while the ALIGN history refills after a reset."""
    for _ in range(tries):
        b.slave.mem[:] = bytearray([FILL]) * b.slave.size
        await b.wr(CTRL, CMD_ARM)
        st = await b.wait_cmd(limit=4000)
        if not st & ST_REJECT:
            return st
    raise AssertionError(f"ARM never accepted, STATUS={st:#x}")


@cocotb.test()
async def ready_means_the_old_run_is_gone(dut):
    """After a short sample_rst, nothing of the old run reaches the next ring."""
    b = await new_bench(dut, periods=(6.0, 88.0, 8.0))
    size = b.slave.size
    ring_a, ring_b = b.slave.base, b.slave.base + 4 * size
    await b.configure(post=1 << 30, base=ring_a)
    await b.arm()
    await ClockCycles(dut.sample_clk, 60)          # FIFO holds data, AXI is slow
    await FallingEdge(dut.sample_clk)
    dut.sample_rst.value = 1
    await FallingEdge(dut.sample_clk)
    dut.sample_rst.value = 0
    await b.wait_ready(limit=4000)
    assert int(dut.core_rst_q.value) == 0 and int(dut.drain_q.value) == 0
    assert b.slave.w_cur is None and not b.slave.aw_q and not b.slave.b_q, \
        "ready before the old bursts were finished"
    b.check_slave()
    b.slave.set_ring(ring_b, size)
    await b.configure(post=1 << 30, base=ring_b, align=0)
    st = await arm_until_accepted(b)
    assert st & ST_BUSY, f"{st:#x}"
    await ClockCycles(dut.sample_clk, 20)
    await b.wr(CTRL, CMD_ABORT)
    await b.wait_done(limit=40000)
    r = await b.results()
    b.check_window(r["end_idx"])
    b.check_slave()


@cocotb.test()
async def rearm_before_results_arrive(dut):
    """A second ARM never cancels or hides the first run's results.

    The first run is timed to publish its results just after the JTAG edge
    that raises cmd_req for the second ARM, which then reaches the capture
    side once it is done.  With POSTTRIG 0 and the trigger held, that second run can
    publish before the seam's next clock, so both results arrive together.
    """
    jp = 220.0
    b = await new_bench(dut, periods=(4.0 * SLOW, 4.0, jp))
    await b.configure(post=0)

    async def toggle_time() -> float:
        await First(RisingEdge(dut.res_tog), FallingEdge(dut.res_tog))
        return get_sim_time("ns")

    # Calibrate: trigger to published results.
    await b.arm()
    b.trig_hold = True
    await RisingEdge(dut.trigger_in)
    t_set = get_sim_time("ns")
    latency = await toggle_time() - t_set
    await b.wait_done(limit=400)
    b.trig_hold = False
    await ClockCycles(dut.sample_clk, 4)

    for k in range(-6, 7):
        await b.arm()                                   # run 1, waiting
        await FallingEdge(dut.jtag_clk)
        f0 = get_sim_time("ns")
        n = 2 + int(latency // jp)
        launch = f0 + n * jp + jp / 2                   # edge that takes the write
        # cmd_req rises one JTAG clock after the write is taken and reaches
        # the capture side a few sample clocks later: aim just past that edge.
        target = launch + jp + 4.0 * SLOW - latency + k * 4.0 * SLOW

        async def trigger_at() -> None:
            await Timer(round((target - get_sim_time("ns")) * 1000), unit="ps")
            b.trig_hold = True

        cocotb.start_soon(trigger_at())
        for _ in range(n):
            await FallingEdge(dut.jtag_clk)
        dut.jtag_addr.value = CTRL
        dut.jtag_wdata.value = CMD_ARM
        dut.jtag_wr_en.value = 1
        await FallingEdge(dut.jtag_clk)
        dut.jtag_wr_en.value = 0
        st = await b.wait_cmd()
        st = await b.wait_done(limit=400)
        assert not st & (ST_BUSY | ST_ARMED), f"k {k}: {st:#x}"
        r = await b.results()
        assert r["status"] & ST_TRIG and r["end_idx"] == r["trig_idx"] + 1, (k, r)
        b.trig_hold = False
        await ClockCycles(dut.sample_clk, 4)
    b.check_slave()


@cocotb.test()
async def reset_never_erases_a_rejection(dut):
    """TRIGGER while idle is rejected, whatever a reset does meanwhile."""
    b = await new_bench(dut)
    for delay in range(14):
        await b.wr(CTRL, CMD_TRIG)
        await ClockCycles(dut.sample_clk, delay)
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 1
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 0
        st = await b.wait_cmd(limit=4000)
        assert st & ST_REJECT, f"delay {delay}: TRIGGER reported carried out, {st:#x}"
        await b.wait_ready(limit=4000)
    await triggered_run(b, pre_cycles=40, post=10)


@cocotb.test()
async def arm_written_during_reset_is_refused(dut):
    """An ARM written while STATUS.resetting never runs, however reset ends."""
    # SLOW keeps the clean run at the end within the AXI bandwidth.
    b = await new_bench(dut, periods=(6.0 * SLOW, 8.0, 110.0))
    await b.configure(post=10)
    for release in range(0, 16, 3):
        dut.sample_rst.value = 1
        while not await b.rd(STATUS) & ST_RESETTING:
            pass
        await FallingEdge(dut.jtag_clk)
        dut.jtag_addr.value = CTRL
        dut.jtag_wdata.value = CMD_ARM
        dut.jtag_wr_en.value = 1
        await ClockCycles(dut.sample_clk, release)
        dut.sample_rst.value = 0
        await FallingEdge(dut.jtag_clk)
        dut.jtag_wr_en.value = 0
        st = await b.wait_cmd(limit=4000)
        assert st & ST_REJECT and not st & ST_BUSY, f"release {release}: {st:#x}"
        await b.wait_ready(limit=4000)
    await ClockCycles(dut.sample_clk, ALIGN_MAX + 2)
    b.slave.mem[:] = bytearray([FILL]) * b.slave.size
    b.slave.w_ready_p = 1.0
    await triggered_run(b, pre_cycles=20, post=10)


@cocotb.test()
async def reset_between_jtag_edges_clears_done(dut):
    """A whole reset between two JTAG clocks still invalidates DONE."""
    b = await new_bench(dut, periods=(6.0, 8.0, 400.0))
    b.trig_hold = True
    for offset in (20, 80, 200):
        await b.configure(post=0, align=0)
        await arm_until_accepted(b)
        await b.wait_done(limit=400)
        await RisingEdge(dut.jtag_clk)
        await Timer(offset, unit="ns")
        dut.sample_rst.value = 1
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 0
        await ClockCycles(dut.jtag_clk, 3)       # past the seam's synchronizer
        st = await b.rd(STATUS)
        assert not st & ST_DONE, f"offset {offset}: stale DONE, {st:#x}"
        await b.wait_ready(limit=400)
        st = await b.rd(STATUS)
        assert not st & ST_DONE, f"offset {offset}: stale DONE after reset, {st:#x}"
    b.trig_hold = False


@cocotb.test()
async def settings_written_while_pending_are_kept(dut):
    """Settings are never dropped, and a running run ignores new ones."""
    b = await new_bench(dut)
    size = b.slave.size
    ring_b = b.slave.base + 4 * size
    await b.configure(post=20)
    await b.wr(CTRL, CMD_ABORT)                    # idle: pending, then rejected
    await b.wr(BASE_LO, ring_b & 0xFFFFFFFF)
    st = await b.wait_cmd()
    assert st & ST_REJECT, f"{st:#x}"
    b.slave.set_ring(ring_b, size)
    st = await b.arm()
    assert st & ST_BUSY, f"{st:#x}"
    await b.wr(BASE_LO, (ring_b + size) & 0xFFFFFFFF)   # for the next run only
    await b.wr(POSTTRIG, 1000)
    t = await b.trigger_after(50)
    await b.wait_done()
    r = await b.results()
    assert r["end_idx"] == r["trig_idx"] + 21, r
    b.check_window(r["end_idx"], r["trig_idx"], t - ALIGN_DEFAULT)
    b.check_slave()


@cocotb.test()
async def axi_error_does_not_leak_into_the_next_run(dut):
    # A slow sample clock: the next run's first beat comes long after its ARM.
    b = await new_bench(dut, size=2 * BURST_BYTES, periods=(2000.0, 8.0, 31.0))
    b.slave.err_bursts = {0}
    cap = b.slave.size // SB
    await b.configure(post=cap // 2)
    await b.arm()
    await b.trigger_after(cap)
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_AXIERR, r
    b.slave.err_bursts = set()
    b.slave.bursts = 0
    await b.configure(post=40)
    st = await b.arm()
    assert st & ST_BUSY and not st & ST_AXIERR, f"{st:#x}"
    st = await b.rd(STATUS)
    assert not st & ST_AXIERR, f"{st:#x}"
    t = await b.trigger_after(40)
    await b.wait_done()
    r = await b.results()
    assert not r["status"] & ST_AXIERR and r["berr"] == 0, r
    b.check_window(r["end_idx"], r["trig_idx"], t - ALIGN_DEFAULT)


@cocotb.test()
async def armed_out_marks_the_waiting_samples(dut):
    """armed_out is high on every sample that could trigger, and only then."""
    b = await new_bench(dut)
    bad: list[str] = []
    seen_trig = []

    async def watch():
        while True:
            await RisingEdge(dut.sample_clk)
            armed = int(dut.armed_out.value)
            if int(dut.trig_now.value):
                seen_trig.append(1)
                if not armed:
                    bad.append("armed_out low on the trigger sample")
            if not int(dut.running.value) and armed:
                bad.append("armed_out high while not running")
            if int(dut.running.value) and int(dut.triggered.value) and armed:
                bad.append("armed_out high after the trigger")

    w = cocotb.start_soon(watch())
    b.trig_hold = True
    await b.configure(post=0)
    await b.arm()
    await b.wait_done()
    b.trig_hold = False
    await b.configure(post=8)
    await b.arm()
    await b.trigger_after(12)
    await b.wait_done()
    w.cancel()
    assert len(seen_trig) == 2, seen_trig
    assert not bad, bad[:5]


@cocotb.test()
async def limit_on_the_last_sample_and_while_draining(dut):
    needs_deposits()
    b = await new_bench(dut)
    # A trigger on the last countable sample, POSTTRIG 0: ends at the limit.
    await b.configure(post=0, trig_en=0)
    await b.arm()
    await ClockCycles(dut.sample_clk, 10)
    b.trig_hold = True
    await FallingEdge(dut.sample_clk)
    dut.idx.value = (1 << 48) - 2
    dut.ring_full.value = 1
    dut.c_trig_en.value = 1
    await b.wait_done()
    b.trig_hold = False
    r = await b.results()
    assert r["status"] & ST_LIMIT and r["status"] & ST_TRIG, f"{r['status']:#x}"
    assert r["trig_idx"] == (1 << 48) - 2 and r["end_idx"] == (1 << 48) - 1, r
    # Limit reached while the bus is stalled: shown live, before DONE.
    b.slave.w_ready_p = 0.0
    await b.configure(post=5, trig_en=0)
    await b.arm()
    await ClockCycles(dut.sample_clk, 10)
    await FallingEdge(dut.sample_clk)
    dut.idx.value = (1 << 48) - 4
    dut.ring_full.value = 1
    await ClockCycles(dut.sample_clk, 20)
    st = await b.rd(STATUS)
    assert st & ST_LIMIT and not st & ST_DONE, f"{st:#x}"
    b.slave.w_ready_p = 1.0
    await b.wait_done()
    r = await b.results()
    assert r["status"] & ST_LIMIT and r["end_idx"] == (1 << 48) - 1, r
    b.check_slave()
    r = await triggered_run(b, pre_cycles=30, post=30)
    assert not r["status"] & ST_LIMIT



# ---------------------------------------------------------------------------
# Round-3 review regressions
# ---------------------------------------------------------------------------
async def settle(b: Bench) -> int:
    """Wait for no command, no reset and no run, then a few more clocks."""
    d = b.dut
    for _ in range(400):
        st = await b.rd(STATUS)
        if not st & (ST_PEND | ST_RESETTING | ST_BUSY):
            break
    else:
        raise AssertionError(f"never settled, STATUS={st:#x}")
    await ClockCycles(d.jtag_clk, 6)
    return await b.rd(STATUS)


async def check_settled(b: Bench, tag: str) -> None:
    d = b.dut
    st = await settle(b)
    if st & ST_DONE:
        runs = await b.rd(RUN_COUNT)
        assert runs == int(d.run_count.value), \
            f"{tag}: DONE shows run {runs}, capture side is at {int(d.run_count.value)}"
    assert not int(d.run_out.value), f"{tag}: ARM locked out, STATUS={st:#x}"


@cocotb.test()
async def arm_across_a_reset_edge(dut):
    """ARMs written around a reset edge never lose a run or lock ARM out.

    The trigger is held off, so an ARM that got through is still waiting
    once the reset and the command have settled: the seam must then be
    tracking it, and it must end with DONE and its own results.
    """
    jp = 400.0
    b = await new_bench(dut, periods=(6.0 * SLOW, 8.0, jp))
    await b.configure(post=0, align=0)
    again = [0]

    async def count_again() -> None:
        # A second reset that lands while the first one's acknowledgement is
        # still returning to zero: the sweep must reach that case.
        while True:
            await RisingEdge(dut.rst_again)
            again[0] += 1

    watcher = cocotb.start_soon(count_again())
    for second in (None, 500.0, 1100.0, 1700.0, 2300.0):
        for step in range(-16, 9):
            offset = step * jp / 8
            tag = f"second {second} offset {offset}"
            await FallingEdge(dut.jtag_clk)
            f0 = get_sim_time("ns")

            async def pulse(at: float) -> None:
                await Timer(round((at - get_sim_time("ns")) * 1000), unit="ps")
                dut.sample_rst.value = 1
                await ClockCycles(dut.sample_clk, 2)
                dut.sample_rst.value = 0

            first = f0 + 3.5 * jp + offset    # relative to the edge that takes the write
            cocotb.start_soon(pulse(first))
            if second is not None:
                cocotb.start_soon(pulse(first + second))
            for _ in range(3):
                await FallingEdge(dut.jtag_clk)
            for _ in range(2):                # two ARMs back to back
                dut.jtag_addr.value = CTRL
                dut.jtag_wdata.value = CMD_ARM
                dut.jtag_wr_en.value = 1
                await FallingEdge(dut.jtag_clk)
                dut.jtag_wr_en.value = 0
                await FallingEdge(dut.jtag_clk)
            await Timer(round((second or 0) + 3 * jp), unit="ns")
            for _ in range(400):
                st = await b.rd(STATUS)
                if not st & (ST_PEND | ST_RESETTING):
                    break
            await ClockCycles(dut.jtag_clk, 6)
            st = await b.rd(STATUS)
            if st & ST_BUSY:
                assert int(dut.run_out.value), f"{tag}: a run the seam is not tracking"
                b.trig_hold = True
                st = await b.wait_done(limit=400)
                b.trig_hold = False
            await check_settled(b, tag)
    watcher.cancel()
    assert again[0] > 0, "the sweep never reset during the acknowledgement's return"
    b.slave.mem[:] = bytearray([FILL]) * b.slave.size
    await triggered_run(b, pre_cycles=40, post=10, align=0)


@cocotb.test()
async def axi_error_gone_on_an_immediate_rearm(dut):
    """Rearming the moment a failed run is done never shows its error."""
    b = await new_bench(dut, size=2 * BURST_BYTES, periods=(20.0 * SLOW, 60.0, 6.0))
    cap = b.slave.size // SB
    for _ in range(3):
        b.slave.err_bursts = {b.slave.bursts}
        await b.configure(post=cap)
        await b.arm()
        await b.trigger_after(cap // 2)
        await b.wait_done()
        assert await b.rd(STATUS) & ST_AXIERR
        b.slave.err_bursts = set()
        await b.wr(CTRL, CMD_ARM)
        for _ in range(12):
            st = await b.rd(STATUS)
            assert not (st & ST_BUSY and st & ST_AXIERR), f"stale axi_err on a new run: {st:#x}"
        await b.wait_cmd()
        await b.wr(CTRL, CMD_ABORT)
        await b.wait_done()


@cocotb.test()
async def fifo_reset_waits_for_capture_stop(dut):
    """No reset clears the FIFO write side while the capture side still runs.

    Resets land at many phases of a running, stalled capture with a slow
    sample clock.  The FIFO write side (and the push counter with it) must
    only be reset once the capture side has stopped, and armed_out must
    drop the moment a reset starts.
    """
    sp = 40.0 * SLOW
    b = await new_bench(dut, periods=(sp, 4.0, 6.0))
    bad = []
    armed = []

    async def watch() -> None:
        while True:
            await RisingEdge(dut.s_core_rst)
            if not int(dut.s_rst_q.value):
                bad.append(get_sim_time("ns"))

    watcher = cocotb.start_soon(watch())
    cap = b.slave.size // SB
    for which in ("axi_rst", "sample_rst"):
        for k in range(12):
            b.slave.w_ready_p = 0.0
            await b.configure(post=cap)
            await b.arm()
            await ClockCycles(dut.sample_clk, 3 + k % 4)
            await FallingEdge(dut.sample_clk)
            await Timer(round(sp * 1000 * (k + 0.5) / 12), unit="ps")
            sig = getattr(dut, which)
            sig.value = 1
            await Timer(1, unit="ns")
            if int(dut.armed_out.value):
                armed.append(f"{which} k={k}")
            await ClockCycles(dut.axi_clk, 2)
            sig.value = 0
            b.slave.w_ready_p = 1.0
            st = await b.wait_ready(limit=4000)
            assert not st & (ST_BUSY | ST_DONE), f"{which} k={k}: {st:#x}"
    watcher.cancel()
    assert not bad, f"FIFO write side reset while capturing at {bad[:4]} ns"
    assert not armed, f"armed_out still high after a reset started: {armed[:4]}"
    b.slave.mem[:] = bytearray([FILL]) * b.slave.size
    await triggered_run(b, pre_cycles=40, post=10)


@cocotb.test()
async def axi_reset_between_axi_edges(dut):
    """An axi_rst pulse that spans no axi_clk edge still holds capture through it.

    Fast sample and JTAG clocks finish the reset handshake quickly; the
    capture side must stay in reset until the core reset is over, so a run
    armed as soon as STATUS shows ready completes.
    """
    ap = 240.0
    b = await new_bench(dut, periods=(4.0 * SLOW, ap, 6.0))
    bad = []

    async def watch() -> None:
        while True:
            await RisingEdge(dut.s_core_rst)
            if not int(dut.s_rst_q.value):
                bad.append(get_sim_time("ns"))

    watcher = cocotb.start_soon(watch())
    for k in range(6):
        await RisingEdge(dut.axi_clk)
        await Timer(round(ap * 1000 * (0.1 + 0.12 * k)), unit="ps")
        dut.axi_rst.value = 1
        await Timer(30, unit="ns")
        dut.axi_rst.value = 0
        await b.wait_ready(limit=4000)
        # The slow AXI clock may not keep up (overflow is then the right
        # ending); what matters is that the run armed at once lives to DONE.
        await b.configure(post=10)
        st = await b.arm()
        assert st & ST_BUSY and st & ST_ARMED, f"k={k}: not armed: {st:#x}"
        await b.trigger_after(40)
        st = await b.wait_done()
        r = await b.results()
        assert r["end_idx"] > 0 and (st & ST_OVF or r["end_idx"] == r["trig_idx"] + 11), \
            f"k={k}: STATUS {st:#x}, {r}"
    watcher.cancel()
    assert not bad, f"FIFO write side reset while capturing at {bad[:4]} ns"


# ---------------------------------------------------------------------------
# Sharing the core: SEQ, OWNER, RUN_GEN and the conditional commands
# ---------------------------------------------------------------------------
FEATURES, RUN_GEN, RUN_BASE_LO, RUN_SIZE_LO, RUN_POST, RUN_CFG = (
    0x5C, 0x60, 0x64, 0x6C, 0x74, 0x78)
SEQ, OWNER, RUN_OWNER, ARM_IF, ABORT_IF, TRIGGER_IF = (
    0x7C, 0x80, 0x84, 0x88, 0x8C, 0x90)


async def run_settings(b: Bench) -> dict:
    return {"gen": await b.rd(RUN_GEN), "owner": await b.rd(RUN_OWNER),
            "base": await b.rd64(RUN_BASE_LO), "size": await b.rd64(RUN_SIZE_LO),
            "post": await b.rd(RUN_POST), "cfg": await b.rd(RUN_CFG)}


async def arm_if(b: Bench, tries: int = 4000) -> tuple[int, int]:
    """ARM_IF at the SEQ just read, retrying while it moves or the core
    refuses; returns (STATUS, the RUN_GEN it launched)."""
    for _ in range(tries):
        b.slave.mem[:] = bytearray([FILL]) * b.slave.size
        s = await b.rd(SEQ)
        await b.wr(ARM_IF, s)
        st = await b.wait_cmd(limit=4000)
        if not st & ST_REJECT:
            gen = await b.rd(RUN_GEN)
            assert gen == (s + 1) & 0xFFFFFFFF, f"RUN_GEN {gen:#x} after ARM_IF({s:#x})"
            return st, gen
    raise AssertionError(f"ARM_IF never accepted, STATUS={st:#x}")


async def command_if(b: Bench, addr: int, gen: int) -> int:
    await b.wr(addr, gen)
    return await b.wait_cmd()


@cocotb.test()
async def seq_counts_every_event_and_never_resets(dut):
    """SEQ steps on each settings write (same value too), launched command,
    command answer, result and reset edge; not on reads, refused writes to
    read-only registers or a jtag reset."""
    b = await new_bench(dut)
    assert await b.rd(FEATURES) == 6
    before = await run_settings(b)
    s0 = await b.rd(SEQ)
    for _ in range(3):
        assert await b.rd(SEQ) == s0                      # reads change nothing
    await b.wr(POSTTRIG, 5)
    await b.wr(POSTTRIG, 5)
    await b.wr(OWNER, 0xC0FFEE)
    await b.wr(SEQ, 0)                                    # read-only: ignored
    await b.wr(RUN_GEN, 0)
    s1 = await b.rd(SEQ)
    assert s1 == s0 + 3, f"{s0:#x} -> {s1:#x}"
    assert await b.rd(OWNER) == 0xC0FFEE
    dut.jtag_rst.value = 1
    await ClockCycles(dut.jtag_clk, 3)
    dut.jtag_rst.value = 0
    assert await b.rd(SEQ) == s1
    # A refused conditional command changes nothing.
    await b.wr(ABORT_IF, 0)
    st = await b.wait_cmd()
    assert st & ST_REJECT and await b.rd(SEQ) == s1, f"{st:#x}"
    assert await run_settings(b) == before
    # ARM: its launch and its answer; the run's results: one more.
    await b.configure(post=3, trig_en=1)
    s2 = await b.rd(SEQ)
    st, gen = await arm_if(b)
    assert gen == s2 + 1
    s3 = await b.rd(SEQ)
    assert s3 == s2 + 2, f"{s2:#x} -> {s3:#x}"          # launch + answer
    await b.trigger_after(5)
    await b.wait_done()
    assert await b.rd(SEQ) == s3 + 1                      # results
    # A capture reset: entering and leaving it.
    dut.sample_rst.value = 1
    await ClockCycles(dut.sample_clk, 4)
    dut.sample_rst.value = 0
    await b.wait_ready()
    assert await b.rd(SEQ) == s3 + 3
    assert (await run_settings(b))["gen"] == gen         # the run stays named
    b.check_slave()


@cocotb.test()
async def arm_if_launches_only_the_settings_read_back(dut):
    """A settings write after the controller read SEQ refuses its ARM_IF,
    and nothing is written to memory; the same SEQ never launches twice."""
    b = await new_bench(dut)
    base, size = b.slave.base, b.slave.size
    await b.configure(post=40, align=2, trig_en=1)
    await b.wr(OWNER, 0xA11CE)
    before = await run_settings(b)
    s = await b.rd(SEQ)
    await b.wr(BASE_LO, base + 4 * size)          # another controller's write
    bursts = b.slave.bursts
    await b.wr(ARM_IF, s)
    st = await b.wait_cmd()
    assert st & ST_REJECT and not st & (ST_BUSY | ST_CFGERR), f"{st:#x}"
    for _ in range(50):
        st = await b.rd(STATUS)
    assert not st & ST_BUSY and b.slave.bursts == bursts, f"{st:#x}"
    assert await run_settings(b) == before
    await b.wr(BASE_LO, base)
    st, gen = await arm_if(b)
    assert st & ST_BUSY, f"{st:#x}"
    want = {"gen": gen, "owner": 0xA11CE, "base": base, "size": size,
            "post": 40, "cfg": 0x100 | 2}
    assert await run_settings(b) == want
    # Settings written mid-run (another controller's) reach the register
    # file only; an ARM_IF at a stale SEQ is refused.
    await b.configure(post=7, align=0, trig_en=0, base=base + 4 * size, size=size // 2)
    await b.wr(OWNER, 0xB0B)
    st = await command_if(b, ARM_IF, gen - 1)
    assert st & ST_REJECT, f"{st:#x}"
    assert await run_settings(b) == want
    trig = await b.trigger_after(5)
    await b.wait_done()
    assert await run_settings(b) == want
    r = await b.results()
    b.check_window(r["end_idx"], r["trig_idx"], trig - 2)
    assert r["end_idx"] == r["trig_idx"] + 41
    # The finished run's SEQ cannot launch again.
    await b.configure(post=40, align=2, trig_en=1)
    st = await command_if(b, ARM_IF, gen - 1)
    assert st & ST_REJECT and not st & ST_BUSY, f"{st:#x}"
    b.check_slave()


@cocotb.test()
async def conditional_commands_reach_only_their_run(dut):
    """ABORT_IF and TRIGGER_IF are refused for any other RUN_GEN, and once
    their run has ended; CTRL commands act on whatever run there is."""
    b = await new_bench(dut)
    await b.configure(post=1 << 20, trig_en=0)
    _, gen = await arm_if(b)
    for addr in (TRIGGER_IF, ABORT_IF):
        for other in (gen + 1, gen - 1, gen ^ 0x8000_0000, 0):
            st = await command_if(b, addr, other)
            assert st & ST_REJECT and st & ST_BUSY, f"{addr:#x} {other:#x}: {st:#x}"
            assert not st & ST_TRIG, f"{addr:#x}: {st:#x}"
    st = await command_if(b, TRIGGER_IF, gen)
    assert not st & ST_REJECT, f"{st:#x}"
    for _ in range(20):
        st = await b.rd(STATUS)
    assert st & ST_TRIG and st & ST_BUSY, f"{st:#x}"
    st = await command_if(b, ABORT_IF, gen)
    assert not st & ST_REJECT, f"{st:#x}"
    st = await b.wait_done()
    assert st & ST_ABORT, f"{st:#x}"
    st = await command_if(b, ABORT_IF, gen)
    assert st & ST_REJECT and st & ST_DONE, f"{st:#x}"
    # A plain ARM also gets a fresh RUN_GEN; a plain ABORT ends any run.
    await b.configure(post=1 << 20, trig_en=0)
    s = await b.rd(SEQ)
    await b.arm()
    gen2 = await b.rd(RUN_GEN)
    assert gen2 == s + 1 and gen2 > gen
    await b.wr(CTRL, CMD_ABORT)
    st = await b.wait_cmd()
    assert not st & ST_REJECT, f"{st:#x}"
    await b.wait_done()
    b.check_slave()


@cocotb.test()
async def reset_near_publish_never_shows_old_results_under_a_new_gen(dut):
    """A reset at any point around a run's end, then an ARM_IF as soon as
    one is taken: DONE never rises until the new run ends, so done results
    always belong to RUN_GEN's run.  (The memory keeps up, so the new run
    cannot end by itself.)"""
    b = await new_bench(dut, periods=(6.0 * SLOW * max(1, 2 // SPB), 8.0, 31.0))
    gens = set()
    for wait in range(0, 48, 3):
        await b.configure(post=0, align=0, trig_en=1)
        b.trig_hold = True
        _, old = await arm_if(b)
        b.trig_hold = False
        await ClockCycles(dut.sample_clk, wait)
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 1
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 0
        await b.configure(post=1 << 20, align=0, trig_en=0)
        _, new = await arm_if(b)
        assert new > old and not {old, new} & gens
        gens |= {old, new}
        for _ in range(150):
            st = await b.rd(STATUS)
            assert not st & ST_DONE, f"wait {wait}: DONE under the new run, {st:#x}"
        st = await command_if(b, ABORT_IF, new)
        assert not st & ST_REJECT, f"wait {wait}: {st:#x}"
        st = await b.wait_done(limit=8000)
        assert st & ST_ABORT and await b.rd(RUN_GEN) == new, f"wait {wait}: {st:#x}"
    b.check_slave()


@cocotb.test()
async def arm_if_never_shares_a_clock_with_another_seq_event(dut):
    """A controller reads SEQ during a capture reset and writes ARM_IF as the
    reset ends: in the clock the reset's release steps SEQ (the one SEQ
    event that can meet a launchable ARM), the ARM is refused, so no other
    event shares its RUN_GEN.  Watches the core's own signals; the sweep
    must land that clock."""
    b = await new_bench(dut)
    stats = {"on": True, "same_clock": 0, "launched": 0}

    async def watch():
        while stats["on"]:
            await RisingEdge(dut.jtag_clk)
            other = int(dut.seq_other.value)
            if int(dut.arm_launch.value):
                stats["launched"] += 1
                assert not other, "an ARM launched in the clock of another SEQ event"
            if (other and int(dut.arm_if.value) and int(dut.ready_j.value)
                    and not int(dut.rst_new_j.value)
                    and int(dut.jtag_wdata.value) == int(dut.seq.value)):
                stats["same_clock"] += 1

    cocotb.start_soon(watch())
    rng = random.Random(11)
    await b.configure(post=1 << 20, align=0, trig_en=0)
    for trial in range(400):
        if stats["same_clock"] >= 3:
            break
        await b.wait_ready()
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 1
        for _ in range(200):
            if (await b.rd(STATUS)) & ST_RESETTING:
                break
        s = await b.rd(SEQ)                      # read while resetting
        await Timer(rng.randrange(1, 31_000), unit="ps")
        dut.sample_rst.value = 0
        await ClockCycles(dut.jtag_clk, trial % 24)
        await b.wr(ARM_IF, s)
        await b.wait_cmd()
        await b.wait_ready()
        if (await b.rd(STATUS)) & ST_BUSY:
            await command_if(b, ABORT_IF, await b.rd(RUN_GEN))
            await b.wait_done(limit=8000)
    stats["on"] = False
    assert stats["same_clock"] >= 1, f"the sweep never hit the clock: {stats}"
    assert stats["launched"] == 0, f"a stale ARM_IF launched: {stats}"
    dut._log.info(f"same-clock ARM_IF refused {stats['same_clock']} times in "
                  f"{trial} trials")
    b.check_slave()


@cocotb.test()
async def no_run_gets_gen_zero(dut):
    """RUN_GEN 0 means "no run": at SEQ 0xFFFFFFFF, where an ARM would get
    it, ARM_IF and a plain ARM are refused (not as bad settings); the next
    SEQ event moves past it, and an ARM there gets RUN_GEN 1."""
    needs_deposits()
    b = await new_bench(dut)
    await b.configure(post=64, align=0, trig_en=0)
    await b.wait_ready()
    gen0 = await b.rd(RUN_GEN)
    await FallingEdge(dut.jtag_clk)
    dut.seq.value = 0xFFFF_FFFE                  # SEQ steps on events only
    await b.wr(POSTTRIG, 64)                     # a settings write: the last SEQ
    assert await b.rd(SEQ) == 0xFFFF_FFFF
    st = await command_if(b, ARM_IF, 0xFFFF_FFFF)
    assert st & ST_REJECT and not st & (ST_BUSY | ST_CFGERR), hex(st)
    await b.wr(CTRL, CMD_ARM)
    st = await b.wait_cmd()
    assert st & ST_REJECT and not st & (ST_BUSY | ST_CFGERR), hex(st)
    assert await b.rd(RUN_GEN) == gen0
    assert await b.rd(SEQ) == 0xFFFF_FFFF        # refusals are no SEQ events
    await b.wr(POSTTRIG, 64)                     # SEQ wraps to 0
    assert await b.rd(SEQ) == 0
    st = await command_if(b, ARM_IF, 0)
    assert st & ST_BUSY and not st & ST_REJECT, hex(st)
    assert await b.rd(RUN_GEN) == 1
    await command_if(b, ABORT_IF, 1)
    await b.wait_done(limit=8000)
    b.check_slave()


@cocotb.test()
async def a_refused_arm_never_shows_busy_or_done(dut):
    """An ARM_IF the capture side refuses (too few samples since a reset for
    the ALIGN delay) is still named by RUN_GEN, but STATUS never shows it
    busy or done, also after a run that ended: the host takes busy or done
    as the capture side's yes."""
    b = await new_bench(dut, periods=(1000.0, 10.0, 6.0))  # slow samples
    align_max = (await b.rd(ALIGN)) >> 16 & 0xFF
    if align_max < 8:
        # The reset handshake alone takes more samples than this history:
        # no ARM can arrive before it refills.
        dut._log.info(f"ALIGN_MAX {align_max}: no refusal to provoke here")
        return
    await b.configure(post=4, align=0, trig_en=0)
    await arm_until_accepted(b)
    await b.wr(CTRL, CMD_TRIG)
    await b.wait_done(limit=40000)
    await b.configure(post=4, align=align_max, trig_en=0)
    await FallingEdge(dut.sample_clk)
    dut.sample_rst.value = 1
    await FallingEdge(dut.sample_clk)
    dut.sample_rst.value = 0
    await b.wait_ready(limit=4000)
    s = await b.rd(SEQ)
    st = await command_if(b, ARM_IF, s)
    assert await b.rd(RUN_GEN) == (s + 1) & 0xFFFF_FFFF, "the ARM did not launch"
    assert st & ST_REJECT and not st & (ST_CFGERR | ST_BUSY | ST_DONE), hex(st)
    for _ in range(60):
        st = await b.rd(STATUS)
        assert not st & (ST_BUSY | ST_DONE), f"a refused ARM shows {st:#x}"
    st = await arm_until_accepted(b, tries=40)
    assert st & ST_BUSY, hex(st)
    await b.wr(CTRL, CMD_ABORT)
    await b.wait_done(limit=40000)
    b.check_slave()


@cocotb.test()
async def an_arm_in_flight_shows_no_earlier_flags(dut):
    """From an ARM's launch until the capture side takes it, STATUS shows
    none of the earlier run's flags (that run triggered) as the launched
    run's, with done already cleared; nor after an ARM it refused."""
    b = await new_bench(dut, periods=(1000.0, 10.0, 6.0))  # slow samples
    run_flags = ST_TRIG | ST_FULL | ST_OVF | ST_AXIERR | ST_ABORT | ST_LIMIT
    await b.configure(post=4, align=0, trig_en=0)
    await arm_until_accepted(b)
    await b.wr(CTRL, CMD_TRIG)
    await b.wait_done(limit=40000)
    assert await b.rd(STATUS) & ST_TRIG
    s = await b.rd(SEQ)
    await b.wr(ARM_IF, s)
    pending = 0
    for _ in range(4000):
        st = await b.rd(STATUS)
        if not st & ST_PEND:
            break
        pending += 1
        assert not st & (ST_DONE | run_flags), f"in flight: {st:#x}"
    assert pending, "never saw the ARM in flight"
    assert st & ST_BUSY and not st & run_flags, hex(st)
    await b.wr(CTRL, CMD_ABORT)
    await b.wait_done(limit=40000)
    assert await b.rd(STATUS) & ST_ABORT
    align_max = (await b.rd(ALIGN)) >> 16 & 0xFF
    if align_max >= 8:   # an ARM refused for its ALIGN history (see above)
        await b.configure(post=4, align=align_max, trig_en=0)
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 1
        await FallingEdge(dut.sample_clk)
        dut.sample_rst.value = 0
        await b.wait_ready(limit=4000)
        st = await command_if(b, ARM_IF, await b.rd(SEQ))
        assert st & ST_REJECT and not st & (ST_BUSY | ST_DONE | run_flags), hex(st)
    b.check_slave()


@cocotb.test()
async def cfg_err_is_the_last_arms(dut):
    """cfg_err tells about the last ARM: an ARM with good settings that is
    refused for something else (SEQ moved) clears it; one with bad
    settings refused for something else leaves it; other commands too."""
    b = await new_bench(dut)
    await b.configure(post=1, size=6000)                 # not a power of two
    await b.wr(CTRL, CMD_ARM)
    assert await b.wait_cmd() & ST_CFGERR
    s = await b.rd(SEQ)
    st = await command_if(b, ARM_IF, (s + 5) & 0xFFFF_FFFF)   # bad settings, SEQ off
    assert st & ST_REJECT and st & ST_CFGERR, hex(st)
    await b.wr(CTRL, CMD_TRIG)                           # nothing to trigger
    st = await b.wait_cmd()
    assert st & ST_REJECT and st & ST_CFGERR, hex(st)
    await b.configure(post=1)
    s = await b.rd(SEQ)
    st = await command_if(b, ARM_IF, (s + 5) & 0xFFFF_FFFF)   # good settings, SEQ off
    assert st & ST_REJECT and not st & (ST_CFGERR | ST_BUSY), hex(st)
    b.check_slave()


@cocotb.test()
async def wait_full_ignores_trigger_in_until_the_ring_is_full(dut):
    """TRIG_CFG[1]: trigger_in held from the ARM on is taken only once the
    ring has filled, and trig_ready_out rises with ring_full, not before."""
    b = await new_bench(dut)
    cap = b.slave.size // SB
    await b.configure(post=5, trig_en=3)
    assert await b.rd(TRIG_CFG) == 3
    st = await b.arm()
    assert st & ST_ARMED, f"{st:#x}"
    assert (await b.rd(RUN_CFG) >> 8) & 3 == 3
    early = []

    async def watch() -> None:
        while True:
            await RisingEdge(dut.sample_clk)
            if int(dut.trig_ready_out.value) and not int(dut.ring_full.value):
                early.append(b.cycle)

    w = cocotb.start_soon(watch())
    b.trig_hold = True
    await b.wait_done()
    b.trig_hold = False
    w.kill()
    r = await b.results()
    assert not early, f"trig_ready_out before ring_full at {early[:3]}"
    assert r["status"] & ST_TRIG and r["status"] & ST_FULL, f"{r['status']:#x}"
    assert cap - 1 <= r["trig_idx"] <= cap + 1, (r["trig_idx"], cap)
    assert r["end_idx"] == r["trig_idx"] + 6
    b.check_window(r["end_idx"])
    await b.configure(post=5, trig_en=1)
    assert await b.rd(TRIG_CFG) == 1
