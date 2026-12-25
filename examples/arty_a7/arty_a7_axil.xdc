# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Constraints for arty_a7_axil_top (AXI-attached ELA bring-up).

# ── 100 MHz board oscillator ───────────────────────────────────
set_property -dict {PACKAGE_PIN E3 IOSTANDARD LVCMOS33} [get_ports clk]
create_clock -period 10.000 -name board_clk [get_ports clk]

# ── Buttons (btn[0] = reset) ───────────────────────────────────
set_property -dict {PACKAGE_PIN D9 IOSTANDARD LVCMOS33} [get_ports {btn[0]}]
set_property -dict {PACKAGE_PIN C9 IOSTANDARD LVCMOS33} [get_ports {btn[1]}]
set_property -dict {PACKAGE_PIN B9 IOSTANDARD LVCMOS33} [get_ports {btn[2]}]
set_property -dict {PACKAGE_PIN B8 IOSTANDARD LVCMOS33} [get_ports {btn[3]}]

# ── Status LEDs {irq, trigger, armed, reset} ───────────────────
set_property -dict {PACKAGE_PIN H5  IOSTANDARD LVCMOS33} [get_ports {led[0]}]
set_property -dict {PACKAGE_PIN J5  IOSTANDARD LVCMOS33} [get_ports {led[1]}]
set_property -dict {PACKAGE_PIN T9  IOSTANDARD LVCMOS33} [get_ports {led[2]}]
set_property -dict {PACKAGE_PIN T10 IOSTANDARD LVCMOS33} [get_ports {led[3]}]

# ── BSCANE2 TCK / CDC ──────────────────────────────────────────
# The EJTAG-AXI bridge's BSCANE2 (USER4) drives the JTAG TCK. Declare it as its
# own clock so the bridge's internal CDC false-paths are unambiguous.
create_clock -name tck_bscan -period 100.0 \
    [get_pins -of_objects [get_cells -hierarchical -filter {REF_NAME == BSCANE2}] \
              -filter {REF_PIN_NAME == TCK}]

# ── Multi-clock CDC ────────────────────────────────────────────
# The MMCM generates axi_clk (CLKOUT0, 100 MHz) and sample_clk (CLKOUT1, ~76.9
# MHz) from board_clk. They are genuinely asynchronous to each other and to
# tck_bscan, so declare all three as independent clock groups. The ELA's
# config/arm/reset toggles cross through its 2-flop synchronizers. Its capture
# settings and readback counts cross as multi-bit bundles that must arrive
# before their synchronized toggle: the routes at these clocks are far shorter,
# but the groups mean that nothing checks it. With faster clocks, replace the
# axi/sample group by set_max_delay -datapath_only
# (docs/specs/axi_slave_attach.md). This is what exercises the config-settled
# arm qualifier and coherent reset across real, unrelated clocks on silicon.
set_clock_groups -asynchronous \
    -group [get_clocks -of_objects [get_pins u_mmcm/CLKOUT0]] \
    -group [get_clocks -of_objects [get_pins u_mmcm/CLKOUT1]] \
    -group [get_clocks tck_bscan]
