// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Arty A7-100T hardware test of fcapz_spi_reg_iface.
//
// spi_test_master, run by the PC over JTAG USER1, drives an SPI bus on the four
// slide-switch pins.  Each pin is both driven and read back through its own
// pad, so the SPI signals pass the FPGA's I/O buffers without a wire.  The SPI
// adapter reads those pads and serves an ELA and an EIO behind a core manager.
//
//   sw[0] MOSI   sw[1] SCK (clock-capable)   sw[2] CS#   sw[3] MISO
//   led[3:0]     EIO outputs [3:0]
//
// ELA (slot 0): a 16-bit counter on a 125 MHz clock unrelated to SCK.
// EIO (slot 1): inputs are the outputs XOR 0xA5A5_5A5A.

module arty_a7_spi_top (
    input  wire       clk,   // 100 MHz
    inout  wire [3:0] sw,
    output wire [3:0] led
);
    // ---- SPI host, on JTAG USER1 ----
    wire tck, tdi, tdo, capture, shift, update, sel;
    wire host_wr_en;
    wire [15:0] host_addr;
    wire [31:0] host_wdata, host_rdata;
    wire [31:0] eio_out;
    wire m_sck, m_cs_n, m_mosi, m_miso;
    wire miso, miso_oe;

    jtag_tap_xilinx7 #(.CHAIN(1)) u_tap (
        .tck(tck), .tdi(tdi), .tdo(tdo), .capture(capture), .shift(shift),
        .update(update), .sel(sel), .tlr()
    );

    jtag_reg_iface u_host_regs (
        .arst(1'b0),
        .tck(tck), .tdi(tdi), .tdo(tdo), .tdo_next(),
        .capture(capture), .shift_en(shift), .update(update), .sel(sel),
        .reg_clk(), .reg_rst(),
        .reg_wr_en(host_wr_en), .reg_rd_en(), .reg_addr(host_addr),
        .reg_wdata(host_wdata), .reg_rdata(host_rdata)
    );

    spi_test_master u_master (
        .tck(tck), .reg_wr_en(host_wr_en), .reg_addr(host_addr),
        .reg_wdata(host_wdata), .reg_rdata(host_rdata), .pins(eio_out),
        .clk(clk), .spi_sck(m_sck), .spi_cs_n(m_cs_n), .spi_mosi(m_mosi),
        .spi_miso(m_miso), .spi_miso_oe(miso_oe)
    );

    // ---- the pads ----
    wire sck_pad, sck, cs_n, mosi;
    IOBUF u_mosi_pad (.IO(sw[0]), .I(m_mosi), .O(mosi),    .T(1'b0));
    IOBUF u_sck_pad  (.IO(sw[1]), .I(m_sck),  .O(sck_pad), .T(1'b0));
    IOBUF u_cs_pad   (.IO(sw[2]), .I(m_cs_n), .O(cs_n),    .T(1'b0));
    IOBUF u_miso_pad (.IO(sw[3]), .I(miso),   .O(m_miso),  .T(~miso_oe));
    BUFG  u_sck_bufg (.I(sck_pad), .O(sck));

    // ---- the adapter and its targets ----
    wire wr_en, rd_en, hub_rst, proto_rst;
    wire [15:0] addr;
    wire [31:0] wdata, rdata;

    fcapz_spi_reg_iface u_spi (
        .spi_sck(sck), .spi_cs_n(cs_n), .spi_mosi(mosi),
        .spi_miso(miso), .spi_miso_oe(miso_oe),
        .reg_clk(), .reg_wr_en(wr_en), .reg_rd_en(rd_en),
        .reg_addr(addr), .reg_wdata(wdata), .reg_rdata(rdata)
    );

    // 100 MHz * 10 / 8
    wire pll_fb, pll_out, pll_locked, sample_clk, sample_rst;
    PLLE2_BASE #(
        .CLKIN1_PERIOD(10.0), .CLKFBOUT_MULT(10), .CLKOUT0_DIVIDE(8)
    ) u_pll (
        .CLKIN1(clk), .CLKFBIN(pll_fb), .CLKFBOUT(pll_fb), .CLKOUT0(pll_out),
        .CLKOUT1(), .CLKOUT2(), .CLKOUT3(), .CLKOUT4(), .CLKOUT5(),
        .LOCKED(pll_locked), .PWRDWN(1'b0), .RST(1'b0)
    );
    BUFG u_sample_bufg (.I(pll_out), .O(sample_clk));
    reset_sync u_sample_rst (
        .clk(sample_clk), .arst(~pll_locked), .srst(sample_rst)
    );

    // Wider than the ELA is deep, so every sample of a capture is different.
    reg [15:0] counter = 16'd0;
    always @(posedge sample_clk) counter <= counter + 16'd1;

    fcapz_hub_reset #(.TLR_RESET_EN(0)) u_hub_reset (
        .tck(sck), .any_sample_rst(sample_rst), .hub_por(1'b0), .tlr(1'b0),
        .por_rst(hub_rst), .proto_rst(proto_rst), .tlr_sync()
    );

    fcapz_debug_multi_core #(
        .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(16), .DEPTH(1024),
        .BURST_EN(0), .USER1_DATA_EN(1), .HEADER_EN(0), .TLR_RESET_EN(0),
        .EIO_IN_W(32), .EIO_OUT_W(32)
    ) u_debug (
        .ela_sample_clk(sample_clk), .ela_sample_rst(sample_rst),
        .ela_probe_in(counter), .ela_trigger_in(1'b0),
        .ela_trigger_out(), .ela_armed_out(),
        .eio_probe_in(eio_out ^ 32'hA5A5_5A5A), .eio_probe_out(eio_out),
        .jtag_clk(sck), .jtag_rst(hub_rst), .proto_rst(proto_rst), .tlr(1'b0),
        .jtag_wr_en(wr_en), .jtag_rd_en(rd_en), .jtag_addr(addr),
        .jtag_wdata(wdata), .jtag_rdata(rdata),
        .burst_rd_addr(10'd0), .burst_rd_active(1'b0),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr(), .burst_header()
    );

    assign led = eio_out[3:0];
endmodule
