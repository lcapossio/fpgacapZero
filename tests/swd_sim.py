# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Real OpenOCD driving the simulated SWD port.

OpenOCD's remote_bitbang adapter connects to a socket here, and this module
carries its characters to ``tb/fcapz_swd_openocd_tb.sv`` in Icarus.  OpenOCD
drives SWD over remote_bitbang only in builds newer than the 0.12.0 release;
``FCAPZ_SIM_OPENOCD`` names one that is not first on PATH.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sim"))

import run_sim  # noqa: E402

TOP = "fcapz_swd_openocd_tb"
CONFIG = ROOT / "examples" / "swd" / "fcapz_swd.cfg"


def find_openocd() -> str | None:
    """An OpenOCD that offers SWD on remote_bitbang, or ``None``."""
    exe = os.environ.get("FCAPZ_SIM_OPENOCD") or shutil.which("openocd")
    if not exe:
        return None
    try:
        done = subprocess.run(
            [exe, "-c", "adapter driver remote_bitbang", "-c", "transport select swd",
             "-c", "echo fcapz-swd-ok", "-c", "shutdown"],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return exe if "fcapz-swd-ok" in done.stdout + done.stderr else None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def compile_sim(vvp: Path) -> None:
    _, sources = run_sim.TESTBENCHES["fcapz_swd_reg_iface"]
    subprocess.run(
        ["iverilog", "-g2012", "-I", str(ROOT / "rtl"), "-s", TOP, "-o", str(vvp),
         str(ROOT / "tb" / f"{TOP}.sv"), *map(str, sources)],
        check=True, capture_output=True, text=True,
    )


class SwdSim:
    """The simulated board with OpenOCD attached; ``tcl_port`` serves Tcl."""

    def __init__(self, openocd: str):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        work = Path(self._tmp.name)
        vvp = work / "swd.vvp"
        self.log_path = work / "openocd.log"
        compile_sim(vvp)
        self._sim = self._openocd = None
        #: False cuts the wires: the board sees nothing, and SWDIO reads 1.
        self.plugged = True
        self._listener = socket.create_server(("127.0.0.1", 0))
        try:
            self._sim = subprocess.Popen(
                ["vvp", "-n", str(vvp)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                bufsize=0,
            )
            threading.Thread(target=self._bridge, daemon=True).start()
            self.tcl_port = free_port()
            self._start_openocd(openocd)
        except BaseException:
            self.close()
            raise

    def _start_openocd(self, openocd: str) -> None:
        lines = [
            "adapter driver remote_bitbang",
            "remote_bitbang host 127.0.0.1",
            f"remote_bitbang port {self._listener.getsockname()[1]}",
            "telnet port disabled", f"tcl port {self.tcl_port}",
        ]
        args = [a for line in lines for a in ("-c", line)] + [
            "-f", str(CONFIG), "-c", "init", "-c", "echo fcapz-ready"]
        with open(self.log_path, "w", encoding="utf-8") as log:
            self._openocd = subprocess.Popen(
                [openocd, *args], stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._openocd.poll() is not None:
                break
            if "fcapz-ready" in self.log():
                return
            time.sleep(0.05)
        raise RuntimeError(f"OpenOCD did not start:\n{self.log()}")

    def _bridge(self) -> None:
        try:
            conn, _ = self._listener.accept()
            with conn:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                while data := conn.recv(65536):
                    reads = data.count(b"c")
                    if not self.plugged:
                        conn.sendall(b"1" * reads)
                        continue
                    self._sim.stdin.write(data)
                    reply = b""
                    while len(reply) < reads:
                        chunk = self._sim.stdout.read(reads - len(reply))
                        if not chunk:
                            return  # the simulation ended: see its exit status
                        reply += chunk
                    if reply:
                        conn.sendall(reply)
        except (OSError, ValueError):
            pass  # closed under us

    def log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def close(self) -> int | None:
        """Stop OpenOCD and the simulation; returns the latter's exit status,
        nonzero when the testbench found a fault on the wires."""
        if self._openocd is not None:
            # Ask first: where ``openocd`` is a .cmd wrapper, kill() ends the
            # wrapper and leaves OpenOCD running.
            try:
                with socket.create_connection(("127.0.0.1", self.tcl_port), timeout=5) as s:
                    s.sendall(b"shutdown\x1a")
                    self._openocd.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self._openocd.kill()
            self._openocd.wait()
        self._listener.close()
        status = None
        if self._sim is not None:
            try:
                self._sim.stdin.close()
            except OSError:
                pass
            try:
                status = self._sim.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._sim.kill()
                self._sim.wait()
            self._sim.stdout.close()
        self._tmp.cleanup()
        return status
