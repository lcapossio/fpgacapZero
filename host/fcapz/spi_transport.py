# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Register access through the ``fcapz_spi_reg_iface`` SPI adapter."""

from __future__ import annotations

import threading
from collections.abc import Callable

from .transport import Transport


class SpiRegisterTransport(Transport):
    """Reach a decoded register bus behind ``rtl/fcapz_spi_reg_iface.v``.

    The class owns the SPI frame format and leaves the SPI port to the caller.
    *exchange* sends its bytes in one chip-select assertion (mode 0, MSB
    first) and returns the bytes received meanwhile, the same number.  With
    pyftdi or spidev::

        SpiRegisterTransport(lambda data: port.exchange(data, duplex=True))
        SpiRegisterTransport(lambda data: bytes(dev.xfer2(list(data))))

    *open* and *close*, if given, are called by :meth:`connect` and
    :meth:`close`.  Without them the caller owns the port, which must be ready
    before :meth:`connect`.

    *cmd_read* and *cmd_write* must match the adapter's ``CMD_READ`` and
    ``CMD_WRITE``.

    The link has one register bus, selected as chain 1, and no burst path or
    raw DR scans.  Its frames carry no check: an absent or unpowered target
    reads as whatever level MISO rests at, so identify the core
    (``Analyzer.probe()``) before trusting a value.
    """

    transport_kind = "bytestream"

    FRAME_BYTES = 8
    CMD_READ = 0x00
    CMD_WRITE = 0x80

    def __init__(
        self,
        exchange: Callable[[bytes], bytes],
        *,
        open: Callable[[], None] | None = None,
        close: Callable[[], None] | None = None,
        cmd_read: int = CMD_READ,
        cmd_write: int = CMD_WRITE,
    ) -> None:
        for name, opcode in (("cmd_read", cmd_read), ("cmd_write", cmd_write)):
            if not 0 <= opcode <= 0xFF:
                raise ValueError(f"{name} must be a byte, got {opcode:#x}")
        if cmd_read == cmd_write:
            raise ValueError("cmd_read and cmd_write must differ")
        self._exchange_bytes = exchange
        self._open_port = open
        self._close_port = close
        self.cmd_read = cmd_read
        self.cmd_write = cmd_write
        self._active_chain = 1
        self._connected = False
        self._io_lock = threading.Lock()

    def connect(self) -> None:
        self.close()
        self._forget_hub_state()
        if self._open_port is not None:
            self._open_port()
        self._connected = True

    def close(self) -> None:
        if not self._connected:
            return
        try:
            self._release_ownership_on_close()
        finally:
            self._connected = False
            if self._close_port is not None:
                self._close_port()

    def select_chain(self, chain: int) -> None:
        if chain != 1:
            raise ValueError(f"the SPI register link has only chain 1, not {chain}")

    def discovery_chains(self) -> tuple[int, ...]:
        return (1,)

    def _frame(self, opcode: int, addr: int, tail: bytes) -> bytes:
        if not 0 <= addr <= 0xFFFF:
            raise ValueError(f"register address out of range: {addr:#x}")
        request = bytes([opcode]) + addr.to_bytes(2, "big") + tail
        with self._io_lock:
            if not self._connected:
                raise RuntimeError("SPI register transport is not connected")
            reply = bytes(self._exchange_bytes(request))
        if len(reply) != len(request):
            raise RuntimeError(
                f"SPI port returned {len(reply)} of {len(request)} bytes")
        return reply

    def read_reg(self, addr: int) -> int:
        # One dummy byte, then the word.
        return int.from_bytes(self._frame(self.cmd_read, addr, bytes(5))[4:], "big")

    def write_reg(self, addr: int, value: int) -> None:
        # The padding byte's first clock commits the write.
        word = (int(value) & 0xFFFF_FFFF).to_bytes(4, "big")
        self._frame(self.cmd_write, addr, word + b"\x00")

    def read_block(self, addr: int, words: int) -> list[int]:
        return [self.read_reg(addr + 4 * index) for index in range(words)]
