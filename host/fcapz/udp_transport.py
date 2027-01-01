# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Register access over UDP through the ``fcapz_udp_reg_iface`` adapter.

The wire protocol is specified in ``docs/specs/udp_register_link.md``.  This
module holds the packet codec, shared with the software responder in
:mod:`fcapz.udp_responder`, and :class:`UdpRegisterTransport`.
"""

from __future__ import annotations

import enum
import logging
import secrets
import socket
import struct
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable, List, Sequence

from .transport import Transport

_log = logging.getLogger(__name__)

MAGIC = b"FCZE"
VERSION = 1
DEFAULT_PORT = 0xFCA0
HEADER = struct.Struct(">4sBBBBQQHHI")
HEADER_BYTES = HEADER.size  # 32
CRC_OFFSET = 28
MAX_DATAGRAM = 1472
MAX_RANGE_WORDS = (MAX_DATAGRAM - HEADER_BYTES) // 4  # 360
DEFAULT_RANGE_LIMIT = 0xF000
#: Requests in flight that the RTL and the software responder allow by default.
DEFAULT_WINDOW = 4
#: The most requests in flight the transport uses, whatever the target allows.
MAX_WINDOW = 8

FLAG_RESPONSE = 0x01
FLAG_TAKEOVER = 0x02

OP_OPEN = 0x01
OP_CLOSE = 0x02
OP_READ = 0x10
OP_WRITE = 0x11
OP_READ_RANGE = 0x12
OP_BATCH = 0x13
OP_READ_PACKED = 0x14
OP_STREAM_READ = 0x20

#: Exact request length of each version 1 opcode but ``BATCH``, whose length
#: is the header plus its operation list (see :data:`BATCH_MAX_WORDS`).
REQUEST_BYTES = {
    OP_OPEN: HEADER_BYTES + 8,
    OP_CLOSE: HEADER_BYTES,
    OP_READ: HEADER_BYTES,
    OP_WRITE: HEADER_BYTES + 4,
    OP_READ_RANGE: HEADER_BYTES,
    OP_READ_PACKED: HEADER_BYTES + 4,
    OP_STREAM_READ: HEADER_BYTES + 8,
}

#: Most payload words of a ``BATCH``: each READ takes one, each WRITE two.
BATCH_MAX_WORDS = 50
#: ``BATCH`` operation kinds, in an op word's top byte.
BATCH_READ = OP_READ
BATCH_WRITE = OP_WRITE

OPEN_REPLY_BYTES = HEADER_BYTES + 16

#: OPEN reply ``features`` bits: the target runs ``READ_PACKED``, ``BATCH``
#: and ``STREAM_READ``.
FEATURE_READ_PACKED = 1 << 8
FEATURE_BATCH = 1 << 9
FEATURE_STREAM_READ = 1 << 10
#: Most samples one ``STREAM_READ`` packet may carry (its count is 11 bits).
MAX_STREAM_PER_PACKET = 2047
#: Most words per sample a ``READ_PACKED`` takes (512-bit samples).
MAX_PACKED_WORDS = 16


def packed_layout(sample_width: int) -> tuple[int, int]:
    """``(words per sample, bytes sent of its last word)`` for *sample_width*
    bits: the ``READ_PACKED`` parameters that send only a sample's bytes."""
    if sample_width < 1:
        raise ValueError(f"sample width must be >= 1, not {sample_width}")
    words = (sample_width + 31) // 32
    return words, (sample_width - 32 * (words - 1) + 7) // 8


def packed_sample_bytes(words: int, last: int) -> int:
    """Bytes one sample takes in a ``READ_PACKED`` reply."""
    return 4 * (words - 1) + last


def packed_payload_bytes(count: int, words: int, last: int) -> int:
    """``READ_PACKED`` reply payload length: *count* samples, padded with
    zeros to a whole number of 32-bit words."""
    return (count * packed_sample_bytes(words, last) + 3) & ~3


def pack_words(values: list[int], words: int, last: int) -> bytes:
    """``READ_PACKED`` reply payload from the words read, in address order
    (a whole number of samples): every word of a sample sends 4 bytes but the
    last, which sends its low *last* bytes, each word top byte first."""
    out = bytearray()
    for i, value in enumerate(values):
        n = last if i % words == words - 1 else 4
        out += (value & 0xFFFF_FFFF).to_bytes(4, "big")[4 - n:]
    out += bytes(-len(out) % 4)
    return bytes(out)


def unpack_words(payload: bytes, count: int, words: int, last: int) -> list[int]:
    """The words of *count* samples from a ``READ_PACKED`` payload, as a
    ``READ_RANGE`` of the same addresses would return them, with each
    sample's last word cut to its low *last* bytes."""
    if words == 1:
        # struct for the common widths: a reply is decoded in a fraction of
        # its wire time.
        if last == 1:
            return list(payload[:count])
        if last == 2:
            return list(struct.unpack_from(f">{count}H", payload))
        if last == 4:
            return list(struct.unpack_from(f">{count}I", payload))
    out: list[int] = []
    pos = 0
    for _ in range(count):
        if words > 1:
            out.extend(struct.unpack_from(f">{words - 1}I", payload, pos))
            pos += 4 * (words - 1)
        out.append(int.from_bytes(payload[pos:pos + last], "big"))
        pos += last
    return out


class Status(enum.IntEnum):
    OK = 0x00
    BAD_VERSION = 0x01
    BAD_OPCODE = 0x02
    BAD_LENGTH = 0x03
    RANGE = 0x04
    NO_SESSION = 0x05
    NOT_OWNER = 0x06
    STALE_SEQ = 0x07
    FUTURE_SEQ = 0x08
    SEQ_CONFLICT = 0x09
    BUSY = 0x0A


class ProtocolError(ValueError):
    """A datagram that is not a well-formed packet of this protocol."""


@dataclass(frozen=True)
class Packet:
    version: int
    opcode: int
    flags: int
    status: int
    session: int
    seq: int
    addr: int
    count: int
    crc: int
    payload: bytes


def packet_crc(data: bytes) -> int:
    """CRC-32 of a datagram with its ``crc`` field taken as zero."""
    return zlib.crc32(data[:CRC_OFFSET] + bytes(4) + data[CRC_OFFSET + 4:]) & 0xFFFF_FFFF


def encode(
    opcode: int,
    *,
    flags: int = 0,
    status: int = 0,
    session: int = 0,
    seq: int = 0,
    addr: int = 0,
    count: int = 0,
    payload: bytes = b"",
    version: int = VERSION,
    magic: bytes = MAGIC,
) -> bytes:
    """Build one datagram, CRC included."""
    head = HEADER.pack(magic, version, opcode, flags, status, session, seq, addr, count, 0)
    data = head + bytes(payload)
    crc = packet_crc(data)
    return data[:CRC_OFFSET] + crc.to_bytes(4, "big") + data[CRC_OFFSET + 4:]


def decode(data: bytes) -> Packet:
    """Parse a datagram; raise :class:`ProtocolError` unless the header, magic
    and CRC are good.  The opcode and lengths are the caller's to check."""
    if not HEADER_BYTES <= len(data) <= MAX_DATAGRAM:
        raise ProtocolError(f"datagram of {len(data)} bytes")
    magic, version, opcode, flags, status, session, seq, addr, count, crc = (
        HEADER.unpack_from(data))
    if magic != MAGIC:
        raise ProtocolError(f"bad magic {magic!r}")
    if crc != packet_crc(data):
        raise ProtocolError("bad CRC")
    return Packet(version, opcode, flags, status, session, seq, addr, count, crc,
                  bytes(data[HEADER_BYTES:]))


class UdpStatusError(ConnectionError):
    """The target refused a request.  *status* is the :class:`Status`."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class OutcomeUnknownError(ConnectionError):
    """A write was sent but its reply never arrived: it may or may not have run."""


def _batch_op(op: Sequence) -> tuple:
    """*op* of a :meth:`UdpRegisterTransport.run_batch` list, checked, as
    ``("r", addr)`` or ``("w", addr, value)`` with a 32-bit value."""
    if op[0] == "r" and len(op) == 2:
        out: tuple = ("r", int(op[1]))
    elif op[0] == "w" and len(op) == 3:
        out = ("w", int(op[1]), int(op[2]) & 0xFFFF_FFFF)
    else:
        raise ValueError(f"not a batch operation: {op!r}")
    if not 0 <= out[1] <= 0xFFFF:
        raise ValueError(f"register address out of range: {out[1]:#x}")
    return out


def _words(payload: bytes) -> list[int]:
    # struct, not int.from_bytes per word: ten times faster, which matters
    # next to a full reply's 123 us on a 100 Mbit/s wire.
    return list(struct.unpack(f">{len(payload) // 4}I", payload))


class UdpRegisterTransport(Transport):
    """Reach a register bus behind ``rtl/fcapz_udp_reg_iface.v`` over UDP.

    :meth:`connect` opens a session (OPEN); each register access is then one
    request and one reply.  Lost packets are retried: the target runs each
    request at most once and replays its cached reply to a retry.  A block
    read keeps up to :attr:`window` READ_RANGE requests in flight, as many as
    the target's OPEN reply allows.  :meth:`read_window_packed` reads samples
    narrower than their words with ``READ_PACKED`` when the target has it
    (:attr:`read_packed`), so only their bytes cross the wire; with
    :attr:`stream_read` a read of several replies' worth is one
    ``STREAM_READ`` request, answered with a stream of packets.
    :meth:`run_batch` runs a list of reads and writes as one ``BATCH``
    request when the target has it (:attr:`batch_op`), and so do
    :meth:`read_regs_after_write` (atomically) and
    :meth:`read_regs_pipelined_user1`.  A write whose reply never arrives
    raises :class:`OutcomeUnknownError` and ends the connection; reconnect,
    and re-read whatever state the write may have changed.

    *takeover* sets OPEN's ``TAKEOVER`` flag, which takes the target from
    another client that still holds a session.  The link has one register bus,
    selected as chain 1, and no burst path.
    """

    transport_kind = "bytestream"
    # READ_RANGE runs the same bus read per word as READ, in one round trip.
    stable_window_blocks = True
    # read_window_packed uses READ_PACKED when the target has it.
    packed_window_reads = True
    # One bus, chain 1: nothing else for a chain scan to probe.
    unprobeable_chains = (2, 3, 4)

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        timeout: float = 0.25,
        retries: int = 8,
        takeover: bool = False,
        rcvbuf: int = 4 << 20,
        local_addr: tuple[str, int] | None = None,
    ) -> None:
        if not 0 < port <= 0xFFFF:
            raise ValueError(f"UDP port out of range: {port}")
        if retries < 0:
            raise ValueError("retries must be >= 0")
        self.host = host
        self.port = port
        self.timeout = float(timeout)
        self.retries = int(retries)
        self.takeover = bool(takeover)
        self.rcvbuf = int(rcvbuf)
        self.local_addr = local_addr
        self._sock: socket.socket | None = None
        self._session_id = 0
        self._seq = 0
        self.max_range_words = 1
        self.range_limit = 0
        #: Requests a block read keeps in flight (from the OPEN reply).
        self.window = 1
        #: The target runs READ_PACKED (from the OPEN reply).  Set it False to
        #: read every word whole.
        self.read_packed = False
        #: The target runs BATCH (from the OPEN reply).  Set it False to run
        #: each operation as its own request.
        self.batch_op = False
        #: The target runs STREAM_READ (from the OPEN reply).  Set it False to
        #: read with READ_PACKED requests only.
        self.stream_read = False
        #: Counters for diagnostics.
        self.stats = {"requests": 0, "retries": 0, "stale_replies": 0}
        # Held for each request and while the socket opens or closes.
        self._io_lock = threading.RLock()
        # What prefetch() ran and the caller has not taken yet: the thread,
        # and (op, value) for each op still to come, in order.
        self._prefetched: tuple[int, list[tuple[tuple, int | None]]] | None = None
        # Held only briefly: a socket is detached together with the state
        # cached under it, never across a new socket being published, so a
        # late cancel() cannot forget a newer session's state.
        self._state_lock = threading.Lock()
        # The socket whose OPEN succeeded: `connected` is true only while it
        # is still the one in use.
        self._open_sock: socket.socket | None = None

    # ---- connection ----

    def connect(self) -> None:
        # Under the transaction lock too: a reconnect from another thread
        # must not land between two pages of one capture readout, which
        # would join two sessions' data with no error.
        with self.transaction_lock(), self._io_lock:
            self._connect_locked()

    def _connect_locked(self) -> None:
        self.close()
        with self._io_lock:
            self._forget_hub_state()
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf)
                except OSError as exc:
                    _log.warning("could not set the UDP receive buffer: %s", exc)
                got = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
                if got < self.rcvbuf // 2:
                    _log.debug("UDP receive buffer is %d bytes", got)
                # Without a local address, connect() binds to the interface
                # that routes to the board, with a free port.
                if self.local_addr is not None:
                    sock.bind(self.local_addr)
                sock.connect((self.host, self.port))
                with self._state_lock:
                    self._sock = sock
                nonce = secrets.randbits(64)
                reply = self._request(
                    OP_OPEN, payload=nonce.to_bytes(8, "big"),
                    flags=FLAG_TAKEOVER if self.takeover else 0, nonce=nonce)
            except BaseException:
                with self._state_lock:
                    if self._sock is sock:
                        self._sock = None
                try:
                    sock.close()
                except OSError as exc:
                    _log.debug("closing the UDP socket failed: %s", exc)
                raise
            limit = int.from_bytes(reply.payload[10:12], "big")
            # Version 1 targets send features = 0: one request at a time.
            features = int.from_bytes(reply.payload[12:16], "big")
            with self._state_lock:
                if self._sock is not sock:
                    # cancel() came after the reply: the session is not ours
                    # to use, so this connect fails as the cancel meant.
                    raise ConnectionError("UDP transport closed during OPEN")
                self._session_id = reply.session
                self._seq = 0
                self.max_range_words = max(1, int.from_bytes(reply.payload[8:10], "big"))
                # READ_RANGE reads whole words below the limit, so an
                # unaligned limit counts only up to its last whole word.
                self.range_limit = (limit or 0x10000) & ~3
                self.window = min(MAX_WINDOW, max(1, features & 0xFF))
                self.read_packed = bool(features & FEATURE_READ_PACKED)
                self.batch_op = bool(features & FEATURE_BATCH)
                self.stream_read = bool(features & FEATURE_STREAM_READ) and self.read_packed
                self._open_sock = sock

    def close(self) -> None:
        # The transaction lock, as for connect(); cancel() stays lock-free
        # so it can still interrupt a transaction.
        with self.transaction_lock(), self._io_lock:
            if self._sock is None:
                return
            try:
                self._release_ownership_on_close()
            except Exception as exc:  # noqa: BLE001 - closing anyway
                _log.debug("releasing core managers on close failed: %s", exc)
            try:
                self._request(OP_CLOSE)
            except Exception as exc:  # noqa: BLE001 - the target times the session out
                _log.debug("UDP CLOSE failed: %s", exc)
            self._drop_socket()

    def cancel(self) -> None:
        """Abort the request in flight from another thread by closing the socket."""
        self._drop_socket()

    def _drop_socket(self) -> None:
        """End this host's use of the session: the socket, and the core state
        cached under it (a write of unknown outcome may have changed it).
        Called while an error is being raised, so a close failure is only
        logged, never raised in its place."""
        self._prefetched = None
        with self._state_lock:
            sock, self._sock = self._sock, None
            self._open_sock = None
            if sock is not None:
                self._forget_hub_state()
        if sock is not None:
            try:
                sock.close()
            except OSError as exc:
                _log.debug("closing the UDP socket failed: %s", exc)

    def _socket_failed(self, sock: socket.socket, exc: OSError) -> ConnectionError:
        """The error for a socket call on *sock* that failed with *exc*."""
        if self._sock is not sock:
            return ConnectionError("UDP transport closed during a request")
        self._drop_socket()
        if isinstance(exc, (ConnectionResetError, ConnectionRefusedError)):
            # An ICMP port-unreachable, reported on the next recv.
            return ConnectionError(
                f"{self.host}:{self.port} is unreachable: nothing listens on that UDP port")
        return ConnectionError(f"UDP socket failed: {exc}")

    @property
    def connected(self) -> bool:
        """Whether a session is open and in use: False before OPEN succeeds,
        and once :meth:`close`,
        :meth:`cancel` or a terminal error (``NOT_OWNER``, ``NO_SESSION``,
        an unknown write outcome) dropped it."""
        with self._state_lock:
            return self._sock is not None and self._sock is self._open_sock

    def link_info(self) -> dict | None:
        """The negotiated link, or None while no session is open."""
        with self._state_lock:
            if self._sock is None or self._sock is not self._open_sock:
                return None
            return {"link": "udp", "host": self.host, "port": self.port,
                    "protocol_version": VERSION, "max_range_words": self.max_range_words,
                    "range_limit": self.range_limit, "window": self.window,
                    "read_packed": self.read_packed, "batch": self.batch_op,
                    "stream_read": self.stream_read}

    def select_chain(self, chain: int) -> None:
        if chain != 1:
            raise ValueError(f"the UDP register link has only chain 1, not {chain}")

    def discovery_chains(self) -> tuple[int, ...]:
        return (1,)

    # ---- one request ----

    def _request(self, opcode: int, *, addr: int = 0, count: int = 0,
                 payload: bytes = b"", flags: int = 0, nonce: int | None = None,
                 reply_bytes: int | None = None, may_write: bool | None = None) -> Packet:
        with self._io_lock:
            self._prefetched = None
            sock = self._sock
            if sock is None:
                raise RuntimeError("UDP register transport is not connected")
            is_open = opcode == OP_OPEN
            session = 0 if is_open else self._session_id
            seq = 0 if is_open else self._seq + 1
            datagram = encode(opcode, flags=flags, session=session, seq=seq,
                              addr=addr, count=count, payload=payload)
            if reply_bytes is not None:
                pass
            elif opcode in (OP_READ, OP_READ_RANGE):
                reply_bytes = HEADER_BYTES + 4 * count
            elif is_open:
                reply_bytes = OPEN_REPLY_BYTES
            else:
                reply_bytes = HEADER_BYTES
            if may_write is None:
                may_write = opcode == OP_WRITE
            self.stats["requests"] += 1
            try:
                return self._request_tries(sock, opcode, session, seq, addr, count,
                                           datagram, reply_bytes, nonce, may_write)
            except ConnectionError:      # UdpStatusError and OutcomeUnknownError too
                raise
            except BaseException:
                # Interrupted (KeyboardInterrupt, ...) after the request may have
                # gone out: its reply could still arrive and match the next
                # request, which reuses the seq.  Only a new session is safe.
                if self._sock is sock:
                    self._drop_socket()
                raise

    def _request_tries(self, sock: socket.socket, opcode: int, session: int,
                       seq: int, addr: int, count: int, datagram: bytes, reply_bytes: int,
                       nonce: int | None, may_write: bool = False) -> Packet:
        is_open = opcode == OP_OPEN
        what = f"write to {addr:#06x}" if opcode == OP_WRITE else "BATCH with writes"
        went_out = False
        for attempt in range(self.retries + 1):
            if attempt:
                self.stats["retries"] += 1
            try:
                # The last recv left its remaining time as the timeout.
                sock.settimeout(self.timeout)
                sock.send(datagram)
                went_out = True
                reply = self._await_reply(sock, opcode, session, seq, addr, count,
                                          nonce)
            except OSError as exc:
                if self._sock is sock and isinstance(exc, (TimeoutError, socket.timeout)):
                    continue
                error = self._socket_failed(sock, exc)
                if may_write and went_out:
                    raise OutcomeUnknownError(
                        f"{what}: {error}; the write may or may not "
                        "have run") from exc
                raise error from exc
            status = reply.status
            if status == Status.OK:
                if len(reply.payload) + HEADER_BYTES != reply_bytes:
                    self._drop_socket()
                    if may_write:
                        raise OutcomeUnknownError(
                            f"{what}: a malformed reply of "
                            f"{len(reply.payload) + HEADER_BYTES} bytes; the write may "
                            "or may not have run")
                    raise ConnectionError(
                        f"UDP reply of {len(reply.payload) + HEADER_BYTES} bytes, "
                        f"expected {reply_bytes}")
                if not is_open:
                    self._seq = seq
                return reply
            if opcode == OP_CLOSE and attempt and status == Status.NO_SESSION:
                return reply  # the first CLOSE ran; its reply was lost
            if status in (Status.NO_SESSION, Status.NOT_OWNER):
                self._drop_socket()
                # Even on the first try: a duplicate of the write, made by
                # the network, may have run before the session ended.
                if may_write:
                    raise OutcomeUnknownError(
                        f"{what}: the session ended ({Status(status).name}) "
                        "before the write was confirmed; it may or may not have run")
                raise UdpStatusError(status, f"UDP session lost: {Status(status).name}")
            name = Status(status).name if status in Status._value2member_map_ else hex(status)
            if status in (Status.STALE_SEQ, Status.FUTURE_SEQ, Status.SEQ_CONFLICT):
                self._drop_socket()
            if opcode == OP_OPEN and status == Status.BUSY:
                raise UdpStatusError(
                    status, f"{self.host}:{self.port} is held by another client (BUSY): "
                    "wait for it to close or for its session to time out, or take it "
                    "over (takeover=True, fcapz --udp-takeover)")
            raise UdpStatusError(
                status, f"target refused opcode {opcode:#04x} at {addr:#06x}: {name}")
        self._drop_socket()
        if may_write and went_out:
            raise OutcomeUnknownError(
                f"{what}: no reply after {self.retries + 1} tries; "
                "the write may or may not have run")
        raise ConnectionError(
            f"no UDP reply from {self.host}:{self.port} after {self.retries + 1} tries")

    def _await_reply(self, sock: socket.socket, opcode: int, session: int, seq: int,
                     addr: int, count: int, nonce: int | None) -> Packet:
        """The reply to the request just sent; late replies to earlier tries or
        requests are skipped.  Raises ``TimeoutError`` when none arrives."""
        deadline = time.monotonic() + self.timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no UDP reply")
            sock.settimeout(left)
            data = sock.recv(2048)
            try:
                pkt = decode(data)
            except ProtocolError:
                self.stats["stale_replies"] += 1
                continue
            if (pkt.version != VERSION or pkt.flags != FLAG_RESPONSE
                    or pkt.opcode != opcode or pkt.seq != seq
                    or pkt.addr != addr or pkt.count != count):
                self.stats["stale_replies"] += 1
                continue
            if opcode == OP_OPEN:
                if pkt.status == Status.OK and (
                        len(pkt.payload) < 8
                        or int.from_bytes(pkt.payload[:8], "big") != nonce):
                    self.stats["stale_replies"] += 1
                    continue
                if pkt.status != Status.OK and pkt.session != 0:
                    # An OPEN's error reply echoes its session, 0.
                    self.stats["stale_replies"] += 1
                    continue
            elif pkt.session != session:
                self.stats["stale_replies"] += 1
                continue
            if pkt.status != Status.OK and pkt.payload:
                # Error replies are the bare header: this is not one.
                self.stats["stale_replies"] += 1
                continue
            return pkt

    # ---- register access ----

    def read_reg(self, addr: int) -> int:
        if not 0 <= addr <= 0xFFFF:
            raise ValueError(f"register address out of range: {addr:#x}")
        if self._prefetched is not None:
            got = self._take_prefetched([("r", addr)])
            if got is not None:
                return got[0]
        reply = self._request(OP_READ, addr=addr, count=1)
        return int.from_bytes(reply.payload, "big")

    def write_reg(self, addr: int, value: int) -> None:
        if not 0 <= addr <= 0xFFFF:
            raise ValueError(f"register address out of range: {addr:#x}")
        if (self._prefetched is not None
                and self._take_prefetched([("w", addr, int(value) & 0xFFFF_FFFF)]) is not None):
            return
        self._request(OP_WRITE, addr=addr, count=1,
                      payload=(int(value) & 0xFFFF_FFFF).to_bytes(4, "big"))

    def run_batch(self, ops: Sequence[tuple]) -> List[int]:
        """Run *ops* in order and return what each read returned.

        Each op is ``("r", addr)`` or ``("w", addr, value)``.  With
        :attr:`batch_op` they go as ``BATCH`` requests of up to
        :data:`BATCH_MAX_WORDS` payload words each (a read takes one, a write
        two); each request runs whole on the target, with no other request
        in between, and a longer list is split.  Without it, each op is its
        own request.  A lost reply to a request with writes raises
        :class:`OutcomeUnknownError`, as a write does."""
        words = []
        for op in ops:
            op = _batch_op(op)
            if op[0] == "r":
                words.append([(BATCH_READ << 24) | op[1]])
            else:
                words.append([(BATCH_WRITE << 24) | op[1], op[2]])
        out: List[int] = []
        with self.transaction_lock(), self._io_lock:
            if not self.batch_op:
                for op in ops:
                    if op[0] == "r":
                        out.append(self.read_reg(int(op[1])))
                    else:
                        self.write_reg(int(op[1]), int(op[2]))
                return out
            i = 0
            while i < len(words):
                chunk: list[int] = []
                reads = n = 0
                writes = False
                while i < len(words) and len(chunk) + len(words[i]) <= BATCH_MAX_WORDS:
                    chunk += words[i]
                    reads += len(words[i]) == 1
                    writes |= len(words[i]) == 2
                    n += 1
                    i += 1
                reply = self._request(OP_BATCH, addr=0, count=n,
                                      payload=b"".join(w.to_bytes(4, "big") for w in chunk),
                                      reply_bytes=HEADER_BYTES + 4 * reads, may_write=writes)
                out.extend(_words(reply.payload))
        return out

    def read_regs_after_write(self, write_addr: int, value: int,
                              addrs: List[int]) -> List[int]:
        """The write and the reads as one ``BATCH`` when they fit in one,
        so no other client's request runs in between; else as the base
        class does."""
        with self.transaction_lock(), self._io_lock:
            if self._prefetched is not None:
                got = self._take_prefetched(
                    [("w", write_addr, int(value) & 0xFFFF_FFFF), *(("r", a) for a in addrs)])
                if got is not None:
                    return got
            if not self.batch_op or 2 + len(addrs) > BATCH_MAX_WORDS:
                return super().read_regs_after_write(write_addr, value, addrs)
            return self.run_batch([("w", write_addr, value), *(("r", a) for a in addrs)])

    def prefetch(self, ops: Sequence[tuple]) -> None:
        """Run *ops* (as :meth:`run_batch` takes them) now, as ``BATCH``
        requests, and answer this thread's next accesses from them while
        they are those ops in that order: a ``read_reg`` of the next read's
        address returns what it read, a ``write_reg`` of the next write
        (address and value) returns at once, having run, and a
        :meth:`read_regs_after_write` of the next write and reads returns the
        reads.  Any other access or request, from any thread, drops the rest
        and runs as usual.

        Each op still runs on the target once and in order, only sooner, and
        with no other client's request in between.  So a caller lists only
        accesses it is about to make with nothing of its own between them: a
        write it would not have made still runs.  Nothing runs without
        :attr:`batch_op`, for fewer than two ops, or when *ops* are what is
        still to come from an earlier prefetch (a nested caller's)."""
        norm = [_batch_op(op) for op in ops]
        if len(norm) < 2:
            return
        with self.transaction_lock(), self._io_lock:
            if not self.batch_op:
                return
            q = self._prefetched
            if (q is not None and q[0] == threading.get_ident()
                    and [op for op, _ in q[1][:len(norm)]] == norm):
                return
            values = iter(self.run_batch(norm))
            self._prefetched = (threading.get_ident(),
                                [(op, next(values) if op[0] == "r" else None)
                                 for op in norm])

    def _take_prefetched(self, ops: list[tuple]) -> list[int] | None:
        """The reads of *ops* if they are what :meth:`prefetch` has next for
        this thread (taking them), else None (dropping the rest)."""
        with self._io_lock:
            q = self._prefetched
            if q is None:
                return None
            if q[0] != threading.get_ident() or [op for op, _ in q[1][:len(ops)]] != ops:
                self._prefetched = None
                return None
            taken, rest = q[1][:len(ops)], q[1][len(ops):]
            self._prefetched = (q[0], rest) if rest else None
            return [v for op, v in taken if op[0] == "r"]  # type: ignore[misc]

    def read_regs_pipelined_user1(self, addrs: List[int]) -> List[int]:
        """Read *addrs* in order, in as few ``BATCH`` requests as they fit
        (one at a time without it).  Addresses may repeat and need not be
        aligned."""
        return self.run_batch([("r", a) for a in addrs])

    def read_block(self, addr: int, words: int) -> List[int]:
        if words <= 0:
            return []
        if not 0 <= addr <= addr + 4 * (words - 1) <= 0xFFFF:
            raise ValueError(f"register block out of range: {words} words at {addr:#x}")
        out: List[int] = []
        # _io_lock too: a reconnect from another thread between two chunks
        # would put one block's words on two sessions.
        with self.transaction_lock(), self._io_lock:
            # READ_RANGE needs word alignment and stays below range_limit;
            # the rest goes one READ at a time.
            chunks = []
            while words and addr % 4 == 0 and addr + 4 <= self.range_limit:
                n = min(words, self.max_range_words, (self.range_limit - addr) // 4)
                chunks.append((addr, n))
                addr += 4 * n
                words -= n
            requests = [(OP_READ_RANGE, a, n, b"", 4 * n) for a, n in chunks]
            for values in self._run_reads(requests, lambda i, payload: _words(payload)):
                out.extend(values)
            for i in range(words):
                out.append(self.read_reg(addr + 4 * i))
        return out

    def read_window_packed(self, addr: int, words: int, sample_width: int) -> List[int]:
        """Like :meth:`read_window_block`, for whole samples of
        *sample_width* bits from *addr* on, ``W = ceil(sample_width / 32)``
        words each; but each sample's last word comes back cut to its low
        ``L = ceil((sample_width - 32 * (W - 1)) / 8)`` bytes: the bits above
        those ``8 * L`` are zero, while bits above the sample within its last
        byte come back as read (an ELA reads them as 0).  With :attr:`read_packed`, ``READ_PACKED``
        sends only those bytes, at most ``4 * max_range_words`` of them per
        request; without it, when ``L`` is 4 or when ``W`` is above 16, this
        is :meth:`read_window_block`, with the same cut."""
        per, last = packed_layout(sample_width)
        if words % per:
            raise ValueError(f"{words} words is not a whole number of "
                             f"{sample_width}-bit samples")
        if words <= 0:
            return []
        if not 0 <= addr <= addr + 4 * (words - 1) <= 0xFFFF:
            raise ValueError(f"register block out of range: {words} words at {addr:#x}")
        # The session's capabilities are read under the locks: a reconnect
        # in another thread can change them (and a new target may not pack).
        with self.transaction_lock(), self._io_lock:
            if per > MAX_PACKED_WORDS or not self.read_packed or last == 4:
                values = self.read_window_block(addr, words)
                if last < 4:
                    mask = (1 << (8 * last)) - 1
                    for i in range(per - 1, len(values), per):
                        values[i] &= mask
                return values
            param = ((per << 8) | last).to_bytes(4, "big")
            per_reply = (4 * self.max_range_words) // packed_sample_bytes(per, last)
            out: List[int] = []
            requests = []
            samples = words // per
            while samples and addr % 4 == 0 and per_reply > 0:
                n = min(samples, per_reply, (self.range_limit - addr) // (4 * per))
                if n <= 0:
                    break
                requests.append((OP_READ_PACKED, addr, n, param,
                                 packed_payload_bytes(n, per, last)))
                addr += 4 * per * n
                samples -= n
            if self.stream_read and len(requests) > 1:
                out.extend(self._stream_read(requests[0][1], sum(r[2] for r in requests),
                                             per, last, min(per_reply, MAX_STREAM_PER_PACKET)))
            else:
                for values in self._run_reads(
                        requests, lambda i, p: unpack_words(p, requests[i][2], per, last)):
                    out.extend(values)
            if samples:
                # Past range_limit (or unaligned): whole words, cut like the rest.
                out.extend(self._read_packed_tail(addr, samples, per, last))
        return out

    def _stream_read(self, addr: int, samples: int, per: int, last: int,
                     per_packet: int) -> List[int]:
        """*samples* packed samples from *addr* with one ``STREAM_READ`` of
        *per_packet* samples per packet.

        It goes out with nothing else in flight.  The packets are collected
        until none has come for :attr:`timeout`.  If none came at all, the
        same datagram goes again: the target runs it if it never arrived, or
        replays its last packet if it ran.  Packets still missing are then
        read again with ``READ_PACKED`` requests, which return the same bytes
        (the window is read again, so only for windows whose reads have no
        side effects, such as an ELA's DATA and timestamp windows)."""
        step = 4 * per * per_packet
        expect = [(addr + step * j, min(per_packet, samples - per_packet * j))
                  for j in range(-(-samples // per_packet))]
        # Each packet is unpacked as it comes, while the next is on the wire.
        got: list[list[int] | None] = [None] * len(expect)
        param = ((per << 8) | last).to_bytes(4, "big")
        with self._io_lock:
            self._prefetched = None
            sock = self._sock
            if sock is None:
                raise RuntimeError("UDP register transport is not connected")
            session = self._session_id
            seq = self._seq + 1
            datagram = encode(OP_STREAM_READ, session=session, seq=seq, addr=addr,
                              count=samples, payload=param + per_packet.to_bytes(4, "big"))
            self.stats["requests"] += 1
            try:
                self._stream_collect(sock, session, seq, addr, samples, per, last, step,
                                     expect, got, datagram)
            except ConnectionError:      # UdpStatusError too
                raise
            except BaseException:
                # Its packets could still arrive and match a later request.
                if self._sock is sock:
                    self._drop_socket()
                raise
            self._seq = seq
            missing = [expect[j] for j in range(len(expect)) if got[j] is None]
            if missing:
                self.stats["stream_recovered"] = (self.stats.get("stream_recovered", 0)
                                                  + len(missing))
                again = iter(self._run_reads(
                    [(OP_READ_PACKED, a, n, param, packed_payload_bytes(n, per, last))
                     for a, n in missing],
                    lambda i, p: unpack_words(p, missing[i][1], per, last)))
                got = [g if g is not None else next(again) for g in got]
        out: List[int] = []
        for values in got:
            out.extend(values)  # type: ignore[arg-type]
        return out

    def _stream_collect(self, sock: socket.socket, session: int, seq: int, addr: int,
                        samples: int, per: int, last: int, step: int,
                        expect: list[tuple[int, int]], got: list[list[int] | None],
                        datagram: bytes) -> None:
        """Send a ``STREAM_READ`` and fill *got* with the samples' words of
        the packets that come."""
        todo = sum(g is None for g in got)
        for attempt in range(self.retries + 1):
            if attempt:
                self.stats["retries"] += 1
            try:
                sock.settimeout(self.timeout)
                sock.send(datagram)
            except OSError as exc:
                raise self._socket_failed(sock, exc) from exc
            deadline = time.monotonic() + self.timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    sock.settimeout(left)
                    data = sock.recv(2048)
                except (TimeoutError, socket.timeout):
                    break
                except OSError as exc:
                    raise self._socket_failed(sock, exc) from exc
                try:
                    pkt = decode(data)
                except ProtocolError:
                    self.stats["stale_replies"] += 1
                    continue
                if (pkt.version != VERSION or pkt.flags != FLAG_RESPONSE
                        or pkt.opcode != OP_STREAM_READ or pkt.seq != seq
                        or pkt.session != session):
                    self.stats["stale_replies"] += 1
                    continue
                if pkt.status != Status.OK:
                    if pkt.payload or (pkt.addr, pkt.count) != (addr, samples):
                        self.stats["stale_replies"] += 1
                        continue
                    status = pkt.status
                    name = (Status(status).name if status in Status._value2member_map_
                            else hex(status))
                    if status in (Status.NO_SESSION, Status.NOT_OWNER, Status.STALE_SEQ,
                                  Status.FUTURE_SEQ, Status.SEQ_CONFLICT):
                        self._drop_socket()
                    if status in (Status.NO_SESSION, Status.NOT_OWNER):
                        raise UdpStatusError(status, f"UDP session lost: {name}")
                    raise UdpStatusError(
                        status, f"target refused STREAM_READ at {addr:#06x}: {name}")
                j, off = divmod(pkt.addr - addr, step)
                if off or not 0 <= j < len(expect) or pkt.count != expect[j][1] \
                        or got[j] is not None:
                    self.stats["stale_replies"] += 1
                    continue
                if len(pkt.payload) != packed_payload_bytes(expect[j][1], per, last):
                    self._drop_socket()
                    raise ConnectionError(
                        f"UDP stream packet of {len(pkt.payload) + HEADER_BYTES} bytes, "
                        f"expected {HEADER_BYTES + packed_payload_bytes(expect[j][1], per, last)}")
                got[j] = unpack_words(pkt.payload, expect[j][1], per, last)
                todo -= 1
                if not todo:
                    return
                deadline = time.monotonic() + self.timeout
            if any(g is not None for g in got):
                return       # it ran: what is missing is read again
        self._drop_socket()
        raise ConnectionError(
            f"no UDP reply from {self.host}:{self.port} after {self.retries + 1} tries")

    def _read_packed_tail(self, addr: int, samples: int, per: int,
                                last: int) -> List[int]:
        """*samples* samples from *addr*, one READ per word, each sample's
        last word cut to *last* bytes (the part of a packed read that
        ``READ_PACKED`` cannot reach)."""
        mask = (1 << (8 * last)) - 1
        out = []
        for i in range(samples * per):
            value = self.read_reg(addr + 4 * i)
            out.append(value & mask if i % per == per - 1 else value)
        return out

    def _run_reads(self, requests: list[tuple[int, int, int, bytes, int]],
                   convert: Callable[[int, bytes], Any] | None = None) -> list[Any]:
        """The reply payloads of *requests*, ``(opcode, addr, count, payload,
        reply payload bytes)`` each: in flight up to :attr:`window` at a time
        when there are several, else one after another.  With *convert*,
        ``convert(i, payload)`` of each instead, taken as request *i*'s reply
        comes (while later ones are still on the wire)."""
        if len(requests) > 1 and self.window > 1:
            return self._read_ranges(requests, convert)
        out = []
        for i, (op, a, n, p, b) in enumerate(requests):
            payload = self._request(op, addr=a, count=n, payload=p,
                                    reply_bytes=HEADER_BYTES + b).payload
            out.append(convert(i, payload) if convert else payload)
        return out

    def _read_ranges(self, requests: list[tuple[int, int, int, bytes, int]],
                     convert: Callable[[int, bytes], Any] | None = None) -> list[Any]:
        """Run each read of *requests* (as :meth:`_run_reads` takes them), up
        to :attr:`window` at a time, and return their reply payloads (with
        *convert*, as :meth:`_run_reads` converts them).

        Request *i* has seq ``base + 1 + i``; replies are matched by seq.  The
        target runs requests strictly in order and refuses one that comes
        before its predecessor (FUTURE_SEQ), so a loss is repaired by sending
        again, in order, every request still unanswered: requests the target
        already ran replay from its reply cache, the others run.  A request is
        resent at once when a reply shows that one before it was lost, and
        after the timeout otherwise."""
        with self._io_lock:
            self._prefetched = None
            sock = self._sock
            if sock is None:
                raise RuntimeError("UDP register transport is not connected")
            session = self._session_id
            base = self._seq
            n = len(requests)
            datagrams = [encode(op, session=session, seq=base + 1 + i,
                                addr=a, count=c, payload=p)
                         for i, (op, a, c, p, _) in enumerate(requests)]
            results: list[Any] = [None] * n
            sent_at = [0.0] * n
            # Send order: a fresh request takes the next number, a resend round
            # one number for all its requests, so the round's own late
            # refusals do not start another.  (Not the clock: on some hosts
            # it ticks too coarsely to order a burst.)
            order = [0] * n
            rounds = [0]
            timeouts = [0] * n
            low = 0          # requests below low are answered
            sent = 0         # requests below sent went out at least once
            late = 0         # datagrams taken since low's deadline passed

            def send(j: int, number: int) -> None:
                sent_at[j] = time.monotonic()
                order[j] = number
                try:
                    # The last recv left its remaining time (or 0) as the timeout.
                    sock.settimeout(self.timeout)
                    sock.send(datagrams[j])
                except OSError as exc:
                    raise self._socket_failed(sock, exc) from exc

            def resend(lo: int, hi: int) -> None:
                nonlocal late
                late = 0     # a new deadline for low
                rounds[0] += 1
                for j in range(lo, hi):
                    if results[j] is None:
                        self.stats["retries"] += 1
                        send(j, rounds[0])

            def lost_before(i: int) -> bool:
                # A request before i, sent before i was, is still unanswered
                # although i was answered: it or its reply was lost (the link
                # does not reorder).  One sent after i is still on its way.
                return any(results[j] is None and order[j] < order[i]
                           for j in range(low, i))

            try:
                while low < n:
                    while sent < n and sent < low + self.window:
                        self.stats["requests"] += 1
                        rounds[0] += 1
                        send(sent, rounds[0])
                        sent += 1
                    # A deadline that passed while the window was being filled
                    # still takes what has already arrived (timeout 0: no
                    # wait), but only a window's worth or so: a stream of
                    # stale datagrams must not hold off the resend forever.
                    left = sent_at[low] + self.timeout - time.monotonic()
                    data = None
                    if left > 0 or late <= 2 * self.window:
                        try:
                            sock.settimeout(max(left, 0.0))
                            data = sock.recv(2048)
                        except (TimeoutError, socket.timeout, BlockingIOError):
                            pass
                        except OSError as exc:
                            raise self._socket_failed(sock, exc) from exc
                    if data is None:
                        if sent_at[low] + self.timeout > time.monotonic():
                            continue
                        timeouts[low] += 1
                        if timeouts[low] > self.retries:
                            self._drop_socket()
                            raise ConnectionError(
                                f"no UDP reply from {self.host}:{self.port} after "
                                f"{self.retries + 1} tries") from None
                        resend(low, sent)
                        continue
                    if left <= 0:
                        late += 1
                    try:
                        pkt = decode(data)
                    except ProtocolError:
                        self.stats["stale_replies"] += 1
                        continue
                    i = pkt.seq - base - 1
                    if (pkt.version != VERSION or pkt.flags != FLAG_RESPONSE
                            or pkt.session != session
                            or not low <= i < sent or results[i] is not None
                            or (pkt.opcode, pkt.addr, pkt.count) != requests[i][:3]
                            or (pkt.status != Status.OK and pkt.payload)):
                        self.stats["stale_replies"] += 1
                        continue
                    status = pkt.status
                    if status == Status.OK:
                        if len(pkt.payload) != requests[i][4]:
                            self._drop_socket()
                            raise ConnectionError(
                                f"UDP reply of {len(pkt.payload) + HEADER_BYTES} bytes, "
                                f"expected {HEADER_BYTES + requests[i][4]}")
                        results[i] = (convert(i, pkt.payload) if convert
                                      else pkt.payload)
                        if i == low:
                            while low < n and results[low] is not None:
                                low += 1
                            late = 0
                        elif lost_before(i):
                            resend(low, i)
                        continue
                    if status == Status.FUTURE_SEQ:
                        # A request before i had not reached the target when
                        # i did.
                        if lost_before(i):
                            resend(low, sent)
                        continue
                    self._drop_socket()
                    if status in (Status.NO_SESSION, Status.NOT_OWNER):
                        raise UdpStatusError(status,
                                             f"UDP session lost: {Status(status).name}")
                    name = (Status(status).name if status in Status._value2member_map_
                            else hex(status))
                    op_name = "READ_PACKED" if requests[i][0] == OP_READ_PACKED else "READ_RANGE"
                    raise UdpStatusError(
                        status, f"target refused {op_name} at {requests[i][1]:#06x}: {name}")
                self._seq = base + n
            except BaseException:
                # Requests past base went out and the target may have run
                # them, so base is no longer the seq to continue from, and
                # their replies could still arrive.  Only a new session is safe.
                if self._sock is sock:
                    self._drop_socket()
                raise
            return results  # type: ignore[return-value]
