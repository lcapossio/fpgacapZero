#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the cocotb bench for fcapz_ela_deep, the ELA recording into memory.

    python sim/run_cocotb_ela_deep.py                  # 32-bit samples, no input pipe
    python sim/run_cocotb_ela_deep.py --config all     # every input pipeline depth
    python sim/run_cocotb_ela_deep.py --hdl vhdl       # the VHDL twin, on GHDL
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
BUILD_ROOT = ROOT / "build" / "cocotb_ela_deep"

VERILOG_SOURCES = [
    RTL / "reset_sync.v",
    RTL / "dpram.v",
    RTL / "trig_compare.v",
    RTL / "fcapz_ela.v",
    RTL / "fcapz_async_fifo.v",
    RTL / "fcapz_dcb.v",
    RTL / "fcapz_ela_deep.v",
]

# The trigger sample must be the ELA's for every probe path the ELA builds:
# INPUT_PIPE 0 (no compare register), 0 with EXT_TRIG_EN (one input stage),
# 1 and 2.
VHDL_SOURCES = [
    RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
    RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
    RTL / "vhdl" / "core" / "reset_sync.vhd",
    RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
    RTL / "vhdl" / "core" / "fcapz_ela.vhd",
    RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
    RTL / "vhdl" / "core" / "fcapz_dcb.vhd",
    RTL / "vhdl" / "core" / "fcapz_ela_deep.vhd",
]

CONFIGS = {
    "pipe0": {"SAMPLE_W": 32, "INPUT_PIPE": 0, "AXI_DATA_W": 128, "BURST_LEN": 16,
              "MAX_OUTSTANDING": 4, "FIFO_DEPTH": 64},
    "pipe0_ext": {"SAMPLE_W": 32, "INPUT_PIPE": 0, "EXT_TRIG_EN": 1, "AXI_DATA_W": 128,
                  "BURST_LEN": 16, "MAX_OUTSTANDING": 4, "FIFO_DEPTH": 64},
    "pipe1": {"SAMPLE_W": 16, "INPUT_PIPE": 1, "AXI_DATA_W": 32, "BURST_LEN": 8,
              "MAX_OUTSTANDING": 2, "FIFO_DEPTH": 32},
    "pipe2": {"SAMPLE_W": 16, "INPUT_PIPE": 2, "AXI_DATA_W": 128, "BURST_LEN": 16,
              "MAX_OUTSTANDING": 4, "FIFO_DEPTH": 64},
}
ELA_PARAMS = ("INPUT_PIPE", "EXT_TRIG_EN")

TESTCASES = (
    "identity",
    "trigger_sample_is_the_matched_one",
    "trigger_delay_marks_the_delayed_sample",
    "edge_trigger_marks_the_changed_sample",
    "first_eligible_clock_is_recorded",
    "wait_full_holds_the_trigger_until_the_ring_is_full",
    "a_refused_arm_never_arms_the_ela",
    "ela_ctrl_writes_are_dropped",
    "ela_writes_count_in_seq",
    "an_aborted_runs_ela_never_triggers_the_next_run",
    "back_to_back_runs_each_take_their_own_trigger",
    "an_old_ela_arm_cannot_trigger_while_the_new_run_arms",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", choices=(*CONFIGS, "all"), default="pipe0")
    parser.add_argument("--hdl", choices=("verilog", "vhdl"), default="verilog")
    parser.add_argument("--sim", default=None, help="default: icarus, or ghdl for --hdl vhdl")
    parser.add_argument("--runner", choices=("auto", "native", "wsl"), default="auto")
    parser.add_argument("--testcase", action="append", default=[])
    parser.add_argument("--waves", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--clean", action="store_true")
    return parser.parse_args()


def run_config(get_runner, name: str, args: argparse.Namespace) -> None:
    parameters = CONFIGS[name]
    testcases = tuple(args.testcase) if args.testcase else TESTCASES
    vhdl = args.hdl == "vhdl"
    build_dir = BUILD_ROOT / f"{args.hdl}_{args.sim}_{name}"
    results_xml = build_dir / "results.xml"
    runner = get_runner(args.sim)
    runner.build(
        sources=VHDL_SOURCES if vhdl else VERILOG_SOURCES,
        includes=[RTL],
        parameters=parameters,
        hdl_toplevel="fcapz_ela_deep",
        build_dir=build_dir,
        clean=args.clean,
        always=True,
        waves=args.waves,
        verbose=args.verbose,
        timescale=("1ns", "1ps"),
        build_args=["--std=08"] if vhdl else ["-Wall"],
    )
    runner.test(
        test_module="ela_deep_test",
        hdl_toplevel="fcapz_ela_deep",
        hdl_toplevel_lang=args.hdl,
        test_filter="|".join(rf".*\.{re.escape(case)}$" for case in testcases),
        build_dir=build_dir,
        test_dir=build_dir if vhdl else TB_COCOTB,
        test_args=["--std=08"] if vhdl else [],
        results_xml=results_xml,
        waves=args.waves,
        verbose=args.verbose,
        extra_env={
            "COCOTB_RESOLVE_X": "ZEROS",
            "DCB_PARAM_ALIGN_DEFAULT": "0",
            "DCB_PARAM_ALIGN_MAX": "0",
            **{(f"ELA_PARAM_{k}" if k in ELA_PARAMS else f"DCB_PARAM_{k}"): str(v)
               for k, v in parameters.items()},
        },
    )
    check_results(results_xml, testcases)
    print(f"cocotb deep ELA [{name}] OK: {build_dir.relative_to(ROOT)}")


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

    if args.sim is None:
        args.sim = "ghdl" if args.hdl == "vhdl" else "icarus"
    names = list(CONFIGS) if args.config == "all" else [args.config]
    for name in names:
        run_config(get_runner, name, args)


if __name__ == "__main__":
    main()
