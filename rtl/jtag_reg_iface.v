// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// JTAG to parallel register bus bridge (vendor-agnostic).
//
// TAP signals (tck, tdi, tdo, capture, shift, update, sel) are
// provided by an external vendor-specific TAP wrapper.  tdo_next is the
// value tdo takes at the next tck edge, for a TAP that samples TDO at the
// same edge the scan logic advances on (jtag_tap_ecp5); others leave it open.
//
// 49-bit DR protocol (LSB-first on the wire):
//   bits[31:0]  = wdata / rdata
//   bits[47:32] = addr[15:0]
//   bits[48]    = rnw (1 = write, 0 = read)

module jtag_reg_iface (
    input  wire        arst,

    // TAP signals (from vendor-specific wrapper)
    input  wire        tck,
    input  wire        tdi,
    output wire        tdo,
    output wire        tdo_next,
    input  wire        capture,
    input  wire        shift_en,
    input  wire        update,
    input  wire        sel,

    // Register bus
    // Same net as tck. Clock the logic behind this interface from tck itself:
    // using this output can put a second clock buffer in series (issue 108).
    output wire        reg_clk,
    output wire        reg_rst,
    output reg         reg_wr_en,
    output reg         reg_rd_en,
    output reg  [15:0] reg_addr,
    output reg  [31:0] reg_wdata,
    input  wire [31:0] reg_rdata
);

    reg [48:0] sr;

    assign tdo     = sr[0];
    assign tdo_next = arst              ? 1'b0 :
                      sel && capture    ? reg_rdata[0] :
                      sel && shift_en   ? sr[1] :
                                          sr[0];

`ifndef SYNTHESIS
    // tdo_next has to be the tdo of the next tck edge.
    reg tdo_next_q, tdo_next_seen;
    initial begin
        tdo_next_q = 1'b0;
        tdo_next_seen = 1'b0;
    end
    always @(posedge tck or posedge arst) begin
        if (arst) begin
            tdo_next_seen <= 1'b0;
        end else begin
            tdo_next_q <= tdo_next;
            tdo_next_seen <= 1'b1;
        end
    end
    always @(negedge tck) begin
        if (!arst && tdo_next_seen && tdo !== tdo_next_q)
            $fatal(1, "jtag_reg_iface: tdo_next was %b, tdo became %b", tdo_next_q, tdo);
    end
`endif
    assign reg_clk = tck;
    assign reg_rst = arst;

    always @(posedge tck or posedge arst) begin
        if (arst) begin
            sr <= 49'h0;
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;
            reg_addr <= 16'h0;
            reg_wdata <= 32'h0;
        end else begin
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;

            if (sel) begin
                if (capture) begin
                    sr[31:0] <= reg_rdata;
                end else if (shift_en) begin
                    sr <= {tdi, sr[48:1]};
                end else if (update) begin
                    if (sr[48]) begin
                        reg_addr <= sr[47:32];
                        reg_wdata <= sr[31:0];
                        reg_wr_en <= 1'b1;
                    end else begin
                        reg_addr <= sr[47:32];
                        reg_rd_en <= 1'b1;
                    end
                end
            end
        end
    end

endmodule
