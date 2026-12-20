// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA build of the Forgix reference design (Trion T8F49 + RP2354).
//
// Same board, pins, clock and probe source as forgix_top.v, with
// fcapz_ela_tiny_uart in place of fcapz_ela_uart: one control chain, no burst
// chain, and the tiny core's reduced feature set.  Samples come back through
// the control chain's register window.  See forgix_top.v for the board notes.

module forgix_tiny_top #(
    parameter CLK_HZ    = 32_000_000,   // board oscillator, see forgix_top.v
    parameter BAUD_RATE = 1_000_000,
    parameter SAMPLE_W  = 8,
    parameter DEPTH     = 1024
) (
    input  wire clk_in,
    input  wire uart_rxd,       // CCK  (F3) <- RP2354 GPIO2
    output wire uart_txd,       // CDI0 (F2) -> RP2354 GPIO3
    output wire led_armed_n     // CDI5 (G1), active low
);

    // Power-on reset: the board has no user reset pin (see forgix_top.v).
    reg [3:0] por = 4'd0;
    always @(posedge clk_in) begin
        if (!por[3]) por <= por + 1'b1;
    end
    wire rst = ~por[3];

    wire armed;
    assign led_armed_n = ~armed;

    // Probe source: a free-running counter, so a capture reads back a ramp.
    reg [SAMPLE_W-1:0] counter;
    always @(posedge clk_in or posedge rst) begin
        if (rst) counter <= {SAMPLE_W{1'b0}};
        else     counter <= counter + 1'b1;
    end

    fcapz_ela_tiny_uart #(
        .CLK_HZ(CLK_HZ),
        .BAUD_RATE(BAUD_RATE),
        .SAMPLE_W(SAMPLE_W),
        .DEPTH(DEPTH)
    ) u_fcapz (
        .sample_clk(clk_in),
        .sample_rst(rst),
        .probe_in(counter),
        .armed_out(armed),
        .uart_rxd(uart_rxd),
        .uart_txd(uart_txd)
    );

endmodule
