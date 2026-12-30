// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Template: fcapz_ela_deep over JTAG on Gowin.  Copy and edit.
//
//   jtag_tap_gowin  ->  jtag_reg_iface_gowin  ->  fcapz_ela_deep  ->  AXI4
//
// Gowin's GW_JTAG runs the scan logic on a fabric clock (clk), with
// separate shift-in and shift-out strobes and two user chains as 2-bit
// vectors, so it has its own register adapter.  The JTAG pins come in as
// pads.  See ela_deep_jtag_top.v for the host side.
module ela_deep_gowin_top #(
    parameter SAMPLE_W        = 32,
    parameter TRIG_STAGES     = 1,
    parameter AXI_DATA_W      = 128,
    parameter AXI_ADDR_W      = 32,
    parameter AXI_ID_W        = 4,
    // 0 = portable FIFO, 1 = AMD XPM FIFO (AMD parts only)
    parameter ASYNC_FIFO_IMPL = 0,
    parameter CHAIN           = 1   // 1 = ER1, 2 = ER2
) (
    // Fabric clock that runs the JTAG logic and the register bus
    input  wire                    clk,
    output wire                    jtag_activity,
    // Signals to record, on their own clock
    input  wire                    sample_clk,
    input  wire                    sample_rst,
    input  wire [SAMPLE_W-1:0]     probe_in,
    output wire                    trigger_out,
    output wire                    armed_out,
    // JTAG pads
    input  wire                    tms_pad_i,
    input  wire                    tck_pad_i,
    input  wire                    tdi_pad_i,
    output wire                    tdo_pad_o,
    // AXI4 write master into the memory that holds the ring (DDR, HBM,
    // block RAM).  Write channels only: something else reads the ring back.
    input  wire                    axi_clk,
    input  wire                    axi_rst,
    output wire [AXI_ID_W-1:0]     m_axi_awid,
    output wire [AXI_ADDR_W-1:0]   m_axi_awaddr,
    output wire [7:0]              m_axi_awlen,
    output wire [2:0]              m_axi_awsize,
    output wire [1:0]              m_axi_awburst,
    output wire                    m_axi_awlock,
    output wire [3:0]              m_axi_awcache,
    output wire [2:0]              m_axi_awprot,
    output wire [3:0]              m_axi_awqos,
    output wire                    m_axi_awvalid,
    input  wire                    m_axi_awready,
    output wire [AXI_DATA_W-1:0]   m_axi_wdata,
    output wire [AXI_DATA_W/8-1:0] m_axi_wstrb,
    output wire                    m_axi_wlast,
    output wire                    m_axi_wvalid,
    input  wire                    m_axi_wready,
    input  wire [AXI_ID_W-1:0]     m_axi_bid,
    input  wire [1:0]              m_axi_bresp,
    input  wire                    m_axi_bvalid,
    output wire                    m_axi_bready
);

    localparam CHAIN_IDX = CHAIN - 1;

    // ---- TAP ----
    wire       tap_tdi;
    wire [1:0] tap_tdo, tap_capture, tap_update, tap_sel;
    wire [1:0] tap_shift_in, tap_shift_out;

    jtag_tap_gowin u_tap (
        .sysclk(clk),
        .activity(jtag_activity),
        .tdi(tap_tdi), .tdo(tap_tdo),
        .capture(tap_capture),
        .shift_in(tap_shift_in), .shift_out(tap_shift_out),
        .update(tap_update), .sel(tap_sel),
        .tms_pad_i(tms_pad_i), .tck_pad_i(tck_pad_i),
        .tdi_pad_i(tdi_pad_i), .tdo_pad_o(tdo_pad_o)
    );

    // The other user chain has no register bus.
    assign tap_tdo[1 - CHAIN_IDX] = 1'b0;

    // ---- Register bus ----
    wire        reg_rst, reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;
    wire        tap_arst;

    reset_sync u_rst_sync (
        .clk(clk), .arst(sample_rst), .srst(tap_arst)
    );

    // Clock the core from clk itself, not from reg_clk (issue 108).
    jtag_reg_iface_gowin u_reg (
        .arst(tap_arst),
        .tck(clk), .tdi(tap_tdi), .tdo(tap_tdo[CHAIN_IDX]),
        .capture(tap_capture[CHAIN_IDX]),
        .shift_in_en(tap_shift_in[CHAIN_IDX]),
        .shift_out_en(tap_shift_out[CHAIN_IDX]),
        .update(tap_update[CHAIN_IDX]), .sel(tap_sel[CHAIN_IDX]),
        .reg_clk(), .reg_rst(reg_rst),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata),
        .reg_rdata(reg_rdata)
    );

    // ---- Deep ELA: ELA registers at 0x0000, recorder at 0x7F00 ----
    fcapz_ela_deep #(
        .SAMPLE_W(SAMPLE_W), .TRIG_STAGES(TRIG_STAGES),
        .AXI_DATA_W(AXI_DATA_W), .AXI_ADDR_W(AXI_ADDR_W), .AXI_ID_W(AXI_ID_W),
        .ASYNC_FIFO_IMPL(ASYNC_FIFO_IMPL)
    ) u_deep (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in), .trigger_in(1'b0),
        .trigger_out(trigger_out), .armed_out(armed_out),
        .jtag_clk(clk), .jtag_rst(reg_rst),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en),
        .jtag_addr(reg_addr), .jtag_wdata(reg_wdata),
        .jtag_rdata(reg_rdata),
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .m_axi_awid(m_axi_awid), .m_axi_awaddr(m_axi_awaddr),
        .m_axi_awlen(m_axi_awlen), .m_axi_awsize(m_axi_awsize),
        .m_axi_awburst(m_axi_awburst), .m_axi_awlock(m_axi_awlock),
        .m_axi_awcache(m_axi_awcache), .m_axi_awprot(m_axi_awprot),
        .m_axi_awqos(m_axi_awqos),
        .m_axi_awvalid(m_axi_awvalid), .m_axi_awready(m_axi_awready),
        .m_axi_wdata(m_axi_wdata), .m_axi_wstrb(m_axi_wstrb),
        .m_axi_wlast(m_axi_wlast),
        .m_axi_wvalid(m_axi_wvalid), .m_axi_wready(m_axi_wready),
        .m_axi_bid(m_axi_bid), .m_axi_bresp(m_axi_bresp),
        .m_axi_bvalid(m_axi_bvalid), .m_axi_bready(m_axi_bready)
    );

endmodule
