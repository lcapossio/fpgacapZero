// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Intel / Altera.
//
// fcapz_ela_intel with fcapz_ela_tiny in place of fcapz_ela: the same two
// sld_virtual_jtag instances (registers on CTRL_CHAIN, burst readout on
// DATA_CHAIN) and none of the core options.  The host drives it as it
// drives fcapz_ela_intel.
//
// Usage:
//   fcapz_ela_tiny_intel #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out()
//   );

module fcapz_ela_tiny_intel #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0,
    parameter BURST_W     = 256,
    parameter CTRL_CHAIN  = 1,   // virtual JTAG instance for control
    parameter DATA_CHAIN  = 2    // virtual JTAG instance for burst data
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out
);

    localparam PTR_W = $clog2(DEPTH);

    // TAP signals -- control
    wire tap1_tck, tap1_tdi, tap1_tdo;
    wire tap1_capture, tap1_shift, tap1_update, tap1_sel;

    // TAP signals -- burst data
    wire tap2_tdi, tap2_tdo;
    wire tap2_capture, tap2_shift, tap2_update, tap2_sel;

    // Register bus
    // Do not clock the core from the interface's reg_clk output: without flattening,
    // yosys can chain two clock buffers on TCK, and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;

    // Burst interface
    wire [PTR_W-1:0]    burst_rd_addr;
    wire                burst_rd_active;
    wire [SAMPLE_W-1:0] burst_rd_data;
    wire [0:0]          burst_rd_ts_data;
    wire                burst_start;
    wire                burst_timestamp;
    wire [PTR_W-1:0]    burst_start_ptr;
    wire                jtag_rst_ctrl;
    wire                jtag_rst_data;

    // ---- TAP wrappers ----
    jtag_tap_intel #(.CHAIN(CTRL_CHAIN)) u_tap_ctrl (
        .tck(tap1_tck), .tdi(tap1_tdi), .tdo(tap1_tdo),
        .capture(tap1_capture), .shift(tap1_shift),
        .update(tap1_update), .sel(tap1_sel),
        .tlr()
    );

    // Every sld_virtual_jtag outputs the same TCK. Use the control chain's copy, so
    // the burst engine and the ELA's read port share one clock buffer.
    jtag_tap_intel #(.CHAIN(DATA_CHAIN)) u_tap_data (
        .tck(), .tdi(tap2_tdi), .tdo(tap2_tdo),
        .capture(tap2_capture), .shift(tap2_shift),
        .update(tap2_update), .sel(tap2_sel),
        .tlr()
    );

    reset_sync u_rst_sync_ctrl (
        .clk(tap1_tck),
        .arst(sample_rst),
        .srst(jtag_rst_ctrl)
    );

    reset_sync u_rst_sync_data (
        .clk(tap1_tck),
        .arst(sample_rst),
        .srst(jtag_rst_data)
    );

    // ---- Register interface ----
    jtag_reg_iface u_reg (
        .arst(jtag_rst_ctrl),
        .tck(tap1_tck), .tdi(tap1_tdi), .tdo(tap1_tdo), .tdo_next(),
        .capture(tap1_capture), .shift_en(tap1_shift),
        .update(tap1_update), .sel(tap1_sel),
        .reg_clk(), .reg_rst(jtag_rst),
        .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
        .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
        .reg_rdata(jtag_rdata)
    );

    // ---- Tiny ELA core ----
    fcapz_ela_tiny #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .STARTUP_ARM(STARTUP_ARM)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(1'b0), .trigger_out(), .armed_out(armed_out),
        .jtag_clk(tap1_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_active(burst_rd_active),
        .burst_rd_addr(burst_rd_addr), .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr)
    );

    // ---- Burst read engine ----
    jtag_burst_read #(
        .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(0),
        .DEPTH(DEPTH), .BURST_W(BURST_W), .SEG_DEPTH(DEPTH)
    ) u_burst (
        .arst(jtag_rst_data),
        .tck(tap1_tck), .tdi(tap2_tdi), .tdo(tap2_tdo), .tdo_next(),
        .capture(tap2_capture), .shift_en(tap2_shift),
        .update(tap2_update), .sel(tap2_sel),
        .mem_addr(burst_rd_addr),
        .mem_active(burst_rd_active),
        .sample_data(burst_rd_data), .timestamp_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_ptr_in(burst_start_ptr)
    );

endmodule
