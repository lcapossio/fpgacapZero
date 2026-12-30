// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fpgacapZero ELA wrapper for Lattice ECP5.
//
// Register access and burst readout share one JTAGG chain, CTRL_CHAIN
// (1 = ER1, 2 = ER2), through jtag_pipe_iface, as the host's default
// single-chain burst expects.  An ECP5 has a single JTAGG site and each
// jtag_tap_ecp5 instantiates one, so the wrapper uses one TAP.
//
// Optional EIO: set EIO_EN=1 to include an Embedded I/O core on the
// same register bus via address mux.  EIO registers appear at offset
// 0x8000 from the host's perspective.  Standalone fcapz_eio_ecp5 cannot
// coexist with this wrapper (only one JTAGG primitive allowed).
//
// Usage:
//   // ELA only
//   fcapz_ela_ecp5 #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals)
//   );
//
//   // ELA + EIO combined
//   fcapz_ela_ecp5 #(.SAMPLE_W(8), .DEPTH(1024),
//       .EIO_EN(1), .EIO_IN_W(32), .EIO_OUT_W(32)
//   ) u_ela (
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .eio_probe_in(observe), .eio_probe_out(drive)
//   );

module fcapz_ela_ecp5 #(
    parameter SAMPLE_W     = 8,
    parameter DEPTH        = 1024,
    parameter TRIG_STAGES  = 1,
    parameter STOR_QUAL    = 0,
    parameter INPUT_PIPE   = 0,
    parameter NUM_CHANNELS = 1,
    parameter TIMESTAMP_W  = 0,
    parameter BURST_W      = 256,
    parameter CTRL_CHAIN   = 1,  // 1 = ER1, 2 = ER2
    // Optional EIO (shares CTRL_CHAIN via address mux)
    parameter EIO_EN       = 0,
    parameter EIO_IN_W     = 1,
    parameter EIO_OUT_W    = 1,
    parameter REL_COMPARE  = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    parameter RLE_W = 0  // 0=no run-length capture, 1..16=run-count width
) (
    input  wire                              sample_clk,
    input  wire                              sample_rst,
    input  wire [SAMPLE_W*NUM_CHANNELS-1:0]  probe_in,
    // EIO ports (active when EIO_EN=1)
    input  wire [EIO_IN_W-1:0]               eio_probe_in,
    output wire [EIO_OUT_W-1:0]              eio_probe_out
);

    localparam PTR_W = $clog2(DEPTH);

    initial begin
        if (CTRL_CHAIN < 1 || CTRL_CHAIN > 2) begin
            $error("fcapz_ela_ecp5: CTRL_CHAIN %0d must be 1 (ER1) or 2 (ER2)",
                   CTRL_CHAIN);
        end
    end

    // TAP signals (the one JTAGG, chain CTRL_CHAIN)
    wire tap_tck, tap_tdi, tap_tdo_next;
    wire tap_capture, tap_shift, tap_update, tap_sel;

    // Register bus (from jtag_pipe_iface)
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
    jtag_pipe_iface #(
        .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(AUX_W),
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

    // ---- ELA + optional EIO via address mux ----
    generate
        if (EIO_EN != 0) begin : g_shared
            wire        ela_wr_en, ela_rd_en;
            wire [15:0] ela_addr;
            wire [31:0] ela_wdata, ela_rdata;
            wire        eio_wr_en_i;
            wire        eio_rd_en_unused;
            wire [15:0] eio_addr_i;
            wire [31:0] eio_wdata_i, eio_rdata_i;
            wire        ela_trigger_out_unused;
            wire        ela_armed_out_unused;

            fcapz_regbus_mux u_mux (
                .addr(jtag_addr), .wr_en(jtag_wr_en), .rd_en(jtag_rd_en),
                .wdata(jtag_wdata), .rdata(jtag_rdata),
                .a_wr_en(ela_wr_en), .a_rd_en(ela_rd_en),
                .a_addr(ela_addr), .a_wdata(ela_wdata), .a_rdata(ela_rdata),
                .b_wr_en(eio_wr_en_i), .b_rd_en(eio_rd_en_unused),
                .b_addr(eio_addr_i), .b_wdata(eio_wdata_i), .b_rdata(eio_rdata_i)
            );

            fcapz_ela #(
                .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
                .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
                .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS),
                .TIMESTAMP_W(TIMESTAMP_W), .REL_COMPARE(REL_COMPARE),
                .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN), .RLE_W(RLE_W)
            ) u_ela (
                .sample_clk(sample_clk), .sample_rst(sample_rst),
                .probe_in(probe_in),
                .trigger_in(1'b0),
                .trigger_out(ela_trigger_out_unused),
                .armed_out(ela_armed_out_unused),
                .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
                .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
                .jtag_wr_en(ela_wr_en), .jtag_rd_en(ela_rd_en),
                .jtag_addr(ela_addr), .jtag_wdata(ela_wdata),
                .jtag_rdata(ela_rdata),
                .burst_rd_active(burst_rd_active),
                .burst_rd_addr(burst_rd_addr), .burst_rd_data(burst_rd_data),
                .burst_rd_ts_data(burst_rd_ts_data),
                .burst_start(burst_start), .burst_timestamp(burst_timestamp),
                .burst_start_ptr(burst_start_ptr),
                .done_out(),
                .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
                .tap_sample(), .tap_trigger()
            );

            fcapz_eio #(.IN_W(EIO_IN_W), .OUT_W(EIO_OUT_W)) u_eio (
                .probe_in(eio_probe_in), .probe_out(eio_probe_out),
                .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
                .jtag_wr_en(eio_wr_en_i),
                .jtag_addr(eio_addr_i), .jtag_wdata(eio_wdata_i),
                .jtag_rdata(eio_rdata_i)
            );
        end else begin : g_ela_only
            wire ela_trigger_out_unused;
            wire ela_armed_out_unused;

            fcapz_ela #(
                .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
                .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
                .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS),
                .TIMESTAMP_W(TIMESTAMP_W), .REL_COMPARE(REL_COMPARE),
                .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN), .RLE_W(RLE_W)
            ) u_ela (
                .sample_clk(sample_clk), .sample_rst(sample_rst),
                .probe_in(probe_in),
                .trigger_in(1'b0),
                .trigger_out(ela_trigger_out_unused),
                .armed_out(ela_armed_out_unused),
                .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
                .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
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

            assign eio_probe_out = {EIO_OUT_W{1'b0}};
        end
    endgenerate

endmodule
