// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// The Arty examples use an 8-bit, 16-sample ELA. The system bus controls the
// ELA and reads the finished capture from RAM. A dedicated DMA master reads
// the ELA sample port when capture completes.
module arty_a7_ela #(
    parameter LOCK_EN = 0,
    parameter STARTUP_ARM = 0,
    parameter DEFAULT_TRIG_EXT = 0
) (
    input  wire              axi_clk,
    input  wire              axi_rst,
    input  wire              sample_clk,
    input  wire              sample_rst,
    input  wire [7:0]        probe_in,
    input  wire              trigger_in,
    output wire              trigger_out,
    output wire              armed_out,
    output wire              irq_out,
    input  wire              dma_pause,
    output wire              dma_stalled,
    output wire              dma_done,

    input  wire [31:0]       s_awaddr,
    input  wire [7:0]        s_awlen,
    input  wire [2:0]        s_awsize,
    input  wire [1:0]        s_awburst,
    input  wire              s_awvalid,
    output wire              s_awready,
    input  wire [31:0]       s_wdata,
    input  wire [3:0]        s_wstrb,
    input  wire              s_wlast,
    input  wire              s_wvalid,
    output wire              s_wready,
    output wire [1:0]        s_bresp,
    output wire              s_bvalid,
    input  wire              s_bready,
    input  wire [31:0]       s_araddr,
    input  wire [7:0]        s_arlen,
    input  wire [2:0]        s_arsize,
    input  wire [1:0]        s_arburst,
    input  wire              s_arvalid,
    output wire              s_arready,
    output wire [31:0]       s_rdata,
    output wire [1:0]        s_rresp,
    output wire              s_rlast,
    output wire              s_rvalid,
    input  wire              s_rready
);

    wire dma_rst;
    wire [15:0] g_awaddr, g_araddr;
    wire [31:0] g_wdata, g_rdata, core_rdata;
    wire [7:0]  g_arlen;
    wire [3:0]  g_wstrb;
    wire [1:0]  g_bresp, g_rresp;
    wire        g_awvalid, g_awready, g_wvalid, g_wready;
    wire        g_bvalid, g_bready;
    wire        g_arvalid, g_arready, g_rvalid, g_rready;

    wire        g_sample_arvalid, g_sample_arready, g_sample_rvalid;
    wire        g_sample_rready, g_sample_rlast;
    wire [31:0] g_sample_rdata;
    wire [1:0]  g_sample_rresp;

    fcapz_axi_guard #(.ADDR_W(16), .ELA_DATA_PORT(1), .ELA_LOCK_EN(LOCK_EN)) u_ela_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(s_awaddr), .s_awlen(s_awlen), .s_awsize(s_awsize),
        .s_awburst(s_awburst), .s_awvalid(s_awvalid), .s_awready(s_awready),
        .s_wdata(s_wdata), .s_wstrb(s_wstrb), .s_wlast(s_wlast),
        .s_wvalid(s_wvalid), .s_wready(s_wready),
        .s_bresp(s_bresp), .s_bvalid(s_bvalid), .s_bready(s_bready),
        .s_araddr(s_araddr), .s_arlen(s_arlen), .s_arsize(s_arsize),
        .s_arburst(s_arburst), .s_arvalid(s_arvalid), .s_arready(s_arready),
        .s_rdata(s_rdata), .s_rresp(s_rresp), .s_rlast(s_rlast),
        .s_rvalid(s_rvalid), .s_rready(s_rready),
        .m_awaddr(g_awaddr), .m_awvalid(g_awvalid), .m_awready(g_awready),
        .m_wdata(g_wdata), .m_wstrb(g_wstrb), .m_wvalid(g_wvalid), .m_wready(g_wready),
        .m_bresp(g_bresp), .m_bvalid(g_bvalid), .m_bready(g_bready),
        .m_araddr(g_araddr), .m_arlen(g_arlen), .m_arvalid(g_arvalid),
        .m_arready(g_arready),
        .m_rdata(g_rdata), .m_rresp(g_rresp), .m_rlast(g_rvalid),
        .m_rvalid(g_rvalid), .m_rready(g_rready),
        .sample_arvalid(g_sample_arvalid), .sample_arready(g_sample_arready),
        .sample_rdata(g_sample_rdata), .sample_rresp(g_sample_rresp),
        .sample_rlast(g_sample_rlast), .sample_rvalid(g_sample_rvalid),
        .sample_rready(g_sample_rready)
    );

    localparam [15:0] ADDR_CTRL = 16'h0004, ADDR_DATA_OFFSET = 16'h00F4;

    // sample_rst is asynchronous to axi_clk and capture_rst gates the DMA's
    // live AXI handshakes, so it asserts on a clock edge, like the ELA's own
    // register reset. The stretched request keeps a short pulse from being lost.
    wire capture_req;
    (* ASYNC_REG = "TRUE" *) reg [1:0] capture_rst_ff;
    initial capture_rst_ff = 2'b11;
    wire capture_rst = capture_rst_ff[1];
    reset_sync u_dma_rst (.clk(axi_clk), .arst(axi_rst), .srst(dma_rst));
    reset_sync #(.STAGES(4)) u_capture_req (.clk(axi_clk), .arst(sample_rst), .srst(capture_req));
    always @(posedge axi_clk) capture_rst_ff <= {capture_rst_ff[0], capture_req};

    // The DMA always reads the whole capture from offset zero. The software
    // DATA_OFFSET register selects a window in the resulting RAM.
    wire ctrl_write = g_bvalid && g_bready && (g_bresp == 2'b00);
    wire capture_clear = capture_rst ||
                         (ctrl_write && (g_awaddr == ADDR_CTRL) && (|g_wdata[1:0]));
    reg [31:0] data_offset;
    reg [4:0] offset_words;
    reg offset_reset_pending;

    wire read_offset = (g_araddr == ADDR_DATA_OFFSET) && (g_rresp == 2'b00);
    wire offset_response_stalled = read_offset && g_rvalid && !g_rready;
    assign g_rdata = read_offset ? data_offset : core_rdata;
    wire [31:0] core_wdata = (g_awaddr == ADDR_DATA_OFFSET) ? 32'd0 : g_wdata;

    always @(posedge axi_clk) begin
        if (dma_rst) begin
            offset_reset_pending <= 1'b0;
            data_offset <= 32'd0;
            offset_words <= 5'd0;
        end else if (capture_clear || offset_reset_pending) begin
            // Sample reset invalidates DMA without withdrawing an AXI beat.
            offset_words <= 5'd0;
            offset_reset_pending <= offset_response_stalled;
            if (!offset_response_stalled)
                data_offset <= 32'd0;
        end else if (ctrl_write && (g_awaddr == ADDR_DATA_OFFSET)) begin
            data_offset <= g_wdata;
            offset_words <= (g_wdata >= 32'd16) ? 5'd16 : g_wdata[4:0];
        end
    end

    wire dma_arvalid, dma_arready, dma_rvalid, dma_rlast, dma_rready;
    wire [31:0] dma_rdata;
    wire [1:0] dma_rresp;

    fcapz_ela_axi #(
        .SAMPLE_W(8), .DEPTH(16),
        .DECIM_EN(1), .EXT_TRIG_EN(1),
        .AXI_ADDR_W(16), .LOCK_EN(LOCK_EN),
        .STARTUP_ARM(STARTUP_ARM), .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT)
    ) u_ela (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(g_awaddr), .s_axi_awvalid(g_awvalid), .s_axi_awready(g_awready),
        .s_axi_wdata(core_wdata), .s_axi_wstrb(g_wstrb), .s_axi_wvalid(g_wvalid), .s_axi_wready(g_wready),
        .s_axi_bresp(g_bresp), .s_axi_bvalid(g_bvalid), .s_axi_bready(g_bready),
        .s_axi_araddr(g_araddr), .s_axi_arvalid(g_arvalid), .s_axi_arready(g_arready),
        .s_axi_rdata(core_rdata), .s_axi_rresp(g_rresp), .s_axi_rvalid(g_rvalid), .s_axi_rready(g_rready),
        .s_sample_axi_araddr(16'h0100), .s_sample_axi_arlen(8'd15),
        .s_sample_axi_arid(4'd0), .s_sample_axi_arsize(3'd2), .s_sample_axi_arburst(2'b01),
        .s_sample_axi_arvalid(dma_arvalid), .s_sample_axi_arready(dma_arready),
        .s_sample_axi_rdata(dma_rdata), .s_sample_axi_rid(), .s_sample_axi_rresp(dma_rresp),
        .s_sample_axi_rlast(dma_rlast), .s_sample_axi_rvalid(dma_rvalid),
        .s_sample_axi_rready(dma_rready),
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(trigger_in), .trigger_out(trigger_out), .armed_out(armed_out),
        .irq_out(irq_out)
    );

    arty_a7_ela_dma u_dma (
        .clk(axi_clk), .rst(dma_rst),
        .capture_done(irq_out), .capture_clear(capture_clear),
        .pause(dma_pause), .stalled(dma_stalled), .done(dma_done),
        .m_arvalid(dma_arvalid), .m_arready(dma_arready),
        .m_rdata(dma_rdata[7:0]), .m_rresp(dma_rresp), .m_rlast(dma_rlast),
        .m_rvalid(dma_rvalid), .m_rready(dma_rready),
        .data_offset(offset_words), .s_araddr(g_araddr), .s_arlen(g_arlen),
        .s_arvalid(g_sample_arvalid), .s_arready(g_sample_arready),
        .s_rdata(g_sample_rdata), .s_rresp(g_sample_rresp), .s_rlast(g_sample_rlast),
        .s_rvalid(g_sample_rvalid), .s_rready(g_sample_rready)
    );
endmodule
