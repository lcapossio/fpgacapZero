#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the cocotb bench for fcapz_dcb, the deep capture buffer.

    python sim/run_cocotb_dcb.py                 # default 32-bit samples, 128-bit AXI
    python sim/run_cocotb_dcb.py --config narrow # 8-bit samples, 32-bit AXI, short bursts
    python sim/run_cocotb_dcb.py --config all
    python sim/run_cocotb_dcb.py --hdl vhdl     # the VHDL twin, on GHDL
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
BUILD_ROOT = ROOT / "build" / "cocotb_dcb"

VERILOG_SOURCES = [
    RTL / "reset_sync.v",
    RTL / "fcapz_async_fifo.v",
    RTL / "fcapz_dcb.v",
]

VHDL_SOURCES = [
    RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
    RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
    RTL / "vhdl" / "core" / "reset_sync.vhd",
    RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
    RTL / "vhdl" / "core" / "fcapz_dcb.vhd",
]

CONFIGS = {
    # The intended first use: 32-bit probes, a 128-bit memory port.
    "default": {"SAMPLE_W": 32, "AXI_DATA_W": 128, "BURST_LEN": 16,
                "MAX_OUTSTANDING": 4, "FIFO_DEPTH": 64},
    # Many samples per beat, short bursts, one burst in flight.
    "narrow": {"SAMPLE_W": 8, "AXI_DATA_W": 32, "BURST_LEN": 4,
               "MAX_OUTSTANDING": 1, "FIFO_DEPTH": 16, "ALIGN_MAX": 4,
               "AXI_ADDR_W": 36},
    # One sample per beat.
    "full_beat": {"SAMPLE_W": 64, "AXI_DATA_W": 64, "BURST_LEN": 8,
                  "MAX_OUTSTANDING": 2, "FIFO_DEPTH": 32, "ALIGN_DEFAULT": 0,
                  "AXI_ADDR_W": 40},
}

TESTCASES = (
    "identity",
    "trigger_without_wrap",
    "trigger_after_wraps",
    "alignment_settings",
    "post_zero_and_first_sample_trigger",
    "backpressure_and_back_to_back_runs",
    "outstanding_limit",
    "slow_axi_clock",
    "overflow_ends_the_run",
    "write_errors_are_reported",
    "abort_and_force_trigger",
    "bad_settings_are_refused",
    "sample_reset_mid_run_keeps_the_bus_clean",
    "axi_reset_recovers",
    "jtag_reset_does_not_disturb_a_run",
    "commands_while_pending_are_dropped",
    "short_sample_reset_pulse",
    "sample_reset_during_end_handshake",
    "slave_waits_for_wvalid",
    "minimum_ring",
    "high_address_ring",
    "forced_trigger_is_the_sample_taken",
    "jtag_reset_during_a_command",
    "commands_around_a_reset_are_never_silent",
    "run_ends_at_the_sample_limit",
    "ready_means_the_old_run_is_gone",
    "rearm_before_results_arrive",
    "reset_never_erases_a_rejection",
    "arm_written_during_reset_is_refused",
    "reset_between_jtag_edges_clears_done",
    "settings_written_while_pending_are_kept",
    "axi_error_does_not_leak_into_the_next_run",
    "armed_out_marks_the_waiting_samples",
    "limit_on_the_last_sample_and_while_draining",
    "arm_across_a_reset_edge",
    "axi_error_gone_on_an_immediate_rearm",
    "fifo_reset_waits_for_capture_stop",
    "axi_reset_between_axi_edges",
    "seq_counts_every_event_and_never_resets",
    "wait_full_ignores_trigger_in_until_the_ring_is_full",
    "arm_if_launches_only_the_settings_read_back",
    "conditional_commands_reach_only_their_run",
    "reset_near_publish_never_shows_old_results_under_a_new_gen",
    "arm_if_never_shares_a_clock_with_another_seq_event",
    "no_run_gets_gen_zero",
    "a_refused_arm_never_shows_busy_or_done",
    "an_arm_in_flight_shows_no_earlier_flags",
    "cfg_err_is_the_last_arms",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", choices=(*CONFIGS, "all"), default="default")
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
        hdl_toplevel="fcapz_dcb",
        build_dir=build_dir,
        clean=args.clean,
        always=True,
        waves=args.waves,
        verbose=args.verbose,
        timescale=("1ns", "1ps"),
        build_args=["--std=08"] if vhdl else ["-Wall"],
    )
    runner.test(
        test_module="dcb_test",
        hdl_toplevel="fcapz_dcb",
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
            **{f"DCB_PARAM_{k}": str(v) for k, v in parameters.items()},
        },
    )
    check_results(results_xml, testcases)
    print(f"cocotb DCB [{name}] OK: {build_dir.relative_to(ROOT)}")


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
