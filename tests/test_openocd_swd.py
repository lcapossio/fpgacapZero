# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""OpenOcdSwdTransport: the Tcl it sends, against a fake OpenOCD, and real
OpenOCD driving the simulated SWD port where both tools are installed."""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import swd_sim  # noqa: E402
import test_slot_selection as slots  # noqa: E402

from fcapz import cli  # noqa: E402
from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig  # noqa: E402
from fcapz.broker.coreref import TargetSpec  # noqa: E402
from fcapz.discovery import discover_cores  # noqa: E402
from fcapz.eio import EioController  # noqa: E402
from fcapz.mcp_server import FcapzMcpSession, McpCapabilities  # noqa: E402
from fcapz.rpc import RpcServer  # noqa: E402
from fcapz.transport import (  # noqa: E402
    DataWindowError,
    OpenOcdSwdTransport,
    SlotSelection,
)

_MGR_ACTIVE = 0xF008


class FakeSwdOpenOcd(slots.FakeManagedXsdb):
    """OpenOCD's Tcl server in front of the same 4-slot core manager, with
    another client moving MGR_ACTIVE and MGR_DESC_INDEX after every line."""

    ACCESS = re.compile(
        r"(\S+) (?:write_memory 0x([0-9a-f]+) 32 0x([0-9a-f]+)"
        r"|read_memory 0x([0-9a-f]+) 32 (\d+))"
    )

    def __init__(self, t, *, interfere: bool = True) -> None:
        super().__init__(t, interfere=interfere)
        self.targets = {"cpu0": "cortex_m", "fcapz.mem": "mem_ap"}
        self.examined = True
        self.fail: str | None = None

    def cmd(self, tcl: str) -> str:
        if not tcl.startswith("set __fcapz_c [catch {"):
            return ""
        if self.fail is not None:
            return f"1 {self.fail}"
        if "target names" in tcl:
            return "0 " + " ".join(n for n, k in self.targets.items() if k == "mem_ap")
        if "was_examined" in tcl:
            return "0 " if self.examined else "1 examination failed"
        out: list[str] = []
        for m in self.ACCESS.finditer(tcl):
            if m.group(2):
                self._apply(int(m.group(2), 16), int(m.group(3), 16), True)
                continue
            for i in range(int(m.group(5))):
                self._apply(int(m.group(4), 16) + 4 * i, 0, False)
                out.append(hex(self.last))
        self.runs += 1
        if self.interfere:
            self.active = (self.active + 1) % len(self.slots)
            self.desc_index = (self.desc_index + 3) % len(self.slots)
        return "0 " + " ".join(out)


def _make(**kwargs) -> tuple[OpenOcdSwdTransport, FakeSwdOpenOcd]:
    t = OpenOcdSwdTransport(target="fcapz.mem", **kwargs)
    fake = FakeSwdOpenOcd(t)
    t._cmd = fake.cmd  # type: ignore[method-assign]
    return t, fake


class SwdAtomicSelectionTests(slots._AtomicBackendContract, unittest.TestCase):
    """Each access is one Tcl command line with its slot select at the head."""

    def make(self):
        return _make()

    def spy(self, t, fake):
        sent: list[str] = []
        t._cmd = lambda tcl: (sent.append(tcl), fake.cmd(tcl))[1]
        return sent

    def select_text(self, t, slot):
        return f"write_memory 0x{_MGR_ACTIVE:x} 32 0x{slot:x}"

    def test_no_select_on_another_chain_or_an_unmanaged_one(self):
        t, fake = self.make()
        fake.register_core = False
        sent = self.spy(t, fake)
        with t.slot_scope(SlotSelection(1, _MGR_ACTIVE, 1)):
            t.read_reg(0x0008)
        self.assertFalse(any(self.select_text(t, 1) in s for s in sent))

    def test_a_legacy_manager_gets_a_drain_ahead_of_the_select(self):
        """No drain here: the SWD port has no burst engine to wait for."""
        t, fake = self.make()
        fake.interfere = False
        fake.caps = 0x7
        slots._warm(t, 1)
        sent = self.spy(t, fake)
        with t.slot_scope(SlotSelection(1, _MGR_ACTIVE, 1)):
            t.read_reg(0x0008)
        self.assertIn("catch {fcapz.mem " + self.select_text(t, 1) + ";", sent[0])


class SwdRpcTests(unittest.TestCase):
    """The RPC server's openocd_swd backend, against the fake."""

    def setUp(self):
        self.made: list[OpenOcdSwdTransport] = []
        self.targets = {"cpu0": "cortex_m", "fcapz.mem": "mem_ap"}
        self.register_core = True
        make = OpenOcdSwdTransport.__init__

        def init(t, *args, **kwargs):
            make(t, *args, **kwargs)
            fake = FakeSwdOpenOcd(t, interfere=False)
            fake.targets = self.targets
            fake.register_core = self.register_core
            t._cmd = fake.cmd
            self.made.append(t)

        sock = mock.MagicMock()
        sock.recv.side_effect = TimeoutError
        for patch in (mock.patch.object(OpenOcdSwdTransport, "__init__", init),
                      mock.patch("socket.create_connection", return_value=sock)):
            patch.start()
            self.addCleanup(patch.stop)
        self.rpc = RpcServer()

    def test_scan_lists_every_mem_ap_target(self):
        self.targets["other.mem"] = "mem_ap"
        reply = self.rpc.handle({"cmd": "scan_targets", "backend": "openocd_swd"})
        self.assertEqual(reply["targets"], ["fcapz.mem", "other.mem"])

    def test_connect_reports_no_ir_table(self):
        reply = self.rpc.handle({
            "cmd": "connect", "backend": "openocd_swd", "port": 7777, "tap": "fcapz.mem",
            "ir_table": "gowin"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["ir_table"], reply["transport_kind"], reply["chain"]),
                         (None, "swd", 1))
        self.assertEqual((self.made[0].port, self.made[0].requested_target),
                         (7777, "fcapz.mem"))

    def test_connect_without_an_ela_stays_on_chain_1(self):
        """The usual look at chain 2 is skipped: there is none."""
        self.register_core = False
        reply = self.rpc.handle({"cmd": "connect", "backend": "openocd_swd"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["chain"], reply["instance"]), (1, None))

    def test_naming_the_target_the_session_found_is_the_same_board(self):
        self.rpc.handle({"cmd": "connect", "backend": "openocd_swd"})
        for tap, same in (("fcapz.mem", True), ("auto", True), ("other.mem", False)):
            with self.subTest(tap):
                self.assertEqual(self.rpc._same_target({"tap": tap}), same)
        self.assertFalse(self.rpc._same_target({"tap": "fcapz.mem", "port": 7777}))

    def test_the_ways_to_ask_for_the_only_target_are_the_same_board(self):
        same = {RpcServer._resolved_target({"backend": "openocd_swd", **fields})
                for fields in ({}, {"tap": ""}, {"tap": "auto"}, {"port": 6666})}
        self.assertEqual(len(same), 1)
        self.assertNotIn(
            RpcServer._resolved_target({"backend": "openocd_swd", "tap": "a.mem"}), same)

    def test_a_bridge_is_refused_before_anything_opens(self):
        self.rpc.handle({"cmd": "connect", "backend": "openocd_swd"})
        for cmd in ("axi_connect", "uart_connect"):
            with self.subTest(cmd), self.assertRaisesRegex(ValueError, "need JTAG"):
                self.rpc.handle({"cmd": cmd, "backend": "openocd_swd"})
        self.assertEqual(len(self.made), 1)


class SwdTransportTests(unittest.TestCase):
    def connect(self, target: str = "auto", **state):
        t = OpenOcdSwdTransport(target=target)
        fake = FakeSwdOpenOcd(t)
        for name, value in state.items():
            setattr(fake, name, value)
        sock = mock.MagicMock()
        sock.recv.side_effect = TimeoutError
        t._cmd = fake.cmd
        with mock.patch("socket.create_connection", return_value=sock):
            t.connect()
        return t

    def test_connect_takes_the_only_mem_ap_target(self):
        for target in ("auto", "", "xc7a100t.tap"):
            with self.subTest(target=target):
                self.assertEqual(self.connect(target).target, "fcapz.mem")

    def test_connect_keeps_a_named_target(self):
        self.assertEqual(self.connect("other.mem").target, "other.mem")

    def test_connect_refuses_no_or_several_mem_ap_targets(self):
        with self.assertRaisesRegex(RuntimeError, "no mem_ap target"):
            self.connect(targets={"cpu0": "cortex_m"})
        with self.assertRaisesRegex(RuntimeError, "a.mem, b.mem"):
            self.connect(targets={"a.mem": "mem_ap", "b.mem": "mem_ap"})

    def test_connect_reports_a_silent_port_and_closes(self):
        with mock.patch.object(OpenOcdSwdTransport, "close", autospec=True) as close:
            with self.assertRaisesRegex(RuntimeError, "did not answer over SWD"):
                self.connect(examined=False)
        close.assert_called_once()

    def test_unsafe_target_names_are_refused(self):
        for bad in ("a b", "a;shutdown", "[exec x]", "$x", "a}"):
            with self.subTest(target=bad), self.assertRaises(ValueError):
                OpenOcdSwdTransport(target=bad)

    def test_an_openocd_error_is_raised_with_its_text(self):
        t, fake = _make()
        fake.fail = "failed to read memory"
        for access in (lambda: t.read_reg(0), lambda: t.write_reg(4, 1),
                       lambda: t.read_block(0x100, 4),
                       lambda: t.read_regs_after_write(4, 1, [8])):
            with self.assertRaisesRegex(RuntimeError, "failed to read memory"):
                access()

    def test_a_short_or_garbled_reply_is_an_error(self):
        t, _ = _make()
        for reply in ("0 0x1", "0 0x1 oops", "0 0x1 0x2 0x3", "garbage", ""):
            t._cmd = lambda _tcl, r=reply: r
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                t.read_block(0x100, 2)

    def test_accesses_past_the_register_space_never_reach_openocd(self):
        t, _ = _make()
        t._cmd = mock.Mock(side_effect=AssertionError("sent"))
        for access in (lambda: t.read_reg(0x10000), lambda: t.write_reg(0x10000, 1),
                       lambda: t.read_reg(-4)):
            with self.assertRaises(ValueError):
                access()
        t.data_window_end = 0xF000
        with self.assertRaises(DataWindowError):
            t.read_block(0x100, 0x4000)
        self.assertEqual(t.read_block(0x100, 0), [])

    def test_the_window_limit_does_not_bind_single_registers(self):
        """The analyzer lowers the limit to the manager block, whose own
        registers still have to be readable."""
        t, _ = _make()
        t.data_window_end = 0xF000
        self.assertEqual(t.read_reg(0xF004), 4)

    def test_one_chain_and_no_raw_scans(self):
        t, _ = _make()
        t.select_chain(1)
        self.assertEqual(t.discovery_chains(), (1,))
        with self.assertRaises(ValueError):
            t.select_chain(2)
        with self.assertRaisesRegex(NotImplementedError, "need JTAG"):
            t.raw_dr_scan(0, 32)

    def test_cli_builds_it(self):
        args = cli.build_parser().parse_args(
            ["--backend", "openocd_swd", "--port", "7777", "--tap", "dbg.mem", "probe"])
        t = cli._make_transport(args)
        self.assertIsInstance(t, OpenOcdSwdTransport)
        self.assertEqual((t.port, t.requested_target), (7777, "dbg.mem"))

    def test_broker_names_the_default_target_one_way(self):
        keys = {TargetSpec(backend="openocd_swd", tap=tap).key()
                for tap in ("", "auto", "xc7a100t.tap")}
        self.assertEqual(keys, {"openocd_swd:127.0.0.1:6666:auto"})


def _clock(bits: str) -> str:
    """remote_bitbang characters that clock *bits* out, first bit first."""
    return "".join("df" if b == "0" else "eg" for b in bits)


@unittest.skipUnless(shutil.which("iverilog") and shutil.which("vvp"),
                     "Icarus Verilog not found")
class SwdTestbenchTests(unittest.TestCase):
    """The simulated board itself, with no OpenOCD."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        cls.vvp = Path(tmp.name) / "swd.vvp"
        swd_sim.compile_sim(cls.vvp)

    def play(self, chars: str) -> subprocess.CompletedProcess:
        return subprocess.run(["vvp", "-n", str(self.vvp)], input=chars.encode(),
                              capture_output=True, timeout=60)

    #: Line reset, idle, then a DPIDR read request and the turnaround clock.
    REQUEST = "O" + _clock("1" * 56 + "00" + "10100101") + "o" + "df"

    def test_dpidr_read(self):
        done = self.play(self.REQUEST + "cdf" * 36 + "df")
        self.assertEqual(done.returncode, 0, done.stdout)
        bits = done.stdout.decode()[:36]
        self.assertEqual(bits[:3], "100")  # OK, least significant bit first
        self.assertEqual(int(bits[3:35][::-1], 2), 0x0FC1_1001)
        self.assertEqual(int(bits[35]), bits[3:35].count("1") % 2)

    def test_wire_faults_fail_the_simulation(self):
        for name, chars in (("samples while driving", "Oc"),
                            ("drives over the port", self.REQUEST + "cdfO" + "df")):
            with self.subTest(name):
                self.assertNotEqual(self.play(chars).returncode, 0)


class SwdSimulationTests(unittest.TestCase):
    """fcapz -> OpenOCD -> SWD pins -> RTL."""

    @classmethod
    def setUpClass(cls):
        if not (shutil.which("iverilog") and shutil.which("vvp")):
            raise unittest.SkipTest("Icarus Verilog not found")
        openocd = swd_sim.find_openocd()
        if openocd is None:
            raise unittest.SkipTest(
                "no OpenOCD with SWD over remote_bitbang (newer than 0.12.0; "
                "FCAPZ_SIM_OPENOCD names one)")
        cls.sim = swd_sim.SwdSim(openocd)

    @classmethod
    def tearDownClass(cls):
        if cls.sim.close() != 0:
            raise AssertionError("the testbench found a fault on the SWD wires")

    def setUp(self):
        self.t = OpenOcdSwdTransport(port=self.sim.tcl_port)
        self.t.connect()
        self.addCleanup(self.t.close)

    def test_discovery(self):
        found = [(c["type"], c["instance"]) for c in discover_cores(self.t)]
        self.assertEqual(found, [("manager", None), ("ela", 0), ("eio", 1)])

    def test_capture_across_a_1kb_boundary(self):
        """The window starts at 0x100, so 200 words pass 0x400, where a probe
        that assumes a 1 KB auto-increment writes the address again."""
        ela = Analyzer(self.t, instance=0)
        ela.configure(CaptureConfig(
            pretrigger=20, posttrigger=179, sample_width=8, depth=1024,
            trigger=TriggerConfig("value_match", 0xA6, 0xFF)))
        ela.arm()
        with mock.patch.object(self.t, "_cmd", wraps=self.t._cmd) as sent:
            samples = ela.capture(timeout=60).samples
        self.assertEqual(samples, [(0xA6 - 20 + i) & 0xFF for i in range(200)])
        reads = [c.args[0] for c in sent.call_args_list if "read_memory 0x100 " in c.args[0]]
        self.assertEqual(len(reads), 1)
        self.assertIn("read_memory 0x100 32 200", reads[0])

    def test_eio(self):
        eio = EioController(self.t, instance=1)
        eio.attach()
        for value in (0x1234_5678, 0xFFFF_FFFF, 0):
            eio.write_outputs(value)
            self.assertEqual(eio.read_outputs(), value)
            self.assertEqual(eio.read_inputs(), value ^ 0xFFFF_FFFF)

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = cli.main([
                "--backend", "openocd_swd", "--port", str(self.sim.tcl_port),
                "--ela-instance", "0", "probe"])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out.getvalue())["depth"], 1024)

    def test_rpc(self):
        rpc = RpcServer()
        self.addCleanup(rpc.handle, {"cmd": "close"})

        def call(cmd, **fields):
            reply = rpc.handle({"cmd": cmd, **fields})
            self.assertTrue(reply["ok"], reply)
            return reply

        board = {"backend": "openocd_swd", "port": self.sim.tcl_port}
        self.assertEqual(call("scan_targets", **board)["targets"], ["fcapz.mem"])
        self.assertEqual(call("connect", **board)["instance"], 0)
        self.assertEqual([(c["type"], c["instance"]) for c in call("discover")["cores"]],
                         [("manager", None), ("ela", 0), ("eio", 1)])
        self.assertIn("eio", [c["type"] for c in call("list_cores")["cores"]])
        self.assertFalse(call("ejtag_axi_probe")["present"])
        self.assertFalse(call("axi_mon_probe")["present"])
        self.assertEqual(call("eio_connect", **board)["instance"], 1)
        call("eio_write", value=0x55)
        self.assertEqual(call("eio_read")["value"], 0xFFFF_FFAA)
        shot = call("capture", pretrigger=2, posttrigger=5, sample_width=8, depth=1024,
                    trigger_mode="value_match", trigger_value=0x20, trigger_mask=0xFF,
                    timeout=60)
        self.assertEqual([s["value"] for s in shot["result"]["samples"]],
                         list(range(0x1E, 0x26)))
        self.assertEqual(call("eio_read")["value"], 0xFFFF_FFAA)
        # As the web interface asks: the target by name, with the empty
        # ir_table it keeps.  The EIO shares the session's connection.
        found = call("eio_discover", **board, host="127.0.0.1", tap="fcapz.mem", ir_table="")
        self.assertEqual((found["chain"], found["instance"]), (1, 1))
        self.assertTrue(rpc._eio_shared)

    def test_mcp(self):
        mcp = FcapzMcpSession(capabilities=McpCapabilities(allow_eio_write=True))
        self.addCleanup(mcp.close)
        board = {"backend": "openocd_swd", "port": self.sim.tcl_port}
        mcp.connect_core("ela", **board)
        self.assertEqual(mcp.probe()["probe"]["depth"], 1024)
        self.assertEqual(mcp.connect_core("eio", **board)["instance"], 1)
        mcp.eio_write("0xf0")
        self.assertEqual(mcp.eio_read()["value"], 0xFFFF_FF0F)

    def test_a_refused_access_and_a_pulled_cable_recover(self):
        with self.assertRaisesRegex(RuntimeError, "failed to read memory"):
            self.t._run([f"{self.t.target} read_memory 0x10000 32 1"], what="past the end")
        self.assertEqual(self.t.read_reg(0xF000) & 0xFFFF, 0x434D)
        self.sim.plugged = False
        try:
            with self.assertRaises(RuntimeError):
                self.t.read_reg(0xF000)
        finally:
            self.sim.plugged = True
        self.assertEqual(self.t.read_reg(0xF000) & 0xFFFF, 0x434D)


if __name__ == "__main__":
    unittest.main()
