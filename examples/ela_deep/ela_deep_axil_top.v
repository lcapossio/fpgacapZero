// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Template: fcapz_ela_deep controlled by a CPU or other AXI master through
// AXI4-Lite.  Copy and edit.
//
//   s_axi (AXI4-Lite)  ->  fcapz_axil_regbus  ->  fcapz_ela_deep  ->  m_axi
//
// The AXI-Lite byte address is the register offset: ELA registers from
// 0x0000, the recorder's from 0x7F00.  Give the slave a 64 KB window.
//
// REJECT_DATA_READS must stay 0.  fcapz_ela_axi sets it to 1 because its
// samples are on another port, and with 1 the adapter refuses every read
// from 0x0100 to 0xFFF3, the recorder's registers included.
//
// The control slave and the write master may run on different clocks.  The
// CPU (or any AXI master on the memory's interconnect) reads the ring back.
module ela_deep_axil_top #(
    parameter SAMPLE_W        = 32,
    parameter TRIG_STAGES     = 1,
    parameter AXI_DATA_W      = 128,
    parameter AXI_ADDR_W      = 32,
    parameter AXI_ID_W        = 4,
    // 0 = portable FIFO, 1 = AMD XPM FIFO (AMD parts only)
    parameter ASYNC_FIFO_IMPL = 0
) (
    // Signals to record, on their own clock
    input  wire                    sample_clk,
    input  wire                    sample_rst,
    input  wire [SAMPLE_W-1:0]     probe_in,
    output wire                    trigger_out,
    output wire                    armed_out,
    // AXI4-Lite control slave
    input  wire                    s_axi_aclk,
    input  wire                    s_axi_arst,   // active high
    input  wire [15:0]             s_axi_awaddr,
    input  wire                    s_axi_awvalid,
    output wire                    s_axi_awready,
    input  wire [31:0]             s_axi_wdata,
    input  wire [3:0]              s_axi_wstrb,
    input  wire                    s_axi_wvalid,
    output wire                    s_axi_wready,
    output wire [1:0]              s_axi_bresp,
    output wire                    s_axi_bvalid,
    input  wire                    s_axi_bready,
    input  wire [15:0]             s_axi_araddr,
    input  wire                    s_axi_arvalid,
    output wire                    s_axi_arready,
    output wire [31:0]             s_axi_rdata,
    output wire [1:0]              s_axi_rresp,
    output wire                    s_axi_rvalid,
    input  wire                    s_axi_rready,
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

    // ---- Register bus ----
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    // Registers take whole aligned words: anything else gets SLVERR.
    fcapz_axil_regbus #(
        .ADDR_W(16),
        .REQUIRE_FULL_STRB(1),
        .REQUIRE_ALIGNED(1),
        .REJECT_DATA_READS(0)
    ) u_regbus (
        .axi_clk(s_axi_aclk), .axi_rst(s_axi_arst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid),
        .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb),
        .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid),
        .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(8'd0),
        .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp),
        .s_axi_rlast(), .s_axi_rvalid(s_axi_rvalid),
        .s_axi_rready(s_axi_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata),
        .reg_rdata(reg_rdata),
        .reg_rst(1'b0)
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
        .jtag_clk(s_axi_aclk), .jtag_rst(s_axi_arst),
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
