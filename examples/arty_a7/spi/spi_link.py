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
        self._half_period = 50  # the test master's power-up value
        #: One line for each transfer in which the adapter drove MISO at any
        #: other time than its reply bits.
        self.enable_errors: list[str] = []
        #: Level of MISO while nothing drives it, if known.  The simulation has
        #: a pull-up; on the board the slide switch decides.
        self.released_level: int | None = None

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
        self._half_period = clocks
        return CLK_HZ / (2 * clocks)

    def eio_pins(self) -> int:
        """The EIO outputs, read over JTAG rather than SPI."""
        return self._registers(0x0028)[0]

    def transfer(self, data: bytes, cycles: int, *, keep_cs_high: bool = False) -> Transfer:
        """Send the first *cycles* bits of *data*, padded with zeros."""
        if len(data) > 8 or not 1 <= cycles <= 127:
            raise ValueError("a transfer has 1..127 cycles and up to 8 data bytes")
        word = int.from_bytes(data.ljust(8, b"\x00"), "big")
        results = (0x0008, 0x0018, 0x001C, 0x0020, 0x0024, 0x002C)
        # The first scan asks for the status before the start.
        got = self._scan(
            _read(0x0008),
            _WRITE | _read(0x0010) | word >> 32,
            _WRITE | _read(0x0014) | word & 0xFFFF_FFFF,
            _WRITE | _read(0x0004) | cycles | keep_cs_high << 8,
            *map(_read, results), _read(0),
        )
        if got[1] & 1:
            # It refused this start, so its results are not this transfer's.
            raise RuntimeError("the SPI test master is still busy with another transfer")
        got = got[-len(results):]
        # One poll takes more than 2 us, on a cable and in the simulation.
        duration_us = (2 * cycles + 3) * self._half_period * 1e6 / CLK_HZ
        for _ in range(1000 + int(duration_us / 2)):
            if not got[0] & 1:
                break
            got = self._registers(*results)
        else:
            raise TimeoutError("the SPI test master stayed busy")
        done = Transfer(got[1] << 32 | got[2], got[3] << 32 | got[4])
        self._check_enable(data, cycles, keep_cs_high, done, got[5])
        return done

    def _check_enable(self, data, cycles, keep_cs_high, done, late) -> None:
        # Only a read (opcode 0x00) is answered, from its 33rd to its 64th bit.
        reply = 0
        if not any(data[:1]) and not keep_cs_high:
            reply = sum(1 << 63 - bit for bit in range(32, min(cycles, 64)))
        faults = []
        if done.oe != reply:
            faults.append(f"enable {done.oe:#018x}, expected {reply:#018x}")
        if late & 1:
            faults.append("enabled after the 64th bit")
        if late & 2:
            faults.append("enabled before CS fell")
        if self.released_level is not None:
            idle = (1 << 64) - (1 << 64 - min(cycles, 64)) & ~reply
            if done.rx & idle != (idle if self.released_level else 0):
                faults.append(f"pad not released, received {done.rx:#018x}")
        if faults:
            self.enable_errors.append(
                f"request {data.hex()}, {cycles} cycles: {'; '.join(faults)}")

    def exchange(self, data: bytes) -> bytes:
        got = self.transfer(data, 8 * len(data))
        return got.rx.to_bytes(8, "big")[:len(data)]
