// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fpgacapZero ELA wrapper for Intel / Altera.
//
// Single-instantiation wrapper: bundles the ELA core, register interface,
// burst read engine, and two sld_virtual_jtag instances.
//
// Usage:
//   fcapz_ela_intel #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .trigger_in(1'b0), .trigger_out(), .armed_out()
//   );

module fcapz_ela_intel #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter TRIG_STAGES = 1,
    parameter STOR_QUAL   = 0,
    parameter INPUT_PIPE  = 0,
    parameter NUM_CHANNELS = 1,
    parameter DECIM_EN    = 0,
    parameter EXT_TRIG_EN = 0,
    parameter TIMESTAMP_W = 0,
    parameter NUM_SEGMENTS = 1,
    parameter PROBE_MUX_W = 0,
    parameter STARTUP_ARM = 0,
    parameter DEFAULT_TRIG_EXT = 0,
    parameter BURST_W     = 256,
    parameter CTRL_CHAIN  = 1,   // BSCANE2 USER chain for control
    parameter DATA_CHAIN  = 2,   // BSCANE2 USER chain for burst data
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    parameter RLE_W = 0  // 0=no run-length capture, 1..16=run-count width
) (
    input  wire                          sample_clk,
    input  wire                          sample_rst,
    // With PROBE_MUX_W set the core takes the whole mux input, not one
    // SAMPLE_W*NUM_CHANNELS slice: a narrower port here would tie every slice
    // above the first to zero.
    input  wire [(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] probe_in,
    input  wire                          trigger_in,
    output wire                          trigger_out,
    output wire                          armed_out
);

    localparam PTR_W = $clog2(DEPTH);
    // Segment depth for burst read ring-wrap (equals DEPTH when unsegmented).
    localparam BURST_SEG_DEPTH = DEPTH / NUM_SEGMENTS;

    // TAP signals — control (USER1)
    wire tap1_tck, tap1_tdi, tap1_tdo;
    wire tap1_capture, tap1_shift, tap1_update, tap1_sel;

    // TAP signals — burst data (USER2)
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
    // Aux lane: timestamps, or run counts on a core without timestamps.
    localparam AUX_W = (TIMESTAMP_W > 0) ? TIMESTAMP_W : RLE_W;
    wire [((AUX_W > 0) ? AUX_W : 1)-1:0] burst_rd_ts_data;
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

    // ---- ELA core ----
    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
        .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
        .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS),
        .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS),
        .PROBE_MUX_W(PROBE_MUX_W), .STARTUP_ARM(STARTUP_ARM),
        .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .REL_COMPARE(REL_COMPARE),
        .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN), .RLE_W(RLE_W)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(trigger_in),
        .trigger_out(trigger_out),
        .armed_out(armed_out),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
        .jtag_clk(tap1_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_active(burst_rd_active),
        .burst_rd_addr(burst_rd_addr), .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr),
        .done_out(),
        .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .tap_sample(), .tap_trigger()
    );

    // ---- Burst read engine ----
    jtag_burst_read #(
        .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(AUX_W),
        .DEPTH(DEPTH), .BURST_W(BURST_W), .SEG_DEPTH(BURST_SEG_DEPTH)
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
