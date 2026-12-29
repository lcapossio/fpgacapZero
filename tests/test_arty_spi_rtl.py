# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the Arty SPI hardware checks on the simulated design."""

import shutil
import subprocess
import sys
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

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


@pytest.fixture(scope="module")
def simulation(tmp_path_factory):
    output = tmp_path_factory.mktemp("arty_spi") / "link.vvp"
    subprocess.run(
        ["iverilog", "-g2012", "-s", "arty_a7_spi_link", "-I", str(ROOT / "rtl"),
         "-o", str(output), *map(str, SOURCES)], check=True, timeout=60)
    return output


@pytest.fixture
def port(simulation, modules):
    with subprocess.Popen(["vvp", str(simulation)], bufsize=0,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        jtag = SimulatedJtag(process)
        try:
            port = modules[1].JtagSpiPort(jtag)
            port.check_id()
            port.set_half_period(2)
            yield port
        finally:
            process.kill()
            process.wait(timeout=5)
            jtag.reader.join(timeout=5)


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


def test_checks_notice_a_wrong_enable(port, modules):
    # A transfer that is answered although it was not a read.
    port.enable_errors.append((b"\x80", 1))
    with pytest.raises(AssertionError, match="wrong MISO enable"):
        modules[0].check_enable(port)
