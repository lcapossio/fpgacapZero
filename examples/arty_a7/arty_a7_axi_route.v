// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// AXI4 address routing for the Arty A7 debug examples.
//
// fcapz_axi_interconnect is a generated 2-master x 1-slave crossbar: its single
// downstream port spans the whole 4 GiB map, which is all the DE25/Arty traffic
// designs needed (one axi4_test_slave). A CPU-driven ELA example needs three
// slaves behind that one port -- two fcapz_ela_axil instances and the host
// mailbox -- and the axiZero generator is not vendored here, so the map is
// decoded downstream instead of regenerating the crossbar for 2x3.
//
//   interconnect m0 --> arty_a7_axi_route --+-- m0: ELA0  (via fcapz_axi_guard)
//                                          +-- m1: mailbox
//                                          +-- m2: ELA1  (via fcapz_axi_guard)
//
// Decode first checks that the address lies inside the demux's own window,
// (addr & MATCH_MASK) == MATCH_BASE, then compares addr[ADDR_SEL_HI:ADDR_SEL_LO]
// against three match values. An address outside the window, or matching none
// of the values, is completed by this module with a DECERR response, so an
// errant master can neither hang the bus nor alias onto a live slave. Without
// the window check only the select bits are decoded, and every address whose
// select bits match -- 0x4004_0004 as readily as 0x4000_0004 -- reaches that
// slave; the slaves keep only their low address bits, so the alias lands on a
// real register (ELA0 CTRL, in that example). MATCH_MASK = 0 disables the
// check and decodes the select bits alone.
//
// Two properties this module must hold, both learned the hard way elsewhere in
// this repo:
//
//   1. The write and read paths are INDEPENDENT state machines. Sharing state
//      between them is how fcapz_axil_regbus came to drop a request slot while
//      retiring the other channel's response while handling overlapped AW/W/AR. AW/W/B and AR/R here never interact.
//   2. Each path is single-outstanding, and the decoded slave select plus the
//      master's transaction ID are LATCHED at acceptance and held through the
//      response handshake. The downstream slaves (fcapz_axi_guard,
//      fcapz_axi_mailbox) have no ID ports at all, so the ID must be returned
//      from here or a master with outstanding IDs cannot match its responses.
//
// Burst support: W beats are forwarded until wlast and R beats until the
// selected slave's rlast, so a bursting master (the EJTAG-AXI bridge reads the
// mailbox in bursts) works unchanged. The DECERR path synthesises the right
// number of read beats from arlen itself.

module arty_a7_axi_route #(
    parameter integer ID_W         = 5,   // interconnect m0 ids: 4-bit master + 1-bit index
    parameter integer ADDR_SEL_HI  = 17,  // decode window, inclusive
    parameter integer ADDR_SEL_LO  = 16,
    parameter [1:0]   S0_SEL       = 2'b00,
    parameter [1:0]   S1_SEL       = 2'b01,
    parameter [1:0]   S2_SEL       = 2'b11,
    parameter [31:0]  MATCH_BASE   = 32'h0000_0000,  // window: (addr & MATCH_MASK)
    parameter [31:0]  MATCH_MASK   = 32'h0000_0000   //   == MATCH_BASE; 0 = whole map
) (
    input  wire               axi_clk,
    input  wire               axi_rst,        // active-high

    // ---- upstream slave port (from the interconnect) ----
    input  wire [ID_W-1:0]    s_awid,
    input  wire [31:0]        s_awaddr,
    input  wire [7:0]         s_awlen,
    input  wire [2:0]         s_awsize,
    input  wire [1:0]         s_awburst,
    input  wire [2:0]         s_awprot,
    input  wire               s_awvalid,
    output wire               s_awready,
    input  wire [31:0]        s_wdata,
    input  wire [3:0]         s_wstrb,
    input  wire               s_wlast,
    input  wire               s_wvalid,
    output wire               s_wready,
    output wire [ID_W-1:0]    s_bid,
    output wire [1:0]         s_bresp,
    output wire               s_bvalid,
    input  wire               s_bready,
    input  wire [ID_W-1:0]    s_arid,
    input  wire [31:0]        s_araddr,
    input  wire [7:0]         s_arlen,
    input  wire [2:0]         s_arsize,
    input  wire [1:0]         s_arburst,
    input  wire [2:0]         s_arprot,
    input  wire               s_arvalid,
    output wire               s_arready,
    output wire [ID_W-1:0]    s_rid,
    output wire [31:0]        s_rdata,
    output wire [1:0]         s_rresp,
    output wire               s_rlast,
    output wire               s_rvalid,
    input  wire               s_rready,

    // ---- downstream master port 0 ----
    output wire [31:0]        m0_awaddr,
    output wire [7:0]         m0_awlen,
    output wire [2:0]         m0_awsize,
    output wire [1:0]         m0_awburst,
    output wire [2:0]         m0_awprot,
    output wire               m0_awvalid,
    input  wire               m0_awready,
    output wire [31:0]        m0_wdata,
    output wire [3:0]         m0_wstrb,
    output wire               m0_wlast,
    output wire               m0_wvalid,
    input  wire               m0_wready,
    input  wire [1:0]         m0_bresp,
    input  wire               m0_bvalid,
    output wire               m0_bready,
    output wire [31:0]        m0_araddr,
    output wire [7:0]         m0_arlen,
    output wire [2:0]         m0_arsize,
    output wire [1:0]         m0_arburst,
    output wire [2:0]         m0_arprot,
    output wire               m0_arvalid,
    input  wire               m0_arready,
    input  wire [31:0]        m0_rdata,
    input  wire [1:0]         m0_rresp,
    input  wire               m0_rlast,
    input  wire               m0_rvalid,
    output wire               m0_rready,

    // ---- downstream master port 1 ----
    output wire [31:0]        m1_awaddr,
    output wire [7:0]         m1_awlen,
    output wire [2:0]         m1_awsize,
    output wire [1:0]         m1_awburst,
    output wire [2:0]         m1_awprot,
    output wire               m1_awvalid,
    input  wire               m1_awready,
    output wire [31:0]        m1_wdata,
    output wire [3:0]         m1_wstrb,
    output wire               m1_wlast,
    output wire               m1_wvalid,
    input  wire               m1_wready,
    input  wire [1:0]         m1_bresp,
    input  wire               m1_bvalid,
    output wire               m1_bready,
    output wire [31:0]        m1_araddr,
    output wire [7:0]         m1_arlen,
    output wire [2:0]         m1_arsize,
    output wire [1:0]         m1_arburst,
    output wire [2:0]         m1_arprot,
    output wire               m1_arvalid,
    input  wire               m1_arready,
    input  wire [31:0]        m1_rdata,
    input  wire [1:0]         m1_rresp,
    input  wire               m1_rlast,
    input  wire               m1_rvalid,
    output wire               m1_rready,

    // ---- downstream master port 2 ----
    output wire [31:0]        m2_awaddr,
    output wire [7:0]         m2_awlen,
    output wire [2:0]         m2_awsize,
    output wire [1:0]         m2_awburst,
    output wire [2:0]         m2_awprot,
    output wire               m2_awvalid,
    input  wire               m2_awready,
    output wire [31:0]        m2_wdata,
    output wire [3:0]         m2_wstrb,
    output wire               m2_wlast,
    output wire               m2_wvalid,
    input  wire               m2_wready,
    input  wire [1:0]         m2_bresp,
    input  wire               m2_bvalid,
    output wire               m2_bready,
    output wire [31:0]        m2_araddr,
    output wire [7:0]         m2_arlen,
    output wire [2:0]         m2_arsize,
    output wire [1:0]         m2_arburst,
    output wire [2:0]         m2_arprot,
    output wire               m2_arvalid,
    input  wire               m2_arready,
    input  wire [31:0]        m2_rdata,
    input  wire [1:0]         m2_rresp,
    input  wire               m2_rlast,
    input  wire               m2_rvalid,
    output wire               m2_rready
);

    localparam [1:0] RESP_OKAY   = 2'b00;
    localparam [1:0] RESP_DECERR = 2'b11;

    // Select encoding: 0,1,2 are the three slaves; 3 means "unmapped".
    localparam [1:0] SEL_NONE = 2'd3;

    localparam SEL_W = ADDR_SEL_HI - ADDR_SEL_LO + 1;

    // Declared here, before use: iverilog rejects a continuous assign that
    // references a reg declared further down the file.
    reg [2:0] aw_done_q;
    reg [2:0] ar_done_q;

    function [1:0] decode;
        input [31:0] addr;
        reg [SEL_W-1:0] window;
        begin
            window = addr[ADDR_SEL_HI:ADDR_SEL_LO];
            if ((addr & MATCH_MASK) != MATCH_BASE) decode = SEL_NONE;
            else if (window == S0_SEL[SEL_W-1:0]) decode = 2'd0;
            else if (window == S1_SEL[SEL_W-1:0]) decode = 2'd1;
            else if (window == S2_SEL[SEL_W-1:0]) decode = 2'd2;
            else                                  decode = SEL_NONE;
        end
    endfunction

    // ======================================================================
    // Write path -- its own state machine, touching nothing the read path owns
    // ======================================================================
    localparam [1:0] W_IDLE = 2'd0, W_DATA = 2'd1, W_RESP = 2'd2;

    reg [1:0]      wstate;
    reg [1:0]      wsel;
    reg [ID_W-1:0] wid;
    reg [31:0]     waddr;
    reg [7:0]      wlen;
    reg [2:0]      wsize;
    reg [1:0]      wburst;
    reg [2:0]      wprot;

    assign s_awready = (wstate == W_IDLE);

    // W beats go to the latched slave; an unmapped write is absorbed here.
    wire w_live  = (wstate == W_DATA) && (wsel != SEL_NONE);
    wire w_sink  = (wstate == W_DATA) && (wsel == SEL_NONE);
    wire w_slave_ready = (wsel == 2'd0) ? m0_wready
                       : (wsel == 2'd1) ? m1_wready
                       : (wsel == 2'd2) ? m2_wready
                       : 1'b0;
    assign s_wready = w_sink || (w_live && w_slave_ready);

    wire w_beat_done = (wstate == W_DATA) && s_wvalid && s_wready && s_wlast;

    // B: OKAY/SLVERR from the slave, or DECERR synthesised for an unmapped one.
    wire       b_slave_valid = (wsel == 2'd0) ? m0_bvalid
                             : (wsel == 2'd1) ? m1_bvalid
                             : (wsel == 2'd2) ? m2_bvalid
                             : 1'b0;
    wire [1:0] b_slave_resp  = (wsel == 2'd0) ? m0_bresp
                             : (wsel == 2'd1) ? m1_bresp
                             : (wsel == 2'd2) ? m2_bresp
                             : RESP_OKAY;

    assign s_bvalid = (wstate == W_RESP) && ((wsel == SEL_NONE) || b_slave_valid);
    assign s_bresp  = (wsel == SEL_NONE) ? RESP_DECERR : b_slave_resp;
    assign s_bid    = wid;

    always @(posedge axi_clk) begin
        if (axi_rst) begin
            wstate <= W_IDLE;
            wsel   <= SEL_NONE;
            wid    <= {ID_W{1'b0}};
            waddr  <= 32'h0;
            wlen   <= 8'h0;
            wsize  <= 3'h0;
            wburst <= 2'h0;
            wprot  <= 3'h0;
        end else begin
            case (wstate)
            W_IDLE: if (s_awvalid) begin
                // Latch select AND id at acceptance; both must survive to B.
                wsel   <= decode(s_awaddr);
                wid    <= s_awid;
                waddr  <= s_awaddr;
                wlen   <= s_awlen;
                wsize  <= s_awsize;
                wburst <= s_awburst;
                wprot  <= s_awprot;
                wstate <= W_DATA;
            end
            W_DATA: if (w_beat_done) wstate <= W_RESP;
            W_RESP: if (s_bvalid && s_bready) wstate <= W_IDLE;
            default: wstate <= W_IDLE;
            endcase
        end
    end

    // ======================================================================
    // Read path -- independent of the write path
    // ======================================================================
    localparam [1:0] R_IDLE = 2'd0, R_DATA = 2'd1;

    reg [1:0]      rstate;
    reg [1:0]      rsel;
    reg [ID_W-1:0] rid;
    reg [31:0]     raddr;
    reg [7:0]      rlen;
    reg [2:0]      rsize;
    reg [1:0]      rburst;
    reg [2:0]      rprot;
    reg [7:0]      rbeats_left;   // DECERR path only

    assign s_arready = (rstate == R_IDLE);

    wire r_live = (rstate == R_DATA) && (rsel != SEL_NONE);
    wire r_fake = (rstate == R_DATA) && (rsel == SEL_NONE);

    wire       r_slave_valid = (rsel == 2'd0) ? m0_rvalid
                             : (rsel == 2'd1) ? m1_rvalid
                             : (rsel == 2'd2) ? m2_rvalid
                             : 1'b0;
    wire [31:0] r_slave_data = (rsel == 2'd0) ? m0_rdata
                             : (rsel == 2'd1) ? m1_rdata
                             : (rsel == 2'd2) ? m2_rdata
                             : 32'h0;
    wire [1:0] r_slave_resp  = (rsel == 2'd0) ? m0_rresp
                             : (rsel == 2'd1) ? m1_rresp
                             : (rsel == 2'd2) ? m2_rresp
                             : RESP_OKAY;
    wire       r_slave_last  = (rsel == 2'd0) ? m0_rlast
                             : (rsel == 2'd1) ? m1_rlast
                             : (rsel == 2'd2) ? m2_rlast
                             : 1'b0;

    assign s_rvalid = r_fake || (r_live && r_slave_valid);
    assign s_rdata  = r_fake ? 32'h0 : r_slave_data;
    assign s_rresp  = r_fake ? RESP_DECERR : r_slave_resp;
    // An unmapped read still owes the master arlen+1 beats with rlast on the
    // last one, or it will wait forever for the end of its burst.
    assign s_rlast  = r_fake ? (rbeats_left == 8'h0) : r_slave_last;
    assign s_rid    = rid;

    wire r_done = (rstate == R_DATA) && s_rvalid && s_rready && s_rlast;

    always @(posedge axi_clk) begin
        if (axi_rst) begin
            rstate      <= R_IDLE;
            rsel        <= SEL_NONE;
            rid         <= {ID_W{1'b0}};
            raddr       <= 32'h0;
            rlen        <= 8'h0;
            rsize       <= 3'h0;
            rburst      <= 2'h0;
            rprot       <= 3'h0;
            rbeats_left <= 8'h0;
        end else begin
            case (rstate)
            R_IDLE: if (s_arvalid) begin
                rsel        <= decode(s_araddr);
                rid         <= s_arid;
                raddr       <= s_araddr;
                rlen        <= s_arlen;
                rsize       <= s_arsize;
                rburst      <= s_arburst;
                rprot       <= s_arprot;
                rbeats_left <= s_arlen;
                rstate      <= R_DATA;
            end
            R_DATA: begin
                if (r_fake && s_rvalid && s_rready && (rbeats_left != 8'h0))
                    rbeats_left <= rbeats_left - 8'd1;
                if (r_done) rstate <= R_IDLE;
            end
            default: rstate <= R_IDLE;
            endcase
        end
    end

    // ======================================================================
    // Downstream fan-out. Address/control are driven from the latched copies so
    // they stay stable for the whole transaction even if the master changes its
    // request lines after acceptance.
    // ======================================================================
    assign m0_awaddr  = waddr;   assign m1_awaddr  = waddr;   assign m2_awaddr  = waddr;
    assign m0_awlen   = wlen;    assign m1_awlen   = wlen;    assign m2_awlen   = wlen;
    assign m0_awsize  = wsize;   assign m1_awsize  = wsize;   assign m2_awsize  = wsize;
    assign m0_awburst = wburst;  assign m1_awburst = wburst;  assign m2_awburst = wburst;
    assign m0_awprot  = wprot;   assign m1_awprot  = wprot;   assign m2_awprot  = wprot;

    // AW is presented for one accepted request, to the decoded slave only, and
    // stays presented until that slave takes it -- through W_RESP too. A slave
    // may legally accept every W beat, WLAST included, before it accepts AW;
    // the FSM then reaches W_RESP with AW still pending, and withdrawing it
    // there leaves the slave waiting for an address that never comes and the
    // master waiting for a B that never comes. aw_done_q stops the re-offer.
    wire aw_offer = (wstate == W_DATA) || (wstate == W_RESP);
    assign m0_awvalid = aw_offer && (wsel == 2'd0) && !aw_done_q[0];
    assign m1_awvalid = aw_offer && (wsel == 2'd1) && !aw_done_q[1];
    assign m2_awvalid = aw_offer && (wsel == 2'd2) && !aw_done_q[2];

    // Remember that a slave took AW, so it is not offered again while the W
    // beats of the same transaction are still streaming.
    always @(posedge axi_clk) begin
        if (axi_rst) aw_done_q <= 3'b000;
        else if (wstate == W_IDLE) aw_done_q <= 3'b000;
        else begin
            if (m0_awvalid && m0_awready) aw_done_q[0] <= 1'b1;
            if (m1_awvalid && m1_awready) aw_done_q[1] <= 1'b1;
            if (m2_awvalid && m2_awready) aw_done_q[2] <= 1'b1;
        end
    end

    assign m0_wdata  = s_wdata;  assign m1_wdata  = s_wdata;  assign m2_wdata  = s_wdata;
    assign m0_wstrb  = s_wstrb;  assign m1_wstrb  = s_wstrb;  assign m2_wstrb  = s_wstrb;
    assign m0_wlast  = s_wlast;  assign m1_wlast  = s_wlast;  assign m2_wlast  = s_wlast;
    assign m0_wvalid = w_live && (wsel == 2'd0) && s_wvalid;
    assign m1_wvalid = w_live && (wsel == 2'd1) && s_wvalid;
    assign m2_wvalid = w_live && (wsel == 2'd2) && s_wvalid;

    assign m0_bready = (wstate == W_RESP) && (wsel == 2'd0) && s_bready;
    assign m1_bready = (wstate == W_RESP) && (wsel == 2'd1) && s_bready;
    assign m2_bready = (wstate == W_RESP) && (wsel == 2'd2) && s_bready;

    assign m0_araddr  = raddr;   assign m1_araddr  = raddr;   assign m2_araddr  = raddr;
    assign m0_arlen   = rlen;    assign m1_arlen   = rlen;    assign m2_arlen   = rlen;
    assign m0_arsize  = rsize;   assign m1_arsize  = rsize;   assign m2_arsize  = rsize;
    assign m0_arburst = rburst;  assign m1_arburst = rburst;  assign m2_arburst = rburst;
    assign m0_arprot  = rprot;   assign m1_arprot  = rprot;   assign m2_arprot  = rprot;

    wire ar_offer = (rstate == R_DATA);
    assign m0_arvalid = ar_offer && (rsel == 2'd0) && !ar_done_q[0];
    assign m1_arvalid = ar_offer && (rsel == 2'd1) && !ar_done_q[1];
    assign m2_arvalid = ar_offer && (rsel == 2'd2) && !ar_done_q[2];

    always @(posedge axi_clk) begin
        if (axi_rst) ar_done_q <= 3'b000;
        else if (rstate == R_IDLE) ar_done_q <= 3'b000;
        else begin
            if (m0_arvalid && m0_arready) ar_done_q[0] <= 1'b1;
            if (m1_arvalid && m1_arready) ar_done_q[1] <= 1'b1;
            if (m2_arvalid && m2_arready) ar_done_q[2] <= 1'b1;
        end
    end

    assign m0_rready = r_live && (rsel == 2'd0) && s_rready;
    assign m1_rready = r_live && (rsel == 2'd1) && s_rready;
    assign m2_rready = r_live && (rsel == 2'd2) && s_rready;

endmodule
