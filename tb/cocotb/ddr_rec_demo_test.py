# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""cocotb test of the KV260 DDR-recorder bring-up datapath.

Top: examples/kv260_ddr_rec/ddr_rec_demo_sim.v -- a real fcapz_ela whose
trigger_out drives fcapz_ddr_rec, which writes through
fcapz_axi_interconnect into the block-RAM slave; the ring is read back
through the interconnect's second port, as the EJTAG-AXI bridge does on
the board.  The probe is a free-running 16-bit counter, so every stored
sample is checkable, and the sample stored at TRIG_IDX must be the value
the ELA triggered on (ALIGN_DEFAULT against a real ELA).
"""
from __future__ import annotations

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

# Recorder registers
R_VERSION, R_CTRL, R_STATUS, R_GEOMETRY = 0x00, 0x04, 0x08, 0x10
R_BASE_LO, R_BASE_HI, R_SIZE_LO, R_SIZE_HI = 0x18, 0x1C, 0x20, 0x24
R_POSTTRIG, R_ALIGN = 0x28, 0x2C
R_TRIG_LO, R_TRIG_HI, R_END_LO, R_END_HI, R_RUNS = 0x40, 0x44, 0x48, 0x4C, 0x58
ST_BUSY, ST_ARMED, ST_TRIG, ST_DONE, ST_PEND = 1, 2, 4, 8, 16
ST_OVF, ST_AXIERR, ST_REJECT = 64, 128, 1024

# ELA registers
E_CTRL, E_STATUS, E_PRETRIG, E_POSTTRIG = 0x04, 0x08, 0x14, 0x18
E_TRIG_MODE, E_TRIG_VALUE, E_TRIG_MASK = 0x20, 0x24, 0x28

BUF_BYTES = 4096 * 4
SAMPLE_BYTES = 2
CAPACITY = BUF_BYTES // SAMPLE_BYTES


class Bench:
    def __init__(self, dut):
        self.dut = dut

    async def _wr(self, prefix: str, addr: int, data: int) -> None:
        d = self.dut
        await FallingEdge(d.jtag_clk)
        getattr(d, f"{prefix}_addr").value = addr
        getattr(d, f"{prefix}_wdata").value = data & 0xFFFFFFFF
        getattr(d, f"{prefix}_wr_en").value = 1
        await FallingEdge(d.jtag_clk)
        getattr(d, f"{prefix}_wr_en").value = 0

    async def _rd(self, prefix: str, addr: int) -> int:
        d = self.dut
        await FallingEdge(d.jtag_clk)
        getattr(d, f"{prefix}_addr").value = addr
        getattr(d, f"{prefix}_rd_en").value = 1
        await FallingEdge(d.jtag_clk)
        getattr(d, f"{prefix}_rd_en").value = 0
        await FallingEdge(d.jtag_clk)
        await FallingEdge(d.jtag_clk)
        return int(getattr(d, f"{prefix}_rdata").value)

    async def rec_wr(self, a, v):
        await self._wr("rec", a, v)

    async def rec_rd(self, a):
        return await self._rd("rec", a)

    async def ela_wr(self, a, v):
        await self._wr("ela", a, v)

    async def rec_cmd(self, bit: int) -> int:
        await self.rec_wr(R_CTRL, bit)
        for _ in range(400):
            st = await self.rec_rd(R_STATUS)
            if not st & ST_PEND:
                return st
        raise AssertionError("recorder command never completed")

    async def wait_done(self, limit: int = 20000) -> int:
        for _ in range(limit):
            st = await self.rec_rd(R_STATUS)
            if st & ST_DONE:
                return st
        raise AssertionError(f"run never finished, STATUS={st:#x}")

    async def axi_read(self, addr: int, words: int) -> list[int]:
        """Read whole 16-beat bursts through the interconnect's s1 port."""
        d = self.dut
        out: list[int] = []
        while words > 0:
            n = min(16, words)
            await RisingEdge(d.clk)
            d.rd_araddr.value = addr
            d.rd_arlen.value = n - 1
            d.rd_arvalid.value = 1
            while True:
                await RisingEdge(d.clk)
                if int(d.rd_arready.value):
                    break
            d.rd_arvalid.value = 0
            d.rd_rready.value = 1
            got = 0
            while got < n:
                await RisingEdge(d.clk)
                if int(d.rd_rvalid.value):
                    out.append(int(d.rd_rdata.value))
                    got += 1
                    assert bool(int(d.rd_rlast.value)) == (got == n), "RLAST misplaced"
            d.rd_rready.value = 0
            addr += 4 * n
            words -= n
        return out

    async def read_ring(self) -> list[int]:
        words = await self.axi_read(0, BUF_BYTES // 4)
        samples = []
        for w in words:
            samples += [w & 0xFFFF, w >> 16]
        return samples


async def start(dut) -> Bench:
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.jtag_clk, 37, unit="ns").start())
    for s in ("ela_wr_en", "ela_rd_en", "rec_wr_en", "rec_rd_en",
              "rd_arvalid", "rd_rready"):
        getattr(dut, s).value = 0
    dut.ela_addr.value = 0
    dut.rec_addr.value = 0
    dut.ela_wdata.value = 0
    dut.rec_wdata.value = 0
    dut.rd_araddr.value = 0
    dut.rd_arlen.value = 0
    dut.rst.value = 1
    await ClockCycles(dut.clk, 20)
    dut.rst.value = 0
    await ClockCycles(dut.clk, 20)
    b = Bench(dut)
    for _ in range(200):
        if not await b.rec_rd(R_STATUS) & 0x800:
            return b
    raise AssertionError("recorder stayed in reset")


async def ela_run(b: Bench, rec_post: int, wait_samples: int):
    """Arm the recorder, then the ELA on a counter value wait_samples away."""
    d = b.dut
    await b.rec_wr(R_BASE_LO, 0)
    await b.rec_wr(R_BASE_HI, 0)
    await b.rec_wr(R_SIZE_LO, BUF_BYTES)
    await b.rec_wr(R_SIZE_HI, 0)
    await b.rec_wr(R_POSTTRIG, rec_post)
    st = await b.rec_cmd(1)
    assert st & ST_ARMED and not st & ST_REJECT, f"recorder not armed: {st:#x}"
    value = (int(d.u_core.probe_in.value) + wait_samples) & 0xFFFF
    await b.ela_wr(E_PRETRIG, 4)
    await b.ela_wr(E_POSTTRIG, 8)
    await b.ela_wr(E_TRIG_MODE, 1)
    await b.ela_wr(E_TRIG_VALUE, value)
    await b.ela_wr(E_TRIG_MASK, 0xFFFF)
    await b.ela_wr(E_CTRL, 1)
    st = await b.wait_done()
    trig = await b.rec_rd(R_TRIG_LO) | (await b.rec_rd(R_TRIG_HI) << 32)
    end = await b.rec_rd(R_END_LO) | (await b.rec_rd(R_END_HI) << 32)
    return st, value, trig, end


def check_ring(samples: list[int], trig: int, end: int, value: int) -> None:
    first = max(0, end - CAPACITY)
    got = [samples[k % CAPACITY] for k in range(first, end)]
    for i in range(1, len(got)):
        assert got[i] == (got[i - 1] + 1) & 0xFFFF, (
            f"sample {first + i}: {got[i]:#06x} after {got[i - 1]:#06x}")
    at_trig = samples[trig % CAPACITY]
    assert at_trig == value, (
        f"sample at TRIG_IDX {trig} is {at_trig:#06x}, ELA triggered on "
        f"{value:#06x} (off by {(at_trig - value) & 0xFFFF})")


@cocotb.test()
async def ela_trigger_lands_on_its_sample(dut):
    """ELA trigger_out marks the triggering sample, before and after a wrap."""
    b = await start(dut)
    ver = await b.rec_rd(R_VERSION)
    assert ver & 0xFFFF == 0x4452, f"VERSION {ver:#x}"
    geo = await b.rec_rd(R_GEOMETRY)
    assert geo == 32 | (16 << 16) | (4 << 28), f"GEOMETRY {geo:#x}"
    for post, wait in ((100, 600), (300, CAPACITY + 2500)):
        st, value, trig, end = await ela_run(b, post, wait)
        assert st & ST_TRIG and not st & (ST_OVF | ST_AXIERR), f"STATUS {st:#x}"
        assert end == trig + post + 1, f"END_IDX {end}, TRIG_IDX {trig}"
        check_ring(await b.read_ring(), trig, end, value)
        dut._log.info("post=%d: TRIG_IDX=%d END_IDX=%d value=%#06x ok",
                      post, trig, end, value)
    assert await b.rec_rd(R_RUNS) & 0xFFFF == 2
