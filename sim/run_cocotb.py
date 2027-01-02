#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run cocotb replacements for the RTL simulation testbenches."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from _runner_utils import check_results, relaunch_in_wsl, running_in_wsl

ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
SIM = ROOT / "sim"
TB = ROOT / "tb"
TB_COCOTB = ROOT / "tb" / "cocotb"
BUILD_ROOT = ROOT / "build" / "cocotb"


@dataclass(frozen=True)
class Target:
    name: str
    top: str
    sources: tuple[Path, ...]
    testcase: str
    parameters: dict[str, int] = field(default_factory=dict)
    vhdl_sources: tuple[Path, ...] = ()
    vhdl_top: str | None = None
    vhdl_parameters: dict[str, int] | None = None
    test_module: str = "core_test"


ELA_TARGET = "ela"

_TRIG_COMPARE_SRC = (RTL / "trig_compare.v",)
_VHDL_PKG = (RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",)
_VHDL_UTIL_PKG = (RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",)
_VHDL_CORE_PKGS = (*_VHDL_PKG, *_VHDL_UTIL_PKG)
_VHDL_ELA_SRC = (
    RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
    RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
    RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
    RTL / "vhdl" / "core" / "fcapz_ela.vhd",
)

_DEBUG_MULTI_TAP_SRC = {
    "xilinx7": ((SIM / "bscane2_stub.v", RTL / "jtag_tap" / "jtag_tap_xilinx7.v"),
                (SIM / "bscane2_stub.vhd", RTL / "vhdl" / "jtag_tap" / "jtag_tap_xilinx7.vhd")),
    "xilinxus": ((SIM / "bscane2_stub.v", RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
                  RTL / "jtag_tap" / "jtag_tap_xilinxus.v"),
                 (SIM / "bscane2_stub.vhd", RTL / "vhdl" / "jtag_tap" / "jtag_tap_xilinx7.vhd",
                  RTL / "vhdl" / "jtag_tap" / "jtag_tap_xilinxus.vhd")),
    "intel": ((SIM / "sld_virtual_jtag_stub.v", RTL / "jtag_tap" / "jtag_tap_intel.v"),
              (SIM / "sld_virtual_jtag_stub.vhd",
               RTL / "vhdl" / "jtag_tap" / "jtag_tap_intel.vhd")),
    "ecp5": ((SIM / "jtagg_stub.v", RTL / "jtag_tap" / "jtag_tap_ecp5.v"),
             (SIM / "jtagg_stub.vhd", RTL / "vhdl" / "jtag_tap" / "jtag_tap_ecp5.vhd")),
    "polarfire": ((SIM / "ujtag_stub.v", RTL / "jtag_tap" / "jtag_tap_polarfire.v"),
                  (SIM / "ujtag_stub.vhd", RTL / "vhdl" / "jtag_tap" / "jtag_tap_polarfire.vhd")),
    "efinix": ((RTL / "jtag_tap" / "jtag_tap_efinix.v",),
               (RTL / "vhdl" / "jtag_tap" / "jtag_tap_efinix.vhd",)),
}

# Shell parameters per vendor: a nondefault chain (tb/cocotb/core_test.py
# drives the matching select).  ECP5 has two chains; PolarFire selects by
# IR opcode; Efinix's chain is whichever User TAP block is wired.
_DEBUG_MULTI_PARAMS = {
    "xilinx7": {"CTRL_CHAIN": 3},
    "xilinxus": {"CTRL_CHAIN": 3},
    "intel": {"CTRL_CHAIN": 3},
    "ecp5": {"CTRL_CHAIN": 2},
    "polarfire": {"IR_USER1": 0x24},
    "efinix": {},
}
# GHDL cannot override vector generics, so the VHDL PolarFire shell keeps
# its default IR_USER1 (0x20).
_DEBUG_MULTI_VHDL_PARAMS = {"polarfire": {}}
# Vendors whose TAP has a Test-Logic-Reset output (TLR_RESET_EN offered).
_DEBUG_MULTI_TLR = ("xilinx7", "xilinxus", "intel")
# Vendors whose shell has a hub_por port (flows that drop initial values).
_DEBUG_MULTI_HUB_POR = ("polarfire",)


def _debug_multi_target(vendor: str, *, tlr_reset: bool = False, powerup: str = "") -> Target:
    """One fcapz_debug_multi_<vendor> shell driven at its TAP primitive's pins.

    With *tlr_reset* the shell is built with TLR_RESET_EN and runs only the
    test that depends on it.  A *powerup* suffix ("_powerup", or
    "_powerup_tlrhigh" for a TAP in Test-Logic-Reset from time 0) runs only
    the power-up count test, alone on a fresh simulation.
    """
    tap_v, tap_vhdl = _DEBUG_MULTI_TAP_SRC[vendor]
    tests = ("fcapz_debug_multi_tlr_powerup",) if powerup else (
        ("fcapz_debug_multi_tlr",) if tlr_reset else (
            ("fcapz_debug_multi_wrapper", "fcapz_debug_multi_resets")
            + (("fcapz_debug_multi_tlr",) if vendor in _DEBUG_MULTI_TLR else ())
            + (("fcapz_debug_multi_hub_por",) if vendor in _DEBUG_MULTI_HUB_POR else ())))
    params = {**_DEBUG_MULTI_PARAMS[vendor], **({"TLR_RESET_EN": 1} if tlr_reset else {})}
    vhdl = () if tap_vhdl is None else (
        *_VHDL_CORE_PKGS,
        *tap_vhdl,
        RTL / "vhdl" / "core" / "reset_sync.vhd",
        RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
        RTL / "vhdl" / "core" / "trig_compare.vhd",
        RTL / "vhdl" / "core" / "fcapz_ela.vhd",
        RTL / "vhdl" / "core" / "fcapz_eio.vhd",
        RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd",
        RTL / "vhdl" / "core" / "fcapz_core_manager.vhd",
        RTL / "vhdl" / "core" / "fcapz_axi_mon.vhd",
        RTL / "vhdl" / "core" / "fcapz_debug_multi_core.vhd",
        RTL / "vhdl" / "core" / "fcapz_hub_reset.vhd",
        RTL / "vhdl" / "core" / "fcapz_debug_multi.vhd",
        RTL / "vhdl" / f"fcapz_debug_multi_{vendor}.vhd")
    return Target(
        f"fcapz_debug_multi_{vendor}" + ("_tlr" if tlr_reset else "") + powerup,
        f"fcapz_debug_multi_{vendor}",
        (*tap_v,
         RTL / "reset_sync.v",
         RTL / "dpram.v",
         RTL / "trig_compare.v",
         RTL / "fcapz_ela.v",
         RTL / "fcapz_eio.v",
         RTL / "jtag_pipe_iface.v",
         RTL / "fcapz_core_manager.v",
         RTL / "fcapz_axi_mon.v",
         RTL / "fcapz_debug_multi_core.v",
         RTL / "fcapz_hub_reset.v",
         RTL / "fcapz_debug_multi.v",
         RTL / f"fcapz_debug_multi_{vendor}.v"),
        tests,
        # Default slot shape (tb/cocotb/core_test.py's _DEBUG_MULTI_* constants)
        # with a nondefault chain. GHDL's top-level overrides do not
        # re-evaluate dependent generic defaults (ELA_DEPTHS from DEPTH, ...)
        # and cannot set vector generics, so only the chain selection and
        # TLR_RESET_EN, which nothing depends on, are overridden.
        params,
        vhdl,
        vhdl_parameters=_DEBUG_MULTI_VHDL_PARAMS.get(vendor),
    )


# fcapz_axi_mon_<vendor> on the chain or IR the debug-multi benches drive.
_AXI_MON_SHAPE = {"DEPTH": 64, "TRIG_STAGES": 1}
_AXI_MON_PARAMS = {
    **_DEBUG_MULTI_PARAMS,
    "gowin": {"CTRL_CHAIN": 2},
}
_AXI_MON_TAP_SRC = {
    **_DEBUG_MULTI_TAP_SRC,
    "gowin": ((SIM / "gw_jtag_stub.v", RTL / "jtag_tap" / "jtag_tap_gowin.v",
               RTL / "dff_sync.v", RTL / "dff_reg_sync.v"),
              (RTL / "vhdl" / "gowin" / "gw_jtag.vhd",
               RTL / "vhdl" / "core" / "dff_sync.vhd",
               RTL / "vhdl" / "core" / "dff_reg_sync.vhd",
               RTL / "vhdl" / "jtag_tap" / "jtag_tap_gowin.vhd")),
}


def _axi_mon_target(vendor: str) -> Target:
    """One fcapz_axi_mon_<vendor> wrapper driven at its TAP primitive's pins.

    Gowin is register-only (jtag_reg_iface_gowin); the others share the
    single-chain register/burst pipe.
    """
    tap_v, tap_vhdl = _AXI_MON_TAP_SRC[vendor]
    iface = "jtag_reg_iface_gowin" if vendor == "gowin" else "jtag_pipe_iface"
    return Target(
        f"fcapz_axi_mon_{vendor}",
        f"fcapz_axi_mon_{vendor}",
        (*tap_v,
         RTL / "reset_sync.v",
         RTL / "dpram.v",
         RTL / "trig_compare.v",
         RTL / "fcapz_ela.v",
         RTL / f"{iface}.v",
         RTL / "fcapz_axi_mon.v",
         RTL / f"fcapz_axi_mon_{vendor}.v"),
        "fcapz_axi_mon_vendor",
        # One trigger stage, so TRIG_VALUE/TRIG_MASK trigger.  Neither
        # generic has dependents, so GHDL can override them too.
        {**_AXI_MON_PARAMS[vendor], **_AXI_MON_SHAPE},
        (*_VHDL_CORE_PKGS,
         *tap_vhdl,
         RTL / "vhdl" / "core" / "reset_sync.vhd",
         RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
         RTL / "vhdl" / "core" / "trig_compare.vhd",
         RTL / "vhdl" / "core" / "fcapz_ela.vhd",
         RTL / "vhdl" / "core" / f"{iface}.vhd",
         RTL / "vhdl" / "core" / "fcapz_axi_mon.vhd",
         RTL / "vhdl" / f"fcapz_axi_mon_{vendor}.vhd"),
        # The VHDL PolarFire wrapper keeps its default IR_USER1, as the hub does.
        vhdl_parameters=_AXI_MON_SHAPE if vendor == "polarfire" else None,
    )


# fcapz_ela_ecp5 at its default 8-bit samples (and default ER1 unless the
# target sets CTRL_CHAIN; tb/cocotb/core_test.py reads it back).
_ELA_ECP5_PARAMS = {"DEPTH": 64}


def _ela_ecp5_target(suffix: str = "", params: dict[str, int] | None = None) -> Target:
    """The fcapz_ela_ecp5 wrapper driven at its JTAGG's pins."""
    tap_v, tap_vhdl = _DEBUG_MULTI_TAP_SRC["ecp5"]
    return Target(
        f"fcapz_ela_ecp5{suffix}",
        "fcapz_ela_ecp5",
        (*tap_v,
         RTL / "reset_sync.v",
         RTL / "dpram.v",
         RTL / "trig_compare.v",
         RTL / "fcapz_ela.v",
         RTL / "fcapz_eio.v",
         RTL / "fcapz_regbus_mux.v",
         RTL / "jtag_pipe_iface.v",
         RTL / "fcapz_ela_ecp5.v"),
        "fcapz_ela_ecp5_wrapper",
        {**_ELA_ECP5_PARAMS, **(params or {})},
        # The VHDL wrapper has no EIO.
        () if "EIO_EN" in (params or {}) else (
            *_VHDL_CORE_PKGS,
            *tap_vhdl,
            RTL / "vhdl" / "core" / "reset_sync.vhd",
            RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
            RTL / "vhdl" / "core" / "trig_compare.vhd",
            RTL / "vhdl" / "core" / "fcapz_ela.vhd",
            RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd",
            RTL / "vhdl" / "fcapz_ela_ecp5.vhd"),
    )


TARGETS: tuple[Target, ...] = (
    Target(
        "fcapz_spi_reg_iface",
        "fcapz_spi_reg_iface",
        (RTL / "fcapz_spi_reg_iface.v",),
        "spi_register_default_opcodes",
        vhdl_sources=(RTL / "vhdl" / "core" / "fcapz_spi_reg_iface.vhd",),
        test_module="spi_register_test",
    ),
    Target(
        "fcapz_spi_reg_iface_custom",
        "fcapz_spi_reg_iface",
        (RTL / "fcapz_spi_reg_iface.v",),
        "spi_register_custom_opcodes",
        {"CMD_READ": 0x37, "CMD_WRITE": 0xF2},
        (RTL / "vhdl" / "core" / "fcapz_spi_reg_iface.vhd",),
        test_module="spi_register_test",
    ),
    Target("trig_compare_light", "trig_compare", _TRIG_COMPARE_SRC,
           "trig_compare_light", {"W": 8, "REL_COMPARE": 0},
           (RTL / "vhdl" / "core" / "trig_compare.vhd",)),
    Target("trig_compare_full", "trig_compare", _TRIG_COMPARE_SRC,
           "trig_compare_full", {"W": 8, "REL_COMPARE": 1},
           (RTL / "vhdl" / "core" / "trig_compare.vhd",)),
    Target("trig_compare_sweep_rel", "trig_compare", _TRIG_COMPARE_SRC,
           "trig_compare_sweep", {"W": 4, "REL_COMPARE": 1, "BOTH_MODE": 0},
           (RTL / "vhdl" / "core" / "trig_compare.vhd",)),
    Target("trig_compare_sweep_both", "trig_compare", _TRIG_COMPARE_SRC,
           "trig_compare_sweep", {"W": 4, "REL_COMPARE": 0, "BOTH_MODE": 1},
           (RTL / "vhdl" / "core" / "trig_compare.vhd",)),
    Target(
        "jtag_burst_read",
        "jtag_burst_read",
        (RTL / "jtag_burst_read.v",),
        "jtag_burst_read_protocol",
        {"SAMPLE_W": 8, "TIMESTAMP_W": 32, "DEPTH": 1024, "BURST_W": 256, "SEG_DEPTH": 256},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_burst_read.vhd"),
    ),
    Target(
        "jtag_burst_read_no_ts",
        "jtag_burst_read",
        (RTL / "jtag_burst_read.v",),
        "jtag_burst_read_protocol",
        {"SAMPLE_W": 8, "TIMESTAMP_W": 0, "DEPTH": 1024, "BURST_W": 256, "SEG_DEPTH": 256},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_burst_read.vhd"),
    ),
    Target(
        "jtag_pipe_iface",
        "jtag_pipe_iface",
        (RTL / "jtag_pipe_iface.v",),
        "jtag_pipe_iface_protocol",
        {"SAMPLE_W": 8, "TIMESTAMP_W": 32, "DEPTH": 1024, "BURST_W": 256, "SEG_DEPTH": 1024},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd"),
    ),
    Target(
        "jtag_pipe_iface_narrow",
        "jtag_pipe_iface",
        (RTL / "jtag_pipe_iface.v",),
        "jtag_pipe_iface_register_ends_preload",
        {"SAMPLE_W": 1, "TIMESTAMP_W": 0, "DEPTH": 1024, "BURST_W": 256, "SEG_DEPTH": 1024},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd"),
    ),
    Target(
        "jtag_pipe_iface_segmented",
        "jtag_pipe_iface",
        (RTL / "jtag_pipe_iface.v",),
        "jtag_pipe_iface_segmented_alignment",
        {"SAMPLE_W": 8, "TIMESTAMP_W": 0, "DEPTH": 1024, "BURST_W": 256, "SEG_DEPTH": 256},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd"),
    ),
    Target(
        "jtag_pipe_iface_padded",
        "jtag_pipe_iface",
        (RTL / "jtag_pipe_iface.v",),
        "jtag_pipe_iface_padded_chain",
        {"SAMPLE_W": 8, "TIMESTAMP_W": 32, "DEPTH": 1024, "BURST_W": 256, "SEG_DEPTH": 1024},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd"),
    ),
    Target(
        "jtag_pipe_iface_padded_w56",
        "jtag_pipe_iface",
        (RTL / "jtag_pipe_iface.v",),
        "jtag_pipe_iface_padded_chain",
        {"SAMPLE_W": 8, "TIMESTAMP_W": 32, "DEPTH": 1024, "BURST_W": 56, "SEG_DEPTH": 1024},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd"),
    ),
    Target(
        "fcapz_eio",
        "fcapz_eio",
        (RTL / "fcapz_eio.v",),
        "fcapz_eio_registers",
        {"IN_W": 16, "OUT_W": 12},
        (*_VHDL_PKG, RTL / "vhdl" / "core" / "fcapz_eio.vhd"),
    ),
    Target(
        "fcapz_eio_wide",
        "fcapz_eio",
        (RTL / "fcapz_eio.v",),
        "fcapz_eio_registers",
        {"IN_W": 40, "OUT_W": 36},
        (*_VHDL_PKG, RTL / "vhdl" / "core" / "fcapz_eio.vhd"),
    ),
    Target(
        "fcapz_core_manager",
        "fcapz_core_manager",
        (RTL / "fcapz_core_manager.v",),
        ("fcapz_core_manager_mux", "fcapz_core_manager_burst_start_per_write",
         "fcapz_core_manager_resets", "fcapz_core_manager_epoch_parity"),
        {
            "NUM_SLOTS": 3,
            "SAMPLE_W": 8,
            "TIMESTAMP_W": 4,
            "DEPTH": 16,
            "SLOT_CORE_IDS": 0x494F_4C41_4C41,
            "SLOT_HAS_BURST": 0b011,
            "HEADER_EN": 1,
            "TLR_RESET_EN": 1,
        },
        (*_VHDL_CORE_PKGS,
         RTL / "vhdl" / "core" / "fcapz_core_manager.vhd",
         TB_COCOTB / "fcapz_core_manager_cocotb_wrap.vhd"),
        "fcapz_core_manager_cocotb_wrap",
        {},
    ),
    Target(
        "chan_mux",
        "fcapz_ela",
        (RTL / "reset_sync.v", RTL / "fcapz_ela.v", RTL / "dpram.v", RTL / "trig_compare.v"),
        "fcapz_ela_channel_mux",
        {"SAMPLE_W": 8, "DEPTH": 16, "NUM_CHANNELS": 3},
        _VHDL_ELA_SRC,
    ),
    Target(
        "ela_seq_count_saturates",
        "fcapz_ela",
        (RTL / "reset_sync.v", RTL / "fcapz_ela.v", RTL / "dpram.v", RTL / "trig_compare.v"),
        "fcapz_ela_seq_count_saturates",
        {"SAMPLE_W": 8, "DEPTH": 16, "TRIG_STAGES": 2, "EXT_TRIG_EN": 1},
        _VHDL_ELA_SRC,
    ),
    Target(
        "fcapz_ela_xilinx7_single_chain",
        "fcapz_ela_xilinx7",
        (
            SIM / "bscane2_stub.v",
            RTL / "reset_sync.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_ela.v",
            RTL / "jtag_pipe_iface.v",
            RTL / "jtag_reg_iface.v",
            RTL / "jtag_burst_read.v",
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_eio.v",
            RTL / "fcapz_regbus_mux.v",
            RTL / "fcapz_ela_xilinx7.v",
        ),
        "fcapz_ela_xilinx7_single_chain",
        {
            "SAMPLE_W": 8,
            "DEPTH": 64,
            "TRIG_STAGES": 1,
            "STOR_QUAL": 0,
            "INPUT_PIPE": 0,
            "NUM_CHANNELS": 1,
            "DECIM_EN": 0,
            "EXT_TRIG_EN": 0,
            "TIMESTAMP_W": 0,
            "NUM_SEGMENTS": 1,
            "STARTUP_ARM": 0,
            "BURST_EN": 1,
            "SINGLE_CHAIN_BURST": 1,
            "CTRL_CHAIN": 1,
            "DATA_CHAIN": 2,
            "REL_COMPARE": 0,
            "DUAL_COMPARE": 0,
            "USER1_DATA_EN": 1,
        },
        (*_VHDL_CORE_PKGS,
         SIM / "bscane2_stub.vhd",
         RTL / "vhdl" / "core" / "reset_sync.vhd",
         RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
         RTL / "vhdl" / "core" / "trig_compare.vhd",
         RTL / "vhdl" / "core" / "fcapz_ela.vhd",
         RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd",
         RTL / "vhdl" / "core" / "jtag_reg_iface.vhd",
         RTL / "vhdl" / "core" / "jtag_burst_read.vhd",
         RTL / "vhdl" / "jtag_tap" / "jtag_tap_xilinx7.vhd",
         RTL / "vhdl" / "core" / "fcapz_eio.vhd",
         RTL / "vhdl" / "core" / "fcapz_regbus_mux.vhd",
         RTL / "vhdl" / "fcapz_ela_xilinx7.vhd"),
    ),
    *(
        Target(
            f"fcapz_ela_tiny_xilinx7_{mode}",
            "fcapz_ela_tiny_xilinx7",
            (
                SIM / "bscane2_stub.v",
                RTL / "reset_sync.v",
                RTL / "dpram.v",
                RTL / "fcapz_ela_tiny.v",
                RTL / "jtag_pipe_iface.v",
                RTL / "jtag_reg_iface.v",
                RTL / "jtag_burst_read.v",
                RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
                RTL / "fcapz_ela_tiny_xilinx7.v",
            ),
            "fcapz_ela_tiny_xilinx7",
            {"SAMPLE_W": 8, "DEPTH": 64, **params},
            (*_VHDL_CORE_PKGS,
             SIM / "bscane2_stub.vhd",
             RTL / "vhdl" / "core" / "reset_sync.vhd",
             RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
             RTL / "vhdl" / "core" / "fcapz_ela_tiny.vhd",
             RTL / "vhdl" / "core" / "jtag_pipe_iface.vhd",
             RTL / "vhdl" / "core" / "jtag_reg_iface.vhd",
             RTL / "vhdl" / "core" / "jtag_burst_read.vhd",
             RTL / "vhdl" / "jtag_tap" / "jtag_tap_xilinx7.vhd",
             RTL / "vhdl" / "fcapz_ela_tiny_xilinx7.vhd"),
        )
        # Default single-chain burst, and the window-only build.
        for mode, params in (
            ("single_chain", {}),
            ("window", {"SINGLE_CHAIN_BURST": 0, "BURST_EN": 0}),
        )
    ),
    _ela_ecp5_target(),
    _ela_ecp5_target("_er2", {"CTRL_CHAIN": 2}),
    _ela_ecp5_target("_timestamp", {"TIMESTAMP_W": 32}),
    _ela_ecp5_target("_eio", {"EIO_EN": 1, "EIO_IN_W": 8, "EIO_OUT_W": 8, "CTRL_CHAIN": 2}),
    _debug_multi_target("xilinx7"),
    _debug_multi_target("xilinxus"),
    _debug_multi_target("intel"),
    _debug_multi_target("ecp5"),
    _debug_multi_target("polarfire"),
    _debug_multi_target("efinix"),
    *(
        replace(
            _debug_multi_target("efinix"),
            name=f"fcapz_debug_multi_efinix_axi_{mode}",
            top="fcapz_debug_multi_axi_efinix",
            vhdl_top="fcapz_debug_multi_efinix",
            testcase="fcapz_debug_multi_axi_monitor",
            parameters={"AXI_MON_EN": 1, "AXI_MON_DECODE_EN": 1, **shape},
        )
        for mode, shape in (
            ("register", {}),
            ("burst", {"NUM_ELAS": 0, "NUM_EIOS": 0, "SAMPLE_W": 160}),
        )
    ),
    Target(
        "fcapz_debug_multi_gowin",
        "fcapz_debug_multi_gowin",
        (SIM / "gw_jtag_stub.v",
         RTL / "jtag_tap" / "jtag_tap_gowin.v",
         RTL / "dff_sync.v",
         RTL / "dff_reg_sync.v",
         RTL / "reset_sync.v",
         RTL / "dpram.v",
         RTL / "trig_compare.v",
         RTL / "fcapz_ela.v",
         RTL / "fcapz_eio.v",
         RTL / "jtag_reg_iface_gowin.v",
         RTL / "fcapz_core_manager.v",
         RTL / "fcapz_axi_mon.v",
         RTL / "fcapz_debug_multi_core.v",
         RTL / "fcapz_hub_reset.v",
         RTL / "fcapz_debug_multi_gowin.v"),
        ("fcapz_debug_multi_gowin", "fcapz_debug_multi_resets"),
        {"CTRL_CHAIN": 2},
        (*_VHDL_CORE_PKGS,
         RTL / "vhdl" / "gowin" / "gw_jtag.vhd",
         RTL / "vhdl" / "core" / "dff_sync.vhd",
         RTL / "vhdl" / "core" / "dff_reg_sync.vhd",
         RTL / "vhdl" / "jtag_tap" / "jtag_tap_gowin.vhd",
         RTL / "vhdl" / "core" / "reset_sync.vhd",
         RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
         RTL / "vhdl" / "core" / "trig_compare.vhd",
         RTL / "vhdl" / "core" / "fcapz_ela.vhd",
         RTL / "vhdl" / "core" / "fcapz_eio.vhd",
         RTL / "vhdl" / "core" / "jtag_reg_iface_gowin.vhd",
         RTL / "vhdl" / "core" / "fcapz_core_manager.vhd",
         RTL / "vhdl" / "core" / "fcapz_axi_mon.vhd",
         RTL / "vhdl" / "core" / "fcapz_debug_multi_core.vhd",
         RTL / "vhdl" / "core" / "fcapz_hub_reset.vhd",
         RTL / "vhdl" / "fcapz_debug_multi_gowin.vhd"),
    ),
    _axi_mon_target("xilinx7"),
    _axi_mon_target("intel"),
    _axi_mon_target("ecp5"),
    _axi_mon_target("polarfire"),
    _axi_mon_target("efinix"),
    _axi_mon_target("gowin"),
    _debug_multi_target("xilinx7", tlr_reset=True),
    _debug_multi_target("xilinxus", tlr_reset=True),
    _debug_multi_target("intel", tlr_reset=True),
    # MGR_TLR_COUNT from power-up: a TAP with a Test-Logic-Reset output, low
    # and then high from time 0, and a shell that ties it low.
    _debug_multi_target("xilinx7", powerup="_powerup"),
    _debug_multi_target("xilinx7", powerup="_powerup_tlrhigh"),
    _debug_multi_target("ecp5", powerup="_powerup"),
    Target(
        "fcapz_async_fifo_equiv",
        "fcapz_async_fifo_equiv_wrap",
        (TB_COCOTB / "fcapz_async_fifo_equiv_wrap.v",
         RTL / "fcapz_async_fifo.v",
         TB / "xpm_fifo_async_stub.v"),
        "fcapz_async_fifo_equiv",
        {"DATA_W": 8, "DEPTH": 16},
        (*_VHDL_UTIL_PKG,
         RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
         SIM / "xpm_fifo_async_stub.vhd",
         TB_COCOTB / "fcapz_async_fifo_equiv_wrap.vhd"),
    ),
    # The portable FIFO against a reference scoreboard: clock ratios,
    # clock stops, one-sided resets (tb/cocotb/async_fifo_scoreboard_test.py).
    *(
        Target(
            f"fcapz_async_fifo_scoreboard_d{depth}",
            "fcapz_async_fifo",
            (RTL / "fcapz_async_fifo.v",),
            "async_fifo_scoreboard",
            {"DATA_W": 32, "DEPTH": depth},
            (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd"),
            test_module="async_fifo_scoreboard_test",
        )
        for depth in (4, 16, 64)
    ),
    # Both resets recover the portable FIFO from random register contents
    # (flows that drop initial values, such as Libero).  Verilog only: under
    # GHDL a cocotb write to a process-driven signal holds like a force.
    *(
        Target(
            f"fcapz_async_fifo_powerup_d{depth}",
            "fcapz_async_fifo",
            (RTL / "fcapz_async_fifo.v",),
            "async_fifo_random_powerup",
            {"DATA_W": 32, "DEPTH": depth},
            test_module="async_fifo_scoreboard_test",
        )
        for depth in (4, 16)
    ),
    # Pointers that power up more than DEPTH apart, with the writer starting
    # as soon as it is free (BUG-511).  Verilog only, as above.
    *(
        Target(
            f"fcapz_async_fifo_overfull_d{depth}",
            "fcapz_async_fifo",
            (RTL / "fcapz_async_fifo.v",),
            "async_fifo_overfull_powerup",
            {"DATA_W": 8, "DEPTH": depth},
            test_module="async_fifo_scoreboard_test",
        )
        for depth in (4, 16)
    ),
    # A second wr_rst on an empty FIFO with the read clock stopped (BUG-512).
    Target(
        "fcapz_async_fifo_empty_rearm",
        "fcapz_async_fifo",
        (RTL / "fcapz_async_fifo.v",),
        "async_fifo_empty_rearm",
        {"DATA_W": 8, "DEPTH": 4},
        (*_VHDL_UTIL_PKG, RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd"),
        test_module="async_fifo_scoreboard_test",
    ),
    Target(
        "fcapz_ejtagaxi",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_protocol",
        {"FIFO_DEPTH": 16},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_burst_fill",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_burst_fill",
        {"FIFO_DEPTH": 16},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_reset_regression",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_reset_regression",
        {"DEBUG_EN": 0, "FIFO_DEPTH": 16, "CMD_FIFO_DEPTH": 32,
         "RESP_FIFO_DEPTH": 32, "USE_BEHAV_ASYNC_FIFO": 1},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_r_drain",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_r_drain",
        {"FIFO_DEPTH": 16, "TIMEOUT": 64},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_w_safety",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_w_safety",
        {"FIFO_DEPTH": 16, "TIMEOUT": 64},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_ar_reset_race",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_ar_reset_race",
        {"FIFO_DEPTH": 16, "TIMEOUT": 1024},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_tck_order",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        "fcapz_ejtagaxi_tck_order",
        {"FIFO_DEPTH": 16, "TIMEOUT": 1024},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtagaxi_axi_rules",
        "fcapz_ejtagaxi",
        (
            RTL / "fcapz_async_fifo.v",
            RTL / "fcapz_ejtagaxi.v",
        ),
        ("fcapz_ejtagaxi_wstrb_lanes", "fcapz_ejtagaxi_config_keeps_resp",
         "fcapz_ejtagaxi_burst_rresp"),
        {"FIFO_DEPTH": 16, "TIMEOUT": 1024},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtagaxi.vhd",
        ),
    ),
    Target(
        "fcapz_ejtaguart",
        "fcapz_ejtaguart",
        (RTL / "fcapz_async_fifo.v", RTL / "fcapz_ejtaguart.v"),
        "fcapz_ejtaguart_protocol",
        {"CLK_HZ": 10_000_000, "BAUD_RATE": 100_000,
         "TX_FIFO_DEPTH": 16, "RX_FIFO_DEPTH": 16, "PARITY": 0},
        (
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_async_fifo.vhd",
            RTL / "vhdl" / "core" / "fcapz_ejtaguart.vhd",
        ),
    ),
)
TARGETS += tuple(
    replace(target, name=target.name + "_reset_gated_tck",
            testcase="fcapz_ejtaguart_reset_gated_tck")
    for target in TARGETS
    if target.name == "fcapz_ejtaguart"
)
TARGETS += tuple(
    replace(target, name=target.name + "_reset_full_rx",
            testcase="fcapz_ejtaguart_reset_full_rx")
    for target in TARGETS
    if target.name == "fcapz_ejtaguart"
)
TARGETS += tuple(
    replace(target, name=target.name + "_uart_rst_keeps_rx",
            testcase="fcapz_ejtaguart_uart_rst_keeps_rx")
    for target in TARGETS
    if target.name == "fcapz_ejtaguart"
)
# The default 256-byte RX FIFO: more than the old close() (4 NOP scans)
# drained.
TARGETS += tuple(
    replace(target, name=target.name + "_reset_full_rx_d256",
            testcase="fcapz_ejtaguart_reset_full_rx",
            parameters={**target.parameters, "RX_FIFO_DEPTH": 256})
    for target in TARGETS
    if target.name == "fcapz_ejtaguart"
)
TARGETS += tuple(
    replace(target, name=target.name + "_powerup", testcase="fcapz_debug_multi_tlr_powerup")
    for target in TARGETS
    if target.name == "fcapz_debug_multi_gowin"
)

TARGET_BY_NAME = {target.name: target for target in TARGETS}
DEFAULT_TARGETS = tuple(target.name for target in TARGETS)
COVERAGE_TARGETS = {
    "fcapz_eio": ("eio", "EIO_COCOTB_COVERAGE_JSON", "EIO_COCOTB_RUN"),
    "fcapz_eio_wide": ("eio", "EIO_COCOTB_COVERAGE_JSON", "EIO_COCOTB_RUN"),
    "jtag_burst_read": (
        "jtag_burst_read",
        "JTAG_BURST_COCOTB_COVERAGE_JSON",
        "JTAG_BURST_COCOTB_RUN",
    ),
    "jtag_pipe_iface": (
        "jtag_pipe_iface",
        "JTAG_PIPE_COCOTB_COVERAGE_JSON",
        "JTAG_PIPE_COCOTB_RUN",
    ),
    "jtag_pipe_iface_segmented": (
        "jtag_pipe_iface",
        "JTAG_PIPE_COCOTB_COVERAGE_JSON",
        "JTAG_PIPE_COCOTB_RUN",
    ),
    "jtag_pipe_iface_padded": (
        "jtag_pipe_iface",
        "JTAG_PIPE_COCOTB_COVERAGE_JSON",
        "JTAG_PIPE_COCOTB_RUN",
    ),
    "jtag_pipe_iface_padded_w56": (
        "jtag_pipe_iface",
        "JTAG_PIPE_COCOTB_COVERAGE_JSON",
        "JTAG_PIPE_COCOTB_RUN",
    ),
    "fcapz_async_fifo_equiv": (
        "fcapz_async_fifo_equiv",
        "ASYNC_FIFO_COCOTB_COVERAGE_JSON",
        "ASYNC_FIFO_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_burst_fill": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_reset_regression": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_r_drain": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_w_safety": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_ar_reset_race": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_tck_order": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtagaxi_axi_rules": (
        "fcapz_ejtagaxi",
        "EJTAG_AXI_COCOTB_COVERAGE_JSON",
        "EJTAG_AXI_COCOTB_RUN",
    ),
    "fcapz_ejtaguart": (
        "fcapz_ejtaguart",
        "EJTAG_UART_COCOTB_COVERAGE_JSON",
        "EJTAG_UART_COCOTB_RUN",
    ),
}
COVERAGE_GROUP_LABELS = {
    "eio": "EIO",
    "jtag_burst_read": "JTAG burst reader",
    "jtag_pipe_iface": "JTAG pipe interface",
    "fcapz_async_fifo_equiv": "async FIFO equivalence",
    "fcapz_ejtagaxi": "EJTAG-AXI",
    "fcapz_ejtaguart": "EJTAG-UART",
}


def merge_coverage(paths: list[Path], out: Path) -> dict[str, object] | None:
    merged: dict[str, int] = {}
    total_bins = 0
    for path in paths:
        if not path.exists():
            continue
        payload = json.loads(path.read_text())
        for name, count in payload["bins"].items():
            merged[name] = merged.get(name, 0) + int(count)
        total_bins = max(total_bins, int(payload["total_bins"]))

    if not total_bins:
        return None
    covered = sum(1 for count in merged.values() if count)
    payload = {
        "covered_bins": covered,
        "total_bins": total_bins,
        "percent": round((covered / total_bins) * 100.0, 2),
        "bins": merged,
    }
    out.write_text(json.dumps(payload, indent=2) + "\n")
    return payload


def run_ela(args: argparse.Namespace, hdl: str) -> None:
    # Both cores: the tiny suite (shared tests, differential harness, UART
    # host test) runs only with --core tiny.
    for core in ("full", "tiny"):
        cmd = [
            sys.executable,
            str(ROOT / "sim" / "run_cocotb_ela.py"),
            "--runner",
            "native",
            "--hdl",
            hdl,
            "--core",
            core,
            "--suite",
            "all",
        ]
        if args.clean:
            cmd.append("--clean")
        if args.no_host:
            cmd.append("--no-host")
        subprocess.check_call(cmd, cwd=ROOT)


def target_supports_hdl(target: Target, hdl: str) -> bool:
    return hdl == "verilog" or bool(target.vhdl_sources)


def get_cocotb_runner(sim: str):
    try:
        from cocotb_tools.runner import get_runner
    except ModuleNotFoundError:
        from cocotb.runner import get_runner

    return get_runner(sim)


def cocotb_test_filter(testcases: str | tuple[str, ...]) -> str:
    cases = (testcases,) if isinstance(testcases, str) else testcases
    return "|".join(rf".*\.{re.escape(case)}$" for case in cases)


def run_target(target: Target, args: argparse.Namespace, hdl: str) -> tuple[str, Path] | None:
    sim = args.sim or ("icarus" if hdl == "verilog" else "ghdl")
    runner = get_cocotb_runner(sim)
    build_dir = BUILD_ROOT / f"{hdl}_{sim}" / target.name
    results_xml = build_dir / "results.xml"
    coverage_info = COVERAGE_TARGETS.get(target.name)
    coverage_json = build_dir / "functional_coverage.json" if coverage_info else None
    if str(TB_COCOTB) not in sys.path:
        sys.path.insert(0, str(TB_COCOTB))

    runner.build(
        sources=list(target.sources) if hdl == "verilog" else list(target.vhdl_sources),
        includes=[RTL],
        parameters=target.parameters if hdl == "verilog"
        else (target.vhdl_parameters if target.vhdl_parameters is not None else target.parameters),
        hdl_toplevel=target.top if hdl == "verilog" else (target.vhdl_top or target.top),
        build_dir=build_dir,
        clean=args.clean,
        always=True,
        waves=args.waves,
        verbose=args.verbose,
        timescale=("1ns", "1ps"),
        build_args=["-Wall"] if hdl == "verilog" else ["--std=08"],
    )
    extra_env = {
        "COCOTB_RESOLVE_X": "ZEROS",
        "FCAPZ_COCOTB_TARGET": target.name,
        "FCAPZ_COCOTB_HDL": hdl,
    }
    if "BURST_W" in target.parameters:
        extra_env["FCAPZ_COCOTB_BURST_W"] = str(target.parameters["BURST_W"])
    built = target.parameters if hdl == "verilog" else (
        target.vhdl_parameters if target.vhdl_parameters is not None else target.parameters)
    if "CTRL_CHAIN" in built:
        extra_env["FCAPZ_COCOTB_CTRL_CHAIN"] = str(built["CTRL_CHAIN"])
    if coverage_json is not None:
        assert coverage_info is not None
        _, json_env_var, run_env_var = coverage_info
        extra_env.update({
            json_env_var: str(coverage_json),
            run_env_var: target.name,
        })

    runner.test(
        test_module=target.test_module,
        hdl_toplevel=target.top if hdl == "verilog" else (target.vhdl_top or target.top),
        hdl_toplevel_lang=hdl,
        test_filter=cocotb_test_filter(target.testcase),
        build_dir=build_dir,
        test_dir=build_dir if hdl == "vhdl" else TB_COCOTB,
        results_xml=results_xml,
        test_args=["--std=08"] if hdl == "vhdl" else [],
        waves=args.waves,
        verbose=args.verbose,
        extra_env=extra_env,
    )
    check_results(results_xml, target.testcase)
    print(f"cocotb {hdl} target passed: {target.name}")
    if coverage_info is None or coverage_json is None:
        return None
    return coverage_info[0], coverage_json


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="*", help=f"target name(s), or {ELA_TARGET}")
    parser.add_argument("--runner", choices=("auto", "native", "wsl"), default="auto")
    parser.add_argument("--hdl", choices=("verilog", "vhdl", "both"), default="verilog")
    parser.add_argument("--sim", choices=("icarus", "ghdl"), default=None,
                        help="cocotb simulator backend; defaults to Icarus for Verilog "
                             "and GHDL for VHDL")
    parser.add_argument("--clean", action="store_true")
    parser.add_argument("--waves", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--skip-ela", action="store_true",
                        help="run only non-ELA cocotb replacements")
    parser.add_argument("--no-host", action="store_true",
                        help="leave out the ELA targets that drive host/fcapz "
                             "(CI runs them in their own job)")
    parser.add_argument("--require-protocol-coverage", action="store_true",
                        help="fail unless all protocol functional coverage bins are hit")
    parser.add_argument("--require-eio-coverage", action="store_true",
                        dest="require_protocol_coverage",
                        help="legacy alias for --require-protocol-coverage")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if os.name == "nt" and not running_in_wsl() and args.runner in ("auto", "wsl"):
        raise SystemExit(relaunch_in_wsl(ROOT, sys.argv))

    requested = tuple(args.target) if args.target else DEFAULT_TARGETS
    unknown = [name for name in requested if name not in TARGET_BY_NAME and name != ELA_TARGET]
    if unknown:
        available = [ELA_TARGET, *TARGET_BY_NAME]
        raise SystemExit(f"Unknown target(s): {unknown}. Available: {available}")

    hdls = ("verilog", "vhdl") if args.hdl == "both" else (args.hdl,)
    explicit_targets = bool(args.target)
    runs_ela = (not args.target or ELA_TARGET in requested) and not args.skip_ela
    if not runs_ela and all(name == ELA_TARGET for name in requested):
        raise SystemExit(f"--skip-ela leaves no target to run from {list(requested)}")

    for hdl in hdls:
        if args.sim is not None and ((hdl == "verilog") != (args.sim == "icarus")):
            raise SystemExit(f"--sim {args.sim} is not supported for --hdl {hdl}")
        if runs_ela:
            run_ela(args, hdl)

        skipped: list[str] = []
        coverage_paths: dict[str, list[Path]] = {}
        expected_coverage_groups: set[str] = set()
        for name in requested:
            if name == ELA_TARGET:
                continue
            target = TARGET_BY_NAME[name]
            if target_supports_hdl(target, hdl):
                coverage_info = COVERAGE_TARGETS.get(name)
                if coverage_info is not None:
                    expected_coverage_groups.add(coverage_info[0])
                coverage_result = run_target(target, args, hdl)
                if coverage_result is not None:
                    group, coverage_path = coverage_result
                    coverage_paths.setdefault(group, []).append(coverage_path)
            elif explicit_targets:
                raise SystemExit(f"Target {name!r} has no {hdl} implementation in this branch")
            else:
                skipped.append(name)
        sim = args.sim or ("icarus" if hdl == "verilog" else "ghdl")
        for group in sorted(coverage_paths):
            coverage_merged = (
                BUILD_ROOT
                / f"{hdl}_{sim}"
                / f"{group}_functional_coverage_merged.json"
            )
            payload = merge_coverage(coverage_paths[group], coverage_merged)
            label = COVERAGE_GROUP_LABELS.get(group, group)
            if payload is not None:
                print(
                    f"Merged {label} functional coverage: "
                    f"{coverage_merged.relative_to(ROOT)}"
                )
                if (
                    args.require_protocol_coverage
                    and payload["covered_bins"] != payload["total_bins"]
                ):
                    raise SystemExit(
                        f"{label} functional coverage below 100%: "
                        f"{payload['covered_bins']}/{payload['total_bins']} bins"
                    )
            elif args.require_protocol_coverage:
                raise SystemExit(
                    f"{label} functional coverage was required, "
                    "but no report was written"
                )
        if args.require_protocol_coverage:
            missing_groups = expected_coverage_groups - set(coverage_paths)
            if missing_groups:
                labels = [
                    COVERAGE_GROUP_LABELS.get(group, group)
                    for group in sorted(missing_groups)
                ]
                raise SystemExit(
                    "Protocol functional coverage was required, but no reports "
                    f"were written for: {', '.join(labels)}"
                )
        if skipped and hdl == "vhdl":
            print(f"Skipped Verilog-only target(s) for VHDL run: {', '.join(skipped)}")

    print("cocotb regression complete")


if __name__ == "__main__":
    main()
