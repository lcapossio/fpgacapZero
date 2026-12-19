// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Xilinx 7-series / UltraScale.
//
// fcapz_ela_xilinx7 with fcapz_ela_tiny in place of fcapz_ela: the same
// BSCANE2 chains and readout paths, none of the core options, and no EIO.
// The host drives it as it drives fcapz_ela_xilinx7 with the same
// BURST_EN / SINGLE_CHAIN_BURST / CTRL_CHAIN / DATA_CHAIN settings (pass
// --two-chain-burst or --no-burst as you would there).
//
//   SINGLE_CHAIN_BURST=1 (default): registers and burst readout both on
//     CTRL_CHAIN (jtag_pipe_iface).
//   SINGLE_CHAIN_BURST=0, BURST_EN=1: registers on CTRL_CHAIN, burst
//     readout on DATA_CHAIN (jtag_burst_read).
//   SINGLE_CHAIN_BURST=0, BURST_EN=0: registers only; samples come back
//     through the DATA register window, one word per scan (smallest, slowest).
//
// Usage:
//   fcapz_ela_tiny_xilinx7 #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out()
//   );

module fcapz_ela_tiny_xilinx7 #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0,
    parameter BURST_W     = 256,
    parameter BURST_EN    = 1,   // 0=omit separate DATA_CHAIN burst path
    parameter SINGLE_CHAIN_BURST = 1, // 1=burst readout on CTRL_CHAIN
    parameter CTRL_CHAIN  = 1,   // BSCANE2 USER chain for control
    parameter DATA_CHAIN  = 2    // BSCANE2 USER chain for burst data
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out
);

    localparam PTR_W = $clog2(DEPTH);

    // TAP signals -- control (CTRL_CHAIN)
    wire tap1_tck, tap1_tdi, tap1_tdo;
    wire tap1_capture, tap1_shift, tap1_update, tap1_sel;

    // TAP signals -- burst data (DATA_CHAIN)
    wire tap2_tdi, tap2_tdo;
    wire tap2_capture, tap2_shift, tap2_update, tap2_sel;

    // Register bus
    // Do not clock the core from the interface's reg_clk output: without -flatten,
    // yosys then chains two clock buffers on TCK and reads fail (issue 108).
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

    // ---- TAP wrapper ----
    jtag_tap_xilinx7 #(.CHAIN(CTRL_CHAIN)) u_tap_ctrl (
        .tck(tap1_tck), .tdi(tap1_tdi), .tdo(tap1_tdo),
        .capture(tap1_capture), .shift(tap1_shift),
        .update(tap1_update), .sel(tap1_sel),
        .tlr()
    );

    reset_sync u_rst_sync_ctrl (
        .clk(tap1_tck),
        .arst(sample_rst),
        .srst(jtag_rst_ctrl)
    );

    // ---- Register / single-chain pipe interface ----
    generate
        if (SINGLE_CHAIN_BURST != 0) begin : g_pipe_iface
            jtag_pipe_iface #(
                .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(0),
                .DEPTH(DEPTH), .BURST_W(BURST_W), .SEG_DEPTH(DEPTH),
                .BURST_PTR_ADDR(16'h002C)
            ) u_pipe (
                .arst(jtag_rst_ctrl),
                .tck(tap1_tck), .tdi(tap1_tdi), .tdo(tap1_tdo), .tdo_next(),
                .capture(tap1_capture), .shift_en(tap1_shift),
                .update(tap1_update), .sel(tap1_sel),
                .reg_clk(), .reg_rst(jtag_rst),
                .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
                .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
                .reg_rdata(jtag_rdata),
                .mem_addr(burst_rd_addr),
                .mem_active(burst_rd_active),
                .sample_data(burst_rd_data), .timestamp_data(burst_rd_ts_data),
                .burst_start(burst_start), .burst_timestamp(burst_timestamp),
                .burst_ptr_in(burst_start_ptr),
                .burst_header({BURST_W{1'b0}})
            );
        end else begin : g_reg_iface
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
        end
    endgenerate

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

    // ---- Optional DATA_CHAIN burst read engine ----
    generate
        if (BURST_EN != 0 && SINGLE_CHAIN_BURST == 0) begin : g_burst
            // Every BSCANE2 outputs the same TCK. Use the control chain's copy, so
            // the burst engine and the ELA's read port share one clock buffer.
            jtag_tap_xilinx7 #(.CHAIN(DATA_CHAIN)) u_tap_data (
                .tck(), .tdi(tap2_tdi), .tdo(tap2_tdo),
                .capture(tap2_capture), .shift(tap2_shift),
                .update(tap2_update), .sel(tap2_sel),
                .tlr()
            );

            reset_sync u_rst_sync_data (
                .clk(tap1_tck),
                .arst(sample_rst),
                .srst(jtag_rst_data)
            );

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
        end else if (SINGLE_CHAIN_BURST == 0) begin : g_no_burst
            assign burst_rd_addr = {PTR_W{1'b0}};
            assign burst_rd_active = 1'b0;
        end else begin : g_single_chain_burst
            // The single-chain pipe owns the burst memory read address.
        end
    endgenerate

endmodule
