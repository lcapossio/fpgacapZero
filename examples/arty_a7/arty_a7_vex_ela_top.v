// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Arty A7-100T: a VENDOR-NEUTRAL CPU drives two ELAs over AXI.
//
// This is arty_a7_mb_ela_top's twin with the MicroBlaze replaced by VexRiscv and
// the Xilinx SmartConnect replaced by portable RTL. The address map, the ELA
// instance parameters, the mailbox and the clocking are identical, so the same
// host tests read the same registers out of either bitstream:
//
//   host --JTAG(USER4)--> fcapz_ejtagaxi_xilinx7 --\
//                                                   >-- fcapz_axi_interconnect
//   VexRiscv (in vex_sys) -------------------------/      (2x1, in vex_sys)
//                                                              |
//                                                            M_BUS
//                                                              |
//                                                     arty_a7_axi_route
//                                                      |      |      |
//          0x4000_0000 guard -> fcapz_ela_axil <-------+      |      |
//                               (STARTUP_ARM=0)    |      |
//          0x4001_0000 fcapz_axi_mailbox <--------------------+      |
//          0x4003_0000 guard -> fcapz_ela_axil <----------------------+
//                               (STARTUP_ARM=1, DEFAULT_TRIG_EXT=2)
//
// Why a demux: fcapz_axi_interconnect is a GENERATED 2-master x 1-slave crossbar
// and the axiZero generator is not vendored in this repo, so the three-slave map
// is decoded downstream of its single m0 port rather than by regenerating it as
// 2x3. See arty_a7_axi_route.v. It decodes addr[17:16] -- what distinguishes
// the four 64 KB apertures of the MicroBlaze map -- inside the window
// 0x4000_0000-0x4003_FFFF, and answers DECERR outside it, as SmartConnect does.
//
// 0x4002_0000 (select 2'b10) is the MicroBlaze build's axi_intc aperture. No
// interrupt controller is needed here (see INTERRUPTS), so the demux answers
// DECERR for it. The hole is KEPT rather than re-used so the two address maps
// stay directly comparable.
//
// INTERRUPTS. Each core's level irq_out drives one VexRiscv machine external
// interrupt line -- ELA0 on line 0, ELA1 on line 1, the same numbering as the
// MicroBlaze build's INTC In0/In1 -- and the firmware waits for completion on
// an ISR flag exactly as the MicroBlaze firmware does. The per-line masking the
// axi_intc provides there is done here by the core's own mask CSR (0xBC0), so
// the INTC's job needs no bus slave. The lines also drive the status LEDs.
//
// The one difference that remains is the NEGATIVE CONTROL. The MicroBlaze host
// cuts the interrupt by clearing the INTC's MER.ME over JTAG; here the enable
// lives in a CPU CSR the host cannot reach, so the host asks the firmware, via
// the mailbox's IRQ_CUT word, to leave the lines masked. The captures then
// still complete but report ERR_IRQ_TIMEOUT. See vex_ela/fw/main.c.
//
// Everything the example exists to measure is unchanged. Core 1 is built
// STARTUP_ARM=1 with DEFAULT_TRIG_EXT=2, so it powers up ARMED and unable to
// ever trigger -- the hazardous precondition force_idle-before-arm exists to
// survive. The firmware publishes its boot STATUS as evidence.
//
// Clocking (multi-clock, same topology as arty_a7_mb_ela_top): one MMCM makes
// axi_clk = 100.00 MHz (CPU + interconnect + demux + EJTAG bridge + the ELA's
// register/seam domain) and sample_clk = 76.92 MHz (capture domain). The
// non-integer ratio keeps the config/arm CDC and the coherent reset crossing two
// genuinely unrelated clocks, as on the P0/P1 proof. The MMCM instance name and
// the reset-synchronizer structure are copied VERBATIM from the MicroBlaze top:
// the constraints select the clock groups via get_pins u_mmcm/CLKOUT*, and the
// per-domain async-assert/sync-release resets are what make the capture window
// free of phantom samples out of reset.
//
// probe_in is a free-running 8-bit counter in the sample domain, so a
// value-match trigger captures a contiguous counter run the host can verify.
//
// Both ELAs sit behind fcapz_axi_guard. The ELA slave port has no awlen/awsize/
// awburst/wlast inputs to check, so the guard enforces those shapes and answers
// SLVERR for anything else rather than letting a malformed burst reach the
// register seam and corrupt a LATER write.

module arty_a7_vex_ela_top (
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

    // Each ELA's level completion interrupt; driven by the cores below.
    wire ela_irq, ela2_irq;

    // ---- VexRiscv subsystem: CPU + EJTAG bridge merged onto one AXI4 bus ----
    // Reused UNCHANGED from the traffic-generator design. vex_sys already
    // presents exactly the port this example needs: an M_EJTAG AXI4 slave for
    // the bridge and a single full-AXI4 M_BUS master carrying both masters'
    // traffic. The only thing that differs between the two designs is what
    // hangs off M_BUS -- there, one test slave; here, the demux below. The CPU's
    // firmware image comes from vex_ela/fw/fw.mem, which the build script adds
    // to the project so vex_cpu.v's $readmemh resolves to it.
    wire [31:0] bus_awaddr, bus_wdata, bus_araddr, bus_rdata;
    wire [7:0]  bus_awlen, bus_arlen;
    wire [2:0]  bus_awsize, bus_arsize, bus_awprot, bus_arprot;
    wire [1:0]  bus_awburst, bus_arburst, bus_bresp, bus_rresp;
    wire [3:0]  bus_wstrb;
    wire        bus_awvalid, bus_awready, bus_wvalid, bus_wready, bus_wlast;
    wire        bus_bvalid, bus_bready;
    wire        bus_arvalid, bus_arready, bus_rvalid, bus_rready, bus_rlast;

    vex_sys u_vex_sys (
        .Clk   (axi_clk),
        .reset (axi_rst),
        // Line 0 = ELA0, line 1 = ELA1: the MicroBlaze build's INTC In0/In1.
        // irq_out is a level in the axi_clk (seam) domain, the CPU's own clock,
        // so no synchronizer is needed.
        .irq   ({30'b0, ela2_irq, ela_irq}),
        // ---- EJTAG bridge master -> M_EJTAG slave port ----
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
        // ---- merged shared bus -> arty_a7_axi_route ----
        .M_BUS_awaddr (bus_awaddr), .M_BUS_awlen  (bus_awlen),
        .M_BUS_awsize (bus_awsize), .M_BUS_awburst(bus_awburst),
        .M_BUS_awprot (bus_awprot), .M_BUS_awvalid(bus_awvalid),
        .M_BUS_awready(bus_awready),
        .M_BUS_wdata  (bus_wdata), .M_BUS_wstrb (bus_wstrb),
        .M_BUS_wlast  (bus_wlast), .M_BUS_wvalid(bus_wvalid),
        .M_BUS_wready (bus_wready),
        .M_BUS_bresp  (bus_bresp), .M_BUS_bvalid(bus_bvalid),
        .M_BUS_bready (bus_bready),
        .M_BUS_araddr (bus_araddr), .M_BUS_arlen  (bus_arlen),
        .M_BUS_arsize (bus_arsize), .M_BUS_arburst(bus_arburst),
        .M_BUS_arprot (bus_arprot), .M_BUS_arvalid(bus_arvalid),
        .M_BUS_arready(bus_arready),
        .M_BUS_rdata  (bus_rdata), .M_BUS_rresp (bus_rresp),
        .M_BUS_rlast  (bus_rlast), .M_BUS_rvalid(bus_rvalid),
        .M_BUS_rready (bus_rready)
    );

    // ---- 1-to-3 address demux ----
    // awid/arid are tied off and bid/rid left open on purpose: vex_sys exposes
    // no ID on M_BUS (both its masters are single-ID, and the interconnect
    // already ties its own m0 bid/rid inputs to 0 because it routes responses by
    // internal grant tracking, not by slave IDs). The demux still latches and
    // returns the ID it was given, so it stays correct if an ID-bearing master
    // is ever put in front of it.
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

    wire [31:0] d2_awaddr, d2_wdata, d2_araddr, d2_rdata;
    wire [7:0]  d2_awlen, d2_arlen;
    wire [2:0]  d2_awsize, d2_arsize, d2_awprot, d2_arprot;
    wire [1:0]  d2_awburst, d2_arburst, d2_bresp, d2_rresp;
    wire [3:0]  d2_wstrb;
    wire        d2_awvalid, d2_awready, d2_wvalid, d2_wready, d2_wlast;
    wire        d2_bvalid, d2_bready;
    wire        d2_arvalid, d2_arready, d2_rvalid, d2_rready, d2_rlast;

    arty_a7_axi_route #(
        .ID_W(5),
        // addr[17:16] selects the 64 KB aperture: 00 -> ELA0 @0x4000_0000,
        // 01 -> mailbox @0x4001_0000, 11 -> ELA1 @0x4003_0000. 10
        // (0x4002_0000, the MicroBlaze build's axi_intc) matches nothing and
        // gets DECERR.
        //
        // The window bounds the whole map to 0x4000_0000-0x4003_FFFF, exactly
        // the four 64 KB apertures create_mb_bd.tcl assigns; SmartConnect
        // DECERRs everything else there, and so must this. Without it only
        // addr[17:16] is decoded and 0x4004_0004 aliases ELA0 CTRL.
        .ADDR_SEL_HI(17), .ADDR_SEL_LO(16),
        .S0_SEL(2'b00), .S1_SEL(2'b01), .S2_SEL(2'b11),
        .MATCH_BASE(32'h4000_0000), .MATCH_MASK(32'hFFFC_0000)
    ) u_demux (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awid(5'd0), .s_awaddr(bus_awaddr), .s_awlen(bus_awlen),
        .s_awsize(bus_awsize), .s_awburst(bus_awburst), .s_awprot(bus_awprot),
        .s_awvalid(bus_awvalid), .s_awready(bus_awready),
        .s_wdata(bus_wdata), .s_wstrb(bus_wstrb), .s_wlast(bus_wlast),
        .s_wvalid(bus_wvalid), .s_wready(bus_wready),
        .s_bid(), .s_bresp(bus_bresp), .s_bvalid(bus_bvalid), .s_bready(bus_bready),
        .s_arid(5'd0), .s_araddr(bus_araddr), .s_arlen(bus_arlen),
        .s_arsize(bus_arsize), .s_arburst(bus_arburst), .s_arprot(bus_arprot),
        .s_arvalid(bus_arvalid), .s_arready(bus_arready),
        .s_rid(), .s_rdata(bus_rdata), .s_rresp(bus_rresp), .s_rlast(bus_rlast),
        .s_rvalid(bus_rvalid), .s_rready(bus_rready),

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

        .m2_awaddr(d2_awaddr), .m2_awlen(d2_awlen), .m2_awsize(d2_awsize),
        .m2_awburst(d2_awburst), .m2_awprot(d2_awprot),
        .m2_awvalid(d2_awvalid), .m2_awready(d2_awready),
        .m2_wdata(d2_wdata), .m2_wstrb(d2_wstrb), .m2_wlast(d2_wlast),
        .m2_wvalid(d2_wvalid), .m2_wready(d2_wready),
        .m2_bresp(d2_bresp), .m2_bvalid(d2_bvalid), .m2_bready(d2_bready),
        .m2_araddr(d2_araddr), .m2_arlen(d2_arlen), .m2_arsize(d2_arsize),
        .m2_arburst(d2_arburst), .m2_arprot(d2_arprot),
        .m2_arvalid(d2_arvalid), .m2_arready(d2_arready),
        .m2_rdata(d2_rdata), .m2_rresp(d2_rresp), .m2_rlast(d2_rlast),
        .m2_rvalid(d2_rvalid), .m2_rready(d2_rready)
    );

    // ---- free-running probe stimulus (sample domain) ----
    reg [7:0] probe_ctr = 8'h00;
    always @(posedge sample_clk) begin
        if (sample_rst) probe_ctr <= 8'h00;
        else            probe_ctr <= probe_ctr + 1'b1;
    end

    // ---- ELA0 @ 0x4000_0000 ----
    wire [15:0] g_awaddr, g_araddr;
    wire [31:0] g_wdata, g_rdata;
    wire [7:0]  g_arlen;
    wire [3:0]  g_wstrb;
    wire [1:0]  g_bresp, g_rresp;
    wire        g_awvalid, g_awready, g_wvalid, g_wready;
    wire        g_bvalid, g_bready;
    wire        g_arvalid, g_arready, g_rvalid, g_rready, g_rlast;

    // Makes "only word-sized, single-beat INCR writes and word-sized INCR reads
    // reach the register seam" a property of the hardware rather than of the
    // firmware that happens to be running. Anything else gets SLVERR and never
    // touches the core. See fcapz_axi_guard.v for why that matters (the failure
    // mode is silent corruption of a LATER write, not an obvious hang).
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

    wire ela_trig, ela_armed;

    fcapz_ela_axil #(
        .SAMPLE_W(8), .DEPTH(16),
        .DECIM_EN(1), .EXT_TRIG_EN(1),
        .AXI_ADDR_W(16),
        // ELA0 carries the advisory ownership lock, so the JTAG host and the
        // CPU genuinely contend for one core. ELA1 stays LOCK_EN=0, so a single
        // build shows both the contended core and an unaffected neighbour.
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

    // ---- mailbox @ 0x4001_0000 (64 words; see common/fcapz_fw/fcapz_mb.h layout) ----
    // A real range-checked slave, not tb/axi4_test_slave: that model wraps every
    // address modulo its size, so behind a 64 KB decode a stray access would
    // alias silently onto a live mailbox register instead of faulting.
    fcapz_axi_mailbox #(.NUM_WORDS(64)) u_mailbox (
        .clk(axi_clk), .rst(axi_rst),
        .s_axi_awaddr(d1_awaddr), .s_axi_awlen(d1_awlen),
        .s_axi_awsize(d1_awsize), .s_axi_awburst(d1_awburst),
        .s_axi_awvalid(d1_awvalid), .s_axi_awready(d1_awready),
        .s_axi_wdata(d1_wdata), .s_axi_wstrb(d1_wstrb),
        .s_axi_wlast(d1_wlast), .s_axi_wvalid(d1_wvalid),
        .s_axi_wready(d1_wready),
        .s_axi_bresp(d1_bresp), .s_axi_bvalid(d1_bvalid),
        .s_axi_bready(d1_bready),
        .s_axi_araddr(d1_araddr), .s_axi_arlen(d1_arlen),
        .s_axi_arsize(d1_arsize), .s_axi_arburst(d1_arburst),
        .s_axi_arvalid(d1_arvalid), .s_axi_arready(d1_arready),
        .s_axi_rdata(d1_rdata), .s_axi_rresp(d1_rresp),
        .s_axi_rlast(d1_rlast), .s_axi_rvalid(d1_rvalid),
        .s_axi_rready(d1_rready)
    );

    // ---- ELA1 @ 0x4003_0000: comes up ALREADY ARMED (STARTUP_ARM=1) ----
    // This is the startup-arm vehicle. The core arms itself out of reset, so the
    // CPU's configure -> force_idle -> arm sequence has to recover a core it did
    // not put into that state. The firmware samples this core's STATUS at boot,
    // before touching anything, so the host can confirm the hazardous
    // precondition genuinely existed rather than take it on trust.
    wire [15:0] h_awaddr, h_araddr;
    wire [31:0] h_wdata, h_rdata;
    wire [7:0]  h_arlen;
    wire [3:0]  h_wstrb;
    wire [1:0]  h_bresp, h_rresp;
    wire        h_awvalid, h_awready, h_wvalid, h_wready;
    wire        h_bvalid, h_bready;
    wire        h_arvalid, h_arready, h_rvalid, h_rready, h_rlast;

    fcapz_axi_guard #(.ADDR_W(16)) u_ela2_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(d2_awaddr), .s_awlen(d2_awlen), .s_awsize(d2_awsize),
        .s_awburst(d2_awburst), .s_awvalid(d2_awvalid), .s_awready(d2_awready),
        .s_wdata(d2_wdata), .s_wstrb(d2_wstrb), .s_wlast(d2_wlast),
        .s_wvalid(d2_wvalid), .s_wready(d2_wready),
        .s_bresp(d2_bresp), .s_bvalid(d2_bvalid), .s_bready(d2_bready),
        .s_araddr(d2_araddr), .s_arlen(d2_arlen), .s_arsize(d2_arsize),
        .s_arburst(d2_arburst), .s_arvalid(d2_arvalid), .s_arready(d2_arready),
        .s_rdata(d2_rdata), .s_rresp(d2_rresp), .s_rlast(d2_rlast),
        .s_rvalid(d2_rvalid), .s_rready(d2_rready),
        .m_awaddr(h_awaddr), .m_awvalid(h_awvalid), .m_awready(h_awready),
        .m_wdata(h_wdata), .m_wstrb(h_wstrb), .m_wvalid(h_wvalid), .m_wready(h_wready),
        .m_bresp(h_bresp), .m_bvalid(h_bvalid), .m_bready(h_bready),
        .m_araddr(h_araddr), .m_arlen(h_arlen), .m_arvalid(h_arvalid),
        .m_arready(h_arready),
        .m_rdata(h_rdata), .m_rresp(h_rresp), .m_rlast(h_rlast),
        .m_rvalid(h_rvalid), .m_rready(h_rready)
    );

    // STARTUP_ARM=1 alone is not enough to create the hazard this core is here
    // for. With the reset-default trigger config (trig_mask=0) the startup
    // capture matches immediately, so the core races to DONE and the driver
    // merely finds a completed capture -- the same state class every ordinary
    // request already starts from. DEFAULT_TRIG_EXT=2 selects AND-mode external
    // triggering (trigger_hit = internal_hit & trigger_in); trigger_in is tied
    // low below, so the startup capture arms and can NEVER trigger. The core
    // therefore sits genuinely ARMED-and-waiting until the driver recovers it,
    // which is the actual precondition force_idle-before-arm exists to survive.
    // The driver's configure() writes ext_trigger_mode=0 and the value is
    // latched at arm, so ordinary captures are unaffected.
    wire ela2_trig, ela2_armed;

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

    // ---- status LEDs ----
    // Same vector as the MicroBlaze build. The irq_out levels also go to the
    // CPU (see INTERRUPTS at the top); here they are just made visible.
    assign led = {mmcm_locked, ela2_irq, ela_irq, axi_rst};

endmodule
