# SPDX-License-Identifier: Apache-2.0

"""Exercise the real host CLI against the Icey design's simulated UART pins."""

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
EXAMPLE = ROOT / "examples" / "icey"
# Use a smaller UART divisor for this simulation. The board image uses 115200.
SIM_BAUD = 1_000_000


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
            self.process.kill()
            raise TimeoutError(f"UART simulator stalled on {command}") from exc
        assert reply, "UART simulator exited without replying"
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


@pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("vvp")),
                    reason="requires Icarus Verilog")
def test_icey_uart_ela_eio(tmp_path, monkeypatch, capsys):
    sources = runpy.run_path(str(EXAMPLE / "build.py"))["SOURCES"]
    simulation = tmp_path / "icey.vvp"
    subprocess.run([
        "iverilog", "-g2012", "-s", "icey_uart_link", f"-Picey_uart_link.BAUD_RATE={SIM_BAUD}",
        "-I", str(ROOT / "rtl"),
        "-o", str(simulation), str(ROOT / "tb" / "icey_uart_link.sv"),
        *map(str, sources),
    ], check=True, timeout=30)

    with subprocess.Popen(["vvp", str(simulation)], bufsize=0,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            port = SimulatedSerial(process)
            monkeypatch.setitem(sys.modules, "serial",
                                SimpleNamespace(Serial=lambda *_args, **_kwargs: port))
            _check_demo(tmp_path, capsys, port)
        finally:
            process.terminate()
            process.wait(timeout=5)
            port.reader.join(timeout=5)


def _check_demo(tmp_path, capsys, port):
    # INFO uses no TCK edges. This is the first register read out of reset.
    transport = SerialTapTransport("sim", baudrate=SIM_BAUD)
    transport.connect()
    try:
        assert transport.read_reg(0xF004) == 2  # MGR_COUNT
    finally:
        transport.close()

    def run(*args):
        result = cli.main(["--backend", "serial", "--serial-port", "sim",
                           "--baud", str(SIM_BAUD), "--no-broker", *args])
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
    assert port.exchange("-2") == "1"  # SW2 pressed, LED1 high.
    assert run("eio-read", *eio) == "0x7"

    capture_file = tmp_path / "icey.json"

    def capture(mask, value, pre, post, *options):
        run("--chain", "1", "--ela-instance", "0", "capture",
            "--trigger-mask", mask, "--trigger-value", value,
            "--pretrigger", pre, "--posttrigger", post, *options,
            "--probe-file", str(EXAMPLE / "icey.prob"), "--out", str(capture_file))
        result = json.loads(capture_file.read_text(encoding="utf-8"))
        transport.connect()
        try:
            assert transport.read_reg(0xF008) == 0  # MGR_ACTIVE, ELA slot
            start = transport.read_reg_stable(0x00C8)  # SEG_START, physical RAM address
        finally:
            transport.close()
        return start, [sample["value"] for sample in result["samples"]]

    paused_start, paused = capture("0x80", "0x80", "0", "4")
    assert len(paused) == 5 and len(set(paused)) == 1
    assert paused[0] & 0xE0 == 0xE0

    run("eio-write", *eio, "0x1")
    assert port.exchange("-1") == "1"  # SW2 released, LED1 still high.
    assert run("eio-read", *eio) == "0x2"
    # DONE freezes the write pointer just past the paused capture. Time the
    # holdoff from there so the next match, up to 31 clocks later, has samples
    # on both sides of the RAM boundary in its 8-pre/40-post window.
    depth = 128
    next_write = (paused_start + len(paused)) % depth
    holdoff = depth + (96 - next_write) % depth
    start, captured = capture("0x1f", "0x1f", "8", "40", "--trigger-holdoff", str(holdoff))
    assert 0 <= start < depth
    assert start + len(captured) > depth, f"capture starts at {start} and stays within RAM"
    assert captured == [0x40 | (value % 32) for value in range(23, 72)]
