#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Simulate the KV260 DDR-recorder bring-up datapath with cocotb.

    python sim/run_cocotb_ddr_rec_demo.py

A real fcapz_ela drives fcapz_ddr_rec, which writes through
fcapz_axi_interconnect into the example's block-RAM slave
(examples/kv260_ddr_rec); the ring is read back through the interconnect.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from _runner_utils import check_results, relaunch_in_wsl, running_in_wsl

ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
EXAMPLE = ROOT / "examples" / "kv260_ddr_rec"
TB_COCOTB = ROOT / "tb" / "cocotb"
BUILD_DIR = ROOT / "build" / "cocotb_ddr_rec_demo"

VERILOG_SOURCES = [
    RTL / "reset_sync.v",
    RTL / "dpram.v",
    RTL / "trig_compare.v",
    RTL / "fcapz_ela.v",
    RTL / "fcapz_async_fifo.v",
    RTL / "fcapz_ddr_rec.v",
    RTL / "fcapz_axi_interconnect.v",
    EXAMPLE / "axi4_bram.v",
    EXAMPLE / "ddr_rec_demo_core.v",
    EXAMPLE / "ddr_rec_demo_sim.v",
]
TESTCASES = ("ela_trigger_lands_on_its_sample",)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sim", default="icarus")
    parser.add_argument("--runner", choices=("auto", "native", "wsl"), default="auto")
    parser.add_argument("--waves", action="store_true")
    args = parser.parse_args()
    if os.name == "nt" and not running_in_wsl() and args.runner in ("auto", "wsl"):
        raise SystemExit(relaunch_in_wsl(ROOT, sys.argv))

    from cocotb_tools.runner import get_runner

    if str(TB_COCOTB) not in sys.path:
        sys.path.insert(0, str(TB_COCOTB))
    results_xml = BUILD_DIR / "results.xml"
    runner = get_runner(args.sim)
    runner.build(
        sources=VERILOG_SOURCES,
        includes=[RTL],
        hdl_toplevel="ddr_rec_demo_sim",
        build_dir=BUILD_DIR,
        always=True,
        waves=args.waves,
        timescale=("1ns", "1ps"),
    )
    runner.test(
        test_module="ddr_rec_demo_test",
        hdl_toplevel="ddr_rec_demo_sim",
        hdl_toplevel_lang="verilog",
        build_dir=BUILD_DIR,
        test_dir=TB_COCOTB,
        results_xml=results_xml,
        waves=args.waves,
        extra_env={"COCOTB_RESOLVE_X": "ZEROS"},
    )
    check_results(results_xml, TESTCASES)
    print(f"cocotb DDR recorder demo OK: {BUILD_DIR.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
