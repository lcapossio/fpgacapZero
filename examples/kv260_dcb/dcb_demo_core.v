// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Recorder datapath of the KV260 deep capture buffer bring-up design, without the
// JTAG primitives so that it simulates as is:
//
//   probe_in, trigger_in -> fcapz_dcb -> s0 \
//                                               fcapz_axi_interconnect -> axi4_bram
//   EJTAG-AXI bridge (s1_axi_*) ------------> s1 /
//
// The block RAM stands in for external memory; the bridge reads the ring
// back through the same interconnect.
module dcb_demo_core #(
    parameter SAMPLE_W        = 16,
    parameter BUF_WORDS       = 65536,  // 32-bit words of block RAM
    parameter ASYNC_FIFO_IMPL = 0
) (
    input  wire                clk,
    input  wire                rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    input  wire                trigger_in,
    output wire                armed_out,
    // Recorder register seam
    input  wire                jtag_clk,
    input  wire                jtag_rst,
    input  wire                jtag_wr_en,
    input  wire                jtag_rd_en,
    input  wire [15:0]         jtag_addr,
    input  wire [31:0]         jtag_wdata,
    output wire [31:0]         jtag_rdata,
    // Second master (EJTAG-AXI bridge): 32-bit AXI4, no IDs
    input  wire [31:0]         s1_axi_awaddr,
    input  wire [7:0]          s1_axi_awlen,
    input  wire [2:0]          s1_axi_awsize,
    input  wire [1:0]          s1_axi_awburst,
    input  wire [2:0]          s1_axi_awprot,
    input  wire                s1_axi_awvalid,
    output wire                s1_axi_awready,
    input  wire [31:0]         s1_axi_wdata,
    input  wire [3:0]          s1_axi_wstrb,
    input  wire                s1_axi_wlast,
    input  wire                s1_axi_wvalid,
    output wire                s1_axi_wready,
    output wire [1:0]          s1_axi_bresp,
    output wire                s1_axi_bvalid,
    input  wire                s1_axi_bready,
    input  wire [31:0]         s1_axi_araddr,
    input  wire [7:0]          s1_axi_arlen,
    input  wire [2:0]          s1_axi_arsize,
    input  wire [1:0]          s1_axi_arburst,
    input  wire [2:0]          s1_axi_arprot,
    input  wire                s1_axi_arvalid,
    output wire                s1_axi_arready,
    output wire [31:0]         s1_axi_rdata,
    output wire [1:0]          s1_axi_rresp,
    output wire                s1_axi_rlast,
    output wire                s1_axi_rvalid,
    input  wire                s1_axi_rready
);
    // ---- Recorder (master s0) ----
    wire [3:0]  r_awid;   wire [31:0] r_awaddr; wire [7:0] r_awlen;
    wire [2:0]  r_awsize; wire [1:0]  r_awburst; wire      r_awlock;
    wire [3:0]  r_awcache; wire [2:0] r_awprot; wire [3:0] r_awqos;
    wire        r_awvalid, r_awready;
    wire [31:0] r_wdata;  wire [3:0]  r_wstrb;
    wire        r_wlast, r_wvalid, r_wready;
    wire [3:0]  r_bid;    wire [1:0]  r_bresp;
    wire        r_bvalid, r_bready;

    fcapz_dcb #(
        .SAMPLE_W       (SAMPLE_W),
        .AXI_DATA_W     (32),
        .AXI_ADDR_W     (32),
        .AXI_ID_W       (4),
        .BURST_LEN      (16),
        .MAX_OUTSTANDING(4),
        .FIFO_DEPTH     (512),
        .ASYNC_FIFO_IMPL(ASYNC_FIFO_IMPL)
    ) u_rec (
        .sample_clk(clk), .sample_rst(rst),
        .probe_in(probe_in), .trigger_in(trigger_in), .armed_out(armed_out),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .axi_clk(clk), .axi_rst(rst),
        .m_axi_awid(r_awid), .m_axi_awaddr(r_awaddr), .m_axi_awlen(r_awlen),
        .m_axi_awsize(r_awsize), .m_axi_awburst(r_awburst),
        .m_axi_awlock(r_awlock), .m_axi_awcache(r_awcache),
        .m_axi_awprot(r_awprot), .m_axi_awqos(r_awqos),
        .m_axi_awvalid(r_awvalid), .m_axi_awready(r_awready),
        .m_axi_wdata(r_wdata), .m_axi_wstrb(r_wstrb), .m_axi_wlast(r_wlast),
        .m_axi_wvalid(r_wvalid), .m_axi_wready(r_wready),
        .m_axi_bid(r_bid), .m_axi_bresp(r_bresp),
        .m_axi_bvalid(r_bvalid), .m_axi_bready(r_bready),
        .seq_bump(1'b0), .arm_launch_out(), .arm_take_out(), .trig_ready_out()
    );

    // ---- Interconnect -> block RAM ----
    wire [4:0]  m_awid, m_bid, m_arid, m_rid;
    wire [31:0] m_awaddr, m_wdata, m_araddr, m_rdata;
    wire [7:0]  m_awlen, m_arlen;
    wire [3:0]  m_wstrb;
    wire [1:0]  m_bresp, m_rresp;
    wire        m_awvalid, m_awready, m_wlast, m_wvalid, m_wready;
    wire        m_bvalid, m_bready, m_arvalid, m_arready;
    wire        m_rlast, m_rvalid, m_rready;

    fcapz_axi_interconnect u_ic (
        .aclk(clk), .aresetn(!rst),
        // s0: recorder (write only)
        .s0_axi_awvalid(r_awvalid), .s0_axi_awready(r_awready),
        .s0_axi_awaddr(r_awaddr), .s0_axi_awid(r_awid),
        .s0_axi_awregion(4'd0), .s0_axi_awlen(r_awlen),
        .s0_axi_awsize(r_awsize), .s0_axi_awburst(r_awburst),
        .s0_axi_awlock(r_awlock), .s0_axi_awcache(r_awcache),
        .s0_axi_awqos(r_awqos), .s0_axi_awprot(r_awprot),
        .s0_axi_wvalid(r_wvalid), .s0_axi_wready(r_wready),
        .s0_axi_wdata(r_wdata), .s0_axi_wstrb(r_wstrb),
        .s0_axi_wlast(r_wlast),
        .s0_axi_bvalid(r_bvalid), .s0_axi_bready(r_bready),
        .s0_axi_bid(r_bid), .s0_axi_bresp(r_bresp),
        .s0_axi_arvalid(1'b0), .s0_axi_arready(),
        .s0_axi_araddr(32'd0), .s0_axi_arid(4'd0),
        .s0_axi_arregion(4'd0), .s0_axi_arlen(8'd0),
        .s0_axi_arsize(3'd2), .s0_axi_arburst(2'b01),
        .s0_axi_arlock(1'b0), .s0_axi_arcache(4'd0),
        .s0_axi_arqos(4'd0), .s0_axi_arprot(3'd0),
        .s0_axi_rvalid(), .s0_axi_rready(1'b1),
        .s0_axi_rdata(), .s0_axi_rid(), .s0_axi_rresp(), .s0_axi_rlast(),
        // s1: EJTAG-AXI bridge
        .s1_axi_awvalid(s1_axi_awvalid), .s1_axi_awready(s1_axi_awready),
        .s1_axi_awaddr(s1_axi_awaddr), .s1_axi_awid(4'd0),
        .s1_axi_awregion(4'd0), .s1_axi_awlen(s1_axi_awlen),
        .s1_axi_awsize(s1_axi_awsize), .s1_axi_awburst(s1_axi_awburst),
        .s1_axi_awlock(1'b0), .s1_axi_awcache(4'd0),
        .s1_axi_awqos(4'd0), .s1_axi_awprot(s1_axi_awprot),
        .s1_axi_wvalid(s1_axi_wvalid), .s1_axi_wready(s1_axi_wready),
        .s1_axi_wdata(s1_axi_wdata), .s1_axi_wstrb(s1_axi_wstrb),
        .s1_axi_wlast(s1_axi_wlast),
        .s1_axi_bvalid(s1_axi_bvalid), .s1_axi_bready(s1_axi_bready),
        .s1_axi_bid(), .s1_axi_bresp(s1_axi_bresp),
        .s1_axi_arvalid(s1_axi_arvalid), .s1_axi_arready(s1_axi_arready),
        .s1_axi_araddr(s1_axi_araddr), .s1_axi_arid(4'd0),
        .s1_axi_arregion(4'd0), .s1_axi_arlen(s1_axi_arlen),
        .s1_axi_arsize(s1_axi_arsize), .s1_axi_arburst(s1_axi_arburst),
        .s1_axi_arlock(1'b0), .s1_axi_arcache(4'd0),
        .s1_axi_arqos(4'd0), .s1_axi_arprot(s1_axi_arprot),
        .s1_axi_rvalid(s1_axi_rvalid), .s1_axi_rready(s1_axi_rready),
        .s1_axi_rdata(s1_axi_rdata), .s1_axi_rid(),
        .s1_axi_rresp(s1_axi_rresp), .s1_axi_rlast(s1_axi_rlast),
        // m0: block RAM
        .m0_axi_awvalid(m_awvalid), .m0_axi_awready(m_awready),
        .m0_axi_awaddr(m_awaddr), .m0_axi_awid(m_awid),
        .m0_axi_awregion(), .m0_axi_awlen(m_awlen), .m0_axi_awsize(),
        .m0_axi_awburst(), .m0_axi_awlock(), .m0_axi_awcache(),
        .m0_axi_awqos(), .m0_axi_awprot(),
        .m0_axi_wvalid(m_wvalid), .m0_axi_wready(m_wready),
        .m0_axi_wdata(m_wdata), .m0_axi_wstrb(m_wstrb),
        .m0_axi_wlast(m_wlast),
        .m0_axi_bvalid(m_bvalid), .m0_axi_bready(m_bready),
        .m0_axi_bid(m_bid), .m0_axi_bresp(m_bresp),
        .m0_axi_arvalid(m_arvalid), .m0_axi_arready(m_arready),
        .m0_axi_araddr(m_araddr), .m0_axi_arid(m_arid),
        .m0_axi_arregion(), .m0_axi_arlen(m_arlen), .m0_axi_arsize(),
        .m0_axi_arburst(), .m0_axi_arlock(), .m0_axi_arcache(),
        .m0_axi_arqos(), .m0_axi_arprot(),
        .m0_axi_rvalid(m_rvalid), .m0_axi_rready(m_rready),
        .m0_axi_rdata(m_rdata), .m0_axi_rid(m_rid),
        .m0_axi_rresp(m_rresp), .m0_axi_rlast(m_rlast)
    );

    axi4_bram #(.ADDR_W(32), .DATA_W(32), .ID_W(5), .WORDS(BUF_WORDS)) u_mem (
        .clk(clk), .rst(rst),
        .s_axi_awid(m_awid), .s_axi_awaddr(m_awaddr), .s_axi_awlen(m_awlen),
        .s_axi_awvalid(m_awvalid), .s_axi_awready(m_awready),
        .s_axi_wdata(m_wdata), .s_axi_wstrb(m_wstrb), .s_axi_wlast(m_wlast),
        .s_axi_wvalid(m_wvalid), .s_axi_wready(m_wready),
        .s_axi_bid(m_bid), .s_axi_bresp(m_bresp),
        .s_axi_bvalid(m_bvalid), .s_axi_bready(m_bready),
        .s_axi_arid(m_arid), .s_axi_araddr(m_araddr), .s_axi_arlen(m_arlen),
        .s_axi_arvalid(m_arvalid), .s_axi_arready(m_arready),
        .s_axi_rid(m_rid), .s_axi_rdata(m_rdata), .s_axi_rresp(m_rresp),
        .s_axi_rlast(m_rlast), .s_axi_rvalid(m_rvalid),
        .s_axi_rready(m_rready)
    );
endmodule
