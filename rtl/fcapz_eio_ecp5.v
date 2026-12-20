// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fpgacapZero EIO wrapper for Lattice ECP5 (standalone).
//
// WARNING: ECP5 has only 2 user chains (ER1 + ER2).  This standalone
// EIO wrapper uses one chain and CANNOT coexist with fcapz_ela_ecp5
// (which needs both chains).  To use ELA + EIO together on ECP5, set
// EIO_EN=1 on the fcapz_ela_ecp5 wrapper instead.
//
// This wrapper is suitable for EIO-only designs (no ELA).
//
// Usage:
//   fcapz_eio_ecp5 #(.IN_W(32), .OUT_W(32)) u_eio (
//       .probe_in(fabric_signals), .probe_out(driven_signals)
//   );

module fcapz_eio_ecp5 #(
    parameter IN_W  = 32,
    parameter OUT_W = 32,
    parameter CHAIN = 3    // BSCANE2 USER chain (default USER3)
) (
    input  wire [IN_W-1:0]  probe_in,
    output wire [OUT_W-1:0] probe_out
);

    // TAP signals
    wire tap_tck, tap_tdi, tap_tdo_next;
    wire tap_capture, tap_shift, tap_update, tap_sel;

    // Register bus
    // Do not clock the core from the interface's reg_clk output: without flattening,
    // yosys can chain two clock buffers on TCK, and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;

    // ---- TAP wrapper ----
    jtag_tap_ecp5 #(.CHAIN(CHAIN)) u_tap (
        .tck(tap_tck), .tdi(tap_tdi), .tdo_next(tap_tdo_next),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel)
    );

    // ---- Register interface ----
    jtag_reg_iface u_reg (
        .arst(1'b0),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(), .tdo_next(tap_tdo_next),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel),
        .reg_clk(), .reg_rst(jtag_rst),
        .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
        .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
        .reg_rdata(jtag_rdata)
    );

    // ---- EIO core ----
    fcapz_eio #(.IN_W(IN_W), .OUT_W(OUT_W)) u_eio (
        .probe_in(probe_in), .probe_out(probe_out),
        .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata)
    );

endmodule
