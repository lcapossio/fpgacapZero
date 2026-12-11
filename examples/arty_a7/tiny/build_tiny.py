#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Build the Arty A7 tiny ELA example with Vivado (non-project batch flow).

    python examples/arty_a7/tiny/build_tiny.py                # Verilog top
    python examples/arty_a7/tiny/build_tiny.py --hdl vhdl     # VHDL top
    python examples/arty_a7/tiny/build_tiny.py --vivado PATH/TO/vivado

The bitstream and the utilization/timing reports go to ``build/arty_a7_tiny/``
(``arty_a7_tiny_top.bit``, or ``arty_a7_tiny_top_vhdl.bit`` for ``--hdl vhdl``);
the Vivado log and journal go there too.  The build fails if timing is not met.
Exit code 0 on success.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TCL = Path(__file__).resolve().with_name("build_tiny.tcl")
OUT_DIR = ROOT / "build" / "arty_a7_tiny"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hdl", choices=("verilog", "vhdl"), default="verilog",
                        help="which top and wrapper to build (default: verilog)")
    parser.add_argument("--vivado", default=None, help="path to the vivado executable")
    parser.add_argument("--out-dir", default=str(OUT_DIR),
                        help=f"output directory (default: {OUT_DIR.relative_to(ROOT)})")
    args = parser.parse_args()

    vivado = args.vivado or shutil.which("vivado")
    if vivado is None:
        print("vivado not on PATH; pass --vivado or source Vivado's settings script",
              file=sys.stderr)
        return 2
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = "arty_a7_tiny_top" + ("_vhdl" if args.hdl == "vhdl" else "")
    cmd = [
        vivado, "-mode", "batch",
        "-log", str(out_dir / f"{stem}_vivado.log"),
        "-journal", str(out_dir / f"{stem}_vivado.jou"),
        "-source", str(TCL),
        "-tclargs", args.hdl, out_dir.as_posix(),
    ]
    print("[build_tiny.py]", " ".join(cmd))
    result = subprocess.run(cmd, cwd=str(out_dir), check=False)
    if result.returncode != 0:
        print(f"[build_tiny.py] vivado exited with code {result.returncode}; "
              f"see {out_dir / (stem + '_vivado.log')}", file=sys.stderr)
        return result.returncode
    print(f"[build_tiny.py] bitstream: {out_dir / (stem + '.bit')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
