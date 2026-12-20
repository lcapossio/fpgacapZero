// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fpgacapZero EIO wrapper for Microchip PolarFire (standalone).
//
// WARNING: Only ONE UJTAG primitive is allowed per PolarFire device,
// so this standalone wrapper CANNOT coexist with fcapz_ela_polarfire.
// To use ELA + EIO together on PolarFire, set EIO_EN=1 on the
// fcapz_ela_polarfire wrapper instead.  This wrapper is for
// EIO-only designs (no ELA).
//
// Connect the *_pad_* ports straight to top-level ports; Libero binds
// them to the dedicated JTAG pins.
//
// Usage:
//   fcapz_eio_polarfire #(.IN_W(32), .OUT_W(32)) u_eio (
//       .probe_in(fabric_signals), .probe_out(driven_signals),
//       .tck_pad_i(TCK), .tms_pad_i(TMS), .tdi_pad_i(TDI),
//       .trstb_pad_i(TRSTB), .tdo_pad_o(TDO)
//   );

module fcapz_eio_polarfire #(
    parameter IN_W      = 32,
    parameter OUT_W     = 32,
    parameter [7:0] IR_USER1 = 8'h20,
    parameter [7:0] IR_USER2 = 8'h21
) (
    input  wire [IN_W-1:0]  probe_in,
    output wire [OUT_W-1:0] probe_out,
    // JTAG pads (connect straight to top-level ports)
    input  wire             tck_pad_i,
    input  wire             tms_pad_i,
    input  wire             tdi_pad_i,
    input  wire             trstb_pad_i,
    output wire             tdo_pad_o
);

    // TAP signals — UJTAG primitive exposes both user chains; we only
    // use ch1 (USER1) here and tie off ch2.
    wire tap_tck, tap_tdi, tap_tdo;
    wire tap_capture, tap_shift, tap_update, tap_sel;
    wire tap2_tck_unused, tap2_tdi_unused;
    wire tap2_capture_unused, tap2_shift_unused;
    wire tap2_update_unused, tap2_sel_unused;

    // Register bus
    // Do not clock the core from the interface's reg_clk output: without flattening,
    // yosys can chain two clock buffers on TCK, and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;

    // ---- TAP wrapper (USER1 used; USER2 tied off with ch2_tdo=0) ----
    jtag_tap_polarfire #(
        .IR_USER1(IR_USER1),
        .IR_USER2(IR_USER2),
        .CH2_EN(0)
    ) u_tap (
        .tck_pad_i(tck_pad_i), .tms_pad_i(tms_pad_i), .tdi_pad_i(tdi_pad_i),
        .trstb_pad_i(trstb_pad_i), .tdo_pad_o(tdo_pad_o),
        .ch1_tck(tap_tck), .ch1_tdi(tap_tdi), .ch1_tdo(tap_tdo),
        .ch1_capture(tap_capture), .ch1_shift(tap_shift),
        .ch1_update(tap_update), .ch1_sel(tap_sel),
        .ch2_tck(tap2_tck_unused), .ch2_tdi(tap2_tdi_unused), .ch2_tdo(1'b0),
        .ch2_capture(tap2_capture_unused), .ch2_shift(tap2_shift_unused),
        .ch2_update(tap2_update_unused), .ch2_sel(tap2_sel_unused)
    );

    // ---- Register interface ----
    jtag_reg_iface u_reg (
        .arst(1'b0),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo), .tdo_next(),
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
