#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Build the Soan Papdi demo with Yosys, nextpnr-ice40, and IceStorm."""

import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUT = HERE / "out"
RTL = ROOT / "rtl"
SOURCES = [HERE / "soan_papdi_top.v"] + [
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
        raise SystemExit(f"Install {name} and add it to PATH.")
    return path


def main():
    yosys, nextpnr, icepack = map(find_tool, ("yosys", "nextpnr-ice40", "icepack"))
    OUT.mkdir(exist_ok=True)

    # Relative paths keep the same arguments usable with native and WASM tools.
    sources = " ".join(path.relative_to(ROOT).as_posix() for path in SOURCES)
    out = OUT.relative_to(ROOT).as_posix()
    pcf = (HERE / "soan_papdi.pcf").relative_to(ROOT).as_posix()
    subprocess.run([
        yosys, "-Q", "-q", "-l", f"{out}/yosys.log", "-p",
        f"read_verilog -Irtl {sources}; synth_ice40 -top soan_papdi_top "
        f"-json {out}/soan_papdi.json",
    ], cwd=ROOT, check=True)
    subprocess.run([
        nextpnr, "--up5k", "--package", "sg48", "--freq", "12",
        "--json", f"{out}/soan_papdi.json", "--pcf", pcf,
        "--asc", f"{out}/soan_papdi.asc", "--report", f"{out}/nextpnr.json",
        "-l", f"{out}/nextpnr.log",
    ], cwd=ROOT, check=True)
    subprocess.run([
        icepack, f"{out}/soan_papdi.asc", f"{out}/soan_papdi.bin",
    ], cwd=ROOT, check=True)
    print(f"Built {OUT / 'soan_papdi.bin'}")


if __name__ == "__main__":
    main()
