// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Arty A7-100T bring-up for the AXI-attached ELA and EIO (P0/P1 and P3a
// hardware proof).
//
//   host --JTAG--> fcapz_ejtagaxi_xilinx7 (AXI4 master, USER4)
//        --AXI--> arty_a7_axi_route --+-- 0x0000_0000 guard -> fcapz_ela_axil
//                                   +-- 0x0001_0000 guard -> fcapz_eio_axil
//
// The on-chip EJTAG-AXI bridge is exactly the master the host's
// AxiAnalyzerTransport drives (EjtagAxiController, chain 4). Both cores are
// reached only over AXI, so a host round-trip -- probe, configure, arm, poll
// STATUS, read the sample window back, drive and read EIO probes -- runs on real
// silicon with no CPU or block design in the path.
//
// The demux decodes addr[16] inside the window 0x0000_0000-0x0001_FFFF and
// answers DECERR outside it, so 0x0002_0000 and up fault instead of aliasing
// onto a core. Its third port lies outside the window, so it is unreachable and
// tied off. Each core sits behind fcapz_axi_guard, which answers SLVERR for any
// access shape the register seam cannot take (see fcapz_axi_guard.v).
//
// The EIO is wired so the host can check it without touching the board:
//   probe_out[7:0] -> probe_in[7:0]   loopback: a write must read back
//   btn[3:0]       -> probe_in[11:8]
//   ela_armed      -> probe_in[12]    the ELA's state, seen through the EIO
//   ela_irq        -> probe_in[13]    level DONE
//   probe_out[0]   -> ELA trigger_in  so the host can trigger the ELA from EIO
// The ELA synchronizes trigger_in into its sample domain, and the EIO's own 2-FF
// synchronizer brings probe_in into axi_clk.
//
// Clocking (multi-clock): an MMCM generates two clocks from the 100 MHz board
// oscillator -- axi_clk = 100.00 MHz (AXI slave + register/seam domain) and
// sample_clk = 76.92 MHz (capture domain). The non-integer ratio and the
// -asynchronous clock group in the XDC make the config/arm CDC, the
// config-settled arm qualifier, and the coherent reset genuinely cross two
// unrelated clocks on hardware, not just in simulation.
//
// probe_in is a free-running 8-bit counter in the sample domain, so a
// value-triggered capture finds a known pattern and the data window returns a
// contiguous counter sequence -- a self-contained, self-checking capture.
//
// The bridge master is AXI4. The slaves take single-beat word writes and honour
// AR read bursts: the host reads the sample window as one ARLEN>0 burst (P1),
// the slave sequences the R beats and asserts rlast on the last, and the demux
// and guard forward arlen/rlast. The guard checks awlen/awsize/awburst/wstrb and
// arsize/arburst, which the slaves have no ports for.

module arty_a7_axil_top (
    input  wire       clk,       // 100 MHz board oscillator (E3)
    input  wire [3:0] btn,       // btn[0] = active-high reset
    output wire [3:0] led        // {irq, trigger, armed, axi_rst} status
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
    // Hold reset until the MMCM locks; release synchronized in each domain. Both
    // derive from one async source, so the wrapper's internal coherent reset
    // (which OR-combines them) still asserts to both core domains together.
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

    // ---- free-running probe stimulus (sample domain) ----
    reg [7:0] probe_ctr = 8'h00;
    always @(posedge sample_clk) begin
        if (sample_rst) probe_ctr <= 8'h00;
        else            probe_ctr <= probe_ctr + 1'b1;
    end

    // ---- 1-to-3 address demux (ELA, EIO, unreachable third port) ----
    // The bridge has no AXI IDs: awid/arid are tied to 0 and bid/rid left open.
    wire [31:0] d0_awaddr, d0_wdata, d0_araddr, d0_rdata;
    wire [7:0]  d0_awlen, d0_arlen;
    wire [2:0]  d0_awsize, d0_arsize, d0_awprot, d0_arprot;
    wire [1:0]  d0_awburst, d0_arburst, d0_bresp, d0_rresp;
    wire [3:0]  d0_wstrb;
    wire        d0_awvalid, d0_awready, d0_wvalid, d0_wready, d0_wlast;
    wire        d0_bvalid, d0_bready;
    wire        d0_arvalid, d0_arready, d0_rvalid, d0_rready, d0_rlast;

    wire [31:0] d1_awaddr, d1_wdata, d1_araddr, d1_rdata;
    wire [7:0]  d1_awlen, d1_arlen;
    wire [2:0]  d1_awsize, d1_arsize, d1_awprot, d1_arprot;
    wire [1:0]  d1_awburst, d1_arburst, d1_bresp, d1_rresp;
    wire [3:0]  d1_wstrb;
    wire        d1_awvalid, d1_awready, d1_wvalid, d1_wready, d1_wlast;
    wire        d1_bvalid, d1_bready;
    wire        d1_arvalid, d1_arready, d1_rvalid, d1_rready, d1_rlast;

    arty_a7_axi_route #(
        .ID_W(1),
        // addr[17:16]: 00 -> ELA @0x0000_0000, 01 -> EIO @0x0001_0000. The
        // window (addr & 0xFFFE_0000) == 0 excludes every 1x select, so S2 can
        // never match and everything from 0x0002_0000 up gets DECERR.
        .ADDR_SEL_HI(17), .ADDR_SEL_LO(16),
        .S0_SEL(2'b00), .S1_SEL(2'b01), .S2_SEL(2'b11),
        .MATCH_BASE(32'h0000_0000), .MATCH_MASK(32'hFFFE_0000)
    ) u_demux (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awid(1'b0), .s_awaddr(br_awaddr), .s_awlen(br_awlen),
        .s_awsize(br_awsize), .s_awburst(br_awburst), .s_awprot(br_awprot),
        .s_awvalid(br_awvalid), .s_awready(br_awready),
        .s_wdata(br_wdata), .s_wstrb(br_wstrb), .s_wlast(br_wlast),
        .s_wvalid(br_wvalid), .s_wready(br_wready),
        .s_bid(), .s_bresp(br_bresp), .s_bvalid(br_bvalid), .s_bready(br_bready),
        .s_arid(1'b0), .s_araddr(br_araddr), .s_arlen(br_arlen),
        .s_arsize(br_arsize), .s_arburst(br_arburst), .s_arprot(br_arprot),
        .s_arvalid(br_arvalid), .s_arready(br_arready),
        .s_rid(), .s_rdata(br_rdata), .s_rresp(br_rresp), .s_rlast(br_rlast),
        .s_rvalid(br_rvalid), .s_rready(br_rready),

        .m0_awaddr(d0_awaddr), .m0_awlen(d0_awlen), .m0_awsize(d0_awsize),
        .m0_awburst(d0_awburst), .m0_awprot(d0_awprot),
        .m0_awvalid(d0_awvalid), .m0_awready(d0_awready),
        .m0_wdata(d0_wdata), .m0_wstrb(d0_wstrb), .m0_wlast(d0_wlast),
        .m0_wvalid(d0_wvalid), .m0_wready(d0_wready),
        .m0_bresp(d0_bresp), .m0_bvalid(d0_bvalid), .m0_bready(d0_bready),
        .m0_araddr(d0_araddr), .m0_arlen(d0_arlen), .m0_arsize(d0_arsize),
        .m0_arburst(d0_arburst), .m0_arprot(d0_arprot),
        .m0_arvalid(d0_arvalid), .m0_arready(d0_arready),
        .m0_rdata(d0_rdata), .m0_rresp(d0_rresp), .m0_rlast(d0_rlast),
        .m0_rvalid(d0_rvalid), .m0_rready(d0_rready),

        .m1_awaddr(d1_awaddr), .m1_awlen(d1_awlen), .m1_awsize(d1_awsize),
        .m1_awburst(d1_awburst), .m1_awprot(d1_awprot),
        .m1_awvalid(d1_awvalid), .m1_awready(d1_awready),
        .m1_wdata(d1_wdata), .m1_wstrb(d1_wstrb), .m1_wlast(d1_wlast),
        .m1_wvalid(d1_wvalid), .m1_wready(d1_wready),
        .m1_bresp(d1_bresp), .m1_bvalid(d1_bvalid), .m1_bready(d1_bready),
        .m1_araddr(d1_araddr), .m1_arlen(d1_arlen), .m1_arsize(d1_arsize),
        .m1_arburst(d1_arburst), .m1_arprot(d1_arprot),
        .m1_arvalid(d1_arvalid), .m1_arready(d1_arready),
        .m1_rdata(d1_rdata), .m1_rresp(d1_rresp), .m1_rlast(d1_rlast),
        .m1_rvalid(d1_rvalid), .m1_rready(d1_rready),

        // Unreachable (see the window above): requests left open, responses
        // tied idle.
        .m2_awaddr(), .m2_awlen(), .m2_awsize(), .m2_awburst(), .m2_awprot(),
        .m2_awvalid(), .m2_awready(1'b0),
        .m2_wdata(), .m2_wstrb(), .m2_wlast(),
        .m2_wvalid(), .m2_wready(1'b0),
        .m2_bresp(2'b00), .m2_bvalid(1'b0), .m2_bready(),
        .m2_araddr(), .m2_arlen(), .m2_arsize(), .m2_arburst(), .m2_arprot(),
        .m2_arvalid(), .m2_arready(1'b0),
        .m2_rdata(32'h0), .m2_rresp(2'b00), .m2_rlast(1'b0),
        .m2_rvalid(1'b0), .m2_rready()
    );

    // ---- ELA @ 0x0000_0000 (guarded) ----
    wire [15:0] g_awaddr, g_araddr;
    wire [31:0] g_wdata, g_rdata;
    wire [7:0]  g_arlen;
    wire [3:0]  g_wstrb;
    wire [1:0]  g_bresp, g_rresp;
    wire        g_awvalid, g_awready, g_wvalid, g_wready;
    wire        g_bvalid, g_bready;
    wire        g_arvalid, g_arready, g_rvalid, g_rready, g_rlast;

    fcapz_axi_guard #(.ADDR_W(16)) u_ela_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(d0_awaddr), .s_awlen(d0_awlen), .s_awsize(d0_awsize),
        .s_awburst(d0_awburst), .s_awvalid(d0_awvalid), .s_awready(d0_awready),
        .s_wdata(d0_wdata), .s_wstrb(d0_wstrb), .s_wlast(d0_wlast),
        .s_wvalid(d0_wvalid), .s_wready(d0_wready),
        .s_bresp(d0_bresp), .s_bvalid(d0_bvalid), .s_bready(d0_bready),
        .s_araddr(d0_araddr), .s_arlen(d0_arlen), .s_arsize(d0_arsize),
        .s_arburst(d0_arburst), .s_arvalid(d0_arvalid), .s_arready(d0_arready),
        .s_rdata(d0_rdata), .s_rresp(d0_rresp), .s_rlast(d0_rlast),
        .s_rvalid(d0_rvalid), .s_rready(d0_rready),
        .m_awaddr(g_awaddr), .m_awvalid(g_awvalid), .m_awready(g_awready),
        .m_wdata(g_wdata), .m_wstrb(g_wstrb), .m_wvalid(g_wvalid), .m_wready(g_wready),
        .m_bresp(g_bresp), .m_bvalid(g_bvalid), .m_bready(g_bready),
        .m_araddr(g_araddr), .m_arlen(g_arlen), .m_arvalid(g_arvalid),
        .m_arready(g_arready),
        .m_rdata(g_rdata), .m_rresp(g_rresp), .m_rlast(g_rlast),
        .m_rvalid(g_rvalid), .m_rready(g_rready)
    );

    wire        ela_trig, ela_armed, ela_irq;
    wire [7:0]  eio_out;

    fcapz_ela_axil #(
        .SAMPLE_W(8), .DEPTH(16),
        .DECIM_EN(1), .EXT_TRIG_EN(1),
        .AXI_ADDR_W(16)
    ) u_ela (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(g_awaddr), .s_axi_awvalid(g_awvalid), .s_axi_awready(g_awready),
        .s_axi_wdata(g_wdata), .s_axi_wstrb(g_wstrb), .s_axi_wvalid(g_wvalid), .s_axi_wready(g_wready),
        .s_axi_bresp(g_bresp), .s_axi_bvalid(g_bvalid), .s_axi_bready(g_bready),
        .s_axi_araddr(g_araddr), .s_axi_arlen(g_arlen), .s_axi_arvalid(g_arvalid), .s_axi_arready(g_arready),
        .s_axi_rdata(g_rdata), .s_axi_rresp(g_rresp), .s_axi_rlast(g_rlast), .s_axi_rvalid(g_rvalid), .s_axi_rready(g_rready),
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_ctr),
        .trigger_in(eio_out[0]), .trigger_out(ela_trig), .armed_out(ela_armed),
        .irq_out(ela_irq)
    );

    // ---- EIO @ 0x0001_0000 (guarded) ----
    wire [15:0] e_awaddr, e_araddr;
    wire [31:0] e_wdata, e_rdata;
    wire [7:0]  e_arlen;
    wire [3:0]  e_wstrb;
    wire [1:0]  e_bresp, e_rresp;
    wire        e_awvalid, e_awready, e_wvalid, e_wready;
    wire        e_bvalid, e_bready;
    wire        e_arvalid, e_arready, e_rvalid, e_rready, e_rlast;

    fcapz_axi_guard #(.ADDR_W(16)) u_eio_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(d1_awaddr), .s_awlen(d1_awlen), .s_awsize(d1_awsize),
        .s_awburst(d1_awburst), .s_awvalid(d1_awvalid), .s_awready(d1_awready),
        .s_wdata(d1_wdata), .s_wstrb(d1_wstrb), .s_wlast(d1_wlast),
        .s_wvalid(d1_wvalid), .s_wready(d1_wready),
        .s_bresp(d1_bresp), .s_bvalid(d1_bvalid), .s_bready(d1_bready),
        .s_araddr(d1_araddr), .s_arlen(d1_arlen), .s_arsize(d1_arsize),
        .s_arburst(d1_arburst), .s_arvalid(d1_arvalid), .s_arready(d1_arready),
        .s_rdata(d1_rdata), .s_rresp(d1_rresp), .s_rlast(d1_rlast),
        .s_rvalid(d1_rvalid), .s_rready(d1_rready),
        .m_awaddr(e_awaddr), .m_awvalid(e_awvalid), .m_awready(e_awready),
        .m_wdata(e_wdata), .m_wstrb(e_wstrb), .m_wvalid(e_wvalid), .m_wready(e_wready),
        .m_bresp(e_bresp), .m_bvalid(e_bvalid), .m_bready(e_bready),
        .m_araddr(e_araddr), .m_arlen(e_arlen), .m_arvalid(e_arvalid),
        .m_arready(e_arready),
        .m_rdata(e_rdata), .m_rresp(e_rresp), .m_rlast(e_rlast),
        .m_rvalid(e_rvalid), .m_rready(e_rready)
    );

    fcapz_eio_axil #(
        .IN_W(16), .OUT_W(8),
        .AXI_ADDR_W(16)
    ) u_eio (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(e_awaddr), .s_axi_awvalid(e_awvalid), .s_axi_awready(e_awready),
        .s_axi_wdata(e_wdata), .s_axi_wstrb(e_wstrb), .s_axi_wvalid(e_wvalid), .s_axi_wready(e_wready),
        .s_axi_bresp(e_bresp), .s_axi_bvalid(e_bvalid), .s_axi_bready(e_bready),
        .s_axi_araddr(e_araddr), .s_axi_arlen(e_arlen), .s_axi_arvalid(e_arvalid), .s_axi_arready(e_arready),
        .s_axi_rdata(e_rdata), .s_axi_rresp(e_rresp), .s_axi_rlast(e_rlast), .s_axi_rvalid(e_rvalid), .s_axi_rready(e_rready),
        .probe_in({2'b00, ela_irq, ela_armed, btn, eio_out}),
        .probe_out(eio_out)
    );

    // ---- status LEDs ----
    assign led = {ela_irq, ela_trig, ela_armed, axi_rst};

endmodule
