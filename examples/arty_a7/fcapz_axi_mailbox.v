// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// CPU <-> host mailbox: a small, range-checked AXI4 scratch slave.
//
// Replaces the earlier use of tb/axi4_test_slave as the P2a mailbox. That model
// is a simulation aid and behaves like one in silicon: it wraps every address
// modulo NUM_WORDS, so a 32-word file sitting behind a 64 KB decode is really a
// 128-byte memory mirrored 512 times (a stray write at base+0x80 would land on
// REQ at base+0x00), and its ERROR/HANG addresses are unreachable inside the
// window anyway. Harmless for the accesses P2a actually makes, but the wrong
// thing to ship in an example people copy.
//
// This slave instead decodes its real extent and answers SLVERR outside it, so a
// stray access is reported rather than silently aliased onto a live register.
// Byte enables are honoured. INCR bursts are supported on both channels; FIXED
// and WRAP are rejected. Contents survive axi_rst (only power-up initialises
// them) so a capture result stays readable across a board reset -- the host
// invalidates the result fields itself before each request, which is what makes
// a stale read detectable.
//
// Layout: see examples/arty_a7/legacy-microblaze/fw/fcapz_mb.h.

module fcapz_axi_mailbox #(
    parameter ADDR_W    = 32,
    parameter NUM_WORDS = 32       // must be a power of two
) (
    input  wire              clk,
    input  wire              rst,          // active-high

    input  wire [ADDR_W-1:0] s_axi_awaddr,
    input  wire [7:0]        s_axi_awlen,
    input  wire [2:0]        s_axi_awsize,
    input  wire [1:0]        s_axi_awburst,
    input  wire              s_axi_awvalid,
    output reg               s_axi_awready,
    input  wire [31:0]       s_axi_wdata,
    input  wire [3:0]        s_axi_wstrb,
    input  wire              s_axi_wlast,
    input  wire              s_axi_wvalid,
    output reg               s_axi_wready,
    output reg  [1:0]        s_axi_bresp,
    output reg               s_axi_bvalid,
    input  wire              s_axi_bready,

    input  wire [ADDR_W-1:0] s_axi_araddr,
    input  wire [7:0]        s_axi_arlen,
    input  wire [2:0]        s_axi_arsize,
    input  wire [1:0]        s_axi_arburst,
    input  wire              s_axi_arvalid,
    output reg               s_axi_arready,
    output reg  [31:0]       s_axi_rdata,
    output reg  [1:0]        s_axi_rresp,
    output reg               s_axi_rlast,
    output reg               s_axi_rvalid,
    input  wire              s_axi_rready
);

    localparam IDX_W = $clog2(NUM_WORDS);

    localparam [1:0] RESP_OKAY   = 2'b00;
    localparam [1:0] RESP_SLVERR = 2'b10;
    localparam [1:0] BURST_INCR  = 2'b01;
    localparam [2:0] SIZE_4B     = 3'b010;

    reg [31:0] mem [0:NUM_WORDS-1];

    integer init_i;
    initial begin
        for (init_i = 0; init_i < NUM_WORDS; init_i = init_i + 1)
            mem[init_i] = 32'h0;
    end

    // A byte address is in range only if it lands inside the real register file,
    // not merely inside the decoded window. Bits above the file alias nothing --
    // they fault.
    function in_range;
        input [15:0] byte_addr;
        in_range = (byte_addr[15:IDX_W+2] == {(14-IDX_W){1'b0}});
    endfunction

    function [IDX_W-1:0] word_index;
        input [15:0] byte_addr;
        word_index = byte_addr[IDX_W+1:2];
    endfunction

    // ---- write channel ------------------------------------------------------
    localparam [1:0] W_IDLE = 2'd0, W_DATA = 2'd1, W_RESP = 2'd2;

    reg [1:0]  w_state;
    reg [15:0] w_addr;
    reg        w_err;
    integer    wb;

    always @(posedge clk) begin
        if (rst) begin
            w_state       <= W_IDLE;
            s_axi_awready <= 1'b1;
            s_axi_wready  <= 1'b0;
            s_axi_bvalid  <= 1'b0;
            s_axi_bresp   <= RESP_OKAY;
            w_addr        <= 16'h0;
            w_err         <= 1'b0;
        end else begin
            case (w_state)
                W_IDLE: begin
                    s_axi_bvalid <= 1'b0;
                    if (s_axi_awvalid && s_axi_awready) begin
                        w_addr        <= s_axi_awaddr[15:0];
                        // Reject anything that is not a word-sized INCR burst;
                        // the beats are still consumed so the bus cannot wedge.
                        w_err         <= (s_axi_awsize  != SIZE_4B) ||
                                         (s_axi_awburst != BURST_INCR);
                        s_axi_awready <= 1'b0;
                        s_axi_wready  <= 1'b1;
                        w_state       <= W_DATA;
                    end
                end

                W_DATA: begin
                    if (s_axi_wvalid && s_axi_wready) begin
                        if (!w_err && in_range(w_addr)) begin
                            for (wb = 0; wb < 4; wb = wb + 1) begin
                                if (s_axi_wstrb[wb])
                                    mem[word_index(w_addr)][wb*8 +: 8]
                                        <= s_axi_wdata[wb*8 +: 8];
                            end
                        end else begin
                            w_err <= 1'b1;
                        end
                        w_addr <= w_addr + 16'd4;
                        if (s_axi_wlast) begin
                            s_axi_wready <= 1'b0;
                            s_axi_bvalid <= 1'b1;
                            s_axi_bresp  <= (w_err || !in_range(w_addr))
                                            ? RESP_SLVERR : RESP_OKAY;
                            w_state      <= W_RESP;
                        end
                    end
                end

                W_RESP: begin
                    if (s_axi_bvalid && s_axi_bready) begin
                        s_axi_bvalid  <= 1'b0;
                        s_axi_awready <= 1'b1;
                        w_state       <= W_IDLE;
                    end
                end

                default: w_state <= W_IDLE;
            endcase
        end
    end

    // ---- read channel -------------------------------------------------------
    localparam [1:0] R_IDLE = 2'd0, R_DATA = 2'd1;

    reg [1:0]  r_state;
    reg [15:0] r_addr;
    reg [7:0]  r_left;
    reg        r_err;

    always @(posedge clk) begin
        if (rst) begin
            r_state       <= R_IDLE;
            s_axi_arready <= 1'b1;
            s_axi_rvalid  <= 1'b0;
            s_axi_rlast   <= 1'b0;
            s_axi_rdata   <= 32'h0;
            s_axi_rresp   <= RESP_OKAY;
            r_addr        <= 16'h0;
            r_left        <= 8'd0;
            r_err         <= 1'b0;
        end else begin
            case (r_state)
                R_IDLE: begin
                    s_axi_rvalid <= 1'b0;
                    if (s_axi_arvalid && s_axi_arready) begin
                        r_addr        <= s_axi_araddr[15:0];
                        r_left        <= s_axi_arlen;
                        r_err         <= (s_axi_arsize  != SIZE_4B) ||
                                         (s_axi_arburst != BURST_INCR);
                        s_axi_arready <= 1'b0;
                        r_state       <= R_DATA;
                    end
                end

                R_DATA: begin
                    // Present a beat, then advance once the master takes it.
                    if (!s_axi_rvalid) begin
                        s_axi_rvalid <= 1'b1;
                        s_axi_rlast  <= (r_left == 8'd0);
                        if (!r_err && in_range(r_addr)) begin
                            s_axi_rdata <= mem[word_index(r_addr)];
                            s_axi_rresp <= RESP_OKAY;
                        end else begin
                            s_axi_rdata <= 32'h0;
                            s_axi_rresp <= RESP_SLVERR;
                        end
                    end else if (s_axi_rready) begin
                        s_axi_rvalid <= 1'b0;
                        if (r_left == 8'd0) begin
                            s_axi_rlast   <= 1'b0;
                            s_axi_arready <= 1'b1;
                            r_state       <= R_IDLE;
                        end else begin
                            r_left <= r_left - 8'd1;
                            r_addr <= r_addr + 16'd4;
                        end
                    end
                end

                default: r_state <= R_IDLE;
            endcase
        end
    end

endmodule
