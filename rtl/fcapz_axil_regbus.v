// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// AXI4-Lite slave -> fpgacapZero register-bus ("jtag_*" seam) bridge.
//
// Replaces the BSCAN/JTAG front end (jtag_reg_iface / jtag_pipe_iface) with an
// AXI4-Lite slave so the same fcapz_ela / fcapz_eio cores can be attached behind
// an AXI interconnect at their own base address. The register map is unchanged:
// the AXI byte address maps 1:1 to the core register offset
// (s_axi_*addr[ADDR_W-1:0] -> reg_addr).
//
// Seam contract (see docs/specs/axi_slave_attach.md):
//   * writes: reg_wr_en pulses one axi_clk cycle with reg_addr/reg_wdata stable.
//   * reads : reg_rd_en pulses one cycle; this bridge captures reg_rdata two
//     cycles later. Control registers present reg_rdata one cycle after reg_rd_en
//     and hold it; the USER1 sample data window (addr >= ADDR_DATA_BASE) runs a
//     BRAM->datawin_reply_q pipeline that presents reg_rdata two cycles after
//     reg_rd_en. Capturing at the later, common instant serves both correctly,
//     so single-word sample readback works over this same AXI-Lite aperture.
//   * A single seam is shared: read and write are serialized here. A cooperating
//     single-threaded host (one reg access at a time) never overlaps them; if a
//     master does present both, writes are serviced first, then the read.
//
// wstrb: the core register file is word-only (no byte enables on the seam), so
// partial-strobe writes are applied as full 32-bit words. Hosts must issue full
// word writes to control registers (open question #7 resolved: permissive).
//
// Efficient *bulk* sample readback (the burst engine / AXI-Full/Stream aperture)
// remains P1; this bridge covers register-at-a-time data-window reads only.

module fcapz_axil_regbus #(
    parameter ADDR_W = 16   // core register-offset width (byte address, 1:1)
) (
    input  wire              axi_clk,
    input  wire              axi_rst,      // active-high, synchronous release upstream

    // ---- AXI4-Lite slave ----
    input  wire [ADDR_W-1:0] s_axi_awaddr,
    input  wire              s_axi_awvalid,
    output reg               s_axi_awready,
    input  wire [31:0]       s_axi_wdata,
    input  wire [3:0]        s_axi_wstrb,   // accepted, not honored (word-only regs)
    input  wire              s_axi_wvalid,
    output reg               s_axi_wready,
    output reg  [1:0]        s_axi_bresp,
    output reg               s_axi_bvalid,
    input  wire              s_axi_bready,
    input  wire [ADDR_W-1:0] s_axi_araddr,
    input  wire              s_axi_arvalid,
    output reg               s_axi_arready,
    output reg  [31:0]       s_axi_rdata,
    output reg  [1:0]        s_axi_rresp,
    output reg               s_axi_rvalid,
    input  wire              s_axi_rready,

    // ---- Register-bus seam (drives fcapz_ela / fcapz_eio jtag_* ports) ----
    output reg               reg_wr_en,
    output reg               reg_rd_en,
    output reg  [15:0]       reg_addr,
    output reg  [31:0]       reg_wdata,
    input  wire [31:0]       reg_rdata
);

    localparam RESP_OKAY = 2'b00;

    localparam [2:0] S_IDLE  = 3'd0,
                     S_WR    = 3'd1,   // reg_wr_en pulse cycle
                     S_WRESP = 3'd2,   // hold BVALID until BREADY
                     S_RD    = 3'd3,   // reg_rd_en pulse cycle
                     S_RWAIT = 3'd4,   // datawin pipeline cycle (reg_rdata N+2)
                     S_RCAP  = 3'd5,   // reg_rdata valid; capture it
                     S_RRESP = 3'd6;   // hold RVALID until RREADY

    reg [2:0]  state;
    reg        aw_seen, w_seen, ar_seen;
    reg [15:0] awaddr_l, araddr_l;
    reg [31:0] wdata_l;

    always @(posedge axi_clk or posedge axi_rst) begin
        if (axi_rst) begin
            state         <= S_IDLE;
            s_axi_awready <= 1'b1;
            s_axi_wready  <= 1'b1;
            s_axi_arready <= 1'b1;
            s_axi_bvalid  <= 1'b0;
            s_axi_bresp   <= RESP_OKAY;
            s_axi_rvalid  <= 1'b0;
            s_axi_rresp   <= RESP_OKAY;
            s_axi_rdata   <= 32'h0;
            reg_wr_en     <= 1'b0;
            reg_rd_en     <= 1'b0;
            reg_addr      <= 16'h0;
            reg_wdata     <= 32'h0;
            aw_seen       <= 1'b0;
            w_seen        <= 1'b0;
            ar_seen       <= 1'b0;
            awaddr_l      <= 16'h0;
            araddr_l      <= 16'h0;
            wdata_l       <= 32'h0;
        end else begin
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;
            case (state)
                S_IDLE: begin
                    // Accept each channel independently; latch as it handshakes.
                    if (s_axi_awready && s_axi_awvalid) begin
                        awaddr_l      <= s_axi_awaddr[15:0];
                        s_axi_awready <= 1'b0;
                        aw_seen       <= 1'b1;
                    end
                    if (s_axi_wready && s_axi_wvalid) begin
                        wdata_l      <= s_axi_wdata;
                        s_axi_wready <= 1'b0;
                        w_seen       <= 1'b1;
                    end
                    if (s_axi_arready && s_axi_arvalid) begin
                        araddr_l      <= s_axi_araddr[15:0];
                        s_axi_arready <= 1'b0;
                        ar_seen       <= 1'b1;
                    end
                    // Dispatch from registered flags (addr/data already stable).
                    // Writes take priority over a concurrent read.
                    if (aw_seen && w_seen) begin
                        reg_addr      <= awaddr_l;
                        reg_wdata     <= wdata_l;
                        reg_wr_en     <= 1'b1;
                        s_axi_arready <= 1'b0;   // no new reads mid-write
                        state         <= S_WR;
                    end else if (ar_seen) begin
                        reg_addr      <= araddr_l;
                        reg_rd_en     <= 1'b1;
                        s_axi_awready <= 1'b0;   // no new writes mid-read
                        s_axi_wready  <= 1'b0;
                        state         <= S_RD;
                    end
                end

                S_WR: begin
                    // reg_wr_en was high this cycle; write committed on this edge.
                    s_axi_bvalid <= 1'b1;
                    s_axi_bresp  <= RESP_OKAY;
                    state        <= S_WRESP;
                end

                S_WRESP: begin
                    if (s_axi_bready) begin
                        s_axi_bvalid  <= 1'b0;
                        aw_seen       <= 1'b0;
                        w_seen        <= 1'b0;
                        s_axi_awready <= 1'b1;
                        s_axi_wready  <= 1'b1;
                        s_axi_arready <= ~ar_seen;
                        state         <= S_IDLE;
                    end
                end

                S_RD: begin
                    // reg_rd_en was high last edge; control reg_rdata is valid the
                    // next cycle, the data window one cycle after that. Wait for the
                    // later instant so both control and sample reads land correctly.
                    state <= S_RWAIT;
                end

                S_RWAIT: begin
                    state <= S_RCAP;
                end

                S_RCAP: begin
                    s_axi_rdata  <= reg_rdata;   // valid two cycles after reg_rd_en
                    s_axi_rresp  <= RESP_OKAY;
                    s_axi_rvalid <= 1'b1;
                    state        <= S_RRESP;
                end

                S_RRESP: begin
                    if (s_axi_rready) begin
                        s_axi_rvalid  <= 1'b0;
                        ar_seen       <= 1'b0;
                        s_axi_awready <= ~aw_seen;
                        s_axi_wready  <= ~w_seen;
                        s_axi_arready <= 1'b1;
                        state         <= S_IDLE;
                    end
                end

                default: state <= S_IDLE;
            endcase
        end
    end

endmodule
