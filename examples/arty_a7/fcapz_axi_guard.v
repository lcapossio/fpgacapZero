// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// AXI4 qualifier guard for the Arty debug examples.
//
// The downstream register bus accepts full-word single-beat writes. Reads
// use 32-bit INCR beats. For the ELA, DATA bursts go to the sample port and
// register bursts are split into single beats on the AXI4-Lite control port.
// When the lock is enabled, the last three words are control registers.
//
// Bad writes are drained through WLAST. Bad reads return ARLEN+1 SLVERR beats
// with RLAST on the final beat. One read and one write can be outstanding.

module fcapz_axi_guard #(
    parameter ADDR_W = 16,
    parameter ELA_DATA_PORT = 0,    // route DATA reads to the ELA's sample port
    parameter ELA_LOCK_EN = 0       // leave lock addresses on the control port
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
    output wire              m_arvalid,
    input  wire              m_arready,
    input  wire [31:0]       m_rdata,
    input  wire [1:0]        m_rresp,
    input  wire              m_rlast,
    input  wire              m_rvalid,
    output wire              m_rready,

    // The sample port shares the latched m_araddr/m_arlen values. The guard
    // has already validated 32-bit INCR reads before asserting sample_arvalid.
    output wire              sample_arvalid,
    input  wire              sample_arready,
    input  wire [31:0]       sample_rdata,
    input  wire [1:0]        sample_rresp,
    input  wire              sample_rlast,
    input  wire              sample_rvalid,
    output wire              sample_rready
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
    reg [7:0]        r_left;       // remaining control or error beats
    reg              read_sample_l, arvalid_l;

    wire read_sample = ELA_DATA_PORT && (s_araddr[15:0] >= 16'h0100) &&
                       (!ELA_LOCK_EN || (s_araddr[15:0] < 16'hFFF4));
    wire [10:0] last_page_word = {1'b0, s_araddr[11:2]} + {3'b0, s_arlen};
    wire hits_data = (s_araddr[15:8] == 8'h00) && (last_page_word >= 11'd64);
    wire hits_lock_tail = ELA_LOCK_EN && (s_araddr[15:12] == 4'hF) &&
                          (last_page_word >= 11'd1021);
    wire bad_ela_read = ELA_DATA_PORT && ((s_araddr[1:0] != 2'b00) ||
                        last_page_word[10] || hits_data || (read_sample && hits_lock_tail));
    wire control_read = ELA_DATA_PORT && !read_sample_l;

    assign m_araddr = araddr_l;
    assign m_arvalid = arvalid_l && !read_sample_l;
    assign sample_arvalid = arvalid_l && read_sample_l;

    wire       arready = read_sample_l ? sample_arready : m_arready;
    wire [31:0] rdata  = read_sample_l ? sample_rdata : m_rdata;
    wire [1:0]  rresp  = read_sample_l ? sample_rresp : m_rresp;
    wire        rlast  = read_sample_l ? sample_rlast : m_rlast;
    wire        rvalid = read_sample_l ? sample_rvalid : m_rvalid;

    // R channel: relay the slave verbatim, or drive the error response locally.
    assign s_rdata  = (r_state == R_RELAY) ? rdata : 32'h0;
    assign s_rresp  = (r_state == R_RELAY) ? rresp : RESP_SLVERR;
    assign s_rlast  = (r_state == R_RELAY && !control_read) ? rlast : (r_left == 8'd0);
    assign s_rvalid = (r_state == R_RELAY) ? rvalid
                    : (r_state == R_ERR)   ? 1'b1 : 1'b0;
    assign m_rready = (r_state == R_RELAY) && !read_sample_l && s_rready;
    assign sample_rready = (r_state == R_RELAY) && read_sample_l && s_rready;

    always @(posedge axi_clk) begin
        if (axi_rst) begin
            r_state   <= R_IDLE;
            s_arready <= 1'b1;
            arvalid_l <= 1'b0;
            read_sample_l <= 1'b0;
            m_arlen   <= 8'd0;
            araddr_l  <= {ADDR_W{1'b0}};
            r_left    <= 8'd0;
        end else begin
            case (r_state)
                R_IDLE: begin
                    if (s_arvalid && s_arready) begin
                        araddr_l  <= s_araddr[ADDR_W-1:0];
                        read_sample_l <= read_sample;
                        m_arlen   <= (ELA_DATA_PORT && !read_sample) ? 8'd0 : s_arlen;
                        r_left    <= s_arlen;
                        s_arready <= 1'b0;
                        if ((s_arsize != SIZE_4B) || (s_arburst != BURST_INCR) ||
                            bad_ela_read) begin
                            r_state <= R_ERR;
                        end else begin
                            arvalid_l <= 1'b1;
                            r_state   <= R_ADDR;
                        end
                    end
                end

                R_ADDR: begin
                    if (arvalid_l && arready) begin
                        arvalid_l <= 1'b0;
                        r_state   <= R_RELAY;
                    end
                end

                R_RELAY: begin
                    if (rvalid && s_rready) begin
                        if (s_rlast) begin
                            s_arready <= 1'b1;
                            r_state   <= R_IDLE;
                        end else if (control_read) begin
                            araddr_l  <= araddr_l + 'd4;
                            r_left    <= r_left - 8'd1;
                            arvalid_l <= 1'b1;
                            r_state   <= R_ADDR;
                        end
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
