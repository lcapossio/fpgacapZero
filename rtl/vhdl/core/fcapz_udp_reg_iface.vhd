-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_util_pkg.all;

-- VHDL counterpart of rtl/fcapz_udp_reg_iface.v: the UDP register link of
-- docs/specs/udp_register_link.md.  OPEN, CLOSE, READ, WRITE, READ_RANGE,
-- (with PACKED_EN) READ_PACKED, (with BATCH_EN) BATCH and (with STREAM_EN
-- and PACKED_EN) STREAM_READ.  Sessions, strict request ordering and a
-- cache of the last WINDOW replies make each request run at most once; a
-- host can keep up to WINDOW requests in flight, and retry any of them whose
-- reply it lost.
--
-- The adapter sits behind an IPv4/UDP receive parser and in front of a frame
-- builder (fcapz_udp_tx_frame); it builds no Ethernet, IP or UDP headers.
-- The Verilog file describes the ports, the register timing, the three
-- stages and the reply RAM layout; this file follows it block for block.
--
-- SESSION_TIMEOUT is a natural here, so at most 2**31 - 1 clocks.
entity fcapz_udp_reg_iface is
    generic (
        LISTEN_PORT     : natural range 0 to 65535 := 16#FCA0#;
        RD_WAIT         : natural range 0 to 15    := 2;
        MAX_RANGE_WORDS : natural range 1 to 65535 := 360;
        RANGE_LIMIT     : natural range 0 to 131071 := 16#0F000#;
        -- Idle clocks after which another endpoint may OPEN.  5 s at 100 MHz.
        SESSION_TIMEOUT : natural := 500000000;
        -- Requests a host may have in flight: 1, 2, 4 or 8.  Costs 2 KiB of
        -- reply RAM and a 16-word request slot each; reported in the OPEN reply.
        WINDOW          : positive range 1 to 8 := 4;
        -- 1: run READ_PACKED (OPEN reply features bit 8).  0 refuses it.
        PACKED_EN       : natural range 0 to 1 := 1;
        -- 1: run BATCH (features bit 9).  Request slots grow to 64 words.
        BATCH_EN        : natural range 0 to 1 := 1;
        -- 1: run STREAM_READ (features bit 10); needs PACKED_EN.  Adds 1024
        -- words of reply RAM for the two stream buffers.
        STREAM_EN       : natural range 0 to 1 := 1
    );
    port (
        clk            : in  std_logic;
        rst            : in  std_logic;

        -- UDP payload in
        rx_data        : in  std_logic_vector(7 downto 0);
        rx_valid       : in  std_logic;
        rx_last        : in  std_logic;
        rx_err         : in  std_logic;
        rx_bcast       : in  std_logic;
        rx_src_mac     : in  std_logic_vector(47 downto 0);
        rx_src_ip      : in  std_logic_vector(31 downto 0);
        rx_src_port    : in  std_logic_vector(15 downto 0);
        rx_dst_port    : in  std_logic_vector(15 downto 0);
        rx_udp_length  : in  std_logic_vector(15 downto 0);

        -- Reply payload out
        tx_data        : out std_logic_vector(7 downto 0);
        tx_valid       : out std_logic;
        tx_ready       : in  std_logic;
        tx_last        : out std_logic;
        tx_len         : out std_logic_vector(15 downto 0);
        tx_sum         : out std_logic_vector(15 downto 0);
        tx_dst_mac     : out std_logic_vector(47 downto 0);
        tx_dst_ip      : out std_logic_vector(31 downto 0);
        tx_dst_port    : out std_logic_vector(15 downto 0);

        -- Register bus
        reg_wr_en      : out std_logic;
        reg_rd_en      : out std_logic;
        reg_addr       : out std_logic_vector(15 downto 0);
        reg_wdata      : out std_logic_vector(31 downto 0);
        reg_rdata      : in  std_logic_vector(31 downto 0);

        -- Status
        session_active : out std_logic;
        rx_good        : out std_logic   -- pulse: a datagram passed checks 1 to 5
    );
end entity;

architecture rtl of fcapz_udp_reg_iface is
    constant MAGIC : unsigned(31 downto 0) := x"46435A45";  -- "FCZE"

    constant OP_OPEN        : unsigned(7 downto 0) := x"01";
    constant OP_CLOSE       : unsigned(7 downto 0) := x"02";
    constant OP_READ        : unsigned(7 downto 0) := x"10";
    constant OP_WRITE       : unsigned(7 downto 0) := x"11";
    constant OP_READ_RANGE  : unsigned(7 downto 0) := x"12";
    constant OP_BATCH       : unsigned(7 downto 0) := x"13";
    constant OP_READ_PACKED : unsigned(7 downto 0) := x"14";
    constant OP_STREAM_READ : unsigned(7 downto 0) := x"20";

    constant ST_OK           : unsigned(7 downto 0) := x"00";
    constant ST_BAD_VERSION  : unsigned(7 downto 0) := x"01";
    constant ST_BAD_OPCODE   : unsigned(7 downto 0) := x"02";
    constant ST_BAD_LENGTH   : unsigned(7 downto 0) := x"03";
    constant ST_RANGE        : unsigned(7 downto 0) := x"04";
    constant ST_NO_SESSION   : unsigned(7 downto 0) := x"05";
    constant ST_NOT_OWNER    : unsigned(7 downto 0) := x"06";
    constant ST_STALE_SEQ    : unsigned(7 downto 0) := x"07";
    constant ST_FUTURE_SEQ   : unsigned(7 downto 0) := x"08";
    constant ST_SEQ_CONFLICT : unsigned(7 downto 0) := x"09";
    constant ST_BUSY         : unsigned(7 downto 0) := x"0A";

    constant BAT       : boolean := BATCH_EN /= 0;
    constant STR       : boolean := STREAM_EN /= 0 and PACKED_EN /= 0;
    function ext_words(b : boolean) return natural is
    begin
        if b then
            return 1024;
        end if;
        return 0;
    end function;
    constant RAM_DEPTH : positive := WINDOW * 512 + ext_words(STR);
    constant RAM_AW    : positive := fcapz_clog2(RAM_DEPTH);
    constant EXT_BASE  : unsigned(12 downto 0) := to_unsigned(WINDOW * 512, 13);  -- the stream buffers
    -- Request slot: 16 words (the 40 bytes of any other request, then four
    -- words of length and source), or 64 with BATCH_EN (232 bytes, then the
    -- same four words at 58..61).
    function pick(b : boolean; t, f : natural) return natural is
    begin
        if b then
            return t;
        end if;
        return f;
    end function;
    constant RQ_SW    : positive := pick(BAT, 6, 4);
    constant RQ_META  : unsigned(5 downto 0) := to_unsigned(pick(BAT, 58, 10), 6);
    constant RQ_BYTES : natural := pick(BAT, 232, 40);
    -- Slot and queue index mask: WINDOW - 1 in three bits.
    constant WMASK     : unsigned(2 downto 0) := to_unsigned((WINDOW - 1) mod 8, 3);
    constant RQ_DEPTH  : unsigned(4 downto 0) := to_unsigned(WINDOW mod 16, 5);
    constant WINDOW8   : unsigned(7 downto 0) := to_unsigned(WINDOW, 8);
    -- Index width.
    function sw_of(w : positive) return positive is
    begin
        if w > 1 then
            return fcapz_clog2(w);
        end if;
        return 1;
    end function;
    constant SW : positive := sw_of(WINDOW);
    -- A seq this far behind the last committed one (as a 64-bit difference)
    -- or nearer is still in the cache.
    constant SEQ_BACK : unsigned(63 downto 0) :=
        to_unsigned(0, 64) - to_unsigned(WINDOW, 64);
    constant MAX_RANGE_W16 : unsigned(15 downto 0) := to_unsigned(MAX_RANGE_WORDS, 16);
    constant RANGE_LIM17   : unsigned(16 downto 0) := to_unsigned(RANGE_LIMIT, 17);
    constant PORT16        : std_logic_vector(15 downto 0) :=
        std_logic_vector(to_unsigned(LISTEN_PORT, 16));
    constant TIMEOUT32     : unsigned(31 downto 0) := to_unsigned(SESSION_TIMEOUT, 32);

    constant S_IDLE    : unsigned(4 downto 0) := to_unsigned(0, 5);
    constant S_LOAD    : unsigned(4 downto 0) := to_unsigned(1, 5);   -- queued request into the rq_ registers
    constant S_DEC     : unsigned(4 downto 0) := to_unsigned(2, 5);   -- check 6 (and OPEN's addr/count)
    constant S_OPEN    : unsigned(4 downto 0) := to_unsigned(3, 5);
    constant S_SESS    : unsigned(4 downto 0) := to_unsigned(4, 5);   -- check 7
    constant S_RANGE   : unsigned(4 downto 0) := to_unsigned(5, 5);   -- check 8
    constant S_SLOTW   : unsigned(4 downto 0) := to_unsigned(6, 5);   -- wait until the reply slot is not queued
    constant S_BUILD   : unsigned(4 downto 0) := to_unsigned(7, 5);   -- header (and OPEN payload): CRC/sum, RAM
    constant S_RUN     : unsigned(4 downto 0) := to_unsigned(8, 5);
    constant S_RD_ISS  : unsigned(4 downto 0) := to_unsigned(9, 5);
    constant S_RD_WAIT : unsigned(4 downto 0) := to_unsigned(10, 5);
    constant S_RD_FEED : unsigned(4 downto 0) := to_unsigned(11, 5);
    constant S_WR      : unsigned(4 downto 0) := to_unsigned(12, 5);
    constant S_WR2     : unsigned(4 downto 0) := to_unsigned(13, 5);
    constant S_FIN     : unsigned(4 downto 0) := to_unsigned(14, 5);  -- commit a run request
    constant S_META    : unsigned(4 downto 0) := to_unsigned(15, 5);  -- CRC word, length/sum and destination
    constant S_ENQ     : unsigned(4 downto 0) := to_unsigned(16, 5);  -- queue the reply for transmit
    constant S_REMAC   : unsigned(4 downto 0) := to_unsigned(17, 5);  -- replay: wait to rewrite the slot's MAC
    constant S_PK_CHK  : unsigned(4 downto 0) := to_unsigned(18, 5);  -- READ_PACKED's range check
    constant S_PK_BYTE : unsigned(4 downto 0) := to_unsigned(19, 5);  -- one byte of a read word into the packer
    constant S_PK_LAST : unsigned(4 downto 0) := to_unsigned(20, 5);  -- the packer's last, partial word
    constant S_BV_I    : unsigned(4 downto 0) := to_unsigned(21, 5);  -- BATCH check: ask for the next word
    constant S_BV_C    : unsigned(4 downto 0) := to_unsigned(22, 5);  --   and check it
    constant S_BX_I    : unsigned(4 downto 0) := to_unsigned(23, 5);  -- BATCH run: ask for the next op
    constant S_BX_C    : unsigned(4 downto 0) := to_unsigned(24, 5);  --   and start it
    constant S_BX_D0   : unsigned(4 downto 0) := to_unsigned(25, 5);  --   a write: ask for its data word
    constant S_BX_D    : unsigned(4 downto 0) := to_unsigned(26, 5);  --   and write it
    constant S_BX_WG   : unsigned(4 downto 0) := to_unsigned(27, 5);  --   one idle clock after a write
    constant S_ST_PKT  : unsigned(4 downto 0) := to_unsigned(28, 5);  -- STREAM_READ: set up the next packet

    constant T_IDLE : unsigned(1 downto 0) := "00";
    constant T_META : unsigned(1 downto 0) := "01";
    constant T_TX   : unsigned(1 downto 0) := "10";

    -- ---- CRC-32 (IEEE 802.3, reflected, as zlib.crc32) and checksum ----
    function crc32_byte(c : unsigned(31 downto 0); d : std_logic_vector(7 downto 0))
        return unsigned is
        variable r : unsigned(31 downto 0) := c;
    begin
        for k in 0 to 7 loop
            if (r(0) xor d(k)) = '1' then
                r := shift_right(r, 1) xor x"EDB88320";
            else
                r := shift_right(r, 1);
            end if;
        end loop;
        return r;
    end function;

    -- Big-endian: the word's top byte goes first.
    function crc32_word(c : unsigned(31 downto 0); w : std_logic_vector(31 downto 0))
        return unsigned is
    begin
        return crc32_byte(crc32_byte(crc32_byte(crc32_byte(
            c, w(31 downto 24)), w(23 downto 16)), w(15 downto 8)), w(7 downto 0));
    end function;

    function fold16(x : unsigned(31 downto 0)) return unsigned is
        variable t : unsigned(16 downto 0);
    begin
        t := ('0' & x(15 downto 0)) + ('0' & x(31 downto 16));
        return t(15 downto 0) + resize(t(16 downto 16), 16);   -- cannot carry again
    end function;

    function magic_byte(i : unsigned(1 downto 0)) return std_logic_vector is
    begin
        case i is
            when "00"   => return std_logic_vector(MAGIC(31 downto 24));
            when "01"   => return std_logic_vector(MAGIC(23 downto 16));
            when "10"   => return std_logic_vector(MAGIC(15 downto 8));
            when others => return std_logic_vector(MAGIC(7 downto 0));
        end case;
    end function;

    function to_sl(b : boolean) return std_logic is
    begin
        if b then
            return '1';
        end if;
        return '0';
    end function;

    signal state : unsigned(4 downto 0);
    signal ld    : unsigned(3 downto 0);

    -- ================================================================
    -- Receive: datagrams into the request queue
    -- ================================================================
    -- Request slot words: from 0 the datagram's first RQ_BYTES bytes, then
    -- at RQ_META its length, source IP, {source port, MAC[47:32]} and
    -- MAC[31:0].  Without BATCH_EN a slot is small enough for LUT RAM, where
    -- a block RAM would cost more than it holds; with it, block RAM.
    attribute ram_style : string;
    signal rqf_q   : std_logic_vector(31 downto 0);
    signal rq_head : unsigned(2 downto 0);
    signal rq_tail : unsigned(2 downto 0);
    signal rq_cnt  : unsigned(3 downto 0);

    signal rx_in_msg : std_logic;
    signal rx_drop   : std_logic;
    signal rx_idx    : unsigned(11 downto 0);          -- index of the next byte, saturating
    signal rx_crc    : unsigned(31 downto 0);          -- running CRC, crc field as zero
    signal rx_crcf   : std_logic_vector(31 downto 0);  -- the datagram's crc field
    signal rx_w      : std_logic_vector(23 downto 0);  -- bytes of the word being assembled
    signal magic_ok  : std_logic;
    signal rx_cmt    : std_logic;                      -- the clock after a datagram's last byte
    signal rx_hdr_ok : std_logic;                      -- checks 1 to 4, latched with the last byte
    signal rx_good_r : std_logic;

    signal rx_first        : std_logic;
    signal cmt_ok          : std_logic;
    signal rx_i            : unsigned(11 downto 0);
    signal rq_full         : std_logic;
    signal rx_drop_now     : std_logic;
    signal rx_take         : std_logic;
    signal rx_crc_in       : unsigned(31 downto 0);
    signal rx_in_crc_field : std_logic;
    signal rx_len_now      : unsigned(12 downto 0);
    signal rq_tail_i       : unsigned(SW - 1 downto 0);
    signal rq_head_i       : unsigned(SW - 1 downto 0);
    signal rq_pop          : std_logic;

    signal rqf_we : std_logic;
    signal rqf_wa : unsigned(SW + RQ_SW - 1 downto 0);
    signal rqf_wd : std_logic_vector(31 downto 0);

    -- The engine reads word ld while it loads a request (words 10 to 14 of
    -- ld are the slot's four words from RQ_META), and word bw of a batch.
    signal bw      : unsigned(5 downto 0);
    signal ld_word : unsigned(5 downto 0);
    signal rq_word : unsigned(5 downto 0);
    signal rq_ra   : unsigned(SW + RQ_SW - 1 downto 0);
    -- A batch keeps its slot until its reply is queued: its operations are
    -- read from there.
    signal rq_hold  : std_logic;
    signal enq_done : std_logic;

    -- ================================================================
    -- Request engine
    -- ================================================================
    signal rq_version  : unsigned(7 downto 0);
    signal rq_op       : unsigned(7 downto 0);
    signal rq_flags    : unsigned(7 downto 0);
    signal rq_status   : unsigned(7 downto 0);
    signal rq_session  : unsigned(63 downto 0);
    signal rq_seq      : unsigned(63 downto 0);
    signal rq_payload  : unsigned(63 downto 0);
    signal rq_addr     : unsigned(15 downto 0);
    signal rq_count    : unsigned(15 downto 0);
    signal rq_crc      : std_logic_vector(31 downto 0);
    signal rq_len      : unsigned(12 downto 0);
    signal rq_src_mac  : std_logic_vector(47 downto 0);
    signal rq_src_ip   : std_logic_vector(31 downto 0);
    signal rq_src_port : std_logic_vector(15 downto 0);

    -- ---- session state ----
    signal sess_valid : std_logic;
    signal session    : unsigned(63 downto 0);
    signal host_nonce : unsigned(63 downto 0);
    -- last_seq: the seq of the newest cached reply (0 after an OPEN); the
    -- next request's seq is last_seq + 1.  has_reply: a reply is cached.
    signal last_seq  : unsigned(63 downto 0);
    signal has_reply : std_logic;
    signal own_ip    : std_logic_vector(31 downto 0);
    signal own_port  : std_logic_vector(15 downto 0);
    type slot_crc_t is array (0 to WINDOW - 1) of std_logic_vector(31 downto 0);
    signal slot_crc  : slot_crc_t;                   -- request CRC of each cached reply
    signal idle_cnt  : unsigned(31 downto 0);
    -- Free-running count mixed into new session IDs (the spec's
    -- cycle_count, zero-extended): with a random nonce per OPEN, its width
    -- only matters when a host reuses a nonce.
    signal cycle_cnt    : unsigned(31 downto 0);
    signal idle_expired : std_logic;
    signal own_match    : std_logic;

    -- Check 7's sequence comparison, as one subtraction.  Every seq from 1
    -- to last_seq ran in this session, so one within WINDOW of last_seq is
    -- in its slot.
    signal seq_diff   : unsigned(64 downto 0);
    signal seq_behind : std_logic;   -- rq_seq < last_seq
    signal seq_same   : std_logic;
    signal seq_next   : std_logic;   -- never 0 after a wrap
    signal seq_in_win : std_logic;   -- behind by < WINDOW
    signal seq_cached : std_logic;
    signal slot       : unsigned(2 downto 0);
    signal slot_i     : unsigned(SW - 1 downto 0);

    -- ---- reply under construction ----
    signal sr_status  : unsigned(7 downto 0);
    -- A good OPEN reply carries the session; every other reply echoes the
    -- request's.
    signal sr_session : unsigned(63 downto 0);
    signal crc        : unsigned(31 downto 0);   -- running CRC of the reply being built
    signal sum        : unsigned(31 downto 0);   -- running 16-bit word sum, unfolded
    signal b_idx      : unsigned(3 downto 0);
    signal b_n        : unsigned(3 downto 0);
    signal b_ram      : std_logic;               -- 1: a run request, into its reply slot
    signal b_ext      : std_logic;               -- 1: a stream packet, into a stream buffer
    signal b_exti     : std_logic;               --    which one
    signal mc         : unsigned(2 downto 0);
    signal scr_ptr    : unsigned(2 downto 0);    -- next scratch area
    signal enq_scr    : std_logic;               -- the reply to queue: scratch area, slot
    signal enq_ext    : std_logic;               -- or stream buffer
    signal enq_idx    : unsigned(2 downto 0);
    -- Header word 6 of the reply: the request's addr and count, or a
    -- stream packet's.
    signal h_addr     : unsigned(15 downto 0);
    signal h_count    : unsigned(15 downto 0);

    signal cur_addr : unsigned(15 downto 0);
    signal rem_w    : unsigned(10 downto 0);     -- words left to read
    signal wptr     : unsigned(8 downto 0);
    signal wcnt     : unsigned(3 downto 0);
    signal cap      : std_logic_vector(31 downto 0);

    -- ---- BATCH ----
    -- Payload words from 8 on: an op word {kind, 8'd0, addr} (kind READ or
    -- WRITE), and after a WRITE its data word.  Checked whole (S_BV_*)
    -- before the first op runs (S_BX_*).
    signal bt_end   : unsigned(5 downto 0);      -- words of the request
    signal bt_ops   : unsigned(5 downto 0);
    signal bt_data  : std_logic;
    signal bt_bad   : std_logic;
    signal bt_waddr : unsigned(15 downto 0);

    -- ---- STREAM_READ ----
    -- Payload: the READ_PACKED word, then {16'd0, samples per packet}.
    signal st_per  : unsigned(10 downto 0);
    signal st_rem  : unsigned(15 downto 0);      -- samples not yet in a packet
    signal pkt_rem : unsigned(10 downto 0);      -- samples left in this packet
    signal st_x    : std_logic;                  -- the stream buffer for the next packet
    signal st_fin  : std_logic;                  -- the last packet
    signal st_n    : unsigned(15 downto 0);

    -- ---- READ_PACKED ----
    -- Payload word: {16'd0, words per sample (1..16), bytes of its last word
    -- (1..4)}.  Each read word sends its low pk_nb bytes, top byte first;
    -- pk_acc holds the bytes of the payload word being filled.
    signal pk_w8    : unsigned(7 downto 0);
    signal pk_l8    : unsigned(7 downto 0);
    signal pk_sb    : unsigned(6 downto 0);      -- bytes/sample
    signal pk_w     : unsigned(4 downto 0);      -- words per sample
    signal pk_l     : unsigned(2 downto 0);      -- bytes of a sample's last word
    signal pk_wi    : unsigned(4 downto 0);      -- word of the sample being read
    signal pk_nb    : unsigned(2 downto 0);      -- bytes of cap still to pack
    signal pk_bc    : unsigned(1 downto 0);      -- bytes in pk_acc
    signal pk_acc   : std_logic_vector(23 downto 0);
    signal pk_bad   : std_logic;
    signal pk_bytes : unsigned(17 downto 0);     -- payload bytes (of a packet) before padding
    signal pk_words : unsigned(20 downto 0);     -- words to read (in the whole stream)
    signal pk_pw    : unsigned(8 downto 0);      -- payload words
    signal pk_byte  : std_logic_vector(7 downto 0);
    signal pk_full  : std_logic_vector(31 downto 0);
    signal pk_tail  : std_logic_vector(31 downto 0);
    signal pk_end   : unsigned(23 downto 0);
    signal pk_st    : std_logic;
    -- Multiplier inputs: READ_PACKED's count for both products; a stream's
    -- samples per packet for the bytes and its whole count for the words.
    signal pk_mb    : unsigned(10 downto 0);
    signal pk_mw    : unsigned(15 downto 0);
    -- Whether the word just read is the last of this reply.
    signal pk_samp_end : std_logic;
    signal pk_lastw    : std_logic;
    -- After it: a stream packet that is not the last goes out uncommitted.
    signal pk_next     : unsigned(4 downto 0);

    -- Where this reply's words go, and its four trailing words.
    signal wbase  : unsigned(12 downto 0);
    signal wmeta  : unsigned(12 downto 0);
    signal nwords : unsigned(8 downto 0);

    -- ---- reply RAM ----
    signal ram_we    : std_logic;
    signal ram_waddr : unsigned(12 downto 0);
    signal ram_raddr : unsigned(12 downto 0);
    signal ram_wdata : std_logic_vector(31 downto 0);
    signal ram_q     : std_logic_vector(31 downto 0);

    -- ---- transmit queue: {scratch, slot or area} per reply ----
    signal tstate   : unsigned(1 downto 0);      -- the transmitter, below
    type desc_mem_t is array (0 to 3) of std_logic_vector(4 downto 0);  -- {stream buffer, scratch, index}
    signal desc_mem : desc_mem_t;
    signal desc_wp  : unsigned(1 downto 0);
    signal desc_rp  : unsigned(1 downto 0);
    signal desc_cnt : unsigned(2 downto 0);
    type slot_pend_t is array (0 to WINDOW - 1) of unsigned(2 downto 0);
    signal slot_pend : slot_pend_t;              -- queued or sending replies per slot
    type ext_pend_t is array (0 to 1) of unsigned(2 downto 0);
    signal ext_pend  : ext_pend_t;               -- and per stream buffer
    signal desc_full : std_logic;

    -- Request lengths for check 6.
    signal want_len : unsigned(12 downto 0);
    signal op_known : std_logic;
    signal len_ok   : std_logic;

    signal range_end : unsigned(17 downto 0);
    signal range_bad : std_logic;
    signal wq_b      : std_logic_vector(31 downto 0);   -- header word b_idx
    signal feed_word : std_logic_vector(31 downto 0);
    signal crc_next  : unsigned(31 downto 0);
    signal sum_next  : unsigned(31 downto 0);
    signal crc_final : unsigned(31 downto 0);
    signal sum_final : unsigned(31 downto 0);

    signal reg_wr_en_r : std_logic;
    signal reg_rd_en_r : std_logic;
    signal reg_addr_r  : unsigned(15 downto 0);
    signal reg_wdata_r : std_logic_vector(31 downto 0);

    -- ================================================================
    -- Transmit
    -- ================================================================
    signal tm          : unsigned(2 downto 0);
    signal t_scr       : std_logic;
    signal t_ext       : std_logic;
    signal t_idx       : unsigned(2 downto 0);
    signal t_base      : unsigned(12 downto 0);
    signal tx_nwords   : unsigned(8 downto 0);
    signal tx_idx      : unsigned(8 downto 0);
    signal tx_b        : unsigned(1 downto 0);
    signal tx_word     : std_logic_vector(31 downto 0);
    signal tx_sum_r    : std_logic_vector(15 downto 0);
    signal tx_dst_mac_r  : std_logic_vector(47 downto 0);
    signal tx_dst_ip_r   : std_logic_vector(31 downto 0);
    signal tx_dst_port_r : std_logic_vector(15 downto 0);

    signal desc_head : std_logic_vector(4 downto 0);
    signal desc_base : unsigned(12 downto 0);
    signal t_meta_a    : unsigned(12 downto 0);
    signal desc_push : std_logic;
    signal desc_pop  : std_logic;
    signal tx_valid_i : std_logic;
    signal tx_last_i  : std_logic;
    signal pend_dec  : std_logic;
    signal pend_inc  : std_logic;
    signal ext_dec   : std_logic;
    signal ext_inc   : std_logic;
begin
    assert WINDOW = 1 or WINDOW = 2 or WINDOW = 4 or WINDOW = 8
        report "WINDOW must be 1, 2, 4 or 8" severity failure;

    -- ================================================================
    -- Receive
    -- ================================================================
    rx_first <= not rx_in_msg;
    cmt_ok   <= rx_cmt and rx_hdr_ok and to_sl(std_logic_vector(not rx_crc) = rx_crcf);
    rx_i     <= (others => '0') when rx_first = '1' else rx_idx;
    -- Counts a datagram being committed, so its slot is never taken.  A
    -- datagram that fails its checks holds no slot, so one right behind it
    -- still gets in.
    rq_full  <= to_sl(resize(rq_cnt, 5) + unsigned'("0000" & cmt_ok) >= RQ_DEPTH);
    rx_drop_now <= rq_full when rx_first = '1' else rx_drop;
    rx_take  <= rx_valid and not rx_drop_now;
    rx_crc_in <= x"FFFFFFFF" when rx_first = '1' else rx_crc;
    rx_in_crc_field <= to_sl(rx_i >= 28 and rx_i <= 31);
    rx_len_now <= resize(rx_i, 13) + 1;
    rq_tail_i <= rq_tail(SW - 1 downto 0) and WMASK(SW - 1 downto 0);
    rq_head_i <= rq_head(SW - 1 downto 0) and WMASK(SW - 1 downto 0);
    rq_pop    <= to_sl((state = S_LOAD and ld = 14 and not (BAT and rq_op = OP_BATCH)) or
                       (enq_done = '1' and rq_hold = '1'));

    -- Writes go to the tail slot, which only a commit moves, and a commit
    -- happens only after the last byte of the datagram before.  Byte 0 never
    -- writes, so a commit and a new datagram's first byte never collide.
    process (all)
    begin
        rqf_we <= '0';
        rqf_wa <= rq_tail_i & RQ_META(RQ_SW - 1 downto 0);
        rqf_wd <= x"00000" & std_logic_vector(rx_idx);
        if cmt_ok = '1' then
            rqf_we <= '1';
        elsif rx_take = '1' then
            if rx_i < RQ_BYTES and rx_i(1 downto 0) = "11" then
                rqf_we <= '1';
                rqf_wa <= rq_tail_i & rx_i(RQ_SW + 1 downto 2);
                rqf_wd <= rx_w & rx_data;
            elsif rx_i = 4 then
                rqf_we <= '1';
                rqf_wa <= rq_tail_i & (RQ_META(RQ_SW - 1 downto 0) + 1);
                rqf_wd <= rx_src_ip;
            elsif rx_i = 5 then
                rqf_we <= '1';
                rqf_wa <= rq_tail_i & (RQ_META(RQ_SW - 1 downto 0) + 2);
                rqf_wd <= rx_src_port & rx_src_mac(47 downto 32);
            elsif rx_i = 6 then
                rqf_we <= '1';
                rqf_wa <= rq_tail_i & (RQ_META(RQ_SW - 1 downto 0) + 3);
                rqf_wd <= rx_src_mac(31 downto 0);
            end if;
        end if;
    end process;

    ld_word <= resize(ld, 6) when ld < 10 else RQ_META + resize(ld, 6) - 10;
    rq_word <= bw when BAT and state /= S_LOAD else ld_word;
    rq_ra   <= rq_head_i & rq_word(RQ_SW - 1 downto 0);

    g_rq_bram : if BAT generate
        type rq_mem_t is array (0 to WINDOW * 64 - 1) of std_logic_vector(31 downto 0);
        signal rq_mem : rq_mem_t;
    begin
        process (clk)
        begin
            if rising_edge(clk) then
                if rqf_we = '1' then
                    rq_mem(to_integer(rqf_wa)) <= rqf_wd;
                end if;
                rqf_q <= rq_mem(to_integer(rq_ra));
            end if;
        end process;
    end generate;

    g_rq_lutram : if not BAT generate
        type rq_mem_t is array (0 to WINDOW * 16 - 1) of std_logic_vector(31 downto 0);
        signal rq_mem : rq_mem_t;
        attribute ram_style of rq_mem : signal is "distributed";
    begin
        process (clk)
        begin
            if rising_edge(clk) then
                if rqf_we = '1' then
                    rq_mem(to_integer(rqf_wa)) <= rqf_wd;
                end if;
                rqf_q <= rq_mem(to_integer(rq_ra));
            end if;
        end process;
    end generate;

    process (clk)
    begin
        if rising_edge(clk) then
            rx_good_r <= '0';
            if rst = '1' then
                rx_in_msg <= '0';
                rx_drop   <= '0';
                rx_idx    <= (others => '0');
                rx_cmt    <= '0';
                rq_head   <= (others => '0');
                rq_tail   <= (others => '0');
                rq_cnt    <= (others => '0');
            else
                rx_cmt <= '0';
                if cmt_ok = '1' then
                    rx_good_r <= '1';
                    rq_tail <= (rq_tail + 1) and WMASK;
                end if;
                if rq_pop = '1' then
                    rq_head <= (rq_head + 1) and WMASK;
                end if;
                rq_cnt <= rq_cnt + unsigned'("000" & cmt_ok) - unsigned'("000" & rq_pop);
                if rx_valid = '1' then
                    rx_in_msg <= not rx_last;
                    rx_drop   <= rx_drop_now;
                    if rx_i = x"FFF" then
                        rx_idx <= rx_i;
                    else
                        rx_idx <= rx_i + 1;
                    end if;
                    if rx_drop_now = '0' then
                        if rx_in_crc_field = '1' then
                            rx_crc <= crc32_byte(rx_crc_in, x"00");
                        else
                            rx_crc <= crc32_byte(rx_crc_in, rx_data);
                        end if;
                        magic_ok <= (rx_first or magic_ok) and
                                    to_sl(rx_i > 3 or rx_data = magic_byte(rx_i(1 downto 0)));
                        rx_w     <= rx_w(15 downto 0) & rx_data;
                        if rx_in_crc_field = '1' then
                            rx_crcf <= rx_crcf(23 downto 0) & rx_data;
                        end if;
                        if rx_last = '1' then
                            rx_cmt    <= '1';
                            rx_hdr_ok <= to_sl(rx_err = '0' and rx_dst_port = PORT16 and
                                               rx_bcast = '0' and
                                               resize(unsigned(rx_udp_length), 17) =
                                                   resize(rx_len_now, 17) + 8 and
                                               rx_len_now >= 32 and rx_len_now <= 1472 and
                                               magic_ok = '1');
                        end if;
                    end if;
                end if;
            end if;
        end if;
    end process;

    rx_good <= rx_good_r;

    -- ================================================================
    -- Request engine
    -- ================================================================
    idle_expired <= to_sl(idle_cnt >= TIMEOUT32);
    own_match    <= to_sl(rq_src_ip = own_ip and rq_src_port = own_port);
    session_active <= sess_valid;

    seq_diff   <= ('0' & rq_seq) - ('0' & last_seq);
    seq_behind <= seq_diff(64);
    seq_same   <= to_sl(seq_diff(63 downto 0) = 0);
    seq_next   <= to_sl(seq_diff = 1);
    g_seq_win : if WINDOW > 1 generate
        seq_in_win <= to_sl(seq_diff(63 downto 0) > SEQ_BACK);
    else generate
        seq_in_win <= '0';
    end generate;
    seq_cached <= has_reply and (seq_same or
                  (seq_behind and to_sl(rq_seq /= 0) and seq_in_win));
    slot   <= rq_seq(2 downto 0) and WMASK;
    slot_i <= slot(SW - 1 downto 0);

    sr_session <= session when rq_op = OP_OPEN and sr_status = ST_OK else rq_session;

    pk_w8   <= rq_payload(47 downto 40);
    pk_l8   <= rq_payload(39 downto 32);
    pk_sb   <= ((pk_w8(4 downto 0) - 1) & "00") + resize(pk_l8(2 downto 0), 7);
    pk_byte <= cap(31 downto 24) when pk_nb = 4 else
               cap(23 downto 16) when pk_nb = 3 else
               cap(15 downto 8)  when pk_nb = 2 else cap(7 downto 0);
    pk_full <= pk_acc & pk_byte;
    pk_tail <= pk_acc(7 downto 0) & x"000000" when pk_bc = 1 else
               pk_acc(15 downto 0) & x"0000" when pk_bc = 2 else pk_acc & x"00";
    pk_end  <= resize(rq_addr, 24) + ('0' & pk_words & "00");
    pk_st   <= to_sl(STR and rq_op = OP_STREAM_READ);
    pk_mb   <= st_per when pk_st = '1' else rq_count(10 downto 0);
    pk_mw   <= rq_count when pk_st = '1' else resize(rq_count(10 downto 0), 16);
    pk_samp_end <= to_sl(pk_wi = pk_w - 1);
    pk_lastw    <= (pk_samp_end and to_sl(pkt_rem = 1)) when pk_st = '1' else to_sl(rem_w = 1);
    pk_next     <= S_META when b_ext = '1' else S_FIN;

    bt_end <= rq_len(7 downto 2);
    st_per <= rq_payload(10 downto 0);
    st_fin <= to_sl(st_rem <= resize(st_per, 16));
    st_n   <= st_rem when st_fin = '1' else resize(st_per, 16);

    wbase  <= EXT_BASE + unsigned'("000" & b_exti & "000000000") when b_ext = '1' else
              '0' & slot & to_unsigned(0, 9) when b_ram = '1' else
              "000011" & scr_ptr & "0000";
    wmeta  <= wbase + 376 when b_ram = '1' or b_ext = '1' else wbase + 12;
    nwords <= resize(b_n, 9) when b_ram = '0' and b_ext = '0' else
              to_unsigned(9, 9) when rq_op = OP_READ else
              8 + rq_count(8 downto 0) when rq_op = OP_READ_RANGE else
              8 + pk_pw when rq_op = OP_READ_PACKED else
              8 + wptr when rq_op = OP_BATCH or rq_op = OP_STREAM_READ else to_unsigned(8, 9);

    u_reply_ram : entity work.dpram
        generic map (WIDTH => 32, DEPTH => RAM_DEPTH)
        port map (
            clk_a  => clk,
            we_a   => ram_we,
            addr_a => std_logic_vector(ram_waddr(RAM_AW - 1 downto 0)),
            din_a  => ram_wdata,
            dout_a => open,
            clk_b  => clk,
            addr_b => std_logic_vector(ram_raddr(RAM_AW - 1 downto 0)),
            dout_b => ram_q
        );

    desc_full <= to_sl(desc_cnt = 4);

    -- Header words of a reply, and an OPEN reply's payload.  Word 7 is the
    -- CRC field.
    process (all)
    begin
        case to_integer(b_idx) is
            when 0  => wq_b <= std_logic_vector(MAGIC);
            when 1  => wq_b <= x"01" & std_logic_vector(rq_op) & x"01" & std_logic_vector(sr_status);
            when 2  => wq_b <= std_logic_vector(sr_session(63 downto 32));
            when 3  => wq_b <= std_logic_vector(sr_session(31 downto 0));
            when 4  => wq_b <= std_logic_vector(rq_seq(63 downto 32));
            when 5  => wq_b <= std_logic_vector(rq_seq(31 downto 0));
            when 6  => wq_b <= std_logic_vector(unsigned'(h_addr & h_count));
            when 7  => wq_b <= (others => '0');                          -- CRC, written last
            when 8  => wq_b <= std_logic_vector(rq_payload(63 downto 32));  -- OPEN: nonce echo
            when 9  => wq_b <= std_logic_vector(rq_payload(31 downto 0));
            when 10 => wq_b <= std_logic_vector(unsigned'(MAX_RANGE_W16 & RANGE_LIM17(15 downto 0)));
            -- features: STREAM_READ, BATCH, READ_PACKED, the window
            when others =>
                wq_b <= x"00000" & '0' & to_sl(STR) & to_sl(BAT) & to_sl(PACKED_EN /= 0) &
                        std_logic_vector(WINDOW8);
        end case;
    end process;

    process (all)
    begin
        op_known <= '1';
        case rq_op is
            when OP_OPEN  => want_len <= to_unsigned(40, 13);
            when OP_WRITE => want_len <= to_unsigned(36, 13);
            when OP_CLOSE | OP_READ | OP_READ_RANGE => want_len <= to_unsigned(32, 13);
            when OP_READ_PACKED =>
                want_len <= to_unsigned(36, 13);
                op_known <= to_sl(PACKED_EN /= 0);
            when OP_STREAM_READ =>
                want_len <= to_unsigned(40, 13);
                op_known <= to_sl(STR);
            when OP_BATCH =>           -- any whole number of words, 1 to 50
                want_len <= (others => '0');
                op_known <= to_sl(BAT);
            when others =>
                want_len <= (others => '0');
                op_known <= '0';
        end case;
    end process;
    len_ok <= to_sl(rq_len >= 36 and rq_len <= RQ_BYTES and rq_len(1 downto 0) = "00")
                  when rq_op = OP_BATCH else to_sl(rq_len = want_len);

    range_end <= ("00" & rq_addr) + (rq_count & "00");
    range_bad <= to_sl(rq_count = 0 or rq_count > MAX_RANGE_W16 or
                       rq_addr(1 downto 0) /= "00" or range_end > ('0' & RANGE_LIM17));
    -- One CRC and checksum step for both feeds: header words in S_BUILD,
    -- read data in S_RD_FEED.
    feed_word <= cap when state = S_RD_FEED else
                 pk_full when state = S_PK_BYTE else
                 pk_tail when state = S_PK_LAST else wq_b;
    crc_next  <= crc32_word(crc, feed_word);
    sum_next  <= sum + resize(unsigned(feed_word(31 downto 16)), 32) +
                 resize(unsigned(feed_word(15 downto 0)), 32);
    crc_final <= not crc;
    sum_final <= sum + resize(crc_final(31 downto 16), 32) + resize(crc_final(15 downto 0), 32);

    process (clk)
    begin
        if rising_edge(clk) then
            cycle_cnt   <= cycle_cnt + 1;
            ram_we      <= '0';
            reg_rd_en_r <= '0';
            reg_wr_en_r <= '0';
            if sess_valid = '1' and idle_expired = '0' then
                idle_cnt <= idle_cnt + 1;
            end if;

            if rst = '1' then
                state      <= S_IDLE;
                sess_valid <= '0';
                cycle_cnt  <= (others => '0');
                idle_cnt   <= (others => '0');
                last_seq   <= (others => '0');
                has_reply  <= '0';
                scr_ptr    <= (others => '0');
                rq_hold    <= '0';
                bw         <= (others => '0');
                st_rem     <= (others => '0');
            else
                if rq_pop = '1' and state /= S_LOAD then
                    rq_hold <= '0';
                end if;
                case state is
                    when S_IDLE =>
                        if rq_cnt /= 0 then
                            ld    <= to_unsigned(1, 4);
                            state <= S_LOAD;
                        end if;

                    -- Word ld is read this clock; word ld-1 arrives.
                    when S_LOAD =>
                        ld <= ld + 1;
                        case to_integer(ld) is
                            when 2 =>
                                rq_version <= unsigned(rqf_q(31 downto 24));
                                rq_op      <= unsigned(rqf_q(23 downto 16));
                                rq_flags   <= unsigned(rqf_q(15 downto 8));
                                rq_status  <= unsigned(rqf_q(7 downto 0));
                            when 3  => rq_session(63 downto 32) <= unsigned(rqf_q);
                            when 4  => rq_session(31 downto 0)  <= unsigned(rqf_q);
                            when 5  => rq_seq(63 downto 32)     <= unsigned(rqf_q);
                            when 6  => rq_seq(31 downto 0)      <= unsigned(rqf_q);
                            when 7 =>
                                rq_addr  <= unsigned(rqf_q(31 downto 16));
                                rq_count <= unsigned(rqf_q(15 downto 0));
                            when 8  => rq_crc                   <= rqf_q;
                            when 9  => rq_payload(63 downto 32) <= unsigned(rqf_q);
                            when 10 => rq_payload(31 downto 0)  <= unsigned(rqf_q);
                            when 11 => rq_len                   <= unsigned(rqf_q(12 downto 0));
                            when 12 => rq_src_ip                <= rqf_q;
                            when 13 =>
                                rq_src_port             <= rqf_q(31 downto 16);
                                rq_src_mac(47 downto 32) <= rqf_q(15 downto 0);
                            when 14 =>
                                rq_src_mac(31 downto 0) <= rqf_q;
                                rq_hold                 <= to_sl(BAT and rq_op = OP_BATCH);
                                state                   <= S_DEC;
                            when others => null;
                        end case;

                    when S_DEC =>
                        sr_status <= ST_OK;
                        b_idx     <= (others => '0');
                        b_n       <= to_unsigned(8, 4);
                        b_ram     <= '0';
                        b_ext     <= '0';
                        h_addr    <= rq_addr;
                        h_count   <= rq_count;
                        mc        <= (others => '0');
                        crc       <= x"FFFFFFFF";
                        sum       <= (others => '0');
                        if rq_version /= 1 then
                            sr_status <= ST_BAD_VERSION;
                            state     <= S_BUILD;
                        elsif (rq_flags and x"FD") /= 0 or rq_status /= 0 or
                              (rq_flags(1) = '1' and rq_op /= OP_OPEN) or op_known = '0' then
                            sr_status <= ST_BAD_OPCODE;
                            state     <= S_BUILD;
                        elsif len_ok = '0' then
                            sr_status <= ST_BAD_LENGTH;
                            state     <= S_BUILD;
                        elsif rq_op = OP_OPEN then
                            if rq_addr /= 0 or rq_count /= 0 or
                               rq_session /= 0 or rq_seq /= 0 then
                                sr_status <= ST_RANGE;
                                state     <= S_BUILD;
                            else
                                state <= S_OPEN;
                            end if;
                        else
                            state <= S_SESS;
                        end if;

                    when S_OPEN =>
                        state <= S_BUILD;
                        if sess_valid = '1' and own_match = '1' and rq_payload = host_nonce then
                            b_n <= to_unsigned(12, 4);       -- replay the OPEN reply
                        elsif sess_valid = '0' or idle_expired = '1' or rq_flags(1) = '1' then
                            session    <= resize(cycle_cnt, 64) xor rq_payload;
                            sess_valid <= '1';
                            own_ip     <= rq_src_ip;
                            own_port   <= rq_src_port;
                            host_nonce <= rq_payload;
                            last_seq   <= (others => '0');
                            has_reply  <= '0';
                            idle_cnt   <= (others => '0');
                            b_n        <= to_unsigned(12, 4);
                        else
                            sr_status <= ST_BUSY;
                        end if;

                    when S_SESS =>
                        state <= S_BUILD;
                        if sess_valid = '0' or rq_session /= session then
                            sr_status <= ST_NO_SESSION;
                        elsif own_match = '0' then
                            sr_status <= ST_NOT_OWNER;
                        else
                            idle_cnt <= (others => '0');
                            if seq_next = '1' then
                                state <= S_RANGE;
                            elsif seq_cached = '1' then
                                if rq_crc = slot_crc(to_integer(slot_i)) then
                                    -- Replay the cached reply, sent to the MAC
                                    -- the retry came from: S_META's last two
                                    -- words, then S_ENQ.  (The IP and port are
                                    -- the owner's, as for the reply cached.)
                                    b_ram <= '1';
                                    mc    <= to_unsigned(3, 3);
                                    state <= S_REMAC;
                                else
                                    sr_status <= ST_SEQ_CONFLICT;
                                end if;
                            elsif seq_behind = '0' and seq_same = '0' then
                                sr_status <= ST_FUTURE_SEQ;     -- rq_seq > last_seq + 1
                            else
                                sr_status <= ST_STALE_SEQ;
                            end if;
                        end if;

                    when S_RANGE =>
                        state <= S_BUILD;
                        if rq_op = OP_CLOSE then
                            if rq_addr /= 0 or rq_count /= 0 then
                                sr_status <= ST_RANGE;
                            else
                                b_ram <= '1';
                                state <= S_SLOTW;
                            end if;
                        elsif rq_op = OP_READ or rq_op = OP_WRITE then
                            if rq_count /= 1 then
                                sr_status <= ST_RANGE;
                            else
                                b_ram <= '1';
                                state <= S_SLOTW;
                            end if;
                        elsif rq_op = OP_READ_PACKED or rq_op = OP_STREAM_READ then
                            -- Products of an 11-bit count (for a stream, its
                            -- samples per packet): a larger one is refused
                            -- anyway (at least a byte per sample).
                            pk_w     <= pk_w8(4 downto 0);
                            pk_l     <= pk_l8(2 downto 0);
                            if pk_st = '1' then
                                pk_bad <= to_sl(rq_payload(63 downto 48) /= 0 or
                                                pk_w8 = 0 or pk_w8 > 16 or
                                                pk_l8 = 0 or pk_l8 > 4 or
                                                rq_count = 0 or rq_addr(1 downto 0) /= "00" or
                                                rq_payload(31 downto 11) /= 0 or
                                                rq_payload(10 downto 0) = 0);
                            else
                                pk_bad <= to_sl(rq_payload(63 downto 48) /= 0 or
                                                pk_w8 = 0 or pk_w8 > 16 or
                                                pk_l8 = 0 or pk_l8 > 4 or
                                                rq_count = 0 or rq_addr(1 downto 0) /= "00" or
                                                rq_count(15 downto 11) /= 0);
                            end if;
                            pk_bytes <= pk_mb * pk_sb;
                            pk_words <= pk_mw * pk_w8(4 downto 0);
                            state    <= S_PK_CHK;
                        elsif rq_op = OP_BATCH then
                            bw      <= to_unsigned(8, 6);
                            bt_ops  <= (others => '0');
                            bt_data <= '0';
                            bt_bad  <= to_sl(rq_addr /= 0);
                            state   <= S_BV_I;
                        else  -- OP_READ_RANGE
                            if range_bad = '1' then
                                sr_status <= ST_RANGE;
                            else
                                b_ram <= '1';
                                state <= S_SLOTW;
                            end if;
                        end if;

                    when S_PK_CHK =>
                        if pk_bytes(1 downto 0) /= "00" then
                            pk_pw <= pk_bytes(10 downto 2) + 1;
                        else
                            pk_pw <= pk_bytes(10 downto 2);
                        end if;
                        if pk_bad = '1' or pk_end > resize(RANGE_LIM17, 24) or
                           pk_bytes > (MAX_RANGE_W16 & "00") then
                            sr_status <= ST_RANGE;
                            state     <= S_BUILD;
                        elsif pk_st = '1' then
                            st_rem   <= rq_count;
                            st_x     <= '0';
                            cur_addr <= rq_addr;
                            state    <= S_ST_PKT;
                        else
                            b_ram <= '1';
                            state <= S_SLOTW;
                        end if;

                    -- The next packet of a stream: its samples, and where it is
                    -- built (the last in the reply slot, where it stays as the
                    -- cached reply; the others in the stream buffers in turn).
                    when S_ST_PKT =>
                        h_addr  <= cur_addr;
                        h_count <= st_n;
                        pkt_rem <= st_n(10 downto 0);
                        st_rem  <= st_rem - st_n;
                        b_ram   <= st_fin;
                        b_ext   <= not st_fin;
                        b_exti  <= st_x;
                        if st_fin = '0' then
                            st_x <= not st_x;
                        end if;
                        b_idx   <= (others => '0');
                        mc      <= (others => '0');
                        crc     <= x"FFFFFFFF";
                        sum     <= (others => '0');
                        state   <= S_SLOTW;

                    -- BATCH check: every op word has a known kind and a zero
                    -- reserved byte, every WRITE its data word, and there are
                    -- count ops.  Word bw is read in S_BV_I, checked in S_BV_C.
                    when S_BV_I =>
                        if bw = bt_end then
                            if bt_bad = '1' or bt_data = '1' or resize(bt_ops, 16) /= rq_count then
                                sr_status <= ST_RANGE;
                                state     <= S_BUILD;
                            else
                                b_ram <= '1';
                                state <= S_SLOTW;
                            end if;
                        else
                            state <= S_BV_C;
                        end if;

                    when S_BV_C =>
                        bw    <= bw + 1;
                        state <= S_BV_I;
                        if bt_data = '1' then
                            bt_data <= '0';
                        else
                            bt_ops <= bt_ops + 1;
                            if rqf_q(23 downto 16) /= x"00" or
                               (unsigned(rqf_q(31 downto 24)) /= OP_READ and
                                unsigned(rqf_q(31 downto 24)) /= OP_WRITE) then
                                bt_bad <= '1';
                            end if;
                            if unsigned(rqf_q(31 downto 24)) = OP_WRITE then
                                bt_data <= '1';
                            end if;
                        end if;

                    -- Only a replay can still hold the slot: the host sends seq q
                    -- only after the reply to q - WINDOW.  A stream buffer is held
                    -- by the packet before the one before.
                    when S_SLOTW =>
                        if b_ext = '1' then
                            if (b_exti = '0' and ext_pend(0) = 0) or
                               (b_exti = '1' and ext_pend(1) = 0) then
                                state <= S_BUILD;
                            end if;
                        elsif slot_pend(to_integer(slot_i)) = 0 then
                            state <= S_BUILD;
                        end if;

                    -- Header words (CRC field as 0), and an OPEN reply's payload:
                    -- into the CRC and checksum, and into the RAM.
                    when S_BUILD =>
                        crc       <= crc_next;
                        sum       <= sum_next;
                        ram_we    <= '1';
                        ram_waddr <= wbase + resize(b_idx, 13);
                        ram_wdata <= feed_word;
                        b_idx     <= b_idx + 1;
                        if b_idx = b_n - 1 then
                            if b_ram = '1' or b_ext = '1' then
                                state <= S_RUN;
                            else
                                state <= S_META;
                            end if;
                        end if;

                    when S_RUN =>
                        if pk_st = '0' then
                            cur_addr <= rq_addr;     -- a stream's runs on
                        end if;
                        wptr     <= (others => '0');
                        if rq_op = OP_READ then
                            rem_w <= to_unsigned(1, 11);
                            state <= S_RD_ISS;
                        elsif rq_op = OP_READ_RANGE then
                            rem_w <= resize(rq_count(8 downto 0), 11);
                            state <= S_RD_ISS;
                        elsif rq_op = OP_READ_PACKED or rq_op = OP_STREAM_READ then
                            rem_w <= pk_words(10 downto 0);
                            pk_wi <= (others => '0');
                            pk_bc <= (others => '0');
                            state <= S_RD_ISS;
                        elsif rq_op = OP_BATCH then
                            bw    <= to_unsigned(8, 6);
                            state <= S_BX_I;
                        elsif rq_op = OP_WRITE then
                            state <= S_WR;
                        else
                            state <= S_FIN;   -- CLOSE
                        end if;

                    -- BATCH run: the ops in order, each as its own request would
                    -- run it, and one idle clock after each write.
                    when S_BX_I =>
                        if bw = bt_end then
                            state <= S_FIN;
                        else
                            state <= S_BX_C;
                        end if;

                    when S_BX_C =>
                        bw <= bw + 1;
                        if unsigned(rqf_q(31 downto 24)) = OP_READ then
                            cur_addr <= unsigned(rqf_q(15 downto 0));
                            rem_w    <= to_unsigned(1, 11);
                            state    <= S_RD_ISS;
                        else
                            bt_waddr <= unsigned(rqf_q(15 downto 0));
                            state    <= S_BX_D0;
                        end if;

                    when S_BX_D0 =>
                        state <= S_BX_D;

                    when S_BX_D =>
                        bw          <= bw + 1;
                        reg_addr_r  <= bt_waddr;
                        reg_wdata_r <= rqf_q;
                        reg_wr_en_r <= '1';
                        state       <= S_BX_WG;

                    when S_BX_WG =>
                        state <= S_BX_I;

                    when S_RD_ISS =>
                        reg_addr_r  <= cur_addr;
                        reg_rd_en_r <= '1';
                        wcnt        <= (others => '0');
                        state       <= S_RD_WAIT;

                    -- reg_rd_en is high in the first cycle of this state.
                    when S_RD_WAIT =>
                        if wcnt = RD_WAIT then
                            cap <= reg_rdata;
                            if pk_samp_end = '1' then
                                pk_nb <= pk_l;
                            else
                                pk_nb <= to_unsigned(4, 3);
                            end if;
                            if rq_op = OP_READ_PACKED or pk_st = '1' then
                                state <= S_PK_BYTE;
                            else
                                state <= S_RD_FEED;
                            end if;
                        else
                            wcnt <= wcnt + 1;
                        end if;

                    when S_RD_FEED =>
                        crc       <= crc_next;
                        sum       <= sum_next;
                        ram_we    <= '1';
                        ram_wdata <= cap;
                        ram_waddr <= wbase + 8 + resize(wptr, 13);
                        wptr      <= wptr + 1;
                        cur_addr  <= cur_addr + 4;
                        rem_w     <= rem_w - 1;
                        if rq_op = OP_BATCH then
                            state <= S_BX_I;
                        elsif rem_w = 1 then
                            state <= S_FIN;
                        else
                            state <= S_RD_ISS;
                        end if;

                    -- One byte of cap, top byte first; a full payload word goes
                    -- into the CRC, the sum and the RAM.
                    when S_PK_BYTE =>
                        pk_acc <= pk_acc(15 downto 0) & pk_byte;
                        pk_bc  <= pk_bc + 1;
                        pk_nb  <= pk_nb - 1;
                        if pk_bc = 3 then
                            crc       <= crc_next;
                            sum       <= sum_next;
                            ram_we    <= '1';
                            ram_wdata <= pk_full;
                            ram_waddr <= wbase + 8 + resize(wptr, 13);
                            wptr      <= wptr + 1;
                        end if;
                        if pk_nb = 1 then
                            cur_addr <= cur_addr + 4;
                            if pk_samp_end = '1' then
                                pk_wi   <= (others => '0');
                                pkt_rem <= pkt_rem - 1;
                            else
                                pk_wi <= pk_wi + 1;
                            end if;
                            rem_w <= rem_w - 1;
                            if pk_lastw = '0' then
                                state <= S_RD_ISS;
                            elsif pk_bc = 3 then
                                state <= pk_next;
                            else
                                state <= S_PK_LAST;
                            end if;
                        end if;

                    -- The last payload word, padded with zeros.
                    when S_PK_LAST =>
                        crc       <= crc_next;
                        sum       <= sum_next;
                        ram_we    <= '1';
                        ram_wdata <= pk_tail;
                        ram_waddr <= wbase + 8 + resize(wptr, 13);
                        wptr      <= wptr + 1;
                        state     <= pk_next;

                    when S_WR =>
                        reg_addr_r  <= rq_addr;
                        reg_wdata_r <= std_logic_vector(rq_payload(63 downto 32));  -- a 4-byte payload is word 8
                        reg_wr_en_r <= '1';
                        state       <= S_WR2;

                    when S_WR2 =>
                        state <= S_FIN;

                    when S_FIN =>
                        last_seq  <= rq_seq;
                        has_reply <= '1';
                        slot_crc(to_integer(slot_i)) <= rq_crc;
                        if rq_op = OP_CLOSE then
                            sess_valid <= '0';
                        end if;
                        state <= S_META;

                    when S_META =>
                        mc     <= mc + 1;
                        ram_we <= '1';
                        case to_integer(mc) is
                            when 0 =>
                                ram_waddr <= wbase + 7;
                                ram_wdata <= std_logic_vector(crc_final);
                            when 1 =>
                                ram_waddr <= wmeta;
                                ram_wdata <= "0000000" & std_logic_vector(nwords) &
                                             std_logic_vector(fold16(sum_final));
                            when 2 =>
                                ram_waddr <= wmeta + 1;
                                ram_wdata <= rq_src_ip;
                            when 3 =>
                                ram_waddr <= wmeta + 2;
                                ram_wdata <= rq_src_port & rq_src_mac(47 downto 32);
                            when others =>
                                ram_waddr <= wmeta + 3;
                                ram_wdata <= rq_src_mac(31 downto 0);
                                enq_scr   <= not b_ram and not b_ext;
                                enq_ext   <= b_ext;
                                if b_ext = '1' then
                                    enq_idx <= "00" & b_exti;
                                elsif b_ram = '1' then
                                    enq_idx <= slot;
                                else
                                    enq_idx <= scr_ptr;
                                end if;
                                state <= S_ENQ;
                        end case;

                    -- The transmitter reads a reply's destination in T_META, so the
                    -- MAC words change only while it sends a reply (T_TX) or has
                    -- none queued (none can be queued meanwhile); it starts no new
                    -- reply while the engine is in S_META (desc_pop).
                    when S_REMAC =>
                        if tstate = T_TX or (tstate = T_IDLE and desc_cnt = 0) then
                            state <= S_META;
                        end if;

                    -- A stream packet that is not the last goes on to the next.
                    when S_ENQ =>
                        if desc_full = '0' then
                            if enq_scr = '1' then
                                scr_ptr <= scr_ptr + 1;
                            end if;
                            if b_ext = '1' then
                                state <= S_ST_PKT;
                            else
                                state <= S_IDLE;
                            end if;
                        end if;

                    when others =>
                        state <= S_IDLE;
                end case;
            end if;
        end if;
    end process;

    reg_wr_en <= reg_wr_en_r;
    reg_rd_en <= reg_rd_en_r;
    reg_addr  <= std_logic_vector(reg_addr_r);
    reg_wdata <= reg_wdata_r;

    -- ================================================================
    -- Transmit: queued replies, each from its RAM image
    -- ================================================================
    desc_head <= desc_mem(to_integer(desc_rp));
    desc_base <= EXT_BASE + unsigned'("000" & desc_head(0) & "000000000") when desc_head(4) = '1' else
                 "000011" & unsigned(desc_head(2 downto 0)) & "0000" when desc_head(3) = '1' else
                 '0' & (unsigned(desc_head(2 downto 0)) and WMASK) & to_unsigned(0, 9);
    t_meta_a    <= t_base + 12 when t_scr = '1' else t_base + 376;
    desc_push <= to_sl(state = S_ENQ and desc_full = '0');
    enq_done  <= desc_push and not b_ext;
    -- Not while the engine writes a reply's last words (S_META): a replay
    -- rewrites the MAC words of a reply that may be queued.
    desc_pop  <= to_sl(tstate = T_IDLE and desc_cnt /= 0 and state /= S_META);

    tx_valid_i <= to_sl(tstate = T_TX);
    tx_valid   <= tx_valid_i;
    tx_data    <= tx_word(31 downto 24) when tx_b = 0 else
                  tx_word(23 downto 16) when tx_b = 1 else
                  tx_word(15 downto 8)  when tx_b = 2 else tx_word(7 downto 0);
    tx_last_i  <= to_sl(tx_valid_i = '1' and tx_b = 3 and tx_idx = tx_nwords - 1);
    tx_last    <= tx_last_i;
    tx_len     <= "00000" & std_logic_vector(tx_nwords) & "00";
    tx_sum     <= tx_sum_r;
    tx_dst_mac  <= tx_dst_mac_r;
    tx_dst_ip   <= tx_dst_ip_r;
    tx_dst_port <= tx_dst_port_r;
    pend_dec   <= tx_last_i and tx_ready and not t_scr and not t_ext;
    pend_inc   <= desc_push and not enq_scr and not enq_ext;
    ext_dec    <= tx_last_i and tx_ready and t_ext;
    ext_inc    <= desc_push and enq_ext;

    process (clk)
    begin
        if rising_edge(clk) then
            if rst = '1' then
                desc_wp  <= (others => '0');
                desc_rp  <= (others => '0');
                desc_cnt <= (others => '0');
            else
                if desc_push = '1' then
                    desc_mem(to_integer(desc_wp)) <= enq_ext & enq_scr & std_logic_vector(enq_idx);
                    desc_wp <= desc_wp + 1;
                end if;
                if desc_pop = '1' then
                    desc_rp <= desc_rp + 1;
                end if;
                desc_cnt <= desc_cnt + unsigned'("00" & desc_push) - unsigned'("00" & desc_pop);
            end if;
        end if;
    end process;

    process (clk)
    begin
        if rising_edge(clk) then
            for k in 0 to WINDOW - 1 loop
                if rst = '1' then
                    slot_pend(k) <= (others => '0');
                else
                    slot_pend(k) <= slot_pend(k)
                        + unsigned'("00" & to_sl(pend_inc = '1' and enq_idx = k))
                        - unsigned'("00" & to_sl(pend_dec = '1' and t_idx = k));
                end if;
            end loop;
            for k in 0 to 1 loop
                if rst = '1' then
                    ext_pend(k) <= (others => '0');
                else
                    ext_pend(k) <= ext_pend(k)
                        + unsigned'("00" & to_sl(ext_inc = '1' and to_integer(enq_idx(0 downto 0)) = k))
                        - unsigned'("00" & to_sl(ext_dec = '1' and to_integer(t_idx(0 downto 0)) = k));
                end if;
            end loop;
        end if;
    end process;

    -- The RAM's read data trails its address by two clocks: a word is asked
    -- for while the one before it is still being sent.
    process (clk)
    begin
        if rising_edge(clk) then
            if rst = '1' then
                tstate <= T_IDLE;
            else
                case tstate is
                    when T_IDLE =>
                        if desc_pop = '1' then
                            t_scr  <= desc_head(3);
                            t_ext  <= desc_head(4);
                            t_idx  <= unsigned(desc_head(2 downto 0));
                            t_base <= desc_base;
                            if desc_head(3) = '1' then
                                ram_raddr <= desc_base + 12;
                            else
                                ram_raddr <= desc_base + 376;
                            end if;
                            tm     <= (others => '0');
                            tstate <= T_META;
                        end if;

                    when T_META =>
                        tm <= tm + 1;
                        case to_integer(tm) is
                            when 0 => ram_raddr <= t_meta_a + 1;
                            when 1 =>
                                tx_nwords <= unsigned(ram_q(24 downto 16));
                                tx_sum_r  <= ram_q(15 downto 0);
                                ram_raddr <= t_meta_a + 2;
                            when 2 =>
                                tx_dst_ip_r <= ram_q;
                                ram_raddr   <= t_meta_a + 3;
                            when 3 =>
                                tx_dst_port_r <= ram_q(31 downto 16);
                                tx_dst_mac_r(47 downto 32) <= ram_q(15 downto 0);
                                ram_raddr <= t_base;
                            when 4 =>
                                tx_dst_mac_r(31 downto 0) <= ram_q;
                                ram_raddr <= t_base + 1;
                            when others =>
                                tx_word <= ram_q;          -- word 0
                                tx_idx  <= (others => '0');
                                tx_b    <= (others => '0');
                                tstate  <= T_TX;
                        end case;

                    when T_TX =>
                        if tx_ready = '1' then
                            if tx_b = 3 then
                                tx_b <= (others => '0');
                                if tx_idx = tx_nwords - 1 then
                                    tstate <= T_IDLE;
                                else
                                    tx_idx    <= tx_idx + 1;
                                    tx_word   <= ram_q;
                                    ram_raddr <= t_base + resize(tx_idx, 13) + 2;
                                end if;
                            else
                                tx_b <= tx_b + 1;
                            end if;
                        end if;

                    when others =>
                        tstate <= T_IDLE;
                end case;
            end if;
        end if;
    end process;
end architecture;
