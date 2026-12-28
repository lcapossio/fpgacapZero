# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The SPI port of the Arty SPI test: spi_test_master, run over JTAG."""

from __future__ import annotations

from typing import NamedTuple

ID = 0x5350_494D  # "SPIM"
CLK_HZ = 100_000_000

_WRITE = 1 << 48


def _read(addr: int) -> int:
    return addr << 32


class Transfer(NamedTuple):
    rx: int  # 64 bits, first bit received at the top
    oe: int  # the target's MISO enable at each of those bits


class JtagSpiPort:
    """Run SPI transfers through ``raw_dr_scan_batch`` of a JTAG transport.

    The transport must be connected.  :meth:`exchange` is what
    ``SpiRegisterTransport`` calls.
    """

    def __init__(self, jtag, *, chain: int = 1) -> None:
        self._jtag = jtag
        self._chain = chain
        #: Transfers whose MISO enable was not exactly the reply bits.
        self.enable_errors: list[tuple[bytes, int]] = []

    def _scan(self, *frames: int) -> list[int]:
        out = self._jtag.raw_dr_scan_batch(
            [(frame, 49) for frame in frames], chain=self._chain)
        return [value & 0xFFFF_FFFF for value in out]

    def _registers(self, *addrs: int) -> list[int]:
        # A scan returns the register that the scan before it addressed.
        return self._scan(*map(_read, addrs), _read(0))[1:]

    def check_id(self) -> None:
        found = self._registers(0x0000)[0]
        if found != ID:
            raise RuntimeError(f"SPI test master not found (read {found:#010x})")

    def set_half_period(self, clocks: int) -> float:
        """Set SCK's half period in 100 MHz clocks; returns SCK in Hz."""
        if not 2 <= clocks <= 0xFFFF:
            raise ValueError("half period must be 2..65535 clocks")
        self._scan(_WRITE | _read(0x000C) | clocks)
        if self._registers(0x000C)[0] != clocks:
            raise RuntimeError("the SPI test master did not take the half period")
        return CLK_HZ / (2 * clocks)

    def eio_pins(self) -> int:
        """The EIO outputs, read over JTAG rather than SPI."""
        return self._registers(0x0028)[0]

    def transfer(self, data: bytes, cycles: int, *, keep_cs_high: bool = False) -> Transfer:
        """Send the first *cycles* bits of *data*, padded with zeros."""
        if len(data) > 8 or not 1 <= cycles <= 127:
            raise ValueError("a transfer has 1..127 cycles and up to 8 data bytes")
        word = int.from_bytes(data.ljust(8, b"\x00"), "big")
        results = (0x0008, 0x0018, 0x001C, 0x0020, 0x0024)
        got = self._scan(
            _WRITE | _read(0x0010) | word >> 32,
            _WRITE | _read(0x0014) | word & 0xFFFF_FFFF,
            _WRITE | _read(0x0004) | cycles | keep_cs_high << 8,
            *map(_read, results), _read(0),
        )[-len(results):]
        for _ in range(1000):
            if not got[0] & 1:
                break
            got = self._registers(*results)
        else:
            raise TimeoutError("the SPI test master stayed busy")
        return Transfer(got[1] << 32 | got[2], got[3] << 32 | got[4])

    def exchange(self, data: bytes) -> bytes:
        got = self.transfer(data, 8 * len(data))
        # Only a read (opcode 0x00) is answered, in its last four bytes.
        if got.oe != (0xFFFF_FFFF if data[0] == 0x00 else 0):
            self.enable_errors.append((data, got.oe))
        return got.rx.to_bytes(8, "big")[:len(data)]
