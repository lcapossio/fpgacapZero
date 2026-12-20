// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
// Copyright (c) 2026 Craig Haywood - BrisbaneSilicon - <support@brisbanesilicon.com.au>

`timescale 1ns/1ps

// JTAG to parallel register bus bridge (gowin).
//
// TAP signals (tck, tdi, tdo, capture, shift_in_en,
// shift_out_en, update, sel) are provided by an external
// GoWIN TAP - 'jtag_tap_gowin.v'.
//
// 49-bit DR protocol (LSB-first on the wire):
//   bits[31:0]  = wdata / rdata
//   bits[47:32] = addr[15:0]
//   bits[48]    = rnw (1 = write, 0 = read)

module jtag_reg_iface_gowin (
    input  wire        arst,

    // TAP signals (from vendor-specific wrapper)
    input  wire        tck,
    input  wire        tdi,
    output wire        tdo,
    input  wire        capture,
    input  wire        shift_in_en,
    input  wire        shift_out_en,
    input  wire        update,
    input  wire        sel,

    // Register bus
    // Same net as the tck input, which the Gowin wrappers drive with the system
    // clock, not raw TCK. Clock the logic behind this interface from that net:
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
    reg [31:0] sr_out;

    assign tdo     = sr_out[0];
    assign reg_clk = tck;
    assign reg_rst = arst;

    always @(posedge tck) begin
        if (arst == 1'b1) begin
            sr <= 49'h0;
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;
            reg_addr <= 16'h0;
            reg_wdata <= 32'h0;
        end else begin
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;

            if (sel) begin
                if (shift_in_en) begin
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

                if (capture) begin
                    sr_out[31:0] <= reg_rdata;
                end else if (shift_out_en) begin
                    sr_out <= {reg_rdata[31], sr_out[31:1]};
                        // NOTE: <TODO>
                end
            end
        end
    end

endmodule
