// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// AXI4 -> fcapz_ela_axil qualifier guard (example-level bring-up hardening).
//
// The ELA's register seam is word-only and single-beat on the write path, and its
// slave port simply has no awlen/awsize/awburst/wlast/arsize/arburst inputs to
// check. Wired straight to a full AXI4 master port that is a silent-corruption
// hazard, not merely an unsupported case:
//
//   * a write burst (AWLEN>0) gets BVALID after beat 0, then the surplus W beats
//     latch in the regbus with no matching address -- so the NEXT legitimate
//     write pairs stale data with a new address. Silent, and arbitrarily later.
//   * a narrow write (WSTRB != 4'hF) commits the whole 32-bit WDATA anyway,
//     because the seam has no byte enables.
//   * a FIXED or WRAP read, or a narrow read, is serviced as if it were INCR/32
//     and returns OKAY, so the master silently gets the wrong words.
//
// Nothing in the P2a firmware or host path issues any of those today (the CPU
// does 32-bit aligned singles; the host's read_block issues ARLEN=0 singles), so
// the hazard is unreachable -- but "unreachable by the current software" is not a
// property the hardware enforces. This guard makes it one.
//
// Policy: pass through exactly what the slave really supports --
//   writes  : AWLEN==0, AWSIZE==2 (4 bytes), AWBURST==INCR, WSTRB==4'hF
//   reads   : ARSIZE==2, ARBURST==INCR, any ARLEN (the P1 burst-read path)
// Anything else is answered with SLVERR and never reaches the slave. An illegal
// write still consumes its W beats to WLAST and an illegal read still returns
// ARLEN+1 beats, so a rejected transaction cannot wedge the interconnect.
//
// One outstanding transaction per direction; read and write are independent.
// This is example glue, deliberately not in rtl/: the productised aperture (range
// checks, 4 KB boundary, per-segment guards) is P3 and lands in the core with a
// VHDL twin and a formal parity manifest. See docs/specs/axi_slave_attach.md.

module fcapz_axi_guard #(
    parameter ADDR_W = 16          // address bits forwarded to the ELA slave
) (
    input  wire              axi_clk,
    input  wire              axi_rst,       // active-high

    // ---- upstream: full AXI4 from the interconnect ----
    input  wire [31:0]       s_awaddr,
    input  wire [7:0]        s_awlen,
    input  wire [2:0]        s_awsize,
    input  wire [1:0]        s_awburst,
    input  wire              s_awvalid,
    output reg               s_awready,
    input  wire [31:0]       s_wdata,
    input  wire [3:0]        s_wstrb,
    input  wire              s_wlast,
    input  wire              s_wvalid,
    output reg               s_wready,
    output reg  [1:0]        s_bresp,
    output reg               s_bvalid,
    input  wire              s_bready,
    input  wire [31:0]       s_araddr,
    input  wire [7:0]        s_arlen,
    input  wire [2:0]        s_arsize,
    input  wire [1:0]        s_arburst,
    input  wire              s_arvalid,
    output reg               s_arready,
    output wire [31:0]       s_rdata,
    output wire [1:0]        s_rresp,
    output wire              s_rlast,
    output wire              s_rvalid,
    input  wire              s_rready,

    // ---- downstream: the ELA's reduced slave port ----
    output wire [ADDR_W-1:0] m_awaddr,
    output reg               m_awvalid,
    input  wire              m_awready,
    output reg  [31:0]       m_wdata,
    output wire [3:0]        m_wstrb,
    output reg               m_wvalid,
    input  wire              m_wready,
    input  wire [1:0]        m_bresp,
    input  wire              m_bvalid,
    output reg               m_bready,
    output wire [ADDR_W-1:0] m_araddr,
    output reg  [7:0]        m_arlen,
    output reg               m_arvalid,
    input  wire              m_arready,
    input  wire [31:0]       m_rdata,
    input  wire [1:0]        m_rresp,
    input  wire              m_rlast,
    input  wire              m_rvalid,
    output wire              m_rready
);

    localparam [1:0] RESP_OKAY   = 2'b00;
    localparam [1:0] RESP_SLVERR = 2'b10;
    localparam [1:0] BURST_INCR  = 2'b01;
    localparam [2:0] SIZE_4B     = 3'b010;

    // ---- write path ---------------------------------------------------------
    localparam [2:0] W_IDLE    = 3'd0,
                     W_DATA    = 3'd1,  // collect the (single) legal W beat
                     W_SWALLOW = 3'd2,  // drain an illegal burst to WLAST
                     W_XFER    = 3'd3,  // drive the slave
                     W_WAITB   = 3'd4,  // await the slave's B
                     W_RESP    = 3'd5;  // return B upstream

    reg [2:0]        w_state;
    reg [ADDR_W-1:0] awaddr_l;
    reg [7:0]        w_beats;      // remaining beats to drain (illegal bursts)
    reg              w_bad;

    assign m_awaddr = awaddr_l;
    assign m_wstrb  = 4'hF;        // only full-word writes ever reach the slave

    always @(posedge axi_clk) begin
        if (axi_rst) begin
            w_state   <= W_IDLE;
            s_awready <= 1'b1;
            s_wready  <= 1'b0;
            s_bvalid  <= 1'b0;
            s_bresp   <= RESP_OKAY;
            m_awvalid <= 1'b0;
            m_wvalid  <= 1'b0;
            m_bready  <= 1'b0;
            m_wdata   <= 32'h0;
            awaddr_l  <= {ADDR_W{1'b0}};
            w_beats   <= 8'd0;
            w_bad     <= 1'b0;
        end else begin
            case (w_state)
                W_IDLE: begin
                    s_bvalid <= 1'b0;
                    if (s_awvalid && s_awready) begin
                        awaddr_l  <= s_awaddr[ADDR_W-1:0];
                        w_beats   <= s_awlen;
                        w_bad     <= (s_awlen   != 8'd0)      ||
                                     (s_awsize  != SIZE_4B)   ||
                                     (s_awburst != BURST_INCR);
                        s_awready <= 1'b0;
                        s_wready  <= 1'b1;
                        w_state   <= W_DATA;
                    end
                end

                // First W beat. A legal write is forwarded; an illegal one (bad
                // qualifiers, or a sub-word strobe we cannot honour) is dropped
                // and its remaining beats drained.
                W_DATA: begin
                    if (s_wvalid && s_wready) begin
                        if (!w_bad && (s_wstrb == 4'hF)) begin
                            m_wdata   <= s_wdata;
                            m_awvalid <= 1'b1;
                            m_wvalid  <= 1'b1;
                            s_wready  <= 1'b0;
                            w_state   <= W_XFER;
                        end else begin
                            w_bad <= 1'b1;
                            if (s_wlast || (w_beats == 8'd0)) begin
                                s_wready <= 1'b0;
                                s_bvalid <= 1'b1;
                                s_bresp  <= RESP_SLVERR;
                                w_state  <= W_RESP;
                            end else begin
                                w_beats <= w_beats - 8'd1;
                                w_state <= W_SWALLOW;
                            end
                        end
                    end
                end

                W_SWALLOW: begin
                    if (s_wvalid && s_wready) begin
                        if (s_wlast || (w_beats == 8'd0)) begin
                            s_wready <= 1'b0;
                            s_bvalid <= 1'b1;
                            s_bresp  <= RESP_SLVERR;
                            w_state  <= W_RESP;
                        end else begin
                            w_beats <= w_beats - 8'd1;
                        end
                    end
                end

                W_XFER: begin
                    if (m_awvalid && m_awready) m_awvalid <= 1'b0;
                    if (m_wvalid  && m_wready ) m_wvalid  <= 1'b0;
                    if ((!m_awvalid || m_awready) && (!m_wvalid || m_wready)) begin
                        m_bready <= 1'b1;
                        w_state  <= W_WAITB;
                    end
                end

                W_WAITB: begin
                    if (m_bvalid && m_bready) begin
                        m_bready <= 1'b0;
                        s_bresp  <= m_bresp;
                        s_bvalid <= 1'b1;
                        w_state  <= W_RESP;
                    end
                end

                W_RESP: begin
                    if (s_bvalid && s_bready) begin
                        s_bvalid  <= 1'b0;
                        s_awready <= 1'b1;
                        w_state   <= W_IDLE;
                    end
                end

                default: w_state <= W_IDLE;
            endcase
        end
    end

    // ---- read path ----------------------------------------------------------
    localparam [1:0] R_IDLE  = 2'd0,
                     R_ADDR  = 2'd1,  // drive AR at the slave
                     R_RELAY = 2'd2,  // pass the slave's R beats through
                     R_ERR   = 2'd3;  // synthesise ARLEN+1 SLVERR beats

    reg [1:0]        r_state;
    reg [ADDR_W-1:0] araddr_l;
    reg [7:0]        r_left;       // error beats still owed

    assign m_araddr = araddr_l;

    // R channel: relay the slave verbatim, or drive the error response locally.
    assign s_rdata  = (r_state == R_RELAY) ? m_rdata : 32'h0;
    assign s_rresp  = (r_state == R_RELAY) ? m_rresp : RESP_SLVERR;
    assign s_rlast  = (r_state == R_RELAY) ? m_rlast : (r_left == 8'd0);
    assign s_rvalid = (r_state == R_RELAY) ? m_rvalid
                    : (r_state == R_ERR)   ? 1'b1 : 1'b0;
    assign m_rready = (r_state == R_RELAY) ? s_rready : 1'b0;

    always @(posedge axi_clk) begin
        if (axi_rst) begin
            r_state   <= R_IDLE;
            s_arready <= 1'b1;
            m_arvalid <= 1'b0;
            m_arlen   <= 8'd0;
            araddr_l  <= {ADDR_W{1'b0}};
            r_left    <= 8'd0;
        end else begin
            case (r_state)
                R_IDLE: begin
                    if (s_arvalid && s_arready) begin
                        araddr_l  <= s_araddr[ADDR_W-1:0];
                        m_arlen   <= s_arlen;
                        r_left    <= s_arlen;
                        s_arready <= 1'b0;
                        // ARLEN is fine (the P1 burst path); only the shape of a
                        // beat and the burst type have to be right.
                        if ((s_arsize != SIZE_4B) || (s_arburst != BURST_INCR)) begin
                            r_state <= R_ERR;
                        end else begin
                            m_arvalid <= 1'b1;
                            r_state   <= R_ADDR;
                        end
                    end
                end

                R_ADDR: begin
                    if (m_arvalid && m_arready) begin
                        m_arvalid <= 1'b0;
                        r_state   <= R_RELAY;
                    end
                end

                R_RELAY: begin
                    if (m_rvalid && s_rready && m_rlast) begin
                        s_arready <= 1'b1;
                        r_state   <= R_IDLE;
                    end
                end

                R_ERR: begin
                    if (s_rready) begin
                        if (r_left == 8'd0) begin
                            s_arready <= 1'b1;
                            r_state   <= R_IDLE;
                        end else begin
                            r_left <= r_left - 8'd1;
                        end
                    end
                end

                default: r_state <= R_IDLE;
            endcase
        end
    end

endmodule
