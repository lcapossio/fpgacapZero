# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Ctrl-C while a transport waits for a reply: that reply must not be taken
for the next command's."""

from __future__ import annotations

import re
import threading
import time
import unittest
from unittest.mock import patch

from fcapz.transport import OpenOcdTransport, XilinxHwServerTransport


class _OpenOcdSocket:
    """An OpenOCD that answers ``cmd N`` with ``reply N``, and ``set X V``
    with ``V``.

    The first ``recv()`` is interrupted, after it took *swallow* bytes.  With
    *late* the rest comes with the next ``recv()``; without, nothing more does.
    """

    def __init__(self, *, late=True, swallow=0, interrupts=1):
        self.late, self.swallow, self.interrupts = late, swallow, interrupts
        self.pending = b""
        self.timeouts: list[float | None] = []
        self.timeout: float | None = 30.0
        self.closed = False

    def sendall(self, data):
        self.pending += b"reply " + data[4:] if data[:4] == b"cmd " else data.split()[-1]

    def recv(self, size):
        if self.interrupts:
            self.interrupts -= 1
            # What was read when the interrupt came is lost with it.
            self.pending = self.pending[self.swallow:]
            raise KeyboardInterrupt
        if not self.pending or not self.late:
            raise TimeoutError("timed out")
        out, self.pending = self.pending[:size], self.pending[size:]
        return out

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value
        self.timeouts.append(value)

    def shutdown(self, how):
        self.closed = True

    def close(self):
        self.closed = True


class OpenOcdInterruptTests(unittest.TestCase):
    def interrupted(self, **kwargs):
        t = OpenOcdTransport(tap="x.tap")
        sock = _OpenOcdSocket(**kwargs)
        t._sock = sock
        with self.assertRaises(KeyboardInterrupt):
            t._cmd("cmd 1")
        return t, sock

    def test_the_late_reply_is_dropped(self):
        t, sock = self.interrupted()
        self.assertEqual(t._cmd("cmd 2"), "reply 2")
        self.assertEqual(sock.timeout, 30.0)
        self.assertLessEqual(max(sock.timeouts[:-1]), t._INTERRUPTED_REPLY_SEC)

    def test_a_reply_the_interrupted_read_took_is_dropped_too(self):
        """A signal is delivered after recv() returns, often with the reply."""
        for swallow in (3, len(b"reply 1"), len(b"reply 1\x1a")):
            with self.subTest(swallow=swallow):
                t, sock = self.interrupted(swallow=swallow)
                self.assertEqual(t._cmd("cmd 2"), "reply 2")
                self.assertFalse(sock.closed)

    def test_the_session_ends_when_the_reply_does_not_come(self):
        for kwargs in ({"late": False}, {"interrupts": 2}):
            with self.subTest(**kwargs):
                t, sock = self.interrupted(**kwargs)
                self.assertTrue(sock.closed)
                with self.assertRaisesRegex(ConnectionError, "interrupted.*reconnect"):
                    t._cmd("cmd 2")

    def test_the_session_ends_when_the_command_was_cut_short(self):
        t = OpenOcdTransport(tap="x.tap")
        sock = _OpenOcdSocket(interrupts=0)
        t._sock = sock
        with patch.object(sock, "sendall", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                t._cmd("cmd 1")
        self.assertTrue(sock.closed)

    def test_an_undecodable_reply_keeps_the_session(self):
        t = OpenOcdTransport(tap="x.tap")
        sock = _OpenOcdSocket(interrupts=0)
        t._sock = sock
        with patch.object(sock, "sendall", side_effect=lambda _d: setattr(
                sock, "pending", b"\xff\x1a")):
            with self.assertRaises(UnicodeDecodeError):
                t._cmd("cmd 1")
        self.assertEqual(t._cmd("cmd 2"), "reply 2")


class _Xsdb:
    """An xsdb that answers ``cmd N`` with ``reply N``, through the queue the
    reader thread fills.  *delay* is how late the first reply is; None: never."""

    def __init__(self, transport, *, delay=0.0):
        self.t, self.delay = transport, delay
        self.stdin = self.stdout = self
        self.killed = False

    def write(self, data):
        for line in data.splitlines():
            if m := re.fullmatch(r"cmd (\d)", line):
                self.answer(f"reply {m[1]}")
            elif m := re.fullmatch(r'puts "(.*)"', line):
                self.answer(m[1])

    def answer(self, line):
        sink, delay = self.t._stdout_lines, self.delay
        if delay == 0.0:
            sink.put(line + "\n")
        elif delay is not None:
            threading.Timer(delay, sink.put, (line + "\n",)).start()

    def flush(self):
        return None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class HwServerInterruptTests(unittest.TestCase):
    def interrupted(self, *, at=1, count=1, **kwargs):
        """``cmd 1``, interrupted *count* times from the *at*-th line on."""
        t = XilinxHwServerTransport()
        proc = t._proc = _Xsdb(t, **kwargs)
        lines, get, calls = t._stdout_lines, t._stdout_lines.get, 0

        def flaky(*args, **kw):
            nonlocal calls
            calls += 1
            if at <= calls < at + count:
                raise KeyboardInterrupt
            return get(*args, **kw)

        with patch.object(lines, "get", flaky):
            with self.assertRaises(KeyboardInterrupt):
                t._send("cmd 1")
        return t, proc

    def test_the_late_reply_is_dropped(self):
        for at, delay in ((1, 0.0), (2, 0.0), (1, 0.05)):
            with self.subTest(at=at, delay=delay):
                t, proc = self.interrupted(at=at, delay=delay)
                proc.delay = 0.0
                self.assertEqual(t._send("cmd 2"), "reply 2")
                self.assertFalse(proc.killed)

    def test_the_session_ends_when_the_reply_does_not_come(self):
        for kwargs in ({"delay": None}, {"count": 2}):
            with self.subTest(**kwargs):
                start = time.monotonic()
                t, proc = self.interrupted(**kwargs)
                self.assertLess(time.monotonic() - start, 5.0)
                self.assertTrue(proc.killed)
                with self.assertRaisesRegex(RuntimeError, "interrupt.*reconnect"):
                    t._send("cmd 2")

    def test_the_session_ends_when_the_command_was_cut_short(self):
        t = XilinxHwServerTransport()
        proc = t._proc = _Xsdb(t)
        with patch.object(proc, "flush", side_effect=[KeyboardInterrupt, None]):
            with self.assertRaises(KeyboardInterrupt):
                t._send("cmd 1")
        self.assertTrue(proc.killed)

    def test_a_rejected_command_keeps_the_session(self):
        t = XilinxHwServerTransport()
        proc = t._proc = _Xsdb(t)
        with patch.object(proc, "write", side_effect=lambda _d: None):
            t._stdout_lines.put(f"{t._ERR_MARKER} no\n")
            t._stdout_lines.put(t._SENTINEL + "\n")
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                t._send("cmd 1", check=True)
        self.assertEqual(t._send("cmd 2"), "reply 2")


if __name__ == "__main__":
    unittest.main()
