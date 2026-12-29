# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the Arty SPI hardware checks on the simulated design."""

import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "arty_a7" / "spi"

SOURCES = [
    ROOT / "tb" / "arty_a7_spi_link.sv",
    EXAMPLE / "arty_a7_spi_top.v",
    EXAMPLE / "spi_test_master.v",
    *(ROOT / "rtl" / name for name in (
        "jtag_tap/jtag_tap_xilinx7.v", "jtag_reg_iface.v", "fcapz_spi_reg_iface.v",
        "fcapz_hub_reset.v", "reset_sync.v", "fcapz_core_manager.v",
        "fcapz_debug_multi_core.v", "fcapz_ela.v", "fcapz_eio.v", "dpram.v",
        "trig_compare.v")),
]

pytestmark = pytest.mark.skipif(
    not (shutil.which("iverilog") and shutil.which("vvp")),
    reason="requires Icarus Verilog")


class SimulatedJtag:
    """``raw_dr_scan_batch`` on the simulator."""

    def __init__(self, process):
        self.process = process
        self.lines = Queue()
        self.reader = Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in iter(self.process.stdout.readline, b""):
            self.lines.put(line)
        self.lines.put(b"")

    def raw_dr_scan_batch(self, scans, *, chain):
        assert chain == 1 and all(width == 49 for _, width in scans)
        request = " ".join([str(len(scans)), *(f"{bits:x}" for bits, _ in scans)])
        self.process.stdin.write(request.encode("ascii") + b"\n")
        try:
            reply = self.lines.get(timeout=20)
        except Empty as exc:
            raise TimeoutError("the simulator stalled") from exc
        assert reply, "the simulator exited"
        return [int(word, 16) for word in reply.split()]


@pytest.fixture(scope="module")
def modules():
    sys.path.insert(0, str(EXAMPLE))
    try:
        import spi_checks
        import spi_link
        yield spi_checks, spi_link
    finally:
        sys.path.remove(str(EXAMPLE))


def compile_design(directory, sources=SOURCES):
    output = directory / "link.vvp"
    subprocess.run(
        ["iverilog", "-g2012", "-s", "arty_a7_spi_link", "-I", str(ROOT / "rtl"),
         "-o", str(output), *map(str, sources)], check=True, timeout=60)
    return output


@contextmanager
def simulated_port(simulation, spi_link):
    with subprocess.Popen(["vvp", str(simulation)], bufsize=0,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        jtag = SimulatedJtag(process)
        try:
            port = spi_link.JtagSpiPort(jtag)
            port.released_level = 1  # the testbench's pull-up
            port.check_id()
            port.set_half_period(2)
            yield port
        finally:
            process.kill()
            process.wait(timeout=5)
            jtag.reader.join(timeout=5)


@pytest.fixture(scope="module")
def simulation(tmp_path_factory):
    return compile_design(tmp_path_factory.mktemp("arty_spi"))


@pytest.fixture
def port(simulation, modules):
    with simulated_port(simulation, modules[1]) as port:
        yield port


def test_first_frame_and_discovery(port, modules):
    modules[0].check_first_frame(port)
    modules[0].check_discovery(port)


@pytest.mark.parametrize("half_period", [2, 5])
def test_frames(port, modules, half_period):
    port.set_half_period(half_period)
    modules[0].check_frames(port)


def test_eio(port, modules):
    modules[0].check_eio(port, 12)


def test_captures(port, modules):
    modules[0].check_captures(port, 3)


def test_reset(port, modules):
    modules[0].check_reset(port)


def test_hardware_test_refuses_an_unknown_adapter(modules, monkeypatch):
    # It used to load the Verilog image for any value but "vhdl".
    import test_hw_spi

    monkeypatch.delenv("FPGACAP_SKIP_HW", raising=False)
    monkeypatch.setattr(test_hw_spi, "_HDL", "vhd")
    monkeypatch.setattr(
        test_hw_spi, "XilinxHwServerTransport",
        lambda **kwargs: pytest.fail("connected to the board"))
    with pytest.raises(ValueError, match="verilog or vhdl, not 'vhd'"):
        test_hw_spi.setUpModule()


ADAPTER = "fcapz_spi_reg_iface.v"
TOP = "arty_a7_spi_top.v"


@pytest.mark.parametrize("name, old, new, check, message", [
    pytest.param(ADAPTER, "spi_miso_oe <= replying;",
                 "spi_miso_oe <= replying || (write_cmd && byte_index >= 4);",
                 "check_frames", "wrong MISO enable", id="driven during writes"),
    pytest.param(ADAPTER, "byte_index >= 4 && byte_index < 8;", "byte_index >= 4;",
                 "check_frames", "after the 64th bit", id="driven after the reply"),
    pytest.param(TOP, ".T(~miso_oe)", ".T(1'b0)",
                 "check_frames", "pad not released", id="pad always driven"),
    pytest.param(TOP, ".jtag_rst(hub_rst)", ".jtag_rst(1'b1)",
                 "check_first_frame", "MGR_EPOCH", id="hub held in reset"),
    pytest.param(TOP, ".jtag_rst(hub_rst)", ".jtag_rst(1'b0)",
                 "check_first_frame", "MGR_EPOCH", id="hub never reset"),
    pytest.param("fcapz_ela.v",
                 "wire reset_pulse = (reset_toggle_sync3 ^ reset_toggle_sync4) & !cmd_drop;",
                 "wire reset_pulse = 1'b0;",
                 "check_reset", "status after the reset", id="ELA reset lost"),
])
def test_checks_notice_a_broken_design(
        tmp_path, modules, name, old, new, check, message):
    source = next(path for path in SOURCES if path.name == name)
    text = source.read_text(encoding="utf-8")
    assert text.count(old) == 1
    broken = tmp_path / name
    broken.write_text(text.replace(old, new), encoding="utf-8")
    simulation = compile_design(
        tmp_path, [broken if path == source else path for path in SOURCES])
    with simulated_port(simulation, modules[1]) as port:
        with pytest.raises(AssertionError, match=message):
            getattr(modules[0], check)(port)


def test_full_depth_check_notices_a_repeated_block(modules, monkeypatch):
    # The simulation is too slow for the capture itself.
    def analyzer(samples):
        return SimpleNamespace(
            configure=lambda config: None, arm=lambda: None,
            capture=lambda timeout: SimpleNamespace(samples=samples))

    counter = [(0x1299 - 1000 + index) & 0xFFFF for index in range(1024)]
    check = modules[0].check_full_depth.__wrapped__
    monkeypatch.setattr(modules[0], "attach_analyzer", analyzer)
    check(None, counter)
    for block in (256, 512):
        start = 1000 // block * block  # the block that holds the trigger
        with pytest.raises(AssertionError, match="captured counter"):
            check(None, counter[start:start + block] * (1024 // block))


def test_a_transfer_is_refused_while_another_runs(port):
    port.set_half_period(400)
    write, start = 1 << 48, 0x0004 << 32
    port._scan(write | start | 64)  # about 0.5 ms
    port.set_half_period(2)  # must not change the transfer that runs
    with pytest.raises(RuntimeError, match="still busy"):
        port.transfer(b"\x00", 8)
    while port._registers(0x0008)[0] & 1:
        pass
    assert port._registers(0x0020, 0x0024) == [0, 0xFFFF_FFFF]  # all 64 bits
    port.exchange(bytes(8))


class BusyJtag:
    """A test master that stays busy for *polls* batches after a start."""

    def __init__(self, polls):
        self.polls = polls
        self.left = 0
        self.addr = 0

    def raw_dr_scan_batch(self, scans, *, chain):
        self.left = max(0, self.left - 1)
        got = []
        for frame, _ in scans:
            got.append(int(self.addr == 0x0008 and self.left > 0))
            self.addr = frame >> 32 & 0xFFFF
            if frame >> 48 and self.addr == 0x0004:
                self.left = self.polls
        return got


def test_slow_transfers_get_more_polls(modules):
    port = modules[1].JtagSpiPort(BusyJtag(2000))
    port._half_period = 0x1000  # 5.4 ms for 64 bits
    port.transfer(b"\x80", 64)
    port._half_period = 2
    with pytest.raises(TimeoutError, match="stayed busy"):
        port.transfer(b"\x80", 64)
