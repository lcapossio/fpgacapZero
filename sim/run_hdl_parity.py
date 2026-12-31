#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that translated VHDL cores track the source-of-truth Verilog cores.

Verilog is the development source for the portable cores.  This lightweight CI
guard checks that public generics/parameters and register address constants
remain aligned.  Behavioral simulation parity is covered by the shared cocotb
regression, which runs the same Python tests against Verilog and VHDL.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
RTL_VHDL = RTL / "vhdl" / "core"


@dataclass(frozen=True)
class CoreParity:
    name: str
    verilog: Path
    vhdl: Path
    parameters: tuple[str, ...]
    constants: tuple[str, ...]


# Scalar parameters shared by the core-manager wrapper layers and shells
_DEBUG_MULTI_PARAMETERS = (
    "AXI_MON_EN",
    "AXI_ADDR_W",
    "AXI_DATA_W",
    "AXI_MON_DECODE_EN",
    "AXI_MON_USER1_DATA_EN",
    "NUM_ELAS", "EIO_EN", "SAMPLE_W", "DEPTH", "TRIG_STAGES", "STOR_QUAL",
    "INPUT_PIPE", "NUM_CHANNELS", "DECIM_EN", "EXT_TRIG_EN", "TIMESTAMP_W",
    "NUM_SEGMENTS", "PROBE_MUX_W", "STARTUP_ARM", "DEFAULT_TRIG_EXT",
    "REL_COMPARE", "DUAL_COMPARE", "USER1_DATA_EN", "EIO_IN_W", "EIO_OUT_W",
)

CORES = (
    CoreParity(
        name="fcapz_eio",
        verilog=RTL / "fcapz_eio.v",
        vhdl=RTL_VHDL / "fcapz_eio.vhd",
        parameters=("IN_W", "OUT_W"),
        constants=(
            "ADDR_VERSION",
            "ADDR_IN_W",
            "ADDR_OUT_W",
            "ADDR_IN_BASE",
            "ADDR_OUT_BASE",
        ),
    ),
    CoreParity(
        name="fcapz_ela",
        verilog=RTL / "fcapz_ela.v",
        vhdl=RTL_VHDL / "fcapz_ela.vhd",
        parameters=(
            "SAMPLE_W",
            "DEPTH",
            "TRIG_STAGES",
            "STOR_QUAL",
            "NUM_CHANNELS",
            "INPUT_PIPE",
            "DECIM_EN",
            "EXT_TRIG_EN",
            "TIMESTAMP_W",
            "NUM_SEGMENTS",
            "PROBE_MUX_W",
            "STARTUP_ARM",
            "DEFAULT_TRIG_EXT",
            "REL_COMPARE",
            "DUAL_COMPARE",
            "USER1_DATA_EN",
            "RLE_W",
            "SEAM_RD_PIPE",
            "SPLIT_DATA_PORT",
            "EXT_ARM_EN",
        ),
        constants=(
            "ADDR_VERSION",
            "ADDR_CTRL",
            "ADDR_STATUS",
            "ADDR_SAMPLE_W",
            "ADDR_DEPTH",
            "ADDR_PRETRIG",
            "ADDR_POSTTRIG",
            "ADDR_CAPTURE_LEN",
            "ADDR_TRIG_MODE",
            "ADDR_TRIG_VALUE",
            "ADDR_TRIG_MASK",
            "ADDR_BURST_PTR",
            "ADDR_SQ_MODE",
            "ADDR_SQ_VALUE",
            "ADDR_SQ_MASK",
            "ADDR_FEATURES",
            "ADDR_SEQ_BASE",
            "SEQ_STRIDE",
            "ADDR_CHAN_SEL",
            "ADDR_NUM_CHAN",
            "ADDR_PROBE_SEL",
            "ADDR_DECIM",
            "ADDR_TRIG_EXT",
            "ADDR_NUM_SEGMENTS",
            "ADDR_SEG_STATUS",
            "ADDR_SEG_SEL",
            "ADDR_TIMESTAMP_W",
            "ADDR_SEG_START",
            "ADDR_PROBE_MUX_W",
            "ADDR_TRIG_DELAY",
            "ADDR_STARTUP_ARM",
            "ADDR_TRIG_HOLDOFF",
            "ADDR_COMPARE_CAPS",
            "ADDR_BUILD_ID",
            "ADDR_RLE_CTRL",
            "ADDR_RLE_W",
            "ADDR_DATA_BASE",
        ),
    ),
    CoreParity(
        name="fcapz_ela_tiny",
        verilog=RTL / "fcapz_ela_tiny.v",
        vhdl=RTL_VHDL / "fcapz_ela_tiny.vhd",
        parameters=("SAMPLE_W", "DEPTH", "STARTUP_ARM"),
        constants=(
            "ADDR_VERSION",
            "ADDR_CTRL",
            "ADDR_STATUS",
            "ADDR_SAMPLE_W",
            "ADDR_DEPTH",
            "ADDR_PRETRIG",
            "ADDR_POSTTRIG",
            "ADDR_CAPTURE_LEN",
            "ADDR_TRIG_MODE",
            "ADDR_TRIG_VALUE",
            "ADDR_TRIG_MASK",
            "ADDR_BURST_PTR",
            "ADDR_FEATURES",
            "ADDR_NUM_CHAN",
            "ADDR_NUM_SEGMENTS",
            "ADDR_SEG_STATUS",
            "ADDR_SEG_START",
            "ADDR_STARTUP_ARM",
            "ADDR_COMPARE_CAPS",
            "ADDR_DATA_BASE",
        ),
    ),
    CoreParity(
        name="fcapz_axi_mon",
        verilog=RTL / "fcapz_axi_mon.v",
        vhdl=RTL_VHDL / "fcapz_axi_mon.vhd",
        parameters=(
            "ADDR_W",
            "DATA_W",
            "DEPTH",
            "TRIG_STAGES",
            "STOR_QUAL",
            "NUM_SEGMENTS",
            "TIMESTAMP_W",
            "INPUT_PIPE",
            "DECIM_EN",
            "EXT_TRIG_EN",
            "STARTUP_ARM",
            "REL_COMPARE",
            "DUAL_COMPARE",
            "USER1_DATA_EN",
            "WIDE_TRIG",
            "DECODE_EN",
            "READBACK_RAM",
        ),
        constants=(
            "ADDR_AXI_MON_ID",
            "ADDR_AXI_GEOM",
            "PROTO_CODE",
            "GEOM_ID_W",
            "GEOM_CHANNELS",
        ),
    ),
    CoreParity(
        name="fcapz_dcb",
        verilog=RTL / "fcapz_dcb.v",
        vhdl=RTL_VHDL / "fcapz_dcb.vhd",
        parameters=(
            "SAMPLE_W", "AXI_DATA_W", "AXI_ADDR_W", "AXI_ID_W", "BURST_LEN",
            "MAX_OUTSTANDING", "FIFO_DEPTH", "ALIGN_MAX", "ALIGN_DEFAULT",
            "ASYNC_FIFO_IMPL",
        ),
        constants=tuple(f"ADDR_{reg}" for reg in (
            "VERSION", "CTRL", "STATUS", "SAMPLE_W", "GEOMETRY", "FIFO_DEPTH",
            "BASE_LO", "BASE_HI", "SIZE_LO", "SIZE_HI", "POSTTRIG", "ALIGN",
            "TRIG_CFG", "AXI_ADDR_W", "TRIG_IDX_LO", "TRIG_IDX_HI", "END_IDX_LO",
            "END_IDX_HI", "BERR_COUNT", "BERR_FIRST", "RUN_COUNT", "FEATURES",
            "RUN_GEN", "RUN_BASE_LO", "RUN_BASE_HI", "RUN_SIZE_LO", "RUN_SIZE_HI",
            "RUN_POST", "RUN_CFG", "SEQ", "OWNER", "RUN_OWNER", "ARM_IF",
            "ABORT_IF", "TRIGGER_IF",
        )),
    ),
    CoreParity(
        name="fcapz_ela_deep",
        verilog=RTL / "fcapz_ela_deep.v",
        vhdl=RTL_VHDL / "fcapz_ela_deep.vhd",
        parameters=(
            "SAMPLE_W", "TRIG_STAGES", "INPUT_PIPE", "EXT_TRIG_EN", "DEFAULT_TRIG_EXT",
            "REL_COMPARE", "DUAL_COMPARE", "WIDE_TRIG", "AXI_DATA_W", "AXI_ADDR_W",
            "AXI_ID_W", "BURST_LEN", "MAX_OUTSTANDING", "FIFO_DEPTH", "ASYNC_FIFO_IMPL",
        ),
        constants=("ELA_DEPTH",),
    ),
    CoreParity(
        name="fcapz_debug_multi_core",
        verilog=RTL / "fcapz_debug_multi_core.v",
        vhdl=RTL_VHDL / "fcapz_debug_multi_core.vhd",
        parameters=(*_DEBUG_MULTI_PARAMETERS, "BURST_EN"),
        constants=(),
    ),
    CoreParity(
        name="fcapz_debug_multi",
        verilog=RTL / "fcapz_debug_multi.v",
        vhdl=RTL_VHDL / "fcapz_debug_multi.vhd",
        parameters=(*_DEBUG_MULTI_PARAMETERS, "BURST_W"),
        constants=(),
    ),
    *(
        CoreParity(
            name=f"fcapz_debug_multi_{vendor}",
            verilog=RTL / f"fcapz_debug_multi_{vendor}.v",
            vhdl=RTL / "vhdl" / f"fcapz_debug_multi_{vendor}.vhd",
            parameters=(*_DEBUG_MULTI_PARAMETERS, *extra),
            constants=(),
        )
        for vendor, extra in (
            ("xilinx7", ("BURST_W", "CTRL_CHAIN")),
            ("xilinxus", ("BURST_W", "CTRL_CHAIN")),
            ("intel", ("BURST_W", "CTRL_CHAIN")),
            ("ecp5", ("BURST_W", "CTRL_CHAIN")),
            # IR_USER1/IR_USER2 are 8-bit vectors the integer parser skips.
            ("polarfire", ("BURST_W",)),
            ("efinix", ("BURST_W",)),
            # Register-only: no burst width.
            ("gowin", ("CTRL_CHAIN",)),
        )
    ),
)


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//.*", "", text)
    return re.sub(r"--.*", "", text)


def parse_int_literal(value: str) -> int:
    value = value.strip()
    value = re.sub(r"\s+", "", value)
    value = value.strip("()")
    verilog_hex = re.fullmatch(r"(?:\d+)?'[hH]([0-9a-fA-F_]+)", value)
    if verilog_hex:
        return int(verilog_hex.group(1).replace("_", ""), 16)
    verilog_dec = re.fullmatch(r"(?:\d+)?'[dD]([0-9_]+)", value)
    if verilog_dec:
        return int(verilog_dec.group(1).replace("_", ""), 10)
    verilog_bin = re.fullmatch(r"(?:\d+)?'[bB]([01_]+)", value)
    if verilog_bin:
        return int(verilog_bin.group(1).replace("_", ""), 2)
    vhdl_hex = re.fullmatch(r"16#([0-9a-fA-F_]+)#", value)
    if vhdl_hex:
        return int(vhdl_hex.group(1).replace("_", ""), 16)
    decimal = re.fullmatch(r"\d+", value)
    if decimal:
        return int(value)
    raise ValueError(f"unsupported integer literal: {value!r}")


def parse_verilog_parameters(text: str) -> dict[str, int]:
    body = strip_comments(text)
    found: dict[str, int] = {}
    for match in re.finditer(r"\bparameter\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^,\n)]+)", body):
        try:
            found[match.group(1)] = parse_int_literal(match.group(2))
        except ValueError:
            # Non-integer parameters (e.g. a string PROTO) have no numeric
            # parity to check; skip them like parse_verilog_constants does.
            pass
    return found


def parse_vhdl_generics(text: str) -> dict[str, int]:
    body = strip_comments(text)
    generic_block = re.search(r"\bgeneric\s*\((.*?)\)\s*;\s*port\s*\(", body, flags=re.I | re.S)
    if generic_block is None:
        return {}
    body = generic_block.group(1)
    found: dict[str, int] = {}
    for match in re.finditer(
        r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?:positive|natural|integer)\s*:=\s*([^;,\n)]+)",
        body,
        flags=re.I,
    ):
        try:
            found[match.group(1)] = parse_int_literal(match.group(2))
        except ValueError:
            # Defaults derived from other generics (NUM_EIOS := EIO_EN)
            # have no literal to compare.
            pass
    return found


def parse_verilog_constants(text: str) -> dict[str, int]:
    body = strip_comments(text)
    found: dict[str, int] = {}
    pattern = r"\blocalparam(?:\s+\[[^\]]+\])?\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;]+);"
    for match in re.finditer(pattern, body):
        try:
            found[match.group(1)] = parse_int_literal(match.group(2))
        except ValueError:
            pass
    return found


def parse_vhdl_constants(text: str) -> dict[str, int]:
    body = strip_comments(text)
    found: dict[str, int] = {}
    for match in re.finditer(
        r"\bconstant\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?:natural|positive|integer)\s*:=\s*([^;]+);",
        body,
        flags=re.I,
    ):
        try:
            found[match.group(1)] = parse_int_literal(match.group(2))
        except ValueError:
            pass
    return found


def compare_named_values(
    label: str,
    names: tuple[str, ...],
    left: dict[str, int],
    right: dict[str, int],
) -> list[str]:
    errors: list[str] = []
    for name in names:
        if name not in left:
            errors.append(f"{label}: missing Verilog {name}")
            continue
        if name not in right:
            errors.append(f"{label}: missing VHDL {name}")
            continue
        if left[name] != right[name]:
            errors.append(f"{label}: {name} mismatch, Verilog={left[name]} VHDL={right[name]}")
    return errors


def check_static_parity() -> bool:
    errors: list[str] = []
    for core in CORES:
        verilog_text = core.verilog.read_text(encoding="utf-8")
        vhdl_text = core.vhdl.read_text(encoding="utf-8")
        errors.extend(
            compare_named_values(
                f"{core.name} parameter",
                core.parameters,
                parse_verilog_parameters(verilog_text),
                parse_vhdl_generics(vhdl_text),
            )
        )
        errors.extend(
            compare_named_values(
                f"{core.name} register",
                core.constants,
                parse_verilog_constants(verilog_text),
                parse_vhdl_constants(vhdl_text),
            )
        )

    if errors:
        print("[hdl-parity] static parity failed:")
        for error in errors:
            print(f"  - {error}")
        return False
    print(f"[hdl-parity] static parity passed for {len(CORES)} translated core(s).")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="accepted for compatibility; this runner is now static-only",
    )
    parser.add_argument(
        "--sim-only",
        action="store_true",
        help="legacy option; use sim/run_cocotb.py --hdl both for simulations",
    )
    args = parser.parse_args()

    if args.sim_only:
        parser.error(
            "legacy VHDL testbenches were retired; "
            "run cocotb instead: python sim/run_cocotb.py --hdl both --clean"
        )

    if not check_static_parity():
        sys.exit(1)
    print("[hdl-parity] Verilog/VHDL static parity checks passed.")


if __name__ == "__main__":
    main()
