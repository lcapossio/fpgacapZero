// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Efinix Trion / Titanium.
//
// fcapz_ela_efinix with fcapz_ela_tiny in place of fcapz_ela: the same two
// exposed JTAG User TAP port groups (jtag1_* control, jtag2_* burst) and
// none of the core options.  Wire each group to one Interface Designer
// JTAG User TAP block at your design top, as for fcapz_ela_efinix.  The
// host drives it as it drives fcapz_ela_efinix.
//
// Usage (top level):
//   fcapz_ela_tiny_efinix #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out(),
//       .jtag1_tck(u1_tck), .jtag1_drck(u1_drck), .jtag1_tdi(u1_tdi),
//       .jtag1_tdo(u1_tdo), .jtag1_capture(u1_cap), .jtag1_shift(u1_sh),
//       .jtag1_update(u1_up), .jtag1_sel(u1_sel),
//       .jtag2_tck(u2_tck), .jtag2_drck(u2_drck), .jtag2_tdi(u2_tdi),
//       .jtag2_tdo(u2_tdo), .jtag2_capture(u2_cap), .jtag2_shift(u2_sh),
//       .jtag2_update(u2_up), .jtag2_sel(u2_sel)
//   );

module fcapz_ela_tiny_efinix #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0,
    parameter BURST_W     = 256
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out,
    // Efinix JTAG User TAP #1 (control chain)
    input  wire                jtag1_tck,
    input  wire                jtag1_drck,
    input  wire                jtag1_tdi,
    output wire                jtag1_tdo,
    input  wire                jtag1_capture,
    input  wire                jtag1_shift,
    input  wire                jtag1_update,
    input  wire                jtag1_sel,
    // Efinix JTAG User TAP #2 (burst-data chain)
    input  wire                jtag2_tck,
    input  wire                jtag2_drck,
    input  wire                jtag2_tdi,
    output wire                jtag2_tdo,
    input  wire                jtag2_capture,
    input  wire                jtag2_shift,
    input  wire                jtag2_update,
    input  wire                jtag2_sel
);

    localparam PTR_W = $clog2(DEPTH);

    // TAP signals -- control (USER1)
    wire tap1_tck, tap1_tdi, tap1_tdo;
    wire tap1_capture, tap1_shift, tap1_update, tap1_sel;

    // TAP signals -- burst data (USER2)
    wire tap2_tck, tap2_tdi, tap2_tdo;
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

    // ---- TAP adapters (map the exposed User TAP ports onto the fcapz TAP) ----
    jtag_tap_efinix u_tap_ctrl (
        .user_tck(jtag1_tck), .user_drck(jtag1_drck),
        .user_tdi(jtag1_tdi), .user_tdo(jtag1_tdo),
        .user_capture(jtag1_capture), .user_shift(jtag1_shift),
        .user_update(jtag1_update), .user_sel(jtag1_sel),
        .tck(tap1_tck), .tdi(tap1_tdi), .tdo(tap1_tdo),
        .capture(tap1_capture), .shift(tap1_shift),
        .update(tap1_update), .sel(tap1_sel)
    );

    jtag_tap_efinix u_tap_data (
        .user_tck(jtag2_tck), .user_drck(jtag2_drck),
        .user_tdi(jtag2_tdi), .user_tdo(jtag2_tdo),
        .user_capture(jtag2_capture), .user_shift(jtag2_shift),
        .user_update(jtag2_update), .user_sel(jtag2_sel),
        .tck(tap2_tck), .tdi(tap2_tdi), .tdo(tap2_tdo),
        .capture(tap2_capture), .shift(tap2_shift),
        .update(tap2_update), .sel(tap2_sel)
    );

    reset_sync u_rst_sync_ctrl (
        .clk(tap1_tck),
        .arst(sample_rst),
        .srst(jtag_rst_ctrl)
    );

    reset_sync u_rst_sync_data (
        .clk(tap2_tck),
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
        .tck(tap2_tck), .tdi(tap2_tdi), .tdo(tap2_tdo), .tdo_next(),
        .capture(tap2_capture), .shift_en(tap2_shift),
        .update(tap2_update), .sel(tap2_sel),
        .mem_addr(burst_rd_addr),
        .mem_active(burst_rd_active),
        .sample_data(burst_rd_data), .timestamp_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_ptr_in(burst_start_ptr)
    );

endmodule
