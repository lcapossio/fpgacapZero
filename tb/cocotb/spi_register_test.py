# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Shared SPI register protocol checks for Verilog and VHDL."""

import cocotb
from cocotb.triggers import Timer


READ_VALUE = 0xA569_C73D


def check_cleared(dut):
    for name in ("spi_miso", "spi_miso_oe", "reg_rd_en", "reg_wr_en",
                 "reg_addr", "reg_wdata"):
        value = getattr(dut, name).value
        assert value.is_resolvable and int(value) == 0, f"{name} expected zero, got {value}"


async def frame(dut, payload, *, read=False, write=False, selected=True,
                length=None, stop_high=False):
    bits = [byte >> bit & 1 for byte in payload for bit in range(7, -1, -1)]
    if length is not None:
        bits = bits[:length]
    address = int.from_bytes(payload[1:3], "big")

    dut.spi_cs_n.value = int(not selected)
    dut.reg_rdata.value = READ_VALUE ^ 0xFFFF_FFFF
    for index, bit in enumerate(bits):
        dut.spi_mosi.value = bit
        if read and index == 25:
            await Timer(37, unit="ns")  # Pause after the read strobe.
        if read and index == 31:
            dut.reg_rdata.value = READ_VALUE
        elif read and index == 32:
            dut.reg_rdata.value = 0  # The reply must use the captured word.
        await Timer(5, unit="ns")

        read_strobe = read and index == 24
        write_strobe = write and index == 56
        responding = read and 32 <= index < 64
        assert int(dut.reg_clk.value) == 0
        assert int(dut.reg_rd_en.value) == read_strobe
        assert int(dut.reg_wr_en.value) == write_strobe
        if read_strobe or write_strobe:
            assert int(dut.reg_addr.value) == address
        if write_strobe:
            assert int(dut.reg_wdata.value) == int.from_bytes(payload[3:7], "big")

        assert int(dut.spi_miso_oe.value) == responding
        miso = int(dut.spi_miso.value)
        if responding:
            assert miso == (READ_VALUE >> (63 - index)) & 1

        dut.spi_sck.value = 1
        await Timer(5, unit="ns")
        assert int(dut.reg_clk.value) == 1
        assert int(dut.spi_miso_oe.value) == responding
        assert int(dut.spi_miso.value) == miso
        if not (stop_high and index == len(bits) - 1):
            dut.spi_sck.value = 0
            await Timer(1, unit="ns")

    dut.spi_cs_n.value = 1
    await Timer(2, unit="ns")
    check_cleared(dut)
    assert int(dut.reg_clk.value) == stop_high
    dut.spi_sck.value = 0
    await Timer(5, unit="ns")


async def exercise_spi(dut, read_opcode, write_opcode):
    dut.spi_sck.value = 0
    dut.spi_cs_n.value = 0
    dut.spi_mosi.value = 0
    dut.reg_rdata.value = 0
    await Timer(5, unit="ns")
    check_cleared(dut)  # Check power-up before any CS reset or rising SCK edge.
    dut.spi_cs_n.value = 1
    await Timer(5, unit="ns")

    read_request = bytes([read_opcode, 0xFE, 0xDC, 0xE7, 0x55, 0xAA, 0, 0])
    write_request = bytes([write_opcode, 0x81, 0x23, 0x94, 0xE1, 0x5A, 0xB7, 0x80])
    extra_clocks = bytes([read_opcode, write_opcode]) * 12
    unknown_opcode = next(value for value in range(256) if value not in (read_opcode, write_opcode))

    await frame(dut, write_request, selected=False)
    await frame(dut, read_request, read=True, length=24)
    await frame(dut, read_request, read=True, length=33, stop_high=True)
    await frame(dut, read_request + extra_clocks, read=True)
    await frame(dut, write_request, write=True, length=56)
    await frame(dut, write_request, write=True, length=57, stop_high=True)
    await frame(dut, write_request + extra_clocks, write=True)
    await frame(dut, bytes([unknown_opcode]) + read_request[1:] + extra_clocks)
    await frame(dut, read_request, read=True)


@cocotb.test()
async def spi_register_default_opcodes(dut):
    await exercise_spi(dut, read_opcode=0x00, write_opcode=0x80)


@cocotb.test()
async def spi_register_custom_opcodes(dut):
    await exercise_spi(dut, read_opcode=0x37, write_opcode=0xF2)
