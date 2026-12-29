#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Build the Arty A7 Ethernet debug example with Vivado (non-project batch flow).

    python examples/arty_a7/eth/build_eth.py
    python examples/arty_a7/eth/build_eth.py --vivado PATH/TO/vivado

The bitstream, reports and Vivado logs go to ``build/arty_a7_eth/``.  The build
fails if timing is not met.  The emacZero MAC comes from the submodule in
``third_party/emaczero``; check it out first:

    git submodule update --init --checkout third_party/emaczero
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TCL = Path(__file__).resolve().with_name("build_eth.tcl")
OUT_DIR = ROOT / "build" / "arty_a7_eth"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vivado", default=None, help="path to the vivado executable")
    args = parser.parse_args()

    vivado = args.vivado or shutil.which("vivado")
    if vivado is None:
        print("vivado not on PATH; pass --vivado or source Vivado's settings script",
              file=sys.stderr)
        return 2
    if not (ROOT / "third_party" / "emaczero" / "rtl" / "eth_mac_sys.v").exists():
        print("third_party/emaczero is empty: run\n"
              "    git submodule update --init --checkout third_party/emaczero",
              file=sys.stderr)
        return 2
    run_dir = OUT_DIR
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / "vivado.log"
    result = subprocess.run(
        [vivado, "-mode", "batch", "-log", str(log),
         "-journal", str(run_dir / "vivado.jou"), "-source", str(TCL),
         "-tclargs", OUT_DIR.as_posix()],
        cwd=str(run_dir), check=False)
    if result.returncode != 0:
        print(f"[build_eth.py] vivado exited with code {result.returncode}; see {log}",
              file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
