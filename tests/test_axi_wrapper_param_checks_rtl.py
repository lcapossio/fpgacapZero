# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The AXI wrappers refuse an address port too narrow for their registers.

Built with one, a core still answers: an ELA advertises a lock that no address
reaches, and an EIO drops writes to its outputs.  Narrow ports that reach every
register stay legal.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sim"))

import run_cocotb_axil as axil  # noqa: E402

ELA, EIO = "fcapz_ela_axi", "fcapz_eio_axil"
SOURCES = {
    ("verilog", ELA): axil.VERILOG_SOURCES,
    ("verilog", EIO): axil.EIO_VERILOG_SOURCES,
    ("vhdl", ELA): axil.VHDL_SOURCES,
    ("vhdl", EIO): axil.EIO_VHDL_SOURCES,
}

LOCK = ("LOCK_EN_needs_AXI_ADDR_W_of_at_least_16", "LOCK_EN needs AXI_ADDR_W of at least 16")
WIDTH = ("AXI_ADDR_W_must_be_at_least_8", "AXI_ADDR_W must be at least 8")
MAP = ("OUT_W_must_fit_the_register_map", "OUT_W must fit the 64 KiB register map")
OUT = ("AXI_ADDR_W_must_reach_the_last_OUT_word", "AXI_ADDR_W must reach the last OUT word")

# (wrapper, parameters, expected message in Verilog and VHDL, or None)
CASES = [
    (ELA, {}, None),
    (ELA, {"AXI_ADDR_W": 8}, None),
    (ELA, {"AXI_ADDR_W": 12}, None),
    (ELA, {"AXI_ADDR_W": 16, "LOCK_EN": 1}, None),
    (ELA, {"AXI_ADDR_W": 32, "LOCK_EN": 1}, None),
    (ELA, {"AXI_ADDR_W": 7}, WIDTH),
    (ELA, {"AXI_ADDR_W": 15, "LOCK_EN": 1}, LOCK),
    (ELA, {"AXI_ADDR_W": 12, "LOCK_EN": 1}, LOCK),
    (EIO, {"AXI_ADDR_W": 9}, None),
    (EIO, {"AXI_ADDR_W": 32}, None),
    (EIO, {"AXI_ADDR_W": 9, "OUT_W": 2048}, None),
    (EIO, {"AXI_ADDR_W": 8}, OUT),
    (EIO, {"AXI_ADDR_W": 9, "OUT_W": 2049}, OUT),
    (EIO, {"AXI_ADDR_W": 17, "OUT_W": 522240}, None),
    (EIO, {"AXI_ADDR_W": 17, "OUT_W": 522241}, MAP),
]


def _run(command: list[str], cwd: Path) -> tuple[int, str]:
    done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=120)
    return done.returncode, done.stdout + done.stderr


def _name(value: object) -> str | None:
    if isinstance(value, dict):
        return "-".join(f"{k}={v}" for k, v in value.items()) or "defaults"
    return None if isinstance(value, str) else ("ok" if value is None else "refused")


@pytest.mark.parametrize(("top", "params", "expected"), CASES, ids=_name)
def test_verilog(tmp_path: Path, top: str, params: dict[str, int], expected) -> None:
    if shutil.which("iverilog") is None:
        pytest.skip("iverilog not on PATH")
    code, log = _run(
        ["iverilog", "-g2012", "-I", str(ROOT / "rtl"), "-s", top,
         *(f"-P{top}.{name}={value}" for name, value in params.items()),
         "-o", "top.vvp", *map(str, SOURCES["verilog", top])],
        tmp_path,
    )
    if expected is None:
        assert code == 0, log
    else:
        assert code != 0 and expected[0] in log, log


@pytest.mark.parametrize(("top", "params", "expected"), CASES, ids=_name)
def test_vhdl(tmp_path: Path, top: str, params: dict[str, int], expected) -> None:
    if shutil.which("ghdl") is None:
        pytest.skip("ghdl not on PATH")
    code, log = _run(
        ["ghdl", "-i", "--std=08", *map(str, SOURCES["vhdl", top])], tmp_path)
    assert code == 0, log
    code, log = _run(["ghdl", "-m", "--std=08", top], tmp_path)
    assert code == 0, log
    # The checks run at elaboration.
    code, log = _run(
        ["ghdl", "-r", "--std=08", top, "--stop-time=1ns",
         *(f"-g{name}={value}" for name, value in params.items())],
        tmp_path,
    )
    if expected is None:
        assert code == 0, log
    else:
        assert code != 0 and expected[1] in log, log
