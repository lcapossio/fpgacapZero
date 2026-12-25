# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Shared cocotb tests for the AXI ELA control and sample ports.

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
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    RisingEdge,
    SimTimeoutError,
    Timer,
    with_timeout,
)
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
ADDR_SEG_START = 0x00C8
ADDR_DATA_OFFSET = 0x00F4
ADDR_CAPTURE_GEN = 0x00F8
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
LOCK_EN = env_int("ELA_PARAM_LOCK_EN", 0)
USER1_DATA_EN = env_int("ELA_PARAM_USER1_DATA_EN", 1)
STARTUP_ARM = env_int("ELA_PARAM_STARTUP_ARM", 0)
WORDS_PER_SAMPLE = (SAMPLE_W + 31) // 32


class AxilHarness:
    """AXI4-Lite control and AXI4 sample masters for fcapz_ela_axi."""

    def __init__(self, dut) -> None:
        self.dut = dut
        self.sample = SampleAxiRead(dut)
        self.master: AxiLiteMaster | None = None
        self._counter_task = None

    async def start(self) -> None:
        # Distinct clocks so the config/arm CDC is exercised (seam=axi 10ns,
        # sample 8ns), mirroring the SV wrapper bench.
        cocotb.start_soon(Clock(self.dut.axi_clk, 10, unit="ns").start())
        # The startup build samples ten times faster than axi_clk, so that the
        # sample side can leave reset, arm and trigger within one axi_clk cycle.
        sample_ns = 1 if STARTUP_ARM else 8
        cocotb.start_soon(Clock(self.dut.sample_clk, sample_ns, unit="ns").start())
        self.dut.axi_rst.value = 1
        self.dut.sample_rst.value = 1
        self.dut.probe_in.value = 0
        self.dut.trigger_in.value = 0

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
        resp = await self.master.write(addr, int(value).to_bytes(4, "little"))
        assert int(resp.resp) == 0, f"write 0x{addr:04x} got BRESP {int(resp.resp)}"

    async def read_reg(self, addr: int) -> int:
        resp = await self.master.read(addr, 4)
        assert int(resp.resp) == 0, f"read 0x{addr:04x} got RRESP {int(resp.resp)}"
        return int.from_bytes(resp.data, "little")

    async def read_samples(self, count: int, *, base: int = ADDR_DATA_BASE) -> list[int]:
        words = count * WORDS_PER_SAMPLE
        await self.sample.request(base, words, txn_id=3)
        return await self.sample.collect(words, txn_id=3)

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
async def first_transactions_after_reset(dut):
    """Hold a read and split AW/W across the wrapper's reset synchronizer."""
    dut.axi_rst.value = 1
    dut.sample_rst.value = 1
    dut.probe_in.value = 0
    dut.trigger_in.value = 0
    cocotb.start_soon(Clock(dut.axi_clk, 10, unit="ns").start())
    cocotb.start_soon(Clock(dut.sample_clk, 8, unit="ns").start())
    h = AxilHarness(dut)
    h.master = AxiLiteMaster(
        AxiLiteBus.from_prefix(dut, "s_axi"), dut.axi_clk, dut.axi_rst,
        reset_active_level=True,
    )
    await ClockCycles(dut.axi_clk, 6)
    await FallingEdge(dut.axi_clk)
    for channel in ("ar", "aw", "w"):
        assert int(getattr(dut, f"s_axi_{channel}ready").value) == 0
    dut.axi_rst.value = 0

    # The AXI master can issue requests even while sample reset is asserted.
    h.master.write_if.w_channel.pause = True
    read = cocotb.start_soon(h.read_reg(ADDR_VERSION))
    write = cocotb.start_soon(h.write_reg(ADDR_TRIG_VALUE, 0x1234_5678))
    await ClockCycles(dut.axi_clk, 3)
    await FallingEdge(dut.axi_clk)
    assert int(dut.s_axi_arvalid.value) == 1
    assert int(dut.s_axi_awvalid.value) == 1
    assert int(dut.s_axi_arready.value) == 0
    assert int(dut.s_axi_awready.value) == 0
    dut.sample_rst.value = 0

    assert await with_timeout(read, 2, "us") & 0xFFFF == 0x4C41
    h.master.write_if.w_channel.pause = False
    await with_timeout(write, 2, "us")
    assert await h.read_reg(ADDR_TRIG_VALUE) == 0x1234_5678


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
async def capabilities_and_capture_generation(dut):
    """The last control registers below the DATA window, and the whole
    capability word: the lock only adds bit 31 to the core's bits."""
    h = await setup(dut)
    caps = 0x006B_01C3 | (USER1_DATA_EN << 20)  # bit 20: DATA_OFFSET
    assert await h.read_reg(ADDR_COMPARE_CAPS) == caps | (LOCK_EN << 31)
    before = await h.read_reg(ADDR_CAPTURE_GEN)
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await h.wait_armed()
    assert await h.read_reg(ADDR_CAPTURE_GEN) == before + 1


@cocotb.test()
async def writes_during_a_control_read(dut):
    """Two writes at every phase of a control read, with AW and W together or
    either one late. The bridge serves one access at a time, so it must hold
    off what it cannot take yet and answer everything."""
    h = await setup(dut)
    writes = h.master.write_if

    def start_writes(value):
        return [cocotb.start_soon(h.write_reg(ADDR_TRIG_VALUE, value)),
                cocotb.start_soon(h.write_reg(ADDR_TRIG_MASK, value + 0x80))]

    for late in (None, "aw", "w"):
        for gap in range(9):
            for hold in range(9) if late else (0,):
                case = f"late={late} gap={gap} hold={hold}"
                value = 0x10 + gap * 9 + hold
                writes.aw_channel.pause = late == "aw"
                writes.w_channel.pause = late == "w"
                pending = start_writes(value) if late else []
                await ClockCycles(dut.axi_clk, 3 if late else 1)
                read = cocotb.start_soon(h.read_reg(ADDR_SAMPLE_W))
                await ClockCycles(dut.axi_clk, gap)
                pending = pending or start_writes(value)
                await ClockCycles(dut.axi_clk, hold)
                writes.aw_channel.pause = writes.w_channel.pause = False
                try:
                    assert await with_timeout(read, 2, "us") == SAMPLE_W, case
                    for write in pending:
                        await with_timeout(write, 2, "us")
                except SimTimeoutError:
                    raise AssertionError(f"the bus hangs: {case}") from None
                assert await h.read_reg(ADDR_TRIG_VALUE) == value, case
                assert await h.read_reg(ADDR_TRIG_MASK) == value + 0x80, case


@cocotb.test()
async def sample_port_refuses_without_data_window(dut):
    """USER1_DATA_EN=0: captures still run, and sample reads are refused."""
    h = await setup(dut)
    await h.write_reg(ADDR_TRIG_MASK, 0)
    await h.write_reg(ADDR_TRIG_MODE, 1)
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    await h.wait_done()
    for count in (1, 4):
        await h.sample.request(ADDR_DATA_BASE, count, txn_id=5)
        assert await h.sample.collect(count, txn_id=5, resp=2) == [0] * count


@cocotb.test()
async def upper_address_bits_are_ignored(dut):
    """AXI_ADDR_W above 16: a master may present the full system address."""
    h = await setup(dut)
    for base in (0x4000_0000, 0xFFFF_0000):
        await h.write_reg(base + ADDR_TRIG_VALUE, base | 0x5A)
        assert await h.read_reg(ADDR_TRIG_VALUE) == base | 0x5A
        assert await h.read_reg(base + ADDR_TRIG_VALUE) == base | 0x5A
    await h.write_reg(0x4000_0000 + ADDR_LOCK, TOKEN_CPU)
    assert await h.read_reg(ADDR_LOCK) == TOKEN_CPU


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

    await h.write_reg(ADDR_DATA_OFFSET, 2 * WORDS_PER_SAMPLE)
    got = [(word & sample_mask) for word in await h.read_samples(capture_len - 2)]
    assert got == expected[2:]
    await h.write_reg(ADDR_DATA_OFFSET, 0xFFFF_FFFF)
    assert await h.read_reg(ADDR_DATA_OFFSET) == 0xFFFF_FFFF
    assert await h.read_samples(1) == [0] * WORDS_PER_SAMPLE
    await h.write_reg(ADDR_CTRL, CTRL_ARM)
    assert await h.read_reg(ADDR_DATA_OFFSET) == 0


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


class SampleAxiRead:
    """Read-only master with manual RREADY for backpressure and invalid bursts."""

    def __init__(self, dut):
        self.dut = dut
        dut.s_sample_axi_arvalid.value = 0
        dut.s_sample_axi_araddr.value = 0
        dut.s_sample_axi_arid.value = 0
        dut.s_sample_axi_arlen.value = 0
        dut.s_sample_axi_arsize.value = 2
        dut.s_sample_axi_arburst.value = 1
        dut.s_sample_axi_rready.value = 0

    async def request(self, addr, count, *, txn_id, size=2, burst=1):
        dut = self.dut
        await FallingEdge(dut.axi_clk)
        dut.s_sample_axi_araddr.value = addr
        dut.s_sample_axi_arid.value = txn_id
        dut.s_sample_axi_arlen.value = count - 1
        dut.s_sample_axi_arsize.value = size
        dut.s_sample_axi_arburst.value = burst
        dut.s_sample_axi_arvalid.value = 1
        for _ in range(50):
            await RisingEdge(dut.axi_clk)
            if int(dut.s_sample_axi_arready.value):
                await FallingEdge(dut.axi_clk)
                dut.s_sample_axi_arvalid.value = 0
                return
        raise AssertionError("sample AR handshake timed out")

    def response(self):
        dut = self.dut
        return (int(dut.s_sample_axi_rdata.value), int(dut.s_sample_axi_rid.value),
                int(dut.s_sample_axi_rresp.value), int(dut.s_sample_axi_rlast.value))

    async def beat(self):
        dut = self.dut
        dut.s_sample_axi_rready.value = 1
        for _ in range(50):
            await RisingEdge(dut.axi_clk)
            if int(dut.s_sample_axi_rvalid.value):
                reply = self.response()
                await FallingEdge(dut.axi_clk)
                dut.s_sample_axi_rready.value = 0
                return reply
        raise AssertionError("sample R handshake timed out")

    async def collect(self, count, *, txn_id, resp=0):
        words = []
        for beat in range(count):
            word, rid, got_resp, last = await self.beat()
            assert (rid, got_resp, last) == (txn_id, resp, int(beat == count - 1))
            words.append(word)
        return words


@cocotb.test()
async def sample_readback_during_control(dut):
    """Read live control registers while a wide capture burst is backpressured."""
    h = await setup(dut)
    dma = h.sample

    async def probe_counter():
        value = 0
        while True:
            await FallingEdge(dut.sample_clk)
            value = (value + 1) & 0xFF
            dut.probe_in.value = ((0x5A ^ value) << 32) | 0x120000 | value

    cocotb.start_soon(probe_counter())
    for addr, value in ((ADDR_PRETRIG, 2), (ADDR_POSTTRIG, 3),
                        (ADDR_TRIG_MODE, 1), (ADDR_TRIG_VALUE, 0x20),
                        (ADDR_TRIG_MASK, 0xFF), (ADDR_CTRL, CTRL_ARM)):
        await h.write_reg(addr, value)
    await h.wait_done()
    assert int(dut.irq_out.value) == 1
    expected = [word for value in range(0x1E, 0x24)
                for word in (0x120000 | value, 0x5A ^ value)]

    await dma.request(ADDR_DATA_BASE, len(expected), txn_id=9)
    await with_timeout(RisingEdge(dut.s_sample_axi_rvalid), 1, "us")
    await FallingEdge(dut.axi_clk)
    stalled = dma.response()
    assert stalled == (expected[0], 9, 0, 0)
    assert await h.read_reg(ADDR_VERSION) & 0xFFFF == 0x4C41
    assert await h.read_reg(ADDR_CAPTURE_LEN) == 6
    await h.write_reg(ADDR_TRIG_VALUE, 0xA6)
    assert await h.read_reg(ADDR_TRIG_VALUE) == 0xA6
    # The samples are on the other port: zeros here would pass for them.
    for addr in (ADDR_DATA_BASE, 0xFFF0):
        refused = await h.master.read(addr, 4)
        assert int(refused.resp) == 2 and not any(refused.data), hex(addr)
    assert int(dut.s_sample_axi_arready.value) == 0
    assert int(dut.s_sample_axi_rvalid.value) == 1
    assert dma.response() == stalled

    # Keep control reads moving through the sample response edges as well.
    async def statuses():
        for _ in range(4):
            assert await h.read_reg(ADDR_STATUS) & STATUS_DONE

    control = cocotb.start_soon(statuses())
    assert await dma.collect(len(expected), txn_id=9) == expected
    await control

    await h.write_reg(ADDR_DATA_OFFSET, 2)
    await dma.request(ADDR_DATA_BASE, len(expected) - 2, txn_id=4)
    assert await dma.collect(len(expected) - 2, txn_id=4) == expected[2:]
    await h.write_reg(ADDR_DATA_OFFSET, 0)
    ts_base = ADDR_DATA_BASE + DEPTH * WORDS_PER_SAMPLE * 4
    await dma.request(ts_base, 6, txn_id=5)
    ts = await dma.collect(6, txn_id=5)
    assert ts == list(range(ts[0], ts[0] + 6))


@cocotb.test()
async def sample_port_rejects_invalid_bursts(dut):
    h = await setup(dut)
    dma = h.sample
    for addr, count, size, burst in (
        (ADDR_STATUS, 256, 2, 1),
        (0x0102, 2, 2, 1),
        (0x0100, 2, 1, 1),
        (0x0100, 2, 2, 0),
        (0x0100, 2, 2, 2),
        (0x0FFC, 2, 2, 1),
        (0xFFFC, 2, 2, 1),
    ):
        await dma.request(addr, count, txn_id=7, size=size, burst=burst)
        assert await dma.collect(count, txn_id=7, resp=2) == [0] * count

    # Every offset in the sample aperture is independent of the control-side
    # lock tail. Its last aligned word can be read without crossing a page.
    assert await h.read_reg(0xFFF4) == 0x4C4B0001
    await dma.request(0xFFF4, 3, txn_id=3)
    assert await dma.collect(3, txn_id=3) == [0, 0, 0]


@cocotb.test()
async def sample_reset_drains_stalled_burst(dut):
    h = await setup(dut)
    dma = h.sample
    dut.probe_in.value = 0x5A
    for addr, value in ((ADDR_PRETRIG, 0), (ADDR_POSTTRIG, 2),
                        (ADDR_TRIG_MODE, 1), (ADDR_TRIG_VALUE, 0x5A),
                        (ADDR_TRIG_MASK, 0xFF), (ADDR_CTRL, CTRL_ARM)):
        await h.write_reg(addr, value)
    await h.wait_done()

    await dma.request(ADDR_DATA_BASE, 3, txn_id=1)
    await with_timeout(RisingEdge(dut.s_sample_axi_rvalid), 1, "us")
    await FallingEdge(dut.axi_clk)
    held = dma.response()
    assert held == (0x5A, 1, 0, 0)
    dut.sample_rst.value = 1
    await ClockCycles(dut.axi_clk, 4)
    assert int(dut.s_sample_axi_arready.value) == 0
    assert int(dut.s_sample_axi_rvalid.value) == 1
    assert dma.response() == held
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 4)
    assert await dma.beat() == held
    assert await dma.collect(2, txn_id=1, resp=2) == [0, 0]

    # A reset before the first response invalidates every beat.
    await dma.request(ADDR_DATA_BASE, 2, txn_id=3)
    dut.sample_rst.value = 1
    assert await dma.collect(2, txn_id=3, resp=2) == [0, 0]
    dut.sample_rst.value = 0
    await dma.request(ADDR_DATA_BASE, 1, txn_id=2)
    assert await dma.collect(1, txn_id=2) == [0]
    assert await h.read_reg(ADDR_VERSION) & 0xFFFF == 0x4C41


@cocotb.test()
async def sample_reset_pulse_during_stalled_burst(dut):
    """A reset that is over before RREADY rises still fails the rest of the burst."""
    h = await setup(dut)
    dut.probe_in.value = 0x5A
    for addr, value in ((ADDR_PRETRIG, 0), (ADDR_POSTTRIG, 5),
                        (ADDR_TRIG_MODE, 1), (ADDR_TRIG_VALUE, 0x5A),
                        (ADDR_TRIG_MASK, 0xFF), (ADDR_CTRL, CTRL_ARM)):
        await h.write_reg(addr, value)
    await h.wait_done()

    await h.sample.request(ADDR_DATA_BASE, 6, txn_id=5)
    await with_timeout(RisingEdge(dut.s_sample_axi_rvalid), 1, "us")
    await FallingEdge(dut.axi_clk)
    held = h.sample.response()
    assert held == (0x5A, 5, 0, 0)
    dut.sample_rst.value = 1
    await h.wait_sample(4)
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 30)
    assert await h.sample.beat() == held
    assert await h.sample.collect(5, txn_id=5, resp=2) == [0] * 5


@cocotb.test()
async def sample_reset_never_corrupts_a_read(dut):
    """Every beat of a burst that a short sample reset hits must be the captured
    sample or an error. The core in reset stores to RAM address 0, so move the
    reset across the beat that reads it, for several positions in the burst."""
    h = await setup(dut)
    good = failed = 0
    for step in range(8 * 24):
        shift, offset = divmod(step, 24)
        for addr, value in ((ADDR_PRETRIG, 0), (ADDR_POSTTRIG, DEPTH - 1),
                            (ADDR_TRIG_MODE, 1), (ADDR_TRIG_VALUE, 0x20),
                            (ADDR_TRIG_MASK, 0xFF)):
            await h.write_reg(addr, value)
        await h.write_reg(ADDR_CTRL, CTRL_ARM)
        await h.wait_armed()
        await h.wait_sample(2 * shift)   # moves the start of the capture
        for value in range(0x1C, 0x20 + DEPTH + 4):
            await FallingEdge(dut.sample_clk)
            dut.probe_in.value = value
        await h.wait_done()
        # A value the capture does not hold, which the reset would store.
        dut.probe_in.value = 0xC3
        await h.wait_sample(6)
        expected = await h.read_samples(DEPTH)
        assert expected == list(range(expected[0], expected[0] + DEPTH)), expected

        beats = []

        async def burst():
            await h.sample.request(ADDR_DATA_BASE, DEPTH, txn_id=1)
            for _ in range(DEPTH):
                beats.append(await h.sample.beat())

        target = -await h.read_reg(ADDR_SEG_START) % DEPTH
        await RisingEdge(dut.axi_clk)
        read = cocotb.start_soon(burst())
        while len(beats) < target:
            await RisingEdge(dut.axi_clk)
        await Timer(offset * 3000 + 500, unit="ps")
        dut.sample_rst.value = 1
        await Timer(30, unit="ns")
        dut.sample_rst.value = 0
        await with_timeout(read, 5, "us")

        lost = False
        for i, (data, txn_id, resp, last) in enumerate(beats):
            lost = lost or resp != 0
            want = (0, 1, 2) if lost else (expected[i], 1, 0)
            assert (data, txn_id, resp) == want and last == (i == DEPTH - 1), (
                f"reset {offset * 3} ns after beat {target}, beat {i}: {beats[i]}, "
                f"sample {expected[i]:#x}")
            good, failed = good + (not lost), failed + lost
        await ClockCycles(dut.axi_clk, 12)
    assert good and failed, "the reset never landed inside a burst"


@cocotb.test()
async def sample_reset_preserves_control_handshakes(dut):
    h = await setup(dut)
    master = h.master
    baseline = await h.read_reg(ADDR_TRIG_VALUE)
    write_channel = master.write_if.w_channel
    read_channel = master.read_if.r_channel
    write_channel.pause = True
    result = cocotb.start_soon(master.write(ADDR_TRIG_VALUE, b"\x78\x56\x34\x12"))
    await with_timeout(RisingEdge(dut.s_axi_awvalid), 1, "us")
    await RisingEdge(dut.axi_clk)
    assert int(dut.s_axi_awready.value)

    # Stall a resolved control read while only the write address is buffered.
    read_channel.pause = True
    read = cocotb.start_soon(master.read(ADDR_VERSION, 4))
    await with_timeout(RisingEdge(dut.s_axi_rvalid), 1, "us")
    await FallingEdge(dut.axi_clk)
    held = int(dut.s_axi_rdata.value)
    assert held & 0xFFFF == 0x4C41
    dut.sample_rst.value = 1
    await ClockCycles(dut.axi_clk, 4)
    assert int(dut.s_axi_rvalid.value) == 1
    assert int(dut.s_axi_rdata.value) == held
    assert int(dut.s_axi_rresp.value) == 0
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 4)
    read_channel.pause = False
    assert int((await with_timeout(read, 1, "us")).resp) == 0
    write_channel.pause = False
    assert int((await with_timeout(result, 1, "us")).resp) == 2
    assert await h.read_reg(ADDR_TRIG_VALUE) == baseline

    # A read whose register access has yet to complete must still respond.
    read = cocotb.start_soon(master.read(ADDR_VERSION, 4))
    await with_timeout(RisingEdge(dut.s_axi_arvalid), 1, "us")
    await RisingEdge(dut.axi_clk)
    assert int(dut.s_axi_arready.value)
    await FallingEdge(dut.axi_clk)
    dut.sample_rst.value = 1
    assert int((await with_timeout(read, 1, "us")).resp) == 2
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 4)
    await h.write_reg(ADDR_TRIG_VALUE, 0x12345678)
    assert await h.read_reg(ADDR_TRIG_VALUE) == 0x12345678


@cocotb.test()
async def sample_reset_moves_axi_only_on_clock_edges(dut):
    """sample_rst is asynchronous to axi_clk: a READY that falls between two
    edges can reach the master and the slave as different values."""
    h = await setup(dut)
    outputs = [getattr(dut, name) for name in (
        "s_axi_awready", "s_axi_wready", "s_axi_arready", "s_axi_bvalid",
        "s_axi_rvalid", "s_sample_axi_arready", "s_sample_axi_rvalid")]

    def snapshot():
        return [int(o.value) for o in outputs]

    for phase in range(1, 10):
        await h.write_reg(ADDR_TRIG_VALUE, 0x5A5A0000 | phase)
        await ClockCycles(dut.axi_clk, 6)
        await RisingEdge(dut.axi_clk)
        await Timer(phase, unit="ns")
        before = snapshot()
        assert before[0] and before[1] and before[2] and before[5]
        # Shorter than a clock period of either side.
        dut.sample_rst.value = 1
        await Timer(300, unit="ps")
        assert snapshot() == before, f"an AXI output moved {phase} ns after the edge"
        dut.sample_rst.value = 0
        for _ in range(8):
            await RisingEdge(dut.axi_clk)
            await Timer(1, unit="ns")
            settled = snapshot()
            await Timer(8, unit="ns")
            assert snapshot() == settled, "an AXI output moved between clock edges"
        # The short pulse still reset the core.
        assert await h.read_reg(ADDR_TRIG_VALUE) == 0


@cocotb.test()
async def sample_reset_during_traffic(dut):
    """Resets at every phase of live control traffic: each request gets one
    response, and no ARM from before a reset runs after it."""
    h = await setup(dut)
    for delay in range(0, 120, 3):
        async def traffic():
            arm = await h.master.write(ADDR_CTRL, CTRL_ARM.to_bytes(4, "little"))
            read = await h.master.read(ADDR_VERSION, 4)
            return int(arm.resp), int(read.resp), int.from_bytes(read.data, "little")

        task = cocotb.start_soon(traffic())
        await Timer(delay * 1000 + 100, unit="ps")
        dut.sample_rst.value = 1
        await Timer(7, unit="ns")
        dut.sample_rst.value = 0
        arm_resp, read_resp, version = await with_timeout(task, 2, "us")
        assert arm_resp in (0, 2) and read_resp in (0, 2)
        assert read_resp == 2 or version & 0xFFFF == 0x4C41
        await ClockCycles(dut.axi_clk, 12)
        armed = int(dut.armed_out.value)
        status = await h.read_reg(ADDR_STATUS)
        assert (status & 1) == armed
        # An ARM accepted once the reset was over may run; an earlier one not.
        if delay >= 60:
            assert (armed, status) == (0, 0), f"ARM survived a reset {delay} ns later"
        if armed:
            await h.write_reg(ADDR_CTRL, 2)
            await ClockCycles(dut.axi_clk, 12)


@cocotb.test()
async def sample_reset_again_during_its_release(dut):
    """sample_rst comes back while the resets release: the sample side must not
    leave reset later on, while sample_rst is still high, and arm and trigger."""
    assert STARTUP_ARM
    await setup(dut)
    starts = {"armed_out": 0, "trigger_out": 0}

    async def count(name):
        while True:
            await RisingEdge(getattr(dut, name))
            starts[name] += 1

    for name in starts:
        cocotb.start_soon(count(name))
    for low in range(1, 100):
        dut.sample_rst.value = 1
        await ClockCycles(dut.axi_clk, 10)
        await Timer(1, unit="ns")
        dut.sample_rst.value = 0
        await Timer(low, unit="ns")
        dut.sample_rst.value = 1
        # A release that had begun may still reach the sample side at first.
        await ClockCycles(dut.axi_clk, 2)
        before = dict(starts)
        await ClockCycles(dut.axi_clk, 8)
        assert starts == before, f"started in reset, sample_rst low for {low} ns"
    # The build does arm and trigger once the reset is really over.
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 12)
    assert starts == {name: n + 1 for name, n in before.items()}


@cocotb.test()
async def unaligned_control_access(dut):
    h = await setup(dut)
    await h.write_reg(ADDR_TRIG_VALUE, 0x12345678)
    reads, writes = h.master.read_if, h.master.write_if
    for offset in (1, 2, 3):
        ar = reads.ar_channel._transaction_obj()
        ar.araddr = ADDR_TRIG_VALUE + offset
        await reads.ar_channel.send(ar)
        got = await with_timeout(reads.r_channel.recv(), 1, "us")
        assert int(got.rresp) == 2
        aw = writes.aw_channel._transaction_obj()
        aw.awaddr = ADDR_TRIG_VALUE + offset
        w = writes.w_channel._transaction_obj()
        w.wdata, w.wstrb = 0xFFFFFFFF, 0xF
        await writes.aw_channel.send(aw)
        await writes.w_channel.send(w)
        got = await with_timeout(writes.b_channel.recv(), 1, "us")
        assert int(got.bresp) == 2
        assert await h.read_reg(ADDR_TRIG_VALUE) == 0x12345678


@cocotb.test()
async def control_word_writes_and_lock(dut):
    h = await setup(dut)
    await h.write_reg(ADDR_TRIG_VALUE, 0x12345678)
    for first, count in ((0, 1), (1, 1), (2, 1), (3, 1), (0, 2), (1, 2), (2, 2), (0, 3), (1, 3)):
        partial = await h.master.write(ADDR_TRIG_VALUE + first, b"\xA5" * count)
        assert int(partial.resp) == 2, f"{count} bytes from byte {first}"
        assert await h.read_reg(ADDR_TRIG_VALUE) == 0x12345678

    token = 0xA1234567
    await h.write_reg(0xFFF8, token)
    assert await h.read_reg(0xFFF8) == token
    await h.write_reg(0xFFFC, token)
    assert await h.read_reg(0xFFF8) == 0


# ---------------------------------------------------------------------------
# Dual-master contention (LOCK_EN=1 builds only)
#
# Two masters cannot be modelled by two BFMs on one AXI4-Lite slave port -- a
# slave has one port, and in silicon an interconnect is what merges the CPU and
# the JTAG host onto it. So the model here is two independent client coroutines
# sharing one AxiLiteMaster: the master serializes individual transactions, and
# the coroutines interleave at transaction boundaries. That is exactly the
# hazard: neither client owns the bus for the duration of its capture, and the
# other one can slip a write in between any two of its writes.
#
# The lock's claim is about *operations*, not accesses, so the test that matters
# is whether an interleaved second client can corrupt the first's capture. Both
# of these run: the protocol case (both clients claim) and a negative control
# (neither claims) which must show the corruption actually happens. Without the
# control, the protocol case could pass because the interleaving never bit.

ADDR_COMPARE_CAPS = 0x00E0
COMPARE_CAPS_SEAM_LOCK = 1 << 31
ADDR_LOCK_CAPS = 0xFFF4
ADDR_LOCK = 0xFFF8
ADDR_LOCK_REL = 0xFFFC
LOCK_CAPS_MAGIC = 0x4C4B0001
LOCK_FORCE_KEY = 0x464F5243

TOKEN_HOST = 0x4A544147   # "JTAG"
TOKEN_CPU = 0x43505530    # "CPU0"


async def _claim(h, token: int, attempts: int = 8):
    """Driver-side test-and-set. Returns True if we own it.

    A readback of 0 means the claim has not landed yet, not that we lost, so it
    retries; only a different non-zero token is a loss.
    """
    for _ in range(attempts):
        await h.write_reg(ADDR_LOCK, token)
        owner = await h.read_reg(ADDR_LOCK)
        if owner == token:
            return True
        if owner != 0:
            return False
    return False


@cocotb.test()
async def lock_caps_present(dut):
    """A LOCK_EN=1 build must announce itself, or drivers cannot tell it apart
    from a LOCK_EN=0 build where the LOCK register also reads 0."""
    h = await setup(dut)
    assert await h.read_reg(ADDR_COMPARE_CAPS) & COMPARE_CAPS_SEAM_LOCK
    assert await h.read_reg(ADDR_LOCK_CAPS) == LOCK_CAPS_MAGIC
    assert await h.read_reg(ADDR_LOCK) == 0, "lock should start free"


@cocotb.test()
async def lock_write_does_not_disturb_config(dut):
    """Lock writes are consumed by the shim and never reach the core."""
    h = await setup(dut)
    h.start_probe_counter()
    await h.write_reg(ADDR_TRIG_VALUE, 0x5A)
    await h.write_reg(ADDR_LOCK, TOKEN_HOST)
    await h.write_reg(ADDR_LOCK, TOKEN_CPU)      # rejected claim, still consumed
    await h.write_reg(ADDR_LOCK_CAPS, 0xDEAD)    # write to a RO lock register
    assert await h.read_reg(ADDR_TRIG_VALUE) == 0x5A
    assert await h.read_reg(ADDR_LOCK) == TOKEN_HOST
    await h.write_reg(ADDR_LOCK_REL, TOKEN_HOST)
    assert await h.read_reg(ADDR_LOCK) == 0


@cocotb.test()
async def lock_ownership_rules(dut):
    """Only the owner's whole token or the force key frees the lock, only a free
    lock can be claimed, and a reset frees it."""
    h = await setup(dut)
    token = 0x0001_0005

    async def write_gives(addr, value, owner):
        await h.write_reg(addr, value)
        got = await h.read_reg(ADDR_LOCK)
        assert got == owner, f"0x{value:08x} to 0x{addr:04x}: owner 0x{got:08x}"

    await write_gives(ADDR_LOCK, LOCK_FORCE_KEY, 0)
    await write_gives(ADDR_LOCK, token, token)
    await write_gives(ADDR_LOCK, token, token)
    # Tokens that differ in one half only, so neither half can go unchecked.
    for other in (0x0002_0005, 0x0001_0006, 0):
        await write_gives(ADDR_LOCK, other, token)
        await write_gives(ADDR_LOCK_REL, other, token)
    await write_gives(ADDR_LOCK_REL, LOCK_FORCE_KEY, 0)
    await write_gives(ADDR_LOCK, token, token)
    await write_gives(ADDR_LOCK_REL, token, 0)

    await write_gives(ADDR_LOCK, token, token)
    dut.sample_rst.value = 1
    await h.wait_sample(8)
    dut.sample_rst.value = 0
    await ClockCycles(dut.axi_clk, 20)
    assert await h.read_reg(ADDR_LOCK) == 0


@cocotb.test()
async def contending_clients_serialize(dut):
    """Two interleaved clients that both honour the protocol.

    Each runs a whole capture under one claim. The loser must detect the loss and
    touch nothing -- not configuration, not CTRL. The winner's trigger value must
    still be its own when it reads back.
    """
    h = await setup(dut)
    h.start_probe_counter()
    await h.write_reg(ADDR_TRIG_MODE, 0x1)
    await h.write_reg(ADDR_TRIG_MASK, 0xFF)
    await h.write_reg(ADDR_PRETRIG, 2)
    await h.write_reg(ADDR_POSTTRIG, 4)

    outcomes = []

    async def client(token: int, trig_value: int, label: str):
        # A losing claimant backs off and retries, which is what a real driver
        # does -- the lock is not a queue, and giving up on the first loss would
        # make the "serialize complete operations" claim untestable.
        losses = 0
        for _ in range(40):
            if await _claim(h, token):
                break
            losses += 1
            for _ in range(4):
                await h.read_reg(ADDR_STATUS)
        else:
            outcomes.append((label, "gave-up", None))
            return
        # Own the core for the whole operation.
        await h.write_reg(ADDR_TRIG_VALUE, trig_value)
        await h.write_reg(ADDR_CTRL, CTRL_RESET)
        await h.write_reg(ADDR_CTRL, CTRL_ARM)
        await h.wait_done()
        seen = await h.read_reg(ADDR_TRIG_VALUE)
        owner = await h.read_reg(ADDR_LOCK)
        outcomes.append((label, "won", (seen, owner, losses)))
        await h.write_reg(ADDR_LOCK_REL, token)

    a = cocotb.start_soon(client(TOKEN_HOST, 0x5A, "host"))
    b = cocotb.start_soon(client(TOKEN_CPU, 0xA5, "cpu"))
    await a
    await b

    won = [o for o in outcomes if o[1] == "won"]
    assert len(won) == 2, f"both clients should eventually run: {outcomes}"
    assert any(o[2][2] > 0 for o in won), (
        "neither client ever lost a claim, so the interleaving never contended"
        f" and this test is vacuous: {outcomes}"
    )
    for label, _, (seen, owner, _losses) in won:
        expected = 0x5A if label == "host" else 0xA5
        token = TOKEN_HOST if label == "host" else TOKEN_CPU
        assert seen == expected, (
            f"{label} read back trig_value=0x{seen:02x}, expected 0x{expected:02x}"
            " -- the other client wrote configuration inside our claim"
        )
        assert owner == token, f"{label} did not hold the lock through its capture"
    assert await h.read_reg(ADDR_LOCK) == 0, "lock leaked"


@cocotb.test()
async def unlocked_clients_corrupt_each_other(dut):
    """Negative control: the same interleaving with NO claims must corrupt.

    If this passes cleanly the protocol test above proves nothing, because the
    interleaving would never have bitten in the first place. It is also the
    honest statement of what the lock buys: cooperation, not enforcement -- these
    clients reach the same seam and nothing in the hardware stops them.
    """
    h = await setup(dut)
    h.start_probe_counter()
    await h.write_reg(ADDR_TRIG_MODE, 0x1)
    await h.write_reg(ADDR_TRIG_MASK, 0xFF)
    await h.write_reg(ADDR_PRETRIG, 2)
    await h.write_reg(ADDR_POSTTRIG, 4)

    observed = []

    async def client(trig_value: int, label: str):
        await h.write_reg(ADDR_TRIG_VALUE, trig_value)
        await h.write_reg(ADDR_CTRL, CTRL_RESET)
        await h.write_reg(ADDR_CTRL, CTRL_ARM)
        # No claim, so the other client is free to rewrite TRIG_VALUE here.
        for _ in range(6):
            await h.read_reg(ADDR_STATUS)
        observed.append((label, trig_value, await h.read_reg(ADDR_TRIG_VALUE)))

    a = cocotb.start_soon(client(0x5A, "host"))
    b = cocotb.start_soon(client(0xA5, "cpu"))
    await a
    await b

    corrupted = [o for o in observed if o[1] != o[2]]
    assert corrupted, (
        "unlocked clients did not interfere, so the contention test above is"
        f" vacuous: {observed}"
    )
