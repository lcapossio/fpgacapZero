#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Launch a Vivado batch build of the Arty A7 VexRiscv ELA design.

The vendor-neutral twin of build_arty_mb_ela.tcl: a VexRiscv CPU drives two ELAs
over AXI and deposits the results in a mailbox, using the SAME address map,
mailbox layout and ELA parameters as the MicroBlaze build, so the same host
tests read either bitstream.

Before Vivado runs, this verifies the vendored VexRiscv core (checked in under
third_party/vexriscv/, no network needed) and compiles the firmware into
examples/arty_a7/vex_ela/fw/fw.mem (loaded by vex_cpu.v via $readmemh). The
firmware is the ELA main.c here plus the SHARED CPU-agnostic ELA driver from
examples/common/fcapz_fw/ -- the same files the MicroBlaze build compiles, since
they are pure volatile MMIO with nothing CPU-specific in them and a forked
RISC-V copy would be free to drift away from the one the host tests validate.
Requires a RISC-V GCC toolchain on PATH (or $RISCV_PREFIX).

    RISCV_PREFIX=riscv64-unknown-elf- python examples/arty_a7/build_arty_vex_ela.py
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from build import cleanup_orphans, find_vivado

ROOT = Path(__file__).resolve().parent.parent.parent
EXAMPLE_DIR = ROOT / "examples" / "arty_a7"
VEX_ELA_DIR = EXAMPLE_DIR / "vex_ela"                   # board-local: ELA main.c
COMMON_VEX = ROOT / "examples" / "common" / "vexriscv"  # shared CPU subsystem
# The CPU-agnostic ELA driver. Shared, not forked -- see the module docstring.
DRIVER_DIR = ROOT / "examples" / "common" / "fcapz_fw"
TCL_SCRIPT = EXAMPLE_DIR / "build_arty_vex_ela.tcl"
BITFILE = EXAMPLE_DIR / "arty_a7_vex_ela_top.bit"


def _load(name: str, path: Path):
    """Import a module by file path (the vex helpers are not on sys.path)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prepare_sources(out_dir: Path) -> None:
    """Verify the vendored VexRiscv core and build the firmware (pre-Vivado)."""
    get_deps = _load("vex_get_deps", COMMON_VEX / "get_deps.py")
    build_fw = _load("vex_build_fw", COMMON_VEX / "fw" / "build_fw.py")
    get_deps.fetch_vexriscv()
    build_fw.build_firmware(
        VEX_ELA_DIR / "fw",
        out_dir,
        extra_sources=[DRIVER_DIR / "fcapz_ela.c"],
        include_dirs=[DRIVER_DIR],
        march="rv32i_zicsr",   # the completion ISR sets up mtvec/mie/mask CSRs
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vivado", default=None, help="Path to vivado executable")
    parser.add_argument(
        "--log-dir",
        default=str(ROOT / "vivado" / "logs"),
        help="Directory for vivado_vex_ela_build.log and .jou",
    )
    args = parser.parse_args()

    vivado = find_vivado(args.vivado)
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    # Fetch the core + build fw.mem before Vivado so $readmemh has an image.
    prepare_sources(log_dir)

    cleanup_orphans()

    log_file = log_dir / "vivado_vex_ela_build.log"
    jou_file = log_dir / "vivado_vex_ela_build.jou"

    cmd = [
        vivado, "-mode", "batch",
        "-source", str(TCL_SCRIPT),
        "-log", str(log_file),
        "-journal", str(jou_file),
    ]
    print(f"[build_arty_vex_ela.py] vivado: {vivado}")
    print(f"[build_arty_vex_ela.py] log:    {log_file}")
    print(f"[build_arty_vex_ela.py] cwd:    {ROOT}")

    env = os.environ.copy()
    result = subprocess.run(cmd, cwd=str(ROOT), env=env, check=False)
    if result.returncode != 0:
        print(
            f"[build_arty_vex_ela.py] vivado exited with code "
            f"{result.returncode}; see {log_file}",
            file=sys.stderr,
        )
        return result.returncode

    if not BITFILE.is_file():
        print(
            f"[build_arty_vex_ela.py] build reported success but bitfile "
            f"missing: {BITFILE}",
            file=sys.stderr,
        )
        return 4

    print(f"[build_arty_vex_ela.py] success: {BITFILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
