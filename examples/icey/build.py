#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Build the Icey SRAM image using native or YoWASP iCE40 tools on PATH."""

import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUT = HERE / "out"
RTL = ROOT / "rtl"
SOURCES = [HERE / "icey_top.v"] + [
    RTL / f"{name}.v"
    for name in (
        "fcapz_uart_tap", "fcapz_tap_bridge", "jtag_reg_iface", "reset_sync",
        "fcapz_debug_multi_core", "fcapz_core_manager", "fcapz_eio",
        "fcapz_ela", "dpram", "trig_compare",
    )
]


def find_tool(name):
    path = shutil.which(name) or shutil.which(f"yowasp-{name}")
    if path is None:
        raise SystemExit(f"Install {name} or yowasp-{name} and add it to PATH.")
    return path


def main():
    yosys, nextpnr, icepack = map(find_tool, ("yosys", "nextpnr-ice40", "icepack"))
    OUT.mkdir(exist_ok=True)

    # Run from the repository root so Yosys sees only relative paths.
    sources = " ".join(path.relative_to(ROOT).as_posix() for path in SOURCES)
    out = OUT.relative_to(ROOT).as_posix()
    subprocess.run([
        yosys, "-Q", "-q", "-l", f"{out}/yosys.log", "-p",
        f"read_verilog -Irtl {sources}; synth_ice40 -top icey_top -json {out}/icey.json",
    ], cwd=ROOT, check=True)
    subprocess.run([
        nextpnr, "--up5k", "--package", "sg48", "--freq", "12",
        "--json", "icey.json", "--pcf", (HERE / "icey.pcf").as_posix(),
        "--asc", "icey.asc", "--report", "nextpnr.json", "-l", "nextpnr.log",
    ], cwd=OUT, check=True)
    subprocess.run([icepack, "icey.asc", "icey.bin"], cwd=OUT, check=True)
    print(f"Built {OUT / 'icey.bin'}")


if __name__ == "__main__":
    main()
