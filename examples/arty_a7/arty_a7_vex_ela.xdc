# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Constraints for arty_a7_vex_ela_top (VexRiscv drives two ELAs over AXI).
#
# Pin-for-pin and timing-for-timing the same as arty_a7_mb_ela.xdc -- the two
# designs share a port list and a clocking topology, so a separate file exists
# only because the BSCANE2 comment differs (see below). Everything here selects
# objects by property, not by instance path, so nothing depends on which CPU
# subsystem is inside.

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
# Unlike the MicroBlaze build there is exactly ONE BSCANE2 here: the EJTAG-AXI
# bridge on USER4. VexRiscv needs no MDM, so there is no second debug primitive
# on USER3. The query is written the same way regardless -- it collects whatever
# BSCANE2 primitives the design instantiates and constrains their shared
# physical TCK, which keeps the CDC false-paths unambiguous either way.
create_clock -name tck_bscan -period 100.0 \
    [get_pins -of_objects [get_cells -hierarchical -filter {REF_NAME == BSCANE2}] \
              -filter {REF_PIN_NAME == TCK}]

# ── Multi-clock CDC ────────────────────────────────────────────
# axi_clk (CLKOUT0, 100 MHz) carries the CPU, the interconnect, the demux, the
# EJTAG bridge and the ELA's register seam; sample_clk (CLKOUT1, ~76.9 MHz) is
# the capture domain. They are genuinely asynchronous to each other and to
# tck_bscan. The ELA's config/arm/reset toggles cross through its own 2-flop
# synchronizers.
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
