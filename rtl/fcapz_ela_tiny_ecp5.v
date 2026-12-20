// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Lattice ECP5.
//
// fcapz_ela_tiny behind one JTAGG chain, CTRL_CHAIN (1 = ER1, 2 = ER2).  An
// ECP5 has a single JTAGG site and each jtag_tap_ecp5 instantiates one, so
// the wrapper uses one TAP:
//   BURST_EN=1 (default): register access and burst readout both on
//     CTRL_CHAIN (jtag_pipe_iface), as the host's default single-chain
//     burst expects.
//   BURST_EN=0: registers only; samples come back through the DATA window.
// None of the core options, and no EIO.  The other ER chain stays free.
//
// Usage:
//   fcapz_ela_tiny_ecp5 #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out()
//   );

module fcapz_ela_tiny_ecp5 #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0,
    parameter BURST_W     = 256,
    parameter BURST_EN    = 1,  // 0 = registers only, no burst readout
    parameter CTRL_CHAIN  = 1   // 1 = ER1, 2 = ER2
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out
);

    localparam PTR_W = $clog2(DEPTH);

    initial begin
        if (CTRL_CHAIN < 1 || CTRL_CHAIN > 2) begin
            $error("fcapz_ela_tiny_ecp5: CTRL_CHAIN %0d must be 1 (ER1) or 2 (ER2)",
                   CTRL_CHAIN);
        end
    end

    // TAP signals (the one JTAGG, chain CTRL_CHAIN)
    wire tap_tck, tap_tdi, tap_tdo_next;
    wire tap_capture, tap_shift, tap_update, tap_sel;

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

    // ---- TAP wrapper ----
    jtag_tap_ecp5 #(.CHAIN(CTRL_CHAIN)) u_tap_ctrl (
        .tck(tap_tck), .tdi(tap_tdi), .tdo_next(tap_tdo_next),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel)
    );

    reset_sync u_rst_sync_ctrl (
        .clk(tap_tck),
        .arst(sample_rst),
        .srst(jtag_rst_ctrl)
    );

    // ---- Register / single-chain pipe interface ----
    generate
        if (BURST_EN != 0) begin : g_pipe_iface
            jtag_pipe_iface #(
                .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(0),
                .DEPTH(DEPTH), .BURST_W(BURST_W), .SEG_DEPTH(DEPTH),
                .BURST_PTR_ADDR(16'h002C)
            ) u_pipe (
                .arst(jtag_rst_ctrl),
                .tck(tap_tck), .tdi(tap_tdi), .tdo(), .tdo_next(tap_tdo_next),
                .capture(tap_capture), .shift_en(tap_shift),
                .update(tap_update), .sel(tap_sel),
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
                .tck(tap_tck), .tdi(tap_tdi), .tdo(), .tdo_next(tap_tdo_next),
                .capture(tap_capture), .shift_en(tap_shift),
                .update(tap_update), .sel(tap_sel),
                .reg_clk(), .reg_rst(jtag_rst),
                .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
                .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
                .reg_rdata(jtag_rdata)
            );
            assign burst_rd_addr   = {PTR_W{1'b0}};
            assign burst_rd_active = 1'b0;
        end
    endgenerate

    // ---- Tiny ELA core ----
    fcapz_ela_tiny #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .STARTUP_ARM(STARTUP_ARM)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(1'b0), .trigger_out(), .armed_out(armed_out),
        .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_active(burst_rd_active),
        .burst_rd_addr(burst_rd_addr), .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr)
    );

endmodule
