-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- Deep capture buffer (DCB): VHDL translation of rtl/fcapz_dcb.v.
--
-- Records every sample of probe_in into a ring buffer in external memory
-- through its own AXI4 write master.  rtl/fcapz_dcb.v is the source of
-- truth: its header documents the capture, the register map, the clock
-- domains and the resets, and this file follows it signal for signal (the
-- same register names, widths, resets and power-up values).
--
--   probe_in -> align delay -> packer -> async FIFO -> AXI4 write master
--               (sample_clk)               (BRAM)        (axi_clk)

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_pkg.all;

entity fcapz_dcb is
    generic (
        SAMPLE_W        : positive := 32;
        AXI_DATA_W      : positive := 128;
        AXI_ADDR_W      : positive := 32;
        AXI_ID_W        : positive := 4;
        BURST_LEN       : positive := 16;   -- beats per full burst, power of two
        MAX_OUTSTANDING : positive := 4;    -- write bursts in flight, 1..15
        FIFO_DEPTH      : positive := 512;  -- beats, power of two
        ALIGN_MAX       : natural  := 15;
        ALIGN_DEFAULT   : natural  := 3;
        ASYNC_FIFO_IMPL : integer  := 0;    -- 0 = behavioral, 1 = AMD XPM
        XPM_FIFO_MEMORY_TYPE : string := "auto"
    );
    port (
        -- ---- Capture side ----
        sample_clk     : in  std_logic;
        sample_rst     : in  std_logic;     -- active-high, async
        probe_in       : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        trigger_in     : in  std_logic;
        armed_out      : out std_logic;

        -- ---- Register seam ----
        jtag_clk       : in  std_logic;
        jtag_rst       : in  std_logic;
        jtag_wr_en     : in  std_logic;
        jtag_rd_en     : in  std_logic;
        jtag_addr      : in  std_logic_vector(15 downto 0);
        jtag_wdata     : in  std_logic_vector(31 downto 0);
        jtag_rdata     : out std_logic_vector(31 downto 0);

        -- ---- AXI4 write master ----
        axi_clk        : in  std_logic;
        axi_rst        : in  std_logic;     -- active-high, async
        m_axi_awid     : out std_logic_vector(AXI_ID_W - 1 downto 0);
        m_axi_awaddr   : out std_logic_vector(AXI_ADDR_W - 1 downto 0);
        m_axi_awlen    : out std_logic_vector(7 downto 0);
        m_axi_awsize   : out std_logic_vector(2 downto 0);
        m_axi_awburst  : out std_logic_vector(1 downto 0);
        m_axi_awlock   : out std_logic;
        m_axi_awcache  : out std_logic_vector(3 downto 0);
        m_axi_awprot   : out std_logic_vector(2 downto 0);
        m_axi_awqos    : out std_logic_vector(3 downto 0);
        m_axi_awvalid  : out std_logic;
        m_axi_awready  : in  std_logic;
        m_axi_wdata    : out std_logic_vector(AXI_DATA_W - 1 downto 0);
        m_axi_wstrb    : out std_logic_vector(AXI_DATA_W / 8 - 1 downto 0);
        m_axi_wlast    : out std_logic;
        m_axi_wvalid   : out std_logic;
        m_axi_wready   : in  std_logic;
        m_axi_bid      : in  std_logic_vector(AXI_ID_W - 1 downto 0);
        m_axi_bresp    : in  std_logic_vector(1 downto 0);
        m_axi_bvalid   : in  std_logic;
        m_axi_bready   : out std_logic;

        -- ---- Embedding (fcapz_ela_deep); a standalone core ties seq_bump to 0
        seq_bump       : in  std_logic := '0'; -- jtag_clk: step SEQ as a settings write does
        arm_launch_out : out std_logic;        -- jtag_clk: the seam launched an ARM
        arm_take_out   : out std_logic;        -- sample_clk: the capture side started a run
        trig_ready_out : out std_logic         -- sample_clk: trigger_in would be taken now
    );
end entity fcapz_dcb;

architecture rtl of fcapz_dcb is
    -- $clog2: 0 for 1 (fcapz_clog2 returns 1 there)
    function clog2(n : positive) return natural is
        variable value : natural := n - 1;
        variable width : natural := 0;
    begin
        while value > 0 loop
            width := width + 1;
            value := value / 2;
        end loop;
        return width;
    end function;

    function is_pow2(n : natural) return boolean is
    begin
        return n > 0 and 2 ** clog2(n) = n;
    end function;

    function sel_int(c : boolean; a, b : integer) return integer is
    begin
        if c then
            return a;
        end if;
        return b;
    end function;

    function b2s(c : boolean) return std_logic is
    begin
        if c then
            return '1';
        end if;
        return '0';
    end function;

    -- ---- Derived constants ----------------------------------------------
    constant SB          : positive := SAMPLE_W / 8;              -- bytes per sample
    constant SPB         : positive := AXI_DATA_W / SAMPLE_W;     -- samples per beat
    constant BEAT_BYTES  : positive := AXI_DATA_W / 8;
    constant BURST_BYTES : positive := BURST_LEN * BEAT_BYTES;
    constant SLOT_W      : positive := sel_int(SPB > 1, clog2(SPB), 1);
    constant SB_LOG2     : natural  := clog2(SB);
    constant BEAT_LOG2   : natural  := clog2(BEAT_BYTES);
    constant FIFO_W      : positive := AXI_DATA_W + SLOT_W;       -- data + valid-sample count
    constant PC_W        : positive := clog2(FIFO_DEPTH) + 2;     -- beat counters (FIFO and run)
    constant CNT_W       : positive := 48;                        -- sample counters
    constant ALIGN_SEL_W : positive := 8;
    -- Sized copies for register fields
    constant BURST_LEN_9 : unsigned(8 downto 0)  := to_unsigned(BURST_LEN mod 512, 9);
    constant MAX_OUTS_4  : unsigned(3 downto 0)  := to_unsigned(MAX_OUTSTANDING mod 16, 4);
    constant DATA_W_16   : unsigned(15 downto 0) := to_unsigned(AXI_DATA_W mod 65536, 16);
    constant ALIGN_MAX_8 : unsigned(7 downto 0)  := to_unsigned(ALIGN_MAX mod 256, 8);
    constant AWSIZE      : unsigned(2 downto 0)  := to_unsigned(BEAT_LOG2 mod 8, 3);
    constant LAST_SLOT   : unsigned(SLOT_W - 1 downto 0) := to_unsigned(SPB - 1, SLOT_W);

    constant ZERO30      : std_logic_vector(29 downto 0) := (others => '0');
    constant ZERO22      : std_logic_vector(21 downto 0) := (others => '0');

    -- Command codes (seam -> capture side)
    constant CODE_NOP   : std_logic_vector(1 downto 0) := "00";
    constant CODE_ARM   : std_logic_vector(1 downto 0) := "01";
    constant CODE_ABORT : std_logic_vector(1 downto 0) := "10";
    constant CODE_TRIG  : std_logic_vector(1 downto 0) := "11";

    function bin2gray(b : unsigned(PC_W - 1 downto 0)) return unsigned is
    begin
        return b xor shift_right(b, 1);
    end function;

    function gray2bin(g : unsigned(PC_W - 1 downto 0)) return unsigned is
        variable r : unsigned(PC_W - 1 downto 0);
    begin
        r(PC_W - 1) := g(PC_W - 1);
        for i in PC_W - 2 downto 0 loop
            r(i) := r(i + 1) xor g(i);
        end loop;
        return r;
    end function;

    -- ---- Register map ---------------------------------------------------
    constant ADDR_VERSION     : natural := 16#0000#;
    constant ADDR_CTRL        : natural := 16#0004#;
    constant ADDR_STATUS      : natural := 16#0008#;
    constant ADDR_SAMPLE_W    : natural := 16#000C#;
    constant ADDR_GEOMETRY    : natural := 16#0010#;
    constant ADDR_FIFO_DEPTH  : natural := 16#0014#;
    constant ADDR_BASE_LO     : natural := 16#0018#;
    constant ADDR_BASE_HI     : natural := 16#001C#;
    constant ADDR_SIZE_LO     : natural := 16#0020#;
    constant ADDR_SIZE_HI     : natural := 16#0024#;
    constant ADDR_POSTTRIG    : natural := 16#0028#;
    constant ADDR_ALIGN       : natural := 16#002C#;
    constant ADDR_TRIG_CFG    : natural := 16#0030#;
    constant ADDR_AXI_ADDR_W  : natural := 16#0034#;
    constant ADDR_TRIG_IDX_LO : natural := 16#0040#;
    constant ADDR_TRIG_IDX_HI : natural := 16#0044#;
    constant ADDR_END_IDX_LO  : natural := 16#0048#;
    constant ADDR_END_IDX_HI  : natural := 16#004C#;
    constant ADDR_BERR_COUNT  : natural := 16#0050#;
    constant ADDR_BERR_FIRST  : natural := 16#0054#;
    constant ADDR_RUN_COUNT   : natural := 16#0058#;
    constant ADDR_FEATURES    : natural := 16#005C#;
    constant ADDR_RUN_GEN     : natural := 16#0060#;
    constant ADDR_RUN_BASE_LO : natural := 16#0064#;
    constant ADDR_RUN_BASE_HI : natural := 16#0068#;
    constant ADDR_RUN_SIZE_LO : natural := 16#006C#;
    constant ADDR_RUN_SIZE_HI : natural := 16#0070#;
    constant ADDR_RUN_POST    : natural := 16#0074#;
    constant ADDR_RUN_CFG     : natural := 16#0078#;
    constant ADDR_SEQ         : natural := 16#007C#;
    constant ADDR_OWNER       : natural := 16#0080#;
    constant ADDR_RUN_OWNER   : natural := 16#0084#;
    constant ADDR_ARM_IF      : natural := 16#0088#;
    constant ADDR_ABORT_IF    : natural := 16#008C#;
    constant ADDR_TRIGGER_IF  : natural := 16#0090#;
    constant FEATURES         : std_logic_vector(31 downto 0) := x"00000006";  -- [1] SEQ/OWNER/_IF [2] wait-full

    -- Capture states
    constant S_IDLE  : unsigned(2 downto 0) := "000";
    constant S_RUN   : unsigned(2 downto 0) := "001";
    constant S_FLUSH : unsigned(2 downto 0) := "010";
    constant S_END   : unsigned(2 downto 0) := "011";
    constant S_DONE  : unsigned(2 downto 0) := "100";

    -- AXI states
    constant A_IDLE : unsigned(1 downto 0) := "00";
    constant A_RUN  : unsigned(1 downto 0) := "01";
    constant A_ACK  : unsigned(1 downto 0) := "10";

    -- =====================================================================
    --  Resets
    -- =====================================================================
    signal a_rst          : std_logic;                     -- axi_rst, released on axi_clk
    signal a_rst_sync     : std_logic_vector(1 downto 0) := "11";
    signal a_rst_q        : std_logic;                     -- plain synchronous level
    signal srst_caught    : std_logic;                     -- sample_rst or axi_rst, caught on axi_clk
    signal srst_any       : std_logic;
    signal srst_sync      : std_logic_vector(1 downto 0) := "11";
    signal srst_req       : std_logic;
    signal s_halt_w       : std_logic;
    signal halt_sync      : std_logic_vector(1 downto 0) := "11";
    signal halt_a         : std_logic;
    signal core_rst_q     : std_logic := '1';
    signal drain_q        : std_logic := '0';
    signal rst_busy_q     : std_logic := '1';
    signal busy_req_seen  : std_logic := '0';
    signal busy_core_seen : std_logic := '0';
    signal a_quiet        : std_logic;                     -- no burst in flight
    signal s_rst          : std_logic;
    signal s_rst_arst     : std_logic;
    signal s_rst_sync     : std_logic_vector(1 downto 0) := "11";
    signal s_rst_q        : std_logic;
    signal s_core_rst     : std_logic;
    signal a_fifo_rst     : std_logic;

    -- =====================================================================
    --  Register seam (jtag_clk)
    -- =====================================================================
    -- Settings and the command handshake keep their power-up values: no
    -- reset can tear them while the capture side is copying them.
    signal r_base_lo   : std_logic_vector(31 downto 0) := (others => '0');
    signal r_base_hi   : std_logic_vector(31 downto 0) := (others => '0');
    signal r_size_lo   : std_logic_vector(31 downto 0) := (others => '0');
    signal r_size_hi   : std_logic_vector(31 downto 0) := (others => '0');
    signal r_post      : std_logic_vector(31 downto 0) := (others => '0');
    signal r_owner     : std_logic_vector(31 downto 0) := (others => '0');
    signal r_align     : unsigned(ALIGN_SEL_W - 1 downto 0) := to_unsigned(ALIGN_DEFAULT, ALIGN_SEL_W);
    signal r_trig_en   : std_logic := '1';
    signal r_wait_full : std_logic := '0';
    signal cmd_code    : std_logic_vector(1 downto 0) := CODE_NOP;  -- settles one clock before cmd_req rises
    signal cmd_launch  : std_logic := '0';
    signal cmd_req     : std_logic := '0';
    signal cmd_ack_d   : std_logic := '0';
    -- Settings for the ARM in flight, copied when it is launched.
    signal k_base      : std_logic_vector(AXI_ADDR_W - 1 downto 0) := (others => '0');
    signal k_mask      : std_logic_vector(AXI_ADDR_W - 1 downto 0) := (others => '0');
    signal k_post      : std_logic_vector(31 downto 0) := (others => '0');
    signal k_align     : unsigned(ALIGN_SEL_W - 1 downto 0) := to_unsigned(ALIGN_DEFAULT, ALIGN_SEL_W);
    signal k_trig_en   : std_logic := '1';
    signal k_wait_full : std_logic := '0';
    signal k_gen       : unsigned(31 downto 0) := (others => '0');   -- RUN_GEN, RUN_OWNER: read by the
    signal k_owner     : std_logic_vector(31 downto 0) := (others => '0');  -- seam only
    signal seq         : unsigned(31 downto 0) := (others => '0');   -- SEQ: never reset
    signal rst_seen_d  : std_logic := '0';                           -- last clock's !ready_j | rst_new_j
    signal cfg_err     : std_logic;
    signal cmd_rejected : std_logic;

    -- Synchronizers into jtag_clk (no reset)
    signal cmd_ack, cmd_nack, s_ready_w, res_tog_w, rst_flag_w : std_logic;
    signal live_w        : std_logic_vector(7 downto 0);
    signal cmd_ack_sync  : std_logic_vector(1 downto 0) := "00";
    signal cmd_nack_sync : std_logic_vector(1 downto 0) := "00";
    signal ready_sync    : std_logic_vector(1 downto 0) := "00";
    signal res_tog_sync  : std_logic_vector(1 downto 0) := "00";
    signal rst_flag_sync : std_logic_vector(1 downto 0) := "11";
    signal live_sync1    : std_logic_vector(7 downto 0) := (others => '0');
    signal live_sync2    : std_logic_vector(7 downto 0) := (others => '0');
    signal res_tog_seen  : std_logic := '0';
    signal rst_ack       : std_logic := '0';   -- seam has seen the capture side's reset flag
    signal cmd_ack_j, cmd_nack_j, ready_j, res_new_j, rst_new_j : std_logic;
    signal run_out       : std_logic := '0';   -- an accepted-or-pending ARM whose results are not in
    signal flags_stale   : std_logic := '0';
    signal cmd_pending   : std_logic;
    signal cmd_finished  : std_logic;

    -- Settings check for ARM
    signal base64, size64, size_m1_64 : unsigned(63 downto 0);
    signal cfg_ok        : std_logic;
    signal cfg_wr, ctrl_wr, arm_if, abort_if, trig_if, cmd_wr : std_logic;
    signal ctrl_cmd      : std_logic_vector(1 downto 0);
    signal set_wr        : std_logic;
    signal rst_seen      : std_logic;
    signal seq_other     : std_logic;
    signal cond_ok       : std_logic;
    signal can_launch    : std_logic;
    signal gen_ok        : std_logic;
    signal arm_launch    : std_logic;
    signal cmd_launch_now : std_logic;

    -- =====================================================================
    --  Capture side (sample_clk)
    -- =====================================================================
    signal cmd_req_sync  : std_logic_vector(1 downto 0) := "00";
    signal done_ack_sync : std_logic_vector(1 downto 0) := "00";
    signal done_ack      : std_logic;                 -- axi_clk
    signal cmd_req_s, done_ack_s : std_logic;

    -- Run control (synchronous reset by s_rst_q)
    signal s_state     : unsigned(2 downto 0);
    signal s_ready     : std_logic;
    signal idx         : unsigned(CNT_W - 1 downto 0);   -- samples taken this run
    signal trig_idx    : unsigned(CNT_W - 1 downto 0);
    signal pk_cnt      : unsigned(SLOT_W - 1 downto 0);
    signal pk          : std_logic_vector(AXI_DATA_W - 1 downto 0);
    signal triggered, ovf, aborted, ring_full, limit : std_logic;
    signal res_pub     : std_logic;
    signal c_post      : unsigned(31 downto 0);          -- POSTTRIG, counted down once triggered
    signal c_align     : unsigned(ALIGN_SEL_W - 1 downto 0);
    signal c_trig_en   : std_logic;
    signal c_wait_full : std_logic;
    signal dly_fill    : unsigned(ALIGN_SEL_W - 1 downto 0);  -- valid clocks in the delay line
    signal live        : std_logic_vector(7 downto 0);
    -- Command handshake: no reset, so a capture reset cannot erase an answer
    -- already given; a request met while in reset is answered rejected.
    signal s_ack       : std_logic := '0';
    signal s_nack      : std_logic := '0';
    -- Reset notice for the seam: a full four-phase handshake with rst_ack.
    signal rst_flag    : std_logic := '1';
    signal rst_again   : std_logic := '0';
    signal hs_quiet    : std_logic_vector(1 downto 0) := "00";
    signal rst_ack_sync : std_logic_vector(1 downto 0) := "00";
    signal aerr_sync_s : std_logic_vector(1 downto 0) := "00";
    signal a_err_live_w : std_logic;                    -- axi_clk
    -- Shared with the AXI side (reset by s_core_rst only)
    signal beats       : unsigned(PC_W - 1 downto 0);   -- beats pushed this run, modulo
    signal end_req     : std_logic;
    signal c_base      : std_logic_vector(AXI_ADDR_W - 1 downto 0);
    signal c_mask      : std_logic_vector(AXI_ADDR_W - 1 downto 0);
    signal push_bin    : unsigned(PC_W - 1 downto 0);
    signal push_gray   : unsigned(PC_W - 1 downto 0);
    signal run_count   : unsigned(15 downto 0);
    -- Result snapshot: no reset, written only when a run completes
    signal res_trig_idx, res_end_idx : unsigned(CNT_W - 1 downto 0);
    signal res_berr_count : unsigned(31 downto 0);
    signal res_berr_first : std_logic_vector(1 downto 0);
    signal res_run_count  : unsigned(15 downto 0);
    signal res_trig, res_full, res_ovf, res_abort, res_limit : std_logic;
    signal res_tog     : std_logic := '0';

    signal s_samp      : std_logic_vector(SAMPLE_W - 1 downto 0);
    signal beat_now    : std_logic_vector(AXI_DATA_W - 1 downto 0);
    signal beat_full   : std_logic;
    signal fifo_full, fifo_wr_busy : std_logic;
    signal aerr_s, hs_idle, hs_ok, arm_hold, cmd_new, running, cmd_abort : std_logic;
    signal ovf_now, take : std_logic;
    signal cap_m1      : unsigned(CNT_W - 1 downto 0);
    signal ring_last, limit_hit, cmd_trig, trig_in_ok, trig_now, last_now : std_logic;
    signal arm_ok, arm_exec, cmd_ok : std_logic;
    signal push_run, push_flush, publish, fifo_wr_en : std_logic;
    signal fifo_wr_data : std_logic_vector(FIFO_W - 1 downto 0);
    signal armed_i     : std_logic;

    -- AXI-side results, static while done_ack is high
    signal a_err       : std_logic;
    signal berr_count  : unsigned(31 downto 0);
    signal berr_first  : std_logic_vector(1 downto 0);

    -- =====================================================================
    --  Sample FIFO and AXI4 write master (axi_clk)
    -- =====================================================================
    signal fifo_rd_data  : std_logic_vector(FIFO_W - 1 downto 0);
    signal fifo_rd_empty : std_logic;
    signal fifo_rd_en    : std_logic;

    -- Synchronizers, cleared during a core reset so nothing stale survives it
    signal end_req_sync : std_logic_vector(1 downto 0) := "00";
    signal push_sync1   : unsigned(PC_W - 1 downto 0) := (others => '0');
    signal push_sync2   : unsigned(PC_W - 1 downto 0) := (others => '0');
    signal end_req_a    : std_logic;
    signal push_a       : unsigned(PC_W - 1 downto 0);  -- beats written, lags

    signal a_state     : unsigned(1 downto 0);
    signal a_done_ack  : std_logic;
    signal end_seen    : std_logic;
    -- Beat counts of this run, modulo 2^PC_W (see rtl/fcapz_dcb.v).
    signal end_beats   : unsigned(PC_W - 1 downto 0);   -- beats pushed, final once end_seen
    signal res_beats   : unsigned(PC_W - 1 downto 0);   -- beats of bursts started this run
    signal res_total   : unsigned(PC_W - 1 downto 0);   -- the same, since core reset
    signal w_beats     : unsigned(PC_W - 1 downto 0);   -- W beats sent this run
    signal w_in_burst  : unsigned(7 downto 0);
    signal last_short  : std_logic;                     -- the last burst started is short
    signal outstanding : unsigned(3 downto 0);          -- bursts started, BRESP not yet in
    signal a_base, a_mask, aw_off : std_logic_vector(AXI_ADDR_W - 1 downto 0);
    signal awvalid_q   : std_logic;
    signal awaddr_q    : std_logic_vector(AXI_ADDR_W - 1 downto 0);
    signal awlen_q     : unsigned(8 downto 0);          -- beats of the pending AW
    signal a_err_live  : std_logic := '0';

    signal avail, remaining : unsigned(PC_W - 1 downto 0);
    signal rem9        : unsigned(8 downto 0);          -- < BURST_LEN when it is used
    signal full_burst_ready, last_burst_ready, may_issue : std_logic;
    signal issue_len   : unsigned(8 downto 0);
    signal aw_hs, w_valid, w_last, w_hs, b_hs, run_complete : std_logic;
    signal rd_slots    : unsigned(SLOT_W - 1 downto 0);
    signal wstrb_c     : std_logic_vector(BEAT_BYTES - 1 downto 0);

    -- =====================================================================
    --  Status and results in the seam (jtag_clk)
    -- =====================================================================
    signal j_trig_idx, j_end_idx : unsigned(CNT_W - 1 downto 0);
    signal j_berr_count : unsigned(31 downto 0);
    signal j_berr_first : std_logic_vector(1 downto 0);
    signal j_run_count  : unsigned(15 downto 0);
    signal j_trig, j_full, j_ovf, j_abort, j_limit, j_aerr : std_logic;
    signal j_done       : std_logic := '0';
    signal lv           : std_logic_vector(7 downto 0);
    signal status_word  : std_logic_vector(31 downto 0);
    signal trig_idx64, end_idx64, run_base64, run_size64 : unsigned(63 downto 0);

    attribute ASYNC_REG : string;
    attribute ASYNC_REG of a_rst_sync    : signal is "TRUE";
    attribute ASYNC_REG of srst_sync     : signal is "TRUE";
    attribute ASYNC_REG of halt_sync     : signal is "TRUE";
    attribute ASYNC_REG of s_rst_sync    : signal is "TRUE";
    attribute ASYNC_REG of cmd_ack_sync  : signal is "TRUE";
    attribute ASYNC_REG of cmd_nack_sync : signal is "TRUE";
    attribute ASYNC_REG of ready_sync    : signal is "TRUE";
    attribute ASYNC_REG of res_tog_sync  : signal is "TRUE";
    attribute ASYNC_REG of rst_flag_sync : signal is "TRUE";
    attribute ASYNC_REG of live_sync1    : signal is "TRUE";
    attribute ASYNC_REG of live_sync2    : signal is "TRUE";
    attribute ASYNC_REG of cmd_req_sync  : signal is "TRUE";
    attribute ASYNC_REG of done_ack_sync : signal is "TRUE";
    attribute ASYNC_REG of rst_ack_sync  : signal is "TRUE";
    attribute ASYNC_REG of aerr_sync_s   : signal is "TRUE";
    attribute ASYNC_REG of end_req_sync  : signal is "TRUE";
    attribute ASYNC_REG of push_sync1    : signal is "TRUE";
    attribute ASYNC_REG of push_sync2    : signal is "TRUE";
begin
    -- ---- Parameter checks -----------------------------------------------
    assert SAMPLE_W >= 8 and is_pow2(SAMPLE_W)
        report "SAMPLE_W must be a power of two of at least 8" severity failure;
    assert AXI_DATA_W >= 32 and AXI_DATA_W <= 1024 and is_pow2(AXI_DATA_W)
        report "AXI_DATA_W must be a power of two from 32 to 1024" severity failure;
    assert SAMPLE_W <= AXI_DATA_W
        report "SAMPLE_W must not exceed AXI_DATA_W" severity failure;
    assert BURST_LEN >= 2 and BURST_LEN <= 256 and is_pow2(BURST_LEN)
        report "BURST_LEN must be a power of two from 2 to 256" severity failure;
    assert BURST_BYTES <= 4096
        report "BURST must not exceed 4KB" severity failure;
    assert FIFO_DEPTH >= 2 * BURST_LEN and is_pow2(FIFO_DEPTH)
        report "FIFO_DEPTH must be a power of two of at least 2 bursts" severity failure;
    assert MAX_OUTSTANDING >= 1 and MAX_OUTSTANDING <= 15
        report "MAX_OUTSTANDING must be 1 to 15" severity failure;
    assert AXI_ADDR_W >= 12 and AXI_ADDR_W <= 40
        report "AXI_ADDR_W must be 12 to 40" severity failure;
    assert ALIGN_MAX <= 255 and ALIGN_DEFAULT <= ALIGN_MAX
        report "ALIGN_DEFAULT must be 0 to ALIGN_MAX, at most 255" severity failure;

    -- =====================================================================
    --  Resets (see rtl/fcapz_dcb.v for the rules)
    -- =====================================================================
    u_rst_axi : entity work.reset_sync
        port map (clk => axi_clk, arst => axi_rst, srst => a_rst);

    p_a_rst_sync : process(axi_clk)
    begin
        if rising_edge(axi_clk) then
            a_rst_sync <= a_rst_sync(0) & a_rst;
        end if;
    end process;
    a_rst_q <= a_rst_sync(1);

    -- Either reset input is caught here, so a pulse of either that spans no
    -- axi_clk edge still holds the capture side through rst_busy_q.
    srst_any <= sample_rst or axi_rst;
    u_rst_req : entity work.reset_sync
        port map (clk => axi_clk, arst => srst_any, srst => srst_caught);

    p_srst_sync : process(axi_clk)
    begin
        if rising_edge(axi_clk) then
            srst_sync <= srst_sync(0) & srst_caught;
        end if;
    end process;
    srst_req <= srst_sync(1);

    -- The capture side's own view of its reset seen on axi_clk.
    p_halt_sync : process(axi_clk)
    begin
        if rising_edge(axi_clk) then
            halt_sync <= halt_sync(0) & s_halt_w;
        end if;
    end process;
    halt_a <= halt_sync(1);

    p_core_rst : process(axi_clk)
    begin
        if rising_edge(axi_clk) then
            if core_rst_q = '1' then
                -- Held while a reset request lasts and until the capture side
                -- is seen stopped.
                core_rst_q <= srst_req or a_rst_q or not halt_a;
                drain_q    <= '0';
            else
                drain_q    <= drain_q or srst_req or a_rst_q;
                core_rst_q <= (drain_q or srst_req or a_rst_q) and a_quiet and halt_a;
            end if;
        end if;
    end process;

    p_rst_busy : process(axi_clk, srst_caught)
    begin
        if srst_caught = '1' then
            rst_busy_q     <= '1';
            busy_req_seen  <= '0';
            busy_core_seen <= '0';
        elsif rising_edge(axi_clk) then
            if srst_req = '1' then
                busy_req_seen <= '1';
            end if;
            if busy_req_seen = '1' and core_rst_q = '1' then
                busy_core_seen <= '1';
            end if;
            if busy_core_seen = '1' and core_rst_q = '0' and drain_q = '0' and srst_req = '0' then
                rst_busy_q <= '0';
            end if;
        end if;
    end process;

    -- Capture control: in reset from sample_rst until the core reset is over.
    s_rst_arst <= sample_rst or a_rst or rst_busy_q or drain_q or core_rst_q;
    u_rst_samp : entity work.reset_sync
        port map (clk => sample_clk, arst => s_rst_arst, srst => s_rst);

    p_s_rst_sync : process(sample_clk)
    begin
        if rising_edge(sample_clk) then
            s_rst_sync <= s_rst_sync(0) & s_rst;
        end if;
    end process;
    s_rst_q  <= s_rst_sync(1);
    s_halt_w <= s_rst_q;

    u_rst_score : entity work.reset_sync
        port map (clk => sample_clk, arst => core_rst_q, srst => s_core_rst);
    a_fifo_rst <= core_rst_q;

    -- =====================================================================
    --  Register seam (jtag_clk)
    -- =====================================================================
    p_seam_sync : process(jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            cmd_ack_sync  <= cmd_ack_sync(0)  & cmd_ack;
            cmd_nack_sync <= cmd_nack_sync(0) & cmd_nack;
            ready_sync    <= ready_sync(0)    & s_ready_w;
            res_tog_sync  <= res_tog_sync(0)  & res_tog_w;
            rst_flag_sync <= rst_flag_sync(0) & rst_flag_w;
            rst_ack       <= rst_flag_sync(1);
            live_sync1    <= live_w;
            live_sync2    <= live_sync1;
        end if;
    end process;
    cmd_ack_j  <= cmd_ack_sync(1);
    cmd_nack_j <= cmd_nack_sync(1);
    ready_j    <= ready_sync(1);
    res_new_j  <= res_tog_sync(1) xor res_tog_seen;     -- a run's results arrived
    rst_new_j  <= rst_flag_sync(1) or rst_ack;
    -- cmd_ack_d keeps it up through the clock that records a rejection, so
    -- cmd_rejected is final once cmd_pending reads 0.
    cmd_pending  <= cmd_launch or cmd_req or cmd_ack_j or cmd_ack_d;
    cmd_finished <= cmd_ack_d and not cmd_ack_j;          -- the capture side answered

    -- Settings check for ARM
    base64     <= unsigned(r_base_hi) & unsigned(r_base_lo);
    size64     <= unsigned(r_size_hi) & unsigned(r_size_lo);
    size_m1_64 <= size64 - 1;
    cfg_ok <= b2s(size64 /= 0 and (size64 and size_m1_64) = 0 and
                  size64 >= to_unsigned(BURST_BYTES, 64) and
                  size64 <= shift_left(to_unsigned(1, 64), AXI_ADDR_W) and
                  base64 < shift_left(to_unsigned(1, 64), AXI_ADDR_W) and
                  (base64 and size_m1_64) = 0 and
                  r_align <= ALIGN_MAX);

    cfg_wr   <= jtag_wr_en;
    ctrl_wr  <= jtag_wr_en and b2s(unsigned(jtag_addr) = ADDR_CTRL);
    arm_if   <= jtag_wr_en and b2s(unsigned(jtag_addr) = ADDR_ARM_IF);
    abort_if <= jtag_wr_en and b2s(unsigned(jtag_addr) = ADDR_ABORT_IF);
    trig_if  <= jtag_wr_en and b2s(unsigned(jtag_addr) = ADDR_TRIGGER_IF);
    cmd_wr   <= ctrl_wr or arm_if or abort_if or trig_if;
    ctrl_cmd <= CODE_ABORT when abort_if = '1' else
                CODE_ARM   when arm_if = '1' else
                CODE_TRIG  when trig_if = '1' else
                CODE_NOP   when ctrl_wr = '0' else
                CODE_ABORT when jtag_wdata(1) = '1' else
                CODE_ARM   when jtag_wdata(0) = '1' else
                CODE_TRIG  when jtag_wdata(2) = '1' else
                CODE_NOP;
    set_wr <= jtag_wr_en and b2s((unsigned(jtag_addr) >= ADDR_BASE_LO and
                                  unsigned(jtag_addr) <= ADDR_TRIG_CFG) or
                                 unsigned(jtag_addr) = ADDR_OWNER);
    -- SEQ events other than this clock's own command and settings write
    rst_seen  <= not ready_j or rst_new_j;
    seq_other <= res_new_j or (rst_seen xor rst_seen_d) or cmd_finished;
    -- The conditions: ARM_IF the SEQ the controller verified, with nothing
    -- else happening in this clock; ABORT_IF / TRIGGER_IF a launched run's
    -- RUN_GEN.
    cond_ok <= b2s(unsigned(jtag_wdata) = seq and seq_other = '0') when arm_if = '1' else
               b2s(unsigned(jtag_wdata) = k_gen and k_gen /= 0) when (abort_if or trig_if) = '1' else
               '1';
    can_launch <= not cmd_pending and ready_j and not rst_new_j and cond_ok;
    -- RUN_GEN 0 means "no run": an ARM at SEQ 0xFFFFFFFF is refused.
    gen_ok <= b2s(seq /= x"FFFFFFFF");
    arm_launch <= cmd_wr and can_launch and b2s(ctrl_cmd = CODE_ARM) and cfg_ok and
                  not run_out and gen_ok;
    cmd_launch_now <= cmd_wr and can_launch and b2s(ctrl_cmd /= CODE_NOP) and
                      (b2s(ctrl_cmd /= CODE_ARM) or (cfg_ok and not run_out and gen_ok));
    arm_launch_out <= arm_launch;

    -- Settings and the handshake
    p_settings : process(jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            if cfg_wr = '1' then
                case to_integer(unsigned(jtag_addr)) is
                    when ADDR_BASE_LO  => r_base_lo <= jtag_wdata;
                    when ADDR_BASE_HI  => r_base_hi <= jtag_wdata;
                    when ADDR_SIZE_LO  => r_size_lo <= jtag_wdata;
                    when ADDR_SIZE_HI  => r_size_hi <= jtag_wdata;
                    when ADDR_POSTTRIG => r_post    <= jtag_wdata;
                    when ADDR_ALIGN    => r_align   <= unsigned(jtag_wdata(ALIGN_SEL_W - 1 downto 0));
                    when ADDR_TRIG_CFG =>
                        r_trig_en   <= jtag_wdata(0);
                        r_wait_full <= jtag_wdata(1);
                    when ADDR_OWNER    => r_owner   <= jtag_wdata;
                    when others => null;
                end case;
            end if;
            rst_seen_d <= rst_seen;
            if (set_wr or seq_bump or cmd_launch_now or seq_other) = '1' then
                seq <= seq + 1;
            end if;
            if cmd_launch_now = '1' then
                cmd_code   <= ctrl_cmd;
                cmd_launch <= '1';
            end if;
            if arm_launch = '1' then
                k_gen       <= seq + 1;
                k_owner     <= r_owner;
                k_base      <= std_logic_vector(base64(AXI_ADDR_W - 1 downto 0));
                k_mask      <= std_logic_vector(size_m1_64(AXI_ADDR_W - 1 downto 0));
                k_post      <= r_post;
                k_align     <= r_align;
                k_trig_en   <= r_trig_en;
                k_wait_full <= r_wait_full;
            end if;
            if cmd_launch = '1' then
                cmd_launch <= '0';
                cmd_req    <= '1';
            elsif cmd_req = '1' and cmd_ack_j = '1' then
                cmd_req    <= '0';
            end if;
            cmd_ack_d <= cmd_ack_j;
        end if;
    end process;

    -- Sticky error flags: the only state jtag_rst clears.
    p_sticky : process(jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            cfg_err      <= '0';
            cmd_rejected <= '0';
        elsif rising_edge(jtag_clk) then
            if cmd_wr = '1' and ctrl_cmd /= CODE_NOP then
                if cmd_launch_now = '1' then
                    cmd_rejected <= '0';
                    if ctrl_cmd = CODE_ARM then
                        cfg_err <= '0';
                    end if;
                else
                    cmd_rejected <= '1';
                    -- cfg_err is the last ARM's: set for one refused for its
                    -- settings, cleared for one refused otherwise with good
                    -- settings.
                    if ctrl_cmd = CODE_ARM and cfg_ok = '0' and can_launch = '1' and run_out = '0' then
                        cfg_err <= '1';
                    elsif ctrl_cmd = CODE_ARM and cfg_ok = '1' then
                        cfg_err <= '0';
                    end if;
                end if;
            end if;
            if cmd_finished = '1' and cmd_nack_j = '1' then
                cmd_rejected <= '1';
            end if;
        end if;
    end process;

    -- =====================================================================
    --  Capture side (sample_clk)
    -- =====================================================================
    p_cap_sync : process(sample_clk)
    begin
        if rising_edge(sample_clk) then
            cmd_req_sync  <= cmd_req_sync(0) & cmd_req;
            done_ack_sync <= done_ack_sync(0) & done_ack;
        end if;
    end process;
    cmd_req_s  <= cmd_req_sync(1);
    done_ack_s <= done_ack_sync(1);

    cmd_ack    <= s_ack;
    cmd_nack   <= s_nack;
    s_ready_w  <= s_ready;
    res_tog_w  <= res_tog;
    rst_flag_w <= rst_flag;
    live_w     <= live;
    -- s_ready falls the moment a reset starts, so armed_out does too.
    armed_i   <= b2s(s_state = S_RUN) and not s_rst_q and not triggered and s_ready;
    armed_out <= armed_i;

    -- ---- Alignment delay (free running; dly_fill says how much is valid)
    g_align : if ALIGN_MAX > 0 generate
        -- A power-of-two depth with a narrow tap index lets synthesis build
        -- the line from shift-register LUTs.  c_align never exceeds
        -- ALIGN_MAX (ARM checks it), so the extra stages are never selected.
        constant DLY_AW : positive := sel_int(ALIGN_MAX > 1, clog2(ALIGN_MAX), 1);
        type dly_t is array (0 to 2 ** DLY_AW - 1) of std_logic_vector(SAMPLE_W - 1 downto 0);
        signal dly     : dly_t;
        signal dly_sel : unsigned(DLY_AW - 1 downto 0);
    begin
        dly_sel <= c_align(DLY_AW - 1 downto 0) - 1;
        p_dly : process(sample_clk)
        begin
            if rising_edge(sample_clk) then
                dly(0) <= probe_in;
                for d in 1 to 2 ** DLY_AW - 1 loop
                    dly(d) <= dly(d - 1);
                end loop;
            end if;
        end process;
        s_samp <= probe_in when c_align = 0 else dly(to_integer(dly_sel));
    end generate;
    g_no_align : if ALIGN_MAX = 0 generate
        s_samp <= probe_in;
    end generate;

    -- ---- Packer: the beat as it would be with this clock's sample added
    g_slot : for gs in 0 to SPB - 1 generate
        beat_now((gs + 1) * SAMPLE_W - 1 downto gs * SAMPLE_W) <=
            s_samp when pk_cnt = gs else pk((gs + 1) * SAMPLE_W - 1 downto gs * SAMPLE_W);
    end generate;
    beat_full <= b2s(pk_cnt = LAST_SLOT);

    -- ---- Per-clock decisions (clocked inputs only)
    aerr_s    <= aerr_sync_s(1);
    -- The reset handshake is over: out of reset, no notice up or due, the
    -- seam's acknowledgement back at zero, and all that for two more clocks.
    hs_idle   <= not s_rst_q and not rst_flag and not rst_again and not rst_ack_sync(1);
    hs_ok     <= hs_idle and b2s(hs_quiet = "11");
    -- An ARM that finds the AXI side still finishing the last run waits for
    -- it (unanswered), so the new run never sees that run's state.
    arm_hold  <= b2s(cmd_code = CODE_ARM) and hs_ok and (done_ack_s or aerr_s);
    cmd_new   <= cmd_req_s and not s_ack and not arm_hold;
    running   <= b2s(s_state = S_RUN) and not s_rst_q;
    cmd_abort <= cmd_new and running and b2s(cmd_code = CODE_ABORT);
    ovf_now   <= beat_full and fifo_full;
    take      <= running and not cmd_abort and not ovf_now;
    -- The ring holds (c_mask >> SB_LOG2) + 1 samples, a power of two.
    cap_m1    <= shift_right(resize(unsigned(c_mask), CNT_W), SB_LOG2);
    ring_last <= b2s(idx = cap_m1);
    limit_hit <= take and b2s(idx = (to_unsigned(0, CNT_W) - 2));  -- last countable sample
    cmd_trig  <= cmd_new and b2s(cmd_code = CODE_TRIG) and take and not triggered;
    -- trigger_in counts from the first take once the ring is full when
    -- TRIG_CFG[1] asks for it (ring_full rises the clock after that take).
    trig_in_ok <= c_trig_en and (not c_wait_full or ring_full);
    trig_now  <= take and not triggered and ((trig_in_ok and trigger_in) or cmd_trig);
    last_now  <= (trig_now and b2s(c_post = 0)) or (take and triggered and b2s(c_post = 1)) or
                 limit_hit;
    -- ARM is refused from the first clock of a reset until the seam has
    -- seen it and the handshake is back at rest.
    arm_ok    <= hs_ok and b2s(s_state = S_IDLE or s_state = S_DONE) and not fifo_wr_busy and
                 b2s(dly_fill >= k_align);
    arm_exec  <= cmd_new and b2s(cmd_code = CODE_ARM) and arm_ok;
    arm_take_out   <= arm_exec;
    trig_ready_out <= armed_i and trig_in_ok;
    cmd_ok    <= arm_ok    when cmd_code = CODE_ARM else
                 cmd_abort when cmd_code = CODE_ABORT else
                 cmd_trig  when cmd_code = CODE_TRIG else
                 '0';

    p_handshake : process(sample_clk)
    begin
        if rising_edge(sample_clk) then
            if s_ack = '1' then
                if cmd_req_s = '0' then
                    s_ack <= '0';
                end if;
            elsif cmd_new = '1' then
                s_ack  <= '1';
                s_nack <= not cmd_ok;
            end if;
            aerr_sync_s <= aerr_sync_s(0) & a_err_live_w;
            -- Reset notice: raised by every reset, dropped once out of reset
            -- and acknowledged.  A reset met while the acknowledgement is
            -- still returning to zero is remembered and raised again after it.
            rst_ack_sync <= rst_ack_sync(0) & rst_ack;
            if s_rst_q = '1' then
                if rst_flag = '0' and rst_ack_sync(1) = '1' then
                    rst_again <= '1';
                else
                    rst_flag  <= '1';
                    rst_again <= '0';
                end if;
            elsif rst_flag = '1' then
                if rst_ack_sync(1) = '1' then
                    rst_flag <= '0';
                end if;
            elsif rst_again = '1' and rst_ack_sync(1) = '0' then
                rst_flag  <= '1';
                rst_again <= '0';
            end if;
            if hs_idle = '1' then
                hs_quiet <= hs_quiet(0) & '1';
            else
                hs_quiet <= "00";
            end if;
        end if;
    end process;

    push_run   <= take and beat_full;
    push_flush <= b2s(s_state = S_FLUSH) and not s_rst_q and b2s(pk_cnt /= 0) and not fifo_full;
    -- The run's results are published (and its end handshake closed) here.
    publish    <= b2s(s_state = S_END) and not s_rst_q and end_req and done_ack_s;
    fifo_wr_en <= push_run or push_flush;
    fifo_wr_data <= std_logic_vector(to_unsigned(0, SLOT_W)) & beat_now when push_run = '1' else
                    std_logic_vector(pk_cnt) & pk;

    -- Ready for the seam: cleared at once by a reset, set again only once
    -- this side has finished the reset handshake and would take an ARM.
    p_s_ready : process(sample_clk, s_rst)
    begin
        if s_rst = '1' then
            s_ready <= '0';
        elsif rising_edge(sample_clk) then
            s_ready <= not fifo_wr_busy and hs_ok;
        end if;
    end process;

    -- Run control: synchronous reset by s_rst_q.
    p_run : process(sample_clk)
        variable act : std_logic;
    begin
        if rising_edge(sample_clk) then
            if s_rst_q = '1' then
                s_state     <= S_IDLE;
                idx         <= (others => '0');
                trig_idx    <= (others => '0');
                pk_cnt      <= (others => '0');
                pk          <= (others => '0');
                triggered   <= '0';
                ovf         <= '0';
                aborted     <= '0';
                ring_full   <= '0';
                limit       <= '0';
                res_pub     <= '0';
                c_post      <= (others => '0');
                c_align     <= to_unsigned(ALIGN_DEFAULT, ALIGN_SEL_W);
                c_trig_en   <= '0';
                c_wait_full <= '0';
                dly_fill    <= (others => '0');
                live        <= (others => '0');
            else
                res_pub <= '0';
                if dly_fill /= ALIGN_MAX then
                    dly_fill <= dly_fill + 1;
                end if;

                if arm_exec = '1' then
                    s_state     <= S_RUN;
                    idx         <= (others => '0');
                    trig_idx    <= (others => '0');
                    pk_cnt      <= (others => '0');
                    triggered   <= '0';
                    ovf         <= '0';
                    aborted     <= '0';
                    ring_full   <= '0';
                    limit       <= '0';
                    c_post      <= unsigned(k_post);
                    c_align     <= k_align;
                    c_trig_en   <= k_trig_en;
                    c_wait_full <= k_wait_full;
                end if;

                if s_state = S_RUN then
                    if cmd_abort = '1' then
                        aborted <= '1';
                        s_state <= S_FLUSH;
                    elsif ovf_now = '1' then
                        -- The memory fell behind.  This sample is the first
                        -- lost; the SPB-1 before it are flushed.
                        ovf     <= '1';
                        s_state <= S_FLUSH;
                    else
                        idx <= idx + 1;
                        if ring_last = '1' then
                            ring_full <= '1';
                        end if;
                        -- c_post is POSTTRIG at the first take after the
                        -- trigger and reaches 1 on the trigger + POSTTRIG th.
                        if triggered = '1' then
                            c_post <= c_post - 1;
                        end if;
                        if beat_full = '1' then
                            pk_cnt <= (others => '0');
                        else
                            pk     <= beat_now;
                            pk_cnt <= pk_cnt + 1;
                        end if;
                        if trig_now = '1' then
                            triggered <= '1';
                            trig_idx  <= idx;
                        end if;
                        if limit_hit = '1' then
                            limit <= '1';
                        end if;
                        if last_now = '1' then
                            s_state <= S_FLUSH;
                        end if;
                    end if;
                elsif s_state = S_FLUSH then
                    -- Write the partial last beat, waiting for room if needed.
                    if pk_cnt = 0 or fifo_full = '0' then
                        pk_cnt  <= (others => '0');
                        s_state <= S_END;
                    end if;
                elsif s_state = S_END then
                    -- Snapshot the results once the last write response is
                    -- in (end handshake below), then publish them.
                    if publish = '1' then
                        res_pub <= '1';
                        s_state <= S_DONE;
                    end if;
                end if;

                -- The AXI error is read through this side too, so it can show
                -- only during a run that started after the last one's AXI
                -- part was over (see arm_hold).
                act := b2s(s_state = S_RUN or s_state = S_FLUSH or s_state = S_END);
                live <= (aerr_s and act) & limit & ring_full & aborted & ovf & triggered &
                        (b2s(s_state = S_RUN) and not triggered) & act;
            end if;
        end if;
    end process;

    -- Shared state: survives sample_rst until the AXI side has drained.
    p_shared : process(sample_clk, s_core_rst)
    begin
        if s_core_rst = '1' then
            beats     <= (others => '0');
            end_req   <= '0';
            c_base    <= (others => '0');
            c_mask    <= (others => '0');
            push_bin  <= (others => '0');
            push_gray <= (others => '0');
            run_count <= (others => '0');
        elsif rising_edge(sample_clk) then
            if arm_exec = '1' then
                beats  <= (others => '0');
                c_base <= k_base;
                c_mask <= k_mask;
            elsif fifo_wr_en = '1' then
                beats <= beats + 1;
            end if;
            if fifo_wr_en = '1' then
                push_bin  <= push_bin + 1;
                push_gray <= bin2gray(push_bin + 1);
            end if;
            -- End handshake: beats is final once the run is in S_END.
            if s_state = S_END and s_rst_q = '0' and end_req = '0' and done_ack_s = '0' then
                end_req <= '1';
            elsif publish = '1' then
                end_req   <= '0';
                run_count <= run_count + 1;
            end if;
        end if;
    end process;

    -- Result snapshot, then the toggle that tells the seam (one clock later,
    -- so the snapshot is settled before the toggle can be seen).
    p_results : process(sample_clk)
    begin
        if rising_edge(sample_clk) then
            if publish = '1' then
                res_trig_idx   <= trig_idx;
                res_end_idx    <= idx;        -- idx stops at the end count
                res_trig       <= triggered;
                res_full       <= ring_full;
                res_ovf        <= ovf;
                res_abort      <= aborted;
                res_limit      <= limit;
                res_berr_count <= berr_count;
                res_berr_first <= berr_first;
                res_run_count  <= run_count + 1;
            end if;
            if res_pub = '1' then
                res_tog <= not res_tog;
            end if;
        end if;
    end process;

    -- =====================================================================
    --  Sample FIFO
    -- =====================================================================
    u_fifo : entity work.fcapz_async_fifo
        generic map (
            DATA_W               => FIFO_W,
            DEPTH                => FIFO_DEPTH,
            ASYNC_FIFO_IMPL      => ASYNC_FIFO_IMPL,
            XPM_FIFO_MEMORY_TYPE => XPM_FIFO_MEMORY_TYPE
        )
        port map (
            wr_clk => sample_clk, wr_rst => s_core_rst,
            wr_en => fifo_wr_en, wr_data => fifo_wr_data, wr_full => fifo_full,
            wr_rst_busy => fifo_wr_busy, wr_count => open,
            rd_clk => axi_clk, rd_rst => a_fifo_rst,
            rd_en => fifo_rd_en, rd_data => fifo_rd_data, rd_empty => fifo_rd_empty,
            rd_rst_busy => open, rd_count => open
        );

    -- =====================================================================
    --  AXI4 write master (axi_clk)
    -- =====================================================================
    p_axi_sync : process(axi_clk)
    begin
        if rising_edge(axi_clk) then
            if core_rst_q = '1' then
                end_req_sync <= "00";
                push_sync1   <= (others => '0');
                push_sync2   <= (others => '0');
            else
                end_req_sync <= end_req_sync(0) & end_req;
                push_sync1   <= push_gray;
                push_sync2   <= push_sync1;
            end if;
        end if;
    end process;
    end_req_a <= end_req_sync(1);
    push_a    <= gray2bin(push_sync2);

    done_ack <= a_done_ack;

    -- Live AXI error for STATUS, read through the capture side.
    p_a_err_live : process(axi_clk, a_rst)
    begin
        if a_rst = '1' then
            a_err_live <= '0';
        elsif rising_edge(axi_clk) then
            a_err_live <= a_err and not core_rst_q and
                          (b2s(a_state = A_RUN) or (b2s(a_state = A_ACK) and end_req_a));
        end if;
    end process;
    a_err_live_w <= a_err_live;

    -- Beats written to the FIFO and not yet given to a burst.  push_a lags
    -- the writer, so this never overstates what is there.
    avail     <= push_a - res_total;
    remaining <= end_beats - res_beats;
    rem9      <= resize(remaining, 9);
    full_burst_ready <= b2s(avail >= BURST_LEN) and
                        (not end_seen or b2s(remaining >= BURST_LEN));
    last_burst_ready <= end_seen and b2s(remaining /= 0) and b2s(avail >= remaining);
    may_issue <= b2s(a_state = A_RUN) and not drain_q and not srst_req and not a_rst_q and
                 not awvalid_q and b2s(outstanding < MAX_OUTSTANDING) and
                 (full_burst_ready or last_burst_ready);
    issue_len <= BURST_LEN_9 when full_burst_ready = '1' else rem9;

    -- A burst's W beats may go as soon as it is started, before or after
    -- its AW is accepted (AXI4 A3.3.1).
    aw_hs   <= awvalid_q and m_axi_awready;
    w_valid <= b2s(w_beats /= res_beats) and not fifo_rd_empty;
    w_last  <= b2s(w_in_burst = BURST_LEN - 1) or
               (last_short and b2s(w_beats + 1 = res_beats));
    w_hs    <= w_valid and m_axi_wready;
    b_hs    <= m_axi_bvalid;          -- bready is tied high
    a_quiet <= b2s(outstanding = 0);
    run_complete <= end_seen and b2s(res_beats = end_beats) and
                    b2s(w_beats = end_beats) and a_quiet;

    fifo_rd_en <= w_hs;

    -- Partial-beat strobe from the FIFO's valid-sample count (0 = full)
    rd_slots <= unsigned(fifo_rd_data(AXI_DATA_W + SLOT_W - 1 downto AXI_DATA_W));
    g_wstrb : for bl in 0 to BEAT_BYTES - 1 generate
        wstrb_c(bl) <= b2s(rd_slots = 0 or (bl / 2 ** SB_LOG2) < to_integer(rd_slots));
    end generate;

    m_axi_awid    <= (others => '0');
    m_axi_awaddr  <= awaddr_q;
    m_axi_awlen   <= std_logic_vector(awlen_q(7 downto 0) - 1);
    m_axi_awsize  <= std_logic_vector(AWSIZE);
    m_axi_awburst <= "01";          -- INCR
    m_axi_awlock  <= '0';
    m_axi_awcache <= "0011";        -- normal, non-cacheable, bufferable
    m_axi_awprot  <= "000";
    m_axi_awqos   <= "0000";
    m_axi_awvalid <= awvalid_q;
    m_axi_wdata   <= fifo_rd_data(AXI_DATA_W - 1 downto 0);
    m_axi_wstrb   <= wstrb_c;
    m_axi_wlast   <= w_last;
    m_axi_wvalid  <= w_valid;
    m_axi_bready  <= '1';

    p_axi : process(axi_clk, a_rst)
        variable ob : std_logic_vector(1 downto 0);
    begin
        if a_rst = '1' then
            a_state     <= A_IDLE;
            a_done_ack  <= '0';
            end_seen    <= '0';
            end_beats   <= (others => '0');
            res_beats   <= (others => '0');
            res_total   <= (others => '0');
            w_beats     <= (others => '0');
            w_in_burst  <= (others => '0');
            last_short  <= '0';
            outstanding <= (others => '0');
            a_base      <= (others => '0');
            a_mask      <= (others => '0');
            aw_off      <= (others => '0');
            awvalid_q   <= '0';
            awaddr_q    <= (others => '0');
            awlen_q     <= (others => '0');
            a_err       <= '0';
            berr_count  <= (others => '0');
            berr_first  <= "00";
        elsif rising_edge(axi_clk) then
            if core_rst_q = '1' then
                -- The bus is quiet (core_rst_q waits for that): back to idle
                -- together with the FIFO.
                a_state     <= A_IDLE;
                a_done_ack  <= '0';
                end_seen    <= '0';
                res_beats   <= (others => '0');
                res_total   <= (others => '0');
                w_beats     <= (others => '0');
                w_in_burst  <= (others => '0');
                last_short  <= '0';
                outstanding <= (others => '0');
                aw_off      <= (others => '0');
                awvalid_q   <= '0';
                a_err       <= '0';
                berr_count  <= (others => '0');
                berr_first  <= "00";
            else
                -- ---- AW: a burst is started (its beats reserved) when
                --      AWVALID goes up
                if aw_hs = '1' then
                    awvalid_q <= '0';
                elsif may_issue = '1' then
                    awvalid_q  <= '1';
                    awaddr_q   <= a_base or aw_off;
                    awlen_q    <= issue_len;
                    res_beats  <= res_beats + resize(issue_len, PC_W);
                    res_total  <= res_total + resize(issue_len, PC_W);
                    last_short <= b2s(issue_len /= BURST_LEN_9);
                    aw_off     <= std_logic_vector((unsigned(aw_off) +
                                  shift_left(resize(issue_len, AXI_ADDR_W), BEAT_LOG2)) and
                                  unsigned(a_mask));
                end if;

                -- ---- W
                if w_hs = '1' then
                    w_beats <= w_beats + 1;
                    if w_last = '1' then
                        w_in_burst <= (others => '0');
                    else
                        w_in_burst <= w_in_burst + 1;
                    end if;
                end if;

                -- ---- B
                ob := (may_issue and not aw_hs) & b_hs;
                case ob is
                    when "10" => outstanding <= outstanding + 1;
                    when "01" => outstanding <= outstanding - 1;
                    when others => null;
                end case;
                if b_hs = '1' and m_axi_bresp /= "00" then
                    if a_err = '0' then
                        berr_first <= m_axi_bresp;
                    end if;
                    a_err <= '1';
                    if berr_count /= x"FFFFFFFF" then
                        berr_count <= berr_count + 1;
                    end if;
                end if;

                -- ---- Run sequencing
                if a_state = A_IDLE then
                    if drain_q = '0' and srst_req = '0' and a_rst_q = '0' and
                       (avail /= 0 or end_req_a = '1') then
                        -- A new run: its settings are static until it is DONE.
                        a_state    <= A_RUN;
                        a_base     <= c_base;
                        a_mask     <= c_mask;
                        aw_off     <= (others => '0');
                        res_beats  <= (others => '0');
                        w_beats    <= (others => '0');
                        w_in_burst <= (others => '0');
                        last_short <= '0';
                        end_seen   <= '0';
                        a_err      <= '0';
                        berr_count <= (others => '0');
                        berr_first <= "00";
                    end if;
                elsif a_state = A_RUN then
                    if end_req_a = '1' and end_seen = '0' then
                        end_seen  <= '1';
                        end_beats <= beats;
                    end if;
                    if run_complete = '1' then
                        a_done_ack <= '1';
                        a_state    <= A_ACK;
                    end if;
                elsif a_state = A_ACK then
                    if end_req_a = '0' then
                        a_done_ack <= '0';
                        a_state    <= A_IDLE;
                    end if;
                else
                    a_state <= A_IDLE;
                end if;
            end if;
        end if;
    end process;

    -- =====================================================================
    --  Status and results in the seam (jtag_clk)
    -- =====================================================================
    -- The seam's copy of the last run's results.  done is set when a new
    -- snapshot arrives and cleared by ARM or a capture-side reset.
    p_seam_results : process(jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            if res_new_j = '1' then
                res_tog_seen <= res_tog_sync(1);
                j_trig_idx   <= res_trig_idx;
                j_end_idx    <= res_end_idx;
                j_berr_count <= res_berr_count;
                j_berr_first <= res_berr_first;
                j_run_count  <= res_run_count;
                j_trig       <= res_trig;
                j_full       <= res_full;
                j_ovf        <= res_ovf;
                j_abort      <= res_abort;
                j_limit      <= res_limit;
                j_aerr       <= b2s(res_berr_count /= 0);
            end if;
            -- A reset wins over results arriving in the same clock: they are
            -- from before it.
            if rst_new_j = '1' or ready_j = '0' then
                j_done <= '0';
            elsif res_new_j = '1' then
                j_done <= '1';
            elsif arm_launch = '1' then
                j_done <= '0';
            end if;
            if arm_launch = '1' then
                flags_stale <= '1';
            elsif cmd_finished = '1' and cmd_nack_j = '0' and cmd_code = CODE_ARM then
                flags_stale <= '0';
            end if;
            if arm_launch = '1' then
                run_out <= '1';
            elsif res_new_j = '1' or rst_new_j = '1' or ready_j = '0' or
                  (cmd_finished = '1' and cmd_nack_j = '1' and cmd_code = CODE_ARM) then
                run_out <= '0';
            end if;
        end if;
    end process;

    -- {axi_err, limit, ring_full, aborted, ovf, triggered, armed, busy}; the
    -- run flags masked while they are an earlier run's.
    lv <= live_sync2 and "00000011" when flags_stale = '1' else live_sync2;
    status_word(31 downto 13) <= (others => '0');
    status_word(12) <= j_limit when j_done = '1' else lv(6);   -- limit
    status_word(11) <= not ready_j or rst_new_j;               -- resetting
    status_word(10) <= cmd_rejected;
    status_word(9)  <= cfg_err;
    status_word(8)  <= j_abort when j_done = '1' else lv(4);   -- aborted
    status_word(7)  <= j_aerr  when j_done = '1' else lv(7);   -- axi_err
    status_word(6)  <= j_ovf   when j_done = '1' else lv(3);   -- overflow
    status_word(5)  <= j_full  when j_done = '1' else lv(5);   -- ring_full
    status_word(4)  <= cmd_pending;
    status_word(3)  <= j_done;                                 -- done
    status_word(2)  <= j_trig  when j_done = '1' else lv(2);   -- triggered
    status_word(1)  <= lv(1);                                  -- armed
    status_word(0)  <= lv(0);                                  -- busy

    trig_idx64 <= resize(j_trig_idx, 64);
    end_idx64  <= resize(j_end_idx, 64);
    -- The launched run's settings: k_* change only at arm_launch, in this
    -- clock domain, and never while a run is outstanding (run_out).
    run_base64 <= resize(unsigned(k_base), 64);
    run_size64 <= (others => '0') when k_gen = 0 else resize(unsigned(k_mask), 64) + 1;

    p_rdata : process(jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            jtag_rdata <= (others => '0');
        elsif rising_edge(jtag_clk) then
            case to_integer(unsigned(jtag_addr)) is
                when ADDR_VERSION     => jtag_rdata <= FCAPZ_DCB_VERSION_REG;
                when ADDR_STATUS      => jtag_rdata <= status_word;
                when ADDR_SAMPLE_W    => jtag_rdata <= std_logic_vector(to_unsigned(SAMPLE_W, 32));
                when ADDR_GEOMETRY    => jtag_rdata <= std_logic_vector(MAX_OUTS_4 & "000" & BURST_LEN_9 & DATA_W_16);
                when ADDR_FIFO_DEPTH  => jtag_rdata <= std_logic_vector(to_unsigned(FIFO_DEPTH, 32));
                when ADDR_BASE_LO     => jtag_rdata <= r_base_lo;
                when ADDR_BASE_HI     => jtag_rdata <= r_base_hi;
                when ADDR_SIZE_LO     => jtag_rdata <= r_size_lo;
                when ADDR_SIZE_HI     => jtag_rdata <= r_size_hi;
                when ADDR_POSTTRIG    => jtag_rdata <= r_post;
                when ADDR_ALIGN       => jtag_rdata <= x"00" & std_logic_vector(ALIGN_MAX_8) & x"00" & std_logic_vector(r_align);
                when ADDR_TRIG_CFG    => jtag_rdata <= ZERO30 & r_wait_full & r_trig_en;
                when ADDR_AXI_ADDR_W  => jtag_rdata <= std_logic_vector(to_unsigned(AXI_ADDR_W, 32));
                when ADDR_TRIG_IDX_LO => jtag_rdata <= std_logic_vector(trig_idx64(31 downto 0));
                when ADDR_TRIG_IDX_HI => jtag_rdata <= std_logic_vector(trig_idx64(63 downto 32));
                when ADDR_END_IDX_LO  => jtag_rdata <= std_logic_vector(end_idx64(31 downto 0));
                when ADDR_END_IDX_HI  => jtag_rdata <= std_logic_vector(end_idx64(63 downto 32));
                when ADDR_BERR_COUNT  => jtag_rdata <= std_logic_vector(j_berr_count);
                when ADDR_BERR_FIRST  => jtag_rdata <= ZERO30 & j_berr_first;
                when ADDR_RUN_COUNT   => jtag_rdata <= x"0000" & std_logic_vector(j_run_count);
                when ADDR_FEATURES    => jtag_rdata <= FEATURES;
                when ADDR_RUN_GEN     => jtag_rdata <= std_logic_vector(k_gen);
                when ADDR_RUN_BASE_LO => jtag_rdata <= std_logic_vector(run_base64(31 downto 0));
                when ADDR_RUN_BASE_HI => jtag_rdata <= std_logic_vector(run_base64(63 downto 32));
                when ADDR_RUN_SIZE_LO => jtag_rdata <= std_logic_vector(run_size64(31 downto 0));
                when ADDR_RUN_SIZE_HI => jtag_rdata <= std_logic_vector(run_size64(63 downto 32));
                when ADDR_RUN_POST    => jtag_rdata <= k_post;
                when ADDR_RUN_CFG     =>
                    if k_gen = 0 then
                        jtag_rdata <= (others => '0');
                    else
                        jtag_rdata <= ZERO22 & k_wait_full & k_trig_en &
                                      std_logic_vector(k_align);
                    end if;
                when ADDR_SEQ         => jtag_rdata <= std_logic_vector(seq);
                when ADDR_OWNER       => jtag_rdata <= r_owner;
                when ADDR_RUN_OWNER   => jtag_rdata <= k_owner;
                when others           => jtag_rdata <= (others => '0');
            end case;
        end if;
    end process;

    -- jtag_rd_en and m_axi_bid are not needed: every register reads without
    -- side effects, and bready is tied high.
end architecture rtl;
