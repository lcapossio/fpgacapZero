# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""UdpRegisterTransport against the software responder, with lost datagrams."""

from __future__ import annotations

import random
import socket
import threading
import time

import pytest

from fcapz.udp_responder import DictRegisters, UdpRegisterResponder, UdpResponderServer
from fcapz.udp_transport import (
    FEATURE_BATCH, FEATURE_READ_PACKED, FEATURE_STREAM_READ, FLAG_RESPONSE, OP_OPEN, OP_READ, OP_READ_PACKED, OP_READ_RANGE,
    OP_BATCH, OP_STREAM_READ, OP_WRITE, OutcomeUnknownError, ProtocolError, Status, UdpRegisterTransport,
    UdpStatusError, decode, encode, pack_words, packed_layout, packed_payload_bytes,
    unpack_words,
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
            want = [pattern(a) for a in range(0x1000, 0x1000 + 4000, 4)]
            assert t.read_block(0x1000, 1000) == want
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
    features = int.from_bytes(opened.payload[12:16], "big")
    # The window, READ_PACKED, BATCH and STREAM_READ.
    assert features == 4 | FEATURE_READ_PACKED | FEATURE_BATCH | FEATURE_STREAM_READ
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


class _Interrupt:
    """Wraps the transport's socket; the n-th recv raises KeyboardInterrupt."""

    def __init__(self, sock, n):
        self._sock = sock
        self.left = n

    def recv(self, size):
        self.left -= 1
        if self.left == 0:
            raise KeyboardInterrupt
        return self._sock.recv(size)

    def __getattr__(self, name):
        return getattr(self._sock, name)


@pytest.mark.parametrize("op", ["block", "write"])
def test_an_interrupted_request_ends_the_session(op):
    # Its reply, or a later request's, could still arrive and match the next
    # request: carrying on would return stale data or a wrong write ack.
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t._sock = _Interrupt(t._sock, 2 if op == "block" else 1)
            with pytest.raises(KeyboardInterrupt):
                if op == "block":
                    t.read_block(0, 1440)
                else:
                    t.write_reg(0x0100, 0x11)
            assert t.link_info() is None
            with pytest.raises(RuntimeError):
                t.read_reg(0x0100)
        finally:
            t.close()


def test_unaligned_range_limit_counts_whole_words():
    regs, server = make_server()
    server.responder.range_limit = 0xF002   # not something the responder allows
    with server:
        t = connect(server)
        try:
            assert t.range_limit == 0xF000
            want = [pattern(a) for a in range(0xEFF8, 0xF008, 4)]
            assert t.read_block(0xEFF8, 4) == want
        finally:
            t.close()


class _SlowSend:
    """Wraps the transport's socket; each READ_RANGE send takes a while."""

    def __init__(self, sock, delay):
        self._sock = sock
        self.delay = delay
        self.send_timeouts = set()

    def send(self, data):
        self.send_timeouts.add(self._sock.gettimeout())
        if decode(data).opcode == OP_READ_RANGE:
            time.sleep(self.delay)
        return self._sock.send(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_replies_that_arrived_while_filling_the_window_count():
    # Filling the window takes longer than the timeout: the replies already
    # waiting must be taken before the oldest request is called lost.
    regs, server = make_server()
    with server:
        t = connect(server, timeout=0.05, retries=1)
        try:
            # Each send outlasts the timeout, so every poll comes late.
            t._sock = _SlowSend(t._sock, 0.06)
            want = [pattern(a) for a in range(0, 4 * 1440, 4)]
            assert t.read_block(0, 1440) == want
            t.read_reg(0)
            # Every send blocks for the configured timeout: not the time a
            # recv left over, nor 0 after a late poll (BlockingIOError).
            assert t._sock.send_timeouts == {0.05}
            t._sock = t._sock._sock
        finally:
            t.close()


def test_pipelined_errors_keep_their_type():
    _, server = make_server()
    with server:
        first = connect(server)
        try:
            second = connect(server, takeover=True)
            try:
                with pytest.raises(UdpStatusError) as err:
                    first.read_block(0, 1440)
                assert err.value.status == Status.NO_SESSION
            finally:
                second.close()
        finally:
            first.close()

    state = {"deaf": False}
    _, server = make_server(drop=lambda direction, data: state["deaf"])
    with server:
        t = connect(server, retries=1)
        try:
            state["deaf"] = True
            with pytest.raises(ConnectionError, match="no UDP reply"):
                t.read_block(0, 1440)
        finally:
            state["deaf"] = False
            t.close()


def test_lost_reply_and_lost_request_in_one_window_resend_at_once():
    # Reply 1 and request 3 lost: reply 2 resends 1, and FUTURE_SEQ for 4
    # must still resend 3 and 4 without waiting for the timeout.
    lost = {("tx", 1), ("rx", 3)}

    def drop(direction, data):
        pkt = decode(data)
        if pkt.opcode == OP_READ_RANGE and (direction, pkt.seq) in lost:
            lost.discard((direction, pkt.seq))
            return True
        return False

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, timeout=2.0)
        try:
            want = [pattern(a) for a in range(0, 4 * 1440, 4)]
            start = time.monotonic()
            assert t.read_block(0, 1440) == want
            assert time.monotonic() - start < 1.0
            assert not lost
        finally:
            t.close()


def test_write_refused_for_a_lost_session_is_outcome_unknown():
    # A network duplicate of the write may have run before the session ended.
    _, server = make_server()
    with server:
        first = connect(server)
        try:
            second = connect(server, takeover=True)
            try:
                with pytest.raises(OutcomeUnknownError):
                    first.write_reg(0x0100, 1)
            finally:
                second.close()
        finally:
            first.close()


class _StaleFlood:
    """Wraps the transport's socket: recv always has a stale reply ready."""

    def __init__(self, sock):
        self._sock = sock
        self.calls = 0
        self.stale = encode(OP_READ, flags=FLAG_RESPONSE, session=1, seq=999, addr=0,
                            count=1, payload=bytes(4))

    def recv(self, size):
        self.calls += 1
        assert self.calls < 200_000, "stale replies held off the retries"
        return self.stale

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_a_flood_of_stale_replies_does_not_hold_off_the_retries():
    _, server = make_server(drop=lambda direction, data: decode(data).opcode == OP_READ_RANGE)
    with server:
        t = connect(server, timeout=0.02, retries=1)
        try:
            t._sock = _StaleFlood(t._sock)
            with pytest.raises(ConnectionError, match="no UDP reply"):
                t.read_block(0, 1440)
        finally:
            t.close()


class _Forged:
    """Wraps the transport's socket: the first recv returns a forged packet."""

    def __init__(self, sock, forged):
        self._sock = sock
        self.forged = forged

    def recv(self, size):
        if self.forged is not None:
            data, self.forged = self.forged, None
            return data
        return self._sock.recv(size)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_an_error_reply_with_a_payload_is_not_accepted():
    # Error replies are the bare header.  Acting on a malformed one would
    # leave the real reply in the socket to answer the next request.
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            forged = encode(OP_WRITE, flags=FLAG_RESPONSE, status=Status.RANGE,
                            session=t._session_id, seq=t._seq + 1, addr=0x0100, count=1,
                            payload=bytes(4))
            t._sock = _Forged(t._sock, forged)
            stale = t.stats["stale_replies"]
            t.write_reg(0x0100, 0x22)
            assert t.stats["stale_replies"] == stale + 1
            t._sock = t._sock._sock
            assert t.read_reg(0x0100) == 0x22
        finally:
            t.close()


class _BadClose:
    def __init__(self, sock):
        self._sock = sock

    def close(self):
        self._sock.close()
        raise OSError("close failed")

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_dropping_the_session_forgets_core_state_and_keeps_the_error():
    _, server = make_server()
    with server:
        first = connect(server)
        try:
            forgotten = []
            first._forget_hub_state = lambda: forgotten.append(True)
            first._sock = _BadClose(first._sock)
            second = connect(server, takeover=True)
            try:
                with pytest.raises(OutcomeUnknownError):
                    first.write_reg(0x0100, 1)
                assert forgotten
            finally:
                second.close()
        finally:
            first.close()


class _Scripted:
    """A socket whose replies a script makes from what is sent."""

    def __init__(self, script, delay=0.0):
        self.script = script
        self.delay = delay
        self.queue = []
        self.sent = []

    def send(self, data):
        pkt = decode(data)
        self.sent.append(pkt)
        self.queue.extend(self.script(pkt, self.sent))
        time.sleep(self.delay)
        return len(data)

    def recv(self, size):
        if not self.queue:
            raise socket.timeout("timed out")
        return self.queue.pop(0)

    def settimeout(self, value):
        pass

    def close(self):
        pass


def _reply(pkt, status=Status.OK, session=5, payload=None):
    if payload is None:
        payload = bytes(4 * pkt.count) if status == Status.OK else b""
    return encode(pkt.opcode, flags=FLAG_RESPONSE, status=status, session=session,
                  seq=pkt.seq, addr=pkt.addr, count=pkt.count, payload=payload)


def _scripted_transport(sock, **kw):
    t = UdpRegisterTransport("127.0.0.1", port=1, **kw)
    t._sock, t._session_id, t._seq, t.window = sock, 5, 0, 2
    return t


def test_a_fast_resend_gets_a_fresh_drain_allowance():
    # Every poll comes late (each send outlasts the timeout), so each
    # deadline may take 2 * window = 4 datagrams.  Request 1 is lost; the
    # reply to 2 resends it at once, a new deadline that must not inherit
    # the four datagrams already taken.
    stale = encode(OP_READ_RANGE, flags=FLAG_RESPONSE, session=5, seq=999, addr=0,
                   count=1, payload=bytes(4))

    def script(pkt, sent):
        if pkt.seq == 1 and sum(p.seq == 1 for p in sent) == 1:
            return []
        if pkt.seq in (1, 2):
            return [stale] * 3 + [_reply(pkt)]
        return [_reply(pkt)]

    t = _scripted_transport(_Scripted(script, delay=0.02), timeout=0.01, retries=0)
    ranges = [(OP_READ_RANGE, a, 1, b"", 4) for a in (0, 4, 8)]
    assert t._read_ranges(ranges) == [bytes(4)] * 3
    assert [p.seq for p in t._sock.sent] == [1, 2, 1, 3]


def test_a_future_seq_resend_gets_a_fresh_drain_allowance():
    # As above, through the other fast path: request 1 is lost, so the
    # target refuses 2 with FUTURE_SEQ, which resends both at once.
    stale = encode(OP_READ_RANGE, flags=FLAG_RESPONSE, session=5, seq=999, addr=0,
                   count=1, payload=bytes(4))

    def script(pkt, sent):
        tries = sum(p.seq == pkt.seq for p in sent)
        if pkt.seq == 1 and tries == 1:
            return []
        if pkt.seq == 2 and tries == 1:
            return [stale] * 3 + [_reply(pkt, Status.FUTURE_SEQ)]
        if pkt.seq == 1:
            return [stale] * 3 + [_reply(pkt)]
        return [_reply(pkt)]

    t = _scripted_transport(_Scripted(script, delay=0.02), timeout=0.01, retries=0)
    ranges = [(OP_READ_RANGE, a, 1, b"", 4) for a in (0, 4, 8)]
    assert t._read_ranges(ranges) == [bytes(4)] * 3
    assert [p.seq for p in t._sock.sent] == [1, 2, 1, 2, 3]


def test_a_write_whose_retry_fails_on_the_socket_is_outcome_unknown():
    class FailSecondSend(_Scripted):
        def send(self, data):
            if self.sent:
                raise OSError("network is down")
            return super().send(data)

    t = _scripted_transport(FailSecondSend(lambda pkt, sent: []), timeout=0.01, retries=1)
    with pytest.raises(OutcomeUnknownError, match="may or may not"):
        t.write_reg(0x0100, 1)


def test_an_open_error_for_another_session_is_ignored():
    def script(pkt, sent):
        return [_reply(pkt, Status.BUSY, session=15), _reply(pkt, Status.BUSY, session=0)]

    sock = _Scripted(script)
    t = _scripted_transport(sock, timeout=0.05)
    sock.send(encode(OP_OPEN, session=0, seq=0, payload=bytes(8)))
    reply = t._await_reply(sock, OP_OPEN, 0, 0, 0, 0, 0)
    assert (reply.status, reply.session) == (Status.BUSY, 0)
    assert t.stats["stale_replies"] == 1


def test_cancel_forgets_cached_core_state():
    t = _scripted_transport(_Scripted(lambda pkt, sent: []))
    forgotten = []
    t._forget_hub_state = lambda: forgotten.append(True)
    t.cancel()
    assert forgotten and t._sock is None


def test_a_block_holds_the_session_against_a_reconnect():
    # A reconnect from another thread between a block's chunks would mix
    # two sessions' words in one block: it must wait for the block.
    _, server = make_server()
    with server:
        t = connect(server)
        try:
            got = []
            plain = t.read_reg

            def read_reg(addr):
                if not got:
                    def try_lock():
                        got.append(t._io_lock.acquire(blocking=False))
                        if got[-1]:
                            t._io_lock.release()
                    th = threading.Thread(target=try_lock)
                    th.start()
                    th.join()
                return plain(addr)

            t.read_reg = read_reg
            limit = t.range_limit
            t.read_block(limit - 8, 4)        # two words in range, two above
            assert got == [False]
        finally:
            t.close()


@pytest.mark.parametrize("call", ["connect", "close"])
def test_a_reconnect_waits_for_the_transaction(call):
    # An analyzer reads a capture in pages under transaction_lock(); a
    # connect() or close() from another thread between two pages would join
    # two sessions' samples with no error.  It must wait for the transaction.
    _, server = make_server()
    with server:
        t = connect(server)
        try:
            real = t.transaction_lock()
            gated = _GatedLock(real, owner=threading.current_thread())
            state = {"in_txn": False, "seen": None}

            def other():
                getattr(t, call)()
                state["seen"] = state["in_txn"]

            th = threading.Thread(target=other)
            with real:
                t.transaction_lock = lambda: gated
                state["in_txn"] = True
                t.read_block(0x100, 8)
                th.start()
                # The other thread is at the lock: it takes it only after this.
                assert gated.reached.wait(2.0)
                assert th.is_alive()
                t.read_block(0x120, 8)     # still the first session
                state["in_txn"] = False
            th.join(5.0)
            assert state["seen"] is False
        finally:
            t.close()


def test_a_reply_with_a_reserved_flag_is_stale():
    def script(pkt, sent):
        bad = encode(pkt.opcode, flags=FLAG_RESPONSE | 0x04, session=5, seq=pkt.seq,
                     addr=pkt.addr, count=pkt.count, payload=(1).to_bytes(4, "big"))
        return [bad, _reply(pkt)]

    t = _scripted_transport(_Scripted(script), timeout=0.05)
    assert t.read_reg(0x0100) == 0
    assert t.stats["stale_replies"] == 1
    # And with several requests in flight.
    t.stats["stale_replies"] = 0
    reqs = [(OP_READ_RANGE, 0x100 + 4 * i, 1, b"", 4) for i in range(3)]
    assert t._run_reads(reqs) == [bytes(4)] * 3
    assert t.stats["stale_replies"] == 3


def test_a_close_failure_does_not_hide_busy(monkeypatch):
    import fcapz.udp_transport as udp

    class BadClose(socket.socket):
        def close(self):
            super().close()
            raise OSError("close failed")

    _, server = make_server()
    with server:
        owner = connect(server)
        try:
            monkeypatch.setattr(udp.socket, "socket", BadClose)
            with pytest.raises(UdpStatusError, match="BUSY"):
                connect(server)
        finally:
            monkeypatch.undo()
            owner.close()


def test_a_late_cancel_keeps_a_newer_sessions_state():
    # cancel() detaches the socket and forgets the cached state as one step:
    # a reconnect cannot slip in between and lose its own state.
    t = _scripted_transport(_Scripted(lambda pkt, sent: []))
    order = []
    real_forget = t._forget_hub_state

    def forget():
        order.append("forget")
        assert not t._state_lock.acquire(blocking=False), "forgot outside the lock"
        real_forget()

    t._forget_hub_state = forget
    t.cancel()
    assert order == ["forget"] and t._sock is None


def test_a_malformed_write_reply_is_outcome_unknown():
    def script(pkt, sent):
        return [_reply(pkt, payload=b"\0")]       # OK with a stray payload byte

    t = _scripted_transport(_Scripted(script), timeout=0.05)
    with pytest.raises(OutcomeUnknownError, match="malformed"):
        t.write_reg(0x0100, 1)


def test_a_write_that_never_went_out_is_not_outcome_unknown():
    class SendTimesOut(_Scripted):
        def send(self, data):
            raise socket.timeout("timed out")

    t = _scripted_transport(SendTimesOut(lambda pkt, sent: []), timeout=0.01, retries=1)
    with pytest.raises(ConnectionError) as info:
        t.write_reg(0x0100, 1)
    assert not isinstance(info.value, OutcomeUnknownError)


# ---- READ_PACKED ----

def cut(words, width):
    """*words* of whole *width*-bit samples, each sample's last word cut to
    the bytes READ_PACKED sends."""
    per, last = packed_layout(width)
    mask = (1 << (8 * last)) - 1
    return [w & mask if i % per == per - 1 else w for i, w in enumerate(words)]


@pytest.mark.parametrize("width, layout", [
    (1, (1, 1)), (8, (1, 1)), (9, (1, 2)), (16, (1, 2)), (24, (1, 3)), (32, (1, 4)),
    (33, (2, 1)), (48, (2, 2)), (72, (3, 1)), (512, (16, 4)),
])
def test_packed_layout(width, layout):
    assert packed_layout(width) == layout


def test_pack_and_unpack_round_trip():
    rng = random.Random(3)
    for width in list(range(1, 97)) + [128, 200, 512]:
        per, last = packed_layout(width)
        count = rng.randint(1, 40)
        words = [rng.getrandbits(32) for _ in range(count * per)]
        payload = pack_words(words, per, last)
        assert len(payload) == packed_payload_bytes(count, per, last)
        assert unpack_words(payload, count, per, last) == cut(words, width)


def test_pack_order_is_word_by_word_top_byte_first():
    # 72-bit samples: two whole words, then the third word's low byte.
    assert pack_words([0x11223344, 0x55667788, 0xAABBCCDD], 3, 1) == bytes(
        [0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0xDD, 0, 0, 0])


def _packed_request(seq, addr, count, words, last, param=None):
    if param is None:
        param = (words << 8) | last
    return encode(OP_READ_PACKED, session=42, seq=seq, addr=addr, count=count,
                  payload=param.to_bytes(4, "big"))


def _open_responder(**kw):
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42, **kw)
    ep = ("10.0.0.1", 1000)

    def ask(pkt):
        return decode(r.handle(pkt, ep, dst_port=0xFCA0, broadcast=False))

    assert ask(encode(OP_OPEN, payload=bytes(8))).status == Status.OK
    return ask


def test_responder_read_packed():
    ask = _open_responder()
    reply = ask(_packed_request(1, 0x100, 5, 3, 1))
    assert reply.status == Status.OK
    words = [pattern(0x100 + 4 * i) for i in range(15)]
    assert reply.payload == pack_words(words, 3, 1)
    assert len(reply.payload) == 48    # 5 samples of 9 bytes, padded to a word


@pytest.mark.parametrize("addr, count, words, last, param", [
    (0x100, 0, 1, 2, None),            # no samples
    (0x102, 4, 1, 2, None),            # unaligned
    (0x100, 4, 0, 2, None),            # no words per sample
    (0x100, 4, 17, 2, None),           # more than 16
    (0x100, 4, 1, 0, None),            # no bytes of the last word
    (0x100, 4, 1, 5, None),            # more than 4
    (0x100, 4, 1, 2, 0x0001_0102),     # a reserved bit
    (0x100, 721, 1, 2, None),          # 1442 bytes: more than 360 words
    (0xEFF0, 3, 2, 4, None),           # 0xEFF0 + 24 crosses 0xF000
])
def test_responder_read_packed_range_checks(addr, count, words, last, param):
    ask = _open_responder()
    reply = ask(_packed_request(1, addr, count, words, last, param))
    assert reply.status == Status.RANGE and reply.payload == b""


def test_responder_read_packed_limits_that_pass():
    ask = _open_responder()
    assert ask(_packed_request(1, 0x100, 720, 1, 2)).status == Status.OK  # 1440 bytes
    assert ask(_packed_request(2, 0x100, 1440, 1, 1)).status == Status.OK
    assert ask(_packed_request(3, 0xEFE8, 3, 2, 4)).status == Status.OK   # ends at 0xF000


def test_responder_without_read_packed():
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42,
                             read_packed=False)
    ep = ("10.0.0.1", 1000)

    def ask(pkt):
        return decode(r.handle(pkt, ep, dst_port=0xFCA0, broadcast=False))

    opened = ask(encode(OP_OPEN, payload=bytes(8)))
    # No STREAM_READ without READ_PACKED either.
    assert int.from_bytes(opened.payload[12:16], "big") == 4 | FEATURE_BATCH
    assert ask(_packed_request(1, 0x100, 4, 1, 2)).status == Status.BAD_OPCODE


@pytest.mark.parametrize("width", [1, 8, 12, 16, 24, 32, 33, 48, 72, 100, 512])
def test_read_window_packed_matches_whole_words(width):
    regs, server = make_server()
    per, _ = packed_layout(width)
    with server:
        t = connect(server)
        try:
            assert t.read_packed and t.link_info()["read_packed"]
            # Through the range limit: the last samples go one READ per word.
            samples = (0xF000 + 0x40 - 0x100) // (4 * per)
            want = cut([pattern(0x100 + 4 * i) for i in range(samples * per)], width)
            assert t.read_window_packed(0x100, samples * per, width) == want
        finally:
            t.close()


def test_read_window_packed_sends_fewer_bytes():
    sizes = []

    def drop(direction, data):
        if direction == "tx":
            sizes.append(len(data))
        return False

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server)
        try:
            want = cut([pattern(0x100 + 4 * i) for i in range(2048)], 16)
            sizes.clear()
            assert t.read_window_packed(0x100, 2048, 16) == want
            packed = sum(sizes)
            sizes.clear()
            assert t.read_block(0x100, 2048)[:4] == [pattern(0x100 + 4 * i) for i in range(4)]
            assert packed < 0.55 * sum(sizes)
            # 2048 16-bit samples: 3 replies of up to 720 samples.
            assert t.stats["requests"] >= 3
        finally:
            t.close()


def test_read_window_packed_without_target_support():
    regs, server = make_server(read_packed=False)
    with server:
        t = connect(server)
        try:
            assert not t.read_packed
            want = cut([pattern(0x100 + 4 * i) for i in range(300)], 72)
            assert t.read_window_packed(0x100, 300, 72) == want
        finally:
            t.close()


class _GatedLock:
    """Stands in for one of the transport's RLocks: says when a thread
    reaches it, then takes the real lock."""

    def __init__(self, real, owner=None):
        self.real = real
        self.owner = owner       # a thread whose own entries do not count
        self.reached = threading.Event()

    def __enter__(self):
        if threading.current_thread() is not self.owner:
            self.reached.set()
        self.real.acquire()
        return self

    def __exit__(self, *exc):
        self.real.release()

    def acquire(self, *args, **kw):
        return self.real.acquire(*args, **kw)

    def release(self):
        self.real.release()


@pytest.mark.parametrize("gate", ["transaction", "io"])
@pytest.mark.parametrize("change", ["no_packing", "smaller_replies"])
def test_read_window_packed_reads_capabilities_under_the_locks(gate, change):
    """A read waiting for either lock while another thread reconnects to a
    target without READ_PACKED, or with a smaller max_range_words, must build
    its requests for the new target: the capabilities are read once both
    locks are held."""
    # One entry a request: a retry or a late OPEN must not count twice.
    sent = {}

    def tap(direction, data):
        if direction == "rx":
            pkt = decode(data)
            if pkt.opcode != OP_OPEN:
                sent.setdefault((pkt.session, pkt.seq),
                                (pkt.opcode, pkt.count, pkt.payload[4:8]))
        return False

    regs, server = make_server(drop=tap)
    with server:
        t = connect(server)
        try:
            assert t.read_packed and t.max_range_words == 360
            real = t.transaction_lock() if gate == "transaction" else t._io_lock
            gated = _GatedLock(real)
            if gate == "transaction":
                t.transaction_lock = lambda: gated
            else:
                t._io_lock = gated
            got = []
            real.acquire()
            try:
                worker = threading.Thread(
                    target=lambda: got.append(t.read_window_packed(0x100, 200, 16)))
                worker.start()
                assert gated.reached.wait(2.0)
                sent.clear()
                # As a reconnect to such a target leaves them:
                if change == "no_packing":
                    t.read_packed = False
                else:
                    t.max_range_words = 16
            finally:
                real.release()
            worker.join(5.0)
            assert got == [cut([pattern(0x100 + 4 * i) for i in range(200)], 16)]
            reqs = [sent[key] for key in sorted(sent)]
            if change == "no_packing":
                assert reqs and all(op == OP_READ_RANGE for op, _, _ in reqs)
            else:
                # 16 words = 64 bytes a packet: 32 two-byte samples.
                assert reqs == [(OP_STREAM_READ, 200, (32).to_bytes(4, "big"))]
        finally:
            t.close()


def test_read_window_packed_refuses_partial_samples():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            with pytest.raises(ValueError, match="whole number"):
                t.read_window_packed(0x100, 5, 72)
        finally:
            t.close()


@pytest.mark.parametrize("stream", [False, True])
def test_read_window_packed_under_loss(stream):
    """READ_PACKED requests run once each however many are lost; a stream
    reads again only the packets lost, and still returns every sample."""
    rng = random.Random(7)
    lock = threading.Lock()

    def drop(direction, data):
        with lock:
            return rng.random() < 0.15

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, retries=30)
        try:
            t.stream_read = stream
            for width in (8, 16, 48):
                per, _ = packed_layout(width)
                words = 4096 // per * per
                before = regs.reads
                want = cut([pattern(0x200 + 4 * i) for i in range(words)], width)
                assert t.read_window_packed(0x200, words, width) == want
                if stream:
                    assert regs.reads - before >= words
                else:
                    assert regs.reads - before == words
            if stream:
                assert t.stats.get("stream_recovered", 0) > 0
        finally:
            t.close()


def test_connected_only_once_open_succeeds():
    # Not while OPEN is out: a front end asking then must not see a session.
    _, server = make_server()
    with server:
        t = UdpRegisterTransport(*server.address, timeout=0.2)
        plain = t._request
        seen = []

        def request(op, **kw):
            if op == OP_OPEN:
                seen.append((t.connected, t.link_info()))
            return plain(op, **kw)

        t._request = request
        t.connect()
        try:
            assert seen == [(False, None)]
            assert t.connected and t.link_info()["window"] >= 1
        finally:
            t.close()
        assert not t.connected and t.link_info() is None


def test_a_cancel_during_open_fails_the_connect():
    # cancel() between the OPEN reply and its commit: connect() must not
    # report a session it cannot use.
    _, server = make_server()
    with server:
        t = UdpRegisterTransport(*server.address, timeout=0.2)
        plain = t._request

        def request(op, **kw):
            reply = plain(op, **kw)
            if op == OP_OPEN:
                t.cancel()
            return reply

        t._request = request
        with pytest.raises(ConnectionError, match="closed during OPEN"):
            t.connect()
        assert not t.connected and t.link_info() is None


# ---- BATCH ----

def _batch_request(seq, ops, count=None, addr=0):
    words = []
    for op in ops:
        if op[0] == "r":
            words.append((OP_READ << 24) | op[1])
        elif op[0] == "w":
            words += [(OP_WRITE << 24) | op[1], op[2]]
        else:
            words.append(op[1])
    n = sum(op[0] != "raw" for op in ops) if count is None else count
    return encode(OP_BATCH, session=42, seq=seq, addr=addr, count=n,
                  payload=b"".join(w.to_bytes(4, "big") for w in words))


def test_responder_batch_runs_in_order_and_once():
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42)
    ep = ("10.0.0.1", 1000)

    def ask(pkt):
        return decode(r.handle(pkt, ep, dst_port=0xFCA0, broadcast=False))

    ask(encode(OP_OPEN, payload=bytes(8)))
    pkt = _batch_request(1, [("w", 0x100, 7), ("r", 0x100), ("r", 0x103),
                             ("w", 0x100, 9), ("r", 0x100)])
    reply = ask(pkt)
    assert reply.status == Status.OK and (reply.addr, reply.count) == (0, 5)
    assert [int.from_bytes(reply.payload[i:i + 4], "big") for i in range(0, 12, 4)] \
        == [7, pattern(0x103), 9]
    writes = r.backend.writes
    assert ask(pkt) == reply             # a replay runs nothing
    assert r.backend.writes == writes


@pytest.mark.parametrize("ops, count, addr", [
    ([("r", 0x100)], 2, 0),                                  # count too big
    ([("r", 0x100), ("r", 0x104)], 1, 0),                    # too small
    ([("r", 0x100)], 1, 4),                                  # addr not 0
    ([("raw", 0x1200_0100)], 1, 0),                          # not READ or WRITE
    ([("raw", 0x1001_0100)], 1, 0),                          # a reserved bit
    ([("r", 0x100), ("raw", (OP_WRITE << 24) | 0x100)], 2, 0),   # no data word
])
def test_responder_batch_refuses_a_malformed_list(ops, count, addr):
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42)
    ep = ("10.0.0.1", 1000)
    r.handle(encode(OP_OPEN, payload=bytes(8)), ep, dst_port=0xFCA0)
    reply = decode(r.handle(_batch_request(1, ops, count, addr), ep, dst_port=0xFCA0))
    assert reply.status == Status.RANGE and not reply.payload
    assert r.backend.writes == 0


@pytest.mark.parametrize("length", [33, 35, 236, 300])
def test_responder_batch_length(length):
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42)
    ep = ("10.0.0.1", 1000)
    r.handle(encode(OP_OPEN, payload=bytes(8)), ep, dst_port=0xFCA0)
    pkt = encode(OP_BATCH, session=42, seq=1, count=1, payload=bytes(length - 32))
    assert decode(r.handle(pkt, ep, dst_port=0xFCA0)).status == Status.BAD_LENGTH
    off = UdpRegisterResponder(DictRegisters(), session_id=lambda n: 42, batch=False)
    off.handle(encode(OP_OPEN, payload=bytes(8)), ep, dst_port=0xFCA0)
    assert decode(off.handle(_batch_request(1, [("r", 0)]), ep,
                             dst_port=0xFCA0)).status == Status.BAD_OPCODE


def test_run_batch_results_and_splitting():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            assert t.batch_op and t.link_info()["batch"]
            ops = [("w", 0x200 + 4 * k, k) for k in range(30)] + \
                  [("r", 0x200 + 4 * k) for k in range(30)] + [("r", 0x201)]
            before = t.stats["requests"]
            assert t.run_batch(ops) == list(range(30)) + [pattern(0x201)]
            # 60 words of writes and 31 of reads: two BATCH requests.
            assert t.stats["requests"] - before == 2
            assert t.read_regs_pipelined_user1([0x200, 0x200, 0x204]) == [0, 0, 1]
            before = t.stats["requests"]
            assert t.read_regs_after_write(0x300, 5, [0x300, 0x204]) == [5, 1]
            assert t.stats["requests"] - before == 1
            with pytest.raises(ValueError):
                t.run_batch([("x", 0)])
        finally:
            t.close()


def test_run_batch_without_target_support():
    regs, server = make_server(batch=False)
    with server:
        t = connect(server)
        try:
            assert not t.batch_op
            assert t.run_batch([("w", 0x100, 3), ("r", 0x100), ("r", 0x104)]) \
                == [3, pattern(0x104)]
            assert t.read_regs_after_write(0x100, 4, [0x100]) == [4]
        finally:
            t.close()


def test_batch_writes_run_once_under_loss():
    rng = random.Random(11)
    lock = threading.Lock()

    def drop(direction, data):
        with lock:
            return rng.random() < 0.3

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server, retries=40)
        try:
            for k in range(40):
                before = regs.writes
                assert t.run_batch([("w", 0x400, k), ("r", 0x400), ("w", 0x404, k)]) == [k]
                assert regs.writes - before == 2
        finally:
            t.close()


def test_a_batch_with_writes_and_no_reply_is_outcome_unknown():
    _, server = make_server(drop=lambda direction, data: decode(data).opcode == OP_BATCH)
    with server:
        t = connect(server, retries=1)
        try:
            with pytest.raises(OutcomeUnknownError):
                t.run_batch([("w", 0x100, 1)])
        finally:
            t.close()
    _, server = make_server(drop=lambda direction, data: decode(data).opcode == OP_BATCH)
    with server:
        t = connect(server, retries=1)
        try:
            with pytest.raises(ConnectionError) as err:
                t.run_batch([("r", 0x100)])
            assert not isinstance(err.value, OutcomeUnknownError)
        finally:
            t.close()


# ---- STREAM_READ ----

def _stream_request(seq, addr, count, words, last, per, param=None):
    if param is None:
        param = (words << 8) | last
    return encode(OP_STREAM_READ, session=42, seq=seq, addr=addr, count=count,
                  payload=param.to_bytes(4, "big") + per.to_bytes(4, "big"))


def test_responder_stream_packets_and_replay():
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42)
    ep = ("10.0.0.1", 1000)
    r.handle(encode(OP_OPEN, payload=bytes(8)), ep, dst_port=0xFCA0)
    pkt = _stream_request(1, 0x100, 1000, 1, 2, 360)
    replies = [decode(d) for d in r.handle_all(pkt, ep, dst_port=0xFCA0)]
    assert [(p.addr, p.count) for p in replies] == [(0x100, 360), (0x100 + 1440, 360),
                                                    (0x100 + 2880, 280)]
    data = b"".join(p.payload for p in replies)
    assert unpack_words(data, 1000, 1, 2) == cut([pattern(0x100 + 4 * i)
                                                  for i in range(1000)], 16)
    assert all(p.opcode == OP_STREAM_READ and p.seq == 1 and p.status == Status.OK
               for p in replies)
    # A retry replays the last packet alone; handle() refuses a stream.
    assert [decode(d) for d in r.handle_all(pkt, ep, dst_port=0xFCA0)] == replies[-1:]
    with pytest.raises(ValueError):
        r.handle(_stream_request(2, 0x100, 1000, 1, 2, 360), ep, dst_port=0xFCA0)


@pytest.mark.parametrize("addr, count, words, last, per, param", [
    (0x100, 10, 1, 2, 0, None), (0x100, 10, 1, 2, 0x800, None),
    (0x100, 10, 1, 2, 721, None), (0x100, 0, 1, 2, 10, None), (0x102, 10, 1, 2, 10, None),
    (0x100, 10, 1, 2, 10, 0x0100_0102), (0xEF00, 0x41, 1, 4, 10, None),
])
def test_responder_stream_range_checks(addr, count, words, last, per, param):
    r = UdpRegisterResponder(DictRegisters(default=pattern), session_id=lambda n: 42)
    ep = ("10.0.0.1", 1000)
    r.handle(encode(OP_OPEN, payload=bytes(8)), ep, dst_port=0xFCA0)
    replies = r.handle_all(_stream_request(1, addr, count, words, last, per, param), ep,
                           dst_port=0xFCA0)
    assert len(replies) == 1
    reply = decode(replies[0])
    assert reply.status == Status.RANGE and (reply.addr, reply.count) == (addr, count)


def test_stream_read_is_one_request():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            assert t.stream_read and t.link_info()["stream_read"]
            before = t.stats["requests"]
            want = cut([pattern(0x100 + 4 * i) for i in range(6000)], 24)
            assert t.read_window_packed(0x100, 6000, 24) == want
            assert t.stats["requests"] - before == 1
            # Within one reply: a plain READ_PACKED.
            assert t.read_window_packed(0x100, 100, 24) == want[:100]
        finally:
            t.close()


def test_stream_read_recovers_when_every_packet_of_the_first_try_is_lost():
    state = {"lost": 0}

    def drop(direction, data):
        pkt = decode(data)
        if direction == "tx" and pkt.opcode == OP_STREAM_READ and state["lost"] < 4:
            state["lost"] += 1       # the first try's four packets
            return True
        return False

    regs, server = make_server(drop=drop)
    with server:
        t = connect(server)
        try:
            before = regs.reads
            want = cut([pattern(0x200 + 4 * i) for i in range(2500)], 16)
            assert t.read_window_packed(0x200, 2500, 16) == want
            # The retry replayed the last packet; the other three came again
            # as READ_PACKED requests.
            assert t.stats["stream_recovered"] == 3
            assert regs.reads - before == 2500 + 3 * 720
            # The session goes on in step.
            assert t.read_reg(0x100) == pattern(0x100)
        finally:
            t.close()


def test_stream_read_refused_raises_its_status():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t.range_limit = 0x10000          # more than the target allows
            with pytest.raises(UdpStatusError) as err:
                t.read_window_packed(0xE000, 0x7FE, 16)
            assert err.value.status == Status.RANGE
        finally:
            t.close()


def test_stream_read_without_target_support():
    regs, server = make_server(stream=False)
    with server:
        t = connect(server)
        try:
            assert t.read_packed and not t.stream_read
            want = cut([pattern(0x100 + 4 * i) for i in range(3000)], 16)
            assert t.read_window_packed(0x100, 3000, 16) == want
        finally:
            t.close()


def test_prefetch_answers_the_accesses_that_follow_from_one_batch():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            before, writes = t.stats["requests"], server.responder.backend.writes
            t.prefetch([("r", 0x100), ("w", 0x104, 5), ("r", 0x104),
                        ("w", 0x108, 6), ("r", 0x108), ("r", 0x10C)])
            assert t.stats["requests"] - before == 1
            # Each write ran once, in order, at the prefetch.
            assert server.responder.backend.writes - writes == 2
            assert t.read_reg(0x100) == pattern(0x100)
            t.write_reg(0x104, 5)
            assert t.read_reg(0x104) == 5
            assert t.read_regs_after_write(0x108, 6, [0x108, 0x10C]) == [6, pattern(0x10C)]
            assert t.stats["requests"] - before == 1
            assert server.responder.backend.writes - writes == 2
            assert t._prefetched is None
        finally:
            t.close()


@pytest.mark.parametrize("other", [
    lambda t: t.read_reg(0x204),             # another address
    lambda t: t.write_reg(0x200, 1),         # a write where a read was next
    lambda t: t.read_block(0x300, 4),        # another request
])
def test_any_other_access_drops_the_prefetch(other):
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t.prefetch([("r", 0x200), ("r", 0x208)])
            regs.write(0x208, 77)            # moved since the prefetch
            other(t)
            before = t.stats["requests"]
            assert t.read_reg(0x208) == 77   # read now, not from the prefetch
            assert t.stats["requests"] - before == 1
        finally:
            t.close()


def test_a_write_with_another_value_drops_the_prefetch():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t.prefetch([("w", 0x200, 1), ("r", 0x200)])
            t.write_reg(0x200, 2)
            assert t.read_reg(0x200) == 2
        finally:
            t.close()


def test_the_prefetch_answers_only_its_own_thread():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t.prefetch([("r", 0x200), ("r", 0x204)])
            regs.write(0x200, 9)
            got = []
            worker = threading.Thread(target=lambda: got.append(t.read_reg(0x200)))
            worker.start()
            worker.join()
            assert got == [9]
            assert t._prefetched is None     # its request dropped the rest
        finally:
            t.close()


def test_prefetch_runs_nothing_without_batch_or_for_one_op():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            before = t.stats["requests"]
            t.prefetch([("r", 0x200)])
            t.batch_op = False
            t.prefetch([("r", 0x200), ("r", 0x204)])
            assert t.stats["requests"] == before and t._prefetched is None
        finally:
            t.close()


def test_a_nested_prefetch_of_what_is_still_to_come_runs_nothing():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            t.prefetch([("r", 0x200), ("r", 0x204), ("r", 0x208)])
            t.read_reg(0x200)
            before = t.stats["requests"]
            t.prefetch([("r", 0x204), ("r", 0x208)])
            assert t.stats["requests"] == before
            assert [t.read_reg(0x204), t.read_reg(0x208)] == [pattern(0x204), pattern(0x208)]
            assert t.stats["requests"] == before
        finally:
            t.close()


def test_prefetch_refuses_a_malformed_op():
    regs, server = make_server()
    with server:
        t = connect(server)
        try:
            with pytest.raises(ValueError):
                t.prefetch([("r", 0x200), ("x", 0x204)])
            with pytest.raises(ValueError):
                t.prefetch([("r", 0x200), ("r", 0x10000)])
        finally:
            t.close()
