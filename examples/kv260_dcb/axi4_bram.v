// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps
// AXI4 slave over one block RAM, for the KV260 deep capture buffer bring-up
// design: it stands in for external memory.
//
// INCR bursts only (FIXED and WRAP are treated as INCR), full-width beats,
// byte strobes honoured.  The address wraps every WORDS * DATA_W/8 bytes.
// One write burst and one read burst can be in progress at a time, each on
// its own BRAM port; a write burst takes one clock per beat plus two, a
// read burst three clocks per beat (the RAM output is registered, so a deep
// cascade of block RAMs still meets timing).  Responses are always OKAY and carry the
// request's ID.
module axi4_bram #(
    parameter ADDR_W = 32,
    parameter DATA_W = 32,
    parameter ID_W   = 5,
    parameter WORDS  = 65536    // power of two
) (
    input  wire                  clk,
    input  wire                  rst,          // active-high, synchronous
    input  wire [ID_W-1:0]       s_axi_awid,
    input  wire [ADDR_W-1:0]     s_axi_awaddr,
    input  wire [7:0]            s_axi_awlen,
    input  wire                  s_axi_awvalid,
    output reg                   s_axi_awready,
    input  wire [DATA_W-1:0]     s_axi_wdata,
    input  wire [DATA_W/8-1:0]   s_axi_wstrb,
    input  wire                  s_axi_wlast,
    input  wire                  s_axi_wvalid,
    output reg                   s_axi_wready,
    output reg  [ID_W-1:0]       s_axi_bid,
    output wire [1:0]            s_axi_bresp,
    output reg                   s_axi_bvalid,
    input  wire                  s_axi_bready,
    input  wire [ID_W-1:0]       s_axi_arid,
    input  wire [ADDR_W-1:0]     s_axi_araddr,
    input  wire [7:0]            s_axi_arlen,
    input  wire                  s_axi_arvalid,
    output reg                   s_axi_arready,
    output reg  [ID_W-1:0]       s_axi_rid,
    output wire [DATA_W-1:0]     s_axi_rdata,
    output wire [1:0]            s_axi_rresp,
    output reg                   s_axi_rlast,
    output reg                   s_axi_rvalid,
    input  wire                  s_axi_rready
);
    localparam NB = DATA_W / 8;
    localparam LB = $clog2(NB);
    localparam WA = $clog2(WORDS);

    (* ram_style = "block" *) reg [DATA_W-1:0] mem [0:WORDS-1];

    assign s_axi_bresp = 2'b00;
    assign s_axi_rresp = 2'b00;

    // ---- Write ----
    reg [WA-1:0] w_addr;
    wire         w_fire = s_axi_wvalid && s_axi_wready;

    integer b;
    always @(posedge clk)
        if (w_fire)
            for (b = 0; b < NB; b = b + 1)
                if (s_axi_wstrb[b])
                    mem[w_addr][b*8 +: 8] <= s_axi_wdata[b*8 +: 8];

    always @(posedge clk) begin
        if (rst) begin
            s_axi_awready <= 1'b1;
            s_axi_wready  <= 1'b0;
            s_axi_bvalid  <= 1'b0;
            s_axi_bid     <= {ID_W{1'b0}};
            w_addr        <= {WA{1'b0}};
        end else begin
            if (s_axi_awvalid && s_axi_awready) begin
                w_addr        <= s_axi_awaddr[LB +: WA];
                s_axi_bid     <= s_axi_awid;
                s_axi_awready <= 1'b0;
                s_axi_wready  <= 1'b1;
            end
            if (w_fire) begin
                w_addr <= w_addr + 1'b1;
                if (s_axi_wlast) begin
                    s_axi_wready <= 1'b0;
                    s_axi_bvalid <= 1'b1;
                end
            end
            if (s_axi_bvalid && s_axi_bready) begin
                s_axi_bvalid  <= 1'b0;
                s_axi_awready <= 1'b1;
            end
        end
    end

    // ---- Read ----
    // R_FETCH reads r_addr from the RAM, R_REG registers the word, and
    // R_BEAT holds it on RDATA until the master takes it.
    localparam R_IDLE = 2'd0, R_FETCH = 2'd1, R_REG = 2'd2, R_BEAT = 2'd3;
    reg [1:0]        r_state;
    reg [WA-1:0]     r_addr;
    reg [7:0]        r_left;
    reg [DATA_W-1:0] r_ram, r_data;

    always @(posedge clk) begin
        if (r_state == R_FETCH)
            r_ram <= mem[r_addr];
        if (r_state == R_REG)
            r_data <= r_ram;
    end
    assign s_axi_rdata = r_data;

    always @(posedge clk) begin
        if (rst) begin
            r_state       <= R_IDLE;
            s_axi_arready <= 1'b1;
            s_axi_rvalid  <= 1'b0;
            s_axi_rlast   <= 1'b0;
            s_axi_rid     <= {ID_W{1'b0}};
            r_addr        <= {WA{1'b0}};
            r_left        <= 8'd0;
        end else begin
            case (r_state)
                R_IDLE:
                    if (s_axi_arvalid) begin
                        r_addr        <= s_axi_araddr[LB +: WA];
                        r_left        <= s_axi_arlen;
                        s_axi_rid     <= s_axi_arid;
                        s_axi_arready <= 1'b0;
                        r_state       <= R_FETCH;
                    end
                R_FETCH:
                    r_state <= R_REG;
                R_REG: begin
                    s_axi_rvalid <= 1'b1;
                    s_axi_rlast  <= (r_left == 8'd0);
                    r_state      <= R_BEAT;
                end
                R_BEAT:
                    if (s_axi_rready) begin
                        s_axi_rvalid <= 1'b0;
                        s_axi_rlast  <= 1'b0;
                        if (r_left == 8'd0) begin
                            s_axi_arready <= 1'b1;
                            r_state       <= R_IDLE;
                        end else begin
                            r_addr  <= r_addr + 1'b1;
                            r_left  <= r_left - 1'b1;
                            r_state <= R_FETCH;
                        end
                    end
            endcase
        end
    end
endmodule
