// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Kria KV260 design for fcapz_dcb recording into the PS DDR.
//
// The same cores as kv260_dcb_top.v, but the ring lives in the PS DDR,
// reached through S_AXI_HP0_FPD (see create_ps_hp_bd.tcl).  The recorder
// writes 128-bit beats; the bridge reads the ring back over the same port.
// Which DDR the ring may use is the host's business: on Linux, a buffer
// held from a CMA DMA heap (board/dcb_buffer.py) keeps the kernel off
// it.  Everything runs on pl_clk0; the probe is a free-running 16-bit
// counter that the ELA and the recorder both see.
//
//   USER1  fcapz_ela (16-bit, EXT_TRIG_EN=1): its trigger_out triggers the
//          recorder
//   USER2  fcapz_dcb register seam (jtag_reg_iface)
//   USER4  fcapz_ejtagaxi: reads the ring back
//
//   recorder (128-bit) -> S_AXI_REC \
//                                     SmartConnect -> S_AXI_HP0_FPD -> DDR
//   bridge   (32-bit)  -> S_AXI_BRG /
module kv260_dcb_ps_top;

    // ---- Clock and power-on reset ----
    wire clk;

    // 32 cycles: the SmartConnect wants its reset held for at least 16.
    reg [31:0] por_pipe = 32'hFFFF_FFFF;
    always @(posedge clk)
        por_pipe <= {por_pipe[30:0], 1'b0};
    wire rst = por_pipe[31];

    reg [15:0] counter = 16'd0;
    always @(posedge clk)
        counter <= counter + 1'b1;

    // ---- USER1: ELA, trigger source ----
    wire ela_trigger;

    fcapz_ela_xilinxus #(
        .SAMPLE_W   (16),
        .DEPTH      (1024),
        .EXT_TRIG_EN(1),
        .CTRL_CHAIN (1)
    ) u_ela (
        .sample_clk(clk), .sample_rst(rst),
        .probe_in(counter), .trigger_in(1'b0),
        .trigger_out(ela_trigger), .armed_out(),
        .eio_probe_in(1'b0), .eio_probe_out()
    );

    // ---- USER2: recorder register seam ----
    wire tap_tck, tap_tdi, tap_tdo;
    wire tap_capture, tap_shift, tap_update, tap_sel;
    wire        rec_jrst, rec_wr_en, rec_rd_en;
    wire [15:0] rec_addr;
    wire [31:0] rec_wdata, rec_rdata;

    jtag_tap_xilinx7 #(.CHAIN(2)) u_rec_tap (
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel),
        .tlr()
    );

    // The core is clocked from tap_tck, not reg_clk (issue 108).
    jtag_reg_iface u_rec_reg (
        .arst(1'b0),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo), .tdo_next(),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel),
        .reg_clk(), .reg_rst(rec_jrst),
        .reg_wr_en(rec_wr_en), .reg_rd_en(rec_rd_en),
        .reg_addr(rec_addr), .reg_wdata(rec_wdata),
        .reg_rdata(rec_rdata)
    );

    // ---- Recorder ----
    wire [3:0]   r_awid, r_bid;
    wire [31:0]  r_awaddr;
    wire [7:0]   r_awlen;
    wire [2:0]   r_awsize, r_awprot;
    wire [1:0]   r_awburst, r_bresp;
    wire         r_awlock;
    wire [3:0]   r_awcache, r_awqos;
    wire         r_awvalid, r_awready;
    wire [127:0] r_wdata;
    wire [15:0]  r_wstrb;
    wire         r_wlast, r_wvalid, r_wready;
    wire         r_bvalid, r_bready;

    fcapz_dcb #(
        .SAMPLE_W       (16),
        .AXI_DATA_W     (128),
        .AXI_ADDR_W     (32),
        .AXI_ID_W       (4),
        .BURST_LEN      (16),
        .MAX_OUTSTANDING(8),
        .FIFO_DEPTH     (512),
        .ASYNC_FIFO_IMPL(1)
    ) u_rec (
        .sample_clk(clk), .sample_rst(rst),
        .probe_in(counter), .trigger_in(ela_trigger), .armed_out(),
        .jtag_clk(tap_tck), .jtag_rst(rec_jrst),
        .jtag_wr_en(rec_wr_en), .jtag_rd_en(rec_rd_en),
        .jtag_addr(rec_addr), .jtag_wdata(rec_wdata),
        .jtag_rdata(rec_rdata),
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

    // ---- USER4: EJTAG-AXI bridge (readback) ----
    wire [31:0] b_awaddr, b_wdata, b_araddr, b_rdata;
    wire [7:0]  b_awlen, b_arlen;
    wire [2:0]  b_awsize, b_arsize, b_awprot, b_arprot;
    wire [1:0]  b_awburst, b_arburst, b_bresp, b_rresp;
    wire [3:0]  b_wstrb;
    wire        b_awvalid, b_awready, b_wvalid, b_wready, b_wlast;
    wire        b_bvalid, b_bready;
    wire        b_arvalid, b_arready, b_rvalid, b_rready, b_rlast;

    fcapz_ejtagaxi_xilinxus #(
        .ADDR_W(32), .DATA_W(32),
        .FIFO_DEPTH(16),
        .CMD_FIFO_DEPTH(16),
        .RESP_FIFO_DEPTH(16),
        .CMD_FIFO_MEMORY_TYPE("distributed"),
        .TIMEOUT(4096),
        .DEBUG_EN(0),
        .STREAM_EN(1),
        .CHAIN(4)
    ) u_ejtagaxi (
        .axi_clk(clk),
        .axi_rst(rst),
        .m_axi_awaddr(b_awaddr), .m_axi_awlen(b_awlen),
        .m_axi_awsize(b_awsize), .m_axi_awburst(b_awburst),
        .m_axi_awvalid(b_awvalid), .m_axi_awready(b_awready),
        .m_axi_awprot(b_awprot),
        .m_axi_wdata(b_wdata), .m_axi_wstrb(b_wstrb),
        .m_axi_wvalid(b_wvalid), .m_axi_wready(b_wready),
        .m_axi_wlast(b_wlast),
        .m_axi_bresp(b_bresp), .m_axi_bvalid(b_bvalid),
        .m_axi_bready(b_bready),
        .m_axi_araddr(b_araddr), .m_axi_arlen(b_arlen),
        .m_axi_arsize(b_arsize), .m_axi_arburst(b_arburst),
        .m_axi_arvalid(b_arvalid), .m_axi_arready(b_arready),
        .m_axi_arprot(b_arprot),
        .m_axi_rdata(b_rdata), .m_axi_rresp(b_rresp),
        .m_axi_rvalid(b_rvalid), .m_axi_rready(b_rready),
        .m_axi_rlast(b_rlast)
    );

    // ---- PS: clock, HP0 through a SmartConnect ----
    kv260_ps_hp_wrapper u_ps (
        .pl_clk0(clk),
        .aresetn(!rst),

        .S_AXI_REC_awid(r_awid), .S_AXI_REC_awaddr(r_awaddr),
        .S_AXI_REC_awlen(r_awlen), .S_AXI_REC_awsize(r_awsize),
        .S_AXI_REC_awburst(r_awburst), .S_AXI_REC_awlock(r_awlock),
        .S_AXI_REC_awcache(r_awcache), .S_AXI_REC_awprot(r_awprot),
        .S_AXI_REC_awqos(r_awqos),
        .S_AXI_REC_awvalid(r_awvalid), .S_AXI_REC_awready(r_awready),
        .S_AXI_REC_wdata(r_wdata), .S_AXI_REC_wstrb(r_wstrb),
        .S_AXI_REC_wlast(r_wlast),
        .S_AXI_REC_wvalid(r_wvalid), .S_AXI_REC_wready(r_wready),
        .S_AXI_REC_bid(r_bid), .S_AXI_REC_bresp(r_bresp),
        .S_AXI_REC_bvalid(r_bvalid), .S_AXI_REC_bready(r_bready),

        .S_AXI_BRG_awaddr(b_awaddr), .S_AXI_BRG_awlen(b_awlen),
        .S_AXI_BRG_awsize(b_awsize), .S_AXI_BRG_awburst(b_awburst),
        .S_AXI_BRG_awprot(b_awprot), .S_AXI_BRG_awlock(1'b0),
        .S_AXI_BRG_awcache(4'b0011), .S_AXI_BRG_awqos(4'd0),
        .S_AXI_BRG_awvalid(b_awvalid), .S_AXI_BRG_awready(b_awready),
        .S_AXI_BRG_wdata(b_wdata), .S_AXI_BRG_wstrb(b_wstrb),
        .S_AXI_BRG_wlast(b_wlast),
        .S_AXI_BRG_wvalid(b_wvalid), .S_AXI_BRG_wready(b_wready),
        .S_AXI_BRG_bresp(b_bresp),
        .S_AXI_BRG_bvalid(b_bvalid), .S_AXI_BRG_bready(b_bready),
        .S_AXI_BRG_araddr(b_araddr), .S_AXI_BRG_arlen(b_arlen),
        .S_AXI_BRG_arsize(b_arsize), .S_AXI_BRG_arburst(b_arburst),
        .S_AXI_BRG_arprot(b_arprot), .S_AXI_BRG_arlock(1'b0),
        .S_AXI_BRG_arcache(4'b0011), .S_AXI_BRG_arqos(4'd0),
        .S_AXI_BRG_arvalid(b_arvalid), .S_AXI_BRG_arready(b_arready),
        .S_AXI_BRG_rdata(b_rdata), .S_AXI_BRG_rresp(b_rresp),
        .S_AXI_BRG_rlast(b_rlast),
        .S_AXI_BRG_rvalid(b_rvalid), .S_AXI_BRG_rready(b_rready)
    );

endmodule
