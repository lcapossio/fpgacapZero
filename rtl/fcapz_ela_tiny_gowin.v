// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA wrapper for Gowin GW1N / GW2A.
//
// fcapz_ela_gowin with fcapz_ela_tiny in place of fcapz_ela: the same single
// user chain with word-by-word register readback (no burst engine), none of
// the core options, and no EIO.  The host drives it as it drives
// fcapz_ela_gowin.
//
// Usage:
//   fcapz_ela_tiny_gowin #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
//       .clk(sysclk), .jtag_activity(),
//       .sample_clk(clk), .sample_rst(rst), .probe_in(signals),
//       .armed_out(),
//       .tms_pad_i(TMS), .tck_pad_i(TCK), .tdi_pad_i(TDI), .tdo_pad_o(TDO)
//   );

module fcapz_ela_tiny_gowin #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0,
    parameter CHAIN       = 1
) (
    input  wire                clk,
        // NOTE: this clock must be
        // at least ~10x the JTAG TCK
        // (~2 MHz for BR-100-GW1NR9)

    output wire                jtag_activity,

    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out,

    input  wire                tms_pad_i,
    input  wire                tck_pad_i,
    input  wire                tdi_pad_i,
    output wire                tdo_pad_o
);

    // TAP signals
    wire tap_tdi;
    wire [1:0] tap_tdo, tap_capture, tap_update, tap_sel;
    wire [1:0] tap_shift_in, tap_shift_out;

    // Register bus
    // Do not clock the core from the interface's reg_clk output: without flattening,
    // yosys can chain two clock buffers, and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;
    wire        jtag_rst_ctrl;
    localparam PTR_W = $clog2(DEPTH);
    localparam CHAIN_IDX = CHAIN - 1;

    generate
        if (CHAIN < 1 || CHAIN > 2) begin : g_invalid_chain
`ifndef VERILATOR
            __FCAPZ_GOWIN_CHAIN_MUST_BE_1_OR_2__ invalid();
`endif
            initial begin
                $error("fcapz_ela_tiny_gowin CHAIN must be 1 (ER1) or 2 (ER2)");
                $finish;
            end
        end
    endgenerate

    // The other user chain has no register interface; drive its TDO low.
    assign tap_tdo[1 - CHAIN_IDX] = 1'b0;

    // ---- TAP wrapper ----
    jtag_tap_gowin u_tap_ctrl (
        .sysclk         (clk),

        .activity       (jtag_activity),

        .tdi            (tap_tdi),
        .tdo            (tap_tdo),
        .capture        (tap_capture),
        .shift_in       (tap_shift_in),
        .shift_out      (tap_shift_out),
        .update         (tap_update),
        .sel            (tap_sel),

        .tms_pad_i      (tms_pad_i),
        .tck_pad_i      (tck_pad_i),
        .tdi_pad_i      (tdi_pad_i),
        .tdo_pad_o      (tdo_pad_o)
    );

    reset_sync u_rst_sync_ctrl (
        .clk            (clk),
        .arst           (sample_rst),
        .srst           (jtag_rst_ctrl)
    );

    // ---- Register interface ----
    jtag_reg_iface_gowin u_reg (
        .arst           (jtag_rst_ctrl),

        .tck            (clk),
        .tdi            (tap_tdi),
        .tdo            (tap_tdo[CHAIN_IDX]),
        .capture        (tap_capture[CHAIN_IDX]),
        .shift_in_en    (tap_shift_in[CHAIN_IDX]),
        .shift_out_en   (tap_shift_out[CHAIN_IDX]),
        .update         (tap_update[CHAIN_IDX]),
        .sel            (tap_sel[CHAIN_IDX]),

        .reg_clk        (),
        .reg_rst        (jtag_rst),
        .reg_wr_en      (jtag_wr_en),
        .reg_rd_en      (jtag_rd_en),
        .reg_addr       (jtag_addr),
        .reg_wdata      (jtag_wdata),
        .reg_rdata      (jtag_rdata)
    );

    // ---- Tiny ELA core ----
    // No burst engine: Gowin has only one JTAG chain here, so samples come
    // back through the DATA register window.
    fcapz_ela_tiny #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .STARTUP_ARM(STARTUP_ARM)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(1'b0), .trigger_out(), .armed_out(armed_out),
        .jtag_clk(clk), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_active(1'b0),
        .burst_rd_addr({PTR_W{1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr()
    );

endmodule
