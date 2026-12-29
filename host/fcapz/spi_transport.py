# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Register access through the ``fcapz_spi_reg_iface`` SPI adapter."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .transport import SlotSelection, Transport

_log = logging.getLogger(__name__)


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
    before :meth:`connect`.  *close* must accept a port that is partly open,
    since it is also called when *open* fails, and one that is in use, since
    :meth:`cancel` calls it from another thread to end an exchange.  An error
    it raises is logged.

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
        # Counts connections: the session that an access belongs to.
        self._session = 0
        # Counts cancel() calls, so a connect() still opening the port sees one.
        self._cancel_seq = 0
        # Guards the three above, and is never held during a port call.
        self._state_lock = threading.Lock()
        # Held while a session ends, so connect() cannot open the port between
        # the end of the old session and the close of its port.
        self._end_lock = threading.RLock()
        # Held during an exchange and while the port opens, never by cancel().
        # Reentrant: close() holds it while it releases the core managers.
        self._io_lock = threading.RLock()
        self._thread = threading.local()

    def connect(self) -> None:
        self.close()
        cancel_seq = self._cancel_seq
        with self._io_lock:  # after an exchange of the old session
            self._end_session()  # another thread may have connected meanwhile
            self._forget_hub_state()
            try:
                if self._open_port is not None:
                    self._open_port()
            except BaseException:
                self._close_port_quietly()
                raise
            with self._state_lock:
                cancelled = self._cancel_seq != cancel_seq
                if not cancelled:
                    self._session += 1
                    self._connected = True
            if cancelled:
                self._close_port_quietly()
                raise ConnectionError("SPI port cancelled while opening")

    def close(self) -> None:
        try:
            # Releasing the core managers takes exchanges, which must not wait
            # for one that is in flight.
            if self._connected and self._io_lock.acquire(blocking=False):
                try:
                    self._release_ownership_on_close()
                finally:
                    self._io_lock.release()
        finally:
            self._end_session()

    def cancel(self) -> None:
        """Abort the call in flight from another thread, by closing the port.

        It makes no register access, so a core manager keeps this session's
        ``MGR_OWNER``.  Without a *close* function the exchange in flight runs
        to its end, and its call then fails.
        """
        with self._state_lock:
            self._cancel_seq += 1
        self._end_session()

    def _end_session(self) -> None:
        with self._end_lock:
            with self._state_lock:
                connected, self._connected = self._connected, False
            if connected:
                self._close_port_quietly()

    def _close_port_quietly(self) -> None:
        if self._close_port is None:
            return
        try:
            self._close_port()
        except Exception as exc:  # noqa: BLE001 - the session is over anyway
            _log.warning("closing the SPI port failed: %s", exc)

    @contextmanager
    def slot_scope(
        self, selection: SlotSelection | None, *, chain: int | None = None
    ) -> Iterator[None]:
        """As in the base class.  The body also belongs to one session: after a
        reconnect by another thread its accesses fail with ``ConnectionError``."""
        with self.transaction_lock(), self._one_session():
            with super().slot_scope(selection, chain=chain):
                yield

    @contextmanager
    def _one_session(self) -> Iterator[None]:
        """Tie this thread's accesses in the body to the current session."""
        outer = getattr(self._thread, "session", None)
        if outer is None:
            with self._state_lock:
                self._thread.session = self._session if self._connected else None
        try:
            yield
        finally:
            self._thread.session = outer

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
            session = self._current_session()
            closed = "SPI port closed during the transfer; reconnect"
            try:
                reply = self._exchange_bytes(request)
            except Exception as exc:
                if not self._in_session(session):
                    raise ConnectionError(closed) from exc
                if isinstance(exc, OSError):
                    raise ConnectionError(f"SPI port failed: {exc}") from exc
                raise
            if not self._in_session(session):
                raise ConnectionError(closed)
        try:
            len(reply)  # bytes() turns an integer into that many zeros
            reply = bytes(reply)
        except TypeError as exc:
            raise TypeError(
                "the SPI exchange function must return the bytes received, "
                f"not {type(reply).__name__}") from exc
        if len(reply) != len(request):
            # Not a RuntimeError, which core discovery takes for "no core here".
            raise ConnectionError(
                f"SPI port returned {len(reply)} of {len(request)} bytes")
        return reply

    def _in_session(self, session: int) -> bool:
        with self._state_lock:
            return self._connected and self._session == session

    def _current_session(self) -> int:
        expected = getattr(self._thread, "session", None)
        with self._state_lock:
            if expected is not None and (
                    not self._connected or self._session != expected):
                raise ConnectionError("SPI port closed during the operation; reconnect")
            if not self._connected:
                raise RuntimeError("SPI register transport is not connected")
            return self._session

    def read_reg(self, addr: int) -> int:
        # One dummy byte, then the word.
        return int.from_bytes(self._frame(self.cmd_read, addr, bytes(5))[4:], "big")

    def write_reg(self, addr: int, value: int) -> None:
        # The padding byte's first clock commits the write.
        word = (int(value) & 0xFFFF_FFFF).to_bytes(4, "big")
        self._frame(self.cmd_write, addr, word + b"\x00")

    def read_block(self, addr: int, words: int) -> list[int]:
        addrs = range(addr, addr + 4 * words, 4)
        if addrs and not 0 <= addrs[0] <= addrs[-1] <= 0xFFFF:
            raise ValueError(f"register block out of range: {words} words at {addr:#x}")
        with self._one_session():
            return [self.read_reg(word) for word in addrs]
