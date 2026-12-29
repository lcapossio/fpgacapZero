// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// UDP register link: drives the fcapz register bus from UDP packets.
//
// Implements version 1 of docs/specs/udp_register_link.md: OPEN, CLOSE, READ,
// WRITE and READ_RANGE, with sessions, strict request ordering and a cached
// reply, so that each request runs at most once and a host can retry any
// request whose reply it lost.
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
// Nothing reaches the register bus before a whole datagram has arrived and
// passed every check.  A datagram that starts while the adapter is busy is
// dropped whole.  The reply header is always built from registers; only a
// committed reply's payload is kept in the RAM, so error replies and OPEN
// replies never disturb the cached reply.
//
// The cached reply keeps only its CRC, checksum and length.  A replay needs
// the same session, seq and request CRC as the committed request, so its other
// header fields are the retried request's, which are still in the rq_
// registers.
//
// Verilog-2001, vendor-agnostic.  One clock; rst is synchronous to it.

module fcapz_udp_reg_iface #(
    parameter [15:0] LISTEN_PORT     = 16'hFCA0,
    parameter        RD_WAIT         = 2,
    parameter        MAX_RANGE_WORDS = 360,
    parameter [16:0] RANGE_LIMIT     = 17'h0F000,
    // Idle clocks after which another endpoint may OPEN.  5 s at 100 MHz.
    parameter [31:0] SESSION_TIMEOUT = 32'd500_000_000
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
                     OP_WRITE = 8'h11, OP_READ_RANGE = 8'h12;

    localparam [7:0] ST_OK = 8'h00, ST_BAD_VERSION = 8'h01, ST_BAD_OPCODE = 8'h02,
                     ST_BAD_LENGTH = 8'h03, ST_RANGE = 8'h04, ST_NO_SESSION = 8'h05,
                     ST_NOT_OWNER = 8'h06, ST_STALE_SEQ = 8'h07, ST_FUTURE_SEQ = 8'h08,
                     ST_SEQ_CONFLICT = 8'h09, ST_BUSY = 8'h0A;

    localparam [4:0] S_IDLE    = 5'd0,
                     S_CHK     = 5'd1,   // checks 1-5: drop silently
                     S_DEC     = 5'd2,   // check 6 (and OPEN's addr/count)
                     S_OPEN    = 5'd3,
                     S_SESS    = 5'd4,   // check 7
                     S_RANGE   = 5'd5,   // check 8
                     S_BUILD   = 5'd6,   // header (and OPEN payload) into CRC/sum
                     S_RUN     = 5'd7,
                     S_RD_ISS  = 5'd8,
                     S_RD_WAIT = 5'd9,
                     S_RD_FEED = 5'd10,
                     S_WR      = 5'd11,
                     S_WR2     = 5'd12,
                     S_FIN     = 5'd13,  // commit a run request
                     S_SBFIN   = 5'd14,  // finish a register-built reply
                     S_TX0     = 5'd15,
                     S_TX      = 5'd16;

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
        reg [16:0] t2;
        begin
            t = {1'b0, x[15:0]} + {1'b0, x[31:16]};
            t2 = {1'b0, t[15:0]} + {16'd0, t[16]};
            fold16 = t2[15:0];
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
    wire busy = (state != S_IDLE);

    // ---- receive ----
    reg        rx_in_msg, rx_drop;
    reg [11:0] rx_idx;              // index of the next byte, saturating
    reg [31:0] rx_crc;
    reg        magic_ok;
    reg [7:0]  rq_version, rq_op, rq_flags;
    reg [63:0] rq_session, rq_seq, rq_payload;
    reg [15:0] rq_addr, rq_count;
    reg [31:0] rq_crc;
    // Latched with the last byte.
    reg [12:0] l_len;
    reg        l_err, l_bcast;
    reg [15:0] l_dst_port, l_udp_len;

    wire        rx_first = !rx_in_msg;
    wire [11:0] rx_i     = rx_first ? 12'd0 : rx_idx;
    wire        rx_drop_now = rx_first ? busy : rx_drop;
    wire [31:0] rx_crc_in = rx_first ? 32'hFFFF_FFFF : rx_crc;
    wire        rx_in_crc_field = (rx_i >= 12'd28) && (rx_i <= 12'd31);

    always @(posedge clk) begin
        if (rst) begin
            rx_in_msg <= 1'b0;
            rx_drop   <= 1'b0;
            rx_idx    <= 12'd0;
        end else if (rx_valid) begin
            rx_in_msg <= !rx_last;
            rx_drop   <= rx_drop_now;
            rx_idx    <= (rx_i == 12'hFFF) ? rx_i : rx_i + 12'd1;
            if (!rx_drop_now) begin
                rx_crc   <= crc32_byte(rx_crc_in, rx_in_crc_field ? 8'h00 : rx_data);
                magic_ok <= (rx_first ? 1'b1 : magic_ok) &
                            ((rx_i > 12'd3) || (rx_data == magic_byte(rx_i[1:0])));
                if (rx_i == 12'd4) rq_version <= rx_data;
                if (rx_i == 12'd5) rq_op      <= rx_data;
                if (rx_i == 12'd6) rq_flags   <= rx_data;
                if (rx_i >= 12'd8  && rx_i <= 12'd15) rq_session <= {rq_session[55:0], rx_data};
                if (rx_i >= 12'd16 && rx_i <= 12'd23) rq_seq     <= {rq_seq[55:0], rx_data};
                if (rx_i >= 12'd24 && rx_i <= 12'd25) rq_addr    <= {rq_addr[7:0], rx_data};
                if (rx_i >= 12'd26 && rx_i <= 12'd27) rq_count   <= {rq_count[7:0], rx_data};
                if (rx_i >= 12'd28 && rx_i <= 12'd31) rq_crc     <= {rq_crc[23:0], rx_data};
                if (rx_i >= 12'd32 && rx_i <= 12'd39) rq_payload <= {rq_payload[55:0], rx_data};
                if (rx_last) begin
                    l_len       <= {1'b0, rx_i} + 13'd1;
                    l_err       <= rx_err;
                    l_bcast     <= rx_bcast;
                    l_dst_port  <= rx_dst_port;
                    l_udp_len   <= rx_udp_length;
                    tx_dst_mac  <= rx_src_mac;
                    tx_dst_ip   <= rx_src_ip;
                    tx_dst_port <= rx_src_port;
                end
            end
        end
    end

    wire rx_done = rx_valid && rx_last && !rx_drop_now;

    // ---- session state ----
    reg        sess_valid;
    reg [63:0] session, host_nonce;
    // last_seq: the seq of the cached reply (0 after an OPEN); the next
    // request's seq is last_seq + 1.  has_reply: a reply is cached.
    reg [63:0] last_seq;
    reg        has_reply;
    reg [31:0] own_ip;
    reg [15:0] own_port;
    reg [31:0] last_crc;
    reg [31:0] idle_cnt;
    // Free-running count mixed into new session IDs (the spec's
    // cycle_count, zero-extended): with a random nonce per OPEN, its width
    // only matters when a host reuses a nonce.
    reg [31:0] cycle_cnt;
    wire idle_expired = (idle_cnt >= SESSION_TIMEOUT);
    wire own_match = (tx_dst_ip == own_ip) && (tx_dst_port == own_port);
    assign session_active = sess_valid;

    // Check 7's sequence comparison, as one subtraction.
    wire [64:0] seq_diff   = {1'b0, rq_seq} - {1'b0, last_seq};
    wire        seq_behind = seq_diff[64];                    // rq_seq < last_seq
    wire        seq_same   = (seq_diff[63:0] == 64'd0);
    wire        seq_next   = (seq_diff[63:0] == 64'd1);

    // ---- reply under construction (register-built header) ----
    reg [7:0]  sr_status;
    reg [31:0] sr_crc;
    reg [15:0] sr_sum;
    // A good OPEN reply carries the session; every other reply echoes the
    // request's.
    wire [63:0] sr_session = (rq_op == OP_OPEN && sr_status == ST_OK) ? session : rq_session;
    // ---- cached reply (payload in the RAM) ----
    reg [31:0] c_crc;
    reg [15:0] c_sum;
    reg [8:0]  c_nwords;

    reg [31:0] crc;                 // running CRC of the reply being built
    reg [31:0] sum;                 // running 16-bit word sum, unfolded
    reg [3:0]  b_idx, b_n;
    reg        b_ram;

    reg [15:0] cur_addr;
    reg [8:0]  rem;
    reg [3:0]  wcnt;
    reg [31:0] cap;

    // Reply RAM: payload words of the cached reply.
    reg        ram_we;
    reg [8:0]  ram_waddr, ram_raddr, wptr;
    reg [31:0] ram_wdata;
    wire [31:0] ram_q;

    dpram #(.WIDTH(32), .DEPTH(512)) u_reply_ram (
        .clk_a(clk), .we_a(ram_we), .addr_a(ram_waddr), .din_a(ram_wdata), .dout_a(),
        .clk_b(clk), .addr_b(ram_raddr), .dout_b(ram_q)
    );

    reg        tx_cached;           // 1: cached reply, 0: register-built

    // Header words of a reply, and an OPEN reply's payload.  Word 7 is the
    // CRC field.
    localparam [15:0] MAX_RANGE_W16 = MAX_RANGE_WORDS;
    function [31:0] wq;
        input [3:0] i;
        input       crc_zero;
        begin
            case (i)
                4'd0:  wq = MAGIC;
                4'd1:  wq = {8'h01, rq_op, 8'h01, sr_status};
                4'd2:  wq = sr_session[63:32];
                4'd3:  wq = sr_session[31:0];
                4'd4:  wq = rq_seq[63:32];
                4'd5:  wq = rq_seq[31:0];
                4'd6:  wq = {rq_addr, rq_count};
                4'd7:  wq = crc_zero ? 32'd0 : tx_cached ? c_crc : sr_crc;
                4'd8:  wq = rq_payload[63:32];    // OPEN: nonce echo
                4'd9:  wq = rq_payload[31:0];
                4'd10: wq = {MAX_RANGE_W16, RANGE_LIMIT[15:0]};
                default: wq = 32'd0;              // features
            endcase
        end
    endfunction

    // ---- transmit ----
    reg [8:0]  tx_nwords, tx_idx;
    reg [1:0]  tx_b;
    reg [31:0] tx_word;

    function [31:0] tx_word_at;
        input [8:0] n;
        begin
            if (n >= 9'd8 && tx_cached)
                tx_word_at = ram_q;
            else
                tx_word_at = wq(n[3:0], 1'b0);
        end
    endfunction

    assign tx_valid = (state == S_TX);
    assign tx_data  = (tx_b == 2'd0) ? tx_word[31:24] :
                      (tx_b == 2'd1) ? tx_word[23:16] :
                      (tx_b == 2'd2) ? tx_word[15:8]  : tx_word[7:0];
    assign tx_last  = tx_valid && (tx_b == 2'd3) && (tx_idx == tx_nwords - 9'd1);
    assign tx_len   = {5'd0, tx_nwords, 2'b00};
    assign tx_sum   = tx_cached ? c_sum : sr_sum;

    // Request lengths for check 6.
    reg [12:0] want_len;
    reg        op_known;
    always @(*) begin
        op_known = 1'b1;
        case (rq_op)
            OP_OPEN:       want_len = 13'd40;
            OP_WRITE:      want_len = 13'd36;
            OP_CLOSE, OP_READ, OP_READ_RANGE: want_len = 13'd32;
            default: begin want_len = 13'd0; op_known = 1'b0; end
        endcase
    end

    wire [17:0] range_end = {2'b00, rq_addr} + {rq_count, 2'b00};
    wire        range_bad = (rq_count == 16'd0) || (rq_count > MAX_RANGE_W16) ||
                            (rq_addr[1:0] != 2'b00) || (range_end > {1'b0, RANGE_LIMIT});
    // One CRC and checksum step for both feeds: header words in S_BUILD,
    // read data in S_RD_FEED.
    wire [31:0] feed_word = (state == S_RD_FEED) ? cap : wq(b_idx, 1'b1);
    wire [31:0] crc_next  = crc32_word(crc, feed_word);
    wire [31:0] sum_next  = sum + {16'd0, feed_word[31:16]} + {16'd0, feed_word[15:0]};
    wire [31:0] crc_final = ~crc;
    wire [31:0] sum_final = sum + {16'd0, crc_final[31:16]} + {16'd0, crc_final[15:0]};

    always @(posedge clk) begin
        cycle_cnt <= cycle_cnt + 32'd1;
        ram_we    <= 1'b0;
        reg_rd_en <= 1'b0;
        reg_wr_en <= 1'b0;
        rx_good   <= 1'b0;
        if (sess_valid && !idle_expired)
            idle_cnt <= idle_cnt + 32'd1;

        if (rst) begin
            state      <= S_IDLE;
            sess_valid <= 1'b0;
            cycle_cnt  <= 32'd0;
            idle_cnt   <= 32'd0;
            last_seq   <= 64'd0;
            has_reply  <= 1'b0;
            tx_cached  <= 1'b0;
        end else begin
            case (state)
                S_IDLE:
                    if (rx_done)
                        state <= S_CHK;

                S_CHK: begin
                    if (!l_err && l_dst_port == LISTEN_PORT && !l_bcast &&
                        {1'b0, l_udp_len} == {4'd0, l_len} + 17'd8 &&
                        l_len >= 13'd32 && l_len <= 13'd1472 && magic_ok &&
                        ~rx_crc == rq_crc) begin
                        rx_good <= 1'b1;
                        state   <= S_DEC;
                    end else begin
                        state <= S_IDLE;
                    end
                end

                S_DEC: begin
                    sr_status  <= ST_OK;
                    tx_cached  <= 1'b0;
                    b_idx      <= 4'd0;
                    b_n        <= 4'd8;
                    b_ram      <= 1'b0;
                    crc        <= 32'hFFFF_FFFF;
                    sum        <= 32'd0;
                    if (rq_version != 8'd1) begin
                        sr_status <= ST_BAD_VERSION;
                        state     <= S_BUILD;
                    end else if ((rq_flags & 8'hFD) != 8'd0 ||
                                 (rq_flags[1] && rq_op != OP_OPEN) || !op_known) begin
                        sr_status <= ST_BAD_OPCODE;
                        state     <= S_BUILD;
                    end else if (l_len != want_len) begin
                        sr_status <= ST_BAD_LENGTH;
                        state     <= S_BUILD;
                    end else if (rq_op == OP_OPEN) begin
                        if (rq_addr != 16'd0 || rq_count != 16'd0) begin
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
                        own_ip     <= tx_dst_ip;
                        own_port   <= tx_dst_port;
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
                        else if (seq_same && has_reply) begin
                            if (rq_crc == last_crc) begin
                                tx_cached <= 1'b1;
                                state     <= S_TX0;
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
                            else b_ram <= 1'b1;
                        OP_READ, OP_WRITE:
                            if (rq_count != 16'd1) sr_status <= ST_RANGE;
                            else b_ram <= 1'b1;
                        default:  // OP_READ_RANGE
                            if (range_bad) sr_status <= ST_RANGE;
                            else b_ram <= 1'b1;
                    endcase
                end

                // Feed the header words (CRC field as 0), and an OPEN reply's
                // payload, into the CRC and checksum.
                S_BUILD: begin
                    crc   <= crc_next;
                    sum   <= sum_next;
                    b_idx <= b_idx + 4'd1;
                    if (b_idx == b_n - 4'd1)
                        state <= b_ram ? S_RUN : S_SBFIN;
                end

                S_SBFIN: begin
                    sr_crc    <= crc_final;
                    sr_sum    <= fold16(sum_final);
                    tx_nwords <= {5'd0, b_n};
                    state     <= S_TX0;
                end

                S_RUN: begin
                    cur_addr  <= rq_addr;
                    wptr      <= 9'd0;
                    case (rq_op)
                        OP_READ:       begin rem <= 9'd1;          state <= S_RD_ISS; end
                        OP_READ_RANGE: begin rem <= rq_count[8:0]; state <= S_RD_ISS; end
                        OP_WRITE:      state <= S_WR;
                        default:       state <= S_FIN;   // CLOSE
                    endcase
                end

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
                        state <= S_RD_FEED;
                    end else begin
                        wcnt <= wcnt + 4'd1;
                    end
                end

                S_RD_FEED: begin
                    crc       <= crc_next;
                    sum       <= sum_next;
                    ram_we    <= 1'b1;
                    ram_wdata <= cap;
                    ram_waddr <= wptr;
                    wptr      <= wptr + 9'd1;
                    cur_addr  <= cur_addr + 16'd4;
                    rem       <= rem - 9'd1;
                    state     <= (rem == 9'd1) ? S_FIN : S_RD_ISS;
                end

                S_WR: begin
                    reg_addr  <= rq_addr;
                    reg_wdata <= rq_payload[31:0];   // a 4-byte payload shifts into the low word
                    reg_wr_en <= 1'b1;
                    state     <= S_WR2;
                end

                S_WR2:
                    state <= S_FIN;

                S_FIN: begin
                    c_crc      <= crc_final;
                    c_sum      <= fold16(sum_final);
                    c_nwords   <= (rq_op == OP_READ) ? 9'd9 :
                                  (rq_op == OP_READ_RANGE) ? 9'd8 + rq_count[8:0] : 9'd8;
                    last_crc   <= rq_crc;
                    last_seq   <= rq_seq;
                    has_reply  <= 1'b1;
                    if (rq_op == OP_CLOSE)
                        sess_valid <= 1'b0;
                    tx_cached  <= 1'b1;
                    state      <= S_TX0;
                end

                S_TX0: begin
                    if (tx_cached)
                        tx_nwords <= c_nwords;
                    tx_idx    <= 9'd0;
                    tx_b      <= 2'd0;
                    tx_word   <= tx_word_at(9'd0);
                    ram_raddr <= 9'd0;
                    state     <= S_TX;
                end

                S_TX:
                    if (tx_ready) begin
                        if (tx_b == 2'd3) begin
                            tx_b <= 2'd0;
                            if (tx_idx == tx_nwords - 9'd1) begin
                                state <= S_IDLE;
                            end else begin
                                tx_idx    <= tx_idx + 9'd1;
                                tx_word   <= tx_word_at(tx_idx + 9'd1);
                                ram_raddr <= (tx_idx + 9'd1 >= 9'd8) ? tx_idx - 9'd6 : 9'd0;
                            end
                        end else begin
                            tx_b <= tx_b + 2'd1;
                        end
                    end

                default:
                    state <= S_IDLE;
            endcase
        end
    end

endmodule
