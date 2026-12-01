// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module soan_papdi_top #(
    parameter BAUD_RATE = 115_200
) (
    input  wire clk,
    input  wire uart_rx,
    output wire uart_tx,
    input  wire a0,
    output wire d0
);
    localparam SAMPLE_HZ = 12_000_000;

    // TCK starts only when a command arrives. Release power-on reset on the
    // board clock so the first TAP scan can use the register interface.
    wire reset;
    reset_sync u_por (.clk(clk), .arst(1'b0), .srst(reset));

    wire tck, tdi, tdo, capture, shift, update, sel;
    fcapz_uart_tap #(
        .CLK_HZ(SAMPLE_HZ), .BAUD_RATE(BAUD_RATE),
        .NUM_CHAINS(1), .MAX_DR_BITS(49)
    ) u_tap (
        .clk(clk), .arst(reset), .uart_rxd(uart_rx), .uart_txd(uart_tx),
        .tck(tck), .tdi(tdi), .tdo(tdo),
        .capture(capture), .shift(shift), .update(update), .sel(sel)
    );

    soan_papdi_debug u_debug (
        .clk(clk), .reset(reset), .a0(a0), .d0(d0),
        .tck(tck), .tdi(tdi), .tdo(tdo),
        .capture(capture), .shift(shift), .update(update), .sel(sel)
    );
endmodule
