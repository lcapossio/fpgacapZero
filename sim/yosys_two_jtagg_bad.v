// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

// Negative fixture for sim/run_yosys_check.py --self-test: two TAP adapters,
// so two JTAGGs, where an ECP5 has a single site.
// Simulation and lint accept it; place and route cannot.  Each adapter sits
// in the same kept module, which flatten leaves alone: unflattened, the two
// instances share one module and its one JTAGG cell.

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
            yosys_two_jtagg_bad_kept u_kept (
                .tck(tck[i]), .tdi(tdi[i]),
                .capture(capture[i]), .shift(shift[i]),
                .update(update[i]), .sel(sel[i])
            );
        end
    endgenerate

endmodule

(* keep_hierarchy *)
module yosys_two_jtagg_bad_kept (
    output wire tck,
    output wire tdi,
    output wire capture,
    output wire shift,
    output wire update,
    output wire sel
);

    jtag_tap_ecp5 #(.CHAIN(1)) u_tap (
        .tck(tck), .tdi(tdi), .tdo_next(1'b0),
        .capture(capture), .shift(shift),
        .update(update), .sel(sel)
    );

endmodule
