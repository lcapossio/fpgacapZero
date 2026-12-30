// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Simulation top for the KV260 deep capture buffer bring-up design: the board's
// ELA (as kv260_dcb_top builds it) and dcb_demo_core, with both
// register seams and the readback port brought out instead of the JTAG
// primitives.  The probe is the same free-running 16-bit counter.
module dcb_demo_sim (
    input  wire        clk,
    input  wire        rst,
    input  wire        jtag_clk,
    // ELA seam
    input  wire        ela_wr_en,
    input  wire        ela_rd_en,
    input  wire [15:0] ela_addr,
    input  wire [31:0] ela_wdata,
    output wire [31:0] ela_rdata,
    // Recorder seam
    input  wire        rec_wr_en,
    input  wire        rec_rd_en,
    input  wire [15:0] rec_addr,
    input  wire [31:0] rec_wdata,
    output wire [31:0] rec_rdata,
    output wire        rec_armed,
    output wire        ela_trigger,
    // Readback: the bridge's read channel
    input  wire [31:0] rd_araddr,
    input  wire [7:0]  rd_arlen,
    input  wire        rd_arvalid,
    output wire        rd_arready,
    output wire [31:0] rd_rdata,
    output wire        rd_rlast,
    output wire        rd_rvalid,
    input  wire        rd_rready
);
    reg [15:0] counter = 16'd0;
    always @(posedge clk)
        counter <= counter + 1'b1;

    fcapz_ela #(
        .SAMPLE_W(16), .DEPTH(256), .EXT_TRIG_EN(1)
    ) u_ela (
        .sample_clk(clk), .sample_rst(rst),
        .probe_in(counter), .trigger_in(1'b0),
        .trigger_out(ela_trigger), .armed_out(),
        .jtag_clk(jtag_clk), .jtag_rst(1'b0),
        .jtag_wr_en(ela_wr_en), .jtag_rd_en(ela_rd_en),
        .jtag_addr(ela_addr), .jtag_wdata(ela_wdata),
        .jtag_rdata(ela_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr(8'd0),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr(),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
        .done_out(),
        .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .tap_sample(), .tap_trigger()
    );

    dcb_demo_core #(.SAMPLE_W(16), .BUF_WORDS(4096)) u_core (
        .clk(clk), .rst(rst),
        .probe_in(counter), .trigger_in(ela_trigger), .armed_out(rec_armed),
        .jtag_clk(jtag_clk), .jtag_rst(1'b0),
        .jtag_wr_en(rec_wr_en), .jtag_rd_en(rec_rd_en),
        .jtag_addr(rec_addr), .jtag_wdata(rec_wdata),
        .jtag_rdata(rec_rdata),
        .s1_axi_awaddr(32'd0), .s1_axi_awlen(8'd0), .s1_axi_awsize(3'd2),
        .s1_axi_awburst(2'b01), .s1_axi_awprot(3'd0), .s1_axi_awvalid(1'b0),
        .s1_axi_awready(),
        .s1_axi_wdata(32'd0), .s1_axi_wstrb(4'd0), .s1_axi_wlast(1'b0),
        .s1_axi_wvalid(1'b0), .s1_axi_wready(),
        .s1_axi_bresp(), .s1_axi_bvalid(), .s1_axi_bready(1'b1),
        .s1_axi_araddr(rd_araddr), .s1_axi_arlen(rd_arlen), .s1_axi_arsize(3'd2),
        .s1_axi_arburst(2'b01), .s1_axi_arprot(3'd0),
        .s1_axi_arvalid(rd_arvalid), .s1_axi_arready(rd_arready),
        .s1_axi_rdata(rd_rdata), .s1_axi_rresp(), .s1_axi_rlast(rd_rlast),
        .s1_axi_rvalid(rd_rvalid), .s1_axi_rready(rd_rready)
    );
endmodule
