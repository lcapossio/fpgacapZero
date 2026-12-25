// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fpgacapZero EIO behind an AXI4-Lite slave (no BSCAN/JTAG).
//
// fcapz_eio + fcapz_axil_regbus, exactly mirroring fcapz_ela_axi minus the
// data plane.  The register map is unchanged: the AXI byte address maps 1:1 to
// the core register offset, so a host reads `base + 0x10` for IN[0] exactly as
// it reads offset 0x10 over JTAG today.
//
// This is the case the adapter was built core-agnostic for -- the EIO has no
// capture buffer, so there is no burst reader, no USER2 port and no tie-offs.
// The regbus's AR-burst path still works and needs nothing special here: it just
// increments the register offset per beat, so a multi-word probe_in reads back
// as one incrementing burst over IN[0..N-1].
//
// Clocking.  The ELA's main risk behind this slave is its config/arm toggle CDC,
// re-crossed against a fast axi_clk.  The EIO has no such crossing: it is a SINGLE-CLOCK core.  probe_out is registered
// in the seam domain, and probe_in is brought in by a whole-bus 2-FF
// synchroniser that lives inside fcapz_eio.  Re-clocking the seam from jtag_clk
// to axi_clk therefore only changes which clock that synchroniser samples on --
// there is no multi-cycle config bundle whose atomicity could be broken, and no
// toggle whose edge could be duplicated.  So that risk does not transfer, and the
// formal parity here is single-clock (SEC closes cleanly, unlike the ELA).
//
// probe_in is asynchronous to axi_clk by design and is synchronised, not
// captured coherently: a multi-word bus read returns words sampled in different
// AXI beats, so it is a snapshot per word, not per bus.  That is the same
// contract the JTAG front end has always had.
//
// Reset: single domain, so the ELA wrapper's coherent-reset problem cannot
// arise.  axi_rst still goes through reset_sync so a raw asynchronous reset can
// be tied straight to this port (fcapz_eio takes jtag_rst as an async reset).

module fcapz_eio_axil #(
    parameter IN_W  = 32,
    parameter OUT_W = 32,
    // AXI address bits mapped to the register offset. They must reach the last
    // OUT word: at least 9.
    parameter AXI_ADDR_W = 16
) (
    // ---- AXI4-Lite control interface ----
    input  wire                      axi_clk,
    input  wire                      axi_rst,       // active-high
    input  wire [AXI_ADDR_W-1:0]     s_axi_awaddr,
    input  wire                      s_axi_awvalid,
    output wire                      s_axi_awready,
    input  wire [31:0]               s_axi_wdata,
    input  wire [3:0]                s_axi_wstrb,
    input  wire                      s_axi_wvalid,
    output wire                      s_axi_wready,
    output wire [1:0]                s_axi_bresp,
    output wire                      s_axi_bvalid,
    input  wire                      s_axi_bready,
    input  wire [AXI_ADDR_W-1:0]     s_axi_araddr,
    // Read burst length - 1. AXI4-Lite has no ARLEN: tie it to 0 for such a
    // master. Left open, a read does not end after one beat.
    input  wire [7:0]                s_axi_arlen,
    input  wire                      s_axi_arvalid,
    output wire                      s_axi_arready,
    output wire [31:0]               s_axi_rdata,
    output wire [1:0]                s_axi_rresp,
    output wire                      s_axi_rlast,   // last read-burst beat
    output wire                      s_axi_rvalid,
    input  wire                      s_axi_rready,

    // ---- Fabric-side probes ----
    input  wire [IN_W-1:0]           probe_in,      // any clock domain (2-FF synced)
    output wire [OUT_W-1:0]          probe_out      // axi_clk domain
);

    // Synthesis-safe traps: outputs past the port's range, or past the 16-bit
    // register address, could not be driven.
    localparam OUT_END = 32'h0100 + 4 * ((OUT_W + 31) / 32);
    generate
        if (AXI_ADDR_W < $clog2(OUT_END))
            AXI_ADDR_W_must_reach_the_last_OUT_word _addr_w_check_FAILED();
        if (OUT_END > 32'h10000)
            OUT_W_must_fit_the_register_map _out_w_check_FAILED();
    endgenerate

    wire seam_rst;

    reset_sync u_rst_seam (
        .clk(axi_clk), .arst(axi_rst), .srst(seam_rst)
    );

    // ---- AXI4-Lite -> register-bus seam ----
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    fcapz_axil_regbus #(.ADDR_W(AXI_ADDR_W), .REQUIRE_FULL_STRB(1), .REQUIRE_ALIGNED(1)) u_regbus (
        .axi_clk(axi_clk), .axi_rst(seam_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(s_axi_arlen), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(s_axi_rlast), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata), .reg_rst(1'b0)
    );

    // ---- EIO core: seam clocked by axi_clk ----
    // fcapz_eio's read mux is purely combinational on jtag_addr, and the regbus
    // holds reg_addr stable from S_RD through S_RCAP, so the N+2 capture instant
    // sees settled data without the core needing a read-enable input.
    fcapz_eio #(
        .IN_W(IN_W), .OUT_W(OUT_W)
    ) u_eio (
        .probe_in(probe_in), .probe_out(probe_out),
        .jtag_clk(axi_clk), .jtag_rst(seam_rst),
        .jtag_wr_en(reg_wr_en),
        .jtag_addr(reg_addr), .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata)
    );

    // reg_rd_en is unused: the EIO read mux is combinational and side-effect
    // free, so there is nothing to strobe.  Named here so lint sees it read.
    wire _unused_rd_en = reg_rd_en;

endmodule
