// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Asynchronous FIFO with parameterized vendor implementation.
//
// ASYNC_FIFO_IMPL=0: portable behavioral gray-coded pointer FIFO.
// ASYNC_FIFO_IMPL=1: AMD/Xilinx xpm_fifo_async.
//
// USE_BEHAV_ASYNC_FIFO is kept for compatibility with older wrappers:
//   1 -> ASYNC_FIFO_IMPL=0
//   0 -> ASYNC_FIFO_IMPL=1
//
// Read mode is first-word fall-through (FWFT): rd_data is valid
// whenever rd_empty=0, without asserting rd_en first.  Asserting
// rd_en pops the current head and advances to the next entry.
//
// Reset: wr_rst and rd_rst are active-high, asserted asynchronously;
// each should be released synchronously to its own clock.  Either one
// flushes the whole FIFO, and the side that is busy with it reads full /
// empty, with wr_rst_busy / rd_rst_busy high.  The behavioral version
// flushes by draining (see gen_behavioral): words written after the
// reset are kept.  The XPM version has a single reset: either input
// resets the whole FIFO, synchronized to wr_clk inside (rd_rst_busy from
// rd_rst on, even if wr_clk is stopped).
//
// Parameters:
//   DATA_W  - data width in bits (default 32)
//   DEPTH   - FIFO depth in entries, must be power of 2 (default 16)
//   USE_BEHAV_ASYNC_FIFO - legacy selector, 1=behavioral, 0=XPM
//   ASYNC_FIFO_IMPL      - 0=behavioral, 1=AMD/Xilinx XPM
//   XPM_FIFO_MEMORY_TYPE - XPM storage selector ("auto", "block", "distributed")

module fcapz_async_fifo #(
    parameter DATA_W  = 32,
    parameter DEPTH   = 16,
    parameter USE_BEHAV_ASYNC_FIFO = 1,
    parameter ASYNC_FIFO_IMPL = (USE_BEHAV_ASYNC_FIFO ? 0 : 1),
    parameter XPM_FIFO_MEMORY_TYPE = "auto"
) (
    // Write side (wr_clk domain)
    input  wire                      wr_clk,
    input  wire                      wr_rst,    // active-high async reset
    input  wire                      wr_en,
    input  wire [DATA_W-1:0]         wr_data,
    output wire                      wr_full,
    output wire                      wr_rst_busy,

    // Read side (rd_clk domain)
    input  wire                      rd_clk,
    input  wire                      rd_rst,    // active-high async reset (rd_clk domain)
    input  wire                      rd_en,
    output wire [DATA_W-1:0]         rd_data,
    output wire                      rd_empty,
    output wire                      rd_rst_busy,

    // Approximate count in rd_clk domain
    output wire [$clog2(DEPTH):0]    rd_count,

    // Approximate count in wr_clk domain
    output wire [$clog2(DEPTH):0]    wr_count
);

    localparam AW = $clog2(DEPTH);

    // ---- Parameter assertions -------------------------------------------------
    // Synthesis-safe: undefined module reference forces an elaboration error.
    generate
        if (DEPTH & (DEPTH - 1))
            DEPTH_must_be_power_of_2 _depth_check_FAILED();
    endgenerate

    // Simulation-friendly versions of the same checks.
    initial begin
        if (DEPTH & (DEPTH - 1))
            $error("fcapz_async_fifo: DEPTH must be a power of 2 (got %0d)", DEPTH);
        if (DATA_W < 1)
            $error("fcapz_async_fifo: DATA_W must be >= 1");
    end

generate
if (ASYNC_FIFO_IMPL == 1) begin : gen_xpm
    // =================================================================
    //  Vendor primitive (Xilinx XPM) implementation
    // =================================================================

    if (DEPTH < 16)
        XPM_FIFO_DEPTH_must_be_at_least_16 _xpm_depth_check_FAILED();
    initial begin
        if (DEPTH < 16)
            $error("fcapz_async_fifo: XPM FIFO depth must be >= 16 (got %0d)", DEPTH);
    end

    wire [AW:0] xpm_rd_count;
    wire [AW:0] xpm_wr_count;
    wire        xpm_wr_rst_busy;
    wire        xpm_rd_rst_busy;
    wire        xpm_full;
    wire        xpm_empty;

    // XPM has one rst, which must be synchronous to wr_clk, while wr_rst and
    // rd_rst come from different domains. Either one (a pulse of the other
    // clock included) sets xpm_req_cap at once; a plain synchronizer turns
    // that into xpm_req, and xpm_rst is a two-cycle wr_clk pulse started from
    // it. XPM ignores a reset that starts while it is still busy with the
    // previous one, so the request waits (and stays captured) until XPM's
    // busy falls. Everything writers see is registered on wr_clk.
    reg xpm_req_cap;
    (* ASYNC_REG = "TRUE" *) reg [1:0] xpm_req_sync;
    reg xpm_rst;
    reg xpm_rst_d;
    // High from the reset request until XPM's reset sequence is over; XPM
    // keeps its wr_rst_busy up until its read side is out of reset too.
    reg xpm_rst_pend;
    initial begin
        xpm_req_cap = 1'b1;
        xpm_req_sync = 2'b11;
        xpm_rst = 1'b1;
        xpm_rst_d = 1'b0;
        xpm_rst_pend = 1'b1;
    end
    wire xpm_arst = wr_rst | rd_rst;
    wire xpm_req = xpm_req_sync[1];
    wire xpm_rst_start = xpm_req && !xpm_rst && !xpm_rst_d && !xpm_wr_rst_busy;
    always @(posedge wr_clk or posedge xpm_arst) begin
        if (xpm_arst) begin
            xpm_req_cap  <= 1'b1;
            xpm_rst_pend <= 1'b1;
        end else begin
            if (xpm_rst)
                xpm_req_cap <= 1'b0;
            xpm_rst_pend <= xpm_req_cap | xpm_req | xpm_rst | xpm_wr_rst_busy;
        end
    end
    always @(posedge wr_clk) begin
        xpm_req_sync <= {xpm_req_sync[0], xpm_req_cap};
        xpm_rst_d    <= xpm_rst;
        if (xpm_rst_start)
            xpm_rst <= 1'b1;
        else if (xpm_rst_d)
            xpm_rst <= 1'b0;
    end

    // wr_clk can stop (TCK between scans) before XPM has seen the reset, so
    // the read side keeps its own view: rd_rst stops reads at once, and they
    // resume only once xpm_rst_pend has fallen, seen through rd_clk.
    (* ASYNC_REG = "TRUE" *) reg [1:0] rd_rst_pend_sync;
    initial rd_rst_pend_sync = 2'b11;
    always @(posedge rd_clk or posedge rd_rst) begin
        if (rd_rst)
            rd_rst_pend_sync <= 2'b11;
        else
            rd_rst_pend_sync <= {rd_rst_pend_sync[0], xpm_rst_pend};
    end

    // Writes stop once the request is through the synchronizer and stay
    // stopped until XPM is out of reset. Each side reads full / empty while
    // busy, so callers that check only wr_full / rd_empty neither lose writes
    // nor read stale words.
    assign wr_rst_busy = xpm_req | xpm_rst | xpm_rst_d | xpm_wr_rst_busy;
    assign rd_rst_busy = rd_rst_pend_sync[1] | xpm_rd_rst_busy;
    assign wr_full     = xpm_full | wr_rst_busy;
    assign rd_empty    = xpm_empty | rd_rst_busy;

    xpm_fifo_async #(
        .CDC_SYNC_STAGES     (2),
        .FIFO_MEMORY_TYPE    (XPM_FIFO_MEMORY_TYPE),
        .FIFO_READ_LATENCY   (0),
        .FIFO_WRITE_DEPTH    (DEPTH),
        .READ_DATA_WIDTH     (DATA_W),
        .READ_MODE           ("fwft"),
        .WRITE_DATA_WIDTH    (DATA_W),
        .FULL_RESET_VALUE    (0),
        .RD_DATA_COUNT_WIDTH (AW + 1),
        .WR_DATA_COUNT_WIDTH (AW + 1),
        .USE_ADV_FEATURES    ("0404")   // enable rd_data_count + wr_data_count
    ) u_xpm_fifo (
        .wr_clk         (wr_clk),
        .rst            (xpm_rst),
        .wr_en          (wr_en && !wr_rst_busy),
        .din            (wr_data),
        .full           (xpm_full),

        .rd_clk         (rd_clk),
        .rd_en          (rd_en && !rd_rst_busy),
        .dout           (rd_data),
        .empty          (xpm_empty),
        .rd_data_count  (xpm_rd_count),

        .wr_data_count  (xpm_wr_count),
        .wr_rst_busy    (xpm_wr_rst_busy),
        .rd_rst_busy    (xpm_rd_rst_busy),
        .almost_full    (),
        .almost_empty   (),
        .data_valid     (),
        .overflow       (),
        .underflow      (),
        .prog_full      (),
        .prog_empty     (),

        // Unused inputs
        .sleep          (1'b0),
        .injectsbiterr  (1'b0),
        .injectdbiterr  (1'b0),
        .sbiterr        (),
        .dbiterr        ()
    );

    assign rd_count = xpm_rd_count;
    assign wr_count = xpm_wr_count;

end else begin : gen_behavioral
    // =================================================================
    //  Behavioral gray-coded pointer implementation
    // =================================================================
    //
    // Storage is read synchronously, one entry ahead of the reader, into
    // rd_q: head_valid says rd_q holds the head.  The RAM reads only an
    // entry the reader already sees written (its address straight from
    // fetch_bin, with a read enable), so it is never read at an address the
    // writer may be writing, and every vendor can map it to block or LUT
    // RAM.  The writer sees the consumed pointer (rptr_gray), never the
    // fetch pointer, so the entry held in rd_q stays counted until popped.
    //
    // No gray pointer is ever reset or made to jump: each moves by one
    // entry, so the other domain always syncs a valid gray value (the
    // binary pointers reload from the gray ones on reset).  A reset
    // flushes the FIFO by draining it:
    //   rd_rst:  the reader takes the write pointer as of its first clock
    //            edge after release as drain_to and pops every entry
    //            before it, one a cycle (up to DEPTH), with rd_empty held.
    //            The cutoff is the write pointer synchronized at that
    //            edge: words written during the reset, or between the
    //            release and that edge, are dropped; later ones stay.
    //   wr_rst:  if the FIFO is not already empty as the writer sees it,
    //            the writer stops (full) and asks the reader to do the same
    //            drain; it writes again once the reader has taken drain_to,
    //            so no word written after the reset is dropped, and gains
    //            room as the reader drains.  This one needs rd_clk; an
    //            empty FIFO needs neither clock, unless an earlier flush is
    //            still waiting for the reader's ack.
    // wr_rst_busy / rd_rst_busy are high while that is going on.  Each
    // side acts on its reset from the third edge of its clock after
    // release, so a pulse of any length, or a clock stopped through the
    // reset, is handled.  From any register state, wr_rst and rd_rst
    // (together or one after the other) bring the FIFO back to empty once
    // both clocks run, provided nothing is written until wr_rst_busy has
    // fallen after wr_rst: a flow that drops initial values (Libero) needs
    // both after power-up.

    // ---- Gray code helpers -----------------------------------------
    function [AW:0] bin2gray;
        input [AW:0] b;
        begin
            bin2gray = b ^ (b >> 1);
        end
    endfunction

    function [AW:0] gray2bin;
        input [AW:0] g;
        integer k;
        begin
            gray2bin[AW] = g[AW];
            for (k = AW - 1; k >= 0; k = k - 1)
                gray2bin[k] = gray2bin[k+1] ^ g[k];
        end
    endfunction

    // ---- Storage ---------------------------------------------------
    reg [DATA_W-1:0] mem [0:DEPTH-1];

    // ---- Write side (wr_clk) ---------------------------------------
    reg [AW:0] wptr_bin;        // binary write pointer
    reg [AW:0] wptr_gray;       // gray-coded write pointer (read by rd_clk)
    reg        wr_snap;         // wr_rst seen, flush not yet asked for
    reg [1:0]  wr_hold;         // wr_rst released less than 3 edges ago
    reg        flush_req;       // asks the reader to drain (level)

    // ---- Read side (rd_clk) ----------------------------------------
    reg [AW:0] fetch_bin;       // next entry to read out of the RAM
    reg [AW:0] rptr_gray;       // consumed pointer (read by wr_clk)
    reg        head_valid;      // rd_q holds the head
    reg [DATA_W-1:0] rd_q;
    reg        rd_snap;         // rd_rst seen, drain_to not yet taken
    reg [1:0]  rd_hold;         // rd_rst released less than 3 edges ago
    reg        rd_drain;        // popping up to drain_to
    reg [AW:0] drain_to;        // gray
    reg        flush_ack;

    // ---- Synchronizers ---------------------------------------------
    // No reset, so Efinity ignores ASYNC_REG: without syn_srlstyle it packs
    // each pair into a Titanium SRL8 shift register, and without
    // syn_preserve its retiming moves the second stage into the logic after
    // it.
    (* ASYNC_REG = "TRUE", syn_srlstyle = "registers", syn_preserve = "true" *)
    reg [AW:0] rptr_sync1_w, rptr_sync2_w;
    (* ASYNC_REG = "TRUE", syn_srlstyle = "registers", syn_preserve = "true" *)
    reg        fack_sync1_w, fack_sync2_w;
    (* ASYNC_REG = "TRUE", syn_srlstyle = "registers", syn_preserve = "true" *)
    reg [AW:0] wptr_sync1_r, wptr_sync2_r;
    (* ASYNC_REG = "TRUE", syn_srlstyle = "registers", syn_preserve = "true" *)
    reg        freq_sync1_r, freq_sync2_r;

    always @(posedge wr_clk) begin
        rptr_sync1_w <= rptr_gray;
        rptr_sync2_w <= rptr_sync1_w;
        fack_sync1_w <= flush_ack;
        fack_sync2_w <= fack_sync1_w;
    end

    always @(posedge rd_clk) begin
        wptr_sync1_r <= wptr_gray;
        wptr_sync2_r <= wptr_sync1_r;
        freq_sync1_r <= flush_req;
        freq_sync2_r <= freq_sync1_r;
    end

    // ---- Write side ------------------------------------------------
    // Full: DEPTH or more entries between the pointers.  A FIFO in use
    // never holds more than DEPTH, but pointers that power up further
    // apart (a flow that drops initial values) must read full too, or the
    // writer passes the target the reader is draining to and the reader
    // never leaves the drain.
    localparam [AW:0] FULL_COUNT = DEPTH;
    wire [AW:0] rptr_bin_wr = gray2bin(rptr_sync2_w);
    wire [AW:0] wr_used     = wptr_bin - rptr_bin_wr;
    wire wr_full_ptr   = wr_used[AW];
    wire wr_seen_empty = (wptr_gray == rptr_sync2_w);
    // The writer is busy from wr_rst until the reader has taken drain_to
    // (or, on an empty FIFO, for the one cycle it takes to see that).
    // wr_snap acts no earlier than the third wr_clk edge after wr_rst, so
    // the synchronizers have been clocked twice since (a short pulse, or
    // wr_clk stopped during the reset), and the release is synchronized.
    // An empty FIFO need not wait for the last flush's ack to fall, which
    // takes rd_clk edges; a flush (below) still does.
    wire wr_snap_go = wr_snap && !wr_hold[1] && !flush_req
                      && (!fack_sync2_w || wr_seen_empty);
    wire wr_busy    = wr_snap || (flush_req && !fack_sync2_w);
    wire wr_push    = wr_en && !wr_full_ptr && !wr_busy;

    assign wr_full     = wr_full_ptr || wr_busy;
    assign wr_rst_busy = wr_busy;

    always @(posedge wr_clk or posedge wr_rst) begin
        if (wr_rst) begin
            wr_hold <= 2'b11;
            wr_snap <= 1'b1;
        end else begin
            wr_hold <= {wr_hold[0], 1'b0};
            if (wr_snap_go)
                wr_snap <= 1'b0;
        end
    end

    always @(posedge wr_clk) begin
        if (wr_snap_go && !wr_seen_empty)
            flush_req <= 1'b1;
        else if (flush_req && fack_sync2_w)
            flush_req <= 1'b0;
    end

    // The memory is written in a block of its own with no reset, so that
    // synthesis can map it to RAM.
    always @(posedge wr_clk) begin
        if (wr_push)
            mem[wptr_bin[AW-1:0]] <= wr_data;
    end

    // While wr_snap is set the binary pointer reloads from the gray one,
    // so a reset brings them back in step from any power-up value (a flow
    // that drops initial values) or after a reset asserted mid-write.
    always @(posedge wr_clk) begin
        if (wr_snap) begin
            wptr_bin  <= gray2bin(wptr_gray);
        end else if (wr_push) begin
            wptr_bin  <= wptr_bin + 1'b1;
            wptr_gray <= bin2gray(wptr_bin + 1'b1);
        end
    end

    // ---- Read side -------------------------------------------------
    wire rd_busy   = rd_snap || rd_drain;
    wire available = (bin2gray(fetch_bin) != wptr_sync2_r);
    wire at_target = (rptr_gray == drain_to);
    wire rd_pop    = !rd_snap && head_valid
                     && (rd_busy ? (rd_drain && !at_target) : rd_en);
    wire rd_issue  = !rd_snap && (!head_valid || rd_pop) && available;
    wire rd_take   = rd_snap || (freq_sync2_r && !flush_ack);

    always @(posedge rd_clk) begin
        if (rd_issue)
            rd_q <= mem[fetch_bin[AW-1:0]];
    end

    // On rd_snap the reader drops its head and refetches from the
    // consumed pointer, so a reset brings fetch_bin and head_valid back in
    // step with rptr_gray from any power-up value.
    always @(posedge rd_clk) begin
        if (rd_snap) begin
            fetch_bin  <= gray2bin(rptr_gray);
            head_valid <= 1'b0;
        end else begin
            if (rd_issue)
                fetch_bin <= fetch_bin + 1'b1;
            if (rd_pop)
                rptr_gray <= bin2gray(fetch_bin);
            if (!head_valid || rd_pop)
                head_valid <= available;
        end
    end

    // rd_snap stays set for the first three rd_clk edges after rd_rst, so
    // the last drain_to it takes comes through synchronizers clocked twice
    // since (a short pulse, or rd_clk stopped during the reset), and the
    // release is synchronized.
    always @(posedge rd_clk or posedge rd_rst) begin
        if (rd_rst) begin
            rd_hold <= 2'b11;
            rd_snap <= 1'b1;
        end else begin
            rd_hold <= {rd_hold[0], 1'b0};
            if (!rd_hold[1])
                rd_snap <= 1'b0;
        end
    end

    always @(posedge rd_clk) begin
        if (rd_take) begin
            drain_to <= wptr_sync2_r;
            rd_drain <= 1'b1;
        end else if (at_target) begin
            rd_drain <= 1'b0;
        end
        if (freq_sync2_r && !flush_ack)
            flush_ack <= 1'b1;
        else if (!freq_sync2_r && flush_ack)
            flush_ack <= 1'b0;
    end

    assign rd_data     = rd_q;
    assign rd_empty    = !head_valid || rd_busy;
    assign rd_rst_busy = rd_busy;

    // ---- Approximate count (rd_clk domain) -------------------------
    // Entries the reader can pop now: the head and those written behind it.
    wire [AW:0] wptr_bin_rd = gray2bin(wptr_sync2_r);
    assign rd_count = rd_empty ? {(AW+1){1'b0}}
                               : wptr_bin_rd - fetch_bin + 1'b1;

    // ---- Approximate count (wr_clk domain) -------------------------
    // Never less than the true count: the rd_q entry and any being
    // drained still count until popped.  DEPTH whenever wr_full is set (a
    // reset in progress, or pointers recovering from power-up), so free
    // space from it (DEPTH - wr_count) is never more than will be taken.
    assign wr_count = wr_full ? FULL_COUNT : wr_used;

    // ---- Initial values --------------------------------------------
    // All zero is an empty FIFO with nothing in flight, so a device that
    // powers every register up at zero needs no reset.  The two snap flags
    // and their hold bits start at 1, their async-set value, because many
    // FPGA flip-flops cannot power up at a value other than their async
    // one.  That start
    // is a reset of an empty FIFO: busy for a cycle or two, no clock of
    // the other side needed.
    initial begin
        wptr_bin     = {(AW+1){1'b0}};
        wptr_gray    = {(AW+1){1'b0}};
        wr_snap      = 1'b1;
        wr_hold      = 2'b11;
        flush_req    = 1'b0;
        fetch_bin    = {(AW+1){1'b0}};
        rptr_gray    = {(AW+1){1'b0}};
        head_valid   = 1'b0;
        rd_snap      = 1'b1;
        rd_hold      = 2'b11;
        rd_drain     = 1'b0;
        drain_to     = {(AW+1){1'b0}};
        flush_ack    = 1'b0;
        rptr_sync1_w = {(AW+1){1'b0}};
        rptr_sync2_w = {(AW+1){1'b0}};
        fack_sync1_w = 1'b0;
        fack_sync2_w = 1'b0;
        wptr_sync1_r = {(AW+1){1'b0}};
        wptr_sync2_r = {(AW+1){1'b0}};
        freq_sync1_r = 1'b0;
        freq_sync2_r = 1'b0;
    end

end
endgenerate

endmodule
