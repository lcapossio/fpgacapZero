// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Microchip PolarFire and PolarFire SoC
// (SmartFusion2 / IGLOO2 share the same UJTAG port list).
//
// fcapz_ela_polarfire with fcapz_ela_tiny in place of fcapz_ela: the same
// UJTAG chains and readout paths, none of the core options, and no EIO.
// The host drives it as it drives fcapz_ela_polarfire with the same
// BURST_EN / SINGLE_CHAIN_BURST settings.
//
//   SINGLE_CHAIN_BURST=1 (default): register access and burst readout both
//     on USER1 (jtag_pipe_iface); USER2 is unused.
//   SINGLE_CHAIN_BURST=0, BURST_EN=1: registers on USER1, burst readout on
//     USER2 (jtag_burst_read).
//   SINGLE_CHAIN_BURST=0, BURST_EN=0: registers on USER1 only.
//
// UJTAG's JTAG pins must reach top-level ports, as for fcapz_ela_polarfire,
// and only one UJTAG instance is allowed per device.
//
// Usage:
//   fcapz_ela_tiny_polarfire #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out(),
//       .tck_pad_i(TCK), .tms_pad_i(TMS), .tdi_pad_i(TDI),
//       .trstb_pad_i(TRSTB), .tdo_pad_o(TDO)
//   );

module fcapz_ela_tiny_polarfire #(
    parameter SAMPLE_W     = 8,
    parameter DEPTH        = 1024,
    parameter STARTUP_ARM  = 0,
    parameter BURST_W      = 256,
    parameter BURST_EN     = 1,   // 0=omit the USER2 burst path
    parameter SINGLE_CHAIN_BURST = 1, // 1=burst readout on USER1
    // UJTAG user IR opcodes (see fcapz_ela_polarfire.v)
    parameter [7:0] IR_USER1 = 8'h20,
    parameter [7:0] IR_USER2 = 8'h21
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out,
    // JTAG pads (connect straight to top-level ports)
    input  wire                tck_pad_i,
    input  wire                tms_pad_i,
    input  wire                tdi_pad_i,
    input  wire                trstb_pad_i,
    output wire                tdo_pad_o
);

    localparam PTR_W = $clog2(DEPTH);

    // TAP signals -- single UJTAG primitive exposing both chains
    wire tap1_tck, tap1_tdi, tap1_tdo;
    wire tap1_capture, tap1_shift, tap1_update, tap1_sel;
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

    // ---- TAP wrapper (single UJTAG, dual-chain view) ----
    jtag_tap_polarfire #(
        .IR_USER1(IR_USER1),
        .IR_USER2(IR_USER2),
        .CH2_EN((BURST_EN != 0 && SINGLE_CHAIN_BURST == 0) ? 1 : 0)
    ) u_tap (
        .tck_pad_i(tck_pad_i), .tms_pad_i(tms_pad_i), .tdi_pad_i(tdi_pad_i),
        .trstb_pad_i(trstb_pad_i), .tdo_pad_o(tdo_pad_o),
        .ch1_tck(tap1_tck), .ch1_tdi(tap1_tdi), .ch1_tdo(tap1_tdo),
        .ch1_capture(tap1_capture), .ch1_shift(tap1_shift),
        .ch1_update(tap1_update), .ch1_sel(tap1_sel),
        .ch2_tck(tap2_tck), .ch2_tdi(tap2_tdi), .ch2_tdo(tap2_tdo),
        .ch2_capture(tap2_capture), .ch2_shift(tap2_shift),
        .ch2_update(tap2_update), .ch2_sel(tap2_sel)
    );

    reset_sync u_rst_sync_ctrl (
        .clk(tap1_tck),
        .arst(sample_rst),
        .srst(jtag_rst_ctrl)
    );

    // ---- Register / single-chain pipe interface (USER1) ----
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

    // ---- Optional USER2 burst read engine ----
    generate
        if (BURST_EN != 0 && SINGLE_CHAIN_BURST == 0) begin : g_burst
            reset_sync u_rst_sync_data (
                .clk(tap2_tck),
                .arst(sample_rst),
                .srst(jtag_rst_data)
            );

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
        end else begin : g_no_user2
            // USER2 is unused: tie its TDO off so UJTAG shifts zeros there.
            assign tap2_tdo = 1'b0;
            assign jtag_rst_data = 1'b0;
            if (SINGLE_CHAIN_BURST == 0) begin : g_no_burst
                assign burst_rd_addr = {PTR_W{1'b0}};
                assign burst_rd_active = 1'b0;
            end
            // Otherwise the single-chain pipe owns the burst memory read address.
        end
    endgenerate

endmodule
