#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Write the stimulus and expected replies for tb/fcapz_udp_reg_iface_tb.sv.

The expected replies come from the software responder (host/fcapz/udp_responder.py),
which is the reference model of the protocol, so the testbench shares no CRC or
checksum code with the RTL.

    python tb/gen_udp_reg_vectors.py OUT.hex [--window N] [--no-packed]
        [--no-batch] [--no-stream]

*--window* must match the testbench's WINDOW parameter (default 4),
*--no-packed* a testbench built with PACKED_EN=0 (which has no STREAM_READ
either), and *--no-batch* and *--no-stream* one built with BATCH_EN=0 or
STREAM_EN=0.

Record format, one byte per line in hex (see the testbench):
  01 REQ     ep opts dst_port[2] udp_len[2] len[2] data...
             ep: bits 3:0 pick the IP and port, the whole byte the MAC
             opts: bit0 rx_err, bit1 broadcast, bit2 sent without waiting for
             the adapter to go idle, bit3 also no idle clock after the
             datagram before
  02 REPLY   ep len[2] sum[2] data...   next reply in order, sent to ep (a
                                      STREAM_READ has one per packet)
  03 NOREPLY                          no reply within a while
  04 BUS     wr[2] rd[2]              register pulses since the last BUS
  05 WAIT    cycles[4]
  06 RESET
  07 STALL   on                       on=1: hold tx_ready low; 0: release
  FF END
"""

from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))

from fcapz.udp_responder import UdpRegisterResponder  # noqa: E402
from fcapz.udp_transport import (  # noqa: E402
    DEFAULT_PORT, FLAG_TAKEOVER, OP_BATCH, OP_CLOSE, OP_OPEN, OP_READ, OP_READ_PACKED,
    OP_READ_RANGE, OP_STREAM_READ, OP_WRITE, encode,
)

# Must match the testbench.
FORCED_CYCLE_COUNT = 0x89AB_CDEF  # the RTL count is 32 bits
SESSION_TIMEOUT = 50_000
MAX_RANGE_WORDS = 360
RANGE_LIMIT = 0xF000
ENDPOINTS = [(f"192.168.137.{1 + k}", 50000 + k) for k in range(4)]  # by ep & 0xF


def init_word(index: int) -> int:
    return (index * 0x9E3779B1 + 0x12345) & 0xFFFF_FFFF


class TbRegisters:
    """The testbench's register model: 16384 words; the address's low two bits
    are XORed into the top of a read so an unaligned read is visible."""

    def __init__(self) -> None:
        self.mem = [init_word(i) for i in range(16384)]
        self.reads = 0
        self.writes = 0

    def read(self, addr: int) -> int:
        self.reads += 1
        return self.mem[addr >> 2] ^ ((addr & 3) << 30)

    def write(self, addr: int, value: int) -> None:
        self.writes += 1
        self.mem[addr >> 2] = value & 0xFFFF_FFFF


def fold_sum(data: bytes) -> int:
    s = sum(int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return s


class Gen:
    def __init__(self, window: int = 4, packed: bool = True, batch: bool = True,
                 stream: bool = True) -> None:
        self.window = window
        self.packed_en = packed
        self.batch_en = batch
        self.stream_en = stream and packed
        self.out: list[int] = []
        self.clock = 0
        self.regs = TbRegisters()
        self.resp = self.new_responder()
        self.bus_wr = 0
        self.bus_rd = 0
        self.seq = {}   # per endpoint: last committed seq
        self.session = {}

    def new_responder(self) -> UdpRegisterResponder:
        return UdpRegisterResponder(
            self.regs, max_range_words=MAX_RANGE_WORDS, range_limit=RANGE_LIMIT,
            session_timeout=SESSION_TIMEOUT, clock=lambda: self.clock,
            session_id=lambda nonce: FORCED_CYCLE_COUNT ^ nonce, window=self.window,
            read_packed=self.packed_en, batch=self.batch_en, stream=self.stream_en)

    def u16(self, v: int) -> None:
        self.out += [(v >> 8) & 0xFF, v & 0xFF]

    def send(self, ep: int, data: bytes, *, err: bool = False, bcast: bool = False,
             nowait: bool = False, b2b: bool = False, dropped: bool = False,
             dst_port: int = DEFAULT_PORT, udp_len: int | None = None,
             defer: bool = False) -> bytes | list[bytes] | None:
        """Send one datagram; record the expected reply (or silence): a list
        of them for a STREAM_READ of several packets.

        *nowait* sends it without waiting for earlier requests to finish, and
        *b2b* right behind the datagram before; *dropped* says it arrives to a
        full request queue.  With *defer* the caller records the reply later,
        in order, with its endpoint."""
        udp_len = len(data) + 8 if udp_len is None else udp_len
        nowait = nowait or b2b
        self.out += [0x01, ep, (err << 0) | (bcast << 1) | (nowait << 2) | (b2b << 3)]
        self.u16(dst_port)
        self.u16(udp_len)
        self.u16(len(data))
        self.out += list(data)
        if err or dropped or udp_len != len(data) + 8:
            reply = None
        else:
            replies = self.resp.handle_all(data, ENDPOINTS[ep & 0xF], dst_port=dst_port,
                                           broadcast=bcast)
            reply = None if not replies else replies[0] if len(replies) == 1 else replies
        if not defer:
            self.expect(reply, ep)
        return reply

    def expect(self, reply: bytes | list[bytes] | None, ep: int = 0) -> None:
        if reply is None:
            self.out.append(0x03)
        else:
            for one in reply if isinstance(reply, list) else [reply]:
                self.out += [0x02, ep]
                self.u16(len(one))
                self.u16(fold_sum(one))
                self.out += list(one)
        self.bus()

    def bus(self) -> None:
        wr, rd = self.regs.writes - self.bus_wr, self.regs.reads - self.bus_rd
        self.bus_wr, self.bus_rd = self.regs.writes, self.regs.reads
        self.out.append(0x04)
        self.u16(wr)
        self.u16(rd)

    def wait(self, cycles: int) -> None:
        self.out.append(0x05)
        self.out += list(cycles.to_bytes(4, "big"))
        self.clock += cycles

    def stall(self, on: bool) -> None:
        self.out += [0x07, int(on)]

    def reset(self) -> None:
        self.out.append(0x06)
        self.resp = self.new_responder()

    def reset_during(self, ep: int, pkt: bytes, cycles: int) -> None:
        """Send *pkt* with a reset *cycles* clocks after its first byte.  It must
        leave no reply and no register activity after the reset, and no
        session (pkt must not write: whether it ran is unknown)."""
        self.out.append(0x08)
        self.out += list(cycles.to_bytes(4, "big"))
        self.stall(True)                 # a reply may wait, not escape
        self.send(ep, pkt, dropped=True, defer=True)
        self.wait(cycles + 1000)
        self.stall(False)
        self.expect(None)
        self.resp = self.new_responder()

    # ---- protocol helpers ----

    def open(self, ep: int, nonce: int, *, takeover: bool = False) -> bytes | None:
        pkt = encode(OP_OPEN, flags=FLAG_TAKEOVER if takeover else 0,
                     payload=nonce.to_bytes(8, "big"))
        reply = self.send(ep, pkt)
        if reply and reply[7] == 0:
            self.session[ep] = int.from_bytes(reply[8:16], "big")
            self.seq[ep] = 0
        return reply

    def req(self, ep: int, opcode: int, addr: int = 0, count: int = 0, payload: bytes = b"",
            *, seq: int | None = None, session: int | None = None, **kw) -> bytes:
        s = self.seq.get(ep, 0) + 1 if seq is None else seq
        sess = self.session.get(ep, 0) if session is None else session
        return encode(opcode, session=sess, seq=s, addr=addr, count=count, payload=payload)

    def preq(self, ep: int, addr: int, count: int, words: int, last: int,
               param: int | None = None, **kw) -> bytes:
        """A READ_PACKED request: *count* samples of *words* words, the last
        sending *last* bytes (or the raw payload word *param*)."""
        if param is None:
            param = (words << 8) | last
        return self.req(ep, OP_READ_PACKED, addr, count, param.to_bytes(4, "big"), **kw)

    def breq(self, ep: int, ops: list[tuple], count: int | None = None,
             addr: int = 0, **kw) -> bytes:
        """A BATCH request: ops are ("r", addr) or ("w", addr, value), or a raw
        payload word as ("raw", word)."""
        words = []
        for op in ops:
            if op[0] == "r":
                words.append((OP_READ << 24) | op[1])
            elif op[0] == "w":
                words += [(OP_WRITE << 24) | op[1], op[2]]
            else:
                words.append(op[1])
        n = sum(op[0] != "raw" for op in ops) if count is None else count
        payload = b"".join(w.to_bytes(4, "big") for w in words)
        return self.req(ep, OP_BATCH, addr, n, payload, **kw)

    def sreq(self, ep: int, addr: int, count: int, words: int, last: int, per: int,
             param: int | None = None, **kw) -> bytes:
        """A STREAM_READ request: *count* samples in packets of *per*."""
        if param is None:
            param = (words << 8) | last
        return self.req(ep, OP_STREAM_READ, addr, count,
                        param.to_bytes(4, "big") + per.to_bytes(4, "big"), **kw)

    def run(self, ep: int, pkt: bytes, **kw) -> bytes | list[bytes] | None:
        reply = self.send(ep, pkt, **kw)
        last = reply[-1] if isinstance(reply, list) else reply
        if last and last[7] == 0 and last[5] != OP_OPEN:
            self.seq[ep] = int.from_bytes(pkt[16:24], "big")
        return reply

    def end(self) -> list[int]:
        return self.out + [0xFF]


def build(window: int = 4, packed: bool = True, batch: bool = True,
          stream: bool = True) -> list[int]:
    g = Gen(window, packed, batch, stream)
    rnd = random.Random(2026)
    A, B, C = 0, 1, 2

    # Nothing works before OPEN.
    g.run(A, g.req(A, OP_READ, 0x0100, 1, seq=1, session=0))

    g.open(A, 0x1111_2222_3333_4444)
    g.open(A, 0x1111_2222_3333_4444)             # retried OPEN: replayed
    g.open(B, 0x5555_6666_7777_8888)             # BUSY

    # Reads, writes, unaligned read, ranges.
    g.run(A, g.req(A, OP_READ, 0xF001, 1))
    g.run(A, g.req(A, OP_WRITE, 0x0104, 1, (0xDEADBEEF).to_bytes(4, "big")))
    g.run(A, g.req(A, OP_READ, 0x0104, 1))
    for count in (1, 2, 7, 64, 359, 360):
        g.run(A, g.req(A, OP_READ_RANGE, 0x0100 + 4 * rnd.randrange(64), count))
    g.run(A, g.req(A, OP_READ_RANGE, 0xF000 - 4 * 360, 360))   # ends exactly at the limit

    # Range errors.
    for addr, count in ((0x0100, 0), (0x0100, 361), (0x0102, 4), (0xEFFC, 2),
                        (0xF000, 1), (0xFFFC, 2)):
        g.run(A, g.req(A, OP_READ_RANGE, addr, count))
    g.run(A, g.req(A, OP_READ, 0x0100, 2))
    g.run(A, g.req(A, OP_WRITE, 0x0100, 0, bytes(4)))
    g.run(A, g.req(A, OP_CLOSE, 4, 0))

    # READ_PACKED: every last-word length, one to sixteen words per sample,
    # one sample, odd counts, and replies of exactly 1440 bytes.  (BAD_OPCODE
    # throughout on a PACKED_EN=0 build.)
    for words, last, counts in ((1, 1, (1, 3, 1440)), (1, 2, (1, 5, 719, 720)),
                                (1, 3, (1, 7, 480)), (1, 4, (1, 360)),
                                (2, 1, (1, 2, 288)), (2, 2, (3,)), (3, 1, (1, 160)),
                                (3, 3, (101,)), (16, 4, (22,)), (16, 1, (1, 23))):
        for count in counts:
            addr = 4 * rnd.randrange(0x0040, 0x3C00 - count * words)
            g.run(A, g.preq(A, addr, count, words, last))
    g.run(A, g.preq(A, 0xF000 - 8 * 90, 90, 2, 2))      # ends exactly at the limit
    for addr, count, words, last, param in (
            (0x0100, 0, 1, 2, None),            # no samples
            (0x0102, 4, 1, 2, None),            # unaligned
            (0x0100, 4, 0, 2, None),            # no words per sample
            (0x0100, 4, 17, 2, None),           # more than 16
            (0x0100, 4, 1, 0, None),            # no bytes of the last word
            (0x0100, 4, 1, 5, None),            # more than 4
            (0x0100, 4, 1, 2, 0x0001_0102),     # a reserved bit
            (0x0100, 4, 1, 2, 0x8000_0102),     # the top reserved bit
            (0x0100, 4, 0x81, 2, None),         # words per sample above 5 bits
            (0x0100, 4, 1, 0x82, None),         # last-word length above 3 bits
            (0x0100, 721, 1, 2, None),          # 1442 bytes
            (0x0100, 0x0800, 1, 1, None),       # a count above 11 bits
            (0x0100, 0x8001, 1, 1, None),       # its top bit
            (0x0100, 0x0821, 16, 4, None),      # a product past 16 bits
            (0xEFF0, 3, 2, 4, None),            # crosses 0xF000
            (0xFFF8, 1, 16, 4, None),           # past the top of the address space
    ):
        g.run(A, g.preq(A, addr, count, words, last, param))
    g.run(A, encode(OP_READ_PACKED, session=g.session[A], seq=g.seq[A] + 1, addr=0x100,
                    count=4))                   # no payload
    # A cached READ_PACKED reply replays in full.
    rp = g.preq(A, 0x0200, 333, 1, 3)
    g.run(A, rp)
    g.send(A, rp)

    # BATCH: writes and reads in order, unaligned reads, the largest list
    # (50 reads, 25 writes), a replay that runs nothing, and every malformed
    # list.  (BAD_OPCODE throughout on a BATCH_EN=0 build.)
    g.run(A, g.breq(A, [("w", 0x0120, 0x1111_0001), ("r", 0x0120), ("r", 0xF001),
                        ("w", 0x0124, 0x2222_0002), ("w", 0x0120, 0x3333_0003),
                        ("r", 0x0124), ("r", 0x0120), ("r", 0x0123)]))
    g.run(A, g.breq(A, [("r", 4 * rnd.randrange(0x3C00)) for _ in range(50)]))
    g.run(A, g.breq(A, [("w", 0x0200 + 4 * k, 0x5000_0000 + k) for k in range(25)]))
    g.run(A, g.breq(A, [("r", 0x0200 + 4 * k) for k in range(25)]))
    g.run(A, g.breq(A, [("w", 0x0130, 0xCAFE_0001)]))                 # a write alone
    bp = g.breq(A, [("w", 0x0134, 0x0BAD_0001), ("r", 0x0134), ("w", 0x0134, 0x0BAD_0002)])
    g.run(A, bp)
    g.send(A, bp)                                  # replayed: no write runs again
    g.run(A, g.req(A, OP_READ, 0x0134, 1))
    for ops, count, addr in (
            ([("r", 0x0100)], 2, 0),                             # count too big
            ([("r", 0x0100), ("r", 0x0104)], 1, 0),              # too small
            ([("r", 0x0100)], 1, 4),                             # addr not 0
            ([("raw", 0x1200_0100)], 1, 0),                      # a READ_RANGE op
            ([("raw", 0x1001_0100)], 1, 0),                      # a reserved bit
            ([("raw", 0x1080_0100)], 1, 0),                      # its top one
            ([("r", 0x0100), ("raw", (OP_WRITE << 24) | 0x0100)], 2, 0),  # no data
            ([("w", 0x0100, 1), ("raw", 0x0000_0000)], 2, 0),    # kind 0
    ):
        writes = g.regs.writes
        g.run(A, g.breq(A, ops, count, addr))
        assert g.regs.writes == writes
    for n in (33, 34, 35, 37, 233, 236, 300):        # lengths not a whole list
        g.run(A, encode(OP_BATCH, session=g.session[A], seq=g.seq[A] + 1, count=1,
                        payload=bytes(n - 32)))

    # STREAM_READ: one packet, several (the last one short, or full), wide
    # samples, whole words, a stream that ends exactly at the range limit,
    # a retry that replays only the last packet, and every range error.
    # (BAD_OPCODE throughout without it.)
    for addr, count, words, last, per in (
            (0x0400, 10, 1, 2, 720), (0x0400, 3000, 1, 2, 720), (0x0800, 2880, 1, 2, 720),
            (0x1000, 700, 3, 1, 160), (0x2000, 1000, 1, 4, 360), (0x0100, 37, 1, 1, 5),
            (0x0300, 9, 16, 4, 1)):
        g.run(A, g.sreq(A, addr, count, words, last, per))
    g.run(A, g.sreq(A, 0xF000 - 8 * 500, 500, 2, 2, 100))
    sp = g.sreq(A, 0x0600, 1500, 1, 3, 480)
    g.run(A, sp)
    g.send(A, sp)
    for addr, count, words, last, per, param in (
            (0x0100, 10, 1, 2, 0, None),          # no samples per packet
            (0x0100, 10, 1, 2, 0x800, None),      # 2048 per packet
            (0x0100, 10, 1, 2, 0x10005, None),    # a reserved bit of that word
            (0x0100, 10, 1, 2, 721, None),        # a packet of 1442 bytes
            (0x0100, 0, 1, 2, 10, None),          # no samples
            (0x0102, 10, 1, 2, 10, None),         # unaligned
            (0x0100, 10, 0, 2, 10, None),         # no words per sample
            (0x0100, 10, 1, 5, 10, None),         # more than 4 bytes
            (0x0100, 10, 1, 2, 10, 0x0100_0102),  # a reserved bit
            (0xEF00, 0x41, 1, 4, 10, None),       # crosses 0xF000
            (0x0100, 0xFFFF, 16, 4, 10, None),    # far past it
    ):
        g.run(A, g.sreq(A, addr, count, words, last, per, param))
    g.run(A, encode(OP_STREAM_READ, session=g.session[A], seq=g.seq[A] + 1, addr=0x100,
                    count=4, payload=bytes(4)))   # a short payload

    # A BATCH and a STREAM_READ in a window of back-to-back requests: each
    # waits its turn, and the stream's packets come out before the next reply.
    if g.batch_en and g.stream_en:
        first = g.seq[A] + 1
        pkts = [g.breq(A, [("w", 0x0140, 0xB000_0001), ("r", 0x0140)], seq=first),
                g.sreq(A, 0x0400, 1500, 1, 2, 720, seq=first + 1),
                g.req(A, OP_READ_RANGE, 0x0140, 4, seq=first + 2)][:max(g.window, 1)]
        replies = [g.send(A, p, nowait=k > 0, defer=True) for k, p in enumerate(pkts)]
        g.seq[A] += len(pkts)
        for r in replies:
            g.expect(r, A)
        # With transmit stalled, a stream fills both stream buffers, then
        # waits for them; released, every packet comes out in order.
        g.stall(True)
        sp = g.sreq(A, 0x0400, 5000, 1, 2, 720)
        rep = g.send(A, sp, defer=True)
        g.seq[A] += 1
        g.wait(20_000)
        g.stall(False)
        g.expect(rep, A)

    # Header errors.
    pkt = bytearray(g.req(A, OP_READ, 0x0100, 1))
    g.run(A, encode(OP_READ, version=2, session=g.session[A], seq=g.seq[A] + 1,
                    addr=0x100, count=1))
    g.run(A, encode(OP_READ, flags=0x01, session=g.session[A], seq=g.seq[A] + 1,
                    addr=0x100, count=1))
    g.run(A, encode(OP_READ, flags=FLAG_TAKEOVER, session=g.session[A],
                    seq=g.seq[A] + 1, addr=0x100, count=1))
    g.run(A, encode(0x13, session=g.session[A], seq=g.seq[A] + 1))   # a BATCH with no ops
    g.run(A, encode(0x15, session=g.session[A], seq=g.seq[A] + 1))   # an unknown opcode
    g.run(A, encode(0x21, session=g.session[A], seq=g.seq[A] + 1))   # STREAM_RECOVER
    g.run(A, encode(OP_READ, session=g.session[A], seq=g.seq[A] + 1, addr=0x100,
                    count=1, payload=bytes(4)))          # too long, valid CRC
    g.run(A, encode(OP_OPEN, addr=4, payload=bytes(8)))  # OPEN with addr
    # A request status other than 0, and an OPEN with a session or seq: refused,
    # whatever the responder says, and nothing reaches the bus.
    for pkt_bad, want in (
            (encode(OP_WRITE, status=1, session=g.session[A], seq=g.seq[A] + 1,
                    addr=0x0104, count=1, payload=(0x0BAD).to_bytes(4, "big")), 0x02),
            (encode(OP_OPEN, session=1, payload=bytes(8)), 0x04),
            (encode(OP_OPEN, seq=7, payload=bytes(8)), 0x04)):
        writes = g.regs.writes
        reply = g.run(A, pkt_bad)
        assert reply is not None and reply[7] == want and g.regs.writes == writes

    # Silent drops: bad CRC, magic, port, broadcast, rx_err, UDP length,
    # oversize, and every truncation of a request.
    bad = bytearray(pkt)
    bad[29] ^= 1
    g.send(A, bytes(bad))
    bad = bytearray(pkt)
    bad[0] ^= 0x20
    g.send(A, bytes(bad))
    g.send(A, bytes(pkt), dst_port=DEFAULT_PORT + 1)
    g.send(A, bytes(pkt), bcast=True)
    g.send(A, bytes(pkt), err=True)
    g.send(A, bytes(pkt), udp_len=len(pkt) + 9)
    g.send(A, encode(OP_READ, session=g.session[A], seq=g.seq[A] + 1, addr=0x100,
                     count=1, payload=bytes(1441)))      # 1473 bytes
    wpkt = g.req(A, OP_WRITE, 0x0108, 1, (0x0BADF00D).to_bytes(4, "big"))
    for n in range(1, len(wpkt)):
        g.send(A, wpkt[:n])
    # A datagram that fails its checks takes no request queue slot, even for
    # the clock it is being checked: one right behind it still gets in.
    bad = bytearray(g.req(A, OP_READ, 0x0100, 1))
    bad[29] ^= 1
    g.send(A, bytes(bad), defer=True)
    g.run(A, g.req(A, OP_READ, 0x0100, 1), b2b=True)

    # Exactly once: the write's reply is "lost" and the write retried; a
    # stray packet from another endpoint in between must not spoil the cache.
    g.run(A, wpkt)
    g.send(B, g.req(B, OP_READ, 0x0100, 1, seq=1, session=g.session[A]))  # NOT_OWNER
    g.send(A, wpkt)                                        # replay, no second write
    g.send(A, wpkt)
    g.run(A, g.req(A, OP_READ, 0x0108, 1))
    # A retry from another MAC (same IP and port) is replayed to that MAC.
    # With transmit stalled, the original reply of r2 is still queued when
    # its retry comes: it goes to the new MAC too, unless WINDOW=1 made r2
    # wait for r1's slot and so run after the stall.
    A2 = A | 0x10
    r1 = g.req(A, OP_READ, 0x0100, 1)
    g.run(A, r1)
    g.send(A2, r1)
    g.stall(True)
    r1 = g.req(A, OP_READ, 0x0104, 1)
    rep1 = g.send(A, r1, defer=True)
    g.seq[A] += 1
    g.wait(64)
    r2 = g.req(A, OP_WRITE, 0x011C, 1, (0x600D_0002).to_bytes(4, "big"))
    rep2 = g.send(A, r2, nowait=True, defer=True)
    g.seq[A] += 1
    g.wait(64)
    rep2b = g.send(A2, r2, nowait=True, defer=True)
    g.wait(64)
    g.stall(False)
    g.expect(rep1, A)
    g.expect(rep2, A if g.window == 1 else A2)
    g.expect(rep2b, A2)
    # A replay rewrites its slot's MAC words, which the transmitter must not
    # be reading at that moment: release the stall, then send the retry of
    # the queued reply at offsets that sweep its destination read.  (The
    # testbench fails on a rewrite during that read; same MAC, so the
    # replies do not depend on the timing.)
    for d in range(100, 400, 2):
        g.stall(True)
        ra = g.req(A, OP_READ_RANGE, 0x0200, 64)
        rep_a = g.send(A, ra, defer=True)
        g.seq[A] += 1
        g.wait(64)
        rb = g.req(A, OP_READ, 0x0104, 1)
        rep_b = g.send(A, rb, nowait=True, defer=True)
        g.seq[A] += 1
        g.wait(600)   # the engine has taken rb (WINDOW=1 queues one request)
        g.stall(False)
        g.wait(d)
        rep_b2 = g.send(A, rb, nowait=True, defer=True)
        g.expect(rep_a, A)
        g.expect(rep_b, A)
        g.expect(rep_b2, A)

    # Old duplicates and conflicts.
    old = g.req(A, OP_WRITE, 0x010C, 1, (1).to_bytes(4, "big"))
    g.run(A, old)
    for _ in range(3):
        g.run(A, g.req(A, OP_READ, 0x0100, 1))
    g.send(A, old)                                          # STALE_SEQ, no write
    g.send(A, g.req(A, OP_READ, 0x0104, 1, seq=g.seq[A]))   # SEQ_CONFLICT
    g.send(A, g.req(A, OP_READ, 0x0104, 1, seq=g.seq[A] + 2))  # FUTURE_SEQ
    g.send(A, g.req(A, OP_READ, 0x0104, 1, seq=0))          # STALE_SEQ
    g.send(A, g.req(A, OP_READ, 0x0104, 1, session=g.session[A] ^ 1))  # NO_SESSION
    # A cached READ_RANGE reply replays in full.
    rr = g.req(A, OP_READ_RANGE, 0x0200, 100)
    g.run(A, rr)
    g.send(A, rr)

    # A request that arrives while the adapter is busy waits its turn.  (The
    # wait lets the engine take the first one, so it also holds at WINDOW=1.)
    big = g.req(A, OP_READ_RANGE, 0x0400, 360)
    reply_big = g.send(A, big, defer=True)
    g.seq[A] += 1
    g.wait(64)
    wr = g.send(A, g.req(A, OP_WRITE, 0x0110, 1, bytes(4)), nowait=True, defer=True)
    g.seq[A] += 1
    g.expect(reply_big, A)
    g.expect(wr, A)
    g.run(A, g.req(A, OP_READ, 0x0110, 1))

    # A full window sent back to back is answered in order (READ_PACKED and
    # READ_RANGE in turn, when READ_PACKED runs).
    first = g.seq[A] + 1

    def packed_in_window(k: int) -> bytes:
        words, last = 1 + k % 3, 1 + k % 4
        count = min(1 + 91 * k, 1440 // (4 * (words - 1) + last))   # one full reply at most
        return g.preq(A, 0x0300 + 64 * k, count, words, last, seq=first + k)

    window_pkts = [packed_in_window(k) if k % 2 and g.packed_en else
                   g.req(A, OP_READ_RANGE, 0x0300 + 64 * k, 1 + 37 * k, seq=first + k)
                   for k in range(g.window)]
    replies = [g.send(A, p, nowait=k > 0, defer=True) for k, p in enumerate(window_pkts)]
    # Every request of the window must run, or what follows (replays, the
    # stale and conflicting seqs, the lost request) tests error replies.
    assert all(r is not None and r[7] == 0 for r in replies), \
        [None if r is None else r[7] for r in replies]
    g.seq[A] += g.window
    for r in replies:
        g.expect(r, A)
    # Every reply in the window replays; the one before it is stale.
    for p in reversed(window_pkts):
        g.send(A, p)
    g.send(A, g.req(A, OP_READ, 0x0100, 1, seq=first - 1))      # STALE_SEQ
    g.send(A, g.req(A, OP_READ, 0x0104, 1, seq=first))          # SEQ_CONFLICT
    # A request lost in flight: the one after it is refused (FUTURE_SEQ), and
    # both run when resent in order.
    lost = g.req(A, OP_WRITE, 0x0118, 1, (0x5A5A0001).to_bytes(4, "big"))
    after = g.req(A, OP_READ, 0x0118, 1, seq=g.seq[A] + 2)
    g.send(A, after)
    g.run(A, lost)
    g.run(A, after)

    # With transmit stalled, requests queue until the request queue is full;
    # the rest are dropped whole.  Held: min(WINDOW, 5) replies in transmit
    # (a request for a slot still waiting to be sent, or a full transmit
    # queue, stops the engine), the request in the engine, WINDOW queued.
    held = min(g.window, 5) + 1 + g.window
    g.stall(True)
    burst = [g.req(A, OP_READ, 0x0100 + 4 * (k % 8), 1, seq=g.seq[A] + 1 + k)
             for k in range(held + 2)]
    replies = []
    for k, p in enumerate(burst):
        replies.append(g.send(A, p, nowait=k > 0, dropped=k >= held, defer=True))
        g.wait(64)    # time for the engine to take it, if it can
    g.stall(False)
    for r in replies[:held]:
        g.expect(r, A)
    g.expect(None)
    g.seq[A] += held
    g.run(A, g.req(A, OP_READ, 0x0100, 1))

    # TAKEOVER while the owner's read is still running: each reply goes to
    # the endpoint that asked for it.
    big = g.req(A, OP_READ_RANGE, 0x0400, 360)
    reply_big = g.send(A, big, defer=True)
    g.wait(64)
    tko = g.send(B, encode(OP_OPEN, flags=FLAG_TAKEOVER,
                           payload=(0x9999_AAAA_BBBB_CCCC).to_bytes(8, "big")),
                 nowait=True, defer=True)
    g.session[B] = int.from_bytes(tko[8:16], "big")
    g.seq[B] = 0
    g.expect(reply_big, A)
    g.expect(tko, B)
    # The old owner's view.
    g.send(A, g.req(A, OP_READ, 0x0100, 1))                 # NO_SESSION
    g.run(B, g.req(B, OP_WRITE, 0x0114, 1, (7).to_bytes(4, "big")))

    # Session timeout lets another endpoint OPEN.
    g.open(C, 0x0101_0202_0303_0404)                        # BUSY
    g.wait(SESSION_TIMEOUT + 10_000)
    g.open(C, 0x0101_0202_0303_0404)
    g.run(C, g.req(C, OP_READ, 0x0114, 1))

    # CLOSE, then a retried CLOSE gets NO_SESSION.
    close = g.req(C, OP_CLOSE)
    g.run(C, close)
    g.send(C, close)

    # Reset clears the session.
    g.open(A, 0x4242_4242_4242_4242)
    g.reset()
    g.run(A, g.req(A, OP_READ, 0x0100, 1))                  # NO_SESSION
    g.open(A, 0x4343_4343_4343_4343)
    g.run(A, g.req(A, OP_READ_RANGE, 0x0100, 360))

    # A reset part way through a request: while it arrives (the rest comes
    # after the reset), while its 360 reads run, and while its reply waits
    # for the transmitter.  Nothing of it may come out afterwards.
    for i, cycles in enumerate((0, 3, 40, 110, 400, 1200, 3000)):
        g.open(A, 0x5151_0000_0000_0000 + i)
        g.reset_during(A, g.req(A, OP_READ_RANGE, 0x0100, 360), cycles)
        g.run(A, g.req(A, OP_READ, 0x0100, 1))              # NO_SESSION
        g.open(A, 0x5252_0000_0000_0000 + i)
        g.run(A, g.req(A, OP_READ_RANGE, 0x0200, 8))
    # The same while a READ_PACKED packs its bytes (refused at once without it).
    for i, cycles in enumerate((90, 1500, 5000) if g.packed_en else ()):
        g.open(A, 0x5353_0000_0000_0000 + i)
        g.reset_during(A, g.preq(A, 0x0100, 1440, 1, 1), cycles)
        g.open(A, 0x5454_0000_0000_0000 + i)
        g.run(A, g.preq(A, 0x0200, 9, 3, 1))
    # While a batch checks or runs its list (reads only: whether it ran is
    # unknown), and while a stream builds and sends its packets.
    for i, cycles in enumerate((60, 400, 700) if g.batch_en else ()):
        g.open(A, 0x5555_0000_0000_0000 + i)
        g.reset_during(A, g.breq(A, [("r", 0x0100 + 4 * k) for k in range(50)]), cycles)
        g.open(A, 0x5656_0000_0000_0000 + i)
        g.run(A, g.breq(A, [("r", 0x0200)]))
    for i, cycles in enumerate((300, 4000, 12000, 30000) if g.stream_en else ()):
        g.open(A, 0x5757_0000_0000_0000 + i)
        g.reset_during(A, g.sreq(A, 0x0100, 4000, 1, 2, 720), cycles)
        g.open(A, 0x5858_0000_0000_0000 + i)
        g.run(A, g.sreq(A, 0x0200, 30, 1, 2, 7))
    return g.end()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", nargs="?", default=str(ROOT / "sim" / "udp_reg_vectors.hex"))
    ap.add_argument("--window", type=int, default=4, choices=(1, 2, 4, 8))
    ap.add_argument("--no-packed", action="store_true",
                    help="vectors for a build with PACKED_EN=0")
    ap.add_argument("--no-batch", action="store_true",
                    help="vectors for a build with BATCH_EN=0")
    ap.add_argument("--no-stream", action="store_true",
                    help="vectors for a build with STREAM_EN=0")
    args = ap.parse_args()
    out = Path(args.out)
    data = build(args.window, not args.no_packed, not args.no_batch, not args.no_stream)
    out.write_text("".join(f"{b:02x}\n" for b in data))
    print(f"[gen_udp_reg_vectors] {len(data)} bytes -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
