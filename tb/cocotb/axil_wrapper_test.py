# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Shared cocotb tests for fcapz_ela_axil (ELA behind AXI4-Lite).

Runs the same stimulus against the Verilog and VHDL wrappers to confirm
functional parity of the AXI->seam bridge, the level done/irq output, and the
coherent reset. Drives the AXI4-Lite slave with cocotbext.axi's AxiLiteMaster
(already a project dependency, see core_test.py) and the capture side directly.

Register map is byte-address 1:1 with the core (see docs/specs/axi_slave_attach.md).
"""

from __future__ import annotations

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge
from cocotbext.axi import AxiLiteBus, AxiLiteMaster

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
ADDR_DATA_BASE = 0x0100   # USER1 sample data window (byte address, 1:1)

# STATUS bit fields
STATUS_ARMED = 0x1
STATUS_TRIGGERED = 0x2
STATUS_DONE = 0x4

# CTRL command bits
CTRL_ARM = 0x1
CTRL_RESET = 0x2


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)), 0)


SAMPLE_W = env_int("ELA_PARAM_SAMPLE_W", 8)
DEPTH = env_int("ELA_PARAM_DEPTH", 16)
WORDS_PER_SAMPLE = (SAMPLE_W + 31) // 32


class AxilHarness:
    """AXI4-Lite master + capture-side driver for fcapz_ela_axil."""

    def __init__(self, dut) -> None:
        self.dut = dut
        self.master: AxiLiteMaster | None = None
        self._counter_task = None

    async def start(self) -> None:
        # Distinct clocks so the config/arm CDC is exercised (seam=axi 10ns,
        # sample 8ns), mirroring the SV wrapper bench.
        cocotb.start_soon(Clock(self.dut.axi_clk, 10, unit="ns").start())
        cocotb.start_soon(Clock(self.dut.sample_clk, 8, unit="ns").start())
        self.dut.axi_rst.value = 1
        self.dut.sample_rst.value = 1
        self.dut.probe_in.value = 0
        self.dut.trigger_in.value = 0
        self.dut.s_axi_arlen.value = 0  # AXI-Lite BFM issues single-beat reads.

        self.master = AxiLiteMaster(
            AxiLiteBus.from_prefix(self.dut, "s_axi"),
            self.dut.axi_clk,
            self.dut.axi_rst,
            reset_active_level=True,
        )
        await ClockCycles(self.dut.axi_clk, 6)
        self.dut.axi_rst.value = 0
        self.dut.sample_rst.value = 0
        await ClockCycles(self.dut.axi_clk, 4)

    async def write_reg(self, addr: int, value: int) -> None:
        await self.master.write(addr, int(value).to_bytes(4, "little"))

    async def read_reg(self, addr: int) -> int:
        resp = await self.master.read(addr, 4)
        return int.from_bytes(resp.data, "little")

    async def read_samples(self, count: int, *, base: int = ADDR_DATA_BASE) -> list[int]:
        words = count * WORDS_PER_SAMPLE
        return [await self.read_reg(base + i * 4) for i in range(words)]

    async def wait_sample(self, cycles: int) -> None:
        for _ in range(cycles):
            await RisingEdge(self.dut.sample_clk)

    async def pulse_axi_reset(self, cycles: int) -> None:
        await RisingEdge(self.dut.axi_clk)
        self.dut.axi_rst.value = 1
        await ClockCycles(self.dut.axi_clk, cycles)
        self.dut.axi_rst.value = 0
        await ClockCycles(self.dut.axi_clk, 2)

    async def wait_armed(self, timeout: int = 80) -> None:
        for _ in range(timeout):
            await self.wait_sample(1)
            if int(self.dut.armed_out.value):
                return
        raise AssertionError("arm did not reach the sample domain")

    async def wait_done(self, timeout: int = 400) -> int:
        status = 0
        for _ in range(timeout):
            await self.wait_sample(2)
            status = await self.read_reg(ADDR_STATUS)
            if status & STATUS_DONE:
                return status
        raise AssertionError(f"capture did not complete, last status=0x{status:08x}")

    def start_probe_counter(self, start: int = 0) -> None:
        async def _run() -> None:
            value = start & 0xFF
            self.dut.probe_in.value = value
            while True:
                await RisingEdge(self.dut.sample_clk)
                value = (value + 1) & 0xFF
                self.dut.probe_in.value = value

        self._counter_task = cocotb.start_soon(_run())


async def setup(dut) -> AxilHarness:
    h = AxilHarness(dut)
    await h.start()
    return h


@cocotb.test()
async def identity_registers(dut):
    """Read-only identity/parameter registers over AXI."""
    h = await setup(dut)
    version = await h.read_reg(ADDR_VERSION)
    assert version & 0xFFFF == 0x4C41, f"version=0x{version:08x}"
    assert await h.read_reg(ADDR_SAMPLE_W) == SAMPLE_W
    assert await h.read_reg(ADDR_DEPTH) == DEPTH


@cocotb.test()
async def register_roundtrip(dut):
    """Writable registers round-trip through the AXI->seam bridge (1:1 map)."""
    h = await setup(dut)
    for addr, val in (
        (ADDR_PRETRIG, 0x0000_0005),
        (ADDR_POSTTRIG, 0x0000_0007),
        (ADDR_TRIG_VALUE, 0xDEAD_BEEF),
        (ADDR_TRIG_MASK, 0x0000_00FF),
    ):
        await h.write_reg(addr, val)
        got = await h.read_reg(addr)
        assert got == val, f"addr 0x{addr:04x}: got 0x{got:08x} expected 0x{val:08x}"


@cocotb.test()
async def irq_idle_low(dut):
    """irq_out is low before any capture completes."""
    h = await setup(dut)
    assert int(dut.irq_out.value) == 0
    status = await h.read_reg(ADDR_STATUS)
    assert status & STATUS_DONE == 0


@cocotb.test()
async def arm_reaches_capture(dut):
    """Arming over AXI asserts armed_out and the STATUS armed bit."""
    h = await setup(dut)
    await h.write_reg(ADDR_PRETRIG, 2)
    await h.write_reg(ADDR_POSTTRIG, 2)
    await h.write_reg(ADDR_TRIG_MODE, 1)
    await h.write_reg(ADDR_TRIG_VALUE, 0x5A)
    await h.write_reg(ADDR_TRIG_MASK, 0xFF)
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await h.wait_armed()
    status = await h.read_reg(ADDR_STATUS)
    assert status & STATUS_ARMED, f"status=0x{status:08x}"


@cocotb.test()
async def value_capture_sets_irq(dut):
    """Full capture over AXI: done/irq_out asserts, then clears on re-arm."""
    h = await setup(dut)
    await h.write_reg(ADDR_PRETRIG, 2)
    await h.write_reg(ADDR_POSTTRIG, 3)
    await h.write_reg(ADDR_TRIG_MODE, 1)          # value trigger
    await h.write_reg(ADDR_TRIG_VALUE, 0x20)
    await h.write_reg(ADDR_TRIG_MASK, 0xFF)
    h.start_probe_counter()
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await h.wait_armed()

    status = await h.wait_done()
    assert status & STATUS_DONE
    # done_out is a level IRQ in the axi_clk domain -> mirrors STATUS done.
    await ClockCycles(dut.axi_clk, 2)
    assert int(dut.irq_out.value) == 1, "irq_out did not assert on capture complete"

    # Re-arm clears the completion / irq (defined clear semantics).
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await ClockCycles(dut.axi_clk, 4)
    assert int(dut.irq_out.value) == 0, "irq_out did not clear on re-arm"


@cocotb.test()
async def sample_readback_over_axi(dut):
    """Capture a counter, then read the samples back over the AXI data window.

    Exercises the extra read-latency path: the USER1 data window (addr >=
    ADDR_DATA_BASE) presents reg_rdata two cycles after reg_rd_en, one later than
    a control register, so this confirms the bridge captures the correct word.
    """
    h = await setup(dut)
    pre, post, value = 2, 3, 0x20
    sample_mask = (1 << min(SAMPLE_W, 32)) - 1
    await h.write_reg(ADDR_PRETRIG, pre)
    await h.write_reg(ADDR_POSTTRIG, post)
    await h.write_reg(ADDR_TRIG_MODE, 1)          # value trigger
    await h.write_reg(ADDR_TRIG_VALUE, value)
    await h.write_reg(ADDR_TRIG_MASK, sample_mask)
    h.start_probe_counter()
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await h.wait_armed()

    assert await h.wait_done() & STATUS_DONE
    capture_len = pre + post + 1
    assert await h.read_reg(ADDR_CAPTURE_LEN) == capture_len

    expected = [((value - pre + i) & sample_mask) for i in range(capture_len)]
    got = [(word & sample_mask) for word in await h.read_samples(capture_len)]
    assert got == expected, f"data window over AXI: got {got} expected {expected}"


@cocotb.test()
async def coherent_reset_no_phantom(dut):
    """Pulsing axi_rst alone resets the whole core and makes no phantom arm."""
    h = await setup(dut)
    # Arm, then reset via axi_rst only: armed must clear, nothing spurious.
    await h.write_reg(ADDR_PRETRIG, 2)
    await h.write_reg(ADDR_POSTTRIG, 2)
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await h.wait_armed()

    await h.pulse_axi_reset(4)
    await h.wait_sample(20)
    assert int(dut.armed_out.value) == 0, "armed_out not cleared by reset"
    assert int(dut.irq_out.value) == 0

    # From idle, a lone axi_rst pulse must not manufacture a phantom arm/irq.
    await h.pulse_axi_reset(3)
    await h.wait_sample(30)
    assert int(dut.armed_out.value) == 0, "phantom arm after lone axi_rst"
    assert int(dut.irq_out.value) == 0, "phantom irq after lone axi_rst"
