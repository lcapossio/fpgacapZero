#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Compile and run RTL simulations with iverilog + vvp.

Usage:
    python sim/run_sim.py            # run RTL lint + all testbenches
    python sim/run_sim.py --lint-only
    python sim/run_sim.py --skip-lint
    python sim/run_sim.py fcapz_ela   # run specific testbench
    python sim/run_sim.py fcapz_eio
"""

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RTL  = ROOT / "rtl"
TB   = ROOT / "tb"
SIM  = ROOT / "sim"
EMACZERO = ROOT / "third_party" / "emaczero"
UDP_ETH_SOURCES = [
    EMACZERO / "rtl" / "net" / "net_rx.v",
    EMACZERO / "rtl" / "net" / "icmp_echo.v",
    EMACZERO / "fpga" / "arty_a7" / "rtl" / "arp_responder.v",
    EMACZERO / "fpga" / "arty_a7" / "rtl" / "arty_tx_arbiter.v",
    EMACZERO / "fpga" / "arty_a7" / "rtl" / "test_sequencer.v",
    ROOT / "rtl" / "fcapz_udp_reg_iface.v", ROOT / "rtl" / "fcapz_udp_tx_frame.v",
    ROOT / "rtl" / "dpram.v", ROOT / "rtl" / "reset_sync.v", ROOT / "rtl" / "fcapz_hub_reset.v",
    ROOT / "rtl" / "fcapz_debug_multi_core.v", ROOT / "rtl" / "fcapz_ela.v",
    ROOT / "rtl" / "fcapz_eio.v", ROOT / "rtl" / "fcapz_core_manager.v",
    ROOT / "rtl" / "trig_compare.v",
]

# Each entry: (tb_file, [rtl_sources]), and optionally {testbench parameter: value}
TESTBENCHES = {
    "trig_compare": (
        TB / "trig_compare_tb.sv",
        [
            RTL / "trig_compare.v",
        ],
    ),
    "fcapz_ela": (
        TB / "fcapz_ela_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
        ],
    ),
    "fcapz_ela_bug_probe": (
        TB / "fcapz_ela_bug_probe_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
        ],
    ),
    "fcapz_ela_config_matrix": (
        TB / "fcapz_ela_config_matrix_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
        ],
    ),
    "jtag_burst_read": (
        TB / "jtag_burst_read_tb.sv",
        [
            RTL / "jtag_burst_read.v",
        ],
    ),
    "jtag_pipe_iface": (
        TB / "jtag_pipe_iface_tb.sv",
        [
            RTL / "jtag_pipe_iface.v",
        ],
    ),
    "fcapz_ela_xilinx7_single_chain": (
        TB / "fcapz_ela_xilinx7_single_chain_tb.sv",
        [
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
        ],
    ),
    "fcapz_ela_polarfire": (
        TB / "fcapz_ela_polarfire_tb.sv",
        [
            SIM / "ujtag_stub.v",
            RTL / "reset_sync.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_ela.v",
            RTL / "jtag_pipe_iface.v",
            RTL / "jtag_reg_iface.v",
            RTL / "jtag_burst_read.v",
            RTL / "jtag_tap" / "jtag_tap_polarfire.v",
            RTL / "fcapz_eio.v",
            RTL / "fcapz_regbus_mux.v",
            RTL / "fcapz_ela_polarfire.v",
        ],
    ),
    "fcapz_eio": (
        TB / "fcapz_eio_tb.sv",
        [
            RTL / "fcapz_eio.v",
        ],
    ),
    "fcapz_udp_reg_iface": (
        TB / "fcapz_udp_reg_iface_tb.sv",
        [RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"],
    ),
    "fcapz_udp_reg_iface_rdwait3": (
        TB / "fcapz_udp_reg_iface_tb.sv",
        [RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"],
        {"RD_WAIT": 3},
    ),
    "fcapz_udp_reg_iface_w1": (
        TB / "fcapz_udp_reg_iface_tb.sv",
        [RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"],
        {"WINDOW": 1},
    ),
    "fcapz_udp_reg_iface_w8": (
        TB / "fcapz_udp_reg_iface_tb.sv",
        [RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"],
        {"WINDOW": 8},
    ),
    "fcapz_udp_reg_iface_nopacked": (
        TB / "fcapz_udp_reg_iface_tb.sv",
        [RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"],
        {"PACKED_EN": 0},
    ),
    "fcapz_udp_reg_iface_nobatch": (
        TB / "fcapz_udp_reg_iface_tb.sv",
        [RTL / "fcapz_udp_reg_iface.v", RTL / "dpram.v"],
        {"BATCH_EN": 0, "STREAM_EN": 0},
    ),
    "fcapz_udp_eth": (
        TB / "fcapz_udp_eth_tb.sv",
        UDP_ETH_SOURCES,
        {"SEQ_LINK": 1},
    ),
    "fcapz_udp_eth_nolink": (
        TB / "fcapz_udp_eth_tb.sv",
        UDP_ETH_SOURCES,
        {"SEQ_LINK": 0},
    ),
    "fcapz_ela_wrapper_ports": (
        TB / "fcapz_ela_wrapper_ports_tb.sv",
        [
            RTL / "fcapz_ela_uart.v",
            RTL / "fcapz_ela_efinix.v",
            RTL / "jtag_tap" / "jtag_tap_efinix.v",
            RTL / "fcapz_ela_intel.v",
            RTL / "jtag_tap" / "jtag_tap_intel.v",
            SIM / "sld_virtual_jtag_stub.v",
            RTL / "fcapz_uart_tap.v",
            RTL / "fcapz_tap_bridge.v",
            RTL / "jtag_reg_iface.v",
            RTL / "jtag_burst_read.v",
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
        ],
    ),
    "fcapz_uart_tap": (
        TB / "fcapz_uart_tap_tb.sv",
        [
            RTL / "fcapz_uart_tap.v",
            RTL / "fcapz_tap_bridge.v",
            RTL / "jtag_reg_iface.v",
        ],
    ),
    "fcapz_uart_tap_timeout": (
        TB / "fcapz_uart_tap_timeout_tb.sv",
        [
            RTL / "fcapz_uart_tap.v",
            RTL / "fcapz_tap_bridge.v",
        ],
    ),
    "fcapz_spi_reg_iface": (
        TB / "fcapz_spi_reg_iface_tb.sv",
        [
            RTL / "fcapz_spi_reg_iface.v",
            RTL / "reset_sync.v",
            RTL / "fcapz_hub_reset.v",
            RTL / "fcapz_core_manager.v",
            RTL / "fcapz_debug_multi_core.v",
            RTL / "fcapz_regbus_mux.v",
            RTL / "fcapz_ela.v",
            RTL / "fcapz_eio.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
        ],
    ),
    "fcapz_core_manager": (
        TB / "fcapz_core_manager_tb.sv",
        [
            RTL / "fcapz_core_manager.v",
        ],
    ),
    "fcapz_debug_multi_reset": (
        TB / "fcapz_debug_multi_reset_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_ela.v",
            RTL / "fcapz_eio.v",
            RTL / "fcapz_core_manager.v",
            RTL / "fcapz_axi_mon.v",
            RTL / "fcapz_debug_multi_core.v",
        ],
    ),
    "fcapz_core_manager_legacy_burst": (
        TB / "fcapz_core_manager_legacy_burst_tb.sv",
        [
            TB / "legacy" / "fcapz_core_manager_pre_burst_start.v",
            RTL / "fcapz_core_manager.v",
            RTL / "jtag_pipe_iface.v",
            RTL / "jtag_burst_read.v",
        ],
    ),
    "fcapz_core_manager_select_after_burst": (
        TB / "fcapz_core_manager_select_after_burst_tb.sv",
        [
            RTL / "fcapz_core_manager.v",
            TB / "legacy" / "fcapz_core_manager_pre_burst_start.v",
            RTL / "jtag_pipe_iface.v",
            TB / "legacy" / "jtag_pipe_iface_pre_cmd_preload_end.v",
        ],
    ),
    "chan_mux": (
        TB / "chan_mux_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
        ],
    ),
    "fcapz_axi_interconnect": (
        TB / "fcapz_axi_interconnect_tb.sv",
        [
            TB / "axi4_test_slave.v",
            RTL / "fcapz_axi_interconnect.v",
        ],
    ),
    "fcapz_bridge_discovery": (
        TB / "fcapz_bridge_discovery_tb.sv",
        [
            TB / "axi4_test_slave.v",
            RTL / "fcapz_ejtagaxi.v",
            RTL / "fcapz_ejtaguart.v",
            RTL / "fcapz_async_fifo.v",
            TB / "xpm_fifo_async_stub.v",
        ],
    ),
    "fcapz_axil_regbus_slots": (
        TB / "fcapz_axil_regbus_slots_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_axil_regbus.v",
        ],
    ),
    "fcapz_eio_axil": (
        TB / "fcapz_eio_axil_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_axil_regbus.v",
            RTL / "fcapz_eio.v",
            RTL / "fcapz_eio_axil.v",
        ],
    ),
    "arty_a7_axi_route": (
        TB / "arty_a7_axi_route_tb.sv",
        [ROOT / "examples" / "arty_a7" / "arty_a7_axi_route.v"],
    ),
    "arty_a7_ela_dma": (
        TB / "arty_a7_ela_dma_tb.sv",
        [ROOT / "examples" / "arty_a7" / "arty_a7_ela_dma.v"],
    ),
    "fcapz_axil_regbus": (
        TB / "fcapz_axil_regbus_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_axil_regbus.v",
        ],
    ),
    # A core whose DATA window answers one cycle later.
    "fcapz_axil_regbus_rd_pipe": (
        TB / "fcapz_axil_regbus_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_axil_regbus.v",
        ],
        {"RD_PIPE": 1},
    ),
    "fcapz_axi_guard": (
        TB / "fcapz_axi_guard_tb.sv",
        [
            RTL / "fcapz_axil_regbus.v",
            ROOT / "examples" / "arty_a7" / "fcapz_axi_guard.v",
            ROOT / "examples" / "arty_a7" / "fcapz_axi_mailbox.v",
        ],
    ),
    "fcapz_ela_axi_lock": (
        TB / "fcapz_ela_axi_lock_tb.sv",
        [
            ROOT / "examples" / "arty_a7" / "fcapz_axi_guard.v",
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_axil_regbus.v",
            RTL / "fcapz_seam_lock.v",
            RTL / "fcapz_ela_axi.v",
        ],
    ),
    # Advisory ownership lock on the seam, both LOCK_EN branches.
    "fcapz_seam_lock": (
        TB / "fcapz_seam_lock_tb.sv",
        [
            RTL / "fcapz_seam_lock.v",
        ],
    ),
    "fcapz_ela_axi": (
        TB / "fcapz_ela_axi_tb.sv",
        [
            RTL / "reset_sync.v",
            RTL / "fcapz_ela.v",
            RTL / "dpram.v",
            RTL / "trig_compare.v",
            RTL / "fcapz_axil_regbus.v",
            RTL / "fcapz_seam_lock.v",
            RTL / "fcapz_ela_axi.v",
        ],
    ),
}

DEFAULT_TESTBENCHES = [
    "fcapz_axil_regbus",
    "fcapz_axil_regbus_rd_pipe",
    "fcapz_eio_axil",
    "arty_a7_axi_route",
    "arty_a7_ela_dma",
    "fcapz_axi_guard",
    "fcapz_seam_lock",
    "fcapz_ela_axi_lock",
    "fcapz_axil_regbus_slots",
    "fcapz_ela_axi",
    "trig_compare",
    "fcapz_ela",
    "fcapz_ela_bug_probe",
    "fcapz_ela_config_matrix",
    "jtag_burst_read",
    "jtag_pipe_iface",
    "fcapz_ela_xilinx7_single_chain",
    "fcapz_ela_polarfire",
    "fcapz_eio",
    "fcapz_uart_tap",
    "fcapz_uart_tap_timeout",
    "fcapz_spi_reg_iface",
    "fcapz_udp_reg_iface",
    "fcapz_udp_reg_iface_rdwait3",
    "fcapz_udp_reg_iface_w1",
    "fcapz_udp_reg_iface_w8",
    "fcapz_udp_reg_iface_nopacked",
    "fcapz_udp_eth",
    "fcapz_udp_eth_nolink",
    "fcapz_ela_wrapper_ports",
    "fcapz_core_manager",
    "fcapz_debug_multi_reset",
    "fcapz_core_manager_legacy_burst",
    "fcapz_core_manager_select_after_burst",
    "chan_mux",
    "fcapz_axi_interconnect",
    "fcapz_bridge_discovery",
]

LINT_TARGETS = [
    RTL / "fcapz_axil_regbus.v",
    RTL / "fcapz_ela_axi.v",
    RTL / "fcapz_spi_reg_iface.v",
    RTL / "fcapz_udp_reg_iface.v",
    RTL / "fcapz_udp_tx_frame.v",
    RTL / "dpram.v",
    RTL / "reset_sync.v",
    RTL / "dff_reg_sync.v",
    RTL / "dff_sync.v",
    RTL / "trig_compare.v",
    RTL / "jtag_reg_iface.v",
    RTL / "jtag_burst_read.v",
    RTL / "jtag_pipe_iface.v",
    RTL / "fcapz_async_fifo.v",
    RTL / "fcapz_ela.v",
    RTL / "fcapz_ela_xilinx7.v",
    RTL / "fcapz_core_manager.v",
    RTL / "fcapz_axi_interconnect.v",
    RTL / "fcapz_axi_mon.v",
    RTL / "fcapz_debug_multi_core.v",
    RTL / "fcapz_hub_reset.v",
    RTL / "fcapz_debug_multi.v",
    RTL / "fcapz_debug_multi_xilinx7.v",
    RTL / "fcapz_debug_multi_xilinxus.v",
    # Intel (sld_virtual_jtag) -- requires sld_virtual_jtag_stub.
    RTL / "fcapz_debug_multi_intel.v",
    # ECP5 (JTAGG), PolarFire (UJTAG), Efinix (User TAP ports) and Gowin
    # (GW_JTAG, register-only) hubs -- the primitives come from LINT_STUBS.
    RTL / "fcapz_debug_multi_ecp5.v",
    RTL / "fcapz_debug_multi_polarfire.v",
    RTL / "fcapz_debug_multi_efinix.v",
    RTL / "fcapz_debug_multi_gowin.v",
    RTL / "fcapz_eio.v",
    RTL / "fcapz_eio_xilinx7.v",
    RTL / "fcapz_ejtagaxi.v",
    RTL / "fcapz_ejtagaxi_xilinx7.v",
    RTL / "fcapz_ejtaguart.v",
    RTL / "fcapz_ejtaguart_xilinx7.v",
    RTL / "jtag_tap" / "jtag_tap_xilinxus.v",
    RTL / "fcapz_ela_xilinxus.v",
    RTL / "fcapz_eio_xilinxus.v",
    RTL / "fcapz_ejtagaxi_xilinxus.v",
    RTL / "fcapz_ejtaguart_xilinxus.v",
    # Microchip PolarFire (UJTAG) — requires ujtag_stub.
    RTL / "jtag_tap" / "jtag_tap_polarfire.v",
    RTL / "fcapz_ela_polarfire.v",
    RTL / "fcapz_eio_polarfire.v",
    # Gowin (GW_JTAG) -- requires gw_jtag_stub.
    RTL / "jtag_tap" / "jtag_tap_gowin.v",
    RTL / "fcapz_ela_gowin.v",
    RTL / "fcapz_eio_gowin.v",
    # Harness that instantiates fcapz_ela_xilinx7 with EIO_EN=1 so the
    # g_shared generate branch is elaborated (default EIO_EN=0 lint
    # would dead-code-eliminate it).
    SIM / "lint_eio_en_xilinx7.v",
    # Heterogeneous managed ELA/EIO wrapper shape: per-slot widths, depths,
    # timestamps, clocks, and EIO widths.
    SIM / "lint_debug_multi_hetero_xilinx7.v",
    # EIO-only manager shape catches NUM_ELAS=0 elaboration and zero-width
    # replication issues.
    SIM / "lint_debug_multi_eio_only_xilinx7.v",
]

LINT_STUBS = [
    SIM / "bscane2_stub.v",
    SIM / "xpm_fifo_async_stub.v",
    SIM / "ujtag_stub.v",
    SIM / "gw_jtag_stub.v",
    SIM / "jtagg_stub.v",
    SIM / "sld_virtual_jtag_stub.v",
]


def run_cmd(cmd: list[str], label: str) -> bool:
    """Run a command, return True on success."""
    print(f"[sim] {label}: {' '.join(str(c) for c in cmd)}", flush=True)
    result = subprocess.run(cmd, text=True)
    if result.returncode != 0:
        print(f"[sim] FAILED: {label}")
        return False
    return True


# Testbenches that read vectors written by a generator script: the script,
# run as ``python SCRIPT OUT [ARGS]`` before the simulation, and passed as
# +vectors=OUT.
TB_VECTORS = {
    "fcapz_udp_reg_iface": (TB / "gen_udp_reg_vectors.py",),
    "fcapz_udp_reg_iface_rdwait3": (TB / "gen_udp_reg_vectors.py",),
    "fcapz_udp_reg_iface_w1": (TB / "gen_udp_reg_vectors.py", "--window", "1"),
    "fcapz_udp_reg_iface_w8": (TB / "gen_udp_reg_vectors.py", "--window", "8"),
    "fcapz_udp_reg_iface_nopacked": (TB / "gen_udp_reg_vectors.py", "--no-packed"),
    "fcapz_udp_reg_iface_nobatch": (TB / "gen_udp_reg_vectors.py", "--no-batch",
                                    "--no-stream"),
    "fcapz_udp_eth": (TB / "gen_udp_eth_vectors.py",),
    "fcapz_udp_eth_nolink": (TB / "gen_udp_eth_vectors.py",),
}


def run_tb(name: str) -> bool:
    tb_file, rtl_sources, *extra = TESTBENCHES[name]
    params = extra[0] if extra else {}
    out_vvp = SIM / f"{name}_tb.vvp"
    missing = [s for s in rtl_sources if not s.exists() and EMACZERO in s.parents]
    if missing:
        print(f"SKIP {name}: needs the emacZero submodule "
              "(git submodule update --init --checkout third_party/emaczero)")
        return True
    plusargs = []
    if name in TB_VECTORS:
        vectors = SIM / f"{name}_vectors.hex"
        script, *gen_args = TB_VECTORS[name]
        if not run_cmd([sys.executable, str(script), str(vectors), *gen_args],
                       f"vectors {name}"):
            return False
        plusargs.append(f"+vectors={vectors.as_posix()}")

    # -I rtl makes `include "fcapz_version.vh"` resolvable in any RTL or
    # testbench source.  The header is auto-generated by
    # tools/sync_version.py from the canonical VERSION file at the repo
    # root, so simulation, RTL elaboration, and the Python package
    # version all share the same number.
    ok = run_cmd(
        ["iverilog", "-g2012", "-Wall",
         "-I", str(RTL),
         *(f"-P{tb_file.stem}.{key}={value}" for key, value in params.items()),
         "-o", str(out_vvp),
         str(tb_file), *[str(s) for s in rtl_sources]],
        f"compile {name}",
    )
    if not ok:
        return False

    return run_cmd(["vvp", str(out_vvp), *plusargs], f"simulate {name}")


def run_rtl_lint() -> bool:
    out_vvp = SIM / "_lint.vvp"
    common = [
        "iverilog",
        "-Wall",
        "-g2001",
        "-I",
        str(RTL),
        "-y",
        str(RTL),
        "-y",
        str(RTL / "jtag_tap"),
        "-y",
        str(SIM),
        "-o",
        str(out_vvp),
    ]

    ok = True
    for src in LINT_TARGETS:
        cmd = [*common, *[str(s) for s in LINT_STUBS], str(src)]
        if not run_cmd(cmd, f"lint {src.relative_to(ROOT)}"):
            ok = False
    return ok


def main() -> None:
    SIM.mkdir(parents=True, exist_ok=True)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("testbench", nargs="*", help="testbench name(s) to run")
    parser.add_argument(
        "--lint-only",
        action="store_true",
        help="run iverilog -Wall RTL elaboration lint and skip simulations",
    )
    parser.add_argument(
        "--skip-lint",
        action="store_true",
        help="skip iverilog -Wall RTL elaboration lint before simulations",
    )
    args = parser.parse_args()

    if args.lint_only and args.skip_lint:
        parser.error("--lint-only and --skip-lint are mutually exclusive")

    if not args.skip_lint:
        if not run_rtl_lint():
            sys.exit(1)
    if args.lint_only:
        print(f"\n{'='*60}")
        print(f"RTL lint passed for {len(LINT_TARGETS)} target(s).")
        return

    requested = args.testbench
    if requested:
        unknown = [n for n in requested if n not in TESTBENCHES]
        if unknown:
            print(f"Unknown testbench(es): {unknown}")
            print(f"Available: {list(TESTBENCHES)}")
            sys.exit(1)
        targets = requested
    else:
        targets = DEFAULT_TESTBENCHES

    failures = []
    for name in targets:
        print(f"\n{'='*60}")
        print(f" Running: {name}_tb")
        print(f"{'='*60}")
        if not run_tb(name):
            failures.append(name)

    print(f"\n{'='*60}")
    if failures:
        print(f"FAILED: {failures}")
        sys.exit(1)
    else:
        print(f"All {len(targets)} testbench(es) passed.")


if __name__ == "__main__":
    main()
