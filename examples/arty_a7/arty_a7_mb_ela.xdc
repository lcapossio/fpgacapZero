# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Constraints for arty_a7_mb_ela_top (MicroBlaze drives the ELA over AXI).

# ── 100 MHz board oscillator ───────────────────────────────────
set_property -dict {PACKAGE_PIN E3 IOSTANDARD LVCMOS33} [get_ports clk]
create_clock -period 10.000 -name board_clk [get_ports clk]

# ── Buttons (btn[0] = reset) ───────────────────────────────────
set_property -dict {PACKAGE_PIN D9 IOSTANDARD LVCMOS33} [get_ports {btn[0]}]
set_property -dict {PACKAGE_PIN C9 IOSTANDARD LVCMOS33} [get_ports {btn[1]}]
set_property -dict {PACKAGE_PIN B9 IOSTANDARD LVCMOS33} [get_ports {btn[2]}]
set_property -dict {PACKAGE_PIN B8 IOSTANDARD LVCMOS33} [get_ports {btn[3]}]

# ── Status LEDs {mmcm_locked, ela2_irq, ela_irq, axi_rst} ──────
set_property -dict {PACKAGE_PIN H5  IOSTANDARD LVCMOS33} [get_ports {led[0]}]
set_property -dict {PACKAGE_PIN J5  IOSTANDARD LVCMOS33} [get_ports {led[1]}]
set_property -dict {PACKAGE_PIN T9  IOSTANDARD LVCMOS33} [get_ports {led[2]}]
set_property -dict {PACKAGE_PIN T10 IOSTANDARD LVCMOS33} [get_ports {led[3]}]

# ── BSCANE2 TCK / CDC ──────────────────────────────────────────
# Two BSCANE2 primitives share the one physical TCK here: the EJTAG-AXI bridge
# on USER4 and the MicroBlaze MDM on USER3 (inside the block design). One clock
# across both TCK pins keeps the CDC false-paths unambiguous.
create_clock -name tck_bscan -period 100.0 \
    [get_pins -of_objects [get_cells -hierarchical -filter {REF_NAME == BSCANE2}] \
              -filter {REF_PIN_NAME == TCK}]

# ── Multi-clock CDC ────────────────────────────────────────────
# axi_clk (CLKOUT0, 100 MHz) carries the CPU, the crossbar, the EJTAG bridge and
# the ELA's register seam; sample_clk (CLKOUT1, ~76.9 MHz) is the capture domain.
# They are genuinely asynchronous to each other and to tck_bscan. The ELA's
# config/arm/reset toggles cross through its own 2-flop synchronizers.
# The groups leave every crossing untimed, the multi-bit bundles below too.
set_clock_groups -asynchronous \
    -group [get_clocks -of_objects [get_pins u_mmcm/CLKOUT0]] \
    -group [get_clocks -of_objects [get_pins u_mmcm/CLKOUT1]] \
    -group [get_clocks tck_bscan]

# -- ELA multi-bit crossings ------------------------------------------------
# An ARM or RESET write snapshots the capture settings into the ELA's *_hold
# registers in the seam domain, and they do not change again until the next
# ARM or RESET, which the host issues only after STATUS[4] (command in flight)
# clears. The sample side takes them only once the command's toggle has passed
# its two synchronizer flops, so each bit has more than a sample period to
# arrive. The capture's counts and positions come back the same way. The
# routes at these clocks are far shorter, but the clock groups above mean that
# nothing checks it: with faster clocks, replace the axi/sample group by
# set_max_delay -datapath_only (docs/specs/axi_slave_attach.md).
