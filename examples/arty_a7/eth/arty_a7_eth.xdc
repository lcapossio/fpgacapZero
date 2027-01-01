# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Added to emacZero's Arty constraints (third_party/emaczero/fpga/arty_a7/
# constraints/arty_a7.xdc), which place the pins and declare sys_clk and the
# two MII clocks.

# The ELA's 125 MHz sample clock comes from sys_clk through a PLL, so Vivado
# would time the crossings as one synchronous pair.  The cores synchronise
# them; only their delay is limited.
set sys    [get_clocks sys_clk]
set sample [get_clocks -of_objects [get_pins u_pll/CLKOUT0]]
set_max_delay -datapath_only -from $sys    -to $sample 8.0
set_max_delay -datapath_only -from $sample -to $sys    8.0

set_false_path -to [get_ports {LED[*]}]
