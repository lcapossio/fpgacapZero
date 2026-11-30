// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Arty A7-100T bring-up for P2a/P2b: the MicroBlaze drives two ELAs over AXI,
// and is told they finished by an interrupt rather than by polling.
//
//   host --JTAG(USER4)--> fcapz_ejtagaxi_xilinx7 --\    +-- guard --> fcapz_ela_axil  @ 0x4000_0000  STARTUP_ARM=0
//                                                       |
//                                    >-- SmartConnect --+--> fcapz_axi_mailbox        @ 0x4001_0000
//                                                       |
//   MicroBlaze M_AXI_DP ---------------------------/    +--> axi_intc (in BD)         @ 0x4002_0000
//                                                       |
//                                                       +-- guard --> fcapz_ela_axil  @ 0x4003_0000  STARTUP_ARM=1
//
//   both cores' irq_out --> axi_intc --> MicroBlaze Interrupt
//
// Both masters reach both slaves through the in-BD SmartConnect (mb_ela_sys,
// built by create_mb_bd.tcl with with_ela=1). The division of labour is the
// point of P2a: the **CPU** runs the whole capture over its data bus
// (configure -> force_idle -> arm -> wait for the completion IRQ -> read the
// data window) and deposits the samples in the mailbox; the **host** only pokes
// a request into the mailbox and reads the results back. The host never touches
// either ELA, so a correct sample window in the mailbox proves the CPU drove it.
//
// The second core is built with STARTUP_ARM=1: it arms itself out of reset, so
// the CPU has to recover a core it did not put into that state. That is what
// makes P2 acceptance criterion 2 ("establish idle before arming") a measured
// property -- the firmware publishes that core's boot STATUS as evidence the
// precondition really existed.
//
// Clocking (multi-clock, same topology as arty_a7_axil_top): one MMCM makes
// axi_clk = 100.00 MHz (MicroBlaze + SmartConnect + EJTAG bridge + the ELA's
// register/seam domain) and sample_clk = 76.92 MHz (capture domain). The
// non-integer ratio keeps the config/arm CDC and the coherent reset crossing two
// genuinely unrelated clocks, as on the P0/P1 proof.
//
// probe_in is a free-running 8-bit counter in the sample domain, so a
// value-match trigger captures a contiguous counter run the host can verify.
//
// The ELA slave takes single-beat writes and honours AR read bursts; the CPU
// driver reads the data window one word at a time (ARLEN=0), which is the
// ARLEN=0 case of the same FSM. Because its port has no awlen/awsize/awburst/
// wlast inputs to check, fcapz_axi_guard sits in front and enforces those
// shapes, answering SLVERR for anything else rather than letting it reach the
// register seam and corrupt a later write.

module arty_a7_mb_ela_top (
    input  wire       clk,       // 100 MHz board oscillator (E3)
    input  wire [3:0] btn,       // btn[0] = active-high reset
    output wire [3:0] led        // {mmcm_locked, ela2_irq, ela_irq, axi_rst}
);

    // ---- clocking: MMCM -> two asynchronous clocks ----
    wire clk_fb, axi_clk_o, sample_clk_o, mmcm_locked;
    wire axi_clk, sample_clk;

    MMCME2_BASE #(
        .BANDWIDTH("OPTIMIZED"),
        .CLKIN1_PERIOD(10.000),      // 100 MHz reference
        .DIVCLK_DIVIDE(1),
        .CLKFBOUT_MULT_F(10.000),    // VCO = 1000 MHz
        .CLKOUT0_DIVIDE_F(10.000),   // axi_clk    = 100.00 MHz
        .CLKOUT1_DIVIDE(13),         // sample_clk =  76.92 MHz
        .CLKOUT0_DUTY_CYCLE(0.5), .CLKOUT1_DUTY_CYCLE(0.5),
        .CLKOUT0_PHASE(0.0), .CLKOUT1_PHASE(0.0)
    ) u_mmcm (
        .CLKIN1(clk),
        .CLKFBIN(clk_fb), .CLKFBOUT(clk_fb), .CLKFBOUTB(),
        .CLKOUT0(axi_clk_o), .CLKOUT0B(),
        .CLKOUT1(sample_clk_o), .CLKOUT1B(),
        .CLKOUT2(), .CLKOUT2B(), .CLKOUT3(), .CLKOUT3B(),
        .CLKOUT4(), .CLKOUT5(), .CLKOUT6(),
        .LOCKED(mmcm_locked), .RST(1'b0), .PWRDWN(1'b0)
    );
    BUFG u_bufg_axi  (.I(axi_clk_o),    .O(axi_clk));
    BUFG u_bufg_samp (.I(sample_clk_o), .O(sample_clk));

    // ---- per-domain reset synchronizers (async assert, sync release) ----
    wire rst_async = btn[0] | ~mmcm_locked;

    (* ASYNC_REG = "TRUE" *) reg [3:0] rst_axi_pipe = 4'hF;
    always @(posedge axi_clk or posedge rst_async) begin
        if (rst_async) rst_axi_pipe <= 4'hF;
        else           rst_axi_pipe <= {rst_axi_pipe[2:0], 1'b0};
    end
    wire axi_rst = rst_axi_pipe[3];

    (* ASYNC_REG = "TRUE" *) reg [3:0] rst_samp_pipe = 4'hF;
    always @(posedge sample_clk or posedge rst_async) begin
        if (rst_async) rst_samp_pipe <= 4'hF;
        else           rst_samp_pipe <= {rst_samp_pipe[2:0], 1'b0};
    end
    wire sample_rst = rst_samp_pipe[3];

    // ---- EJTAG-AXI bridge: JTAG -> AXI4 master (USER4, host chain 4) ----
    wire [31:0] br_awaddr, br_wdata, br_araddr, br_rdata;
    wire [7:0]  br_awlen, br_arlen;
    wire [2:0]  br_awsize, br_arsize, br_awprot, br_arprot;
    wire [1:0]  br_awburst, br_arburst, br_bresp, br_rresp;
    wire [3:0]  br_wstrb;
    wire        br_awvalid, br_awready, br_wvalid, br_wready, br_wlast;
    wire        br_bvalid, br_bready;
    wire        br_arvalid, br_arready, br_rvalid, br_rready, br_rlast;

    fcapz_ejtagaxi_xilinx7 #(
        .ADDR_W(32), .DATA_W(32),
        .FIFO_DEPTH(16), .CMD_FIFO_DEPTH(16), .RESP_FIFO_DEPTH(16),
        .CMD_FIFO_MEMORY_TYPE("distributed"),
        .TIMEOUT(4096), .DEBUG_EN(0),
        .CHAIN(4)
    ) u_ejtagaxi (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .m_axi_awaddr(br_awaddr), .m_axi_awlen(br_awlen),
        .m_axi_awsize(br_awsize), .m_axi_awburst(br_awburst),
        .m_axi_awvalid(br_awvalid), .m_axi_awready(br_awready),
        .m_axi_awprot(br_awprot),
        .m_axi_wdata(br_wdata), .m_axi_wstrb(br_wstrb),
        .m_axi_wvalid(br_wvalid), .m_axi_wready(br_wready),
        .m_axi_wlast(br_wlast),
        .m_axi_bresp(br_bresp), .m_axi_bvalid(br_bvalid),
        .m_axi_bready(br_bready),
        .m_axi_araddr(br_araddr), .m_axi_arlen(br_arlen),
        .m_axi_arsize(br_arsize), .m_axi_arburst(br_arburst),
        .m_axi_arvalid(br_arvalid), .m_axi_arready(br_arready),
        .m_axi_arprot(br_arprot),
        .m_axi_rdata(br_rdata), .m_axi_rresp(br_rresp),
        .m_axi_rvalid(br_rvalid), .m_axi_rready(br_rready),
        .m_axi_rlast(br_rlast)
    );

    // ---- MicroBlaze subsystem (block design, with_ela=1: two masters) ----
    // Full AXI4 from the crossbar toward the ELA (guarded below).
    wire [31:0] ela_awaddr, ela_wdata, ela_araddr, ela_rdata;
    wire [7:0]  ela_awlen, ela_arlen;
    wire [2:0]  ela_awsize, ela_arsize;
    wire [1:0]  ela_awburst, ela_arburst, ela_bresp, ela_rresp;
    wire [3:0]  ela_wstrb;
    wire        ela_awvalid, ela_awready, ela_wvalid, ela_wready, ela_wlast;
    wire        ela_bvalid, ela_bready;
    wire        ela_arvalid, ela_arready, ela_rvalid, ela_rready, ela_rlast;

    // Guard -> the ELA's reduced slave port.
    wire [15:0] g_awaddr, g_araddr;
    wire [31:0] g_wdata, g_rdata;
    wire [7:0]  g_arlen;
    wire [3:0]  g_wstrb;
    wire [1:0]  g_bresp, g_rresp;
    wire        g_awvalid, g_awready, g_wvalid, g_wready;
    wire        g_bvalid, g_bready;
    wire        g_arvalid, g_arready, g_rvalid, g_rready, g_rlast;

    // Second ELA (STARTUP_ARM=1), same guarded arrangement.
    wire [31:0] e2_awaddr, e2_wdata, e2_araddr, e2_rdata;
    wire [7:0]  e2_awlen, e2_arlen;
    wire [2:0]  e2_awsize, e2_arsize;
    wire [1:0]  e2_awburst, e2_arburst, e2_bresp, e2_rresp;
    wire [3:0]  e2_wstrb;
    wire        e2_awvalid, e2_awready, e2_wvalid, e2_wready, e2_wlast;
    wire        e2_bvalid, e2_bready;
    wire        e2_arvalid, e2_arready, e2_rvalid, e2_rready, e2_rlast;

    wire [15:0] h_awaddr, h_araddr;
    wire [31:0] h_wdata, h_rdata;
    wire [7:0]  h_arlen;
    wire [3:0]  h_wstrb;
    wire [1:0]  h_bresp, h_rresp;
    wire        h_awvalid, h_awready, h_wvalid, h_wready;
    wire        h_bvalid, h_bready;
    wire        h_arvalid, h_arready, h_rvalid, h_rready, h_rlast;

    wire ela_irq, ela2_irq;

    wire [31:0] mb_awaddr, mb_wdata, mb_araddr, mb_rdata;
    wire [7:0]  mb_awlen, mb_arlen;
    wire [2:0]  mb_awsize, mb_arsize, mb_awprot, mb_arprot;
    wire [1:0]  mb_awburst, mb_arburst, mb_bresp, mb_rresp;
    wire [3:0]  mb_wstrb;
    wire        mb_awvalid, mb_awready, mb_wvalid, mb_wready, mb_wlast;
    wire        mb_bvalid, mb_bready;
    wire        mb_arvalid, mb_arready, mb_rvalid, mb_rready, mb_rlast;

    mb_ela_sys_wrapper u_mb_sys (
        .Clk   (axi_clk),
        .reset (axi_rst),
        // Level "capture complete" from each core -> in-BD axi_intc -> the
        // MicroBlaze Interrupt pin. This is the P2b path: the CPU waits on an
        // interrupt, not on a STATUS poll.
        .ela1_irq (ela_irq),
        .ela2_irq (ela2_irq),
        // ---- EJTAG bridge master -> M_EJTAG slave port of the crossbar ----
        .M_EJTAG_awaddr (br_awaddr), .M_EJTAG_awlen  (br_awlen),
        .M_EJTAG_awsize (br_awsize), .M_EJTAG_awburst(br_awburst),
        .M_EJTAG_awprot (br_awprot), .M_EJTAG_awvalid(br_awvalid),
        .M_EJTAG_awready(br_awready),
        .M_EJTAG_awcache(4'b0011), .M_EJTAG_awlock(1'b0), .M_EJTAG_awqos(4'b0000),
        .M_EJTAG_wdata  (br_wdata), .M_EJTAG_wstrb (br_wstrb),
        .M_EJTAG_wlast  (br_wlast), .M_EJTAG_wvalid(br_wvalid),
        .M_EJTAG_wready (br_wready),
        .M_EJTAG_bresp  (br_bresp), .M_EJTAG_bvalid(br_bvalid),
        .M_EJTAG_bready (br_bready),
        .M_EJTAG_araddr (br_araddr), .M_EJTAG_arlen  (br_arlen),
        .M_EJTAG_arsize (br_arsize), .M_EJTAG_arburst(br_arburst),
        .M_EJTAG_arprot (br_arprot), .M_EJTAG_arvalid(br_arvalid),
        .M_EJTAG_arready(br_arready),
        .M_EJTAG_arcache(4'b0011), .M_EJTAG_arlock(1'b0), .M_EJTAG_arqos(4'b0000),
        .M_EJTAG_rdata  (br_rdata), .M_EJTAG_rresp (br_rresp),
        .M_EJTAG_rlast  (br_rlast), .M_EJTAG_rvalid(br_rvalid),
        .M_EJTAG_rready (br_rready),
        // ---- M_ELA -> fcapz_axi_guard -> fcapz_ela_axil @ 0x4000_0000 ----
        // The burst/size qualifiers ARE consumed now: the guard enforces the
        // transaction shapes the ELA register file can actually service and
        // answers SLVERR for the rest. Only prot/cache/lock/qos stay open --
        // those are hints the register file has no policy on.
        .M_ELA_awaddr (ela_awaddr),  .M_ELA_awlen  (ela_awlen),
        .M_ELA_awsize (ela_awsize),  .M_ELA_awburst(ela_awburst),
        .M_ELA_awprot (),            .M_ELA_awvalid(ela_awvalid),
        .M_ELA_awready(ela_awready),
        .M_ELA_awcache(), .M_ELA_awlock(), .M_ELA_awqos(),
        .M_ELA_wdata  (ela_wdata),   .M_ELA_wstrb (ela_wstrb),
        .M_ELA_wlast  (ela_wlast),   .M_ELA_wvalid(ela_wvalid),
        .M_ELA_wready (ela_wready),
        .M_ELA_bresp  (ela_bresp),   .M_ELA_bvalid(ela_bvalid),
        .M_ELA_bready (ela_bready),
        .M_ELA_araddr (ela_araddr),  .M_ELA_arlen  (ela_arlen),
        .M_ELA_arsize (ela_arsize),  .M_ELA_arburst(ela_arburst),
        .M_ELA_arprot (),            .M_ELA_arvalid(ela_arvalid),
        .M_ELA_arready(ela_arready),
        .M_ELA_arcache(), .M_ELA_arlock(), .M_ELA_arqos(),
        .M_ELA_rdata  (ela_rdata),   .M_ELA_rresp (ela_rresp),
        .M_ELA_rlast  (ela_rlast),   .M_ELA_rvalid(ela_rvalid),
        .M_ELA_rready (ela_rready),
        // ---- M_MB -> mailbox scratch slave @ 0x4001_0000 ----
        .M_MB_awaddr (mb_awaddr), .M_MB_awlen  (mb_awlen),
        .M_MB_awsize (mb_awsize), .M_MB_awburst(mb_awburst),
        .M_MB_awprot (mb_awprot), .M_MB_awvalid(mb_awvalid),
        .M_MB_awready(mb_awready),
        .M_MB_awcache(), .M_MB_awlock(), .M_MB_awqos(),
        .M_MB_wdata  (mb_wdata), .M_MB_wstrb (mb_wstrb),
        .M_MB_wlast  (mb_wlast), .M_MB_wvalid(mb_wvalid),
        .M_MB_wready (mb_wready),
        .M_MB_bresp  (mb_bresp), .M_MB_bvalid(mb_bvalid),
        .M_MB_bready (mb_bready),
        .M_MB_araddr (mb_araddr), .M_MB_arlen  (mb_arlen),
        .M_MB_arsize (mb_arsize), .M_MB_arburst(mb_arburst),
        .M_MB_arprot (mb_arprot), .M_MB_arvalid(mb_arvalid),
        .M_MB_arready(mb_arready),
        .M_MB_arcache(), .M_MB_arlock(), .M_MB_arqos(),
        .M_MB_rdata  (mb_rdata), .M_MB_rresp (mb_rresp),
        .M_MB_rlast  (mb_rlast), .M_MB_rvalid(mb_rvalid),
        .M_MB_rready (mb_rready),
        // ---- M_ELA2 -> guard -> the STARTUP_ARM=1 ELA @ 0x4003_0000 ----
        .M_ELA2_awaddr (e2_awaddr),  .M_ELA2_awlen  (e2_awlen),
        .M_ELA2_awsize (e2_awsize),  .M_ELA2_awburst(e2_awburst),
        .M_ELA2_awprot (),           .M_ELA2_awvalid(e2_awvalid),
        .M_ELA2_awready(e2_awready),
        .M_ELA2_awcache(), .M_ELA2_awlock(), .M_ELA2_awqos(),
        .M_ELA2_wdata  (e2_wdata),   .M_ELA2_wstrb (e2_wstrb),
        .M_ELA2_wlast  (e2_wlast),   .M_ELA2_wvalid(e2_wvalid),
        .M_ELA2_wready (e2_wready),
        .M_ELA2_bresp  (e2_bresp),   .M_ELA2_bvalid(e2_bvalid),
        .M_ELA2_bready (e2_bready),
        .M_ELA2_araddr (e2_araddr),  .M_ELA2_arlen  (e2_arlen),
        .M_ELA2_arsize (e2_arsize),  .M_ELA2_arburst(e2_arburst),
        .M_ELA2_arprot (),           .M_ELA2_arvalid(e2_arvalid),
        .M_ELA2_arready(e2_arready),
        .M_ELA2_arcache(), .M_ELA2_arlock(), .M_ELA2_arqos(),
        .M_ELA2_rdata  (e2_rdata),   .M_ELA2_rresp (e2_rresp),
        .M_ELA2_rlast  (e2_rlast),   .M_ELA2_rvalid(e2_rvalid),
        .M_ELA2_rready (e2_rready)
    );

    // ---- free-running probe stimulus (sample domain) ----
    reg [7:0] probe_ctr = 8'h00;
    always @(posedge sample_clk) begin
        if (sample_rst) probe_ctr <= 8'h00;
        else            probe_ctr <= probe_ctr + 1'b1;
    end

    // ---- qualifier guard in front of the ELA ----
    // Makes "only word-sized, single-beat INCR writes and word-sized INCR reads
    // reach the register seam" a property of the hardware rather than of the
    // firmware that happens to be running. Anything else gets SLVERR and never
    // touches the core. See fcapz_axi_guard.v for why that matters (the failure
    // mode is silent corruption of a LATER write, not an obvious hang).
    fcapz_axi_guard #(.ADDR_W(16)) u_ela_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(ela_awaddr), .s_awlen(ela_awlen), .s_awsize(ela_awsize),
        .s_awburst(ela_awburst), .s_awvalid(ela_awvalid), .s_awready(ela_awready),
        .s_wdata(ela_wdata), .s_wstrb(ela_wstrb), .s_wlast(ela_wlast),
        .s_wvalid(ela_wvalid), .s_wready(ela_wready),
        .s_bresp(ela_bresp), .s_bvalid(ela_bvalid), .s_bready(ela_bready),
        .s_araddr(ela_araddr), .s_arlen(ela_arlen), .s_arsize(ela_arsize),
        .s_arburst(ela_arburst), .s_arvalid(ela_arvalid), .s_arready(ela_arready),
        .s_rdata(ela_rdata), .s_rresp(ela_rresp), .s_rlast(ela_rlast),
        .s_rvalid(ela_rvalid), .s_rready(ela_rready),
        .m_awaddr(g_awaddr), .m_awvalid(g_awvalid), .m_awready(g_awready),
        .m_wdata(g_wdata), .m_wstrb(g_wstrb), .m_wvalid(g_wvalid), .m_wready(g_wready),
        .m_bresp(g_bresp), .m_bvalid(g_bvalid), .m_bready(g_bready),
        .m_araddr(g_araddr), .m_arlen(g_arlen), .m_arvalid(g_arvalid),
        .m_arready(g_arready),
        .m_rdata(g_rdata), .m_rresp(g_rresp), .m_rlast(g_rlast),
        .m_rvalid(g_rvalid), .m_rready(g_rready)
    );

    // ---- the ELA, driven by the CPU ----
    wire ela_trig, ela_armed;

    fcapz_ela_axil #(
        .SAMPLE_W(8), .DEPTH(16),
        .DECIM_EN(1), .EXT_TRIG_EN(1),
        .AXI_ADDR_W(16),
        // P4 delivery 3: ELA0 carries the advisory ownership lock so the
        // JTAG host and the MicroBlaze genuinely contend for one core.
        // ELA1 stays LOCK_EN=0, so a single build shows both the contended
        // core and an unaffected neighbour.
        .LOCK_EN(1)
    ) u_ela (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(g_awaddr), .s_axi_awvalid(g_awvalid), .s_axi_awready(g_awready),
        .s_axi_wdata(g_wdata), .s_axi_wstrb(g_wstrb), .s_axi_wvalid(g_wvalid), .s_axi_wready(g_wready),
        .s_axi_bresp(g_bresp), .s_axi_bvalid(g_bvalid), .s_axi_bready(g_bready),
        .s_axi_araddr(g_araddr), .s_axi_arlen(g_arlen), .s_axi_arvalid(g_arvalid), .s_axi_arready(g_arready),
        .s_axi_rdata(g_rdata), .s_axi_rresp(g_rresp), .s_axi_rlast(g_rlast), .s_axi_rvalid(g_rvalid), .s_axi_rready(g_rready),
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_ctr),
        .trigger_in(1'b0), .trigger_out(ela_trig), .armed_out(ela_armed),
        .irq_out(ela_irq)
    );

    // ---- second ELA: comes up ALREADY ARMED (STARTUP_ARM=1) ----
    // This is the P2 criterion-2 vehicle. The core arms itself out of reset, so
    // the CPU's configure -> force_idle -> arm sequence has to recover a core it
    // did not put into that state. The firmware samples this core's STATUS at
    // boot, before touching anything, so the host can confirm the hazardous
    // precondition genuinely existed rather than take it on trust.
    wire ela2_trig, ela2_armed;

    fcapz_axi_guard #(.ADDR_W(16)) u_ela2_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(e2_awaddr), .s_awlen(e2_awlen), .s_awsize(e2_awsize),
        .s_awburst(e2_awburst), .s_awvalid(e2_awvalid), .s_awready(e2_awready),
        .s_wdata(e2_wdata), .s_wstrb(e2_wstrb), .s_wlast(e2_wlast),
        .s_wvalid(e2_wvalid), .s_wready(e2_wready),
        .s_bresp(e2_bresp), .s_bvalid(e2_bvalid), .s_bready(e2_bready),
        .s_araddr(e2_araddr), .s_arlen(e2_arlen), .s_arsize(e2_arsize),
        .s_arburst(e2_arburst), .s_arvalid(e2_arvalid), .s_arready(e2_arready),
        .s_rdata(e2_rdata), .s_rresp(e2_rresp), .s_rlast(e2_rlast),
        .s_rvalid(e2_rvalid), .s_rready(e2_rready),
        .m_awaddr(h_awaddr), .m_awvalid(h_awvalid), .m_awready(h_awready),
        .m_wdata(h_wdata), .m_wstrb(h_wstrb), .m_wvalid(h_wvalid), .m_wready(h_wready),
        .m_bresp(h_bresp), .m_bvalid(h_bvalid), .m_bready(h_bready),
        .m_araddr(h_araddr), .m_arlen(h_arlen), .m_arvalid(h_arvalid),
        .m_arready(h_arready),
        .m_rdata(h_rdata), .m_rresp(h_rresp), .m_rlast(h_rlast),
        .m_rvalid(h_rvalid), .m_rready(h_rready)
    );

    // STARTUP_ARM=1 alone is not enough to create the hazard P2 criterion 2 is
    // about.  With the reset-default trigger config (trig_mask=0) the startup
    // capture matches immediately, so the core races to DONE and the driver
    // merely finds a completed capture -- the same state class every ordinary
    // request already starts from.  DEFAULT_TRIG_EXT=2 selects AND-mode external
    // triggering (trigger_hit = internal_hit & trigger_in); trigger_in is tied
    // low below, so the startup capture arms and can NEVER trigger.  The core
    // therefore sits genuinely ARMED-and-waiting until the driver recovers it,
    // which is the actual precondition force_idle-before-arm exists to survive.
    // The driver's configure() writes ext_trigger_mode=0 and the value is
    // latched at arm, so ordinary captures are unaffected.
    fcapz_ela_axil #(
        .SAMPLE_W(8), .DEPTH(16),
        .DECIM_EN(1), .EXT_TRIG_EN(1),
        .AXI_ADDR_W(16),
        .STARTUP_ARM(1), .DEFAULT_TRIG_EXT(2)
    ) u_ela2 (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(h_awaddr), .s_axi_awvalid(h_awvalid), .s_axi_awready(h_awready),
        .s_axi_wdata(h_wdata), .s_axi_wstrb(h_wstrb), .s_axi_wvalid(h_wvalid), .s_axi_wready(h_wready),
        .s_axi_bresp(h_bresp), .s_axi_bvalid(h_bvalid), .s_axi_bready(h_bready),
        .s_axi_araddr(h_araddr), .s_axi_arlen(h_arlen), .s_axi_arvalid(h_arvalid), .s_axi_arready(h_arready),
        .s_axi_rdata(h_rdata), .s_axi_rresp(h_rresp), .s_axi_rlast(h_rlast), .s_axi_rvalid(h_rvalid), .s_axi_rready(h_rready),
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_ctr),
        .trigger_in(1'b0), .trigger_out(ela2_trig), .armed_out(ela2_armed),
        .irq_out(ela2_irq)
    );

    // ---- CPU <-> host mailbox (64 words; see common/fcapz_fw/fcapz_mb.h for the layout) ----
    // A real range-checked slave, not tb/axi4_test_slave: that model wraps every
    // address modulo its size, so behind a 64 KB decode a stray access would
    // alias silently onto a live mailbox register instead of faulting.
    fcapz_axi_mailbox #(.NUM_WORDS(64)) u_mailbox (
        .clk(axi_clk), .rst(axi_rst),
        .s_axi_awaddr(mb_awaddr), .s_axi_awlen(mb_awlen),
        .s_axi_awsize(mb_awsize), .s_axi_awburst(mb_awburst),
        .s_axi_awvalid(mb_awvalid), .s_axi_awready(mb_awready),
        .s_axi_wdata(mb_wdata), .s_axi_wstrb(mb_wstrb),
        .s_axi_wlast(mb_wlast), .s_axi_wvalid(mb_wvalid),
        .s_axi_wready(mb_wready),
        .s_axi_bresp(mb_bresp), .s_axi_bvalid(mb_bvalid),
        .s_axi_bready(mb_bready),
        .s_axi_araddr(mb_araddr), .s_axi_arlen(mb_arlen),
        .s_axi_arsize(mb_arsize), .s_axi_arburst(mb_arburst),
        .s_axi_arvalid(mb_arvalid), .s_axi_arready(mb_arready),
        .s_axi_rdata(mb_rdata), .s_axi_rresp(mb_rresp),
        .s_axi_rlast(mb_rlast), .s_axi_rvalid(mb_rvalid),
        .s_axi_rready(mb_rready)
    );

    // ---- status LEDs ----
    assign led = {mmcm_locked, ela2_irq, ela_irq, axi_rst};

endmodule
