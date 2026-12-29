# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""UdpRegisterTransport against the software responder, with lost datagrams."""

from __future__ import annotations

import random
import threading
import time

import pytest

from fcapz.udp_responder import DictRegisters, UdpRegisterResponder, UdpResponderServer
from fcapz.udp_transport import (
    FLAG_RESPONSE, OP_OPEN, OP_READ, OP_READ_RANGE, OP_WRITE, OutcomeUnknownError,
    ProtocolError, Status, UdpRegisterTransport, UdpStatusError, decode, encode,
)


def pattern(addr):
    return (addr * 0x9E3779B1) & 0xFFFF_FFFF


def make_server(drop=None, **kw):
    regs = DictRegisters(default=pattern)
    responder = UdpRegisterResponder(regs, **kw)
    return regs, UdpResponderServer(responder, drop=drop)


def connect(server, **kw):
    host, port = server.address
    kw.setdefault("timeout", 0.05)
    t = UdpRegisterTransport(host, port=port, **kw)
    t.connect()
    return t


def test_codec_round_trip():
    pkt = encode(OP_READ_RANGE, flags=FLAG_RESPONSE, session=1 << 63, seq=7,
                 addr=0x100, count=2, payload=bytes(range(8)))
    got = decode(pkt)
    assert (got.opcode, got.session, got.seq, got.addr, got.count) == (
        OP_READ_RANGE, 1 << 63, 7, 0x100, 2)
    assert got.payload == bytes(range(8))
    bad = bytearray(pkt)
    bad[-1] ^= 1
    with pytest.raises(ProtocolError):
        decode(bytes(bad))


def test_reads_writes_and_blocks():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t.write_reg(0x104, 0xDEAD_BEEF)
            assert t.read_reg(0x104) == 0xDEAD_BEEF
            want = [pattern(a) for a in range(0xEF00, 0xF000 + 0x320, 4)]
            # Crosses the range limit: READ_RANGE below it, single reads above.
            assert t.read_block(0xEF00, len(want)) == want
            assert t.read_block(0x1000, 1000) == [pattern(a) for a in range(0x1000, 0x1000 + 4000, 4)]
        finally:
            t.close()


def test_writes_run_exactly_once_under_loss():
    rng = random.Random(1)
    lock = threading.Lock()

    def drop(direction, data):
        with lock:
            return rng.random() < 0.2

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, retries=20)
        try:
            for i in range(200):
                t.write_reg(0x0200, i)
            assert regs.writes == 200
            assert t.read_reg(0x0200) == 199
            assert t.stats["retries"] > 0
        finally:
            t.close()


def test_lost_write_reply_with_lost_session_is_outcome_unknown():
    state = {"drop_tx": False}

    def drop(direction, data):
        return direction == "tx" and state["drop_tx"]

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, retries=2)
        try:
            state["drop_tx"] = True
            with pytest.raises(OutcomeUnknownError):
                t.write_reg(0x0300, 5)
            assert regs.writes == 1   # it ran once; the host cannot know
        finally:
            state["drop_tx"] = False
            t.close()


def test_busy_and_takeover():
    _, server = make_server()
    with server:
        first = connect(server)
        try:
            with pytest.raises(UdpStatusError) as err:
                connect(server, retries=0)
            assert err.value.status == Status.BUSY
            second = connect(server, takeover=True)
            try:
                assert second.read_reg(0x8) == pattern(0x8)
                with pytest.raises(UdpStatusError):
                    first.read_reg(0x0)
            finally:
                second.close()
        finally:
            first.close()


def test_responder_check_order():
    regs = DictRegisters()
    r = UdpRegisterResponder(regs, session_id=lambda n: 42)
    ep = ("10.0.0.1", 1000)

    def ask(pkt, **kw):
        return decode(r.handle(pkt, ep, dst_port=0xFCA0, broadcast=False, **kw))

    assert ask(encode(OP_READ, version=2)).status == Status.BAD_VERSION
    assert ask(encode(0x55)).status == Status.BAD_OPCODE
    assert ask(encode(OP_READ, payload=bytes(4))).status == Status.BAD_LENGTH
    assert ask(encode(OP_OPEN, addr=4, payload=bytes(8))).status == Status.RANGE
    assert ask(encode(OP_READ, session=42, seq=1, addr=0, count=1)).status == Status.NO_SESSION
    assert ask(encode(OP_OPEN, payload=bytes(8))).status == Status.OK
    assert ask(encode(OP_READ, session=42, seq=2, addr=0, count=1)).status == Status.FUTURE_SEQ
    assert ask(encode(OP_READ, session=42, seq=1, addr=0, count=2)).status == Status.RANGE
    assert ask(encode(OP_WRITE, session=42, seq=1, addr=0, count=1,
                      payload=bytes(4))).status == Status.OK
    assert r.handle(encode(OP_READ, session=42, seq=2, addr=0, count=1), ep,
                    dst_port=0xFCA1, broadcast=False) is None
    assert r.handle(encode(OP_READ, session=42, seq=2, addr=0, count=1), ep,
                    dst_port=0xFCA0, broadcast=True) is None


def test_responder_replays_any_reply_in_its_window():
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42,
                             window=4)
    ep = ("10.0.0.1", 1000)

    def ask(pkt):
        return decode(r.handle(pkt, ep, dst_port=0xFCA0, broadcast=False))

    opened = ask(encode(OP_OPEN, payload=bytes(8)))
    assert int.from_bytes(opened.payload[12:16], "big") == 4   # features: the window
    reqs = [encode(OP_READ, session=42, seq=s, addr=4 * s, count=1) for s in range(1, 7)]
    first = [ask(p) for p in reqs]
    assert all(p.status == Status.OK for p in first)
    for s in range(3, 7):   # the last four replay, byte for byte
        assert r.handle(reqs[s - 1], ep, dst_port=0xFCA0, broadcast=False) == \
            encode(OP_READ, flags=FLAG_RESPONSE, session=42, seq=s, addr=4 * s, count=1,
                   payload=pattern(4 * s).to_bytes(4, "big"))
    assert ask(reqs[1]).status == Status.STALE_SEQ
    assert ask(encode(OP_READ, session=42, seq=4, addr=0, count=1)).status == \
        Status.SEQ_CONFLICT
    assert ask(encode(OP_READ, session=42, seq=8, addr=0, count=1)).status == \
        Status.FUTURE_SEQ


@pytest.mark.parametrize("window", [1, 2, 4, 8, 16])
def test_window_comes_from_the_open_reply(window):
    _, server = make_server(window=window)
    with server:
        t = connect(server)
        try:
            assert t.window == min(window, 8)
            assert t.link_info()["window"] == t.window
            want = [pattern(a) for a in range(0, 4 * 2000, 4)]
            assert t.read_block(0, 2000) == want
        finally:
            t.close()


class _Recorder:
    """Wraps the transport's socket; tracks requests in flight."""

    def __init__(self, sock):
        self._sock = sock
        self.sent_seq = 0
        self.acked = set()
        self.max_in_flight = 0

    def send(self, data):
        self.sent_seq = max(self.sent_seq, decode(data).seq)
        low = min((s for s in range(1, self.sent_seq + 1) if s not in self.acked),
                  default=self.sent_seq + 1)
        self.max_in_flight = max(self.max_in_flight, self.sent_seq - low + 1)
        return self._sock.send(data)

    def recv(self, n):
        data = self._sock.recv(n)
        self.acked.add(decode(data).seq)
        return data

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_block_reads_keep_the_window_full():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            rec = _Recorder(t._sock)
            t._sock = rec
            reads = regs.reads
            want = [pattern(a) for a in range(0, 4 * 3600, 4)]
            assert t.read_block(0, 3600) == want
            assert rec.max_in_flight == 4
            assert regs.reads - reads == 3600
            t._sock = rec._sock
        finally:
            t.close()


def test_lost_request_in_flight_is_resent_without_waiting():
    state = {"armed": False}

    def drop(direction, data):
        # Lose the first READ_RANGE request of the block, once.
        if state["armed"] and direction == "rx" and decode(data).opcode == OP_READ_RANGE:
            state["armed"] = False
            return True
        return False

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, timeout=2.0)
        try:
            state["armed"] = True
            reads = regs.reads
            want = [pattern(a) for a in range(0, 4 * 1440, 4)]
            start = time.monotonic()
            assert t.read_block(0, 1440) == want
            assert time.monotonic() - start < 1.0   # FUTURE_SEQ, not the timeout
            assert regs.reads - reads == 1440
            assert t.stats["retries"] > 0
            assert t.read_reg(0x10) == pattern(0x10)  # seq accounting intact
        finally:
            t.close()


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_block_reads_run_once_and_match_under_loss(seed):
    rng = random.Random(seed)
    lock = threading.Lock()

    def drop(direction, data):
        with lock:
            return rng.random() < 0.15

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, retries=30, timeout=0.03)
        try:
            for start, words in ((0, 3600), (0x2000, 1000), (0x100, 361)):
                reads = regs.reads
                want = [pattern(a) for a in range(start, start + 4 * words, 4)]
                assert t.read_block(start, words) == want
                assert regs.reads - reads == words
            t.write_reg(0x0400, 7)
            assert t.read_reg(0x0400) == 7
            assert t.stats["retries"] > 0
        finally:
            t.close()
