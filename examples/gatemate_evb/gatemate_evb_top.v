// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Chili.CHIPS

`timescale 1ns/1ps

// fpgacapZero reference design for the Olimex GateMateA1-EVB
// (Cologne Chip GateMate CCGM1A1).
//
// GateMate has no user JTAG in the fabric, so the host reaches the ELA through
// fcapz_ela_uart over two FPGA pins wired to the board's RP2040.  The RP2040
// runs pico-dirtyJtag, which programs the FPGA and also bridges a USB CDC
// serial port to its UART0 (GPIO12 TX, GPIO13 RX).  The board's one USB-C
// cable carries both: no extra adapter.
//
// Probes: a free-running 15-bit counter and the user button.  The button is
// also the ELA's external trigger input; the user LED shows armed_out.
//
// See README.md in this folder for the pins, build, resources and Fmax.

module gatemate_evb_top (
    input  wire clk_10m,     // CLK0, 10 MHz oscillator
    input  wire btn_n,       // FPGA_BUT, low when pressed
    output wire led_n,       // FPGA_LED, low = on
    input  wire uart_rxd,    // <- RP2040 GPIO12 (UART0 TX)
    output wire uart_txd     // -> RP2040 GPIO13 (UART0 RX)
);

    localparam CLK_HZ    = 10_000_000;
    localparam BAUD_RATE = 1_000_000;     // CLK_HZ / BAUD_RATE = 10, exact
    localparam SAMPLE_W  = 16;
    localparam DEPTH     = 1024;          // 16 x 1024: one CC_BRAM_20K

    // ---- Power-on reset ----
    // No reset pin is needed: hold reset for a few clocks after configuration.
    reg [3:0] por = 4'd0;
    always @(posedge clk_10m) begin
        if (!por[3]) por <= por + 1'b1;
    end
    wire rst = ~por[3];

    // ---- Button: two-flop synchronizer, active high ----
    reg [1:0] btn_sync;
    always @(posedge clk_10m) btn_sync <= {btn_sync[0], ~btn_n};
    wire button = btn_sync[1];

    // ---- Probe source: a free-running counter ----
    reg [SAMPLE_W-2:0] counter;
    always @(posedge clk_10m or posedge rst) begin
        if (rst) counter <= {(SAMPLE_W-1){1'b0}};
        else     counter <= counter + 1'b1;
    end

    // probe[14:0] = counter, probe[15] = button (gatemate_evb.prob)
    wire [SAMPLE_W-1:0] probe = {button, counter};

    wire armed;
    assign led_n = ~armed;

    fcapz_ela_uart #(
        .CLK_HZ(CLK_HZ),
        .BAUD_RATE(BAUD_RATE),
        .SAMPLE_W(SAMPLE_W),
        .DEPTH(DEPTH),
        .EXT_TRIG_EN(1),
        .BURST_W(64)
    ) u_fcapz (
        .sample_clk(clk_10m),
        .sample_rst(rst),
        .probe_in(probe),
        .trigger_in(button),
        .trigger_out(),
        .armed_out(armed),
        .uart_rxd(uart_rxd),
        .uart_txd(uart_txd)
    );

endmodule
