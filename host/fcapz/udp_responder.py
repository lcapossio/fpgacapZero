# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The target side of the UDP register link, in software.

:class:`UdpRegisterResponder` answers the packets of
``docs/specs/udp_register_link.md`` from a register backend, with the same
validation order, session rules and reply window as ``rtl/fcapz_udp_reg_iface.v``.
The tests run it against a simulated register file, and it is the reference
model for the RTL testbench's vectors.  With a memory-mapped backend it can
serve as the agent on a SoC whose Ethernet port belongs to the processor.

:class:`UdpResponderServer` runs a responder on a UDP socket in a thread.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from typing import Protocol

from .udp_transport import (
    DEFAULT_PORT,
    DEFAULT_RANGE_LIMIT,
    DEFAULT_WINDOW,
    FLAG_RESPONSE,
    FLAG_TAKEOVER,
    HEADER,
    HEADER_BYTES,
    MAGIC,
    MAX_DATAGRAM,
    FEATURE_READ_PACKED,
    MAX_PACKED_WORDS,
    MAX_RANGE_WORDS,
    OP_CLOSE,
    OP_OPEN,
    OP_READ,
    OP_READ_PACKED,
    OP_READ_RANGE,
    OP_WRITE,
    REQUEST_BYTES,
    VERSION,
    Status,
    encode,
    pack_words,
    packed_payload_bytes,
    packet_crc,
)

Endpoint = tuple[str, int]


class RegisterBackend(Protocol):
    def read(self, addr: int) -> int: ...

    def write(self, addr: int, value: int) -> None: ...


class DictRegisters:
    """A register file for tests: unwritten words read as *default(addr)*."""

    def __init__(self, default: Callable[[int], int] | None = None) -> None:
        self.words: dict[int, int] = {}
        self.default = default or (lambda addr: 0)
        self.reads = 0
        self.writes = 0

    def read(self, addr: int) -> int:
        self.reads += 1
        return self.words.get(addr, self.default(addr)) & 0xFFFF_FFFF

    def write(self, addr: int, value: int) -> None:
        self.writes += 1
        self.words[addr] = value & 0xFFFF_FFFF


class UdpRegisterResponder:
    """Answer UDP register-link requests from *backend*.

    *clock* returns the current time in the unit of *session_timeout* (seconds
    by default).  *session_id* turns an OPEN's nonce into a session ID; the
    default mixes in a free-running nanosecond count, as the RTL mixes in its
    cycle counter.  *window* is how many requests a host may keep in flight:
    the responder keeps that many replies for retries and reports it in the
    OPEN reply.  *read_packed* runs ``READ_PACKED`` and says so in the OPEN
    reply; without it the opcode is refused, as by a target built without it.
    """

    def __init__(
        self,
        backend: RegisterBackend,
        *,
        listen_port: int = DEFAULT_PORT,
        max_range_words: int = MAX_RANGE_WORDS,
        range_limit: int = DEFAULT_RANGE_LIMIT,
        session_timeout: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        session_id: Callable[[int], int] | None = None,
        window: int = DEFAULT_WINDOW,
        read_packed: bool = True,
    ) -> None:
        if not 1 <= max_range_words <= MAX_RANGE_WORDS:
            raise ValueError(f"max_range_words must be 1..{MAX_RANGE_WORDS}")
        if not 0 < range_limit <= 0x10000 or range_limit % 4:
            raise ValueError("range_limit must be a multiple of 4 in 4..0x10000")
        if not 1 <= window <= 255:
            raise ValueError("window must be 1..255")
        self.backend = backend
        self.listen_port = listen_port
        self.max_range_words = max_range_words
        self.range_limit = range_limit
        self.window = window
        self.read_packed = bool(read_packed)
        self.session_timeout = session_timeout
        self.clock = clock
        self.session_id = session_id or (
            lambda nonce: (time.monotonic_ns() ^ nonce) & 0xFFFF_FFFF_FFFF_FFFF)
        self.session: int | None = None
        self.owner: Endpoint | None = None
        self.host_nonce = 0
        self.expected_seq = 0
        # seq -> (request CRC, reply) for the last *window* committed requests
        self.cached: dict[int, tuple[int, bytes]] = {}
        self.last_activity = 0.0
        self._lock = threading.Lock()

    def handle(self, data: bytes, endpoint: Endpoint, *, dst_port: int | None = None,
               broadcast: bool = False) -> bytes | None:
        """The reply to one datagram from *endpoint*, or ``None`` to drop it."""
        with self._lock:
            return self._handle(bytes(data), endpoint, dst_port, broadcast)

    # Steps 1-5 of the validation order drop silently; the rest reply.
    def _handle(self, data: bytes, ep: Endpoint, dst_port: int | None,
                broadcast: bool) -> bytes | None:
        if dst_port is not None and dst_port != self.listen_port:
            return None
        if broadcast:
            return None
        if not HEADER_BYTES <= len(data) <= MAX_DATAGRAM or data[:4] != MAGIC:
            return None
        (_, version, opcode, flags, status, session, seq, addr, count,
         crc) = HEADER.unpack_from(data)
        if crc != packet_crc(data):
            return None

        def error(status: Status) -> bytes:
            return encode(opcode, flags=FLAG_RESPONSE, status=status, session=session,
                          seq=seq, addr=addr, count=count)

        if version != VERSION:
            return error(Status.BAD_VERSION)
        if (flags & ~FLAG_TAKEOVER or status
                or (flags & FLAG_TAKEOVER and opcode != OP_OPEN)):
            return error(Status.BAD_OPCODE)
        if opcode not in REQUEST_BYTES or (opcode == OP_READ_PACKED
                                           and not self.read_packed):
            return error(Status.BAD_OPCODE)
        if len(data) != REQUEST_BYTES[opcode]:
            return error(Status.BAD_LENGTH)

        if opcode == OP_OPEN:
            if addr or count or session or seq:
                return error(Status.RANGE)
            nonce = int.from_bytes(data[HEADER_BYTES:HEADER_BYTES + 8], "big")
            now = self.clock()
            if self.session is not None and ep == self.owner and nonce == self.host_nonce:
                pass  # a retried OPEN: replay its reply
            elif (self.session is None or flags & FLAG_TAKEOVER
                  or now - self.last_activity >= self.session_timeout):
                self.session = self.session_id(nonce)
                self.owner = ep
                self.host_nonce = nonce
                self.expected_seq = 1
                self.cached = {}
                self.last_activity = now
            else:
                return error(Status.BUSY)
            payload = (nonce.to_bytes(8, "big")
                       + self.max_range_words.to_bytes(2, "big")
                       + (self.range_limit & 0xFFFF).to_bytes(2, "big")
                       + (self.window | (FEATURE_READ_PACKED if self.read_packed else 0)
                          ).to_bytes(4, "big"))
            return encode(OP_OPEN, flags=FLAG_RESPONSE, session=self.session, seq=seq,
                          addr=addr, count=count, payload=payload)

        if self.session is None or session != self.session:
            return error(Status.NO_SESSION)
        if ep != self.owner:
            return error(Status.NOT_OWNER)
        self.last_activity = self.clock()
        expected = self.expected_seq
        if seq == expected:
            pass
        elif seq in self.cached:
            req_crc, cached = self.cached[seq]
            return cached if crc == req_crc else error(Status.SEQ_CONFLICT)
        elif seq < expected:
            return error(Status.STALE_SEQ)
        else:
            return error(Status.FUTURE_SEQ)

        if opcode == OP_CLOSE:
            if addr or count:
                return error(Status.RANGE)
            payload = b""
        elif opcode in (OP_READ, OP_WRITE):
            if count != 1:
                return error(Status.RANGE)
            if opcode == OP_READ:
                payload = (self.backend.read(addr) & 0xFFFF_FFFF).to_bytes(4, "big")
            else:
                self.backend.write(addr, int.from_bytes(data[HEADER_BYTES:], "big"))
                payload = b""
        elif opcode == OP_READ_RANGE:
            if (count == 0 or count > self.max_range_words or addr % 4
                    or addr + 4 * count > self.range_limit):
                return error(Status.RANGE)
            payload = b"".join(
                (self.backend.read(addr + 4 * i) & 0xFFFF_FFFF).to_bytes(4, "big")
                for i in range(count))
        else:  # OP_READ_PACKED
            param = int.from_bytes(data[HEADER_BYTES:], "big")
            words, last = (param >> 8) & 0xFF, param & 0xFF
            if (param >> 16 or not 1 <= words <= MAX_PACKED_WORDS or not 1 <= last <= 4
                    or count == 0 or addr % 4
                    or addr + 4 * count * words > self.range_limit
                    or packed_payload_bytes(count, words, last) > 4 * self.max_range_words):
                return error(Status.RANGE)
            payload = pack_words(
                [self.backend.read(addr + 4 * i) for i in range(count * words)], words, last)
        reply = encode(opcode, flags=FLAG_RESPONSE, session=session, seq=seq, addr=addr,
                       count=count, payload=payload)
        self.cached[seq] = (crc, reply)
        self.cached.pop(seq - self.window, None)
        self.expected_seq = seq + 1
        if opcode == OP_CLOSE:
            self.session = None
            self.owner = None
        return reply


class UdpResponderServer:
    """Serve a :class:`UdpRegisterResponder` on a UDP socket, in a thread.

    *drop* (optional) decides per datagram whether to lose it, for tests:
    ``drop("rx", data)`` before handling and ``drop("tx", reply)`` before
    sending.
    """

    def __init__(self, responder: UdpRegisterResponder, host: str = "127.0.0.1",
                 port: int = 0, *,
                 drop: Callable[[str, bytes], bool] | None = None) -> None:
        self.responder = responder
        self.drop = drop
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((host, port))
        self._sock.settimeout(0.05)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fcapz-udp-responder",
                                        daemon=True)

    @property
    def address(self) -> Endpoint:
        return self._sock.getsockname()

    def start(self) -> UdpResponderServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()

    def __enter__(self) -> UdpResponderServer:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, ep = self._sock.recvfrom(2048)
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            if self.drop and self.drop("rx", data):
                continue
            reply = self.responder.handle(data, ep, dst_port=self.responder.listen_port)
            if reply is None or (self.drop and self.drop("tx", reply)):
                continue
            try:
                self._sock.sendto(reply, ep)
            except OSError:
                return
