// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

// Negative fixture for sim/run_yosys_check.py --self-test: one TAP adapter
// per ECP5 user chain, so two JTAGGs, where the device has a single site.
// Simulation and lint accept it; place and route cannot.

`timescale 1ns/1ps

module yosys_two_jtagg_bad (
    output wire [1:0] tck,
    output wire [1:0] tdi,
    output wire [1:0] capture,
    output wire [1:0] shift,
    output wire [1:0] update,
    output wire [1:0] sel
);

    genvar i;
    generate
        for (i = 0; i < 2; i = i + 1) begin : g_tap
            jtag_tap_ecp5 #(.CHAIN(i + 1)) u_tap (
                .tck(tck[i]), .tdi(tdi[i]), .tdo_next(1'b0),
                .capture(capture[i]), .shift(shift[i]),
                .update(update[i]), .sel(sel[i])
            );
        end
    endgenerate

endmodule
