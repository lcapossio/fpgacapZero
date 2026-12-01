# SPDX-License-Identifier: Apache-2.0

"""Exercise the Soan Papdi top through the real UART transport and CLI."""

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
from fcapz.transport import SerialTapTransport

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "soan_papdi"
BAUD = 115_200
SIM_BAUD = 1_000_000

pytestmark = pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("vvp")),
                               reason="requires Icarus Verilog")


class SimulatedSerial:
    def __init__(self, process):
        self.process = process
        self.reply = b""
        self.lines = Queue()
        self.reader = Thread(target=self._read_lines, daemon=True)
        self.reader.start()

    def _read_lines(self):
        for line in iter(self.process.stdout.readline, b""):
            self.lines.put(line)
        self.lines.put(b"")

    def exchange(self, command):
        self.process.stdin.write((command + "\n").encode("ascii"))
        try:
            reply = self.lines.get(timeout=10)
        except Empty as exc:
            raise TimeoutError(f"UART simulation stalled on {command}") from exc
        assert reply, "UART simulation exited without replying"
        return reply.decode("ascii").strip()

    def write(self, data):
        self.reply = bytes.fromhex(self.exchange(f"{len(data)} {data.hex(' ')}"))
        return len(data)

    def read(self, count):
        head, self.reply = self.reply[:count], self.reply[count:]
        return head

    @property
    def in_waiting(self):
        return len(self.reply)

    def flush(self):
        pass

    def close(self):
        pass

    def reset_input_buffer(self):
        self.reply = b""

    def reset_output_buffer(self):
        pass


@pytest.fixture
def uart_link(tmp_path, monkeypatch, request):
    sources = runpy.run_path(str(EXAMPLE / "build.py"))["SOURCES"]
    simulation = tmp_path / "soan_papdi.vvp"
    subprocess.run([
        "iverilog", "-g2012", "-s", "soan_papdi_uart_link", "-I", str(ROOT / "rtl"),
        f"-Psoan_papdi_uart_link.BAUD_RATE={request.param}",
        "-o", str(simulation), str(ROOT / "tb" / "soan_papdi_uart_link.sv"),
        *map(str, sources),
    ], check=True, timeout=30)

    with subprocess.Popen(["vvp", str(simulation)], bufsize=0,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        port = SimulatedSerial(process)
        monkeypatch.setitem(sys.modules, "serial",
                            SimpleNamespace(Serial=lambda *_args, **_kwargs: port))
        try:
            yield port
        finally:
            process.terminate()
            process.wait(timeout=5)
            port.reader.join(timeout=5)


@pytest.mark.parametrize("uart_link", [BAUD], indirect=True)
def test_first_uart_read_after_reset(uart_link):
    # The INFO handshake uses no TCK edges, so this is the first register scan.
    transport = SerialTapTransport("sim", baudrate=BAUD)
    transport.connect()
    try:
        assert transport.read_reg(0xF004) == 2  # MGR_COUNT
    finally:
        transport.close()


@pytest.mark.parametrize("uart_link", [SIM_BAUD], indirect=True)
def test_soan_papdi_uart_ela_eio(tmp_path, capsys, uart_link):
    def run(*args):
        result = cli.main(["--backend", "serial", "--serial-port", "sim",
                           "--baud", str(SIM_BAUD), "--no-broker", *args])
        output = capsys.readouterr()
        assert result == 0, output.err
        return output.out.strip()

    cores = json.loads(run("discover", "--chains", "1", "--no-bridges"))
    assert {(core["type"], core["instance"]) for core in cores} == {
        ("manager", None), ("ela", 0), ("eio", 1),
    }
    eio = ("--chain", "1", "--instance", "1")
    assert uart_link.exchange("-1") == "0"
    assert run("eio-read", *eio) == "0x0"
    run("eio-write", *eio, "0x3")
    assert uart_link.exchange("-2") == "1"
    assert run("eio-read", *eio) == "0x7"

    def capture(mask, value, pre, post):
        result_path = tmp_path / "capture.json"
        run("--chain", "1", "--ela-instance", "0", "capture",
            "--trigger-mask", mask, "--trigger-value", value,
            "--pretrigger", pre, "--posttrigger", post,
            "--probe-file", str(EXAMPLE / "soan_papdi.prob"), "--out", str(result_path))
        result = json.loads(result_path.read_text(encoding="utf-8"))
        return [sample["value"] for sample in result["samples"]]

    paused = capture("0x80", "0x80", "0", "4")
    assert len(paused) == 5 and len(set(paused)) == 1
    assert paused[0] & 0xE0 == 0xE0

    run("eio-write", *eio, "0x1")
    assert uart_link.exchange("-1") == "1"
    assert run("eio-read", *eio) == "0x2"
    captured = capture("0x1f", "0x1f", "8", "16")
    assert captured == [0x40 | (value % 32) for value in range(23, 48)]
