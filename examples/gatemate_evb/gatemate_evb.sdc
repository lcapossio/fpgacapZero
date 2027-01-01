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

# nextpnr does not check the clk_10m <-> jtag_clk paths against any
# constraint: the same effect as the asynchronous clock groups in
# examples/forgix/forgix.sdc.  That is safe here:
#   * fcapz_tap_bridge registers its TAP strobes (tdi, capture, shift, update,
#     sel) a full clk_10m cycle before TCK rises.
#   * fcapz_ela passes its capture metadata to the JTAG domain through a
#     toggle handshake.
