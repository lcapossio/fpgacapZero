#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the shared cocotb benches for fcapz_ela_axi and fcapz_eio_axil.

Runs the identical AXI-driven stimulus against the Verilog and VHDL wrappers --
the project's behavioral-parity gate for the AXI4-Lite front end. Usage:

    python sim/run_cocotb_axil.py --hdl verilog
    python sim/run_cocotb_axil.py --hdl vhdl
    python sim/run_cocotb_axil.py --hdl vhdl --core eio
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
    RTL / "fcapz_seam_lock.v",
    RTL / "fcapz_ela_axi.v",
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
    # must analyze before the wrapper that instantiates it
    RTL / "vhdl" / "core" / "fcapz_seam_lock.vhd",
    RTL / "vhdl" / "fcapz_ela_axi.vhd",
]

EIO_VERILOG_SOURCES = [
    RTL / "reset_sync.v",
    RTL / "fcapz_eio.v",
    RTL / "fcapz_axil_regbus.v",
    RTL / "fcapz_eio_axil.v",
]

EIO_VHDL_SOURCES = [
    RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
    RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
    RTL / "vhdl" / "core" / "fcapz_eio.vhd",
    RTL / "vhdl" / "core" / "reset_sync.vhd",
    RTL / "vhdl" / "core" / "fcapz_axil_regbus.vhd",
    RTL / "vhdl" / "fcapz_eio_axil.vhd",
]

# Not multiples of 32, so the padding of the last word is checked too.
EIO_PARAMETERS = {"IN_W": 65, "OUT_W": 33}

EIO_TESTCASES = (
    "eio_identity",
    "eio_outputs_reach_the_probes",
    "eio_partial_and_unaligned_accesses_are_refused",
    "eio_inputs_read_singly_and_as_a_burst",
    "eio_reset_clears_the_outputs",
)

# Small, deterministic config with decimation + external trigger enabled so the
# fast-seam config/arm CDC and the qualifier path are exercised.
BASE_PARAMETERS = {
    "SAMPLE_W": 8,
    "DEPTH": 16,
    "DECIM_EN": 1,
    "EXT_TRIG_EN": 1,
}

# Dual-master contention. Only meaningful with LOCK_EN=1, so they run in a
# separate --lock pass and the default parity gate keeps the shipped LOCK_EN=0
# configuration.
LOCK_TESTCASES = (
    "lock_caps_present",
    "capabilities_and_capture_generation",
    "lock_write_does_not_disturb_config",
    "lock_ownership_rules",
    "contending_clients_serialize",
    "unlocked_clients_corrupt_each_other",
)

TESTCASES = (
    "first_transactions_after_reset",
    "identity_registers",
    "register_roundtrip",
    "capabilities_and_capture_generation",
    "writes_during_a_control_read",
    "irq_idle_low",
    "arm_reaches_capture",
    "value_capture_sets_irq",
    "sample_readback_over_axi",
    "coherent_reset_no_phantom",
    "sample_reset_never_corrupts_a_read",
)

# The core without the optional blocks that register the trigger, so a reset
# reaches the capture RAM's write port without a pipeline stage in between.
MINIMAL_PARAMETERS = {"DECIM_EN": 0, "EXT_TRIG_EN": 0}
MINIMAL_TESTCASES = (
    "value_capture_sets_irq",
    "sample_readback_over_axi",
    "coherent_reset_no_phantom",
    "sample_reset_never_corrupts_a_read",
)

# A control port that reaches only the registers, and no sample window.
NARROW_PARAMETERS = {"AXI_ADDR_W": 12, "USER1_DATA_EN": 0}
NARROW_TESTCASES = (
    "identity_registers",
    "register_roundtrip",
    "capabilities_and_capture_generation",
    "value_capture_sets_irq",
    "sample_port_refuses_without_data_window",
)

# A core that arms on its own after a reset, sampling much faster than axi_clk.
STARTUP_PARAMETERS = {"STARTUP_ARM": 1}
STARTUP_TESTCASES = ("sample_reset_again_during_its_release",)

WIDE_TESTCASES = (
    "upper_address_bits_are_ignored",
    "sample_readback_during_control",
    "sample_port_rejects_invalid_bursts",
    "sample_reset_drains_stalled_burst",
    "sample_reset_pulse_during_stalled_burst",
    "sample_reset_preserves_control_handshakes",
    "sample_reset_moves_axi_only_on_clock_edges",
    "sample_reset_during_traffic",
    "unaligned_control_access",
    "control_word_writes_and_lock",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdl", choices=("verilog", "vhdl"), default="verilog")
    parser.add_argument("--core", choices=("ela", "eio"), default="ela")
    parser.add_argument("--sim", default=None)
    parser.add_argument("--runner", choices=("auto", "native", "wsl"), default="auto")
    parser.add_argument("--testcase", action="append", default=[])
    parser.add_argument("--waves", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--lock",
        action="store_true",
        help="build with LOCK_EN=1 and run the lock contention tests instead",
    )
    parser.add_argument("--clean", action="store_true")
    parser.add_argument("--wide", action="store_true",
                        help="test wide samples, timestamps, and concurrent control access")
    parser.add_argument("--minimal", action="store_true",
                        help="test the core without its optional blocks")
    parser.add_argument("--narrow", action="store_true",
                        help="test a 12-bit control port on a core without a sample window")
    parser.add_argument("--startup", action="store_true",
                        help="test repeated resets on a core that arms after reset")
    args = parser.parse_args()
    if args.core == "eio" and (args.lock or args.wide or args.minimal or args.narrow
                               or args.startup):
        parser.error("--lock, --wide, --minimal, --narrow and --startup apply to the ELA only")
    if args.narrow and (args.lock or args.wide):
        parser.error("--narrow has no address for the lock")
    if args.startup and (args.lock or args.wide or args.minimal or args.narrow):
        parser.error("--startup runs on its own build")
    return args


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
    default_cases = LOCK_TESTCASES if args.lock else TESTCASES
    if args.wide:
        default_cases = WIDE_TESTCASES
    if args.minimal:
        default_cases = MINIMAL_TESTCASES
    if args.narrow:
        default_cases = NARROW_TESTCASES
    if args.startup:
        default_cases = STARTUP_TESTCASES
    top, module, prefix = "fcapz_ela_axi", "axil_wrapper_test", "ELA"
    if args.core == "eio":
        top, module, prefix = "fcapz_eio_axil", "axil_eio_test", "EIO"
        sources = EIO_VERILOG_SOURCES if args.hdl == "verilog" else EIO_VHDL_SOURCES
        default_cases = EIO_TESTCASES
    testcases = tuple(args.testcase) if args.testcase else default_cases
    suffix = "_eio" if args.core == "eio" else ""
    suffix += ("_wide" if args.wide else "") + ("_lock" if args.lock else "")
    suffix += ("_minimal" if args.minimal else "") + ("_narrow" if args.narrow else "")
    suffix += "_startup" if args.startup else ""
    build_dir = BUILD_ROOT / f"{args.hdl}_{sim}{suffix}"
    results_xml = build_dir / "results.xml"

    parameters = dict(EIO_PARAMETERS if args.core == "eio" else BASE_PARAMETERS)
    if args.lock:
        parameters["LOCK_EN"] = 1
    if args.wide:
        parameters.update(SAMPLE_W=40, TIMESTAMP_W=32, LOCK_EN=1, AXI_ADDR_W=32)
    if args.minimal:
        parameters.update(MINIMAL_PARAMETERS)
    if args.narrow:
        parameters.update(NARROW_PARAMETERS)
    if args.startup:
        parameters.update(STARTUP_PARAMETERS)

    runner = get_runner(sim)
    runner.build(
        sources=sources,
        includes=[RTL],
        parameters=parameters,
        hdl_toplevel=top,
        build_dir=build_dir,
        clean=args.clean,
        always=True,
        waves=args.waves,
        verbose=args.verbose,
        timescale=("1ns", "1ps"),
        build_args=["-Wall"] if args.hdl == "verilog" else ["--std=08"],
    )
    runner.test(
        test_module=module,
        hdl_toplevel=top,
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
            **{f"{prefix}_PARAM_{name}": str(value) for name, value in parameters.items()},
        },
    )
    check_results(results_xml, testcases)
    mode = "wide samples" if args.wide else "LOCK_EN=1 contention" if args.lock else "parity"
    mode += ", no optional blocks" if args.minimal else ""
    mode += ", 12-bit control port, no sample window" if args.narrow else ""
    mode += ", armed after reset" if args.startup else ""
    print(f"cocotb AXI {prefix} [{args.hdl}, {mode}] OK: "
          f"{build_dir.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
