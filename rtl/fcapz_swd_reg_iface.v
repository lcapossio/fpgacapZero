// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Two-wire SWD to register bus bridge (vendor-agnostic).
//
// An Arm ADIv5 SW-DP (DPv1, minimal) with one word-only MEM-AP at APSEL 0.
// The MEM-AP's address space is the fpgacapZero register bus: a word access
// at address 0x0000_A is a register access at A, so a probe that can
// drive a MEM-AP can read and write the cores behind the bus.
//
// Everything runs on the rising edge of swclk, which may stop at any time.
// SWDIO is sampled and changed on that edge: the host samples a target bit
// just before the rising edge after the one that launched it.
// The top level drives the pad from swdio_o / swdio_oe and provides the
// pull-up that SWD needs on SWDIO.
//
// Transfers (edges counted from the request's start bit):
//   1-8    request           9      turnaround, ACK[0] launched
//   10-12  ACK               12-45  read data and parity, then release
//   13     write turnaround  14-46  write data and parity
// The next start bit can come at edge 47, or at 14 after a FAULT with
// ORUNDETECT clear.
//
// Register bus timing:
//   read:  reg_rd_en is sampled at edge 13 and reg_rdata must be valid at
//          edge 44, 31 clocks later.  AP reads are posted, so the host
//          collects the word with its next AP read or with RDBUFF.
//   write: reg_wr_en is sampled at the first edge after the parity bit.  The
//          host must therefore follow its last write with another transfer or
//          with idle clocks (ADIv5 asks for eight).
//   reg_addr holds between accesses.  reg_wdata is valid with reg_wr_en only.
//
// Errors:
//   - A malformed request, or anything but a DPIDR read after a line reset,
//     gets no reply; the port then ignores the line until the next line
//     reset (50 or more clocks with SWDIO high).
//   - A write with bad parity is dropped and sets WDATAERR.
//   - An access above 0xFFFF does not reach the bus and sets STICKYERR.
//   - While a sticky flag is set, every access gets FAULT except DPIDR and
//     CTRL/STAT reads and ABORT writes.  WAIT is never used.
//
// RESEND repeats the last word only right after an AP or RDBUFF read.
//
// Not supported: multi-drop (DPv2 TARGETSEL), dormant state, byte, halfword
// and packed transfers, pushed operations, turnaround other than one clock.
// Both power-up requests are acknowledged at once and gate nothing.
//
// Parameters
//   DPIDR  - DP identification.  The default has designer code 0, which
//            JEP106 assigns to nobody: put your own code here if you have one.
//   AP_IDR - AP identification: class MEM-AP, type APB, no designer.
//
// arst is a power-on reset for flows that drop register initial values; tie
// it to 0 elsewhere.  The target needs a reset of its own.

module fcapz_swd_reg_iface #(
    parameter [31:0] DPIDR  = 32'h0FC1_1001,
    parameter [31:0] AP_IDR = 32'h0001_0002
) (
    input  wire        arst,

    input  wire        swclk,
    input  wire        swdio_i,
    output reg         swdio_o,
    output reg         swdio_oe,

    // Register bus, clocked by swclk.  There is no reg_clk output: clock the
    // target from the swclk net itself (issue 108).
    output reg         reg_wr_en,
    output reg         reg_rd_en,
    output reg  [15:0] reg_addr,
    output wire [31:0] reg_wdata,
    input  wire [31:0] reg_rdata
);

    localparam [2:0] S_LOCKED = 3'd0;  // ignore the line until a line reset
    localparam [2:0] S_RESET  = 3'd1;  // line reset seen, SWDIO still high
    localparam [2:0] S_IDLE   = 3'd2;  // waiting for a start bit
    localparam [2:0] S_REQ    = 3'd3;  // request bits after the start bit
    localparam [2:0] S_XFER   = 3'd4;  // turnaround, ACK and data phase

    // A line reset is at least 50 clocks high.  No legal transfer gets there:
    // the longest run is under 45.
    localparam [5:0] LINE_RESET_LAST = 6'd49;

    // Values of cnt in S_XFER; the edge number in the table above minus 9.
    localparam [5:0] X_ACK0    = 6'd0;
    localparam [5:0] X_ACK1    = 6'd1;
    localparam [5:0] X_ACK2    = 6'd2;
    localparam [5:0] X_DATA    = 6'd3;   // first read bit out, or release
    localparam [5:0] X_TRN     = 6'd4;   // write or FAULT turnaround
    localparam [5:0] X_WFIRST  = 6'd5;
    localparam [5:0] X_RLAST   = 6'd34;
    localparam [5:0] X_RPARITY = 6'd35;
    localparam [5:0] X_WLAST   = 6'd36;
    localparam [5:0] X_LAST    = 6'd37;  // write parity in, or turnaround

    reg [2:0]  state;
    reg [5:0]  cnt;
    reg [5:0]  ones;        // consecutive clocks with SWDIO high
    reg        need_dpidr;  // only a DPIDR read is accepted

    // Request: req_ap, req_rd and req_a hold once S_XFER is reached.
    reg [5:0]  req;         // {stop, parity, A3, A2, RnW, APnDP}
    wire       req_ap = req[0];
    wire       req_rd = req[1];
    wire [1:0] req_a  = req[3:2];
    wire       req_ok = !(^req[4:0]) && !req[5] && swdio_i;
    wire       req_is_dpidr = !req_ap && req_rd && req_a == 2'd0;

    reg        ack_ok;
    // Rotates during a read, so a RESEND right after one finds the word in it.
    reg [31:0] sr;
    reg        parity;
    reg [31:0] rdbuf;       // result of the last AP read

    // DP registers
    reg        orundetect, cdbgpwrup, csyspwrup;
    reg        wdataerr, stickyerr, stickyorun, readok;
    reg [7:0]  apsel;
    reg [3:0]  apbanksel, dpbanksel;

    // AP registers
    reg        addrinc;
    reg [31:2] tar;

    assign reg_wdata = sr;

    // ABORT (write), DPIDR and CTRL/STAT (read) work with a sticky flag set.
    wire sticky = wdataerr || stickyerr || stickyorun;
    wire always_ok = !req_ap && (req_a == 2'd0 || (req_rd && req_a == 2'd1));
    wire access_ok = !sticky || always_ok;

    wire [31:0] ctrl_stat = {csyspwrup, csyspwrup, cdbgpwrup, cdbgpwrup, 20'b0,
                             wdataerr, readok, stickyerr, 3'b0, stickyorun,
                             orundetect};

    // AP address decode: DRW is the word at TAR, BD0-3 are the four words of
    // the 16-byte block around it.
    wire ap_hit = req_ap && apsel == 8'd0;
    wire is_drw = ap_hit && apbanksel == 4'h0 && req_a == 2'd3;
    wire is_bd  = ap_hit && apbanksel == 4'h1;
    wire is_mem = is_drw || is_bd;
    wire mem_err = |tar[31:16];
    wire [15:0] mem_addr = {tar[15:4], is_bd ? req_a : tar[3:2], 2'b00};

    reg [31:0] ap_rdata;
    always @(*) begin
        ap_rdata = 32'h0;
        if (is_mem) begin
            if (!mem_err)
                ap_rdata = reg_rdata;
        end else if (ap_hit) begin
            case ({apbanksel, req_a})
                // CSW: device enabled, 32-bit transfers only
                {4'h0, 2'd0}: ap_rdata = {25'b0, 1'b1, 1'b0, addrinc, 1'b0, 3'b010};
                {4'h0, 2'd1}: ap_rdata = {tar, 2'b00};
                // BASE: no debug components
                {4'hF, 2'd2}: ap_rdata = 32'h0000_0002;
                {4'hF, 2'd3}: ap_rdata = AP_IDR;
                default:      ap_rdata = 32'h0;
            endcase
        end
    end

    reg [31:0] dp_rdata;
    always @(*) begin
        case (req_a)
            2'd0:    dp_rdata = DPIDR;
            2'd1:    dp_rdata = (dpbanksel == 4'h0) ? ctrl_stat :
                                (dpbanksel == 4'h1) ? 32'h0000_0040 :  // DLCR
                                                      32'h0;
            2'd2:    dp_rdata = sr;                                    // RESEND
            default: dp_rdata = rdbuf;                                 // RDBUFF
        endcase
    end

    initial begin
        state      = S_LOCKED;
        cnt        = 6'd0;
        ones       = 6'd0;
        need_dpidr = 1'b1;
        req        = 6'd0;
        ack_ok     = 1'b0;
        sr         = 32'h0;
        parity     = 1'b0;
        rdbuf      = 32'h0;
        orundetect = 1'b0;
        cdbgpwrup  = 1'b0;
        csyspwrup  = 1'b0;
        wdataerr   = 1'b0;
        stickyerr  = 1'b0;
        stickyorun = 1'b0;
        readok     = 1'b0;
        apsel      = 8'h0;
        apbanksel  = 4'h0;
        dpbanksel  = 4'h0;
        addrinc    = 1'b0;
        tar        = 30'h0;
        swdio_o    = 1'b0;
        swdio_oe   = 1'b0;
        reg_wr_en  = 1'b0;
        reg_rd_en  = 1'b0;
        reg_addr   = 16'h0;
    end

    always @(posedge swclk or posedge arst) begin
        if (arst) begin
            state      <= S_LOCKED;
            cnt        <= 6'd0;
            ones       <= 6'd0;
            need_dpidr <= 1'b1;
            req        <= 6'd0;
            ack_ok     <= 1'b0;
            sr         <= 32'h0;
            parity     <= 1'b0;
            rdbuf      <= 32'h0;
            orundetect <= 1'b0;
            cdbgpwrup  <= 1'b0;
            csyspwrup  <= 1'b0;
            wdataerr   <= 1'b0;
            stickyerr  <= 1'b0;
            stickyorun <= 1'b0;
            readok     <= 1'b0;
            apsel      <= 8'h0;
            apbanksel  <= 4'h0;
            dpbanksel  <= 4'h0;
            addrinc    <= 1'b0;
            tar        <= 30'h0;
            swdio_o    <= 1'b0;
            swdio_oe   <= 1'b0;
            reg_wr_en  <= 1'b0;
            reg_rd_en  <= 1'b0;
            reg_addr   <= 16'h0;
        end else begin
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;
            cnt       <= cnt + 6'd1;

            case (state)
                S_RESET:
                    if (!swdio_i)
                        state <= S_IDLE;

                S_IDLE: begin
                    cnt <= 6'd0;
                    if (swdio_i)
                        state <= S_REQ;
                end

                S_REQ:
                    if (cnt != 6'd6) begin
                        req <= {swdio_i, req[5:1]};
                    end else begin
                        cnt <= 6'd0;
                        if (req_ok && (!need_dpidr || req_is_dpidr)) begin
                            state      <= S_XFER;
                            need_dpidr <= 1'b0;
                        end else begin
                            state      <= S_LOCKED;
                        end
                    end

                S_XFER: begin
                    // ACK, LSB first: OK = 3'b001, FAULT = 3'b100.
                    if (cnt == X_ACK0) begin
                        ack_ok   <= access_ok;
                        parity   <= 1'b0;
                        swdio_oe <= 1'b1;
                        swdio_o  <= access_ok;
                        if (!access_ok && orundetect)
                            stickyorun <= 1'b1;
                        if (req_rd && (req_ap || req_a == 2'd3))
                            readok <= access_ok;
                        if (access_ok && req_rd)
                            sr <= req_ap ? rdbuf : dp_rdata;
                    end
                    if (cnt == X_ACK1)
                        swdio_o <= 1'b0;
                    if (cnt == X_ACK2)
                        swdio_o <= !ack_ok;

                    // Read data.  After a FAULT the line is left to the
                    // pull-up, also when ORUNDETECT asks for a data phase.
                    if (cnt == X_DATA && !(ack_ok && req_rd))
                        swdio_oe <= 1'b0;
                    if (ack_ok && req_rd) begin
                        if (cnt >= X_DATA && cnt <= X_RLAST) begin
                            swdio_o <= sr[0];
                            parity  <= parity ^ sr[0];
                            sr      <= {sr[0], sr[31:1]};
                        end
                        if (cnt == X_RPARITY)
                            swdio_o <= parity;
                        if (cnt > X_RPARITY)
                            swdio_oe <= 1'b0;

                        // AP read: its result goes to rdbuf, for the next one.
                        if (cnt == X_DATA && is_mem) begin
                            reg_addr  <= mem_addr;
                            reg_rd_en <= !mem_err;
                            if (mem_err)
                                stickyerr <= 1'b1;
                        end
                        if (cnt == X_RPARITY && req_ap) begin
                            rdbuf <= ap_rdata;
                            if (is_drw && addrinc)
                                tar <= tar + 30'd1;
                        end
                    end

                    // Write data
                    if (ack_ok && !req_rd) begin
                        if (cnt >= X_WFIRST && cnt <= X_WLAST) begin
                            sr     <= {swdio_i, sr[31:1]};
                            parity <= parity ^ swdio_i;
                        end
                        if (cnt == X_LAST) begin
                            if (parity != swdio_i) begin
                                wdataerr <= 1'b1;
                            end else if (!req_ap) begin
                                case (req_a)
                                    2'd0: begin  // ABORT
                                        if (sr[2]) stickyerr  <= 1'b0;
                                        if (sr[3]) wdataerr   <= 1'b0;
                                        if (sr[4]) stickyorun <= 1'b0;
                                    end
                                    2'd1:        // CTRL/STAT; DLCR is fixed
                                        if (dpbanksel == 4'h0) begin
                                            orundetect <= sr[0];
                                            cdbgpwrup  <= sr[28];
                                            csyspwrup  <= sr[30];
                                        end
                                    2'd2: begin  // SELECT
                                        apsel     <= sr[31:24];
                                        apbanksel <= sr[7:4];
                                        dpbanksel <= sr[3:0];
                                    end
                                    default: ;
                                endcase
                            end else if (is_mem) begin
                                reg_addr  <= mem_addr;
                                reg_wr_en <= !mem_err;
                                if (mem_err)
                                    stickyerr <= 1'b1;
                                if (is_drw && addrinc)
                                    tar <= tar + 30'd1;
                            end else if (ap_hit && apbanksel == 4'h0) begin
                                // Packed increment (2'b10) reads back as off.
                                if (req_a == 2'd0) addrinc <= sr[5:4] == 2'b01;
                                if (req_a == 2'd1) tar     <= sr[31:2];
                            end
                        end
                    end

                    // A FAULT has no data phase unless ORUNDETECT is set.
                    if (cnt == X_LAST ||
                        (cnt == X_TRN && !ack_ok && !orundetect))
                        state <= S_IDLE;
                end

                default: ;  // S_LOCKED
            endcase

            // A line reset is honoured in every state.  It restarts the
            // protocol and leaves the registers alone.
            if (!swdio_i) begin
                ones <= 6'd0;
            end else if (ones != LINE_RESET_LAST) begin
                ones <= ones + 6'd1;
            end else begin
                state      <= S_RESET;
                need_dpidr <= 1'b1;
                swdio_oe   <= 1'b0;
            end
        end
    end

endmodule
