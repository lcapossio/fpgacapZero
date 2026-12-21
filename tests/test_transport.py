# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Tests for Transport ABC contracts and failure modes.

All tests here use mocks or deliberately broken transports — no real
hardware or network connection required.
"""

from __future__ import annotations

import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from burst_primes import quartus_primed, xsdb_primed
from fcapz.transport import (
    BurstIntegrityError,
    BurstUnavailableError,
    DataWindowError,
    check_data_window,
    find_quartus_stp,
    hw_server_url,
    list_xilinx_hw_server_targets,
    OpenOcdTransport,
    QuartusStpTransport,
    Transport,
    XilinxHwServerTransport,
    _StpSession,
    _tcl_braced,
    parse_xsdb_jtag_targets,
    resolve_serial_port,
)

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _install_session(t, proc, out=None):
    """Publish a mocked ``quartus_stp`` session on *t*, as connect() would."""
    session = _StpSession(proc)
    if out is not None:
        session.out = out
    t._session = session
    return session


class ConcreteTransport(Transport):
    """Minimal concrete Transport for ABC contract tests."""

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def read_reg(self, addr: int) -> int:
        return 0

    def write_reg(self, addr: int, value: int) -> None:
        pass

    def read_block(self, addr: int, words: int):
        return [0] * words


class XsdbTargetParserTests(unittest.TestCase):
    def test_parse_jtag_targets_output(self) -> None:
        raw = """
          1  jsn-JTAG-HS3-210299
             2  arm_dap
          *  3  xck26
             4  xc7a100t
        """
        self.assertEqual(
            parse_xsdb_jtag_targets(raw),
            ["jsn-JTAG-HS3-210299", "arm_dap", "xck26", "xc7a100t"],
        )

    def test_parse_jtag_targets_prefers_fpga_device_names(self) -> None:
        raw = """
          1  Digilent Arty A7-100T 0123456789ABC
             2  xc7a100t (idcode 13631093 irlen 6 fpga)
          3  Xilinx X-MLCC-01 XFL0000000000
             4  xck26 (idcode 04724093 irlen 12 fpga)
             5  arm_dap (idcode 5ba00477 irlen 4)
        """
        self.assertEqual(parse_xsdb_jtag_targets(raw), ["xc7a100t", "xck26"])

    def test_parse_jtag_targets_keeps_the_selected_fpga(self) -> None:
        # xsdb's real output once xc7a100t is selected: the marker follows
        # the number.  Dropping it hid the selected board from connect().
        raw = """
          1  Digilent Arty A7-100T 0123456789ABC
             2* xc7a100t (idcode 13631093 irlen 6 fpga)
          3  Xilinx X-MLCC-01 XFL0000000000
             4  xck26 (idcode 04724093 irlen 12 fpga)
             5  arm_dap (idcode 5ba00477 irlen 4)
        """
        self.assertEqual(parse_xsdb_jtag_targets(raw), ["xc7a100t", "xck26"])

    def test_parse_jtag_targets_deduplicates_names(self) -> None:
        raw = """
          1  xck26
        * 2  xck26
          note: not a target line
        """
        self.assertEqual(parse_xsdb_jtag_targets(raw), ["xck26"])

    @staticmethod
    def _xsdb_proc(stdout: str) -> MagicMock:
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate.return_value = (stdout, "")
        return proc

    @patch("shutil.which", return_value="xsdb")
    @patch("subprocess.Popen")
    def test_list_jtag_targets_uses_minimal_scan_script(
        self,
        popen_mock: MagicMock,
        _which_mock: MagicMock,
    ) -> None:
        proc = self._xsdb_proc("  1  jsn-JTAG-HS3-210299\n* 2  xck26\n")
        popen_mock.return_value = proc

        self.assertEqual(
            list_xilinx_hw_server_targets(host="localhost", port=3121),
            ["jsn-JTAG-HS3-210299", "xck26"],
        )

        script = proc.communicate.call_args.args[0]
        self.assertIn("connect -url {tcp:localhost:3121}", script)
        self.assertIn("catch {jtag targets} out", script)
        self.assertNotIn("configparams", script)

    @patch("shutil.which", return_value="xsdb")
    @patch("subprocess.Popen")
    def test_a_failed_scan_is_an_error_not_an_empty_list(
        self,
        popen_mock: MagicMock,
        _which_mock: MagicMock,
    ) -> None:
        """XSDB (through xsdb.bat) exits 0 after a failed connect; the
        script's marker line is what tells the scan failed."""
        popen_mock.return_value = self._xsdb_proc(
            "fcapz-scan-error: No such host is known. \n"
        )
        with self.assertRaisesRegex(RuntimeError, "scan failed: No such host"):
            list_xilinx_hw_server_targets(host="nohost", port=3121)

    @patch("shutil.which", return_value="xsdb")
    @patch("subprocess.Popen")
    def test_list_jtag_targets_rejects_autolaunch_without_target_output(
        self,
        popen_mock: MagicMock,
        _which_mock: MagicMock,
    ) -> None:
        popen_mock.return_value = self._xsdb_proc(
            "INFO: To connect to this hw_server instance use url: TCP:127.0.0.1:3121\n"
        )

        with self.assertRaisesRegex(RuntimeError, "launched hw_server"):
            list_xilinx_hw_server_targets(host="localhost", port=3121)

    @patch("shutil.which", return_value="xsdb")
    @patch("subprocess.Popen")
    def test_list_jtag_targets_registers_a_handle_that_kills_xsdb(
        self,
        popen_mock: MagicMock,
        _which_mock: MagicMock,
    ) -> None:
        proc = self._xsdb_proc("* 1  xck26\n")
        popen_mock.return_value = proc
        handles: list = []

        list_xilinx_hw_server_targets(host="localhost", port=3121, register=handles.append)

        self.assertEqual(len(handles), 1)
        handles[0].cancel()
        proc.kill.assert_called_once()

    @patch("shutil.which", return_value="xsdb")
    @patch("subprocess.Popen")
    def test_list_jtag_targets_reaps_xsdb_when_the_registration_is_refused(
        self,
        popen_mock: MagicMock,
        _which_mock: MagicMock,
    ) -> None:
        """A cancel that came first refuses the registration: the child is
        killed and reaped, not leaked with its pipes."""
        proc = self._xsdb_proc("* 1  xck26\n")
        popen_mock.return_value = proc

        def refuse(_handle):
            raise RuntimeError("request cancelled")

        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            list_xilinx_hw_server_targets(host="localhost", port=3121, register=refuse)
        proc.kill.assert_called()
        proc.communicate.assert_called()

    @patch("shutil.which", return_value="xsdb")
    def test_hw_server_cancel_while_xsdb_spawns_fails_the_connect(
        self, _which_mock: MagicMock
    ) -> None:
        """cancel() before _proc points at the child cannot kill it; connect
        notices the cancel and reaps the child instead of waiting it out."""
        t = XilinxHwServerTransport()
        proc = MagicMock()

        def spawning(*_a, **_k):
            t.cancel()  # lands while Popen runs: t._proc is still None
            return proc

        with patch("subprocess.Popen", side_effect=spawning):
            with self.assertRaisesRegex(ConnectionError, "cancelled"):
                t.connect()
        proc.kill.assert_called()
        proc.communicate.assert_called()
        self.assertIsNone(t._proc)


class HwServerUrlTests(unittest.TestCase):
    """The hw_server host goes into a Tcl script XSDB runs (BUG-326)."""

    def test_good_hosts_make_one_braced_word(self) -> None:
        for host in ("localhost", "127.0.0.1", "lab-pc.example.com", "hw_srv"):
            with self.subTest(host=host):
                self.assertEqual(hw_server_url(host, "3121"), "{tcp:" + host + ":3121}")
        self.assertEqual(hw_server_url("localhost", 3121.0), "{tcp:localhost:3121}")

    def test_tcl_syntax_in_the_host_is_refused(self) -> None:
        for host in ("x;exec calc", "a b", "h[exec calc]", "h}", "h{", "$env",
                     "h\nputs", "h\n", "", "-flag", "h:1/x", ".h", "x" * 254):
            with self.subTest(host=host):
                with self.assertRaisesRegex(ValueError, "host"):
                    hw_server_url(host, 3121)

    def test_ipv6_literals_are_refused(self) -> None:
        """XSDB's URL parser splits ``tcp:::1:3121`` wrongly."""
        for host in ("::1", "[::1]", "fe80::1", "[fe80::1"):
            with self.subTest(host=host):
                with self.assertRaisesRegex(ValueError, "IPv6"):
                    hw_server_url(host, 3121)

    def test_port_must_be_a_whole_number_in_range(self) -> None:
        for port in (0, 65536, -1, 65535.5, True, "31x", None):
            with self.subTest(port=port):
                with self.assertRaisesRegex(ValueError, "port"):
                    hw_server_url("localhost", port)

    @patch("subprocess.Popen")
    def test_scan_and_transport_refuse_a_bad_host_before_spawning(self, popen) -> None:
        with self.assertRaises(ValueError):
            list_xilinx_hw_server_targets(host="x;exec calc", xsdb_path="xsdb")
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(host="x\nexec calc")
        popen.assert_not_called()


class TclBracedTests(unittest.TestCase):
    def test_names_that_would_break_the_brace_group_are_refused(self) -> None:
        self.assertEqual(_tcl_braced("USB-Blaster [USB-1]"), "{USB-Blaster [USB-1]}")
        # A trailing backslash escapes the closing brace: quartus_stp would
        # wait for the rest of an incomplete script, holding the session.
        for name in ("hw\\", "a{b", "a}b", "a\nb"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    _tcl_braced(name)


class ResolveSerialPortTests(unittest.TestCase):
    """Only a port the OS lists reaches a serial transport (BUG-329)."""

    def setUp(self) -> None:
        try:
            import serial.tools.list_ports  # noqa: F401
        except ImportError:
            self.skipTest("pyserial not installed")

    def _ports(self, *names):
        from types import SimpleNamespace

        return patch(
            "serial.tools.list_ports.comports",
            return_value=[SimpleNamespace(device=n) for n in names],
        )

    def test_a_listed_port_is_returned_as_listed(self) -> None:
        with self._ports("COM5", "/dev/ttyACM0"):
            self.assertEqual(resolve_serial_port(" /dev/ttyACM0 "), "/dev/ttyACM0")
            if os.name == "nt":
                self.assertEqual(resolve_serial_port("com5"), "COM5")

    def test_anything_else_is_refused(self) -> None:
        with self._ports("COM5"):
            for name in (r"\\attacker\share\x", "/etc/passwd", "COM6", "", None):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ValueError, "serial"):
                        resolve_serial_port(name)


# ---------------------------------------------------------------------------
# Transport ABC contract
# ---------------------------------------------------------------------------

class DataWindowCheckTests(unittest.TestCase):
    def test_limits(self):
        check_data_window(0x0100, (0xF000 - 0x0100) // 4, 0xF000)  # ends at 0xEFFC
        with self.assertRaises(DataWindowError):
            check_data_window(0x0100, (0xF000 - 0x0100) // 4 + 1, 0xF000)
        check_data_window(0x0100, (0x10000 - 0x0100) // 4)  # ends at 0xFFFC
        with self.assertRaises(DataWindowError):
            check_data_window(0x0100, (0x10000 - 0x0100) // 4 + 1)
        # A read starting at or past the end is refused too; an empty one is not.
        with self.assertRaises(DataWindowError):
            check_data_window(0xF000, 8, 0xF000)
        with self.assertRaises(DataWindowError):
            check_data_window(0x0100, 1, 0x0100)
        check_data_window(0x0100, 0, 0x0100)


class TransportAbcTests(unittest.TestCase):
    """Verify that Transport ABC exposes the expected interface."""

    def test_abstract_methods_present(self):
        """Transport cannot be instantiated directly (ABC)."""
        with self.assertRaises(TypeError):
            Transport()

    def test_concrete_subclass_instantiates(self):
        t = ConcreteTransport()
        self.assertIsInstance(t, Transport)

    def test_select_chain_raises_not_implemented(self):
        """select_chain() on base class raises NotImplementedError."""
        t = ConcreteTransport()
        with self.assertRaises(NotImplementedError):
            t.select_chain(1)

    def test_raw_dr_scan_raises_not_implemented(self):
        """raw_dr_scan() on base class raises NotImplementedError."""
        t = ConcreteTransport()
        with self.assertRaises(NotImplementedError):
            t.raw_dr_scan(0, 8)

    def test_raw_dr_scan_batch_default_calls_raw_dr_scan(self):
        """raw_dr_scan_batch() default impl calls raw_dr_scan per entry."""
        call_log: list[tuple[int, int]] = []

        class TracingTransport(ConcreteTransport):
            def raw_dr_scan(self, bits, width, *, chain=None):
                call_log.append((bits, width))
                return bits

        t = TracingTransport()
        results = t.raw_dr_scan_batch([(0xAA, 8), (0xBB, 16)])
        self.assertEqual(results, [0xAA, 0xBB])
        self.assertEqual(call_log, [(0xAA, 8), (0xBB, 16)])

    def test_read_reg_stable_base_default_reads_once(self):
        """The base stable-read hook is opt-in and does not add extra scans."""
        calls: list[int] = []

        class TracingTransport(ConcreteTransport):
            def read_reg(self, addr: int) -> int:
                calls.append(addr)
                return 0x1234

        t = TracingTransport()
        self.assertEqual(t.read_reg_stable(0x000C), 0x1234)
        self.assertEqual(calls, [0x000C])

    def test_xsdb_read_reg_stable_reads_once(self):
        """hw_server reads commit with UPDATE-DR and clock idle TCKs, so a
        stable read needs no discarded warmup scan."""
        calls: list[int] = []
        t = XilinxHwServerTransport()

        def fake_read_reg(addr: int) -> int:
            calls.append(addr)
            return 0x20

        t.read_reg = fake_read_reg  # type: ignore[method-assign]
        self.assertEqual(t.read_reg_stable(0x000C), 0x20)
        self.assertEqual(calls, [0x000C])


# ---------------------------------------------------------------------------
# OpenOcdTransport failure modes
# ---------------------------------------------------------------------------

def _openocd_sock() -> MagicMock:
    """A socket that sends no banner and answers connect()'s sync."""
    sock = MagicMock()
    sock.recv.side_effect = [b"", b"1"]
    return sock


class OpenOcdConnectFailureTests(unittest.TestCase):
    """OpenOCD transport failure modes — socket-level mocks."""

    def test_connect_refused_raises(self):
        """connect() raises if OpenOCD is not listening."""
        t = OpenOcdTransport(host="127.0.0.1", port=19999)
        with self.assertRaises(OSError):
            t.connect()

    def test_connect_timeout_raises(self):
        """connect() with unreachable host raises OSError/TimeoutError."""
        # 240.0.0.1 is an unroutable TEST-NET address — connect will timeout
        # quickly because it's refused rather than timing out on loopback.
        # We patch create_connection to simulate a timeout cleanly.
        with patch("socket.create_connection", side_effect=TimeoutError("timed out")):
            t = OpenOcdTransport(host="240.0.0.1", port=6666)
            with self.assertRaises((OSError, TimeoutError)):
                t.connect()

    def test_send_raises_if_not_connected(self):
        """_cmd() raises RuntimeError if called before connect()."""
        t = OpenOcdTransport()
        with self.assertRaises(RuntimeError):
            t._cmd("version")

    def test_connection_closed_mid_read_raises(self):
        """ConnectionError raised when OpenOCD closes the socket unexpectedly."""
        mock_sock = MagicMock()
        mock_sock.recv.return_value = b""  # empty = connection closed
        mock_sock.sendall = MagicMock()

        t = OpenOcdTransport()
        t._sock = mock_sock

        with self.assertRaises(ConnectionError):
            t._cmd("version")

    def test_close_when_not_connected_is_safe(self):
        """close() is idempotent when called before connect()."""
        t = OpenOcdTransport()
        t.close()  # must not raise

    def test_list_taps_parses_jtag_names(self):
        """list_taps() splits OpenOCD 'jtag names' output."""
        t = OpenOcdTransport()
        with patch.object(t, "_cmd", return_value="GW1NR-9C.tap"):
            self.assertEqual(t.list_taps(), ["GW1NR-9C.tap"])

    def test_connect_resolves_auto_tap_to_first(self):
        """tap='auto' is resolved to the first tap OpenOCD reports on connect."""
        mock_sock = _openocd_sock()
        with patch("socket.create_connection", return_value=mock_sock), patch.object(
            OpenOcdTransport, "list_taps", return_value=["GW1NR-9C.tap", "other.tap"]
        ):
            t = OpenOcdTransport(tap="auto")
            t.connect()
            self.assertEqual(t.tap, "GW1NR-9C.tap")

    def test_connect_closes_a_live_socket_first(self):
        old, new = MagicMock(), _openocd_sock()
        t = OpenOcdTransport(tap="GW1NR-9C.tap")
        t._sock = old
        with patch("socket.create_connection", return_value=new):
            t.connect()
        old.close.assert_called_once()
        self.assertIs(t._sock, new)

    def test_connect_keeps_explicit_tap(self):
        """A concrete tap name is left untouched (no auto-resolution)."""
        mock_sock = _openocd_sock()
        with patch("socket.create_connection", return_value=mock_sock), patch.object(
            OpenOcdTransport, "list_taps"
        ) as list_taps:
            t = OpenOcdTransport(tap="GW1NR-9C.tap")
            t.connect()
            self.assertEqual(t.tap, "GW1NR-9C.tap")
            list_taps.assert_not_called()

    # BUG-293: a reply cut short ends the session; cancel() wakes the call.

    def test_timeout_mid_reply_retires_the_session(self):
        import socket

        sock = MagicMock()
        sock.recv.side_effect = [b"0x12", socket.timeout("timed out")]
        t = OpenOcdTransport(tap="x.tap")
        t._sock = sock
        with self.assertRaises(TimeoutError):
            t._cmd("drscan x.tap 49 0x0")
        self.assertIsNone(t._sock)
        sock.close.assert_called_once()
        # The late tail is never read as the next reply.
        with self.assertRaisesRegex(ConnectionError, "dropped.*reconnect"):
            t._cmd("version")

    def test_bytes_past_the_terminator_retire_the_session(self):
        sock = MagicMock()
        sock.recv.return_value = b"0x1\x1alate"
        t = OpenOcdTransport(tap="x.tap")
        t._sock = sock
        with self.assertRaisesRegex(ConnectionError, "past the end"):
            t._cmd("version")
        self.assertIsNone(t._sock)

    def test_cancel_wakes_a_blocked_reply(self):
        import socket

        ours, openocd = socket.socketpair()
        self.addCleanup(openocd.close)
        ours.settimeout(10)
        t = OpenOcdTransport(tap="x.tap")
        t._sock = ours
        errors: list[BaseException] = []

        def call():
            try:
                t._cmd("version")  # OpenOCD never answers
            except BaseException as exc:  # noqa: BLE001 - recorded for the check
                errors.append(exc)

        worker = threading.Thread(target=call)
        worker.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        t.cancel()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ConnectionError)
        self.assertIn("cancelled", str(errors[0]))

    def test_cancel_during_connect_publishes_no_socket(self):
        sock = MagicMock()
        sock.recv.return_value = b""
        t = OpenOcdTransport(tap="x.tap")

        def connect_cancelled(*args, **kwargs):
            t.cancel()  # arrives while the TCP connect is in progress
            return sock

        with patch("socket.create_connection", side_effect=connect_cancelled):
            with self.assertRaisesRegex(ConnectionError, "cancelled"):
                t.connect()
        self.assertIsNone(t._sock)
        sock.close.assert_called()

    def test_connect_after_a_cancel_starts_a_new_session(self):
        t = OpenOcdTransport(tap="x.tap")
        t._sock = MagicMock()
        t.cancel()
        new = _openocd_sock()
        with patch("socket.create_connection", return_value=new):
            t.connect()
        self.assertIs(t._sock, new)

    def test_connect_waits_for_a_dropped_sessions_last_line(self):
        """OpenOCD finishes a dropped session's line (a stream read's long
        scan) before it serves the next client: connect waits for that with
        a long timeout, then restores the base one."""
        sock = _openocd_sock()
        t = OpenOcdTransport(tap="x.tap")
        with patch("socket.create_connection", return_value=sock):
            t.connect()
        sync = sock.sendall.call_args_list[0].args[0]
        self.assertEqual(sync, b"set __fcapz_sync 1")
        timeouts = [c.args[0] for c in sock.settimeout.call_args_list]
        self.assertEqual(
            timeouts, [0.2, 5, OpenOcdTransport._CONNECT_SYNC_TIMEOUT_SEC, 5.0]
        )

    def test_resolve_auto_tap_raises_when_no_taps(self):
        """tap='auto' against an OpenOCD with no taps gives a clear error."""
        t = OpenOcdTransport(tap="auto")
        with patch.object(t, "list_taps", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "no JTAG taps"):
                t._resolve_auto_tap()

    def test_select_chain_unknown_raises_value_error(self):
        """select_chain() with a chain not in ir_table raises ValueError."""
        t = OpenOcdTransport()
        with self.assertRaises(ValueError):
            t.select_chain(99)

    def test_select_chain_valid_updates_active(self):
        """select_chain() updates the active chain."""
        t = OpenOcdTransport()
        t.select_chain(2)
        self.assertEqual(t._active_chain, 2)

    def test_ir_table_xilinx7_default(self):
        """Default ir_table matches the Xilinx 7-series preset."""
        t = OpenOcdTransport()
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_XILINX7)

    def test_ir_table_ultrascale_preset(self):
        """Single-die UltraScale USER1-4 are the 7-series codes (KU035 BSDL:
        000010, 000011, 100010, 100011), not 0x24-0x27."""
        t = OpenOcdTransport(ir_table=OpenOcdTransport.IR_TABLE_US)
        self.assertEqual(t.ir_table, {1: 0x02, 2: 0x03, 3: 0x22, 4: 0x23})

    def test_ir_table_gowin_preset(self):
        """Gowin GW_JTAG ER1/ER2 have their own IR opcodes."""
        t = OpenOcdTransport(ir_table=OpenOcdTransport.IR_TABLE_GOWIN)
        self.assertEqual(t.ir_table, {1: 0x42, 2: 0x43})

    def test_ir_table_polarfire_preset(self):
        """PolarFire UJTAG user IRs match the wrappers' 0x20/0x21 defaults."""
        t = OpenOcdTransport(ir_table=OpenOcdTransport.IR_TABLE_POLARFIRE)
        self.assertEqual(t.ir_table, {1: 0x20, 2: 0x21})

    def test_ir_table_alias(self):
        """IR_TABLE_US is the same dict as IR_TABLE_XILINX_ULTRASCALE."""
        self.assertIs(
            OpenOcdTransport.IR_TABLE_US,
            OpenOcdTransport.IR_TABLE_XILINX_ULTRASCALE,
        )

    def test_read_reg_sends_two_scans(self):
        """read_reg() is one command line: irscan + drscan + runtest + irscan
        + drscan, so no other OpenOCD client's scans land in between."""
        cmds: list[str] = []

        def fake_cmd(tcl: str) -> str:
            cmds.append(tcl)
            # Return a plausible hex word for drscan responses
            return "0" * 14

        t = OpenOcdTransport()
        t._cmd = fake_cmd  # type: ignore[method-assign]
        t.read_reg(0x0000)

        self.assertEqual(len(cmds), 1)
        parts = [c.split()[0] for c in cmds[0].split("; ")]
        self.assertEqual(parts, ["irscan", "drscan", "runtest", "irscan", "drscan"])

    def test_write_reg_sends_one_scan_pair(self):
        """write_reg() is one line: irscan + drscan (no runtest)."""
        cmds: list[str] = []

        def fake_cmd(tcl: str) -> str:
            cmds.append(tcl)
            return "0" * 14

        t = OpenOcdTransport()
        t._cmd = fake_cmd  # type: ignore[method-assign]
        t.write_reg(0x0028, 0xDEADBEEF)

        self.assertEqual(len(cmds), 1)
        frame = (1 << 48) | (0x0028 << 32) | 0xDEADBEEF
        self.assertEqual(
            cmds[0], f"irscan {t.tap} 2; drscan {t.tap} 49 0x{frame:013x}"
        )

    def test_drscan_non_hex_response_raises_runtime_error(self):
        """OpenOCD errors should not leak raw int(..., 16) ValueError text."""
        t = OpenOcdTransport(tap="GW1NR-9C.tap")
        t._cmd = MagicMock(return_value="Tap 'GW1NR-9C.tap' not found")  # type: ignore[method-assign]

        with self.assertRaisesRegex(
            RuntimeError,
            r"OpenOCD drscan failed.*GW1NR-9C\.tap.*Tap 'GW1NR-9C\.tap' not found",
        ):
            t.raw_dr_scan(0, 49)


class QuartusStpTransportTests(unittest.TestCase):
    """Intel/Altera USB-Blaster transport helpers."""

    @staticmethod
    def _quartus_burst_token(values: list[int], element_width: int = 8) -> str:
        packed = 0
        mask = (1 << element_width) - 1
        for idx, value in enumerate(values):
            packed |= (value & mask) << (idx * element_width)
        return f"{packed:0256b}"

    def test_quartus_burst_unpacks_widths_that_do_not_divide_the_scan(self):
        for width in (9, 24, 26, 27, 31):
            with self.subTest(width=width):
                per_scan = 256 // width
                values = [((1 << width) - 1) ^ i for i in range(2 * per_scan)]
                prime = self._quartus_burst_token([0] * per_scan, width)
                tokens = [prime] + [
                    self._quartus_burst_token(values[i:i + per_scan], width)
                    for i in range(0, len(values), per_scan)
                ]

                class FakeQuartus(QuartusStpTransport):
                    def read_reg(self, addr, w=width):
                        return w if addr == 0x000C else 0

                    def _send(self, script, out=" ".join(tokens)):
                        return quartus_primed(script, out)

                self.assertEqual(FakeQuartus()._read_block_burst(len(values)), values)

    def test_find_quartus_stp_explicit_passthrough(self):
        self.assertEqual(find_quartus_stp("/x/quartus_stp"), "/x/quartus_stp")

    def test_find_quartus_stp_prefers_shell_over_windowed(self):
        # Auto-detect must return the quartus_stp Tcl shell, never the
        # quartus_stpw windowed SignalTap GUI that sits beside it in bin/.
        import os
        import tempfile

        suffix = ".exe" if os.name == "nt" else ""
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "quartus" / "bin64"
            bindir.mkdir(parents=True)
            (bindir / f"quartus_stpw{suffix}").write_text("")  # GUI decoy
            (bindir / f"quartus_stp{suffix}").write_text("")
            with patch("fcapz.transport.shutil.which", return_value=None), patch.dict(
                os.environ, {"QUARTUS_ROOTDIR": str(Path(tmp) / "quartus")}
            ):
                got = find_quartus_stp()
            self.assertIsNotNone(got)
            self.assertTrue(got.lower().endswith(f"quartus_stp{suffix}".lower()))
            self.assertNotIn("stpw", got.lower())

    def test_shift_string_is_fixed_width_binary_value(self):
        self.assertEqual(QuartusStpTransport._int_to_shift_string(0b0101, 4), "0101")
        self.assertEqual(QuartusStpTransport._shift_string_to_int("0101", 4), 0b0101)

    def test_shift_string_rejects_non_binary_output(self):
        with self.assertRaisesRegex(RuntimeError, "non-binary"):
            QuartusStpTransport._shift_string_to_int("0x5", 4)

    def test_select_chain_accepts_rtl_chain_instance_indices(self):
        t = QuartusStpTransport()
        self.assertEqual(t._active_chain, 1)
        t.select_chain(1)
        self.assertEqual(t._active_chain, 1)
        t.select_chain(3)
        self.assertEqual(t._active_chain, 3)
        with self.assertRaises(ValueError):
            t.select_chain(0)

    def test_raw_dr_scan_emits_unlock_outside_inner_catch(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return "0" * 49

        t = FakeQuartus()
        t.raw_dr_scan(0, 49)
        script = scripts[0]
        self.assertIn("set __fcapz_scan_status [catch {", script)
        self.assertLess(script.index("device_virtual_ir_shift"), script.index("device_unlock"))
        self.assertLess(script.index("} __fcapz_scan_error]"), script.index("device_unlock"))
        self.assertIn("if {$__fcapz_scan_status}", script)

    def test_read_sample_block_single_chain_burst(self):
        # Three 160-bit samples, each five distinct 32-bit words (little-endian).
        samples = []
        for i in range(3):
            words = [0x10 * i + j + 1 for j in range(5)]  # distinct, nonzero
            val = 0
            for j, w in enumerate(words):
                val |= (w & 0xFFFFFFFF) << (32 * j)
            samples.append((val, words))
        # The burst returns one 256-bit scan per sample (low 160 bits = sample);
        # the first (prime) scan flushes staging and is discarded.
        tokens = ["0" * 256] + [f"{val:0256b}" for val, _ in samples]
        payload = " ".join(tokens)

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                self.last_script = script
                return quartus_primed(script, payload)

        t = FakeQuartus()
        t.select_chain(5)  # the monitor's single BSCAN instance
        out = t.read_sample_block(0x0100, len(samples), 160)

        expected = [w for _, words in samples for w in words]
        self.assertEqual(out, expected)
        # Burst scans must target the active control chain, not the ELA's chain 2.
        self.assertIn("-instance_index 5", t.last_script)
        self.assertNotIn("-instance_index 2", t.last_script)
        # One 256-bit DR scan per sample plus one prime scan; one 49-bit
        # BURST_PTR write, and after the scans the 49-bit drain read.
        self.assertEqual(t.last_script.count("-length 256"), len(samples) + 1)
        self.assertEqual(t.last_script.count("-length 49"), 2)
        drain = t.last_script.index("__fcapz_drain_discard")
        self.assertGreater(drain, t.last_script.rindex("-length 256"))

    def test_read_sample_block_single_chain_packs_narrow_samples_at_their_width(self):
        # A managed 24-bit ELA: ten samples per 256-bit scan at 24-bit offsets
        # (jtag_pipe_iface), so twelve samples take two scans after the prime.
        samples = [0xA00000 + i for i in range(12)]
        scans = [0, 0]
        for i, s in enumerate(samples):
            scans[i // 10] |= s << (24 * (i % 10))
        payload = " ".join(["0" * 256] + [f"{v:0256b}" for v in scans])

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                self.last_script = script
                return quartus_primed(script, payload)

        t = FakeQuartus()
        t.select_chain(1)  # the manager's instance
        self.assertEqual(t.read_sample_block(0x0100, len(samples), 24), samples)
        self.assertNotIn("-instance_index 2", t.last_script)
        self.assertEqual(t.last_script.count("-length 256"), 3)

    def test_read_sample_block_wrong_scan_count_is_an_integrity_error(self):
        # Two 160-bit samples are a prime scan plus two.  One scan too many
        # shifts the samples as one too few does.
        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                self.last_script = script
                return " ".join(["0" * 256] * self.n_scans)

        t = FakeQuartus()
        t.select_chain(5)
        for on_control_chain, instance in ((False, 2), (True, 5)):
            for t.n_scans in (2, 4):
                with self.subTest(on_control_chain=on_control_chain, scans=t.n_scans):
                    with self.assertRaises(BurstIntegrityError):
                        t.read_sample_block(0x0100, 2, 160, on_control_chain=on_control_chain)
                    for line in t.last_script.splitlines():
                        if "-length 256" in line:
                            self.assertIn(f"-instance_index {instance} ", line)

    def test_wide_standalone_ela_bursts_on_the_data_chain(self):
        # fcapz_ela_intel has its burst engine on DATA_CHAIN at every width
        # (BUG-352): four 64-bit samples or five 48-bit timestamps per scan.
        for timestamp, width in ((False, 64), (True, 48)):
            with self.subTest(timestamp=timestamp):
                values = [(0xA0 + i) << (width - 8) | i for i in range(6)]
                per = 256 // width
                scans = [0] + [
                    sum(v << (width * i) for i, v in enumerate(values[k:k + per]))
                    for k in range(0, len(values), per)
                ]

                class FakeQuartus(QuartusStpTransport):
                    def _send(self, script):
                        self.last_script = script
                        return quartus_primed(script, " ".join(f"{v:0256b}" for v in scans))

                t = FakeQuartus()
                if timestamp:
                    out = t.read_timestamp_block_single_chain(
                        0x1100, 6, width, on_control_chain=False
                    )
                    self.assertEqual(out, values)
                else:
                    out = t.read_sample_block(0x0100, 6, width, on_control_chain=False)
                    self.assertEqual(
                        out, [w for v in values for w in (v & 0xFFFF_FFFF, v >> 32)]
                    )
                for line in t.last_script.splitlines():
                    if "-length 256" in line:
                        self.assertIn("-instance_index 2 ", line)
                    elif "-length 49" in line:
                        self.assertIn("-instance_index 1 ", line)
                # Both BURST_PTR writes ask for the right lane: bit 31 for
                # timestamps, and never bit 30, which adds run counts.
                frames = re.findall(r"-length 49 .*?-dr_value ([01]{49})", t.last_script)
                pointers = [
                    int(f, 2) for f in frames if int(f, 2) >> 32 & 0xFFFF == 0x002C
                ]
                self.assertEqual([p >> 48 for p in pointers], [1, 1])
                self.assertEqual([p >> 30 & 3 for p in pointers], [2 * timestamp] * 2)

    def test_a_sample_burst_past_the_data_base_is_refused_before_any_scan(self):
        # A burst always starts at the capture's first sample.
        t = QuartusStpTransport()
        t._send = MagicMock()  # type: ignore[method-assign]
        for on_control_chain in (False, True):
            with self.subTest(on_control_chain=on_control_chain):
                with self.assertRaises(BurstUnavailableError):
                    t.read_sample_block(0x0108, 1, 64, on_control_chain=on_control_chain)
        t._send.assert_not_called()

    def test_sample_width_outside_the_burst_dr_is_refused_before_any_scan(self):
        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                raise AssertionError("no scan may run")

        for width in (0, 257):
            with self.subTest(width=width), self.assertRaises(BurstUnavailableError):
                FakeQuartus().read_sample_block(0x0100, 2, width)

    def test_read_timestamp_block_single_chain_sets_timestamp_bit(self):
        # Four 32-bit timestamps pack into one 256-bit scan (8 per scan), plus
        # one discarded prime scan -- read on the active chain, not the ELA's.
        ts = [10, 21, 33, 48]
        val = 0
        for i, v in enumerate(ts):
            val |= (v & 0xFFFFFFFF) << (32 * i)
        payload = " ".join(["0" * 256, f"{val:0256b}"])

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                self.last_script = script
                return quartus_primed(script, payload)

        t = FakeQuartus()
        t.select_chain(5)  # the monitor's single BSCAN instance
        out = t.read_timestamp_block_single_chain(0x1100, len(ts), 32)

        self.assertEqual(out, ts)
        # Burst pointer must assert the timestamp-select bit (0x80000000), unlike
        # the sample burst which starts at sample 0.
        ts_frame = (1 << 48) | (t.ADDR_BURST_PTR << 32) | 0x80000000
        sample_frame = (1 << 48) | (t.ADDR_BURST_PTR << 32)
        self.assertIn(f"{ts_frame:049b}", t.last_script)
        self.assertNotIn(f"{sample_frame:049b}", t.last_script)
        # Same single-chain routing as the sample burst: active chain, not chain 2.
        self.assertIn("-instance_index 5", t.last_script)
        self.assertNotIn("-instance_index 2", t.last_script)

    def test_send_times_out_waiting_for_sentinel(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        proc.kill = MagicMock()
        t = QuartusStpTransport(read_timeout_sec=0.01)
        _install_session(t, proc)
        with self.assertRaises(TimeoutError):
            t._send("puts hello")
        proc.kill.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "reconnect|not connected"):
            t._send("puts again")

    def test_send_raises_runtime_error_on_tcl_error(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=0.01)
        session = _install_session(t, proc)
        session.out.put("ERROR: virtual dr failed\n")
        session.out.put(f"{QuartusStpTransport._SENTINEL}\n")
        with self.assertRaisesRegex(RuntimeError, "virtual dr failed"):
            t._send("device_virtual_dr_shift")

    def test_send_strips_quartus_prompt_prefixes(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=0.01)
        session = _install_session(t, proc)
        session.out.put("tcl> tcl> 0001\n")
        session.out.put(f"tcl> {QuartusStpTransport._SENTINEL}\n")
        self.assertEqual(t._send("device_virtual_dr_shift"), "0001")

    def test_send_strips_quartus_continuation_prompts_and_raises_error(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=0.01)
        session = _install_session(t, proc)
        session.out.put("> > > 1\n")
        session.out.put("> > ERROR: virtual dr shift failed\n")
        session.out.put("> >     while executing device_virtual_dr_shift\n")
        session.out.put(f"> {QuartusStpTransport._SENTINEL}\n")
        with self.assertRaisesRegex(RuntimeError, "while executing"):
            t._send("device_virtual_dr_shift")

    def test_prettify_device_name_strips_position_prefix(self):
        pretty = QuartusStpTransport._prettify_device_name
        # quartus_stp echoes "@N: <device>" -- @N is the chain position, not part
        # of the device; strip it and collapse whitespace.
        self.assertEqual(
            pretty("@1: A5EB013BB23BCS  (0x4362C0DD)"),
            "A5EB013BB23BCS (0x4362C0DD)",
        )
        self.assertEqual(pretty("EP4CE6 (0x020F10DD)"), "EP4CE6 (0x020F10DD)")
        # Empty / whitespace -> None so the UI omits the device rather than
        # showing a blank.
        self.assertIsNone(pretty(""))
        self.assertIsNone(pretty("   "))

    def test_send_translates_missing_instance_to_no_cores(self):
        # quartus_stp reports "virtual JTAG instance cannot be found" only when
        # the FPGA carries no fpgacapZero cores -- surface that plainly, and do
        # not leak JTAG/cable-fault wording (the connection is fine).
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=0.01)
        session = _install_session(t, proc)
        session.out.put("ERROR: The specified virtual JTAG instance cannot be found.\n")
        session.out.put(f"{QuartusStpTransport._SENTINEL}\n")
        with self.assertRaisesRegex(RuntimeError, "No fpgacapZero-compatible cores") as ctx:
            t._send("device_virtual_dr_shift")
        msg = str(ctx.exception)
        self.assertNotIn("JTAG", msg)
        self.assertNotIn("virtual JTAG instance", msg)

    def test_send_rejects_sentinel_collision(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport()
        _install_session(t, proc)
        with self.assertRaises(ValueError):
            t._send(f"puts {QuartusStpTransport._SENTINEL}")

    def test_write_reg_uses_virtual_dr_scan(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return "0" * 49

        t = FakeQuartus()
        t.write_reg(0x1234, 0xDEADBEEF)
        expected = (1 << 48) | (0x1234 << 32) | 0xDEADBEEF
        self.assertEqual(len(scripts), 1)
        self.assertEqual(scripts[0].count("device_virtual_dr_shift"), 1)
        self.assertIn(f"-length 49 -dr_value {expected:049b}]", scripts[0])
        self.assertTrue(scripts[0].startswith("device_lock"))

    def test_open_device_auto_script_errors_on_multiple_quartus_cables(self):
        script = QuartusStpTransport()._open_device_script()
        self.assertIn("get_hardware_names", script)
        self.assertIn("multiple Quartus JTAG cables found; pass --hardware", script)
        self.assertIn('string match "@1*"', script)

    def test_read_reg_choreography(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return f"{0x12345678:049b}"

        t = FakeQuartus()
        self.assertEqual(t.read_reg(0x20), 0x12345678)
        self.assertEqual(len(scripts), 1)
        self.assertEqual(scripts[0].count("device_lock"), 1)
        self.assertEqual(scripts[0].count("device_unlock"), 1)
        self.assertEqual(scripts[0].count("device_virtual_ir_shift"), 1)
        self.assertEqual(scripts[0].count("device_virtual_dr_shift"), 2)
        self.assertIn("device_run_test_idle", scripts[0])

    def test_raw_dr_scan_batch_uses_one_lock_window(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return "0001 0010"

        t = FakeQuartus()
        self.assertEqual(t.raw_dr_scan_batch([(1, 4), (2, 4)]), [1, 2])
        self.assertEqual(scripts[0].count("device_lock"), 1)
        self.assertEqual(scripts[0].count("device_unlock"), 1)
        self.assertEqual(scripts[0].count("device_virtual_ir_shift"), 1)
        self.assertEqual(scripts[0].count("device_virtual_dr_shift"), 2)

    def test_raw_dr_scan_batch_empty_is_noop(self):
        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                raise AssertionError("empty raw_dr_scan_batch should not send Tcl")

        self.assertEqual(FakeQuartus().raw_dr_scan_batch([]), [])

    def test_raw_scan_chain_override_does_not_mutate_active_chain(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return "0" * 49

        t = FakeQuartus()
        t.select_chain(1)
        t.raw_dr_scan(0, 49, chain=5)
        self.assertIn("-instance_index 5", scripts[-1])
        self.assertEqual(t._active_chain, 1)

    def test_raw_scan_batch_chain_override_does_not_mutate_active_chain(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return "0000"

        t = FakeQuartus()
        t.select_chain(1)
        t.raw_dr_scan_batch([(0, 4)], chain=3)
        self.assertIn("-instance_index 3", scripts[-1])
        self.assertEqual(t._active_chain, 1)

    def test_read_reg_uses_configurable_lock_timeout_and_idle_cycles(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return f"{0x12345678:049b}"

        t = FakeQuartus(lock_timeout_ms=5000, read_idle_cycles=42)
        t.read_reg(0x20)
        self.assertIn("device_lock -timeout 5000", scripts[0])
        self.assertIn("device_run_test_idle -num_clocks 42", scripts[0])

    def test_virtual_ir_result_is_discarded(self):
        script = QuartusStpTransport()._virtual_ir_tcl(1)
        self.assertIn("set __fcapz_ir_discard [device_virtual_ir_shift", script)
        self.assertIn("-no_captured_ir_value]", script)

    def test_send_returns_final_non_error_result_line(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=0.01)
        session = _install_session(t, proc)
        session.out.put("tcl> 0\n")
        session.out.put("tcl> 0001\n")
        session.out.put(f"tcl> {QuartusStpTransport._SENTINEL}\n")
        self.assertEqual(t._send("device_virtual_dr_shift"), "0001")

    def test_read_block_uses_one_lock_window(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return f"{0x11111111:049b} {0x22222222:049b}"

        t = FakeQuartus()
        self.assertEqual(t.read_block(0x20, 2), [0x11111111, 0x22222222])
        self.assertEqual(scripts[0].count("device_lock"), 1)
        self.assertEqual(scripts[0].count("device_unlock"), 1)
        self.assertEqual(scripts[0].count("device_virtual_ir_shift"), 1)
        self.assertEqual(scripts[0].count("device_virtual_dr_shift"), 4)

    def test_read_block_data_window_uses_burst_data_chain(self):
        scripts: list[str] = []
        packed = sum(value << (idx * 8) for idx, value in enumerate([1, 2, 3, 4, 5]))
        sample_width_reads: list[int] = []

        class FakeQuartus(QuartusStpTransport):
            def read_reg(self, addr):
                sample_width_reads.append(addr)
                return 8

            def _send(self, script):
                scripts.append(script)
                return quartus_primed(script, f"{0:0256b} {packed:0256b}")

        t = FakeQuartus(burst_data_chain=7, burst_prefill_idle_cycles=123)
        t.select_chain(5)
        self.assertEqual(t.read_block(0x0100, 5), [1, 2, 3, 4, 5])
        self.assertEqual(sample_width_reads, [0x000C])
        self.assertEqual(len(scripts), 1)
        self.assertIn("-instance_index 5", scripts[0])
        self.assertIn("-instance_index 7", scripts[0])
        self.assertIn("device_run_test_idle -num_clocks 123", scripts[0])
        self.assertIn("-length 256", scripts[0])

    def test_quartus_burst_primes_data_chain_before_returned_scans(self):
        scripts: list[str] = []
        stale = self._quartus_burst_token([0xEE] * 32)
        fresh0 = self._quartus_burst_token(list(range(32)))
        fresh1 = self._quartus_burst_token(list(range(32, 64)))

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return quartus_primed(script, f"{stale} {fresh0} {fresh1}")

        t = FakeQuartus()
        t._burst_sample_width = lambda: 8
        self.assertEqual(t._read_block_burst(33), list(range(33)))
        self.assertEqual(len(scripts), 1)  # one pass, no repeat
        self.assertEqual(scripts[0].count("-length 256"), 4)  # sync, prime, 2 data

    def test_quartus_timestamp_burst_primes_and_selects_timestamp_stream(self):
        scripts: list[str] = []
        stale = self._quartus_burst_token([0xEE] * 8, element_width=32)
        fresh = self._quartus_burst_token(list(range(8)), element_width=32)

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return quartus_primed(script, f"{stale} {fresh}")

        t = FakeQuartus()
        self.assertEqual(
            t._read_block_burst(8, timestamp=True, element_width=32),
            list(range(8)),
        )
        timestamp_frame = (1 << 48) | (t.ADDR_BURST_PTR << 32) | 0x80000000
        self.assertIn(t._int_to_shift_string(timestamp_frame, t.DR_BITS), scripts[0])
        self.assertEqual(scripts[0].count("-length 256"), 3)  # sync, prime, 1 data

    def test_quartus_run_length_burst_selects_the_count_stream(self):
        """Run counts burst on the timestamp lane with BURST_PTR[31:30] = 0b11."""
        scripts: list[str] = []
        stale = self._quartus_burst_token([0xEE] * 16, element_width=16)
        fresh = self._quartus_burst_token(list(range(16)), element_width=16)

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return quartus_primed(script, f"{stale} {fresh}")

        t = FakeQuartus()
        self.assertEqual(t.read_run_length_block(16, 16), list(range(16)))
        count_frame = (1 << 48) | (t.ADDR_BURST_PTR << 32) | 0xC0000000
        self.assertIn(t._int_to_shift_string(count_frame, t.DR_BITS), scripts[0])
        with self.assertRaises(BurstUnavailableError):
            FakeQuartus(burst=False).read_run_length_block(16, 16)

    def test_quartus_failed_burst_is_raised_not_read_around(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return f"{1:049b} {2:049b}"

        t = FakeQuartus()
        t._read_block_burst = MagicMock(side_effect=RuntimeError("DATA_CHAIN missing"))  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "DATA_CHAIN missing"):
            t.read_block(0x0100, 2)
        with self.assertRaisesRegex(RuntimeError, "DATA_CHAIN missing"):
            t.read_timestamp_block(0x1100, 2, 32)
        self.assertTrue(t._burst_available)  # still declared, never probed
        self.assertEqual(scripts, [])

    def test_quartus_without_burst_reads_the_window(self):
        scripts: list[str] = []

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                return f"{4:049b} {5:049b}"

        t = FakeQuartus(burst=False)
        t._read_block_burst = MagicMock()  # type: ignore[method-assign]
        self.assertEqual(t.read_timestamp_block(0x1100, 2, 32), [4, 5])
        self.assertEqual(t.read_block(0x0100, 2), [4, 5])
        t._read_block_burst.assert_not_called()
        self.assertEqual(len(scripts), 2)
        for call in (
            lambda: t.read_sample_block(0x0100, 2, 64),
            lambda: t.read_timestamp_block_single_chain(0x1100, 2, 32),
        ):
            with self.assertRaises(BurstUnavailableError):
                call()

    def _quartus_sync_script(self, *, sync: bool, single_chain: bool) -> str:
        scripts: list[str] = []
        n = 4

        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                scripts.append(script)
                out = " ".join(["0" * 256] * (n + 1 if single_chain else 2))
                return quartus_primed(script, out)

        t = FakeQuartus()
        t._fresh_burst_echo = t._burst_echo  # one marker, so scripts compare
        t.burst_start_sync = sync
        if single_chain:
            t.read_sample_block(0x0100, n, 256)
        else:
            t._burst_sample_width = lambda: 8
            t._read_block_burst(n)
        self.assertEqual(len(scripts), 1)
        return scripts[0]

    def test_quartus_burst_start_sync_rewrites_the_pointer(self):
        """burst_start_sync adds one unreturned burst scan and a second
        BURST_PTR write ahead of the prime; the returned scans are unchanged.
        A burst on the data chain has them whatever the flag says."""
        for single_chain in (False, True):
            with self.subTest(single_chain=single_chain):
                plain = self._quartus_sync_script(sync=False, single_chain=single_chain)
                synced = self._quartus_sync_script(sync=True, single_chain=single_chain)

                def ptr_writes(script: str) -> int:
                    # The single-chain burst ends in a 49-bit drain read.
                    return script.count("-length 49") - script.count("_drain_discard")

                if single_chain:
                    self.assertNotIn("_sync", plain)
                    self.assertEqual(ptr_writes(plain), 1)
                    self.assertEqual(
                        synced.count("-length 256"), plain.count("-length 256") + 1
                    )
                    self.assertEqual(synced.count("lappend"), plain.count("lappend"))
                else:
                    self.assertEqual(plain, synced)
                self.assertEqual(ptr_writes(synced), 2)
                sync_at = synced.index("_sync")
                ptr_writes = [m.start() for m in re.finditer("-length 49", synced)]
                self.assertLess(ptr_writes[0], sync_at)
                self.assertLess(sync_at, ptr_writes[1])

    def test_read_block_zero_words_is_noop(self):
        class FakeQuartus(QuartusStpTransport):
            def _send(self, script):
                raise AssertionError("zero-word read_block should not send Tcl")

        self.assertEqual(FakeQuartus().read_block(0x20, 0), [])

    def test_locked_script_rejects_empty_body(self):
        with self.assertRaises(ValueError):
            QuartusStpTransport()._locked_script(
                body=[],
                status="__status",
                error="__error",
            )

    def test_connect_send_close_with_fake_quartus_stp(self):
        fake_stp = ROOT / "tests" / "fixtures" / "fake_quartus_stp.py"
        t = QuartusStpTransport(
            quartus_stp_argv=[sys.executable, str(fake_stp), "-s"],
            read_timeout_sec=2.0,
        )
        t.connect()
        try:
            wide_frame = (1 << 48) | (1 << 47) | 1
            self.assertEqual(t.raw_dr_scan(wide_frame, 49), wide_frame)
            self.assertEqual(t.read_reg(0x20), 0x12345678)
            self.assertEqual(t.read_block(0x20, 2), [1, 2])
            self.assertEqual(t.raw_dr_scan_batch([(0x11, 49), (0x22, 49)]), [0x11, 0x22])
        finally:
            t.close()

    # -- close() must not return while quartus_stp still holds the cable -----

    @staticmethod
    def _fake_quartus(name="fake_quartus_stp.py", **kwargs):
        return QuartusStpTransport(
            quartus_stp_argv=[sys.executable, str(ROOT / "tests" / "fixtures" / name), "-s"],
            read_timeout_sec=5.0,
            **kwargs,
        )

    def test_quartus_close_waits_for_the_process_to_exit(self):
        """A second connection cannot open the USB-Blaster while the first
        quartus_stp is alive, so close() must not return before it is gone."""
        t = self._fake_quartus()
        t.connect()
        proc = t._proc
        self.assertIsNotNone(proc)
        t.close()
        self.assertIsNotNone(proc.poll(), "close() returned with quartus_stp still running")
        self.assertIsNone(t._proc)
        t.close()  # idempotent, per the Transport contract

    def test_quartus_close_actually_sends_close_device(self):
        """close() must run Quartus' own teardown, not just kill the process.

        _send refuses to talk to a poisoned transport, so marking the session
        closed before the teardown silently skips close_device and leaves the
        cable to be freed by process exit alone -- with the failure swallowed
        by close()'s own except.
        """
        sent = []

        class Spy(QuartusStpTransport):
            def _send(self, script, **kwargs):
                try:
                    out = super()._send(script, **kwargs)
                except Exception as exc:
                    sent.append((type(exc).__name__, script))
                    raise
                sent.append(("OK", script))
                return out

        t = Spy(
            quartus_stp_argv=[
                sys.executable,
                str(ROOT / "tests" / "fixtures" / "fake_quartus_stp.py"),
                "-s",
            ],
            read_timeout_sec=5.0,
        )
        t.connect()
        t.close()
        teardown = [(kind, s) for kind, s in sent if "close_device" in s]
        self.assertEqual(len(teardown), 1, f"close_device not attempted: {sent}")
        self.assertEqual(
            teardown[0][0], "OK", f"close_device was attempted but failed: {teardown}"
        )

    def test_quartus_close_kills_a_process_that_ignores_exit(self):
        t = self._fake_quartus("fake_quartus_stp_stubborn.py")
        t.CLOSE_GRACE_SEC = 0.3
        t.CLOSE_TERM_SEC = 0.3
        t.CLOSE_KILL_SEC = 2.0
        t.connect()
        proc = t._proc
        t.close()
        self.assertIsNotNone(proc.poll(), "close() left an unkillable quartus_stp running")

    def test_quartus_close_then_connect_starts_a_clean_session(self):
        """The reconnect path a script takes when it opens a second session."""
        t = self._fake_quartus()
        t.connect()
        first = t._proc
        t.close()
        t.connect()
        try:
            self.assertIsNot(t._proc, first)
            self.assertEqual(t.read_reg(0x20), 0x12345678)
        finally:
            t.close()

    def test_quartus_close_is_bounded_while_another_request_holds_the_io_lock(self):
        """A stalled request elsewhere must not stop close() reaching kill.

        The graceful teardown needs the I/O lock; if another thread's request
        is stuck holding it, close() has to give up on that and escalate
        rather than wait for the lock forever.
        """
        t = self._fake_quartus()
        t.CLOSE_GRACE_SEC = 0.3
        t.CLOSE_TERM_SEC = 0.5
        t.CLOSE_KILL_SEC = 1.0
        t.connect()
        proc = t._proc
        t._stp_io_lock.acquire()  # a request on another thread, stalled
        try:
            closer = threading.Thread(target=t.close, daemon=True)
            closer.start()
            closer.join(timeout=5)
            self.assertFalse(closer.is_alive(), "close() blocked on the I/O lock")
            self.assertIsNotNone(proc.poll(), "close() returned with quartus_stp alive")
        finally:
            t._stp_io_lock.release()

    def test_quartus_send_deadline_is_not_reset_by_chatter(self):
        """With a timeout, output that never contains the sentinel must not
        keep a request alive: the deadline covers the whole response."""
        proc = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=30.0)
        session = _install_session(t, proc)
        stop = threading.Event()

        def chatter():
            while not stop.is_set():
                session.out.put("tcl> still working\n")
                stop.wait(0.01)

        feeder = threading.Thread(target=chatter, daemon=True)
        feeder.start()
        outcome = []

        def request():
            try:
                t._send("puts hello", timeout=0.2)
                outcome.append("returned")
            except TimeoutError:
                outcome.append("timeout")

        try:
            worker = threading.Thread(target=request, daemon=True)
            worker.start()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive(), "chatter kept resetting the deadline")
            self.assertEqual(outcome, ["timeout"])
        finally:
            stop.set()
            feeder.join(timeout=2)

    def test_quartus_stale_timeout_does_not_kill_the_replacement_session(self):
        """A request that times out on the old session must retire THAT
        session only, and reap it, even if connect() has already installed a
        new one on the transport."""
        old = MagicMock()
        old.poll.return_value = None
        new = MagicMock()
        new.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=0.3)
        _install_session(t, old)
        sent = threading.Event()
        old.stdin.flush.side_effect = lambda: sent.set()
        outcome = []

        def request():
            try:
                t._send("puts hello")
                outcome.append("returned")
            except TimeoutError:
                outcome.append("timeout")

        worker = threading.Thread(target=request, daemon=True)
        worker.start()
        self.assertTrue(sent.wait(timeout=5), "request never reached the old session")
        # What connect() does while that request is still waiting.
        replacement = _install_session(t, new)
        worker.join(timeout=5)

        self.assertEqual(outcome, ["timeout"])
        old.kill.assert_called()
        new.kill.assert_not_called()
        self.assertIs(t._session, replacement, "the stale timeout detached the new session")
        self.assertFalse(replacement.dead, "the stale timeout marked the new session dead")
        old.wait.assert_called()  # reaped, not just signalled
        old.stdout.close.assert_called()

    def test_quartus_connect_retires_a_session_still_open(self):
        """connect() on an open transport must not leak the previous process,
        which would otherwise keep holding the cable with nothing to close it."""
        t = self._fake_quartus()
        t.connect()
        first = t._proc
        t.connect()
        try:
            self.assertIsNotNone(first.poll(), "the replaced quartus_stp is still running")
            self.assertEqual(t.read_reg(0x20), 0x12345678)
        finally:
            t.close()

    def test_quartus_connect_failure_does_not_orphan_the_process(self):
        """A failed open must not leave quartus_stp holding the cable."""
        leaked = []

        class FailingOpen(QuartusStpTransport):
            def _open_device_script(self):
                leaked.append(self._proc)
                raise RuntimeError("cable busy")

        t = FailingOpen(
            quartus_stp_argv=[
                sys.executable,
                str(ROOT / "tests" / "fixtures" / "fake_quartus_stp.py"),
                "-s",
            ],
            read_timeout_sec=5.0,
        )
        with self.assertRaises(RuntimeError):
            t.connect()
        self.assertIsNone(t._proc)
        self.assertEqual(len(leaked), 1)
        self.assertIsNotNone(leaked[0].poll(), "connect() failure orphaned quartus_stp")

    # -- review repros: each failed against the previous lifecycle design ----

    def test_quartus_late_response_is_not_read_as_the_next_request(self):
        """A request that times out may still get its answer later.  The next
        request must refuse the session rather than take that answer as its
        own -- it would return another register's value."""
        retiring = threading.Event()

        class Spy(QuartusStpTransport):
            def _retire_session(self, *args):
                retiring.set()
                super()._retire_session(*args)

        proc = MagicMock()
        proc.poll.return_value = None
        t = Spy(read_timeout_sec=5.0)
        session = _install_session(t, proc)
        outcome = []

        def request_a():
            try:
                t._send("puts A", timeout=0.2)
                outcome.append("returned")
            except TimeoutError:
                outcome.append("timeout")

        # Holding the lifecycle lock stalls A between releasing the I/O lock
        # and retiring its session: the window in which B can get in.
        t._life_lock.acquire()
        try:
            a = threading.Thread(target=request_a, daemon=True)
            a.start()
            self.assertTrue(retiring.wait(timeout=5), "request A never timed out")
            session.out.put(f"tcl> {0x11111111:049b}\n")  # A's late answer
            session.out.put(f"tcl> {QuartusStpTransport._SENTINEL}\n")
            with self.assertRaisesRegex(RuntimeError, "reconnect"):
                t._send("puts B")
        finally:
            t._life_lock.release()
        a.join(timeout=5)
        self.assertEqual(outcome, ["timeout"])

    def test_quartus_close_cancels_a_connect_stuck_in_its_handshake(self):
        """The GUI cancels a connect by calling close() from another thread.
        An open_device that keeps printing without ever finishing must not
        make that close() wait for the connect to give up by itself."""
        t = self._fake_quartus("fake_quartus_stp_chatty.py")
        t.read_timeout_sec = 30.0
        t.CLOSE_GRACE_SEC = 0.3
        t.CLOSE_TERM_SEC = 0.3
        t.CLOSE_KILL_SEC = 1.0
        outcome = []

        def connect():
            try:
                t.connect()
                outcome.append("connected")
            except Exception as exc:
                outcome.append(type(exc).__name__)

        connector = threading.Thread(target=connect, daemon=True)
        connector.start()
        deadline = time.monotonic() + 5
        while t._proc is None and time.monotonic() < deadline:
            time.sleep(0.01)
        proc = t._proc
        self.assertIsNotNone(proc, "connect() never started quartus_stp")
        self.addCleanup(proc.kill)
        closer = threading.Thread(target=t.close, daemon=True)
        closer.start()
        closer.join(timeout=5)
        self.assertFalse(closer.is_alive(), "close() waited on the stuck connect()")
        connector.join(timeout=5)
        self.assertFalse(connector.is_alive(), "connect() never unwound")
        self.assertEqual(len(outcome), 1)
        self.assertNotEqual(outcome, ["connected"])
        self.assertIsNotNone(proc.poll(), "the cancelled quartus_stp is still running")
        self.assertIsNone(t._proc)

    def test_quartus_cancel_takes_no_lock(self):
        """cancel_active runs on another thread from the call it aborts and
        must not wait on a lock that call holds; connect() holds _life_lock
        through its open handshake."""
        proc = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=5.0)
        session = _install_session(t, proc)
        t._life_lock.acquire()
        try:
            canceller = threading.Thread(target=t.cancel, daemon=True)
            canceller.start()
            canceller.join(timeout=2)
            self.assertFalse(canceller.is_alive(), "cancel() waited on _life_lock")
        finally:
            t._life_lock.release()
        proc.kill.assert_called()
        self.assertTrue(session.dead)

    def test_quartus_cancel_before_the_session_is_published_aborts_connect(self):
        """A cancel landing before connect() has started quartus_stp has no
        process to kill; connect() must still refuse to finish the open."""
        t = self._fake_quartus()
        t.cancel()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            t.connect()
        self.assertIsNone(t._proc)
        t.connect()  # the refused connect consumed the cancel
        self.addCleanup(t.close)
        self.assertIsNotNone(t._proc)

    def test_quartus_concurrent_closes_both_return_and_reap(self):
        """A second close() arriving while the first is still tearing down
        waits its turn or kills the session; either way both return and the
        process is gone."""
        t = self._fake_quartus("fake_quartus_stp_stubborn.py")
        t.CLOSE_GRACE_SEC = 1.5
        t.CLOSE_TERM_SEC = 0.3
        t.CLOSE_KILL_SEC = 1.0
        t.connect()
        proc = t._proc
        self.addCleanup(proc.kill)
        first = threading.Thread(target=t.close, daemon=True)
        second = threading.Thread(target=t.close, daemon=True)
        first.start()
        time.sleep(0.1)
        second.start()
        first.join(timeout=10)
        second.join(timeout=10)
        self.assertFalse(first.is_alive() or second.is_alive(), "a close() never returned")
        self.assertIsNotNone(proc.poll(), "quartus_stp survived two closes")
        self.assertIsNone(t._proc)

    def test_quartus_close_returns_while_a_child_holds_the_output_pipes(self):
        """If quartus_stp leaves a child holding its stdout/stderr, the drain
        threads never see EOF.  Closing a pipe one of them is still reading
        blocks, so close() must leave that pipe open rather than hang."""
        pid_file = Path(tempfile.mkdtemp()) / "child.pid"
        t = QuartusStpTransport(
            quartus_stp_argv=[
                sys.executable,
                str(ROOT / "tests" / "fixtures" / "fake_quartus_stp_spawner.py"),
                str(pid_file),
            ],
            read_timeout_sec=5.0,
        )
        t.CLOSE_JOIN_SEC = 0.2
        t.connect()
        child = int(pid_file.read_text())
        self.addCleanup(os.kill, child, signal.SIGTERM)
        proc = t._proc
        closer = threading.Thread(target=t.close, daemon=True)
        closer.start()
        closer.join(timeout=10)
        self.assertFalse(closer.is_alive(), "close() blocked on a pipe still being read")
        self.assertIsNotNone(proc.poll())
        self.assertIsNone(t._proc)

    def test_quartus_failed_drain_thread_start_does_not_leak_the_process(self):
        """The session is not published until its threads run, so a failure
        starting them must reap the process itself: no close() can find it."""
        real_start = threading.Thread.start
        real_popen = subprocess.Popen
        starts = []
        spawned = []

        def flaky_start(thread):
            starts.append(thread)
            if len(starts) == 2:
                raise RuntimeError("can't start new thread")
            real_start(thread)

        def recording_popen(*args, **kwargs):
            spawned.append(real_popen(*args, **kwargs))
            return spawned[-1]

        t = self._fake_quartus("fake_quartus_stp_stubborn.py")
        with patch.object(threading.Thread, "start", flaky_start), patch.object(
            subprocess, "Popen", recording_popen
        ):
            with self.assertRaisesRegex(RuntimeError, "can't start new thread"):
                t.connect()
        self.assertEqual(len(spawned), 1)
        self.addCleanup(spawned[0].kill)
        self.assertIsNotNone(spawned[0].poll(), "the unpublished quartus_stp is still running")
        self.assertIsNone(t._proc)

    def test_quartus_interrupted_request_leaves_no_answer_for_the_next(self):
        """A request interrupted after sending (Ctrl+C) may still get its
        answer.  The next request must refuse the session, not read it."""

        class Interrupting:
            def __init__(self):
                self.q = queue.Queue()
                self.interrupted = False

            def put(self, item):
                self.q.put(item)

            def get(self, timeout=None):
                if not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt
                return self.q.get(timeout=timeout)

        proc = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=1.0)
        out = Interrupting()
        _install_session(t, proc, out=out)
        with self.assertRaises(KeyboardInterrupt):
            t._send("puts A")
        out.put(f"tcl> {0x11111111:049b}\n")  # A's answer, arriving late
        out.put(f"tcl> {QuartusStpTransport._SENTINEL}\n")
        with self.assertRaisesRegex(RuntimeError, "reconnect"):
            t._send("puts B")

    def test_quartus_request_during_reconnect_sees_one_whole_session(self):
        """A request that arrives the instant a reconnect makes its session
        visible must get the new process together with the new output queue,
        never the new process with the old queue."""
        raced = []

        class Racing(QuartusStpTransport):
            armed = False

            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                if self.armed and name == "_session" and value is not None:
                    self.armed = False
                    worker = threading.Thread(target=self._race, daemon=True)
                    worker.start()
                    worker.join(timeout=10)

            def _race(self):
                try:
                    raced.append(self.read_reg(0x20))
                except Exception as exc:
                    raced.append(exc)

        t = Racing(
            quartus_stp_argv=[
                sys.executable,
                str(ROOT / "tests" / "fixtures" / "fake_quartus_stp.py"),
                "-s",
            ],
            read_timeout_sec=5.0,
        )
        t.connect()
        try:
            t.armed = True
            t.connect()  # retires the first session, then publishes a new one
            self.assertEqual(len(raced), 1, "the racing request never ran")
            self.assertNotIsInstance(raced[0], ConnectionError, repr(raced[0]))
            self.assertEqual(t.opened_device, "FAKE_FPGA")
            self.assertEqual(t.read_reg(0x20), 0x12345678)
        finally:
            t.close()

    def test_quartus_send_deadline_holds_while_output_is_queued(self):
        """Queue.get(timeout=0) still returns a queued line, so a deadline
        enforced only through get() never fires while output is backed up."""

        class Endless:
            """An output queue that is never empty and never has the sentinel."""

            def get(self, timeout=None):
                time.sleep(0.001)
                return "tcl> still working\n"

        proc = MagicMock()
        proc.poll.return_value = None
        t = QuartusStpTransport(read_timeout_sec=30.0)
        _install_session(t, proc, out=Endless())
        outcome = []

        def request():
            try:
                t._send("puts hello", timeout=0.2)
                outcome.append("returned")
            except TimeoutError:
                outcome.append("timeout")

        worker = threading.Thread(target=request, daemon=True)
        worker.start()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), "queued output kept the request past its deadline")
        self.assertEqual(outcome, ["timeout"])
        proc.kill.assert_called()


# ---------------------------------------------------------------------------
# XilinxHwServerTransport failure modes
# ---------------------------------------------------------------------------

class _FakeXsdbProc:
    """Minimal stand-in for the piped xsdb process.

    ``_send`` only needs a stdin to write to and reply lines to read, so a
    canned list of reply lines is enough to exercise the framing and the
    ``check=True`` error path without launching Vivado.  Install it with
    ``_install_fake_xsdb``: ``_send`` reads the transport's stdout queue, which
    a reader thread fills from the real pipe.
    """

    def __init__(self, reply_lines):
        self.written = []
        self._replies = list(reply_lines)
        self.stdin = self
        self.stdout = self

    # stdin side
    def write(self, data):
        self.written.append(data)

    def flush(self):
        return None

    # stdout side
    def readline(self):
        if not self._replies:
            return ""
        return self._replies.pop(0) + "\n"


def _install_fake_xsdb(t, reply_lines):
    t._proc = _FakeXsdbProc(reply_lines)
    for line in reply_lines:
        t._stdout_lines.put(line + "\n")
    return t._proc


class XilinxHwServerConnectFailureTests(unittest.TestCase):
    """XilinxHwServerTransport failure modes — subprocess mocks."""

    def test_connect_raises_if_xsdb_not_found(self):
        """connect() raises RuntimeError when xsdb is not on PATH."""
        with patch("shutil.which", return_value=None):
            t = XilinxHwServerTransport()
            with self.assertRaises(RuntimeError, msg="xsdb not found"):
                t.connect()

    def test_send_raises_if_not_connected(self):
        """_send() raises RuntimeError before connect()."""
        t = XilinxHwServerTransport()
        with self.assertRaises(RuntimeError):
            t._send("puts hello")

    def test_process_exit_mid_send_raises_connection_error(self):
        """_send() raises ConnectionError when xsdb exits unexpectedly."""
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()

        t = XilinxHwServerTransport()
        t._proc = mock_proc
        t._stderr_lines = ["error: hw_server unreachable"]
        # What the reader thread pushes when the pipe reaches EOF.
        t._stdout_lines.put(None)

        with self.assertRaises(ConnectionError):
            t._send("puts hello")

    def test_send_times_out_instead_of_waiting_forever(self):
        """A live xsdb that stops answering must not wedge its caller.

        `readline()` on a process that is still running but will never emit
        the sentinel returns never. For the MCP server that call is made by
        the single hardware owner thread, so losing it would refuse every
        later command for the life of the process.
        """
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None  # still alive, just silent

        t = XilinxHwServerTransport(read_timeout_sec=0.05)
        t._proc = proc

        started = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, "sentinel"):
            t._send("puts hello")
        self.assertLess(time.monotonic() - started, 5.0)
        proc.kill.assert_called_once()

        # The stale reply is still in flight, so the transport refuses to be
        # reused rather than pairing it with the next request.
        with self.assertRaisesRegex(RuntimeError, "reconnect"):
            t._send("puts again")

    def test_a_deadline_is_not_reset_by_a_dribble_of_output(self):
        # Per-line timeouts would let a process that emits one line per
        # interval hold the caller forever without ever finishing.
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None

        t = XilinxHwServerTransport(read_timeout_sec=0.3)
        t._proc = proc
        stop = threading.Event()

        def dribble():
            while not stop.wait(0.02):
                t._stdout_lines.put("noise\n")

        feeder = threading.Thread(target=dribble, daemon=True)
        feeder.start()
        self.addCleanup(stop.set)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            t._send("puts hello")
        self.assertLess(time.monotonic() - started, 5.0)

    def test_cancel_releases_a_send_that_is_still_waiting(self):
        """cancel() from another thread must end the wait promptly.

        This is the hook the MCP watchdog uses; if it only killed the
        process and left the reader blocked, the owner thread would still
        sit out the full read budget.
        """
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = MagicMock()
        proc.poll.return_value = None

        t = XilinxHwServerTransport(read_timeout_sec=30.0)
        t._proc = proc
        outcome = []

        def call():
            try:
                t._send("puts hello")
            except BaseException as exc:
                outcome.append(exc)

        caller = threading.Thread(target=call, daemon=True)
        caller.start()
        time.sleep(0.1)
        t.cancel()
        caller.join(timeout=5.0)

        self.assertFalse(caller.is_alive(), "cancel() did not release the caller")
        self.assertTrue(outcome, "the call should have failed, not returned")
        self.assertIsInstance(outcome[0], (ConnectionError, RuntimeError))

    def test_cancel_does_not_write_to_a_stalled_stdin(self):
        """A _send stuck writing to an xsdb that stopped reading holds the
        pipe; cancel() must kill the process without writing to it."""
        proc = MagicMock()
        stdin_lock = threading.Lock()
        stdin_lock.acquire()  # the stalled writer holds it
        self.addCleanup(stdin_lock.release)

        def write(_data):
            with stdin_lock:
                pass

        proc.stdin.write.side_effect = write
        t = XilinxHwServerTransport()
        t._proc = proc
        done = threading.Event()
        canceller = threading.Thread(
            target=lambda: (t.cancel(), done.set()), daemon=True
        )
        canceller.start()
        self.assertTrue(done.wait(2.0), "cancel() blocked on stdin")
        proc.kill.assert_called_once()
        proc.stdin.write.assert_not_called()
        # The owner's thread may be mid-_send or about to close(): the
        # process stays for it to fail on and reap.
        self.assertIs(t._proc, proc)

    def test_close_when_not_connected_is_safe(self):
        """close() is idempotent when called before connect()."""
        t = XilinxHwServerTransport()
        t.close()  # must not raise

    def test_select_chain_unknown_raises_value_error(self):
        """select_chain() raises ValueError for unknown chain."""
        t = XilinxHwServerTransport()
        with self.assertRaises(ValueError):
            t.select_chain(99)

    def test_select_chain_valid_updates_active(self):
        """select_chain() stores the active chain."""
        t = XilinxHwServerTransport()
        t.select_chain(3)
        self.assertEqual(t._active_chain, 3)

    def test_ir_table_xilinx7_default(self):
        """Default ir_table matches the Xilinx 7-series preset."""
        t = XilinxHwServerTransport()
        self.assertEqual(t.ir_table, XilinxHwServerTransport.IR_TABLE_XILINX7)

    def test_ir_table_ultrascale_preset(self):
        """Single-die UltraScale uses the 7-series USER opcodes (BSDL)."""
        t = XilinxHwServerTransport(
            ir_table=XilinxHwServerTransport.IR_TABLE_US,
        )
        self.assertEqual(t.ir_table, XilinxHwServerTransport.IR_TABLE_XILINX7)

    def test_openocd_zynq_us_table_is_the_bsdl_codes(self):
        """Zynq US+ (12-bit IR): USER1-4 = 0x902, 0x903, 0x922, 0x923.  The
        hw_server table differs: xsdb translates raw scans (KV260 sweep)."""
        self.assertEqual(
            OpenOcdTransport.IR_TABLE_XILINX_ZYNQUS,
            {1: 0x902, 2: 0x903, 3: 0x922, 4: 0x923},
        )
        self.assertEqual(XilinxHwServerTransport.IR_TABLE_XILINX_ZYNQUS[1], 0x024)

    def test_connect_closes_a_live_xsdb_first(self):
        """A second connect() (two Analyzers sharing the transport) must not
        leave the first xsdb running."""
        old = MagicMock()
        t = XilinxHwServerTransport()
        t._proc = old
        with patch("shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):  # stops before a new xsdb
                t.connect()
        old.stdin.write.assert_called_with("exit\n")
        old.wait.assert_called_once()
        self.assertIsNone(t._proc)

    def test_parse_bits_u32_raises_on_no_bit_string(self):
        """_parse_bits_u32() raises RuntimeError on malformed xsdb output."""
        t = XilinxHwServerTransport()
        with self.assertRaises(RuntimeError):
            t._parse_bits_u32("some garbage output without bit string")

    # -- fpga -file target selection (debug-target namespace) ----------------
    #
    # Ground truth for these comes from a real chain with an Arty A7 (xc7a100t),
    # a KV260 (xck26) and a ZCU-class board (xczu7) attached at once, xsdb
    # 2025.2.  `targets` there is:
    #     1  xc7a100t                <- standalone FPGA: named for the part
    #     2  PS TAP  / 3 PMU / 4 PL  <- xck26
    #     5  PSU / 6 RPU / 9 APU ...
    #    14  PS TAP  / 15 PMU / 16 PL <- xczu7
    # There is no node named `xck26` anywhere in it.

    def _fake_mpsoc_send(self, calls, part="xck26"):
        """A _send that accepts only the MPSoC-shaped configuration filter."""

        def fake_send(tcl: str, *, check: bool = False) -> str:
            calls.append(tcl)
            if tcl.startswith("targets -set -filter"):
                ok = f'jtag_device_name =~ "{part}"' in tcl and 'name =~ "PS TAP"' in tcl
                if not ok:
                    raise RuntimeError(f'xsdb rejected {tcl!r}: no targets found')
            return ""

        return fake_send

    def test_config_target_on_mpsoc_selects_ps_tap_not_the_part_name(self):
        """On MPSoC the part name matches no debug target; PS TAP is the one.

        Regression: program() used to filter `targets` by the part name, which
        matches nothing on ZynqMP.  xsdb printed an error, _send swallowed it,
        `fpga -file` then programmed nothing, and the session carried on
        against whatever was already in the FPGA -- wrong data, no error.
        """
        t = XilinxHwServerTransport(fpga_name="xck26")
        calls: list[str] = []
        t._send = self._fake_mpsoc_send(calls)  # type: ignore[method-assign]
        t._select_config_target()
        sel = [c for c in calls if c.startswith("targets -set -filter")]
        self.assertTrue(sel)
        self.assertIn('name =~ "PS TAP"', sel[-1])
        # Scoped to the board: two MPSoC boards each contribute a "PS TAP".
        self.assertIn('jtag_device_name =~ "xck26"', sel[-1])

    def test_config_target_on_standalone_fpga_uses_the_part_name(self):
        """7-series/UltraScale: the device node IS named for the part."""
        t = XilinxHwServerTransport(fpga_name="xc7a100t")
        calls: list[str] = []

        def fake_send(tcl: str, *, check: bool = False) -> str:
            calls.append(tcl)
            if tcl.startswith("targets -set -filter") and 'name =~ "PS TAP"' in tcl:
                raise RuntimeError("xsdb rejected: no targets found")
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        t._select_config_target()
        sel = [c for c in calls if c.startswith("targets -set -filter")]
        # Tried the MPSoC shape first, then fell back to the part name.
        self.assertEqual(len(sel), 2)
        self.assertIn('name =~ "xc7a100t"', sel[-1])

    def test_config_target_absent_raises_instead_of_programming_nothing(self):
        """No match on either shape must fail loudly, never silently."""
        t = XilinxHwServerTransport(fpga_name="xcvu9p")

        def fake_send(tcl: str, *, check: bool = False) -> str:
            if tcl.startswith("targets -set -filter"):
                raise RuntimeError("xsdb rejected: no targets found")
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        with self.assertRaises(ConnectionError) as caught:
            t._select_config_target()
        self.assertIn("nothing", str(caught.exception))
        self.assertIn("xcvu9p", str(caught.exception))

    def test_program_checks_both_the_selection_and_the_load(self):
        """program() must run its two xsdb commands with check=True.

        Both fail by *printing* a message; unchecked, a bad bitstream looks
        exactly like a good one.
        """
        t = XilinxHwServerTransport(fpga_name="xck26")
        seen: list[tuple[str, bool]] = []

        budgets: dict[str, float | None] = {}

        def fake_send(
            tcl: str, *, check: bool = False, timeout_sec: float | None = None
        ) -> str:
            seen.append((tcl, check))
            budgets[tcl] = timeout_sec
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        t.program("C:/tmp/design.bit")
        # The load gets its own long budget; a bitstream takes minutes.
        self.assertGreaterEqual(
            budgets["fpga -file {C:/tmp/design.bit}"], t.PROGRAM_TIMEOUT_SEC
        )
        checked = {tcl: chk for tcl, chk in seen}
        self.assertTrue(
            all(chk for tcl, chk in seen if tcl.startswith(("targets -set", "fpga -file")))
        )
        self.assertIn("fpga -file {C:/tmp/design.bit}", checked)

    def test_send_check_raises_on_an_xsdb_error_line(self):
        """check=True turns a printed xsdb error into an exception."""
        t = XilinxHwServerTransport()
        _install_fake_xsdb(t, [f"{t._ERR_MARKER} no targets found", t._SENTINEL])
        with self.assertRaises(RuntimeError) as caught:
            t._send("targets -set -filter {name =~ \"nope\"}", check=True)
        self.assertIn("no targets found", str(caught.exception))

    def test_send_check_is_quiet_on_success(self):
        """A successful checked command returns empty and raises nothing."""
        t = XilinxHwServerTransport()
        _install_fake_xsdb(t, [t._SENTINEL])
        self.assertEqual(t._send("targets -set -filter {x}", check=True), "")

    def test_send_without_check_keeps_swallowing(self):
        """Default behaviour is unchanged: output is returned, not inspected."""
        t = XilinxHwServerTransport()
        _install_fake_xsdb(t, ["some output", t._SENTINEL])
        self.assertEqual(t._send("puts [jtag targets]"), "some output")

    def test_select_fpga_target_selects_present_target(self):
        """_select_fpga_target() sets the filter when the target is present."""
        t = XilinxHwServerTransport(fpga_name="xc7a100t")
        calls: list[str] = []

        def fake_send(tcl: str, check: bool = False) -> str:
            calls.append(tcl)
            return "  1  xc7a100t\n  2  xck26\n" if tcl == "puts [jtag targets]" else ""

        t._send = fake_send  # type: ignore[method-assign]
        t._select_fpga_target()
        sel = [c for c in calls if c.startswith("jtag targets -set")]
        self.assertEqual(len(sel), 1)
        self.assertIn('-filter {name =~ "xc7a100t"}', sel[0])
        # No xsdb-side polling: a target that just left the list must fail
        # the select, not be waited for.
        self.assertIn("-timeout 0", sel[0])
        # The selected node is confirmed with a scan before it is used.
        self.assertEqual(calls[-1], t._NODE_CHECK_TCL)

    def test_select_fpga_target_waits_out_empty_chain(self):
        """A transiently empty chain is polled until the target appears."""
        t = XilinxHwServerTransport(fpga_name="xc7a100t", target_wait_timeout=2.0)
        listings = iter(["", "", "  1  xc7a100t\n"])  # empty, empty, then present
        polls = {"n": 0}

        def fake_send(tcl: str, check: bool = False) -> str:
            if tcl == "puts [jtag targets]":
                polls["n"] += 1
                return next(listings, "  1  xc7a100t\n")
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        with patch("fcapz.transport.time.sleep"):
            t._select_fpga_target()
        self.assertGreaterEqual(polls["n"], 3)  # rode out the empty window

    def test_default_target_wait_outlasts_a_cable_rescan(self):
        """The default deadline outlasts the 6.2 s worst cable rescan seen."""
        self.assertGreaterEqual(XilinxHwServerTransport().target_wait_timeout, 8.0)

    def test_select_fpga_target_raises_node_not_accessible_at_once(self):
        """Once no cable is closed, a target that does not answer is an
        error, not a rescan to wait out."""
        t = XilinxHwServerTransport(fpga_name="xczu7", target_wait_timeout=5.0)
        checks = {"n": 0}

        def fake_send(tcl: str, check: bool = False) -> str:
            if tcl == "puts [jtag targets]":
                return "  1  xczu7\n"
            if tcl == t._NODE_CHECK_TCL:
                checks["n"] += 1
                raise RuntimeError("xsdb rejected: JTAG node is not accessible")
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        with patch("fcapz.transport.time.sleep") as sleep:
            with self.assertRaises(RuntimeError) as cm:
                t._select_fpga_target()
        self.assertIn("not accessible", str(cm.exception))
        self.assertEqual(checks["n"], 1)
        sleep.assert_not_called()

    def test_select_fpga_target_raises_a_select_error_at_once(self):
        """A select that fails (two boards matching the filter, say) will not
        fix itself: raised, not waited."""
        t = XilinxHwServerTransport(fpga_name="xc7a100t", target_wait_timeout=5.0)
        selects = {"n": 0}

        def fake_send(tcl: str, check: bool = False) -> str:
            if tcl == "puts [jtag targets]":
                return "  1  xc7a100t\n  2  xc7a100t\n"
            if tcl.startswith("jtag targets -set"):
                selects["n"] += 1
                raise RuntimeError("xsdb rejected: target list contains more than one entry")
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        with patch("fcapz.transport.time.sleep") as sleep:
            with self.assertRaises(RuntimeError) as cm:
                t._select_fpga_target()
        self.assertIn("more than one", str(cm.exception))
        self.assertEqual(selects["n"], 1)
        sleep.assert_not_called()

    def test_select_fpga_target_raises_other_scan_errors_at_once(self):
        """Any other scan error surfaces at once too."""
        t = XilinxHwServerTransport(fpga_name="xczu7", target_wait_timeout=5.0)
        checks = {"n": 0}

        def fake_send(tcl: str, check: bool = False) -> str:
            if tcl == "puts [jtag targets]":
                return "  1  xczu7\n"
            if tcl == t._NODE_CHECK_TCL:
                checks["n"] += 1
                raise RuntimeError("xsdb rejected: invalid register name")
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        with patch("fcapz.transport.time.sleep"):
            with self.assertRaises(RuntimeError):
                t._select_fpga_target()
        self.assertEqual(checks["n"], 1)

    def test_select_fpga_target_times_out_with_clear_error(self):
        """A never-appearing target fails with a message naming what is visible."""
        t = XilinxHwServerTransport(fpga_name="xc7a100t", target_wait_timeout=0.05)

        def fake_send(tcl: str, check: bool = False) -> str:
            return "  1  xck26\n" if tcl == "puts [jtag targets]" else ""  # never the Arty

        t._send = fake_send  # type: ignore[method-assign]
        with patch("fcapz.transport.time.sleep"):
            with self.assertRaises(ConnectionError) as cm:
                t._select_fpga_target()
        self.assertIn("xc7a100t", str(cm.exception))
        self.assertIn("xck26", str(cm.exception))

    def test_select_fpga_target_waits_for_a_cable_release_to_finish(self):
        """While hw_server reports a cable closed, a release is under way and
        the cable still open will close too: nothing is listed, selected or
        scanned until none is reported closed."""
        t = XilinxHwServerTransport(fpga_name="xczu7", target_wait_timeout=5.0)
        releases = iter(["Arty\nKV260", "Arty\nKV260\nZCU106", ""])
        calls: list[tuple[str, bool]] = []

        def fake_send(tcl: str, check: bool = False) -> str:
            calls.append((tcl, check))
            if tcl == t._CLOSED_CABLES_TCL:
                return next(releases, "")
            return "  1  xczu7\n" if tcl == "puts [jtag targets]" else ""

        t._send = fake_send  # type: ignore[method-assign]
        with patch("fcapz.transport.time.sleep"):
            t._select_fpga_target()
        sent = [tcl for tcl, _ in calls]
        self.assertEqual(sent[:3], [t._CLOSED_CABLES_TCL] * 3)
        self.assertNotIn(t._CLOSED_CABLES_TCL, sent[3:])
        self.assertTrue(all(chk for tcl, chk in calls if tcl == t._CLOSED_CABLES_TCL))
        self.assertEqual(sent[-1], t._NODE_CHECK_TCL)

    def test_a_release_unfinished_at_the_deadline_is_an_error(self):
        """A cable still closed at the deadline means the release has not
        ended: the target on a cable still open may yet drop out, so nothing
        is selected and connect fails, naming the cable."""
        t = XilinxHwServerTransport(fpga_name="xczu7", target_wait_timeout=0.0)
        calls: list[str] = []

        def fake_send(tcl: str, check: bool = False) -> str:
            calls.append(tcl)
            if tcl == t._CLOSED_CABLES_TCL:
                return "Digilent Arty A7-100T 0123456789ABC\n"
            return "  1  xczu7\n" if tcl == "puts [jtag targets]" else ""

        t._send = fake_send  # type: ignore[method-assign]
        with self.assertRaises(ConnectionError) as cm:
            t._select_fpga_target()
        self.assertIn("Digilent Arty A7-100T", str(cm.exception))
        self.assertEqual(calls, [t._CLOSED_CABLES_TCL])

    def test_closed_cables_query_names_only_cleanly_closed_cables(self):
        """Run the query in a real Tcl interpreter against xsdb-shaped target
        properties: a closed cable and one still initializing are reported;
        an open cable, a device, and a cable in an error state are not."""
        try:
            import tkinter
        except ImportError:
            self.skipTest("tkinter (Tcl) not available")
        try:
            tcl = tkinter.Tcl()
        except tkinter.TclError as exc:
            self.skipTest(f"Tcl not usable: {exc}")
        tcl.eval(
            "set ::out {}\n"
            "rename puts _puts\n"
            "proc puts {s} { lappend ::out $s }\n"
            "proc jtag {args} { return [list "
            "[dict create level 0 name {Digilent Arty} is_open 0 is_active 1 state {}] "
            "[dict create level 1 name xc7a100t is_open 0 is_active 1 state {}] "
            "[dict create level 0 name {Xilinx FT232H} is_open 1 is_active 1 state {}] "
            "[dict create level 0 name {Bad Cable} is_open 0 is_active 1 "
            "state {error: open failed}] "
            "[dict create level 0 name {New Cable} is_open 1 is_active 1 "
            "state {initializing: scanning}] ] }"
        )
        tcl.eval(XilinxHwServerTransport._CLOSED_CABLES_TCL)
        self.assertEqual(tcl.eval("set ::out"), "{Digilent Arty} {New Cable}")

    def test_parse_bits_u32_extracts_value(self):
        """_parse_bits_u32() correctly decodes a 32-bit value from LSB-first string."""
        t = XilinxHwServerTransport()
        # A 49-bit scan, LSB first, with the data in its first 32 bits.
        bits = "1" + "0" * 48  # bit[0]=1, rest=0 → value=1
        self.assertEqual(t._parse_bits_u32(bits), 1)

        # 0xA5A5A5A5 = 1010_0101_1010_0101_1010_0101_1010_0101 LSB-first
        val = 0xA5A5A5A5
        bit_str = "".join("1" if (val >> i) & 1 else "0" for i in range(49))
        self.assertEqual(t._parse_bits_u32(bit_str), val)
        self.assertEqual(t._parse_bits_u32(bit_str + "0" * 7), val)  # whole bytes
        with self.assertRaisesRegex(BurstIntegrityError, "2 scans"):
            t._parse_bits_u32(f"{bit_str} {bit_str}")

    def test_parse_block_bits_raises_on_too_few(self):
        """_parse_block_bits() raises when fewer results than expected."""
        t = XilinxHwServerTransport()
        # Only one scan but we expect 4
        bit_str = "0" * 49
        with self.assertRaises(RuntimeError):
            t._parse_block_bits(bit_str, 4)

    def test_parse_block_bits_can_skip_priming_word(self):
        """USER1 block parsing can discard a stale priming capture."""
        t = XilinxHwServerTransport()
        tokens = []
        for value in [0xDEAD_BEEF, 1, 2, 3]:
            tokens.append("".join("1" if (value >> i) & 1 else "0" for i in range(49)))

        self.assertEqual(
            t._parse_block_bits(" ".join(tokens), 3, skip_words=1),
            [1, 2, 3],
        )
        with self.assertRaisesRegex(RuntimeError, "expected 4 results, got 5"):
            t._parse_block_bits(" ".join(["0" * 49, *tokens]), 3, skip_words=1)

    def test_a_scan_of_the_wrong_length_is_refused(self):
        """Its data could start at any bit, so it must not be decoded."""
        for extra, position in ((0, "tdo"), (1, "tdo"), (1, "tdi")):
            t = XilinxHwServerTransport(dr_extra_bits=extra, dr_extra_position=position)
            t._burst_sample_width = lambda: 32
            for parse, width in (
                (t._parse_bits_u32, 49),
                (lambda out, t=t: t._parse_block_bits(out, 1), 49),
                (lambda out, t=t: t._parse_burst_bits(out, 8), 256),
                (lambda out, t=t, n=256 + extra: t._parse_scan_bits(out, 256, n), 256),
            ):
                total = width + extra
                parse("0" * total)
                for bad in (total - 1, total + 1):
                    with self.subTest(extra=extra, position=position, bad=bad):
                        if bad == (total + 7) // 8 * 8:
                            continue
                        with self.assertRaises(RuntimeError):
                            parse("0" * bad)

    def test_only_a_line_of_bit_strings_is_a_result(self):
        """A message can quote a bit string; a result has nothing else in it,
        and every element of it counts."""
        t = XilinxHwServerTransport()
        t._burst_sample_width = lambda: 32
        for parse, width in (
            (t._parse_bits_u32, 49),
            (lambda out: t._parse_block_bits(out, 1), 49),
            (lambda out: t._parse_burst_bits(out, 8, expected_scans=1), 256),
            (lambda out: t._parse_scan_bits(out, 49, 49), 49),
        ):
            with self.subTest(width=width):
                scan = "0" * width
                good = parse(scan)
                for message in ("0" * 32, "1" * width):
                    self.assertEqual(parse(f"Info: {message}\n{{{scan}}}\n0"), good)
                    with self.assertRaises(RuntimeError):
                        parse(f"Error getting TDO for {message}")
                for short in ("0" * 31, "0" * (width - 1)):
                    with self.assertRaises(RuntimeError):
                        parse(f"{short} {scan}")
                for broken in (f"{scan} {{}}", f"{{}} {scan}", f"{{{scan}", f"}}{scan}{{"):
                    with self.assertRaises(BurstIntegrityError):
                        parse(broken)

    def test_a_raw_batch_refuses_an_extra_scan(self):
        t = XilinxHwServerTransport()
        scans = ["1" + "0" * 48, "01" + "0" * 47]
        self.assertEqual(t._parse_scan_bits_list(" ".join(scans), [49, 49], [49, 49]), [1, 2])
        with self.assertRaisesRegex(RuntimeError, "expected 2 raw scan results, got 3"):
            t._parse_scan_bits_list(" ".join(["0" * 49, *scans]), [49, 49], [49, 49])
        with self.assertRaises(BurstIntegrityError):
            t._parse_scan_bits_list(" ".join([*scans, "{}"]), [49, 49], [49, 49])

    @staticmethod
    def _burst_token(values: list[int], sample_w: int = 8) -> str:
        """Pack values into one LSB-first 256-bit burst token."""
        bits = ["0"] * XilinxHwServerTransport.BURST_DR_BITS
        for sample_idx, value in enumerate(values):
            base = sample_idx * sample_w
            for bit_idx in range(sample_w):
                bits[base + bit_idx] = "1" if (value >> bit_idx) & 1 else "0"
        return "".join(bits)

    def test_burst_unpacks_widths_that_do_not_divide_the_scan(self):
        """jtag_burst_read packs 256 // SAMPLE_W samples at a stride of
        exactly SAMPLE_W; the leftover high bits are not part of a sample."""
        for width in (9, 24, 26, 27, 31):
            with self.subTest(width=width):
                t = XilinxHwServerTransport()
                t.read_reg_stable = lambda addr, w=width: w if addr == 0x000C else 0
                per_scan = 256 // width
                values = [((1 << width) - 1) ^ i for i in range(2 * per_scan)]
                tokens = " ".join(
                    self._burst_token(values[i:i + per_scan], width)
                    for i in range(0, len(values), per_scan)
                )
                self.assertEqual(t._parse_burst_bits(tokens, len(values)), values)

    def test_burst_width_follows_the_selected_slot(self):
        """The width is read for every burst: a slot switch between two
        bursts must not unpack the second with the first slot's width."""
        t = XilinxHwServerTransport()
        width = {"w": 8}
        t.read_reg_stable = lambda addr: width["w"] if addr == 0x000C else 0
        self.assertEqual(t._parse_burst_bits(self._burst_token([0x5A] * 32), 1), [0x5A])
        width["w"] = 24
        token = self._burst_token([0xABCDEF] * 10, 24)
        self.assertEqual(t._parse_burst_bits(token, 10), [0xABCDEF] * 10)

    def test_parse_burst_bits_can_skip_priming_scan(self):
        """Burst parsing discards the priming scan when requested."""
        t = XilinxHwServerTransport()
        t._burst_sample_width = lambda: 8
        stale = self._burst_token([0xEE] * 32)
        fresh = self._burst_token(list(range(32)))

        vals = t._parse_burst_bits(f"{stale} {fresh}", 13, skip_scans=1)

        self.assertEqual(vals, list(range(13)))

    def test_read_block_burst_primes_user2_before_returned_scans(self):
        """Burst reads discard the first USER2 scan while staging fills."""
        t = XilinxHwServerTransport(single_chain_burst=False)
        t._burst_sample_width = lambda: 8
        sent: list[str] = []
        stale = self._burst_token([0xEE] * 32)
        fresh0 = self._burst_token(list(range(32)))
        fresh1 = self._burst_token(list(range(32, 64)))

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return f"{stale} {fresh0} {fresh1}"

        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]

        vals = t._read_block_burst(33)

        self.assertEqual(vals, list(range(33)))
        self.assertEqual(sent[0].count("drshift -state DRUPDATE -capture"), 3)

    def test_two_chain_session_reports_bursts_on_a_data_chain(self):
        self.assertTrue(XilinxHwServerTransport(single_chain_burst=False).burst_on_data_chain)
        self.assertFalse(XilinxHwServerTransport().burst_on_data_chain)

    def test_two_chain_session_bursts_a_managed_slot_on_its_own_chain(self):
        """A core manager on USER3 answers bursts only on USER3, so a
        two-chain session must not move the scans to USER2."""
        t = XilinxHwServerTransport(single_chain_burst=False)
        t.select_chain(3)
        t._burst_sample_width = lambda: 8
        sent: list[str] = []
        stale = self._burst_token([0] * 4, 64)
        fresh = self._burst_token([0x1234_5678_9ABC_DEF0, 1, 2, 3], 64)

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return f"{stale} {fresh}"

        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]
        user2 = t._irshift_tcl("_bq", chain=2)
        user3 = t._irshift_tcl("_bq", chain=3)

        words = t.read_sample_block(0x0100, 4, 64, on_control_chain=True)

        self.assertEqual(words[:2], [0x9ABC_DEF0, 0x1234_5678])
        self.assertNotIn(user2, sent[0])
        # BURST_PTR, 2 scans, and the command scan that drains the pipe after.
        self.assertEqual(sent[0].count(user3), 4)

        sent.clear()
        t.read_sample_block(0x0100, 4, 64)
        self.assertIn(user2, sent[0])  # an unmanaged two-chain core: USER2

    def test_single_chain_burst_uses_active_chain_for_wide_scans(self):
        """Single-chain burst keeps BURST_PTR and 256-bit scans on the ELA chain."""
        t = XilinxHwServerTransport()
        t.select_chain(2)
        t._burst_sample_width = lambda: 8
        sent: list[str] = []
        stale = self._burst_token([0xEE] * 32)
        fresh = self._burst_token(list(range(32)))

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return f"{stale} {fresh}"

        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]

        vals = t._read_block_burst(8)

        self.assertEqual(vals, list(range(8)))
        self.assertIn("-hex 6 03", sent[0])
        self.assertNotIn("-hex 6 02", sent[0])
        self.assertIn("-bits 256", sent[0])

    def test_two_chain_burst_can_be_selected_for_legacy_builds(self):
        """Legacy two-chain burst keeps 256-bit scans on USER2."""
        t = XilinxHwServerTransport(single_chain_burst=False)
        t._burst_sample_width = lambda: 8
        sent: list[str] = []
        stale = self._burst_token([0xEE] * 32)
        fresh = self._burst_token(list(range(32)))

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return f"{stale} {fresh}"

        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]

        vals = t._read_block_burst(8)

        self.assertEqual(vals, list(range(8)))
        self.assertIn("-hex 6 03", sent[0])
        self.assertIn("-bits 256", sent[0])

    def test_failed_burst_is_raised_with_a_hint(self):
        """A failed burst is raised, never read around; the message says which
        option declares the build's actual burst path."""
        for single_chain, hint in ((True, "--two-chain-burst"), (False, "BURST_EN=0")):
            with self.subTest(single_chain=single_chain):
                t = XilinxHwServerTransport(single_chain_burst=single_chain)
                t._burst_sample_ok = MagicMock(return_value=True)  # type: ignore[method-assign]
                t._read_block_burst = MagicMock(side_effect=RuntimeError("USER2 unavailable"))  # type: ignore[method-assign]
                t._read_block_user1 = MagicMock(return_value=[1, 2, 3])  # type: ignore[method-assign]
                for call in (
                    lambda: t.read_block(0x0100, 3),
                    lambda: t.read_timestamp_block(0x2100, 3, 32),
                    lambda: t.read_sample_block(0x0100, 3, 64),
                    lambda: t.read_timestamp_block_single_chain(0x2100, 3, 32),
                ):
                    with self.assertRaises(RuntimeError) as cm:
                        call()
                    text = str(cm.exception)
                    self.assertIn("USER2 unavailable", text)
                    self.assertIn(hint, text)
                    self.assertIn("--no-burst", text)
                t._read_block_user1.assert_not_called()

    def test_typed_burst_errors_pass_through_unchanged(self):
        t = XilinxHwServerTransport()
        t._burst_sample_ok = MagicMock(return_value=True)  # type: ignore[method-assign]
        for error in (BurstIntegrityError("short"), DataWindowError("past the end")):
            with self.subTest(error=type(error).__name__):
                t._read_block_burst = MagicMock(side_effect=error)  # type: ignore[method-assign]
                with self.assertRaises(type(error)) as cm:
                    t.read_block(0x0100, 3)
                self.assertIs(cm.exception, error)

    def _fake_xsdb_sequence(self, tokens: list[str], sent: list[str]):
        """xsdb stand-in: a ``jtag sequence`` collects scans across sends and
        prints one token per captured scan only when it is run."""
        state = {"captures": 0}

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            if "[jtag sequence]" in tcl:
                state["captures"] = 0
            state["captures"] += tcl.count("-capture")
            if "run -bits" not in tcl:
                return ""
            n = state["captures"]
            state["captures"] = 0
            return " ".join(tokens[:n])

        return fake_send

    def test_read_sample_block_builds_deep_burst_over_several_sends(self):
        """A deep wide-sample burst is added to the sequence over several xsdb
        sends (the BURST_PTR write in the first) and run once, and the words
        come back little-endian per sample."""
        t = XilinxHwServerTransport()
        n = 600  # + 1 prime scan = 601 scans -> 256 + 256 + 89
        tokens = [self._burst_token([0xDEAD], 256)] + [
            self._burst_token([(s << 224) | (0xA5 << 32) | s], 256) for s in range(n)
        ]
        sent: list[str] = []
        t._send = xsdb_primed(t, self._fake_xsdb_sequence(tokens, sent))  # type: ignore[method-assign]
        words = t.read_sample_block(0x0100, n, 256)

        self.assertEqual(len(sent), 3)  # one pass, no repeat
        self.assertIn("-bits 49", sent[0])  # BURST_PTR write in the first send
        self.assertNotIn("-bits 49", sent[1])
        self.assertEqual(len(words), n * 8)
        self.assertEqual(words[8 * 5:8 * 6], [5, 0xA5, 0, 0, 0, 0, 0, 5 << 0])
        self.assertEqual(words[8 * 599 + 7], 599)

    def test_burst_is_one_jtag_sequence_from_write_to_last_scan(self):
        """No other scan may reach the chain between the BURST_PTR write and
        the last burst scan: on the MPSoC hw_server can scan the PL between
        two sequence runs, and the pipe then decodes that scan as a register
        command and leaves burst mode.  So each pass creates one sequence and
        runs it once, in its last send, after every scan was added.  The
        burst is read in that single pass, not repeated."""
        for register_ir in (False, True):
            with self.subTest(use_register_ir=register_ir):
                t = XilinxHwServerTransport(use_register_ir=register_ir)
                n = 600
                tokens = [self._burst_token([s], 256) for s in range(n + 1)]
                sent: list[str] = []
                t._send = xsdb_primed(t, self._fake_xsdb_sequence(tokens, sent))  # type: ignore[method-assign]
                t.read_sample_block(0x0100, n, 256)

                self.assertEqual(len(sent), 3)
                body = "; ".join(sent)
                self.assertEqual(body.count("[jtag sequence]"), 1)
                self.assertEqual(body.count(" run"), 1)
                self.assertNotIn(" delete", "; ".join(sent[:-1]))
                self.assertIn("run -bits", sent[-1])
                self.assertLess(body.index("-bits 49"), body.index("-capture"))
                self.assertEqual(body.count("-capture"), n + 1)

    def test_read_sample_block_rejects_short_stream(self):
        t = XilinxHwServerTransport()
        t._read_block_burst = MagicMock(return_value=[1, 2])  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            t.read_sample_block(0x0100, 3, 256)

    def test_narrow_burst_one_scan_short_is_raised(self):
        """A narrow-core burst that comes back a scan short is a readout
        defect: it is raised, not hidden behind a DATA-window re-read."""
        t = XilinxHwServerTransport()
        t._burst_sample_width = lambda: 8
        t._burst_sample_ok = MagicMock(return_value=True)  # type: ignore[method-assign]
        stale = self._burst_token([0xEE] * 32)
        fresh = self._burst_token(list(range(32)))
        # 33 samples need 2 scans + 1 prime; only 2 tokens come back.
        t._send = MagicMock(return_value=f"{stale} {fresh}")  # type: ignore[method-assign]
        t._read_block_user1 = MagicMock(return_value=list(range(33)))  # type: ignore[method-assign]
        with self.assertRaises(BurstIntegrityError):
            t.read_block(0x0100, 33)
        t._read_block_user1.assert_not_called()
        self.assertTrue(t.burst)  # the capability is not in question

    def test_short_timestamp_burst_is_raised(self):
        t = XilinxHwServerTransport()
        stale = self._burst_token([0xEE] * 8, sample_w=32)
        t._send = MagicMock(return_value=stale)  # type: ignore[method-assign]
        t._read_block_user1 = MagicMock(return_value=[0] * 8)  # type: ignore[method-assign]
        with self.assertRaises(BurstIntegrityError):
            t.read_timestamp_block(0x2100, 8, 32)  # 1 scan + 1 prime expected
        t._read_block_user1.assert_not_called()

    def test_burst_with_extra_scans_is_refused(self):
        """More scans than were queued means the output is not this burst."""
        t = XilinxHwServerTransport()
        t._burst_sample_width = lambda: 8
        tok = self._burst_token(list(range(32)))
        t._send = MagicMock(return_value=" ".join([tok] * 3))  # type: ignore[method-assign]
        with self.assertRaises(BurstIntegrityError):
            t._read_block_burst(8)  # 1 scan + 1 prime expected

    def test_deep_burst_checks_every_send(self):
        """An error while an early send builds the sequence is raised, not
        hidden behind the last send's partial run."""
        t = XilinxHwServerTransport()
        n = 600
        tokens = [self._burst_token([s], 256) for s in range(n + 1)]
        sent: list[str] = []
        inner = self._fake_xsdb_sequence(tokens, sent)
        checks: list[bool] = []

        def fake_send(tcl: str, check: bool = False) -> str:
            checks.append(check)
            if len(sent) == 1:  # the second send fails; xsdb only prints it
                sent.append(tcl)
                if check:
                    raise RuntimeError("xsdb rejected: JTAG node is not accessible")
                return ""  # its scans never joined the sequence
            return inner(tcl)

        t._send = fake_send  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            t._read_block_burst(n, element_width=256)
        self.assertEqual(checks, [True, True])

    def test_window_read_past_address_space_is_refused(self):
        """The pipelined DATA-window path must not wrap a read past 0x10000."""
        t = XilinxHwServerTransport()
        t._send = MagicMock(return_value="")  # type: ignore[method-assign]
        with self.assertRaises(DataWindowError):
            t._read_block_user1(0x0100, 16384)
        t._send.assert_not_called()

    def test_wide_sample_core_skips_burst_readback(self):
        """SAMPLE_W>32 (e.g. the 160-bit AXI monitor) must NOT use the
        sample-packing burst DR: it treats capture()'s 32-bit *word* count as a
        *sample* count, building a 5x-oversized single-line TCL that xsdb never
        finishes — hanging the read. Wide cores take the 32-bit word path."""
        t = XilinxHwServerTransport()
        t.read_reg_stable = MagicMock(return_value=160)  # ADDR_SAMPLE_W (0x000C)
        t._read_block_burst = MagicMock(return_value=[])  # must not be reached
        t._read_block_user1 = MagicMock(return_value=[1, 2, 3, 4, 5])

        self.assertEqual(t.read_block(0x0100, 5), [1, 2, 3, 4, 5])
        t._read_block_burst.assert_not_called()
        t._read_block_user1.assert_called_once_with(0x0100, 5)

    def test_narrow_sample_core_still_uses_burst_readback(self):
        """SAMPLE_W<=32 keeps the fast burst path (one 32-bit word per sample)."""
        t = XilinxHwServerTransport()
        t.read_reg_stable = MagicMock(return_value=8)
        t._read_block_burst = MagicMock(return_value=[9, 9])
        t._read_block_user1 = MagicMock(return_value=[0])

        self.assertEqual(t.read_block(0x0100, 2), [9, 9])
        t._read_block_burst.assert_called_once_with(2)
        t._read_block_user1.assert_not_called()

    def test_burst_read_tcl_targets_active_chain(self):
        """The pipelined DATA reader must shift IR on the ACTIVE chain, not a
        hardcoded USER1 -- otherwise a wide core on USER2 (the AXI monitor) reads
        USER1's data window instead of its own."""
        t = XilinxHwServerTransport()
        t._active_chain = 1
        tcl_c1 = t._burst_read_tcl(0x0100, 0, 4)
        t._active_chain = 2
        tcl_c2 = t._burst_read_tcl(0x0100, 0, 4)
        self.assertNotEqual(tcl_c1, tcl_c2)  # IR shift follows the active chain

    def test_read_block_user1_uses_pipelined_path_for_data(self):
        """DATA-window reads go through one pipelined sequence per chunk (not a
        per-word round trip), so a wide readback is a handful of _send calls."""
        t = XilinxHwServerTransport()
        sent: list[str] = []

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return ""

        t._send = fake_send  # type: ignore[method-assign]
        t._parse_block_bits = MagicMock(return_value=[0] * 8)  # isolate call shape
        t.read_reg = MagicMock(return_value=0)  # the trailing pipeline flush
        t._read_block_user1(0x0100, 8)
        # 8 words fit one _BLOCK_CHUNK -> a single pipelined _send, not 8+.
        self.assertEqual(len(sent), 1)

    def test_burst_sample_gate_raises_when_width_unreadable(self):
        """An unreadable SAMPLE_W is a link fault, not a reason to guess."""
        t = XilinxHwServerTransport()
        t.read_reg_stable = MagicMock(side_effect=RuntimeError("not connected"))
        with self.assertRaisesRegex(RuntimeError, "not connected"):
            t._burst_sample_ok()

    def test_without_burst_reads_the_window(self):
        """burst=False declares a build with no burst path: read the window."""
        t = XilinxHwServerTransport(burst=False)
        t._read_block_burst = MagicMock()  # type: ignore[method-assign]
        t._read_block_user1 = MagicMock(return_value=[1, 2, 3])  # type: ignore[method-assign]
        self.assertEqual(t.read_block(0x0100, 3), [1, 2, 3])
        self.assertEqual(t.read_timestamp_block(0x2100, 3, 32), [1, 2, 3])
        t._read_block_burst.assert_not_called()
        for call in (
            lambda: t.read_sample_block(0x0100, 2, 64),
            lambda: t.read_timestamp_block_single_chain(0x2100, 2, 32),
        ):
            with self.assertRaises(BurstUnavailableError):
                call()

    def test_sample_burst_outside_the_engine_is_unavailable(self):
        t = XilinxHwServerTransport()
        t._read_block_burst = MagicMock()  # type: ignore[method-assign]
        for base, width in ((0x0200, 64), (0x0100, 0), (0x0100, 257)):
            with self.assertRaises(BurstUnavailableError):
                t.read_sample_block(base, 2, width)
        t._read_block_burst.assert_not_called()

    def test_a_rejected_register_write_raises(self):
        """xsdb prints an error and carries on: a lost DATA_OFFSET write would
        return the first page again."""
        t = XilinxHwServerTransport()
        _install_fake_xsdb(t, [f"{t._ERR_MARKER} no jtag target", t._SENTINEL])
        with self.assertRaisesRegex(RuntimeError, "no jtag target"):
            t.write_reg(0x00F4, 8128)
        # Also after another line, and with a message of several lines.
        _install_fake_xsdb(t, ["Info: cable", f"{t._ERR_MARKER} rejected", "more", t._SENTINEL])
        with self.assertRaisesRegex(RuntimeError, "rejected\\nmore"):
            t.write_reg(0x00F4, 0)
        # An echo of the command contains the marker, and is not an error.
        _install_fake_xsdb(t, [f'puts "{t._ERR_MARKER} $err"', t._SENTINEL])
        t.write_reg(0x00F4, 0)

    def test_burst_start_sync_rewrites_the_pointer(self):
        """burst_start_sync adds one uncaptured burst scan and a second
        BURST_PTR write ahead of the prime, in the same sequence; the captured
        scans, and so the parse, are unchanged.  A burst on the data chain has
        them whatever the flag says."""
        for single_chain in (True, False):
            for flag in (False, True):
                with self.subTest(single_chain=single_chain, flag=flag):
                    t = XilinxHwServerTransport(single_chain_burst=single_chain)
                    t.burst_start_sync = flag
                    sync = flag or not single_chain
                    n = 4
                    tokens = [self._burst_token([0xEE], 256)] + [
                        self._burst_token([s], 256) for s in range(n)
                    ]
                    sent: list[str] = []
                    t._send = xsdb_primed(t, self._fake_xsdb_sequence(tokens, sent))  # type: ignore[method-assign]
                    words = t.read_sample_block(0x0100, n, 256)
                    self.assertEqual(words[::8], list(range(n)))
                    body = "; ".join(sent)
                    self.assertEqual(body.count("[jtag sequence]"), 1)
                    self.assertEqual(body.count("-capture"), n + 1)
                    # A single-chain burst ends with one uncaptured command
                    # scan (see test_single_chain_burst_ends_with_a_drain).
                    self.assertEqual(
                        body.count("-bits 49"),
                        (2 if sync else 1) + (1 if single_chain else 0),
                    )
                    self.assertEqual(
                        body.count("-bits 256"), n + 1 + (1 if sync else 0)
                    )
                    if sync:
                        ptr = [m.start() for m in re.finditer("-bits 49", body)]
                        first_burst = body.index("-bits 256")
                        self.assertLess(ptr[0], first_burst)
                        self.assertLess(first_burst, ptr[1])
                        self.assertLess(ptr[1], body.index("-capture"))

                        def ir_before(pos):
                            at = body.rindex("irshift", 0, pos)
                            return body[at:body.index(";", at)]

                        ctrl = ir_before(ptr[0])
                        self.assertEqual(ir_before(ptr[1]), ctrl)
                        data = ir_before(body.index("-capture"))
                        self.assertEqual(data == ctrl, single_chain)
                        self.assertEqual(ir_before(first_burst), data)

    def test_single_chain_burst_ends_with_a_drain(self):
        """A single-chain burst leaves the pipe out of burst mode with its
        staging fill drained: otherwise the core manager ignores an
        MGR_ACTIVE write that follows on a narrow (1-4 bit) lane.  The drain
        is one uncaptured VERSION read and the drain idle, after the last
        burst scan, in the same sequence; the parse is unchanged."""
        for single_chain in (True, False):
            with self.subTest(single_chain=single_chain):
                t = XilinxHwServerTransport(single_chain_burst=single_chain)
                n = 2
                tokens = [self._burst_token([0xEE], 256)] + [
                    self._burst_token([s], 256) for s in range(n)
                ]
                sent: list[str] = []
                t._send = xsdb_primed(t, self._fake_xsdb_sequence(tokens, sent))  # type: ignore[method-assign]
                words = t.read_sample_block(0x0100, n, 256)
                self.assertEqual(words[::8], list(range(n)))
                body = "; ".join(sent)
                drain = f"state IDLE {t.BURST_DRAIN_IDLE_CYCLES}"
                if not single_chain:
                    self.assertNotIn(drain, body)
                    continue
                neutral = t._pad_dr(t._frame_bits(addr=0x0000, data=0, write=False))
                last_burst = body.rindex("-bits 256")
                read = body.index(f"-bits 49 {neutral}")
                self.assertLess(last_burst, read)
                self.assertLess(read, body.index(drain))
                self.assertLess(body.index(drain), body.index("run -bits"))
                self.assertNotIn("-capture -bits 49", body)

    def test_timestamp_burst_primes_before_returned_scan(self):
        """Timestamp burst reads also discard the first fill scan."""
        t = XilinxHwServerTransport()
        sent: list[str] = []
        stale = self._burst_token([0xEE] * 8, sample_w=32)
        first = self._burst_token(list(range(8)), sample_w=32)

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return f"{stale} {first}"

        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]

        vals = t._read_block_burst(8, timestamp=True, element_width=32)

        self.assertEqual(vals, list(range(8)))
        self.assertEqual(sent[0].count("drshift -state DRUPDATE -capture"), 2)

    def test_run_length_burst_selects_the_count_stream(self):
        """Run counts burst on the timestamp lane with BURST_PTR[31:30] = 0b11."""
        t = XilinxHwServerTransport()
        sent: list[str] = []
        stale = self._burst_token([0xEE] * 32, sample_w=8)
        first = self._burst_token(list(range(32)), sample_w=8)

        def fake_send(tcl: str, check: bool = False) -> str:
            sent.append(tcl)
            return f"{stale} {first}"

        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]

        self.assertEqual(t.read_run_length_block(32, 8), list(range(32)))
        count_frame = t._pad_dr(
            t._frame_bits(addr=t.ADDR_BURST_PTR, data=0xC0000000, write=True)
        )
        self.assertIn(count_frame, sent[0])
        with self.assertRaises(BurstIntegrityError):
            t.read_run_length_block(33, 8)

        # A core manager's slot on a two-chain session: the counts burst on
        # the control chain, not USER2.
        t = XilinxHwServerTransport(single_chain_burst=False)
        t._send = xsdb_primed(t, fake_send)  # type: ignore[method-assign]
        sent.clear()
        t.read_run_length_block(32, 8, on_control_chain=True)
        self.assertIn(count_frame, sent[0])
        self.assertNotIn(t._irshift_tcl("_bq", chain=2), sent[0])

    def test_user1_block_read_has_idle_before_each_capture(self):
        """USER1 pipelined reads clock idle TCKs before every captured word."""
        t = XilinxHwServerTransport()

        tcl = t._burst_read_tcl(0x0100, 0, 4)

        self.assertEqual(
            tcl.count(f"state IDLE {t.READ_IDLE_CYCLES}"),
            1 + t.USER1_PIPE_PRIME_READS + 3,
        )
        # `delay` only waits; it clocks no TCK, so the TCK-domain core would
        # get no time from it.
        self.assertNotIn(" delay ", tcl)
        # Every address-bearing scan fires an explicit UPDATE-DR (the
        # -state IDLE shortcut is unreliable through MPSoC -register IR);
        # the final flush scan has no trailing idle.
        self.assertNotIn("-state IDLE -", tcl)
        self.assertEqual(
            tcl.count("drshift -state DRUPDATE -capture"),
            t.USER1_PIPE_PRIME_READS + 3 + 1,
        )
        self.assertEqual(tcl.count("drshift -state DRUPDATE -bits"), 1)

    def test_default_chain_shape_emits_6bit_ir_and_49bit_dr(self):
        """Default (7-series single-device) chain stays at -hex 6 / -bits 49."""
        t = XilinxHwServerTransport()
        self.assertEqual(t.ir_length, 6)
        self.assertEqual(t.dr_extra_bits, 0)
        tcl = t._read_reg_tcl(t._frame_bits(addr=0x10, data=0, write=False))
        self.assertIn("-hex 6 02", tcl)
        self.assertIn("-bits 49", tcl)
        self.assertNotIn("-bits 50", tcl)

    def test_zynq_us_plus_chain_shape_emits_16bit_ir_and_50bit_dr(self):
        """Zynq US+ MPSoC: 16-bit chain IR + 1 BYPASS bit = -hex 16 / -bits 50."""
        t = XilinxHwServerTransport(
            ir_length=16,
            dr_extra_bits=1,
            dr_extra_position="tdo",
            ir_table={1: 0x824F, 2: 0x825F, 3: 0x826F, 4: 0x827F},
        )
        tcl = t._read_reg_tcl(t._frame_bits(addr=0x10, data=0, write=False))
        # IR = 16 bits, opcode formatted as 4 hex digits (0x824F = USER1+BYPASS).
        self.assertIn("-hex 16 824f", tcl)
        # DR = fcapz 49 + 1 BYPASS = 50 bits; 50-char payload.
        self.assertIn("-bits 50", tcl)
        # The padded frame ("0" + 49-char fcapz) must appear in both drshifts.
        padded_frame = "0" + t._frame_bits(addr=0x10, data=0, write=False)
        self.assertEqual(len(padded_frame), 50)
        self.assertEqual(tcl.count(padded_frame), 2)

    def test_chain_shape_parser_strips_bypass_bit(self):
        """_parse_bits_u32 reads from offset dr_extra_bits when bypass is TDO-side."""
        t = XilinxHwServerTransport(
            ir_length=16, dr_extra_bits=1, dr_extra_position="tdo",
            ir_table={1: 0x824F},
        )
        # Build a 50-bit captured token: 1 BYPASS bit + 32-bit value 0xDEADBEEF
        # padded to fill the 49-bit fcapz frame width.
        value = 0xDEADBEEF
        data_bits = "".join("1" if (value >> i) & 1 else "0" for i in range(32))
        token = "1" + data_bits + ("0" * 17)  # bypass + data + addr/rnw filler
        self.assertEqual(len(token), 50)
        parsed = t._parse_bits_u32(token)
        self.assertEqual(parsed, value)

    def test_register_ir_mode_emits_named_irshift(self):
        """use_register_ir=True emits '-register user{N}' instead of '-hex'."""
        t = XilinxHwServerTransport(use_register_ir=True)
        t._active_chain = 1
        tcl = t._read_reg_tcl(t._frame_bits(0x10, 0, False))
        self.assertIn("-register user1", tcl)
        self.assertNotIn("-hex", tcl)
        # DR should be standard 49 bits (no extra)
        self.assertIn("-bits 49", tcl)
        self.assertNotIn("-bits 50", tcl)

    def test_register_ir_write_uses_drupdate(self):
        """Writes in register mode use -state DRUPDATE then idle TCKs."""
        t = XilinxHwServerTransport(use_register_ir=True)
        t._active_chain = 1
        tcl = t._write_reg_tcl(t._frame_bits(0x14, 0xCAFE, True))
        self.assertIn("-register user1", tcl)
        self.assertIn("-state DRUPDATE", tcl)
        self.assertIn(f"state IDLE {t.WRITE_IDLE_CYCLES_REGISTER}", tcl)
        self.assertNotIn(" delay ", tcl)

    def test_register_read_clocks_idle_after_explicit_update(self):
        """A register read commits its command with UPDATE-DR and gives the
        core real TCKs (``state IDLE n``), not a clockless ``delay``."""
        for register_ir in (False, True):
            t = XilinxHwServerTransport(use_register_ir=register_ir)
            t._active_chain = 1
            tcl = t._read_reg_tcl(t._frame_bits(addr=0x10, data=0, write=False))
            cmd, capture = tcl.split(f"state IDLE {t.READ_IDLE_CYCLES}")
            self.assertIn("drshift -state DRUPDATE -bits", cmd)
            self.assertIn("-capture", capture)
            self.assertNotIn(" delay ", tcl)

    def test_every_command_scan_fires_explicit_update(self):
        """Raw scans, the burst BURST_PTR write and pipelined register reads
        end each command scan in DRUPDATE and then clock idle TCKs; the
        -state IDLE shortcut is unreliable through MPSoC -register IR."""
        for register_ir in (False, True):
            t = XilinxHwServerTransport(use_register_ir=register_ir)
            t._active_chain = 1
            scripts: list[str] = []

            def send(tcl, scripts=scripts, t=t, check=False):
                scripts.append(tcl)
                bits = [int(n) for n in re.findall(r"-capture -bits (\d+)", tcl)]
                return " ".join("0" * n for n in bits)

            t._send = send  # type: ignore[method-assign]
            t.raw_dr_scan(0, 49)
            t.raw_dr_scan_batch([(0, 49), (1, 49)])
            t._parse_burst_bits = MagicMock(return_value=[0])  # type: ignore[method-assign]
            t._read_block_burst(1, element_width=32)
            t._parse_block_bits = MagicMock(return_value=[0, 0])  # type: ignore[method-assign]
            t.read_reg = MagicMock(return_value=0)  # type: ignore[method-assign]
            t.read_regs_pipelined_user1([0x0, 0x4])
            for tcl in scripts:
                self.assertNotIn("-state IDLE -", tcl)
                self.assertNotIn(" delay ", tcl)
            raw, batch, burst, piped = scripts
            self.assertIn(f"state IDLE {t.RAW_DR_IDLE_CYCLES}", raw)
            self.assertEqual(batch.count(f"state IDLE {t.RAW_DR_IDLE_CYCLES}"), 2)
            head, scans = burst.split("state IDLE", 1)
            self.assertIn("drshift -state DRUPDATE -bits", head)
            self.assertIn("-capture", scans)
            self.assertEqual(piped.count(f"state IDLE {t.READ_IDLE_CYCLES}"), 2)

    def test_register_ir_forces_dr_extra_bits_zero(self):
        """use_register_ir overrides dr_extra_bits to 0."""
        t = XilinxHwServerTransport(
            use_register_ir=True, dr_extra_bits=1, dr_extra_position="tdi",
        )
        self.assertEqual(t.dr_extra_bits, 0)
        self.assertTrue(t.use_register_ir)

    def test_register_ir_select_chain_accepts_1_to_4(self):
        t = XilinxHwServerTransport(use_register_ir=True)
        for ch in (1, 2, 3, 4):
            t.select_chain(ch)
            self.assertEqual(t._active_chain, ch)
        with self.assertRaises(ValueError):
            t.select_chain(5)

    def test_chain_shape_validation(self):
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(ir_length=0)
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(dr_extra_bits=-1)
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(dr_extra_position="middle")

    def test_frame_bits_write_flag(self):
        """_frame_bits() sets bit 48 (write flag) correctly."""
        frame = XilinxHwServerTransport._frame_bits(addr=0, data=0, write=True)
        self.assertEqual(frame[48], "1")

        frame_r = XilinxHwServerTransport._frame_bits(addr=0, data=0, write=False)
        self.assertEqual(frame_r[48], "0")

    def test_frame_bits_encodes_addr_and_data(self):
        """_frame_bits() encodes addr at bits[47:32] and data at bits[31:0]."""
        addr = 0x0028
        data = 0xDEADBEEF
        frame = XilinxHwServerTransport._frame_bits(addr=addr, data=data, write=True)

        # Decode data (bits 0-31)
        decoded_data = sum(int(frame[i]) << i for i in range(32))
        self.assertEqual(decoded_data, data)

        # Decode addr (bits 32-47)
        decoded_addr = sum(int(frame[32 + i]) << i for i in range(16))
        self.assertEqual(decoded_addr, addr)


class TclInjectionTests(unittest.TestCase):
    """Tests for TCL command injection prevention in XilinxHwServerTransport."""

    def test_fpga_name_with_quotes_rejected(self):
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(fpga_name='xc7a100t"; puts "pwned')

    def test_fpga_name_with_brackets_rejected(self):
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(fpga_name="xc7a[exec rm -rf /]")

    def test_fpga_name_with_semicolon_rejected(self):
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(fpga_name="xc7a; exec rm -rf /")

    def test_bitfile_with_brackets_rejected(self):
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(fpga_name="xc7a100t", bitfile="[exec evil_cmd]")

    def test_bitfile_with_brace_rejected(self):
        # Unbalanced braces would terminate the TCL {path} group early.
        with self.assertRaises(ValueError):
            XilinxHwServerTransport(fpga_name="xc7a100t", bitfile="C:/evil}.bit")

    def test_windows_bitfile_accepted(self):
        # Backslashes are part of legitimate Windows paths and must be allowed
        # (the path is interpolated inside TCL braces which disable substitution).
        t = XilinxHwServerTransport(
            fpga_name="xc7a100t",
            bitfile=r"C:\work\design\arty_a7_top.bit",
        )
        self.assertIn("\\", t.bitfile)

    def test_bitfile_validated_at_program_time(self):
        t = XilinxHwServerTransport(fpga_name="xc7a100t")
        with self.assertRaises(ValueError):
            t.program("[exec evil_cmd]")

    def test_safe_fpga_name_accepted(self):
        """Normal FPGA target names pass validation."""
        t = XilinxHwServerTransport(fpga_name="xc7a100t")
        self.assertEqual(t.fpga_name, "xc7a100t")

        t2 = XilinxHwServerTransport(fpga_name="xczu9eg")
        self.assertEqual(t2.fpga_name, "xczu9eg")

    def test_safe_bitfile_path_accepted(self):
        t = XilinxHwServerTransport(
            fpga_name="xc7a100t",
            bitfile="/home/user/build/top.bit",
        )
        self.assertEqual(t.bitfile, "/home/user/build/top.bit")

        t2 = XilinxHwServerTransport(
            fpga_name="xc7a100t",
            bitfile="path/with spaces/file.bit",
        )
        self.assertEqual(t2.bitfile, "path/with spaces/file.bit")


class TestOpenOcdTapValidation(unittest.TestCase):
    """The OpenOCD tap is interpolated into TCL, so unsafe names are rejected."""

    def test_rejects_injection_chars(self):
        for bad in ("foo; exec calc", "foo\nshutdown", "a b", "x$y", "a[b]"):
            with self.assertRaises(ValueError):
                OpenOcdTransport(tap=bad)

    def test_accepts_real_taps_and_sentinels(self):
        for good in ("GW1NR-9C.tap", "xc7a100t.tap", "auto", ""):
            OpenOcdTransport(tap=good)  # must not raise


if __name__ == "__main__":
    unittest.main()
