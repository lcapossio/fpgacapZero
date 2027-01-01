// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// UDP register link: drives the fcapz register bus from UDP packets.
//
// Implements version 1 of docs/specs/udp_register_link.md: OPEN, CLOSE, READ,
// WRITE, READ_RANGE, (with PACKED_EN) READ_PACKED, which sends only the
// bytes of samples narrower than their words, (with BATCH_EN) BATCH, a list
// of reads and writes run as one request, and (with STREAM_EN and PACKED_EN)
// STREAM_READ, a packed read answered with as many reply packets as it
// needs.  Sessions, strict request ordering and a cache of the last WINDOW
// replies make each request run at most once; a host can keep up to WINDOW
// requests in flight, and retry any of them whose reply it lost.
//
// The adapter sits behind an IPv4/UDP receive parser and in front of a frame
// builder (fcapz_udp_tx_frame); it builds no Ethernet, IP or UDP headers.
//
// Receive: the UDP payload of each datagram, one byte per rx_valid, rx_last on
// its last byte.  rx_err and rx_bcast are read with rx_last; rx_src_*,
// rx_dst_port and rx_udp_length (the UDP header's length field) must be valid
// from the first payload byte to the last.  There is no back-pressure.
//
// Reply: tx_data/tx_valid/tx_ready/tx_last, an AXI-Stream of the reply's UDP
// payload.  tx_len, tx_sum (ones' complement sum of the payload, folded to 16
// bits, not complemented) and tx_dst_* are valid from the first byte to the
// last.
//
// Register bus: one access at a time.  A read raises reg_rd_en for one clock,
// holds reg_addr and samples reg_rdata RD_WAIT clocks after that clock (the
// timing of fcapz_axil_regbus: 2, or 3 for an ELA built with SEAM_RD_PIPE=1).
// A write raises reg_wr_en for one clock with reg_addr and reg_wdata.
//
// Three stages run at once:
//   - receive writes each datagram into a queue of WINDOW request slots
//     (16 words each, distributed RAM; with BATCH_EN 64 words each, block
//     RAM, for a batch's operation list), and commits it only if it passes
//     checks 1 to 5.  A datagram that starts while the queue is full is
//     dropped whole.
//   - the request engine takes one queued request at a time, checks it, runs
//     it (a READ_PACKED packs the bytes it keeps into whole words as it
//     reads) and writes the whole reply (header, payload, then its length,
//     checksum and destination) into the reply RAM.  A run request's reply
//     goes to reply slot seq mod WINDOW, where it stays as the cached reply;
//     error and OPEN replies go to a ring of eight small scratch areas.  It
//     then queues the reply for sending.  A replay runs nothing: it points
//     the cached slot at the retry's MAC and queues it.  A STREAM_READ
//     builds its packets in turn, the last in its reply slot and the others
//     in two stream buffers, so one is built while the one before it goes
//     out.
//   - transmit sends queued replies in order, each from its RAM image.
// Nothing reaches the register bus before a whole datagram has arrived and
// passed every check.  A request does not overwrite a reply slot while that
// slot waits to be sent or is being sent.
//
// Reply RAM: WINDOW slots of 512 words, then (with STREAM_EN) two stream
// buffers laid out like a slot.  Slot k holds its reply's words at 0..367
// and their length, checksum and destination at 376..379.  Slot 0's words
// 384..511 hold the scratch areas, 16 words each (12 reply words, then the
// same four words at 12..15).
//
// Verilog-2001, vendor-agnostic.  One clock; rst is synchronous to it.

module fcapz_udp_reg_iface #(
    parameter [15:0] LISTEN_PORT     = 16'hFCA0,
    parameter        RD_WAIT         = 2,
    parameter        MAX_RANGE_WORDS = 360,
    parameter [16:0] RANGE_LIMIT     = 17'h0F000,
    // Idle clocks after which another endpoint may OPEN.  5 s at 100 MHz.
    parameter [31:0] SESSION_TIMEOUT = 32'd500_000_000,
    // Requests a host may have in flight: 1, 2, 4 or 8.  Costs 2 KiB of reply
    // RAM and a 16-word request slot each; reported in the OPEN reply.
    parameter        WINDOW          = 4,
    // 1: run READ_PACKED (OPEN reply features bit 8).  0 refuses it.
    parameter        PACKED_EN       = 1,
    // 1: run BATCH (features bit 9).  Request slots grow to 64 words.
    parameter        BATCH_EN        = 1,
    // 1: run STREAM_READ (features bit 10); needs PACKED_EN.  Adds 1024
    // words of reply RAM for the two stream buffers.
    parameter        STREAM_EN       = 1
) (
    input  wire        clk,
    input  wire        rst,

    // UDP payload in
    input  wire [7:0]  rx_data,
    input  wire        rx_valid,
    input  wire        rx_last,
    input  wire        rx_err,
    input  wire        rx_bcast,
    input  wire [47:0] rx_src_mac,
    input  wire [31:0] rx_src_ip,
    input  wire [15:0] rx_src_port,
    input  wire [15:0] rx_dst_port,
    input  wire [15:0] rx_udp_length,

    // Reply payload out
    output wire [7:0]  tx_data,
    output wire        tx_valid,
    input  wire        tx_ready,
    output wire        tx_last,
    output wire [15:0] tx_len,
    output wire [15:0] tx_sum,
    output reg  [47:0] tx_dst_mac,
    output reg  [31:0] tx_dst_ip,
    output reg  [15:0] tx_dst_port,

    // Register bus
    output reg         reg_wr_en,
    output reg         reg_rd_en,
    output reg  [15:0] reg_addr,
    output reg  [31:0] reg_wdata,
    input  wire [31:0] reg_rdata,

    // Status
    output wire        session_active,
    output reg         rx_good          // pulse: a datagram passed checks 1 to 5
);

    localparam [31:0] MAGIC = 32'h46435A45;  // "FCZE"

    localparam [7:0] OP_OPEN = 8'h01, OP_CLOSE = 8'h02, OP_READ = 8'h10,
                     OP_WRITE = 8'h11, OP_READ_RANGE = 8'h12, OP_BATCH = 8'h13,
                     OP_READ_PACKED = 8'h14, OP_STREAM_READ = 8'h20;

    localparam [7:0] ST_OK = 8'h00, ST_BAD_VERSION = 8'h01, ST_BAD_OPCODE = 8'h02,
                     ST_BAD_LENGTH = 8'h03, ST_RANGE = 8'h04, ST_NO_SESSION = 8'h05,
                     ST_NOT_OWNER = 8'h06, ST_STALE_SEQ = 8'h07, ST_FUTURE_SEQ = 8'h08,
                     ST_SEQ_CONFLICT = 8'h09, ST_BUSY = 8'h0A;

    localparam         BAT       = (BATCH_EN != 0);
    localparam         STR       = (STREAM_EN != 0) && (PACKED_EN != 0);
    localparam integer RAM_DEPTH = WINDOW * 512 + (STR ? 1024 : 0);
    localparam integer RAM_AW    = $clog2(RAM_DEPTH);
    localparam [12:0]  EXT_BASE  = WINDOW * 512;   // the two stream buffers
    // Request slot: 16 words (the 40 bytes of any other request, then four
    // words of length and source), or 64 with BATCH_EN (232 bytes, then the
    // same four words at 58..61).
    localparam integer RQ_SW     = BAT ? 6 : 4;
    localparam [5:0]   RQ_META   = BAT ? 6'd58 : 6'd10;
    localparam [11:0]  RQ_BYTES  = BAT ? 12'd232 : 12'd40;
    localparam [31:0]  WINDOW32  = WINDOW;
    localparam [2:0]   WMASK     = WINDOW32[2:0] - 3'd1;  // slot and queue index mask
    localparam [3:0]   RQ_DEPTH  = WINDOW32[3:0];
    localparam [7:0]   WINDOW8   = WINDOW32[7:0];
    localparam integer SW        = (WINDOW > 1) ? $clog2(WINDOW) : 1;  // index width
    // A seq this far behind the last committed one (as a 64-bit difference)
    // or nearer is still in the cache.
    localparam [63:0]  SEQ_BACK  = 64'd0 - {32'd0, WINDOW32};

    localparam [4:0] S_IDLE    = 5'd0,
                     S_LOAD    = 5'd1,   // queued request into the rq_ registers
                     S_DEC     = 5'd2,   // check 6 (and OPEN's addr/count)
                     S_OPEN    = 5'd3,
                     S_SESS    = 5'd4,   // check 7
                     S_RANGE   = 5'd5,   // check 8
                     S_SLOTW   = 5'd6,   // wait until the reply slot is not queued
                     S_BUILD   = 5'd7,   // header (and OPEN payload): CRC/sum, RAM
                     S_RUN     = 5'd8,
                     S_RD_ISS  = 5'd9,
                     S_RD_WAIT = 5'd10,
                     S_RD_FEED = 5'd11,
                     S_WR      = 5'd12,
                     S_WR2     = 5'd13,
                     S_FIN     = 5'd14,  // commit a run request
                     S_META    = 5'd15,  // CRC word, length/sum and destination
                     S_ENQ     = 5'd16,  // queue the reply for transmit
                     S_REMAC   = 5'd17,  // replay: wait to rewrite the slot's MAC
                     S_PK_CHK  = 5'd18,  // READ_PACKED's range check
                     S_PK_BYTE = 5'd19,  // one byte of a read word into the packer
                     S_PK_LAST = 5'd20,  // the packer's last, partial word
                     S_BV_I    = 5'd21,  // BATCH check: ask for the next word
                     S_BV_C    = 5'd22,  //   and check it
                     S_BX_I    = 5'd23,  // BATCH run: ask for the next op
                     S_BX_C    = 5'd24,  //   and start it
                     S_BX_D0   = 5'd25,  //   a write: ask for its data word
                     S_BX_D    = 5'd26,  //   and write it
                     S_BX_WG   = 5'd27,  //   one idle clock after a write
                     S_ST_PKT  = 5'd28;  // STREAM_READ: set up the next packet

    // ---- CRC-32 (IEEE 802.3, reflected, as zlib.crc32) and checksum ----
    function [31:0] crc32_byte;
        input [31:0] c;
        input [7:0]  d;
        integer k;
        begin
            crc32_byte = c;
            for (k = 0; k < 8; k = k + 1)
                crc32_byte = (crc32_byte[0] ^ d[k]) ? ((crc32_byte >> 1) ^ 32'hEDB88320)
                                                    : (crc32_byte >> 1);
        end
    endfunction

    // Big-endian: the word's top byte goes first.
    function [31:0] crc32_word;
        input [31:0] c;
        input [31:0] w;
        begin
            crc32_word = crc32_byte(crc32_byte(crc32_byte(crc32_byte(
                c, w[31:24]), w[23:16]), w[15:8]), w[7:0]);
        end
    endfunction

    function [15:0] fold16;
        input [31:0] x;
        reg [16:0] t;
        begin
            t = {1'b0, x[15:0]} + {1'b0, x[31:16]};
            fold16 = t[15:0] + {15'd0, t[16]};   // cannot carry again
        end
    endfunction

    function [7:0] magic_byte;
        input [1:0] i;
        begin
            case (i)
                2'd0: magic_byte = MAGIC[31:24];
                2'd1: magic_byte = MAGIC[23:16];
                2'd2: magic_byte = MAGIC[15:8];
                default: magic_byte = MAGIC[7:0];
            endcase
        end
    endfunction

    reg [4:0] state;
    reg [3:0] ld;

    // The request being run, loaded from the queue.
    reg [7:0]  rq_version, rq_op, rq_flags, rq_status;
    reg [63:0] rq_session, rq_seq, rq_payload;
    reg [15:0] rq_addr, rq_count;
    reg [31:0] rq_crc;
    reg [12:0] rq_len;
    reg [47:0] rq_src_mac;
    reg [31:0] rq_src_ip;
    reg [15:0] rq_src_port;

    // ================================================================
    // Receive: datagrams into the request queue
    // ================================================================
    // Request slot words: from 0 the datagram's first RQ_BYTES bytes, then
    // at RQ_META its length, source IP, {source port, MAC[47:32]} and
    // MAC[31:0].  Without BATCH_EN a slot is small enough for LUT RAM, where
    // a block RAM would cost more than it holds; with it, block RAM.
    reg [31:0] rqf_q;
    reg [2:0]  rq_head, rq_tail;
    reg [3:0]  rq_cnt;

    reg        rx_in_msg, rx_drop;
    reg [11:0] rx_idx;              // index of the next byte, saturating
    reg [31:0] rx_crc;              // running CRC, crc field as zero
    reg [31:0] rx_crcf;             // the datagram's crc field
    reg [23:0] rx_w;                // bytes of the word being assembled
    reg        magic_ok;
    reg        rx_cmt;              // the clock after a datagram's last byte
    reg        rx_hdr_ok;           // checks 1 to 4, latched with the last byte

    wire        rx_first = !rx_in_msg;
    wire        cmt_ok   = rx_cmt && rx_hdr_ok && (~rx_crc == rx_crcf);
    wire [11:0] rx_i     = rx_first ? 12'd0 : rx_idx;
    // Counts a datagram being committed, so its slot is never taken.  A
    // datagram that fails its checks holds no slot, so one right behind it
    // still gets in.
    wire        rq_full  = ({1'b0, rq_cnt} + {4'd0, cmt_ok}) >= {1'b0, RQ_DEPTH};
    wire        rx_drop_now = rx_first ? rq_full : rx_drop;
    wire        rx_take  = rx_valid && !rx_drop_now;
    wire [31:0] rx_crc_in = rx_first ? 32'hFFFF_FFFF : rx_crc;
    wire        rx_in_crc_field = (rx_i >= 12'd28) && (rx_i <= 12'd31);
    wire [12:0] rx_len_now = {1'b0, rx_i} + 13'd1;
    wire [SW-1:0] rq_tail_i = rq_tail[SW-1:0] & WMASK[SW-1:0];
    wire [SW-1:0] rq_head_i = rq_head[SW-1:0] & WMASK[SW-1:0];
    // A batch keeps its slot until its reply is queued: its operations are
    // read from there.
    reg         rq_hold;
    wire        enq_done;
    wire        rq_pop = ((state == S_LOAD) && (ld == 4'd14) &&
                          !(BAT && rq_op == OP_BATCH)) ||
                         (enq_done && rq_hold);

    // Writes go to the tail slot, which only a commit moves, and a commit
    // happens only after the last byte of the datagram before.  Byte 0 never
    // writes, so a commit and a new datagram's first byte never collide.
    reg        rqf_we;
    reg [SW+RQ_SW-1:0] rqf_wa;
    reg [31:0] rqf_wd;
    always @(*) begin
        rqf_we = 1'b0;
        rqf_wa = {rq_tail_i, RQ_META[RQ_SW-1:0]};
        rqf_wd = {20'd0, rx_idx};
        if (cmt_ok) begin
            rqf_we = 1'b1;
        end else if (rx_take) begin
            if (rx_i < RQ_BYTES && rx_i[1:0] == 2'd3) begin
                rqf_we = 1'b1;
                rqf_wa = {rq_tail_i, rx_i[RQ_SW+1:2]};
                rqf_wd = {rx_w, rx_data};
            end else if (rx_i == 12'd4) begin
                rqf_we = 1'b1;
                rqf_wa = {rq_tail_i, RQ_META[RQ_SW-1:0] + 1'b1};
                rqf_wd = rx_src_ip;
            end else if (rx_i == 12'd5) begin
                rqf_we = 1'b1;
                rqf_wa = {rq_tail_i, RQ_META[RQ_SW-1:0] + 2'd2};
                rqf_wd = {rx_src_port, rx_src_mac[47:32]};
            end else if (rx_i == 12'd6) begin
                rqf_we = 1'b1;
                rqf_wa = {rq_tail_i, RQ_META[RQ_SW-1:0] + 2'd3};
                rqf_wd = rx_src_mac[31:0];
            end
        end
    end

    // The engine reads word ld while it loads a request (words 10 to 14 of
    // ld are the slot's four words from RQ_META), and word bw of a batch.
    reg  [5:0]  bw;
    wire [5:0]  ld_word = (ld < 4'd10) ? {2'b00, ld} : RQ_META + {2'b00, ld} - 6'd10;
    wire [5:0]  rq_word = (BAT && state != S_LOAD) ? bw : ld_word;
    wire [SW+RQ_SW-1:0] rq_ra = {rq_head_i, rq_word[RQ_SW-1:0]};

    generate
        if (BAT) begin : g_rq_bram
            reg [31:0] rq_mem [0:WINDOW*64-1];
            always @(posedge clk) begin
                if (rqf_we)
                    rq_mem[rqf_wa] <= rqf_wd;
                rqf_q <= rq_mem[rq_ra];
            end
        end else begin : g_rq_lutram
            (* ram_style = "distributed" *)
            reg [31:0] rq_mem [0:WINDOW*16-1];
            always @(posedge clk) begin
                if (rqf_we)
                    rq_mem[rqf_wa] <= rqf_wd;
                rqf_q <= rq_mem[rq_ra];
            end
        end
    endgenerate

    always @(posedge clk) begin
        rx_good <= 1'b0;
        if (rst) begin
            rx_in_msg <= 1'b0;
            rx_drop   <= 1'b0;
            rx_idx    <= 12'd0;
            rx_cmt    <= 1'b0;
            rq_head   <= 3'd0;
            rq_tail   <= 3'd0;
            rq_cnt    <= 4'd0;
        end else begin
            rx_cmt <= 1'b0;
            if (cmt_ok) begin
                rx_good <= 1'b1;
                rq_tail <= (rq_tail + 3'd1) & WMASK;
            end
            if (rq_pop)
                rq_head <= (rq_head + 3'd1) & WMASK;
            rq_cnt <= rq_cnt + {3'd0, cmt_ok} - {3'd0, rq_pop};
            if (rx_valid) begin
                rx_in_msg <= !rx_last;
                rx_drop   <= rx_drop_now;
                rx_idx    <= (rx_i == 12'hFFF) ? rx_i : rx_i + 12'd1;
                if (!rx_drop_now) begin
                    rx_crc   <= crc32_byte(rx_crc_in, rx_in_crc_field ? 8'h00 : rx_data);
                    magic_ok <= (rx_first ? 1'b1 : magic_ok) &
                                ((rx_i > 12'd3) || (rx_data == magic_byte(rx_i[1:0])));
                    rx_w     <= {rx_w[15:0], rx_data};
                    if (rx_in_crc_field)
                        rx_crcf <= {rx_crcf[23:0], rx_data};
                    if (rx_last) begin
                        rx_cmt    <= 1'b1;
                        rx_hdr_ok <= !rx_err && rx_dst_port == LISTEN_PORT && !rx_bcast &&
                                     {1'b0, rx_udp_length} == {4'd0, rx_len_now} + 17'd8 &&
                                     rx_len_now >= 13'd32 && rx_len_now <= 13'd1472 &&
                                     magic_ok;
                    end
                end
            end
        end
    end

    // ================================================================
    // Request engine
    // ================================================================

    // ---- session state ----
    reg        sess_valid;
    reg [63:0] session, host_nonce;
    // last_seq: the seq of the newest cached reply (0 after an OPEN); the
    // next request's seq is last_seq + 1.  has_reply: a reply is cached.
    reg [63:0] last_seq;
    reg        has_reply;
    reg [31:0] own_ip;
    reg [15:0] own_port;
    reg [31:0] slot_crc [0:WINDOW-1];   // request CRC of each cached reply
    reg [31:0] idle_cnt;
    // Free-running count mixed into new session IDs (the spec's
    // cycle_count, zero-extended): with a random nonce per OPEN, its width
    // only matters when a host reuses a nonce.
    reg [31:0] cycle_cnt;
    wire idle_expired = (idle_cnt >= SESSION_TIMEOUT);
    wire own_match = (rq_src_ip == own_ip) && (rq_src_port == own_port);
    assign session_active = sess_valid;

    // Check 7's sequence comparison, as one subtraction.  Every seq from 1
    // to last_seq ran in this session, so one within WINDOW of last_seq is
    // in its slot.
    wire [64:0] seq_diff   = {1'b0, rq_seq} - {1'b0, last_seq};
    wire        seq_behind = seq_diff[64];                    // rq_seq < last_seq
    wire        seq_same   = (seq_diff[63:0] == 64'd0);
    wire        seq_next   = (seq_diff == 65'd1);          // never 0 after a wrap
    wire        seq_in_win;                                   // behind by < WINDOW
    generate
        if (WINDOW > 1) begin : g_seq_win
            assign seq_in_win = seq_diff[63:0] > SEQ_BACK;
        end else begin : g_seq_win1
            assign seq_in_win = 1'b0;
        end
    endgenerate
    wire        seq_cached = has_reply && (seq_same ||
                             (seq_behind && rq_seq != 64'd0 && seq_in_win));
    wire [2:0]  slot = rq_seq[2:0] & WMASK;
    wire [SW-1:0] slot_i = slot[SW-1:0];

    // ---- reply under construction ----
    reg [7:0]  sr_status;
    // A good OPEN reply carries the session; every other reply echoes the
    // request's.
    wire [63:0] sr_session = (rq_op == OP_OPEN && sr_status == ST_OK) ? session : rq_session;
    reg [31:0] crc;                 // running CRC of the reply being built
    reg [31:0] sum;                 // running 16-bit word sum, unfolded
    reg [3:0]  b_idx, b_n;
    reg        b_ram;               // 1: a run request, into its reply slot
    reg        b_ext;               // 1: a stream packet, into a stream buffer
    reg        b_exti;              //    which one
    reg [2:0]  mc;
    reg [2:0]  scr_ptr;             // next scratch area
    reg        enq_scr;             // the reply to queue: scratch area, slot
    reg        enq_ext;             // or stream buffer
    reg [2:0]  enq_idx;
    // Header words 6 of the reply: the request's addr and count, or a
    // stream packet's.
    reg [15:0] h_addr, h_count;

    reg [15:0] cur_addr;
    reg [10:0] rem;                 // words left to read
    reg [8:0]  wptr;
    reg [3:0]  wcnt;
    reg [31:0] cap;

    // ---- BATCH ----
    // Payload words from 8 on: an op word {kind, 8'd0, addr} (kind READ or
    // WRITE), and after a WRITE its data word.  Checked whole (S_BV_*)
    // before the first op runs (S_BX_*).
    wire [5:0]  bt_end  = rq_len[7:2];  // words of the request
    reg  [5:0]  bt_ops;
    reg         bt_data, bt_bad;
    reg  [15:0] bt_waddr;

    // ---- STREAM_READ ----
    // Payload: the READ_PACKED word, then {16'd0, samples per packet}.
    wire [10:0] st_per  = rq_payload[10:0];
    reg  [15:0] st_rem;             // samples not yet in a packet
    reg  [10:0] pkt_rem;            // samples left in this packet
    reg         st_x;               // the stream buffer for the next packet
    wire        st_fin  = (st_rem <= {5'd0, st_per});   // the last packet
    wire [15:0] st_n    = st_fin ? st_rem : {5'd0, st_per};

    // ---- READ_PACKED ----
    // Payload word: {16'd0, words per sample (1..16), bytes of its last word
    // (1..4)}.  Each read word sends its low pk_nb bytes, top byte first;
    // pk_acc holds the bytes of the payload word being filled.
    wire [7:0]  pk_w8   = rq_payload[47:40];
    wire [7:0]  pk_l8   = rq_payload[39:32];
    wire [6:0]  pk_sb   = {pk_w8[4:0] - 5'd1, 2'b00} + {4'd0, pk_l8[2:0]};  // bytes/sample
    reg  [4:0]  pk_w;               // words per sample
    reg  [2:0]  pk_l;               // bytes of a sample's last word
    reg  [4:0]  pk_wi;              // word of the sample being read
    reg  [2:0]  pk_nb;              // bytes of cap still to pack
    reg  [1:0]  pk_bc;              // bytes in pk_acc
    reg  [23:0] pk_acc;
    reg         pk_bad;
    reg  [17:0] pk_bytes;           // payload bytes (of a packet) before padding
    reg  [20:0] pk_words;           // words to read (in the whole stream)
    reg  [8:0]  pk_pw;              // payload words
    wire [7:0]  pk_byte = (pk_nb == 3'd4) ? cap[31:24] :
                          (pk_nb == 3'd3) ? cap[23:16] :
                          (pk_nb == 3'd2) ? cap[15:8]  : cap[7:0];
    wire [31:0] pk_full = {pk_acc, pk_byte};
    wire [31:0] pk_tail = (pk_bc == 2'd1) ? {pk_acc[7:0], 24'd0} :
                          (pk_bc == 2'd2) ? {pk_acc[15:0], 16'd0} : {pk_acc, 8'd0};
    wire [23:0] pk_end  = {8'd0, rq_addr} + {1'b0, pk_words, 2'b00};
    wire        pk_st   = STR && (rq_op == OP_STREAM_READ);
    // Multiplier inputs: READ_PACKED's count for both products; a stream's
    // samples per packet for the bytes and its whole count for the words.
    wire [10:0] pk_mb   = pk_st ? st_per : rq_count[10:0];
    wire [15:0] pk_mw   = pk_st ? rq_count : {5'd0, rq_count[10:0]};
    // Whether the word just read is the last of this reply.
    wire        pk_samp_end = (pk_wi == pk_w - 5'd1);
    wire        pk_lastw    = pk_st ? (pk_samp_end && pkt_rem == 11'd1) : (rem == 11'd1);
    // After it: a stream packet that is not the last goes out uncommitted.
    wire [4:0]  pk_next     = b_ext ? S_META : S_FIN;

    // Where this reply's words go, and its four trailing words.
    wire [12:0] wbase = b_ext ? EXT_BASE + {3'd0, b_exti, 9'd0} :
                        b_ram ? {1'b0, slot, 9'd0} : {4'b0000, 2'b11, scr_ptr, 4'b0000};
    wire [12:0] wmeta = wbase + ((b_ram || b_ext) ? 13'd376 : 13'd12);
    wire [8:0]  nwords = (!b_ram && !b_ext) ? {5'd0, b_n} :
                         (rq_op == OP_READ) ? 9'd9 :
                         (rq_op == OP_READ_RANGE) ? 9'd8 + rq_count[8:0] :
                         (rq_op == OP_READ_PACKED) ? 9'd8 + pk_pw :
                         (rq_op == OP_BATCH || rq_op == OP_STREAM_READ) ? 9'd8 + wptr : 9'd8;

    // ---- reply RAM ----
    reg        ram_we;
    reg [12:0] ram_waddr, ram_raddr;
    reg [31:0] ram_wdata;
    wire [31:0] ram_q;

    dpram #(.WIDTH(32), .DEPTH(RAM_DEPTH)) u_reply_ram (
        .clk_a(clk), .we_a(ram_we), .addr_a(ram_waddr[RAM_AW-1:0]), .din_a(ram_wdata),
        .dout_a(),
        .clk_b(clk), .addr_b(ram_raddr[RAM_AW-1:0]), .dout_b(ram_q)
    );

    // ---- transmit queue: {scratch, slot or area} per reply ----
    localparam [1:0] T_IDLE = 2'd0, T_META = 2'd1, T_TX = 2'd2;
    reg [1:0]  tstate;              // the transmitter, below
    reg [4:0]  desc_mem [0:3];      // {stream buffer, scratch, index}
    reg [1:0]  desc_wp, desc_rp;
    reg [2:0]  desc_cnt;
    reg [2:0]  slot_pend [0:WINDOW-1];  // queued or sending replies per slot
    reg [2:0]  ext_pend [0:1];          // and per stream buffer
    wire       desc_full = (desc_cnt == 3'd4);

    // Header words of a reply, and an OPEN reply's payload.  Word 7 is the
    // CRC field.
    localparam [15:0] MAX_RANGE_W16 = MAX_RANGE_WORDS;
    function [31:0] wq;
        input [3:0] i;
        begin
            case (i)
                4'd0:  wq = MAGIC;
                4'd1:  wq = {8'h01, rq_op, 8'h01, sr_status};
                4'd2:  wq = sr_session[63:32];
                4'd3:  wq = sr_session[31:0];
                4'd4:  wq = rq_seq[63:32];
                4'd5:  wq = rq_seq[31:0];
                4'd6:  wq = {h_addr, h_count};
                4'd7:  wq = 32'd0;                // CRC, written last
                4'd8:  wq = rq_payload[63:32];    // OPEN: nonce echo
                4'd9:  wq = rq_payload[31:0];
                4'd10: wq = {MAX_RANGE_W16, RANGE_LIMIT[15:0]};
                // features: STREAM_READ, BATCH, READ_PACKED, the window
                default: wq = {21'd0, STR, BAT, PACKED_EN != 0, WINDOW8};
            endcase
        end
    endfunction

    // Request lengths for check 6.
    reg [12:0] want_len;
    reg        op_known;
    always @(*) begin
        op_known = 1'b1;
        case (rq_op)
            OP_OPEN:       want_len = 13'd40;
            OP_WRITE:      want_len = 13'd36;
            OP_CLOSE, OP_READ, OP_READ_RANGE: want_len = 13'd32;
            OP_READ_PACKED: begin
                want_len = 13'd36;
                op_known = (PACKED_EN != 0);
            end
            OP_STREAM_READ: begin
                want_len = 13'd40;
                op_known = STR;
            end
            OP_BATCH: begin        // any whole number of words, 1 to 50
                want_len = 13'd0;
                op_known = BAT;
            end
            default: begin want_len = 13'd0; op_known = 1'b0; end
        endcase
    end
    wire len_ok = (rq_op == OP_BATCH) ?
                  (rq_len >= 13'd36 && rq_len <= {1'b0, RQ_BYTES} && rq_len[1:0] == 2'b00) :
                  (rq_len == want_len);

    wire [17:0] range_end = {2'b00, rq_addr} + {rq_count, 2'b00};
    wire        range_bad = (rq_count == 16'd0) || (rq_count > MAX_RANGE_W16) ||
                            (rq_addr[1:0] != 2'b00) || (range_end > {1'b0, RANGE_LIMIT});
    // One CRC and checksum step for both feeds: header words in S_BUILD,
    // read data in S_RD_FEED.
    wire [31:0] feed_word = (state == S_RD_FEED) ? cap :
                            (state == S_PK_BYTE) ? pk_full :
                            (state == S_PK_LAST) ? pk_tail : wq(b_idx);
    wire [31:0] crc_next  = crc32_word(crc, feed_word);
    wire [31:0] sum_next  = sum + {16'd0, feed_word[31:16]} + {16'd0, feed_word[15:0]};
    wire [31:0] crc_final = ~crc;
    wire [31:0] sum_final = sum + {16'd0, crc_final[31:16]} + {16'd0, crc_final[15:0]};

    always @(posedge clk) begin
        cycle_cnt <= cycle_cnt + 32'd1;
        ram_we    <= 1'b0;
        reg_rd_en <= 1'b0;
        reg_wr_en <= 1'b0;
        if (sess_valid && !idle_expired)
            idle_cnt <= idle_cnt + 32'd1;

        if (rst) begin
            state      <= S_IDLE;
            sess_valid <= 1'b0;
            cycle_cnt  <= 32'd0;
            idle_cnt   <= 32'd0;
            last_seq   <= 64'd0;
            has_reply  <= 1'b0;
            scr_ptr    <= 3'd0;
            rq_hold    <= 1'b0;
            bw         <= 6'd0;
            st_rem     <= 16'd0;
        end else begin
            if (rq_pop && state != S_LOAD)
                rq_hold <= 1'b0;
            case (state)
                S_IDLE:
                    if (rq_cnt != 4'd0) begin
                        ld    <= 4'd1;
                        state <= S_LOAD;
                    end

                // Word ld is read this clock; word ld-1 arrives.
                S_LOAD: begin
                    ld <= ld + 4'd1;
                    case (ld)
                        4'd2:  {rq_version, rq_op, rq_flags, rq_status} <= rqf_q;
                        4'd3:  rq_session[63:32] <= rqf_q;
                        4'd4:  rq_session[31:0]  <= rqf_q;
                        4'd5:  rq_seq[63:32]     <= rqf_q;
                        4'd6:  rq_seq[31:0]      <= rqf_q;
                        4'd7:  {rq_addr, rq_count} <= rqf_q;
                        4'd8:  rq_crc            <= rqf_q;
                        4'd9:  rq_payload[63:32] <= rqf_q;
                        4'd10: rq_payload[31:0]  <= rqf_q;
                        4'd11: rq_len            <= rqf_q[12:0];
                        4'd12: rq_src_ip         <= rqf_q;
                        4'd13: {rq_src_port, rq_src_mac[47:32]} <= rqf_q;
                        4'd14: begin
                            rq_src_mac[31:0] <= rqf_q;
                            rq_hold          <= BAT && rq_op == OP_BATCH;
                            state            <= S_DEC;
                        end
                        default: ;
                    endcase
                end

                S_DEC: begin
                    sr_status  <= ST_OK;
                    b_idx      <= 4'd0;
                    b_n        <= 4'd8;
                    b_ram      <= 1'b0;
                    b_ext      <= 1'b0;
                    h_addr     <= rq_addr;
                    h_count    <= rq_count;
                    mc         <= 3'd0;
                    crc        <= 32'hFFFF_FFFF;
                    sum        <= 32'd0;
                    if (rq_version != 8'd1) begin
                        sr_status <= ST_BAD_VERSION;
                        state     <= S_BUILD;
                    end else if ((rq_flags & 8'hFD) != 8'd0 || rq_status != 8'd0 ||
                                 (rq_flags[1] && rq_op != OP_OPEN) || !op_known) begin
                        sr_status <= ST_BAD_OPCODE;
                        state     <= S_BUILD;
                    end else if (!len_ok) begin
                        sr_status <= ST_BAD_LENGTH;
                        state     <= S_BUILD;
                    end else if (rq_op == OP_OPEN) begin
                        if (rq_addr != 16'd0 || rq_count != 16'd0 ||
                            rq_session != 64'd0 || rq_seq != 64'd0) begin
                            sr_status <= ST_RANGE;
                            state     <= S_BUILD;
                        end else begin
                            state <= S_OPEN;
                        end
                    end else begin
                        state <= S_SESS;
                    end
                end

                S_OPEN: begin
                    state <= S_BUILD;
                    if (sess_valid && own_match && rq_payload == host_nonce) begin
                        b_n        <= 4'd12;        // replay the OPEN reply
                    end else if (!sess_valid || idle_expired || rq_flags[1]) begin
                        session    <= {32'd0, cycle_cnt} ^ rq_payload;
                        sess_valid <= 1'b1;
                        own_ip     <= rq_src_ip;
                        own_port   <= rq_src_port;
                        host_nonce <= rq_payload;
                        last_seq   <= 64'd0;
                        has_reply  <= 1'b0;
                        idle_cnt   <= 32'd0;
                        b_n        <= 4'd12;
                    end else begin
                        sr_status <= ST_BUSY;
                    end
                end

                S_SESS: begin
                    state <= S_BUILD;
                    if (!sess_valid || rq_session != session) begin
                        sr_status <= ST_NO_SESSION;
                    end else if (!own_match) begin
                        sr_status <= ST_NOT_OWNER;
                    end else begin
                        idle_cnt <= 32'd0;
                        if (seq_next)
                            state <= S_RANGE;
                        else if (seq_cached) begin
                            if (rq_crc == slot_crc[slot_i]) begin
                                // Replay the cached reply, sent to the MAC
                                // the retry came from: S_META's last two
                                // words, then S_ENQ.  (The IP and port are
                                // the owner's, as for the reply cached.)
                                b_ram <= 1'b1;
                                mc    <= 3'd3;
                                state <= S_REMAC;
                            end else begin
                                sr_status <= ST_SEQ_CONFLICT;
                            end
                        end else if (!seq_behind && !seq_same)
                            sr_status <= ST_FUTURE_SEQ;     // rq_seq > last_seq + 1
                        else
                            sr_status <= ST_STALE_SEQ;
                    end
                end

                S_RANGE: begin
                    state <= S_BUILD;
                    case (rq_op)
                        OP_CLOSE:
                            if (rq_addr != 16'd0 || rq_count != 16'd0) sr_status <= ST_RANGE;
                            else begin b_ram <= 1'b1; state <= S_SLOTW; end
                        OP_READ, OP_WRITE:
                            if (rq_count != 16'd1) sr_status <= ST_RANGE;
                            else begin b_ram <= 1'b1; state <= S_SLOTW; end
                        OP_READ_PACKED, OP_STREAM_READ: begin
                            // Products of an 11-bit count (for a stream, its
                            // samples per packet): a larger one is refused
                            // anyway (at least a byte per sample).
                            pk_w     <= pk_w8[4:0];
                            pk_l     <= pk_l8[2:0];
                            pk_bad   <= rq_payload[63:48] != 16'd0 ||
                                        pk_w8 == 8'd0 || pk_w8 > 8'd16 ||
                                        pk_l8 == 8'd0 || pk_l8 > 8'd4 ||
                                        rq_count == 16'd0 || rq_addr[1:0] != 2'b00 ||
                                        (pk_st ? (rq_payload[31:11] != 21'd0 ||
                                                  rq_payload[10:0] == 11'd0)
                                               : rq_count[15:11] != 5'd0);
                            pk_bytes <= pk_mb * pk_sb;
                            pk_words <= pk_mw * pk_w8[4:0];
                            state    <= S_PK_CHK;
                        end
                        OP_BATCH: begin
                            bw      <= 6'd8;
                            bt_ops  <= 6'd0;
                            bt_data <= 1'b0;
                            bt_bad  <= (rq_addr != 16'd0);
                            state   <= S_BV_I;
                        end
                        default:  // OP_READ_RANGE
                            if (range_bad) sr_status <= ST_RANGE;
                            else begin b_ram <= 1'b1; state <= S_SLOTW; end
                    endcase
                end

                S_PK_CHK: begin
                    pk_pw <= pk_bytes[10:2] + {8'd0, pk_bytes[1:0] != 2'b00};
                    if (pk_bad || pk_end > {7'd0, RANGE_LIMIT} ||
                        pk_bytes > {MAX_RANGE_W16, 2'b00}) begin
                        sr_status <= ST_RANGE;
                        state     <= S_BUILD;
                    end else if (pk_st) begin
                        st_rem   <= rq_count;
                        st_x     <= 1'b0;
                        cur_addr <= rq_addr;
                        state    <= S_ST_PKT;
                    end else begin
                        b_ram <= 1'b1;
                        state <= S_SLOTW;
                    end
                end

                // The next packet of a stream: its samples, and where it is
                // built (the last in the reply slot, where it stays as the
                // cached reply; the others in the stream buffers in turn).
                S_ST_PKT: begin
                    h_addr  <= cur_addr;
                    h_count <= st_n;
                    pkt_rem <= st_n[10:0];
                    st_rem  <= st_rem - st_n;
                    b_ram   <= st_fin;
                    b_ext   <= !st_fin;
                    b_exti  <= st_x;
                    if (!st_fin)
                        st_x <= !st_x;
                    b_idx   <= 4'd0;
                    mc      <= 3'd0;
                    crc     <= 32'hFFFF_FFFF;
                    sum     <= 32'd0;
                    state   <= S_SLOTW;
                end

                // BATCH check: every op word has a known kind and a zero
                // reserved byte, every WRITE its data word, and there are
                // count ops.  Word bw is read in S_BV_I, checked in S_BV_C.
                S_BV_I:
                    if (bw == bt_end) begin
                        if (bt_bad || bt_data || {10'd0, bt_ops} != rq_count) begin
                            sr_status <= ST_RANGE;
                            state     <= S_BUILD;
                        end else begin
                            b_ram <= 1'b1;
                            state <= S_SLOTW;
                        end
                    end else begin
                        state <= S_BV_C;
                    end

                S_BV_C: begin
                    bw    <= bw + 6'd1;
                    state <= S_BV_I;
                    if (bt_data) begin
                        bt_data <= 1'b0;
                    end else begin
                        bt_ops <= bt_ops + 6'd1;
                        if (rqf_q[23:16] != 8'd0 ||
                            (rqf_q[31:24] != OP_READ && rqf_q[31:24] != OP_WRITE))
                            bt_bad <= 1'b1;
                        if (rqf_q[31:24] == OP_WRITE)
                            bt_data <= 1'b1;
                    end
                end

                // Only a replay can still hold the slot: the host sends seq q
                // only after the reply to q - WINDOW.  A stream buffer is held
                // by the packet before the one before.
                S_SLOTW:
                    if (b_ext ? (ext_pend[b_exti] == 3'd0) : (slot_pend[slot_i] == 3'd0))
                        state <= S_BUILD;

                // Header words (CRC field as 0), and an OPEN reply's payload:
                // into the CRC and checksum, and into the RAM.
                S_BUILD: begin
                    crc       <= crc_next;
                    sum       <= sum_next;
                    ram_we    <= 1'b1;
                    ram_waddr <= wbase + {9'd0, b_idx};
                    ram_wdata <= feed_word;
                    b_idx     <= b_idx + 4'd1;
                    if (b_idx == b_n - 4'd1)
                        state <= (b_ram || b_ext) ? S_RUN : S_META;
                end

                S_RUN: begin
                    if (!pk_st)
                        cur_addr <= rq_addr;     // a stream's runs on
                    wptr      <= 9'd0;
                    case (rq_op)
                        OP_READ:       begin rem <= 11'd1;                   state <= S_RD_ISS; end
                        OP_READ_RANGE: begin rem <= {2'b00, rq_count[8:0]}; state <= S_RD_ISS; end
                        OP_READ_PACKED, OP_STREAM_READ: begin
                            rem   <= pk_words[10:0];
                            pk_wi <= 5'd0;
                            pk_bc <= 2'd0;
                            state <= S_RD_ISS;
                        end
                        OP_BATCH: begin
                            bw    <= 6'd8;
                            state <= S_BX_I;
                        end
                        OP_WRITE:      state <= S_WR;
                        default:       state <= S_FIN;   // CLOSE
                    endcase
                end

                // BATCH run: the ops in order, each as its own request would
                // run it, and one idle clock after each write.
                S_BX_I:
                    state <= (bw == bt_end) ? S_FIN : S_BX_C;

                S_BX_C: begin
                    bw <= bw + 6'd1;
                    if (rqf_q[31:24] == OP_READ) begin
                        cur_addr <= rqf_q[15:0];
                        rem      <= 11'd1;
                        state    <= S_RD_ISS;
                    end else begin
                        bt_waddr <= rqf_q[15:0];
                        state    <= S_BX_D0;
                    end
                end

                S_BX_D0:
                    state <= S_BX_D;

                S_BX_D: begin
                    bw        <= bw + 6'd1;
                    reg_addr  <= bt_waddr;
                    reg_wdata <= rqf_q;
                    reg_wr_en <= 1'b1;
                    state     <= S_BX_WG;
                end

                S_BX_WG:
                    state <= S_BX_I;

                S_RD_ISS: begin
                    reg_addr  <= cur_addr;
                    reg_rd_en <= 1'b1;
                    wcnt      <= 4'd0;
                    state     <= S_RD_WAIT;
                end

                // reg_rd_en is high in the first cycle of this state.
                S_RD_WAIT: begin
                    if (wcnt == RD_WAIT) begin
                        cap   <= reg_rdata;
                        pk_nb <= pk_samp_end ? pk_l : 3'd4;
                        state <= (rq_op == OP_READ_PACKED || pk_st) ? S_PK_BYTE : S_RD_FEED;
                    end else begin
                        wcnt <= wcnt + 4'd1;
                    end
                end

                S_RD_FEED: begin
                    crc       <= crc_next;
                    sum       <= sum_next;
                    ram_we    <= 1'b1;
                    ram_wdata <= cap;
                    ram_waddr <= wbase + 13'd8 + {4'd0, wptr};
                    wptr      <= wptr + 9'd1;
                    cur_addr  <= cur_addr + 16'd4;
                    rem       <= rem - 11'd1;
                    state     <= (rq_op == OP_BATCH) ? S_BX_I :
                                 (rem == 11'd1) ? S_FIN : S_RD_ISS;
                end

                // One byte of cap, top byte first; a full payload word goes
                // into the CRC, the sum and the RAM.
                S_PK_BYTE: begin
                    pk_acc <= {pk_acc[15:0], pk_byte};
                    pk_bc  <= pk_bc + 2'd1;
                    pk_nb  <= pk_nb - 3'd1;
                    if (pk_bc == 2'd3) begin
                        crc       <= crc_next;
                        sum       <= sum_next;
                        ram_we    <= 1'b1;
                        ram_wdata <= pk_full;
                        ram_waddr <= wbase + 13'd8 + {4'd0, wptr};
                        wptr      <= wptr + 9'd1;
                    end
                    if (pk_nb == 3'd1) begin
                        cur_addr <= cur_addr + 16'd4;
                        pk_wi    <= pk_samp_end ? 5'd0 : pk_wi + 5'd1;
                        rem      <= rem - 11'd1;
                        if (pk_samp_end)
                            pkt_rem <= pkt_rem - 11'd1;
                        if (!pk_lastw)
                            state <= S_RD_ISS;
                        else
                            state <= (pk_bc == 2'd3) ? pk_next : S_PK_LAST;
                    end
                end

                // The last payload word, padded with zeros.
                S_PK_LAST: begin
                    crc       <= crc_next;
                    sum       <= sum_next;
                    ram_we    <= 1'b1;
                    ram_wdata <= pk_tail;
                    ram_waddr <= wbase + 13'd8 + {4'd0, wptr};
                    wptr      <= wptr + 9'd1;
                    state     <= pk_next;
                end

                S_WR: begin
                    reg_addr  <= rq_addr;
                    reg_wdata <= rq_payload[63:32];   // a 4-byte payload is word 8
                    reg_wr_en <= 1'b1;
                    state     <= S_WR2;
                end

                S_WR2:
                    state <= S_FIN;

                S_FIN: begin
                    last_seq       <= rq_seq;
                    has_reply      <= 1'b1;
                    slot_crc[slot_i] <= rq_crc;
                    if (rq_op == OP_CLOSE)
                        sess_valid <= 1'b0;
                    state <= S_META;
                end

                S_META: begin
                    mc     <= mc + 3'd1;
                    ram_we <= 1'b1;
                    case (mc)
                        3'd0: begin ram_waddr <= wbase + 13'd7; ram_wdata <= crc_final; end
                        3'd1: begin
                            ram_waddr <= wmeta;
                            ram_wdata <= {7'd0, nwords, fold16(sum_final)};
                        end
                        3'd2: begin ram_waddr <= wmeta + 13'd1; ram_wdata <= rq_src_ip; end
                        3'd3: begin
                            ram_waddr <= wmeta + 13'd2;
                            ram_wdata <= {rq_src_port, rq_src_mac[47:32]};
                        end
                        default: begin
                            ram_waddr <= wmeta + 13'd3;
                            ram_wdata <= rq_src_mac[31:0];
                            enq_scr   <= !b_ram && !b_ext;
                            enq_ext   <= b_ext;
                            enq_idx   <= b_ext ? {2'b00, b_exti} : b_ram ? slot : scr_ptr;
                            state     <= S_ENQ;
                        end
                    endcase
                end

                // The transmitter reads a reply's destination in T_META, so the
                // MAC words change only while it sends a reply (T_TX) or has
                // none queued (none can be queued meanwhile); it starts no new
                // reply while the engine is in S_META (desc_pop).
                S_REMAC:
                    if (tstate == T_TX || (tstate == T_IDLE && desc_cnt == 3'd0))
                        state <= S_META;

                // A stream packet that is not the last goes on to the next.
                S_ENQ:
                    if (!desc_full) begin
                        if (enq_scr)
                            scr_ptr <= scr_ptr + 3'd1;
                        state <= b_ext ? S_ST_PKT : S_IDLE;
                    end

                default:
                    state <= S_IDLE;
            endcase
        end
    end

    // ================================================================
    // Transmit: queued replies, each from its RAM image
    // ================================================================
    reg [2:0]  tm;
    reg        t_scr, t_ext;
    reg [2:0]  t_idx;
    reg [12:0] t_base;
    reg [8:0]  tx_nwords, tx_idx;
    reg [1:0]  tx_b;
    reg [31:0] tx_word;
    reg [15:0] tx_sum_r;

    wire [4:0]  desc_head = desc_mem[desc_rp];
    wire [12:0] desc_base = desc_head[4] ? EXT_BASE + {3'd0, desc_head[0], 9'd0} :
                            desc_head[3] ? {4'b0000, 2'b11, desc_head[2:0], 4'b0000}
                                         : {1'b0, desc_head[2:0] & WMASK, 9'd0};
    wire [12:0] t_meta    = t_base + (t_scr ? 13'd12 : 13'd376);
    wire        desc_push = (state == S_ENQ) && !desc_full;
    assign      enq_done  = desc_push && !b_ext;
    // Not while the engine writes a reply's last words (S_META): a replay
    // rewrites the MAC words of a reply that may be queued.
    wire        desc_pop  = (tstate == T_IDLE) && (desc_cnt != 3'd0) && (state != S_META);

    assign tx_valid = (tstate == T_TX);
    assign tx_data  = (tx_b == 2'd0) ? tx_word[31:24] :
                      (tx_b == 2'd1) ? tx_word[23:16] :
                      (tx_b == 2'd2) ? tx_word[15:8]  : tx_word[7:0];
    assign tx_last  = tx_valid && (tx_b == 2'd3) && (tx_idx == tx_nwords - 9'd1);
    assign tx_len   = {5'd0, tx_nwords, 2'b00};
    assign tx_sum   = tx_sum_r;
    wire        pend_dec = tx_last && tx_ready && !t_scr && !t_ext;
    wire        pend_inc = desc_push && !enq_scr && !enq_ext;
    wire        ext_dec  = tx_last && tx_ready && t_ext;
    wire        ext_inc  = desc_push && enq_ext;

    always @(posedge clk) begin
        if (rst) begin
            desc_wp  <= 2'd0;
            desc_rp  <= 2'd0;
            desc_cnt <= 3'd0;
        end else begin
            if (desc_push) begin
                desc_mem[desc_wp] <= {enq_ext, enq_scr, enq_idx};
                desc_wp <= desc_wp + 2'd1;
            end
            if (desc_pop)
                desc_rp <= desc_rp + 2'd1;
            desc_cnt <= desc_cnt + {2'd0, desc_push} - {2'd0, desc_pop};
        end
    end

    integer k;
    always @(posedge clk) begin
        for (k = 0; k < WINDOW; k = k + 1)
            if (rst)
                slot_pend[k] <= 3'd0;
            else
                slot_pend[k] <= slot_pend[k] + {2'd0, pend_inc && enq_idx == k[2:0]}
                                             - {2'd0, pend_dec && t_idx == k[2:0]};
        for (k = 0; k < 2; k = k + 1)
            if (rst)
                ext_pend[k] <= 3'd0;
            else
                ext_pend[k] <= ext_pend[k] + {2'd0, ext_inc && enq_idx[0] == k[0]}
                                           - {2'd0, ext_dec && t_idx[0] == k[0]};
    end

    // The RAM's read data trails its address by two clocks: a word is asked
    // for while the one before it is still being sent.
    always @(posedge clk) begin
        if (rst) begin
            tstate <= T_IDLE;
        end else begin
            case (tstate)
                T_IDLE:
                    if (desc_pop) begin
                        t_scr     <= desc_head[3];
                        t_ext     <= desc_head[4];
                        t_idx     <= desc_head[2:0];
                        t_base    <= desc_base;
                        ram_raddr <= desc_base + (desc_head[3] ? 13'd12 : 13'd376);
                        tm        <= 3'd0;
                        tstate    <= T_META;
                    end

                T_META: begin
                    tm <= tm + 3'd1;
                    case (tm)
                        3'd0: ram_raddr <= t_meta + 13'd1;
                        3'd1: begin
                            tx_nwords <= ram_q[24:16];
                            tx_sum_r  <= ram_q[15:0];
                            ram_raddr <= t_meta + 13'd2;
                        end
                        3'd2: begin tx_dst_ip <= ram_q; ram_raddr <= t_meta + 13'd3; end
                        3'd3: begin
                            {tx_dst_port, tx_dst_mac[47:32]} <= ram_q;
                            ram_raddr <= t_base;
                        end
                        3'd4: begin tx_dst_mac[31:0] <= ram_q; ram_raddr <= t_base + 13'd1; end
                        default: begin
                            tx_word <= ram_q;          // word 0
                            tx_idx  <= 9'd0;
                            tx_b    <= 2'd0;
                            tstate  <= T_TX;
                        end
                    endcase
                end

                T_TX:
                    if (tx_ready) begin
                        if (tx_b == 2'd3) begin
                            tx_b <= 2'd0;
                            if (tx_idx == tx_nwords - 9'd1) begin
                                tstate <= T_IDLE;
                            end else begin
                                tx_idx    <= tx_idx + 9'd1;
                                tx_word   <= ram_q;
                                ram_raddr <= t_base + {4'd0, tx_idx} + 13'd2;
                            end
                        end else begin
                            tx_b <= tx_b + 2'd1;
                        end
                    end

                default:
                    tstate <= T_IDLE;
            endcase
        end
    end

endmodule
