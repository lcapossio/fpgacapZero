// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Differential harness: fcapz_ela_tiny next to the fcapz_ela build it stands
// for (every option off, no comparator B), on the same inputs.  The cocotb
// test (ela_tiny_diff_test.py) drives random stimulus and compares the two
// cycle by cycle.

module fcapz_ela_tiny_diff #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 16,
    parameter STARTUP_ARM = 0
) (
    input  wire                     sample_clk,
    input  wire                     sample_rst,
    input  wire [SAMPLE_W-1:0]      probe_in,
    input  wire                     jtag_clk,
    input  wire                     jtag_rst,
    input  wire                     jtag_wr_en,
    input  wire                     jtag_rd_en,
    input  wire [15:0]              jtag_addr,
    input  wire [31:0]              jtag_wdata,
    input  wire                     burst_rd_active,
    input  wire [$clog2(DEPTH)-1:0] burst_rd_addr,

    output wire [31:0]              full_rdata,
    output wire [31:0]              tiny_rdata,
    output wire                     full_armed,
    output wire                     tiny_armed,
    output wire [SAMPLE_W-1:0]      full_burst_rd_data,
    output wire [SAMPLE_W-1:0]      tiny_burst_rd_data,
    output wire                     full_burst_start,
    output wire                     tiny_burst_start,
    output wire [$clog2(DEPTH)-1:0] full_burst_start_ptr,
    output wire [$clog2(DEPTH)-1:0] tiny_burst_start_ptr,
    output wire                     full_burst_timestamp,
    output wire                     tiny_burst_timestamp
);

    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
        .TRIG_STAGES(1), .STOR_QUAL(0), .NUM_CHANNELS(1), .INPUT_PIPE(0),
        .DECIM_EN(0), .EXT_TRIG_EN(0), .TIMESTAMP_W(0), .NUM_SEGMENTS(1),
        .PROBE_MUX_W(0), .STARTUP_ARM(STARTUP_ARM), .DEFAULT_TRIG_EXT(0),
        .REL_COMPARE(0), .DUAL_COMPARE(0), .USER1_DATA_EN(1), .RLE_W(0)
    ) u_full (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in), .trigger_in(1'b0), .trigger_out(),
        .armed_out(full_armed), .done_out(),
        .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .tap_sample(), .tap_trigger(),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(full_rdata),
        .burst_rd_active(burst_rd_active), .burst_rd_addr(burst_rd_addr),
        .burst_rd_data(full_burst_rd_data), .burst_rd_ts_data(),
        .burst_start(full_burst_start), .burst_timestamp(full_burst_timestamp),
        .burst_start_ptr(full_burst_start_ptr)
    );

    fcapz_ela_tiny #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .STARTUP_ARM(STARTUP_ARM)
    ) u_tiny (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in), .trigger_in(1'b0), .trigger_out(),
        .armed_out(tiny_armed),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(tiny_rdata),
        .burst_rd_active(burst_rd_active), .burst_rd_addr(burst_rd_addr),
        .burst_rd_data(tiny_burst_rd_data), .burst_rd_ts_data(),
        .burst_start(tiny_burst_start), .burst_timestamp(tiny_burst_timestamp),
        .burst_start_ptr(tiny_burst_start_ptr)
    );

endmodule
