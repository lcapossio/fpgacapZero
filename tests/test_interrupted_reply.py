# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Ctrl-C while a transport waits for a reply: that reply must not be taken
for the next command's."""

from __future__ import annotations

import itertools
import linecache
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import fcapz.transport
from fcapz.transport import OpenOcdTransport, TapBridgeTransport, XilinxHwServerTransport


def _interrupt(call, first, second=0):
    """Run *call*, raising KeyboardInterrupt on the *first*-th line of
    transport.py it reaches, and again at the *second*-th call it makes
    after that (0: not again).  Return how many of the two came."""
    source, seen, came = fcapz.transport.__file__, [0, 0], 0

    def due(frame, which, at):
        nonlocal came
        if came != which or not at or frame.f_code.co_filename != source:
            return
        seen[which] += 1
        if seen[which] == at:
            came += 1
            raise KeyboardInterrupt

    def at_line(frame, *starts):
        # Left out: a `try:`, where Python delivers no signal, and a `with`,
        # where Python 3.14 can leave any lock held after one (the next
        # command then waits, it does not return a wrong reply).
        line = linecache.getline(source, frame.f_lineno)
        return line.lstrip().startswith(starts)

    def trace(frame, event, _arg):
        if frame.f_code.co_filename != source:
            return None
        if event == "line" and not at_line(frame, "with ", "try:"):
            due(frame, 0, first)
        return trace

    def profile(frame, event, _arg):
        # Where Python delivers signals.
        if event in ("call", "c_return") and not at_line(frame, "with "):
            due(frame, 1, second)

    # Python drops a trace function that raises, so the second interrupt
    # comes from the profile function.
    old = sys.gettrace(), sys.getprofile()
    sys.setprofile(profile)
    sys.settrace(trace)
    try:
        call()
    except (KeyboardInterrupt, OSError, RuntimeError):
        pass
    finally:
        sys.settrace(old[0])
        sys.setprofile(old[1])
    return came


class InterruptAnywhereTests(unittest.TestCase):
    """One or two interrupts on the way through a command: the next command
    returns its own reply, or raises."""

    def sweep(self, start):
        """*start()* returns two commands, and what the second returns."""
        points = refused = 0
        for at in itertools.count(1):
            for again in itertools.count(0):
                first, following, want = start()
                came = _interrupt(first, at, again)
                if came == 0 or (again and came == 1):
                    break
                points += 1
                try:
                    self.assertEqual(following(), want, (at, again))
                except (OSError, RuntimeError):
                    refused += 1
            if came == 0:
                break
        self.assertGreater(points, 40)
        self.assertGreater(refused, 0)
        self.assertLess(refused, points)

    def test_openocd(self):
        for late in (False, True):

            def start(late=late):
                t = OpenOcdTransport(tap="x.tap")
                sock = t._sock = _PacedSocket(late=late)

                def following():
                    sock.late = False
                    return t._cmd("cmd 2")

                return lambda: t._cmd("cmd 1"), following, "reply 2"

            with self.subTest(late=late):
                self.sweep(start)

    def test_hw_server(self):
        for late in (False, True):

            def start(late=late):
                t = XilinxHwServerTransport()
                t._stdout_lines = _PacedQueue()
                proc = t._proc = _Xsdb(t, delay=None if late else 0.0)

                def following():
                    proc.answer(proc.held)
                    proc.delay = 0.0
                    return t._send("cmd 2")

                return lambda: t._send("cmd 1"), following, "reply 2"

            with self.subTest(late=late):
                self.sweep(start)

    def test_bridge(self):
        def start():
            t = _Bridge(at=-1)
            return lambda: t._txn(b"\x01", 1), lambda: t._txn(b"\x02", 1), b"\x02"

        with patch.object(TapBridgeTransport, "RESYNC_QUIET_S", 0.0):
            self.sweep(start)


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


class _PacedSocket(_OpenOcdSocket):
    """One reply per ``recv()``, as they arrive.  *late*: not within the
    socket's timeout, so the command ends with TimeoutError."""

    def __init__(self, *, late):
        super().__init__(late=not late, interrupts=0)
        self.late = late

    def recv(self, size):
        if self.closed:
            raise OSError("closed")
        if self.late or not self.pending:
            raise TimeoutError("timed out")
        reply, _, self.pending = self.pending.partition(b"\x1a")
        return reply + b"\x1a"


class _PacedQueue(queue.Queue):
    """Times out at once instead of waiting."""

    def get(self, block=True, timeout=None):
        try:
            return super().get(block=False)
        except queue.Empty:
            raise TimeoutError("timed out") from None


class _Bridge(TapBridgeTransport):
    """A bridge that answers command ``n`` with payload byte ``n``.  The read
    of the header (*at* 0) or payload (1) is interrupted once, after it took
    *swallow* bytes.  With *babble* the link never goes quiet."""

    def __init__(self, *, at=0, swallow=0, babble=False, interrupted_resync=False):
        super().__init__()
        self._open_channel = True
        self.at, self.swallow, self.babble = at, swallow, babble
        self.interrupted_resync = interrupted_resync
        self.pending = b""
        self.reads = 0

    def _channel_name(self):
        return "fake"

    def _open(self):
        pass

    def _close(self):
        pass

    def _write_bytes(self, data):
        self.pending += bytes([self.SOF_RSP, 0]) + data

    def _read_bytes(self, count):
        self.reads += 1
        if self.reads == self.at + 1:
            self.pending = self.pending[self.swallow:]
            raise KeyboardInterrupt
        out, self.pending = self.pending[:count], self.pending[count:]
        return out

    def _discard_input(self):
        if self.interrupted_resync:
            raise KeyboardInterrupt
        dropped, self.pending = len(self.pending), b""
        return dropped or int(self.babble)


@patch.object(TapBridgeTransport, "RESYNC_QUIET_S", 0.0)
class BridgeInterruptTests(unittest.TestCase):
    def interrupted(self, **kwargs):
        t = _Bridge(**kwargs)
        with self.assertRaises(KeyboardInterrupt):
            t._txn(b"\x01", 1)
        return t

    def test_the_late_reply_is_dropped(self):
        for where in ({"at": 0}, {"at": 0, "swallow": 2}, {"at": 1}, {"at": 1, "swallow": 1}):
            with self.subTest(**where):
                t = self.interrupted(**where)
                self.assertEqual(t._txn(b"\x02", 1), b"\x02")

    def test_it_waits_until_the_command_is_through(self):
        slept = []
        with (
            patch.object(_Bridge, "_wire_time_s", lambda _self, n: float(n)),
            patch("fcapz.transport.time.sleep", slept.append),
            patch.object(TapBridgeTransport, "RESYNC_QUIET_S", 0.05),
        ):
            t = _Bridge()
            with self.assertRaises(KeyboardInterrupt):
                t._txn(b"\x01" * 7, 7)
        self.assertEqual(slept[0], 7.0)

    def test_a_reported_error_keeps_the_link(self):
        t = _Bridge(at=-1)
        with patch.object(t, "_write_bytes", side_effect=lambda _d: setattr(
                t, "pending", bytes([t.SOF_RSP, 1]))):
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                t._txn(b"\x01", 1)
        self.assertEqual(t._txn(b"\x02", 1), b"\x02")

    def test_a_link_that_is_not_known_to_be_in_step_refuses(self):
        for how in ({"babble": True}, {"interrupted_resync": True}):
            with self.subTest(**how):
                t = self.interrupted(**how)
                with self.assertRaisesRegex(ConnectionError, "out of step"):
                    t._txn(b"\x02", 1)

    def test_connect_waits_for_a_call_of_the_old_session(self):
        """cancel() closes the old channel at once, but connect() opens and
        uses the new one only once the old call is out: neither reads the
        other's reply, and the old call cannot mark the new session."""
        t = _Bridge(at=-1)
        identified = []
        t._identify = lambda: identified.append(t._txn(b"\x09", 1))
        took_header, go_on = threading.Event(), threading.Event()
        read, pause = t._read_bytes, [True]

        def paused(count):
            out = read(count)
            if count == 2 and pause:
                pause.pop()
                took_header.set()  # the header is read, the payload not yet
                go_on.wait(5)
            return out

        t._read_bytes = paused
        results = {}
        old = threading.Thread(
            target=lambda: results.setdefault("old", t._txn(b"\x01", 1))
        )
        old.start()
        self.assertTrue(took_header.wait(5))
        t.cancel()
        reconnect = threading.Thread(target=t.connect)
        reconnect.start()
        reconnect.join(0.3)
        self.assertTrue(reconnect.is_alive(), "connect() ran beside the old call")
        self.assertEqual(identified, [])
        go_on.set()
        old.join(5)
        reconnect.join(5)
        self.assertFalse(reconnect.is_alive())
        self.assertEqual((results["old"], identified), (b"\x01", [b"\x09"]))
        self.assertEqual(t._txn(b"\x03", 1), b"\x03")

    def test_a_reconnect_starts_a_new_session_in_step(self):
        t = _Bridge(interrupted_resync=True)
        t._identify = lambda: None
        t._open = lambda: setattr(t, "pending", b"")  # a new channel
        with self.assertRaises(KeyboardInterrupt):
            t._txn(b"\x01", 1)
        with self.assertRaisesRegex(ConnectionError, "out of step"):
            t._txn(b"\x02", 1)
        t.interrupted_resync = False
        t.cancel()
        t.connect()
        self.assertEqual(t._txn(b"\x03", 1), b"\x03")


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
        self.lines: list[str] = []
        self.held: list[str] = []  # never answered

    def write(self, data):
        for line in data.splitlines():
            if m := re.fullmatch(r"cmd (\d)", line):
                self.lines.append(f"reply {m[1]}")
            elif m := re.fullmatch(r'puts "(.*)"', line):
                self.lines.append(m[1])

    def flush(self):
        # One timer for all of them: a pipe keeps the order.
        lines, self.lines = self.lines, []
        if self.delay == 0.0:
            self.answer(lines)
        elif self.delay is not None:
            threading.Timer(self.delay, self.answer, (lines,)).start()
        else:
            self.held += lines

    def answer(self, lines):
        for line in lines:
            self.t._stdout_lines.put(line + "\n")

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

    def test_a_call_that_outlives_its_session_leaves_the_next_one_alone(self):
        t = XilinxHwServerTransport()
        old = t._proc = _Xsdb(t, delay=None)
        errors = []

        def waits():
            try:
                t._send("cmd 1")
            except ConnectionError as exc:
                errors.append(exc)

        thread = threading.Thread(target=waits)
        thread.start()
        while not old.held:
            time.sleep(0.001)
        # close() and connect(), before the call notices.
        replies, t._stdout_lines = t._stdout_lines, queue.Queue()
        new = t._proc = _Xsdb(t)
        replies.put(None)
        thread.join(5.0)
        self.assertEqual(len(errors), 1)
        self.assertEqual((old.killed, new.killed), (True, False))
        self.assertEqual(t._send("cmd 2"), "reply 2")

    def test_a_reconnect_after_the_session_ended(self):
        """close() of a session given up scans and writes nothing."""
        t, proc = self.interrupted(delay=None)
        proc.lines.clear()
        with patch.object(t, "_release_ownership_on_close") as release:
            t.close()
        release.assert_not_called()
        self.assertEqual(proc.lines, [])
        t._proc = _Xsdb(t)
        t._stdout_lines = queue.Queue()
        self.assertEqual(t._send("cmd 2"), "reply 2")

    def test_a_command_sent_during_connect_never_reads_the_old_replies(self):
        """The old queue can still hold an interrupted command's reply.  A
        command sent at any line of connect(), from another thread or after
        a Ctrl-C there, must not take it for its own."""

        class Stop(Exception):
            pass

        code = XilinxHwServerTransport.connect.__code__
        results = []
        for at in itertools.count(1):
            t = XilinxHwServerTransport(xsdb_path="fake")
            t._proc = t._retired = _Xsdb(t)  # a session given up...
            t._stdout_lines.put("reply 1\n")  # ...whose late reply came
            t._stdout_lines.put(t._SENTINEL + "\n")
            got, lines = [], [0]

            def local(frame, event, _arg):
                if event == "line":
                    lines[0] += 1
                    if lines[0] == at:
                        try:
                            got.append(t._send("cmd 2"))
                        except (RuntimeError, ConnectionError) as exc:
                            got.append(type(exc).__name__)
                return local

            previous = sys.gettrace()
            with (
                patch("subprocess.Popen", return_value=_Xsdb(t)),
                patch.object(fcapz.transport, "hw_server_url", side_effect=Stop),
                patch.object(fcapz.transport.threading, "Thread"),
            ):
                sys.settrace(lambda frame, _e, _a: local if frame.f_code is code else None)
                try:
                    t.connect()
                except Stop:
                    pass
                finally:
                    sys.settrace(previous)
            if not got:
                break  # past connect()'s last line
            results.append(got[0])
        self.assertNotIn("reply 1", results)
        self.assertIn("reply 2", results)

    def test_close_after_a_cut_short_cleanup_writes_nothing(self):
        """A Ctrl-C as _send() starts to end the session: close() ends it
        without writing to a pipe xsdb may have stopped reading."""
        t = XilinxHwServerTransport()
        t._stdout_lines = _PacedQueue()
        proc = t._proc = MagicMock()
        with patch.object(t, "_retire", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                t._send("cmd 1")
        proc.stdin.write.reset_mock()
        t.close()
        proc.stdin.write.assert_not_called()
        proc.kill.assert_called()
        self.assertIsNone(t._proc)

    def test_a_ctrl_c_in_close_leaves_the_lock_free(self):
        """close() does not take the I/O lock: a Ctrl-C between an acquire
        and its try would leave it held, and every later command, the next
        connect()'s included, would wait for it forever."""
        t = XilinxHwServerTransport()
        t._stdout_lines = _PacedQueue()
        t._proc = MagicMock()
        with patch.object(t, "_retire", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                t._send("cmd 1")
        lock = t._xsdb_io_lock

        class Interrupted:
            def acquire(self, blocking=True, timeout=-1):
                lock.acquire(blocking, timeout)
                raise KeyboardInterrupt  # right after the acquire returned

            def locked(self):
                return lock.locked()

        t._xsdb_io_lock = Interrupted()
        try:
            t.close()
        except KeyboardInterrupt:
            pass
        self.assertFalse(lock.locked())

    def test_nothing_is_written_to_a_full_pipe(self):
        """An xsdb that stopped reading would block the write, and Ctrl-C."""
        for fast_close in (False, True):
            with self.subTest(fast_close=fast_close):
                t = XilinxHwServerTransport()
                proc = t._proc = MagicMock()
                if fast_close:
                    t.close_fast()
                    proc.stdin.write.assert_not_called()
                else:
                    proc.stdin.write.side_effect = KeyboardInterrupt
                    with self.assertRaises(KeyboardInterrupt):
                        t._send("cmd 1")
                    proc.stdin.write.assert_called_once()
                proc.stdin.flush.assert_not_called()
                proc.kill.assert_called_once()
                proc.stdin.buffer.raw.close.assert_called_once()

    @unittest.skipUnless(hasattr(signal, "setitimer"), "needs POSIX signals")
    def test_a_real_full_pipe(self):
        t = XilinxHwServerTransport()
        # A launcher whose child holds the pipe too, as xsdb's does.
        proc = t._proc = subprocess.Popen(
            ["sh", "-c", "sleep 30 & sleep 30"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
            start_new_session=True,
        )
        self.addCleanup(proc.stdout.close)
        self.addCleanup(os.killpg, proc.pid, signal.SIGKILL)

        def interrupt(*_args):
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGALRM, interrupt)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        start = time.monotonic()
        signal.setitimer(signal.ITIMER_REAL, 0.2)
        with self.assertRaises(KeyboardInterrupt):
            t._send("x" * 1_000_000)
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertIsNotNone(proc.poll())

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
