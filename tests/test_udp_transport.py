# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""UdpRegisterTransport against the software responder, with lost datagrams."""

from __future__ import annotations

import random
import threading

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
