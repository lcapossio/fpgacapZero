// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

// Negative test for sim/run_yosys_synth.py.  low[1] powers up 0 and resets to
// 1, high[2] the other way round, which ECP5, Gowin, Nexus and Cyclone V
// flip-flops cannot do; none[0] has no power-up value.  The other bits are
// fine, and no vector reads the same backwards, so a check that mixes up the
// bit order counts other bits.  FIXED=1 corrects all three.

`timescale 1ns/1ps

module yosys_init_reset_bad #(
    parameter FIXED = 0
) (
    input  wire       clk,
    input  wire       rst,
    input  wire [3:0] d,
    output reg  [3:0] low,
    output reg  [3:0] high,
    output reg  [1:0] none
);
    initial begin
        low     = (FIXED != 0) ? 4'b0011 : 4'b0001;
        high    = (FIXED != 0) ? 4'b0011 : 4'b0111;
        none[1] = 1'b0;
        if (FIXED != 0)
            none[0] = 1'b1;
    end

    always @(posedge clk or posedge rst) begin
        if (rst) begin
            low  <= 4'b0011;
            high <= 4'b0011;
            none <= 2'b01;
        end else begin
            low  <= d;
            high <= ~d;
            none <= d[1:0];
        end
    end
endmodule
