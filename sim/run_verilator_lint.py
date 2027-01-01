#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run the full-project Verilog RTL matrix through Verilator lint.

The iverilog pass in sim/run_sim.py remains the broad elaboration and
simulation gate. This script adds Verilator's stricter procedural-driver
analysis across the project Verilog RTL surface, including MULTIDRIVEN
warnings for one reg assigned by more than one always block. It also runs a
small source-level portability check for SystemVerilog-only increment and
decrement operators in .v files.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
SIM = ROOT / "sim"

STUBS = (
    SIM / "bscane2_stub.v",
    SIM / "xpm_fifo_async_stub.v",
    SIM / "ujtag_stub.v",
    SIM / "gw_jtag_stub.v",
    SIM / "jtagg_stub.v",
    SIM / "sld_virtual_jtag_stub.v",
)

ELA_CORE = (
    RTL / "reset_sync.v",
    RTL / "dpram.v",
    RTL / "trig_compare.v",
    RTL / "fcapz_ela.v",
)

ELA_AXI_SOURCES = (
    *ELA_CORE,
    RTL / "fcapz_axil_regbus.v",
    RTL / "fcapz_seam_lock.v",
    RTL / "fcapz_ela_axi.v",
)

EIO_CORE = (
    RTL / "fcapz_eio.v",
)

EJTAG_AXI_CORE = (
    RTL / "fcapz_async_fifo.v",
    RTL / "fcapz_ejtagaxi.v",
)

EJTAG_UART_CORE = (
    RTL / "fcapz_async_fifo.v",
    RTL / "fcapz_ejtaguart.v",
)

JTAG_REG_SOURCES = (
    RTL / "reset_sync.v",
    RTL / "jtag_reg_iface.v",
)

# Tiny vendor wrappers: the tiny core and every readout engine a wrapper
# can select.
TINY_WRAPPER_SOURCES = (
    RTL / "reset_sync.v",
    RTL / "dpram.v",
    RTL / "fcapz_ela_tiny.v",
    RTL / "jtag_reg_iface.v",
    RTL / "jtag_reg_iface_gowin.v",
    RTL / "jtag_burst_read.v",
    RTL / "jtag_pipe_iface.v",
)
ELA_WRAPPER_SOURCES = (
    *ELA_CORE,
    RTL / "jtag_reg_iface.v",
    RTL / "jtag_burst_read.v",
    RTL / "fcapz_eio.v",
    RTL / "fcapz_regbus_mux.v",
)

DEBUG_MULTI_CORE_SOURCES = (
    *ELA_CORE,
    *EIO_CORE,
    RTL / "fcapz_core_manager.v",
    RTL / "fcapz_axi_mon.v",
    RTL / "fcapz_debug_multi_core.v",
    RTL / "fcapz_hub_reset.v",
)

DEBUG_MULTI_SOURCES = (
    *DEBUG_MULTI_CORE_SOURCES,
    RTL / "jtag_pipe_iface.v",
    RTL / "fcapz_debug_multi.v",
)

EJTAG_AXI_WRAPPER_SOURCES = (
    RTL / "reset_sync.v",
    RTL / "jtag_pipe_iface.v",
    *EJTAG_AXI_CORE,
)

EJTAG_UART_WRAPPER_SOURCES = (
    RTL / "reset_sync.v",
    RTL / "jtag_pipe_iface.v",
    *EJTAG_UART_CORE,
)


@dataclass(frozen=True)
class LintTarget:
    name: str
    top: str
    sources: tuple[Path, ...]
    # Extra Verilator flags for this target only (appended after COMMON_FLAGS).
    # Used to relax style lint on generated third-party RTL down to an
    # elaboration-only check, without weakening the shared flag set.
    extra_flags: tuple[str, ...] = ()


TARGETS = (
    LintTarget(
        name="dpram",
        top="dpram",
        sources=(RTL / "dpram.v",),
    ),
    LintTarget(
        name="dff_sync",
        top="dff_sync",
        sources=(RTL / "dff_sync.v",),
    ),
    LintTarget(
        name="dff_reg_sync",
        top="dff_reg_sync",
        sources=(RTL / "dff_reg_sync.v",),
    ),
    LintTarget(
        name="reset_sync",
        top="reset_sync",
        sources=(RTL / "reset_sync.v",),
    ),
    LintTarget(
        name="trig_compare",
        top="trig_compare",
        sources=(RTL / "trig_compare.v",),
    ),
    LintTarget(
        name="jtag_reg_iface",
        top="jtag_reg_iface",
        sources=(RTL / "jtag_reg_iface.v",),
    ),
    LintTarget(
        name="jtag_burst_read",
        top="jtag_burst_read",
        sources=(RTL / "jtag_burst_read.v",),
    ),
    LintTarget(
        name="jtag_pipe_iface",
        top="jtag_pipe_iface",
        sources=(RTL / "jtag_pipe_iface.v",),
    ),
    LintTarget(
        name="fcapz_async_fifo",
        top="fcapz_async_fifo",
        sources=(SIM / "xpm_fifo_async_stub.v", RTL / "fcapz_async_fifo.v"),
    ),
    LintTarget(
        name="fcapz_regbus_mux",
        top="fcapz_regbus_mux",
        sources=(RTL / "fcapz_regbus_mux.v",),
    ),
    LintTarget(
        name="fcapz_ela",
        top="fcapz_ela",
        sources=ELA_CORE,
    ),
    LintTarget(
        name="fcapz_ela_axi",
        top="fcapz_ela_axi",
        sources=ELA_AXI_SOURCES,
    ),
    LintTarget(
        name="fcapz_ela_axi_lock",
        top="fcapz_ela_axi",
        sources=ELA_AXI_SOURCES,
        extra_flags=("-GLOCK_EN=1", "-GSAMPLE_W=40", "-GTIMESTAMP_W=32",
                     "-GNUM_SEGMENTS=4", "-GAXI_ADDR_W=32"),
    ),
    LintTarget(
        name="fcapz_ela_axi_narrow",
        top="fcapz_ela_axi",
        sources=ELA_AXI_SOURCES,
        extra_flags=("-GAXI_ADDR_W=12", "-GUSER1_DATA_EN=0"),
    ),
    LintTarget(
        name="fcapz_eio_axil",
        top="fcapz_eio_axil",
        sources=(
            RTL / "reset_sync.v",
            *EIO_CORE,
            RTL / "fcapz_axil_regbus.v",
            RTL / "fcapz_eio_axil.v",
        ),
    ),
    # Run-length capture: counts on their own lane, and on the timestamp
    # lane with the input pipe and segments.
    LintTarget(
        name="fcapz_ela_rle",
        top="fcapz_ela",
        sources=ELA_CORE,
        extra_flags=("-GRLE_W=8",),
    ),
    LintTarget(
        name="fcapz_ela_rle_ts",
        top="fcapz_ela",
        sources=ELA_CORE,
        extra_flags=("-GRLE_W=16", "-GTIMESTAMP_W=32", "-GINPUT_PIPE=1",
                     "-GNUM_SEGMENTS=4", "-GSAMPLE_W=40"),
    ),
    LintTarget(
        name="fcapz_eio",
        top="fcapz_eio",
        sources=EIO_CORE,
    ),
    LintTarget(
        name="fcapz_axi_mon",
        top="fcapz_axi_mon",
        sources=(*ELA_CORE, RTL / "fcapz_axi_mon.v"),
    ),
    LintTarget(
        name="fcapz_axi_mon_xilinx7",
        top="fcapz_axi_mon_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *ELA_CORE,
            RTL / "jtag_pipe_iface.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_axi_mon_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_axi_mon_intel",
        top="fcapz_axi_mon_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            *ELA_CORE,
            RTL / "jtag_pipe_iface.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_axi_mon_intel.v",
        ),
    ),
    LintTarget(
        name="fcapz_axi_mon_ecp5",
        top="fcapz_axi_mon_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *ELA_CORE,
            RTL / "jtag_pipe_iface.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_axi_mon_ecp5.v",
        ),
    ),
    LintTarget(
        name="fcapz_axi_mon_ecp5_er2",
        top="fcapz_axi_mon_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *ELA_CORE,
            RTL / "jtag_pipe_iface.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_axi_mon_ecp5.v",
        ),
        extra_flags=("-GCTRL_CHAIN=2",),
    ),
    LintTarget(
        name="fcapz_axi_mon_polarfire",
        top="fcapz_axi_mon_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *ELA_CORE,
            RTL / "jtag_pipe_iface.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_axi_mon_polarfire.v",
        ),
    ),
    LintTarget(
        name="fcapz_axi_mon_efinix",
        top="fcapz_axi_mon_efinix",
        sources=(
            *ELA_CORE,
            RTL / "jtag_pipe_iface.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_efinix.v",
            RTL / "fcapz_axi_mon_efinix.v",
        ),
    ),
    LintTarget(
        name="fcapz_axi_mon_gowin",
        top="fcapz_axi_mon_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            *ELA_CORE,
            RTL / "dff_sync.v",
            RTL / "dff_reg_sync.v",
            RTL / "jtag_reg_iface_gowin.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_axi_mon_gowin.v",
        ),
    ),
    LintTarget(
        name="fcapz_axi_mon_gowin_er2",
        top="fcapz_axi_mon_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            *ELA_CORE,
            RTL / "dff_sync.v",
            RTL / "dff_reg_sync.v",
            RTL / "jtag_reg_iface_gowin.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_axi_mon_gowin.v",
        ),
        extra_flags=("-GCTRL_CHAIN=2",),
    ),
    LintTarget(
        name="fcapz_ejtagaxi",
        top="fcapz_ejtagaxi",
        sources=EJTAG_AXI_CORE,
    ),
    LintTarget(
        name="fcapz_ejtaguart",
        top="fcapz_ejtaguart",
        sources=EJTAG_UART_CORE,
    ),
    LintTarget(
        name="fcapz_tap_bridge",
        top="fcapz_tap_bridge",
        sources=(RTL / "fcapz_tap_bridge.v",),
    ),
    # Both ends of MAX_DR_BITS: the byte shift of a one-byte buffer, and a
    # 65,536-bit buffer whose bit-shift counter is wider than scan_width.
    LintTarget(
        name="fcapz_tap_bridge_dr8",
        top="fcapz_tap_bridge",
        sources=(RTL / "fcapz_tap_bridge.v",),
        extra_flags=("-GMAX_DR_BITS=8",),
    ),
    LintTarget(
        name="fcapz_tap_bridge_dr65535",
        top="fcapz_tap_bridge",
        sources=(RTL / "fcapz_tap_bridge.v",),
        # A 64 Ki-bit buffer is the point of this target, so its 64 Ki-bit
        # replications are intended (WIDTHCONCAT flags any over 8 Ki; the
        # --replication-limit option is newer than the CI Verilator), and the
        # width check against MAX_DR_BITS is constant-true at the 16-bit maximum.
        extra_flags=(
            "-GMAX_DR_BITS=65535",
            "-Wno-WIDTHCONCAT",
            "-Wno-CMPCONST",
        ),
    ),
    LintTarget(
        name="fcapz_uart_tap",
        top="fcapz_uart_tap",
        sources=(RTL / "fcapz_tap_bridge.v", RTL / "fcapz_uart_tap.v"),
    ),
    LintTarget(
        name="fcapz_spi_reg_iface",
        top="fcapz_spi_reg_iface",
        sources=(RTL / "fcapz_spi_reg_iface.v",),
    ),
    LintTarget(
        name="fcapz_udp_reg_iface",
        top="fcapz_udp_reg_iface",
        sources=(RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"),
    ),
    LintTarget(
        name="fcapz_udp_reg_iface_w1",
        top="fcapz_udp_reg_iface",
        sources=(RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"),
        extra_flags=("-GWINDOW=1",),
    ),
    LintTarget(
        name="fcapz_udp_reg_iface_w8",
        top="fcapz_udp_reg_iface",
        sources=(RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"),
        extra_flags=("-GWINDOW=8",),
    ),
    LintTarget(
        name="fcapz_udp_reg_iface_nobatch",
        top="fcapz_udp_reg_iface",
        sources=(RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"),
        extra_flags=("-GBATCH_EN=0", "-GSTREAM_EN=0"),
    ),
    LintTarget(
        name="fcapz_udp_tx_frame",
        top="fcapz_udp_tx_frame",
        sources=(RTL / "fcapz_udp_tx_frame.v",),
    ),
    LintTarget(
        name="fcapz_ela_uart",
        top="fcapz_ela_uart",
        sources=(
            *ELA_WRAPPER_SOURCES,
            RTL / "fcapz_tap_bridge.v",
            RTL / "fcapz_uart_tap.v",
            RTL / "fcapz_ela_uart.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny",
        top="fcapz_ela_tiny",
        sources=(RTL / "dpram.v", RTL / "fcapz_ela_tiny.v"),
    ),
    LintTarget(
        name="fcapz_ela_tiny_w32",
        top="fcapz_ela_tiny",
        sources=(RTL / "dpram.v", RTL / "fcapz_ela_tiny.v"),
        extra_flags=("-GSAMPLE_W=32", "-GDEPTH=4", "-GSTARTUP_ARM=1"),
    ),
    LintTarget(
        name="fcapz_ela_tiny_uart",
        top="fcapz_ela_tiny_uart",
        sources=(
            RTL / "reset_sync.v",
            RTL / "dpram.v",
            RTL / "jtag_reg_iface.v",
            RTL / "fcapz_ela_tiny.v",
            RTL / "fcapz_tap_bridge.v",
            RTL / "fcapz_uart_tap.v",
            RTL / "fcapz_ela_tiny_uart.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_xilinx7",
        top="fcapz_ela_tiny_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_tiny_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_xilinx7_two_chain",
        top="fcapz_ela_tiny_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_tiny_xilinx7.v",
        ),
        extra_flags=("-GSINGLE_CHAIN_BURST=0", "-GSAMPLE_W=32", "-GDEPTH=8192"),
    ),
    LintTarget(
        name="fcapz_ela_tiny_xilinx7_no_burst",
        top="fcapz_ela_tiny_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_tiny_xilinx7.v",
        ),
        extra_flags=("-GSINGLE_CHAIN_BURST=0", "-GBURST_EN=0", "-GSAMPLE_W=1", "-GDEPTH=4"),
    ),
    LintTarget(
        name="fcapz_ela_tiny_xilinxus",
        top="fcapz_ela_tiny_xilinxus",
        sources=(
            SIM / "bscane2_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_tiny_xilinx7.v",
            RTL / "fcapz_ela_tiny_xilinxus.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_intel",
        top="fcapz_ela_tiny_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_ela_tiny_intel.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_ecp5",
        top="fcapz_ela_tiny_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_ela_tiny_ecp5.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_ecp5_no_burst",
        top="fcapz_ela_tiny_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_ela_tiny_ecp5.v",
        ),
        extra_flags=("-GBURST_EN=0", "-GCTRL_CHAIN=2"),
    ),
    LintTarget(
        name="fcapz_ela_tiny_gowin",
        top="fcapz_ela_tiny_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_ela_tiny_gowin.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_efinix",
        top="fcapz_ela_tiny_efinix",
        sources=(
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_efinix.v",
            RTL / "fcapz_ela_tiny_efinix.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_polarfire",
        top="fcapz_ela_tiny_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_ela_tiny_polarfire.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_tiny_polarfire_two_chain",
        top="fcapz_ela_tiny_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *TINY_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_ela_tiny_polarfire.v",
        ),
        extra_flags=("-GSINGLE_CHAIN_BURST=0", "-GSTARTUP_ARM=1"),
    ),
    LintTarget(
        name="jtag_tap_xilinx7",
        top="jtag_tap_xilinx7",
        sources=(SIM / "bscane2_stub.v", RTL / "jtag_tap" / "jtag_tap_xilinx7.v"),
    ),
    LintTarget(
        name="jtag_tap_xilinxus",
        top="jtag_tap_xilinxus",
        sources=(SIM / "bscane2_stub.v", RTL / "jtag_tap" / "jtag_tap_xilinxus.v"),
    ),
    LintTarget(
        name="jtag_tap_polarfire",
        top="jtag_tap_polarfire",
        sources=(SIM / "ujtag_stub.v", RTL / "jtag_tap" / "jtag_tap_polarfire.v"),
    ),
    LintTarget(
        name="jtag_tap_gowin",
        top="jtag_tap_gowin",
        sources=(SIM / "gw_jtag_stub.v", RTL / "jtag_tap" / "jtag_tap_gowin.v"),
    ),
    LintTarget(
        name="jtag_tap_ecp5",
        top="jtag_tap_ecp5",
        sources=(SIM / "jtagg_stub.v", RTL / "jtag_tap" / "jtag_tap_ecp5.v"),
    ),
    LintTarget(
        name="jtag_tap_intel",
        top="jtag_tap_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            RTL / "jtag_tap" / "jtag_tap_intel.v",
        ),
    ),
    LintTarget(
        # Efinix JTAG User TAP is an Interface Designer block (top-level ports),
        # not an RTL primitive, so the adapter needs no simulation stub.
        name="jtag_tap_efinix",
        top="jtag_tap_efinix",
        sources=(RTL / "jtag_tap" / "jtag_tap_efinix.v",),
    ),
    LintTarget(
        name="fcapz_ela_xilinx7",
        top="fcapz_ela_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_xilinx7.v",
        ),
    ),
    # Run counts on the single-chain burst lane of a core without timestamps.
    LintTarget(
        name="fcapz_ela_xilinx7_rle",
        top="fcapz_ela_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_xilinx7.v",
        ),
        extra_flags=("-GRLE_W=8",),
    ),
    LintTarget(
        name="fcapz_debug_multi_core",
        top="fcapz_debug_multi_core",
        sources=DEBUG_MULTI_CORE_SOURCES,
    ),
    LintTarget(
        name="fcapz_debug_multi",
        top="fcapz_debug_multi",
        sources=DEBUG_MULTI_SOURCES,
    ),
    LintTarget(
        name="fcapz_debug_multi_xilinx7",
        top="fcapz_debug_multi_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_debug_multi_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_xilinxus",
        top="fcapz_debug_multi_xilinxus",
        sources=(
            SIM / "bscane2_stub.v",
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "jtag_tap" / "jtag_tap_xilinxus.v",
            RTL / "fcapz_debug_multi_xilinxus.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_intel",
        top="fcapz_debug_multi_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_debug_multi_intel.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_ecp5",
        top="fcapz_debug_multi_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_debug_multi_ecp5.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_ecp5_er2",
        top="fcapz_debug_multi_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_debug_multi_ecp5.v",
        ),
        extra_flags=("-GCTRL_CHAIN=2",),
    ),
    LintTarget(
        name="fcapz_debug_multi_polarfire",
        top="fcapz_debug_multi_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_debug_multi_polarfire.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_efinix",
        top="fcapz_debug_multi_efinix",
        sources=(
            *DEBUG_MULTI_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_efinix.v",
            RTL / "fcapz_debug_multi_efinix.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_gowin",
        top="fcapz_debug_multi_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            *DEBUG_MULTI_CORE_SOURCES,
            RTL / "jtag_reg_iface_gowin.v",
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_debug_multi_gowin.v",
        ),
    ),
    LintTarget(
        name="fcapz_debug_multi_gowin_er2",
        top="fcapz_debug_multi_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            *DEBUG_MULTI_CORE_SOURCES,
            RTL / "jtag_reg_iface_gowin.v",
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_debug_multi_gowin.v",
        ),
        extra_flags=("-GCTRL_CHAIN=2",),
    ),
    LintTarget(
        name="lint_eio_en_xilinx7",
        top="lint_eio_en_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ela_xilinx7.v",
            SIM / "lint_eio_en_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_eio_xilinx7",
        top="fcapz_eio_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            *JTAG_REG_SOURCES,
            *EIO_CORE,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_eio_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_ejtagaxi_xilinx7",
        top="fcapz_ejtagaxi_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            SIM / "xpm_fifo_async_stub.v",
            *EJTAG_AXI_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ejtagaxi_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_ejtaguart_xilinx7",
        top="fcapz_ejtaguart_xilinx7",
        sources=(
            SIM / "bscane2_stub.v",
            SIM / "xpm_fifo_async_stub.v",
            *EJTAG_UART_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinx7.v",
            RTL / "fcapz_ejtaguart_xilinx7.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_xilinxus",
        top="fcapz_ela_xilinxus",
        sources=(
            SIM / "bscane2_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinxus.v",
            RTL / "fcapz_ela_xilinxus.v",
        ),
    ),
    LintTarget(
        name="fcapz_eio_xilinxus",
        top="fcapz_eio_xilinxus",
        sources=(
            SIM / "bscane2_stub.v",
            *JTAG_REG_SOURCES,
            *EIO_CORE,
            RTL / "jtag_tap" / "jtag_tap_xilinxus.v",
            RTL / "fcapz_eio_xilinxus.v",
        ),
    ),
    LintTarget(
        name="fcapz_ejtagaxi_xilinxus",
        top="fcapz_ejtagaxi_xilinxus",
        sources=(
            SIM / "bscane2_stub.v",
            SIM / "xpm_fifo_async_stub.v",
            *EJTAG_AXI_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinxus.v",
            RTL / "fcapz_ejtagaxi_xilinxus.v",
        ),
    ),
    LintTarget(
        name="fcapz_ejtaguart_xilinxus",
        top="fcapz_ejtaguart_xilinxus",
        sources=(
            SIM / "bscane2_stub.v",
            SIM / "xpm_fifo_async_stub.v",
            *EJTAG_UART_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_xilinxus.v",
            RTL / "fcapz_ejtaguart_xilinxus.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_polarfire",
        top="fcapz_ela_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_ela_polarfire.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_polarfire_eio",
        top="fcapz_ela_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_ela_polarfire.v",
        ),
        # Shared-chain EIO on USER1 (the only way to combine ELA + EIO, since
        # a PolarFire device has one UJTAG).
        extra_flags=("-GEIO_EN=1", "-GEIO_IN_W=2", "-GEIO_OUT_W=6"),
    ),
    LintTarget(
        name="fcapz_ela_polarfire_two_chain_full",
        top="fcapz_ela_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_ela_polarfire.v",
        ),
        # USER2 burst engine with every optional ELA feature switched on.
        extra_flags=(
            "-GSINGLE_CHAIN_BURST=0", "-GDECIM_EN=1", "-GEXT_TRIG_EN=1",
            "-GTIMESTAMP_W=32", "-GNUM_SEGMENTS=4", "-GPROBE_MUX_W=32",
            "-GSTOR_QUAL=1", "-GTRIG_STAGES=4", "-GREL_COMPARE=1",
            "-GDEFAULT_TRIG_EXT=1",
        ),
    ),
    LintTarget(
        name="fcapz_ela_polarfire_no_burst",
        top="fcapz_ela_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_ela_polarfire.v",
        ),
        extra_flags=("-GSINGLE_CHAIN_BURST=0", "-GBURST_EN=0"),
    ),
    LintTarget(
        name="fcapz_eio_polarfire",
        top="fcapz_eio_polarfire",
        sources=(
            SIM / "ujtag_stub.v",
            *JTAG_REG_SOURCES,
            *EIO_CORE,
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_eio_polarfire.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_gowin",
        top="fcapz_ela_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            RTL / "reset_sync.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_ela.v",
            RTL / "jtag_reg_iface.v",
            RTL / "jtag_burst_read.v",
            RTL / "fcapz_eio.v",
            RTL / "fcapz_regbus_mux.v",
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_ela_gowin.v",
        ),
    ),
    LintTarget(
        name="fcapz_eio_gowin",
        top="fcapz_eio_gowin",
        sources=(
            SIM / "gw_jtag_stub.v",
            RTL / "reset_sync.v",
            RTL / "jtag_reg_iface.v",
            RTL / "fcapz_eio.v",
            RTL / "jtag_tap" / "jtag_tap_gowin.v",
            RTL / "fcapz_eio_gowin.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_ecp5",
        top="fcapz_ela_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_pipe_iface.v",
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_ela_ecp5.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_ecp5_eio",
        top="fcapz_ela_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_pipe_iface.v",
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_ela_ecp5.v",
        ),
        extra_flags=("-GEIO_EN=1", "-GEIO_IN_W=8", "-GEIO_OUT_W=8",
                     "-GTIMESTAMP_W=32", "-GCTRL_CHAIN=2"),
    ),
    LintTarget(
        name="fcapz_eio_ecp5",
        top="fcapz_eio_ecp5",
        sources=(
            SIM / "jtagg_stub.v",
            *JTAG_REG_SOURCES,
            *EIO_CORE,
            RTL / "jtag_tap" / "jtag_tap_ecp5.v",
            RTL / "fcapz_eio_ecp5.v",
        ),
    ),
    LintTarget(
        name="fcapz_ela_intel",
        top="fcapz_ela_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            *ELA_CORE,
            RTL / "jtag_reg_iface.v",
            RTL / "jtag_burst_read.v",
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_ela_intel.v",
        ),
    ),
    # Run counts beside timestamps on the USER2 burst reader.
    LintTarget(
        name="fcapz_ela_intel_rle",
        top="fcapz_ela_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            *ELA_CORE,
            RTL / "jtag_reg_iface.v",
            RTL / "jtag_burst_read.v",
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_ela_intel.v",
        ),
        extra_flags=("-GRLE_W=12", "-GTIMESTAMP_W=32"),
    ),
    LintTarget(
        name="fcapz_eio_intel",
        top="fcapz_eio_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            *JTAG_REG_SOURCES,
            *EIO_CORE,
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_eio_intel.v",
        ),
    ),
    LintTarget(
        name="fcapz_ejtagaxi_intel",
        top="fcapz_ejtagaxi_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            SIM / "xpm_fifo_async_stub.v",
            *EJTAG_AXI_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_ejtagaxi_intel.v",
        ),
    ),
    LintTarget(
        name="fcapz_ejtaguart_intel",
        top="fcapz_ejtaguart_intel",
        sources=(
            SIM / "sld_virtual_jtag_stub.v",
            SIM / "xpm_fifo_async_stub.v",
            *EJTAG_UART_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            RTL / "fcapz_ejtaguart_intel.v",
        ),
    ),
    LintTarget(
        # No vendor stub: the JTAG User TAP signals are exposed as wrapper
        # ports (wired to Efinity Interface Designer blocks at the top level).
        name="fcapz_ela_efinix",
        top="fcapz_ela_efinix",
        sources=(
            *ELA_WRAPPER_SOURCES,
            RTL / "jtag_tap" / "jtag_tap_efinix.v",
            RTL / "fcapz_ela_efinix.v",
        ),
    ),
    # Generated SpinalHDL output (axiZero crossbar): we do not control its
    # coding style, and a fully combinational crossbar reliably trips Verilator
    # style warnings (UNOPTFLAT, always-true compares, wide zero slices). Lint
    # it as an elaboration-only check (-Wno-lint) so a botched regen or a broken
    # submodule rename is still caught, without style waivers we cannot own.
    LintTarget(
        name="fcapz_axi_interconnect",
        top="fcapz_axi_interconnect",
        sources=(RTL / "fcapz_axi_interconnect.v",),
        extra_flags=("-Wno-lint",),
    ),
)

COMMON_FLAGS = (
    "--lint-only",
    "-Wall",
    "-Wno-DECLFILENAME",
    "-Wno-GENUNNAMED",
    "-Wno-UNUSEDSIGNAL",
    "-Wno-UNDRIVEN",
    "-Wno-WIDTHTRUNC",
    "-Wno-WIDTHEXPAND",
    "-Wno-UNSIGNED",
    "-Wno-BLKSEQ",
    "-Wno-PINCONNECTEMPTY",
    "-Wno-UNUSEDPARAM",
    "-Wno-SYNCASYNCNET",
)

SV_INCREMENT_RE = re.compile(r"(\+\+|--)")


def verilator_version() -> tuple[int, int] | None:
    result = subprocess.run(
        ["verilator", "--version"],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        return None

    match = re.search(r"Verilator\s+(\d+)\.(\d+)", result.stdout + result.stderr)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def check_verilator_version() -> bool:
    version = verilator_version()
    if version is None:
        print("could not determine Verilator version", file=sys.stderr)
        return False
    if version < (5, 0):
        major, minor = version
        print(
            "Verilator 5.0 or newer is required for this lint flag set "
            f"(found {major}.{minor})",
            file=sys.stderr,
        )
        return False
    return True


def run_cmd(cmd: list[str], label: str, *, expect_ok: bool = True) -> bool:
    print(f"[verilator] {label}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    output = result.stdout + result.stderr
    if output:
        print(output, end="" if output.endswith("\n") else "\n")

    ok = result.returncode == 0
    if ok != expect_ok:
        expectation = "succeed" if expect_ok else "fail"
        print(f"[verilator] FAILED: expected {label} to {expectation}")
        return False
    return True


def iter_linted_v_sources() -> tuple[Path, ...]:
    sources: set[Path] = set()
    for target in TARGETS:
        for src in target.sources:
            if src.suffix == ".v":
                sources.add(src)
    return tuple(sorted(sources))


def strip_comments(line: str, in_block_comment: bool) -> tuple[str, bool]:
    out = []
    i = 0
    while i < len(line):
        if in_block_comment:
            end = line.find("*/", i)
            if end == -1:
                return "".join(out), True
            i = end + 2
            in_block_comment = False
            continue

        line_comment = line.find("//", i)
        block_comment = line.find("/*", i)
        if line_comment == -1 and block_comment == -1:
            out.append(line[i:])
            break
        if line_comment != -1 and (block_comment == -1 or line_comment < block_comment):
            out.append(line[i:line_comment])
            break

        out.append(line[i:block_comment])
        i = block_comment + 2
        in_block_comment = True

    return "".join(out), in_block_comment


def check_verilog2001_loop_increments(sources: tuple[Path, ...] | None = None) -> bool:
    ok = True
    for src in sources if sources is not None else iter_linted_v_sources():
        in_block_comment = False
        for lineno, line in enumerate(src.read_text(encoding="utf-8").splitlines(), 1):
            code, in_block_comment = strip_comments(line, in_block_comment)
            match = SV_INCREMENT_RE.search(code)
            if match:
                print(
                    f"{src.relative_to(ROOT)}:{lineno}: "
                    f"SystemVerilog '{match.group(1)}' is not allowed in .v files; "
                    "use an explicit assignment such as i = i + 1",
                    file=sys.stderr,
                )
                ok = False
    return ok


def command_for(target: LintTarget) -> list[str]:
    return [
        "verilator",
        *COMMON_FLAGS,
        *target.extra_flags,
        "-I" + str(RTL),
        "-I" + str(RTL / "jtag_tap"),
        "--top-module",
        target.top,
        *[str(src) for src in target.sources],
    ]


def run_lint() -> bool:
    ok = check_verilog2001_loop_increments()
    for target in TARGETS:
        if not run_cmd(command_for(target), f"lint {target.name}"):
            ok = False
    return ok


def run_self_test_target(
    target: LintTarget,
    *,
    expected_token: str,
    failure_message: str,
) -> bool:
    cmd = command_for(target)
    print(f"[verilator] self-test {target.name}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    output = result.stdout + result.stderr
    if output:
        print(output, end="" if output.endswith("\n") else "\n")

    if result.returncode == 0 or expected_token not in output:
        print(f"[verilator] FAILED: {failure_message}")
        return False
    return True


def run_self_test() -> bool:
    multidriven_bad = LintTarget(
        name="verilator_multidriven_bad",
        top="verilator_multidriven_bad",
        sources=(SIM / "verilator_multidriven_bad.v",),
    )
    ok = run_self_test_target(
        multidriven_bad,
        expected_token="MULTIDRIVEN",
        failure_message="self-test did not trip MULTIDRIVEN",
    )
    bad_portability = SIM / "verilator_sv_syntax_bad.v"
    if check_verilog2001_loop_increments((bad_portability,)):
        print("[verilator] FAILED: self-test did not reject ++ in .v")
        ok = False
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="also prove Verilator fails intentional strict-lint fixtures",
    )
    args = parser.parse_args()

    if shutil.which("verilator") is None:
        print("verilator not found on PATH", file=sys.stderr)
        sys.exit(127)
    if not check_verilator_version():
        sys.exit(2)

    ok = run_lint()
    if args.self_test:
        ok = run_self_test() and ok

    if not ok:
        sys.exit(1)
    suffix = " and strict-lint self-tests" if args.self_test else ""
    print(f"Verilator RTL lint passed for {len(TARGETS)} target(s){suffix}.")


if __name__ == "__main__":
    main()
