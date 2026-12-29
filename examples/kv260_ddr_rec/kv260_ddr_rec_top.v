// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// Kria KV260 bring-up design for fcapz_ddr_rec, the deep-capture recorder.
//
// A 256 KB block RAM stands in for external memory, so the board's PS DDR
// (owned by Linux) is never touched.  Everything runs on pl_clk0; the probe
// is a free-running 16-bit counter that the ELA and the recorder both see.
//
//   USER1  fcapz_ela (16-bit, EXT_TRIG_EN=1): its trigger_out triggers the
//          recorder, so the ELA's trigger logic picks the recorded trigger
//   USER2  fcapz_ddr_rec register seam (jtag_reg_iface)
//   USER4  fcapz_ejtagaxi: reads the ring back through the interconnect
//
//   recorder -> s0 \
//                    fcapz_axi_interconnect -> axi4_bram (64K x 32)
//   bridge   -> s1 /
module kv260_ddr_rec_top;

    // ---- Clock and power-on reset ----
    wire clk;

    kv260_ps_wrapper u_ps (
        .pl_clk0(clk)
    );

    (* ASYNC_REG = "TRUE" *) reg [7:0] por_pipe = 8'hFF;
    always @(posedge clk)
        por_pipe <= {por_pipe[6:0], 1'b0};
    wire rst = por_pipe[7];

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

    // ---- Recorder, interconnect, block RAM ----
    ddr_rec_demo_core #(
        .SAMPLE_W(16), .BUF_WORDS(65536), .ASYNC_FIFO_IMPL(1)
    ) u_core (
        .clk(clk), .rst(rst),
        .probe_in(counter), .trigger_in(ela_trigger), .armed_out(),
        .jtag_clk(tap_tck), .jtag_rst(rec_jrst),
        .jtag_wr_en(rec_wr_en), .jtag_rd_en(rec_rd_en),
        .jtag_addr(rec_addr), .jtag_wdata(rec_wdata),
        .jtag_rdata(rec_rdata),
        .s1_axi_awaddr(b_awaddr), .s1_axi_awlen(b_awlen),
        .s1_axi_awsize(b_awsize), .s1_axi_awburst(b_awburst),
        .s1_axi_awprot(b_awprot),
        .s1_axi_awvalid(b_awvalid), .s1_axi_awready(b_awready),
        .s1_axi_wdata(b_wdata), .s1_axi_wstrb(b_wstrb),
        .s1_axi_wlast(b_wlast),
        .s1_axi_wvalid(b_wvalid), .s1_axi_wready(b_wready),
        .s1_axi_bresp(b_bresp), .s1_axi_bvalid(b_bvalid),
        .s1_axi_bready(b_bready),
        .s1_axi_araddr(b_araddr), .s1_axi_arlen(b_arlen),
        .s1_axi_arsize(b_arsize), .s1_axi_arburst(b_arburst),
        .s1_axi_arprot(b_arprot),
        .s1_axi_arvalid(b_arvalid), .s1_axi_arready(b_arready),
        .s1_axi_rdata(b_rdata), .s1_axi_rresp(b_rresp),
        .s1_axi_rlast(b_rlast),
        .s1_axi_rvalid(b_rvalid), .s1_axi_rready(b_rready)
    );

endmodule
