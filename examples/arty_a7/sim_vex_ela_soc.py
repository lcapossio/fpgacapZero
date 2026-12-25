#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""Simulate the whole VexRiscv ELA SoC (tb/arty_vex_ela_soc_tb.sv) with iverilog.

Builds vex_ela/fw/main.c with short interrupt/poll spin budgets, so the bench's
negative control times out in thousands of simulated spins rather than
millions, and writes that image to the simulation directory -- never over the
hardware fw.mem. Then compiles the real arty_a7_vex_ela_top with the bench's
MMCM/BUFG/JTAG-bridge stubs and runs it next to the image.

Needs iverilog/vvp and a RISC-V gcc on PATH (see build_fw.py for the accepted
prefixes). Not part of sim/run_sim.py for that reason: the RISC-V toolchain is
not a requirement of the core regression.

Usage:  python examples/arty_a7/sim_vex_ela_soc.py [--out build/sim_vex_ela_soc]
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
EXAMPLE_DIR = ROOT / "examples" / "arty_a7"
RTL = ROOT / "rtl"
COMMON_VEX = ROOT / "examples" / "common" / "vexriscv"
DRIVER_DIR = ROOT / "examples" / "common" / "fcapz_fw"

# The top's synthesis sources (build_arty_vex_ela.tcl) minus the JTAG bridge
# and its TAP, which the bench replaces with a bench-driven AXI master.
SOURCES = [
    ROOT / "tb" / "arty_vex_ela_soc_tb.sv",
    RTL / "reset_sync.v",
    RTL / "dpram.v",
    RTL / "trig_compare.v",
    RTL / "dff_sync.v",
    RTL / "dff_reg_sync.v",
    RTL / "fcapz_ela.v",
    RTL / "fcapz_axil_regbus.v",
    RTL / "fcapz_seam_lock.v",
    RTL / "fcapz_ela_axi.v",
    RTL / "fcapz_axi_interconnect.v",
    EXAMPLE_DIR / "arty_a7_axi_route.v",
    EXAMPLE_DIR / "fcapz_axi_guard.v",
    EXAMPLE_DIR / "arty_a7_ela_dma.v",
    EXAMPLE_DIR / "arty_a7_ela.v",
    EXAMPLE_DIR / "fcapz_axi_mailbox.v",
    EXAMPLE_DIR / "arty_a7_vex_ela_top.v",
    ROOT / "third_party" / "vexriscv" / "VexRiscv_Lite.v",
    COMMON_VEX / "vex_cpu.v",
    EXAMPLE_DIR / "vex" / "vex_sys.v",
]

# Short budgets: a real completion interrupts within a few hundred cycles, so
# 5000 spins is still a wide margin, while a cut interrupt times out quickly.
SIM_CFLAGS = ["-DIRQ_WAIT_SPINS=5000u", "-DWAIT_DONE_SPINS=5000u"]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "build" / "sim_vex_ela_soc"))
    args = ap.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    build_fw = _load("vex_build_fw", COMMON_VEX / "fw" / "build_fw.py")
    build_fw.build_firmware(
        EXAMPLE_DIR / "vex_ela" / "fw",
        out,
        extra_sources=[DRIVER_DIR / "fcapz_ela.c"],
        include_dirs=[DRIVER_DIR],
        march="rv32i_zicsr",
        extra_cflags=SIM_CFLAGS,
        mem_path=out / "fw.mem",
    )

    vvp = out / "soc.vvp"
    cmd = ["iverilog", "-g2012", "-I", str(RTL), "-s", "arty_vex_ela_soc_tb",
           "-o", str(vvp), *map(str, SOURCES)]
    print("[sim]", " ".join(cmd))
    if subprocess.run(cmd).returncode != 0:
        return 1
    # cwd=out so vex_cpu.v's bare $readmemh("fw.mem") finds the sim image.
    run = subprocess.run(["vvp", "-n", str(vvp)], cwd=out,
                         capture_output=True, text=True)
    sys.stdout.write(run.stdout)
    sys.stderr.write(run.stderr)
    ok = run.returncode == 0 and "RESULT: PASS" in run.stdout
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
