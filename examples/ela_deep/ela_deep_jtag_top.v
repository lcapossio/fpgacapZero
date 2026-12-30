// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Template: fcapz_ela_deep over JTAG on AMD 7-series, UltraScale(+) and
// Intel/Altera parts.  Copy it into your design and edit it; it is a
// starting point, not a library wrapper.
//
//   jtag_tap_<vendor>  ->  jtag_reg_iface  ->  fcapz_ela_deep  ->  AXI4 writes
//
// Other parts: jtag_tap_xilinxus and jtag_tap_intel have the same ports as
// jtag_tap_xilinx7, so only the module name changes.  Lattice ECP5 is in
// ela_deep_ecp5_top.v (it needs tdo_next), Gowin in ela_deep_gowin_top.v.
// A CPU-controlled design uses ela_deep_axil_top.v instead.
//
// Host: the core answers on CHAIN as an ELA with COMPARE_CAPS bit 24 set;
// run captures with DeepCapture.arm_embedded() or
// `fcapz dcb-capture --deep-ela`.  Read the ring back with any AXI master
// that reaches the memory (fcapz_ejtagaxi on another chain, or a CPU).
module ela_deep_jtag_top #(
    parameter SAMPLE_W        = 32,
    parameter TRIG_STAGES     = 1,
    parameter AXI_DATA_W      = 128,
    parameter AXI_ADDR_W      = 32,
    parameter AXI_ID_W        = 4,
    // 0 = portable FIFO, 1 = AMD XPM FIFO (AMD parts only)
    parameter ASYNC_FIFO_IMPL = 0,
    parameter CHAIN           = 1   // USER chain of the register bus
) (
    // Signals to record, on their own clock
    input  wire                    sample_clk,
    input  wire                    sample_rst,
    input  wire [SAMPLE_W-1:0]     probe_in,
    output wire                    trigger_out,
    output wire                    armed_out,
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

    // ---- TAP ----
    wire tap_tck, tap_tdi, tap_tdo;
    wire tap_capture, tap_shift, tap_update, tap_sel;

    jtag_tap_xilinx7 #(.CHAIN(CHAIN)) u_tap (
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel),
        .tlr()
    );

    // ---- Register bus ----
    wire        reg_rst, reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;
    wire        tap_arst;

    // sample_rst resets the register bus too, in the TCK domain.
    reset_sync u_rst_sync (
        .clk(tap_tck), .arst(sample_rst), .srst(tap_arst)
    );

    // Clock the core from tap_tck itself, not from reg_clk: a second clock
    // buffer in series can break reads (issue 108).
    jtag_reg_iface u_reg (
        .arst(tap_arst),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo), .tdo_next(),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel),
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
        .jtag_clk(tap_tck), .jtag_rst(reg_rst),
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
