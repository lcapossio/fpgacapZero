// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module soan_papdi_usb_top #(
    parameter [15:0] USB_VID = 0,
    parameter [15:0] USB_PID = 0
) (
    input  wire clk,
    input  wire a0,
    output wire d0,
    inout  wire usb_dp, usb_dn,
    output wire usb_pullup
);
    wire app_clk, usb_clk, pll_locked, reset, usb_reset;
    // Pin 35 is the PLL input. Port A passes through 12 MHz and port B
    // generates the 48 MHz USB sampling clock from a 768 MHz VCO.
    SB_PLL40_2_PAD #(
        .FEEDBACK_PATH("SIMPLE"), .PLLOUT_SELECT_PORTB("GENCLK"),
        .DIVR(4'd0), .DIVF(7'd63), .DIVQ(3'd4), .FILTER_RANGE(3'd1)
    ) u_usb_pll (
        .PACKAGEPIN(clk), .PLLOUTGLOBALA(app_clk), .PLLOUTCOREA(),
        .PLLOUTGLOBALB(usb_clk), .PLLOUTCOREB(),
        .RESETB(1'b1), .BYPASS(1'b0), .LOCK(pll_locked),
        .EXTFEEDBACK(1'b0), .DYNAMICDELAY(8'b0), .LATCHINPUTVALUE(1'b0),
        .SDI(1'b0), .SDO(), .SCLK(1'b0)
    );
    reset_sync u_por (.clk(app_clk), .arst(1'b0), .srst(reset));
    reset_sync u_usb_reset (.clk(usb_clk), .arst(reset | !pll_locked), .srst(usb_reset));

    wire dp_rx, dn_rx, dp_tx, dn_tx, tx_en, pullup_en;
    SB_IO #(.PIN_TYPE(6'b101001), .PULLUP(1'b0)) u_usb_data[1:0] (
        .PACKAGE_PIN({usb_dp, usb_dn}), .OUTPUT_ENABLE({2{tx_en}}),
        .D_IN_0({dp_rx, dn_rx}), .D_OUT_0({dp_tx, dn_tx}),
        .D_IN_1(), .D_OUT_1(2'b0), .CLOCK_ENABLE(2'b0), .LATCH_INPUT_VALUE(2'b0),
        .INPUT_CLK(2'b0), .OUTPUT_CLK(2'b0)
    );
    // This pad sources 3.3 V through the board's external 1.5 kΩ resistor.
    SB_IO #(.PIN_TYPE(6'b101001), .PULLUP(1'b0)) u_usb_pullup (
        .PACKAGE_PIN(usb_pullup), .OUTPUT_ENABLE(pullup_en), .D_OUT_0(1'b1),
        .D_IN_0(), .D_IN_1(), .D_OUT_1(1'b0), .CLOCK_ENABLE(1'b0),
        .LATCH_INPUT_VALUE(1'b0), .INPUT_CLK(1'b0), .OUTPUT_CLK(1'b0)
    );

    soan_papdi_usb_debug #(.USB_VID(USB_VID), .USB_PID(USB_PID)) u_usb_debug (
        .clk(app_clk), .reset(reset), .usb_clk(usb_clk), .usb_reset(usb_reset),
        .a0(a0), .d0(d0), .dp_rx(dp_rx), .dn_rx(dn_rx), .dp_tx(dp_tx), .dn_tx(dn_tx),
        .tx_en(tx_en), .pullup_en(pullup_en)
    );
endmodule

// Keep the packet engine at 48 MHz and the probes and TAP bridge at 12 MHz.
module soan_papdi_usb_debug #(
    parameter [15:0] USB_VID = 0,
    parameter [15:0] USB_PID = 0
) (
    input  wire clk, reset, usb_clk, usb_reset,
    input  wire a0,
    output wire d0,
    input  wire dp_rx, dn_rx,
    output wire dp_tx, dn_tx, tx_en, pullup_en
);
    wire [7:0] rx_data, tx_data;
    wire rx_valid, rx_ready, tx_start, tx_ready, usb_configured;
    wire tap_reset;
    reset_sync u_link_reset (
        .clk(clk), .arst(reset | !usb_configured), .srst(tap_reset)
    );

    // Keep the bridge's output byte until the endpoint accepts it.
    reg tx_pending;
    wire tx_valid = tx_start | tx_pending;
    always @(posedge clk or posedge tap_reset) begin
        if (tap_reset)
            tx_pending <= 1'b0;
        else
            tx_pending <= tx_valid && !tx_ready;
    end

    usb_cdc #(
        .VENDORID(USB_VID), .PRODUCTID(USB_PID), .USE_APP_CLK(1), .APP_CLK_FREQ(12)
    ) u_usb (
        .clk_i(usb_clk), .rstn_i(!usb_reset), .app_clk_i(clk),
        .out_data_o(rx_data), .out_valid_o(rx_valid), .out_ready_i(rx_ready),
        .in_data_i(tx_data), .in_valid_i(tx_valid), .in_ready_o(tx_ready),
        .frame_o(), .configured_o(usb_configured),
        .dp_rx_i(dp_rx), .dn_rx_i(dn_rx), .dp_tx_o(dp_tx), .dn_tx_o(dn_tx),
        .tx_en_o(tx_en), .dp_pu_o(pullup_en)
    );

    wire tck, tdi, tdo, capture, shift, update, sel;
    fcapz_tap_bridge #(.NUM_CHAINS(1), .MAX_DR_BITS(49), .RX_TIMEOUT(1_200_000)) u_tap (
        .clk(clk), .arst(tap_reset), .rx_data(rx_data), .rx_valid(rx_valid && rx_ready),
        .tx_data(tx_data), .tx_start(tx_start), .tx_busy(tx_valid), .rx_ready(rx_ready),
        .tck(tck), .tdi(tdi), .tdo(tdo),
        .capture(capture), .shift(shift), .update(update), .sel(sel)
    );

    soan_papdi_debug u_debug (
        .clk(clk), .reset(reset), .a0(a0), .d0(d0),
        .tck(tck), .tdi(tdi), .tdo(tdo),
        .capture(capture), .shift(shift), .update(update), .sel(sel)
    );
endmodule
