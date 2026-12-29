#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Build the Arty A7 SPI adapter test with Vivado (non-project batch flow).

    python examples/arty_a7/spi/build_spi.py                # Verilog adapter
    python examples/arty_a7/spi/build_spi.py --hdl vhdl     # VHDL adapter
    python examples/arty_a7/spi/build_spi.py --vivado PATH/TO/vivado

The bitstream, reports and Vivado logs go to ``build/arty_a7_spi/``.  The build
fails if timing is not met or the SPI paths were not timed.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TCL = Path(__file__).resolve().with_name("build_spi.tcl")
OUT_DIR = ROOT / "build" / "arty_a7_spi"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hdl", choices=("verilog", "vhdl"), default="verilog",
                        help="which SPI adapter to build in (default: verilog)")
    parser.add_argument("--vivado", default=None, help="path to the vivado executable")
    args = parser.parse_args()

    vivado = args.vivado or shutil.which("vivado")
    if vivado is None:
        print("vivado not on PATH; pass --vivado or source Vivado's settings script",
              file=sys.stderr)
        return 2
    # One directory each, so both can build at the same time.
    run_dir = OUT_DIR / args.hdl
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / "vivado.log"
    result = subprocess.run(
        [vivado, "-mode", "batch", "-log", str(log),
         "-journal", str(run_dir / "vivado.jou"), "-source", str(TCL),
         "-tclargs", args.hdl, OUT_DIR.as_posix()],
        cwd=str(run_dir), check=False)
    if result.returncode != 0:
        print(f"[build_spi.py] vivado exited with code {result.returncode}; see {log}",
              file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
