// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Xilinx UltraScale / UltraScale+.
//
// UltraScale has the same BSCANE2 primitive as 7-series, so this is a thin
// shim over fcapz_ela_tiny_xilinx7, as fcapz_ela_xilinxus is over
// fcapz_ela_xilinx7.  Versal is not covered.
//
// Usage:
//   fcapz_ela_tiny_xilinxus #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out()
//   );

module fcapz_ela_tiny_xilinxus #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0,
    parameter BURST_W     = 256,
    parameter BURST_EN    = 1,
    parameter SINGLE_CHAIN_BURST = 1,
    parameter CTRL_CHAIN  = 1,
    parameter DATA_CHAIN  = 2
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out
);

    // Direct shim: every parameter and port forwarded.
    fcapz_ela_tiny_xilinx7 #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .STARTUP_ARM(STARTUP_ARM),
        .BURST_W(BURST_W), .BURST_EN(BURST_EN),
        .SINGLE_CHAIN_BURST(SINGLE_CHAIN_BURST),
        .CTRL_CHAIN(CTRL_CHAIN), .DATA_CHAIN(DATA_CHAIN)
    ) u_inner (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in), .armed_out(armed_out)
    );

endmodule
