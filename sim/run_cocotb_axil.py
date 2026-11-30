#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the shared cocotb bench for fcapz_ela_axil (ELA behind AXI4-Lite).

Runs the identical AXI-driven stimulus against the Verilog and VHDL wrappers --
the project's behavioral-parity gate for the AXI4-Lite front end. Usage:

    python sim/run_cocotb_axil.py --hdl verilog
    python sim/run_cocotb_axil.py --hdl vhdl
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from _runner_utils import check_results, relaunch_in_wsl, running_in_wsl

ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
TB_COCOTB = ROOT / "tb" / "cocotb"
BUILD_ROOT = ROOT / "build" / "cocotb_axil"

VERILOG_SOURCES = [
    RTL / "reset_sync.v",
    RTL / "dpram.v",
    RTL / "trig_compare.v",
    RTL / "fcapz_ela.v",
    RTL / "fcapz_axil_regbus.v",
    RTL / "fcapz_ela_axil.v",
]

# Same hierarchy in native VHDL (packages -> dpram -> core -> reset_sync ->
# regbus -> wrapper). Running the identical cocotb bench against both is the
# behavioral-parity gate for the AXI-Lite wrapper.
VHDL_SOURCES = [
    RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
    RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
    RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
    RTL / "vhdl" / "core" / "fcapz_ela.vhd",
    RTL / "vhdl" / "core" / "reset_sync.vhd",
    RTL / "vhdl" / "core" / "fcapz_axil_regbus.vhd",
    RTL / "vhdl" / "fcapz_ela_axil.vhd",
]

# Small, deterministic config with decimation + external trigger enabled so the
# fast-seam config/arm CDC and the qualifier path are exercised.
BASE_PARAMETERS = {
    "SAMPLE_W": 8,
    "DEPTH": 16,
    "DECIM_EN": 1,
    "EXT_TRIG_EN": 1,
}

TESTCASES = (
    "identity_registers",
    "register_roundtrip",
    "irq_idle_low",
    "arm_reaches_capture",
    "value_capture_sets_irq",
    "sample_readback_over_axi",
    "coherent_reset_no_phantom",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdl", choices=("verilog", "vhdl"), default="verilog")
    parser.add_argument("--sim", default=None)
    parser.add_argument("--runner", choices=("auto", "native", "wsl"), default="auto")
    parser.add_argument("--testcase", action="append", default=[])
    parser.add_argument("--waves", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--clean", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if os.name == "nt" and not running_in_wsl() and args.runner in ("auto", "wsl"):
        raise SystemExit(relaunch_in_wsl(ROOT, sys.argv))

    try:
        from cocotb_tools.runner import get_runner  # cocotb >= 2.0
    except ModuleNotFoundError:
        try:
            from cocotb.runner import get_runner  # cocotb 1.x
        except ModuleNotFoundError as exc:
            raise SystemExit("cocotb is not installed in this Python environment") from exc

    if str(TB_COCOTB) not in sys.path:
        sys.path.insert(0, str(TB_COCOTB))

    sim = args.sim or ("icarus" if args.hdl == "verilog" else "ghdl")
    sources = VERILOG_SOURCES if args.hdl == "verilog" else VHDL_SOURCES
    testcases = tuple(args.testcase) if args.testcase else TESTCASES
    build_dir = BUILD_ROOT / f"{args.hdl}_{sim}"
    results_xml = build_dir / "results.xml"

    runner = get_runner(sim)
    runner.build(
        sources=sources,
        includes=[RTL],
        parameters=BASE_PARAMETERS,
        hdl_toplevel="fcapz_ela_axil",
        build_dir=build_dir,
        clean=args.clean,
        always=True,
        waves=args.waves,
        verbose=args.verbose,
        timescale=("1ns", "1ps"),
        build_args=["-Wall"] if args.hdl == "verilog" else ["--std=08"],
    )
    runner.test(
        test_module="axil_wrapper_test",
        hdl_toplevel="fcapz_ela_axil",
        hdl_toplevel_lang=args.hdl,
        test_filter="|".join(rf".*\.{re.escape(case)}$" for case in testcases),
        build_dir=build_dir,
        test_dir=build_dir if args.hdl == "vhdl" else TB_COCOTB,
        results_xml=results_xml,
        test_args=["--std=08"] if args.hdl == "vhdl" else [],
        waves=args.waves,
        verbose=args.verbose,
        extra_env={
            "COCOTB_RESOLVE_X": "ZEROS",
            **{f"ELA_PARAM_{name}": str(value) for name, value in BASE_PARAMETERS.items()},
        },
    )
    check_results(results_xml)
    print(f"cocotb AXI-Lite wrapper [{args.hdl}] OK: {build_dir.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
