# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Chili.CHIPS

# 10 MHz board clock: the sample clock and the UART bridge clock.
create_clock -period 100 [get_ports clk_10m]

# TCK, which the UART bridge generates from clk_10m (fcapz_tap_bridge): at
# most clk_10m / 2, constrained at the full clk_10m rate for margin.
# Without this line nextpnr times it at its 12 MHz default.  With it, nextpnr
# warns "Found multiple clock constraints on net 'u_fcapz.jtag_clk'" and uses
# this one (timing.json reports a 10 MHz constraint).
create_clock -period 100 [get_nets u_fcapz.jtag_clk]
