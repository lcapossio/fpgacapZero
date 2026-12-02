# SPDX-License-Identifier: Apache-2.0

"""Exercise the CLI on the simulated Icey FPGA and shared SPI flash bus."""

import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from types import SimpleNamespace

import pytest

from fcapz import cli
from fcapz.icey_spi import IceySpiTransport

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "icey"


class SimulatedSpi:
    def __init__(self, process):
        self.process = process
        self.lines = Queue()
        self.reader = Thread(target=self._read_lines, daemon=True)
        self.reader.start()
        self.ftdi = SimpleNamespace(
            is_connected=True,
            BitMode=SimpleNamespace(BITBANG=1),
            set_bitmode=self.set_bitmode,
        )

    def _read_lines(self):
        for line in iter(self.process.stdout.readline, b""):
            self.lines.put(line)
        self.lines.put(b"")

    def control(self, command):
        self.process.stdin.write((command + "\n").encode("ascii"))
        try:
            reply = self.lines.get(timeout=10)
        except Empty as exc:
            self.process.kill()
            raise TimeoutError(f"SPI simulator stalled on {command}") from exc
        assert reply, "SPI simulator exited without replying"
        return reply.decode("ascii").strip()

    def exchange(self, data, *, duplex):
        assert duplex
        return bytes.fromhex(self.control(f"{len(data)} {data.hex(' ')}"))

    def open_bitbang_from_url(self, url, *, direction):
        assert url == IceySpiTransport.DEFAULT_URL and direction == 0

    def read_pins(self):
        return 1 << 5

    def configure(self, url, *, frequency):
        assert url == IceySpiTransport.DEFAULT_URL
        assert frequency == IceySpiTransport.SPI_HZ

    def get_port(self, cs, *, freq, mode):
        assert cs == 0 and freq == IceySpiTransport.SPI_HZ and mode == 0
        return self

    def get_gpio(self):
        return SimpleNamespace(read=lambda: 1 << 5)  # CDONE high after SRAM load

    def set_bitmode(self, direction, mode):
        assert direction == 0 and mode == self.ftdi.BitMode.BITBANG

    def close(self, *, freeze):
        assert freeze


@pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("vvp")),
                    reason="requires Icarus Verilog")
def test_icey_spi_ela_eio(tmp_path, monkeypatch, capsys):
    sources = runpy.run_path(str(EXAMPLE / "build.py"))["SOURCES"]
    simulation = tmp_path / "icey.vvp"
    subprocess.run([
        "iverilog", "-g2012", "-s", "icey_spi_link", "-I", str(ROOT / "rtl"),
        "-o", str(simulation), str(ROOT / "tb" / "icey_spi_link.sv"),
        *map(str, sources),
    ], check=True, timeout=30)

    with subprocess.Popen(["vvp", str(simulation)], bufsize=0,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            port = SimulatedSpi(process)

            def controller(*, cs_count):
                assert cs_count == 1  # CRESET_B and CDONE stay inputs
                return port

            monkeypatch.setitem(sys.modules, "pyftdi.spi",
                                SimpleNamespace(SpiController=controller))
            monkeypatch.setitem(sys.modules, "pyftdi.ftdi", SimpleNamespace(Ftdi=lambda: port))
            _check_demo(tmp_path, capsys, port)
        finally:
            process.terminate()
            process.wait(timeout=5)
            port.reader.join(timeout=5)


def _check_demo(tmp_path, capsys, port):
    # Emulate the leading configuration byte and the post-load clocks.
    # Neither transaction may enable the FPGA's MISO driver.
    for data in (b"\xff\x00\x00\x7e\xaa\x99\x7e", bytes(13)):
        assert port.exchange(data, duplex=True) == b"\xff" * len(data)
    transport = IceySpiTransport()
    transport.connect()
    try:
        assert transport.read_reg(0xF004) == 2  # MGR_COUNT
    finally:
        transport.close()

    def run(*args):
        result = cli.main(["--backend", "icey-spi", "--no-broker", *args])
        output = capsys.readouterr()
        assert result == 0, output.err
        return output.out.strip()

    eio = ("--chain", "1", "--instance", "1")
    cores = json.loads(run("discover", "--chains", "1", "--no-bridges"))
    assert {(core["type"], core["instance"]) for core in cores} == {
        ("manager", None), ("ela", 0), ("eio", 1),
    }
    assert json.loads(run("eio-probe", *eio)) == {
        "in_w": 3, "out_w": 2, "chain": 1, "instance": 1,
    }
    assert run("eio-read", *eio) == "0x0"
    run("eio-write", *eio, "0x3")
    assert port.control("-2") == "1"  # SW2 pressed, LED1 high.
    assert run("eio-read", *eio) == "0x7"

    capture_file = tmp_path / "icey.json"

    def capture(mask, value, pre, post):
        run("--chain", "1", "--ela-instance", "0", "capture",
            "--trigger-mask", mask, "--trigger-value", value,
            "--pretrigger", pre, "--posttrigger", post,
            "--probe-file", str(EXAMPLE / "icey.prob"), "--out", str(capture_file))
        result = json.loads(capture_file.read_text(encoding="utf-8"))
        transport.connect()
        try:
            assert transport.read_reg(0xF008) == 0  # MGR_ACTIVE, ELA slot
            start = transport.read_reg_stable(0x00C8)  # SEG_START, physical RAM address
        finally:
            transport.close()
        return start, [sample["value"] for sample in result["samples"]]

    _, paused = capture("0x80", "0x80", "0", "4")
    assert len(paused) == 5 and len(set(paused)) == 1
    assert paused[0] & 0xE0 == 0xE0

    run("eio-write", *eio, "0x1")
    assert port.control("-1") == "1"  # SW2 released, LED1 still high.
    assert run("eio-read", *eio) == "0x2"
    # The simulator presses SW2 as the armed ELA approaches the RAM boundary.
    # Match both SW2 and counter=31 to place the trigger in that window.
    assert port.control("-3") == "1"
    depth = 128
    start, captured = capture("0x3f", "0x3f", "8", "40")
    assert 0 <= start < depth
    assert start + len(captured) > depth, f"capture starts at {start} and stays within RAM"
    assert [sample & 0xDF for sample in captured] == [
        0x40 | (value % 32) for value in range(23, 72)
    ]
    assert all(sample & 0x20 for sample in captured[8:])
    # Closing a debug session wakes the flash and FPGA MISO stays released.
    assert port.exchange(b"\x9f\x00\x00\x00", duplex=True) == b"\xff\xef\x40\x18"


@pytest.mark.parametrize("wake_up_fails", [False, True])
def test_icey_spi_aborts_before_debug_if_flash_stays_awake(monkeypatch, wake_up_fails):
    calls = []

    def exchange(data, *, duplex):
        assert duplex
        calls.append(data[0])
        if wake_up_fails and data[0] == 0xAB and calls.count(0xAB) == 2:
            raise OSError("Flash wake failed")
        if data[0] == 0x9F:
            return b"\xff\xef\x40\x18"
        return b"\xff" * len(data)

    port = SimpleNamespace(exchange=exchange)
    controller = SimpleNamespace(
        configure=lambda *_args, **_kwargs: None,
        get_port=lambda *_args, **_kwargs: port,
        get_gpio=lambda: SimpleNamespace(read=lambda: 1 << 5),
        ftdi=SimpleNamespace(
            is_connected=True,
            BitMode=SimpleNamespace(BITBANG=1),
            set_bitmode=lambda direction, mode: calls.append(("bitmode", direction, mode)),
        ),
        close=lambda *, freeze: calls.append(("close", freeze)),
    )
    probe = SimpleNamespace(
        open_bitbang_from_url=lambda *_args, **_kwargs: None,
        read_pins=lambda: 1 << 5,
        close=lambda **_kwargs: None,
    )
    monkeypatch.setitem(sys.modules, "pyftdi.ftdi", SimpleNamespace(Ftdi=lambda: probe))
    monkeypatch.setitem(sys.modules, "pyftdi.spi",
                        SimpleNamespace(SpiController=lambda **_kwargs: controller))
    with pytest.raises(RuntimeError, match="flash did not release MISO"):
        IceySpiTransport().connect()
    assert calls == [0xAB, 0x9F, 0xB9, 0x9F, 0xAB, ("bitmode", 0, 1), ("close", True)]


def test_icey_spi_checks_cdone_before_driving_spi(monkeypatch):
    calls = []
    probe = SimpleNamespace(
        open_bitbang_from_url=lambda url, **kwargs: calls.append((url, kwargs)),
        read_pins=lambda: 0,
        close=lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "pyftdi.ftdi", SimpleNamespace(Ftdi=lambda: probe))
    monkeypatch.setitem(sys.modules, "pyftdi.spi", SimpleNamespace(
        SpiController=lambda **_kwargs: pytest.fail("SPI enabled before CDONE"),
    ))
    with pytest.raises(RuntimeError, match="CDONE is low"):
        IceySpiTransport().connect()
    assert calls == [(IceySpiTransport.DEFAULT_URL, {"direction": 0}), {"freeze": True}]
