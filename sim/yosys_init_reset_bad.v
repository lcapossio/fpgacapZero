// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

// Negative test for sim/run_yosys_synth.py: bad[2:1] power up to 0 and reset
// to 1, which ECP5, Gowin, Nexus and Cyclone V flip-flops cannot do.  bad[0]
// and good are fine.

`timescale 1ns/1ps

module yosys_init_reset_bad (
    input  wire       clk,
    input  wire       rst,
    input  wire [2:0] d,
    output reg  [2:0] bad,
    output reg        good
);
    initial begin
        bad  = 3'b000;
        good = 1'b1;
    end

    always @(posedge clk or posedge rst) begin
        if (rst) begin
            bad  <= 3'b110;
            good <= 1'b1;
        end else begin
            bad  <= d;
            good <= d[0];
        end
    end
endmodule
