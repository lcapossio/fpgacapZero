// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Arty A7-100T example for the tiny ELA: fcapz_ela_tiny_xilinx7 with its
// default parameters (one BSCANE2 USER1 chain carries both the registers and
// the burst readout) watching a free-running 8-bit counter.
//
//   btn[0]  reset (the counter and the ELA)
//   led[0]  ELA armed
//   led[3]  heartbeat (about 1.5 Hz)
//
// arty_a7_tiny_top.vhd is the same design with the VHDL wrapper.

module arty_a7_tiny_top (
    input  wire       clk,   // 100 MHz
    input  wire [3:0] btn,
    output wire [3:0] led
);

    reg [1:0] rst_sync = 2'b11;
    always @(posedge clk) rst_sync <= {rst_sync[0], btn[0]};
    wire rst = rst_sync[1];

    reg [7:0] counter = 8'd0;
    always @(posedge clk) counter <= rst ? 8'd0 : counter + 8'd1;

    wire armed;
    fcapz_ela_tiny_xilinx7 #(
        .SAMPLE_W (8),
        .DEPTH    (1024)
    ) u_ela (
        .sample_clk (clk),
        .sample_rst (rst),
        .probe_in   (counter),
        .armed_out  (armed)
    );

    reg [25:0] heartbeat = 26'd0;
    always @(posedge clk) heartbeat <= heartbeat + 26'd1;

    assign led = {heartbeat[25], 2'b00, armed};

endmodule
