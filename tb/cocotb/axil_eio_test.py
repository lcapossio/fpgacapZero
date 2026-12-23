# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Shared cocotb tests for the AXI4-Lite EIO, fcapz_eio_axil.

Runs the same stimulus against the Verilog and VHDL wrappers. The bus is driven
directly rather than with cocotbext.axi: the read channel has the wrapper's own
ARLEN and RLAST, which AXI4-Lite does not. tb/fcapz_eio_axil_tb.sv compares the
Verilog wrapper with a bare fcapz_eio word for word.
"""

from __future__ import annotations

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

ADDR_VERSION = 0x0000
ADDR_IN_W = 0x0004
ADDR_OUT_W = 0x0008
ADDR_IN_BASE = 0x0010
ADDR_OUT_BASE = 0x0100
CORE_ID = 0x494F  # "IO"
OKAY, SLVERR = 0, 2

IN_W = int(os.environ["EIO_PARAM_IN_W"])
OUT_W = int(os.environ["EIO_PARAM_OUT_W"])
IN_WORDS = (IN_W + 31) // 32
OUT_WORDS = (OUT_W + 31) // 32
TIMEOUT = 50  # clocks for one handshake


def words(value: int, count: int) -> list[int]:
    return [(value >> (32 * i)) & 0xFFFF_FFFF for i in range(count)]


class Bus:
    def __init__(self, dut) -> None:
        self.dut = dut

    async def start(self) -> None:
        dut = self.dut
        for name in ("awaddr", "awvalid", "wdata", "wstrb", "wvalid", "bready",
                     "araddr", "arlen", "arvalid", "rready"):
            getattr(dut, f"s_axi_{name}").value = 0
        dut.probe_in.value = 0
        dut.axi_rst.value = 1
        cocotb.start_soon(Clock(dut.axi_clk, 10, unit="ns").start())
        await self.reset()

    async def reset(self) -> None:
        self.dut.axi_rst.value = 1
        await ClockCycles(self.dut.axi_clk, 4)
        self.dut.axi_rst.value = 0
        await ClockCycles(self.dut.axi_clk, 4)

    async def _handshake(self, channel: str) -> None:
        """Hold the channel's VALID until the edge that sees READY."""
        valid = getattr(self.dut, f"s_axi_{channel}valid")
        ready = getattr(self.dut, f"s_axi_{channel}ready")
        valid.value = 1
        for _ in range(TIMEOUT):
            await RisingEdge(self.dut.axi_clk)
            if int(ready.value):
                valid.value = 0
                return
        raise AssertionError(f"{channel.upper()}READY never came")

    async def write(self, addr: int, data: int, strb: int = 0xF) -> int:
        dut = self.dut
        dut.s_axi_awaddr.value = addr
        dut.s_axi_wdata.value = data
        dut.s_axi_wstrb.value = strb
        data_phase = cocotb.start_soon(self._handshake("w"))
        await self._handshake("aw")
        await data_phase
        dut.s_axi_bready.value = 1
        for _ in range(TIMEOUT):
            await RisingEdge(dut.axi_clk)
            if int(dut.s_axi_bvalid.value):
                dut.s_axi_bready.value = 0
                return int(dut.s_axi_bresp.value)
        raise AssertionError("BVALID never came")

    async def burst(self, addr: int, beats: int, stall: int = 0) -> list[tuple[int, int, int]]:
        """(data, resp, last) of each beat, with RREADY low for *stall* clocks
        before each one."""
        dut = self.dut
        dut.s_axi_araddr.value = addr
        dut.s_axi_arlen.value = beats - 1
        await self._handshake("ar")
        out = []
        for _ in range(beats):
            if stall:
                await ClockCycles(dut.axi_clk, stall)
            dut.s_axi_rready.value = 1
            for _ in range(TIMEOUT):
                await RisingEdge(dut.axi_clk)
                if int(dut.s_axi_rvalid.value):
                    break
            else:
                raise AssertionError(f"RVALID never came for beat {len(out)}")
            out.append((int(dut.s_axi_rdata.value), int(dut.s_axi_rresp.value),
                        int(dut.s_axi_rlast.value)))
            dut.s_axi_rready.value = 0
        return out

    async def read(self, addr: int) -> int:
        ((data, resp, last),) = await self.burst(addr, 1)
        assert (resp, last) == (OKAY, 1), f"read 0x{addr:04x}: resp {resp}, last {last}"
        return data

    async def out_words(self) -> list[int]:
        return [await self.read(ADDR_OUT_BASE + 4 * i) for i in range(OUT_WORDS)]


async def setup(dut) -> Bus:
    bus = Bus(dut)
    await bus.start()
    return bus


@cocotb.test()
async def eio_identity(dut):
    bus = await setup(dut)
    assert await bus.read(ADDR_VERSION) & 0xFFFF == CORE_ID
    assert await bus.read(ADDR_IN_W) == IN_W
    assert await bus.read(ADDR_OUT_W) == OUT_W


@cocotb.test()
async def eio_outputs_reach_the_probes(dut):
    bus = await setup(dut)
    mask = (1 << OUT_W) - 1
    assert int(dut.probe_out.value) == 0
    for value in (mask, 0x1_A5C3_0F96 & mask, 0x0_5A3C_F069 & mask):
        for i, word in enumerate(words(value, OUT_WORDS)):
            assert await bus.write(ADDR_OUT_BASE + 4 * i, word) == OKAY
        assert await bus.out_words() == words(value, OUT_WORDS)
        assert int(dut.probe_out.value) == value


@cocotb.test()
async def eio_partial_and_unaligned_accesses_are_refused(dut):
    bus = await setup(dut)
    assert await bus.write(ADDR_OUT_BASE, 0x1234_5678) == OKAY
    for addr, strb in ((ADDR_OUT_BASE, 0x3), (ADDR_OUT_BASE, 0x0), (ADDR_OUT_BASE + 2, 0xF)):
        assert await bus.write(addr, 0xFFFF_FFFF, strb) == SLVERR
    ((_, resp, last),) = await bus.burst(ADDR_OUT_BASE + 1, 1)
    assert (resp, last) == (SLVERR, 1)
    assert (await bus.out_words())[0] == 0x1234_5678
    assert int(dut.probe_out.value) == 0x1234_5678


@cocotb.test()
async def eio_inputs_read_singly_and_as_a_burst(dut):
    bus = await setup(dut)
    for value in (0x1_DEAD_BEEF_1234_5678, 0x0_2152_4110_EDCB_A987):
        value &= (1 << IN_W) - 1
        dut.probe_in.value = value
        await ClockCycles(dut.axi_clk, 4)  # the core's synchronizer
        expected = words(value, IN_WORDS)
        assert [await bus.read(ADDR_IN_BASE + 4 * i) for i in range(IN_WORDS)] == expected
        for stall in (0, 3):
            beats = await bus.burst(ADDR_IN_BASE, IN_WORDS, stall)
            assert beats == [
                (word, OKAY, int(i == IN_WORDS - 1)) for i, word in enumerate(expected)
            ]


@cocotb.test()
async def eio_reset_clears_the_outputs(dut):
    bus = await setup(dut)
    for i in range(OUT_WORDS):
        assert await bus.write(ADDR_OUT_BASE + 4 * i, 0xFFFF_FFFF) == OKAY
    assert int(dut.probe_out.value) == (1 << OUT_W) - 1
    await bus.reset()
    assert int(dut.probe_out.value) == 0
    assert await bus.out_words() == [0] * OUT_WORDS
    assert await bus.write(ADDR_OUT_BASE, 1) == OKAY
    assert int(dut.probe_out.value) == 1
