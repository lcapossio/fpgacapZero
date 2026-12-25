-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- VHDL mirror of rtl/fcapz_ela_tiny.v: the smallest fcapz ELA core.  See the
-- Verilog source for what it keeps and leaves out; the register map, the
-- ARM / RESET protocol and the readout are the same here, statement for
-- statement.  Covered by the shared and tiny-only cocotb tests
-- (sim/run_cocotb_ela.py --core tiny --hdl vhdl).

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_pkg.all;
use work.fcapz_util_pkg.all;

entity fcapz_ela_tiny is
    generic (
        SAMPLE_W    : positive := 8;
        DEPTH       : positive := 1024;
        STARTUP_ARM : natural  := 0   -- 1 = arm automatically after reset/programming
    );
    port (
        sample_clk       : in  std_logic;
        sample_rst       : in  std_logic;
        probe_in         : in  std_logic_vector(SAMPLE_W - 1 downto 0);

        -- Kept for port compatibility with fcapz_ela: no external trigger.
        trigger_in       : in  std_logic;
        trigger_out      : out std_logic;
        armed_out        : out std_logic;

        jtag_clk         : in  std_logic;
        jtag_rst         : in  std_logic;
        jtag_wr_en       : in  std_logic;
        jtag_rd_en       : in  std_logic;
        jtag_addr        : in  std_logic_vector(15 downto 0);
        jtag_wdata       : in  std_logic_vector(31 downto 0);
        jtag_rdata       : out std_logic_vector(31 downto 0);

        -- Burst read port (jtag_clk domain), as on fcapz_ela.
        burst_rd_addr    : in  std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0);
        burst_rd_active  : in  std_logic;
        burst_rd_data    : out std_logic_vector(SAMPLE_W - 1 downto 0);
        burst_rd_ts_data : out std_logic_vector(0 downto 0);
        burst_start      : out std_logic;
        burst_timestamp  : out std_logic;
        burst_start_ptr  : out std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0)
    );
end entity fcapz_ela_tiny;

architecture rtl of fcapz_ela_tiny is

    function is_power_of_two(n : positive) return boolean is
        variable v : positive := n;
    begin
        while v > 1 loop
            if (v mod 2) /= 0 then
                return false;
            end if;
            v := v / 2;
        end loop;
        return true;
    end function;

    function bool_to_sl(b : boolean) return std_logic is
    begin
        if b then
            return '1';
        end if;
        return '0';
    end function;

    constant PTR_W : positive := fcapz_clog2(DEPTH);
    constant LEN_W : positive := fcapz_clog2(DEPTH + 1);
    constant STARTUP_ARM_SL : std_logic := bool_to_sl(STARTUP_ARM /= 0);

    -- ---- Register map (shared with fcapz_ela) ------------------------------
    constant ADDR_VERSION      : natural := 16#0000#;
    constant ADDR_CTRL         : natural := 16#0004#;
    constant ADDR_STATUS       : natural := 16#0008#;
    constant ADDR_SAMPLE_W     : natural := 16#000C#;
    constant ADDR_DEPTH        : natural := 16#0010#;
    constant ADDR_PRETRIG      : natural := 16#0014#;
    constant ADDR_POSTTRIG     : natural := 16#0018#;
    constant ADDR_CAPTURE_LEN  : natural := 16#001C#;
    constant ADDR_TRIG_MODE    : natural := 16#0020#;
    constant ADDR_TRIG_VALUE   : natural := 16#0024#;
    constant ADDR_TRIG_MASK    : natural := 16#0028#;
    constant ADDR_BURST_PTR    : natural := 16#002C#;
    constant ADDR_FEATURES     : natural := 16#003C#;
    constant ADDR_NUM_CHAN     : natural := 16#00A4#;
    constant ADDR_NUM_SEGMENTS : natural := 16#00B8#;
    constant ADDR_SEG_STATUS   : natural := 16#00BC#;
    constant ADDR_SEG_START    : natural := 16#00C8#;
    constant ADDR_STARTUP_ARM  : natural := 16#00D8#;
    constant ADDR_COMPARE_CAPS : natural := 16#00E0#;
    constant ADDR_DATA_BASE    : natural := 16#0100#;

    -- FEATURES: TRIG_STAGES=1, NUM_CHANNELS=1, NUM_SEGMENTS=1, nothing else.
    constant FEATURES     : std_logic_vector(31 downto 0) := x"00010101";
    -- COMPARE_CAPS: as fcapz_ela with REL_COMPARE=0 and every option off,
    -- less [20] DATA_OFFSET and [21] CAPTURE_GEN (see fcapz_ela_tiny.v).
    constant COMPARE_CAPS : std_logic_vector(31 downto 0) := x"004A01C3";

    constant LEN_ZERO : unsigned(LEN_W - 1 downto 0) := (others => '0');
    constant PTR_ZERO : unsigned(PTR_W - 1 downto 0) := (others => '0');
    constant S_ZERO   : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '0');
    constant S_ONES   : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '1');

    -- ---- JTAG-domain registers ---------------------------------------------
    signal jtag_pretrig_len  : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal jtag_posttrig_len : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal jtag_trig_mode    : std_logic_vector(1 downto 0) := "01";  -- [0] value_match, [1] edge_detect
    signal jtag_trig_value   : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '0');
    signal jtag_trig_mask    : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '1');
    signal jtag_startup_arm  : std_logic := STARTUP_ARM_SL;
    signal arm_toggle_jtag   : std_logic := '0';
    signal reset_toggle_jtag : std_logic := '0';

    -- Snapshot taken by every CTRL write that arms or resets.
    signal pretrig_len_hold  : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal posttrig_len_hold : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal trig_mode_hold    : std_logic_vector(1 downto 0) := "00";
    signal trig_value_hold   : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '0');
    signal trig_mask_hold    : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '0');
    signal startup_arm_hold  : std_logic := STARTUP_ARM_SL;
    signal hold_valid        : std_logic := '0';

    signal ctrl_cmd_write : std_logic;

    -- *_hold resets only while both resets are asserted (see fcapz_ela_tiny.v).
    signal hold_rst        : std_logic;

    -- ---- CDC: ARM / RESET toggles into sample_clk ---------------------------
    signal arm_toggle_sync1, arm_toggle_sync2   : std_logic := '0';
    signal arm_toggle_sync3, arm_toggle_sync4   : std_logic := '0';
    signal reset_toggle_sync1, reset_toggle_sync2 : std_logic := '0';
    signal reset_toggle_sync3, reset_toggle_sync4, reset_toggle_sync5 : std_logic := '0';
    signal startup_arm_pending : std_logic := STARTUP_ARM_SL;

    signal arm_pulse         : std_logic;
    -- Commands inside their synchronizer when sample_rst is released are
    -- dropped (see fcapz_ela_tiny.v).
    signal sample_rst_guard  : std_logic_vector(2 downto 0) := "111";
    signal cmd_drop          : std_logic;
    signal cmd_taken         : std_logic;
    signal startup_arm_pulse : std_logic;
    signal any_arm_pulse     : std_logic;
    signal reset_pulse       : std_logic;
    signal capture_restart   : std_logic;

    -- ---- CDC: ARM / RESET in flight (STATUS[4]) ---------------------------
    signal arm_ack_sync1, arm_ack_sync2     : std_logic := '0';
    signal reset_ack_sync1, reset_ack_sync2 : std_logic := '0';
    signal startup_pend_sync1 : std_logic := STARTUP_ARM_SL;
    signal startup_pend_sync2 : std_logic := STARTUP_ARM_SL;
    signal ctrl_cmd_busy : std_logic;

    -- ---- CDC: polled status bits (see fcapz_ela_tiny.v) ---------------------
    signal armed_sync1, armed_sync2         : std_logic := '0';
    signal triggered_sync1, triggered_sync2 : std_logic := '0';
    signal overflow_sync1, overflow_sync2   : std_logic := '0';

    -- ---- Settings taken by an arm (see fcapz_ela_tiny.v) --------------------
    signal cfg_stage_en     : std_logic;
    signal cfg_staged       : std_logic := '0';
    signal arm_pretrig_len  : unsigned(LEN_W - 1 downto 0);
    signal arm_posttrig_len : unsigned(LEN_W - 1 downto 0);
    signal arm_trig_mode    : std_logic_vector(1 downto 0);

    -- ---- Settings latched on arm (sample_clk) -------------------------------
    signal pretrig_len  : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal posttrig_len : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal trig_mode    : std_logic_vector(1 downto 0) := "00";
    signal trig_value   : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '0');
    signal trig_mask    : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '1');

    -- ---- Trigger compare -----------------------------------------------------
    signal probe_prev  : std_logic_vector(SAMPLE_W - 1 downto 0) := (others => '0');
    signal cmp_eq      : std_logic;
    signal cmp_changed : std_logic;
    signal trigger_hit : std_logic;

    -- ---- Capture state machine ---------------------------------------------
    -- Configuration-time values, as fcapz_ela sets them.
    signal armed          : std_logic := '0';
    signal triggered      : std_logic := '0';
    signal done           : std_logic := '0';
    signal overflow       : std_logic := '0';
    signal wr_ptr         : unsigned(PTR_W - 1 downto 0) := (others => '0');
    signal trig_ptr       : unsigned(PTR_W - 1 downto 0) := (others => '0');
    signal start_ptr      : unsigned(PTR_W - 1 downto 0) := (others => '0');
    signal post_left      : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal post_left_zero : std_logic := '1';
    signal post_left_one  : std_logic := '0';
    signal pre_count      : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal capture_len    : unsigned(LEN_W - 1 downto 0) := (others => '0');

    signal pretrigger_ready   : std_logic;
    signal config_capture_len : unsigned(LEN_W downto 0);
    signal capture_len_next   : unsigned(LEN_W downto 0);
    signal trigger_commit_now : std_logic;
    signal post_store_now     : std_logic;
    signal post_done_now      : std_logic;
    signal mem_we_a           : std_logic;
    signal capture_start_ptr  : unsigned(PTR_W - 1 downto 0);

    -- ---- Sample buffer -------------------------------------------------------
    signal mem_addr_b : unsigned(PTR_W - 1 downto 0);
    signal mem_dout_b : std_logic_vector(SAMPLE_W - 1 downto 0);

    -- ---- CDC: finished-capture snapshot -------------------------------------
    signal rb_done_d             : std_logic := '0';
    signal cmd_dropped_q         : std_logic := '0';  -- see fcapz_ela
    signal rb_meta_pending       : std_logic := '1';
    signal rb_meta_used          : std_logic := '0';  -- an event since the last full reset
    signal rb_meta_toggle_sample : std_logic := '0';
    signal rb_meta_ack_sync1, rb_meta_ack_sync2 : std_logic := '0';
    signal rb_done_sample        : std_logic := '0';
    signal rb_gen_sample         : std_logic_vector(1 downto 0) := "00";
    signal rb_valid_sample       : std_logic := '0';
    signal rb_capture_len_sample : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal rb_start_ptr_sample   : unsigned(PTR_W - 1 downto 0) := (others => '0');

    signal rb_meta_toggle_sync1, rb_meta_toggle_sync2 : std_logic := '0';
    signal rb_meta_ack_toggle_jtag : std_logic := '0';
    signal rb_done_jtag            : std_logic := '0';
    signal rb_capture_len_jtag     : unsigned(LEN_W - 1 downto 0) := (others => '0');
    signal rb_start_ptr_jtag       : unsigned(PTR_W - 1 downto 0) := (others => '0');

    signal rb_meta_busy  : std_logic;
    signal rb_meta_event : std_logic;
    signal rb_meta_send  : std_logic;
    signal rb_meta_copy   : std_logic;
    signal rb_meta_take   : std_logic;

    signal burst_start_r     : std_logic := '0';
    signal burst_start_ptr_r : unsigned(PTR_W - 1 downto 0) := (others => '0');

    -- ---- DATA window readout (jtag_clk) -------------------------------------
    signal datawin_hit     : std_logic;
    signal datawin_index   : unsigned(13 downto 0);
    signal datawin_oob     : std_logic;
    signal datawin_reply_q : std_logic := '0';
    signal datawin_zero_q  : std_logic := '0';
    signal jtag_rdata_mux  : std_logic_vector(31 downto 0);
    signal jtag_rdata_r    : std_logic_vector(31 downto 0) := (others => '0');

begin

    -- ---- Parameter checks ----------------------------------------------------
    assert SAMPLE_W >= 1 and SAMPLE_W <= 32
        report "fcapz_ela_tiny: SAMPLE_W must be 1..32"
        severity failure;
    assert DEPTH >= 4 and DEPTH <= 8192 and is_power_of_two(DEPTH)
        report "fcapz_ela_tiny: DEPTH must be a power of two, 4..8192"
        severity failure;

    ctrl_cmd_write <= '1' when jtag_wr_en = '1' and jtag_rst = '0' and to_integer(unsigned(jtag_addr)) = ADDR_CTRL
                               and (jtag_wdata(0) = '1' or jtag_wdata(1) = '1')
                      else '0';

    -- ---- Handshake state ---------------------------------------------------
    -- As in fcapz_ela: the toggles and their synchronizers have no reset, so
    -- a reset of either domain neither makes nor replays an event in the
    -- other, and *_hold resets only while both resets are asserted.
    -- hold_rst also clears the valid bits of what is still crossing
    -- (hold_valid, rb_valid_sample), which is then ignored on arrival.
    -- The AND can glitch on unrelated resets; see fcapz_ela.
    hold_rst <= jtag_rst and sample_rst;

    -- CTRL=3 is RESET then ARM, sent as one RESET whose startup arm the
    -- snapshot forces (startup_arm_hold): two toggles would cross in either
    -- order.
    p_ctrl_toggle : process (jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            if ctrl_cmd_write = '1' then
                if jtag_wdata(0) = '1' and jtag_wdata(1) = '0' then
                    arm_toggle_jtag <= not arm_toggle_jtag;
                end if;
                if jtag_wdata(1) = '1' then
                    reset_toggle_jtag <= not reset_toggle_jtag;
                end if;
            end if;
        end if;
    end process;

    p_jtag_regs : process (jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            jtag_pretrig_len  <= (others => '0');
            jtag_posttrig_len <= (others => '0');
            jtag_trig_mode    <= "01";
            jtag_trig_value   <= (others => '0');
            jtag_trig_mask    <= (others => '1');
            jtag_startup_arm  <= STARTUP_ARM_SL;
        elsif rising_edge(jtag_clk) then
            if jtag_wr_en = '1' then
                case to_integer(unsigned(jtag_addr)) is
                    when ADDR_PRETRIG =>
                        jtag_pretrig_len  <= unsigned(jtag_wdata(LEN_W - 1 downto 0));
                    when ADDR_POSTTRIG =>
                        jtag_posttrig_len <= unsigned(jtag_wdata(LEN_W - 1 downto 0));
                    when ADDR_TRIG_MODE =>
                        jtag_trig_mode    <= jtag_wdata(1 downto 0);
                    when ADDR_TRIG_VALUE =>
                        jtag_trig_value   <= jtag_wdata(SAMPLE_W - 1 downto 0);
                    when ADDR_TRIG_MASK =>
                        jtag_trig_mask    <= jtag_wdata(SAMPLE_W - 1 downto 0);
                    when ADDR_STARTUP_ARM =>
                        jtag_startup_arm  <= jtag_wdata(0);
                    when others =>
                        null;
                end case;
            end if;
        end if;
    end process;

    -- Reset values are those a startup arm after a full reset reads, as in
    -- fcapz_ela: the snapshot has not been taken yet.
    p_hold : process (jtag_clk, hold_rst)
    begin
        if hold_rst = '1' then
            hold_valid        <= '0';
            pretrig_len_hold  <= (others => '0');
            posttrig_len_hold <= (others => '0');
            trig_mode_hold    <= "00";
            trig_value_hold   <= (others => '0');
            trig_mask_hold    <= (others => '0');
            startup_arm_hold  <= STARTUP_ARM_SL;
        elsif rising_edge(jtag_clk) then
            if ctrl_cmd_write = '1' then
                hold_valid        <= '1';
                pretrig_len_hold  <= jtag_pretrig_len;
                posttrig_len_hold <= jtag_posttrig_len;
                trig_mode_hold    <= jtag_trig_mode;
                trig_value_hold   <= jtag_trig_value;
                trig_mask_hold    <= jtag_trig_mask;
                startup_arm_hold  <= jtag_startup_arm or (jtag_wdata(0) and jtag_wdata(1));
            end if;
        end if;
    end process;

    -- ---- CDC: ARM / RESET toggles into sample_clk ---------------------------
    p_sample_rst_guard : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            sample_rst_guard <= "111";
        elsif rising_edge(sample_clk) then
            sample_rst_guard <= sample_rst_guard(1 downto 0) & '0';
        end if;
    end process;
    -- A command that arrives with its settings gone (cfg_staged clear) was
    -- sent before a reset of both domains: dropped too.
    cmd_drop <= sample_rst_guard(2) or not cfg_staged;

    cmd_taken         <= (arm_toggle_sync3 xor arm_toggle_sync4) or
                         (reset_toggle_sync3 xor reset_toggle_sync4);
    arm_pulse         <= (arm_toggle_sync3 xor arm_toggle_sync4) and not cmd_drop;
    startup_arm_pulse <= startup_arm_pending;
    any_arm_pulse     <= arm_pulse or startup_arm_pulse;
    reset_pulse       <= (reset_toggle_sync3 xor reset_toggle_sync4) and not cmd_drop;
    capture_restart   <= any_arm_pulse or reset_pulse;

    p_cmd_sync : process (sample_clk)
    begin
        if rising_edge(sample_clk) then
            arm_toggle_sync1   <= arm_toggle_jtag;
            arm_toggle_sync2   <= arm_toggle_sync1;
            arm_toggle_sync3   <= arm_toggle_sync2;
            arm_toggle_sync4   <= arm_toggle_sync3;
            reset_toggle_sync1 <= reset_toggle_jtag;
            reset_toggle_sync2 <= reset_toggle_sync1;
            reset_toggle_sync3 <= reset_toggle_sync2;
            reset_toggle_sync4 <= reset_toggle_sync3;
            reset_toggle_sync5 <= reset_toggle_sync4;
        end if;
    end process;

    p_startup_pending : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            startup_arm_pending <= STARTUP_ARM_SL;
        elsif rising_edge(sample_clk) then
            -- A soft reset re-arms on the next clock if STARTUP_ARM is set.
            if reset_pulse = '1' then
                startup_arm_pending <= startup_arm_hold;
            elsif startup_arm_pulse = '1' then
                startup_arm_pending <= '0';
            end if;
        end if;
    end process;

    -- ---- CDC: ARM / RESET in flight (STATUS[4]) ---------------------------
    p_ack_sync : process (jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            arm_ack_sync1   <= arm_toggle_sync4;
            arm_ack_sync2   <= arm_ack_sync1;
            reset_ack_sync1 <= reset_toggle_sync5;
            reset_ack_sync2 <= reset_ack_sync1;
        end if;
    end process;

    p_startup_pend_sync : process (jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            startup_pend_sync1 <= STARTUP_ARM_SL;
            startup_pend_sync2 <= STARTUP_ARM_SL;
        elsif rising_edge(jtag_clk) then
            startup_pend_sync1 <= startup_arm_pending;
            startup_pend_sync2 <= startup_pend_sync1;
        end if;
    end process;

    ctrl_cmd_busy <= (arm_toggle_jtag xor arm_ack_sync2) or
                     (reset_toggle_jtag xor reset_ack_sync2) or
                     startup_pend_sync2;

    -- ---- CDC: polled status bits (armed / triggered / overflow) ------------
    p_status_sync : process (jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            armed_sync1     <= '0'; armed_sync2     <= '0';
            triggered_sync1 <= '0'; triggered_sync2 <= '0';
            overflow_sync1  <= '0'; overflow_sync2  <= '0';
        elsif rising_edge(jtag_clk) then
            armed_sync1     <= armed;     armed_sync2     <= armed_sync1;
            triggered_sync1 <= triggered; triggered_sync2 <= triggered_sync1;
            overflow_sync1  <= overflow;  overflow_sync2  <= overflow_sync1;
        end if;
    end process;

    -- ---- Settings taken by an arm (sample_clk) ------------------------------
    -- After a reset of sample_rst alone a startup arm reads the reset values,
    -- as fcapz_ela's *_stage registers hold them (see fcapz_ela_tiny.v).
    cfg_stage_en <= (arm_toggle_sync2 xor arm_toggle_sync3) or
                    (reset_toggle_sync2 xor reset_toggle_sync3);

    p_cfg_staged : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            cfg_staged <= '0';
        elsif rising_edge(sample_clk) then
            if cfg_stage_en = '1' then
                cfg_staged <= hold_valid;
            end if;
        end if;
    end process;

    arm_pretrig_len  <= pretrig_len_hold  when cfg_staged = '1' else (others => '0');
    arm_posttrig_len <= posttrig_len_hold when cfg_staged = '1' else (others => '0');
    arm_trig_mode    <= trig_mode_hold    when cfg_staged = '1' else "00";

    -- ---- Settings latched on arm (sample_clk) -------------------------------
    p_settings : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            pretrig_len  <= (others => '0');
            posttrig_len <= (others => '0');
            trig_mode    <= "00";
            trig_value   <= (others => '0');
            trig_mask    <= (others => '1');
        elsif rising_edge(sample_clk) then
            if any_arm_pulse = '1' then
                pretrig_len  <= arm_pretrig_len;
                posttrig_len <= arm_posttrig_len;
                trig_mode    <= arm_trig_mode;
                trig_value   <= trig_value_hold;
                trig_mask    <= trig_mask_hold;
            end if;
        end if;
    end process;

    -- ---- Trigger compare -----------------------------------------------------
    p_probe_prev : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            probe_prev <= (others => '0');
        elsif rising_edge(sample_clk) then
            probe_prev <= probe_in;
        end if;
    end process;

    cmp_eq      <= '1' when ((probe_in xor trig_value) and trig_mask) = S_ZERO else '0';
    cmp_changed <= '1' when ((probe_in xor probe_prev) and trig_mask) /= S_ZERO else '0';
    -- TRIG_MODE 0/1 value match, 2 change, 3 either (fcapz_ela modes 0/8/9).
    trigger_hit <= (cmp_changed or (trig_mode(0) and cmp_eq)) when trig_mode(1) = '1'
                   else cmp_eq;

    -- ---- Capture state machine ---------------------------------------------
    pretrigger_ready   <= '1' when pre_count >= pretrig_len else '0';
    -- One bit wider than a length so DEPTH + DEPTH - 1 + 1 cannot wrap.
    config_capture_len <= resize(arm_pretrig_len, LEN_W + 1)
                          + resize(arm_posttrig_len, LEN_W + 1) + 1;
    capture_len_next   <= resize(pretrig_len, LEN_W + 1)
                          + resize(posttrig_len, LEN_W + 1) + 1;
    trigger_commit_now <= armed and not done and not triggered and not capture_restart
                          and pretrigger_ready and trigger_hit;
    post_store_now     <= armed and not done and triggered and not post_left_zero;
    post_done_now      <= post_left_zero or post_left_one;
    -- Every clock stores a sample until the capture is done.
    mem_we_a           <= (not done and not triggered) or post_store_now;
    capture_start_ptr  <= trig_ptr - pretrig_len(PTR_W - 1 downto 0);

    p_capture : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            armed          <= '0';
            triggered      <= '0';
            done           <= '0';
            overflow       <= '0';
            wr_ptr         <= (others => '0');
            trig_ptr       <= (others => '0');
            start_ptr      <= (others => '0');
            post_left      <= (others => '0');
            post_left_zero <= '1';
            post_left_one  <= '0';
            pre_count      <= (others => '0');
            capture_len    <= (others => '0');
        elsif rising_edge(sample_clk) then
            if reset_pulse = '1' then
                armed          <= '0';
                triggered      <= '0';
                done           <= '0';
                overflow       <= '0';
                wr_ptr         <= (others => '0');
                post_left      <= (others => '0');
                post_left_zero <= '1';
                post_left_one  <= '0';
                pre_count      <= (others => '0');
                capture_len    <= (others => '0');
            end if;

            if done = '1' then
                armed          <= '0';
                post_left      <= (others => '0');
                post_left_zero <= '1';
                post_left_one  <= '0';
                -- Writes are frozen while done is held: the next arm refills
                -- the pre-arm history.
                pre_count      <= (others => '0');
            end if;

            if any_arm_pulse = '1' then
                armed          <= '1';
                triggered      <= '0';
                done           <= '0';
                post_left      <= (others => '0');
                post_left_zero <= '1';
                post_left_one  <= '0';
                if triggered = '1' then
                    pre_count  <= (others => '0');
                end if;
                if config_capture_len > to_unsigned(DEPTH, LEN_W + 1) then
                    overflow <= '1';
                else
                    overflow <= '0';
                end if;
            end if;

            -- Idle: keep the buffer rolling.  A soft reset restarts the ring.
            if armed = '0' and done = '0' and reset_pulse = '0' then
                if mem_we_a = '1' then
                    wr_ptr <= wr_ptr + 1;
                end if;
                -- pre_count counts the whole ring, so the next arm finds
                -- the history whatever its pre-trigger length.
                if pre_count /= to_unsigned(DEPTH, LEN_W) then
                    pre_count <= pre_count + 1;
                end if;
            end if;

            if armed = '1' and done = '0' and mem_we_a = '1' and reset_pulse = '0' then
                wr_ptr <= wr_ptr + 1;
            end if;

            if armed = '1' and done = '0' and capture_restart = '0' then
                if triggered = '0' and trigger_commit_now = '0' and pretrigger_ready = '0' then
                    pre_count <= pre_count + 1;
                end if;

                if triggered = '0' then
                    if pretrigger_ready = '1' and trigger_hit = '1' then
                        triggered      <= '1';
                        trig_ptr       <= wr_ptr;
                        post_left      <= posttrig_len;
                        post_left_zero <= bool_to_sl(posttrig_len = LEN_ZERO);
                        post_left_one  <= bool_to_sl(posttrig_len = 1);
                        capture_len    <= capture_len_next(LEN_W - 1 downto 0);
                    end if;
                elsif post_done_now = '1' then
                    done      <= '1';
                    armed     <= '0';
                    start_ptr <= capture_start_ptr;
                else
                    post_left      <= post_left - 1;
                    post_left_zero <= '0';
                    post_left_one  <= bool_to_sl(post_left = 2);
                end if;
            end if;
        end if;
    end process;

    armed_out        <= armed;
    trigger_out      <= '0';
    burst_timestamp  <= '0';
    burst_rd_ts_data <= "0";

    -- ---- Sample buffer -------------------------------------------------------
    u_samplebuf : entity work.fcapz_dpram
        generic map (
            WIDTH => SAMPLE_W,
            DEPTH => DEPTH
        )
        port map (
            clk_a  => sample_clk,
            we_a   => mem_we_a,
            addr_a => std_logic_vector(wr_ptr),
            din_a  => probe_in,
            dout_a => open,
            clk_b  => jtag_clk,
            addr_b => std_logic_vector(mem_addr_b),
            dout_b => mem_dout_b
        );

    burst_rd_data <= mem_dout_b;

    -- ---- CDC: finished-capture snapshot -------------------------------------
    rb_meta_busy  <= rb_meta_toggle_sample xor rb_meta_ack_sync2;
    rb_meta_event <= (done and not rb_done_d) or (cmd_dropped_q and done);

    -- Nothing is sent while a startup arm is pending, or during and right
    -- after sample_rst (see fcapz_ela_tiny.v).
    rb_meta_send  <= '1' when rb_meta_busy = '0' and startup_arm_pending = '0'
                              and sample_rst_guard(2) = '0'
                              and ((rb_meta_pending = '1' and (rb_meta_used = '1' or rb_valid_sample = '1'))
                                   or rb_meta_event = '1')
                     else '0';

    p_rb_hs : process (sample_clk)
    begin
        if rising_edge(sample_clk) then
            rb_meta_ack_sync1 <= rb_meta_ack_toggle_jtag;
            rb_meta_ack_sync2 <= rb_meta_ack_sync1;
            if rb_meta_send = '1' then
                rb_meta_toggle_sample <= not rb_meta_toggle_sample;
            end if;
        end if;
    end process;

    -- A sample-side reset sends a snapshot of the reset state, unless jtag_clk
    -- holds it already (rb_meta_used, see fcapz_ela).
    p_rb_pending : process (sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            rb_meta_pending <= '1';
            rb_done_d       <= '0';
            cmd_dropped_q   <= '0';
        elsif rising_edge(sample_clk) then
            rb_done_d     <= done;
            cmd_dropped_q <= cmd_taken and cmd_drop;
            if rb_meta_send = '1' then
                rb_meta_pending <= '0';
            elsif rb_meta_event = '1' then
                rb_meta_pending <= '1';
            end if;
        end if;
    end process;

    p_rb_used : process (sample_clk, hold_rst)
    begin
        if hold_rst = '1' then
            rb_meta_used <= '0';
        elsif rising_edge(sample_clk) then
            if rb_meta_event = '1' then
                rb_meta_used <= '1';
            end if;
        end if;
    end process;

    -- No reset: the snapshot must not change while it crosses.
    p_rb_sample : process (sample_clk)
    begin
        if rising_edge(sample_clk) then
            if rb_meta_send = '1' then
                rb_done_sample        <= done;
                rb_gen_sample         <= arm_toggle_sync4 & reset_toggle_sync4;
                rb_capture_len_sample <= capture_len;
                rb_start_ptr_sample   <= start_ptr;
            end if;
        end if;
    end process;

    -- A reset of both domains drops the snapshot in flight.
    p_rb_valid : process (sample_clk, hold_rst)
    begin
        if hold_rst = '1' then
            rb_valid_sample <= '0';
        elsif rising_edge(sample_clk) then
            if rb_meta_send = '1' then
                rb_valid_sample <= '1';
            end if;
        end if;
    end process;

    -- A snapshot that arrives while jtag_rst is asserted is copied after it;
    -- one that is no longer valid is acknowledged, not copied.
    rb_meta_take <= '1' when rb_meta_toggle_sync2 /= rb_meta_ack_toggle_jtag and jtag_rst = '0'
                    else '0';
    rb_meta_copy <= rb_meta_take and rb_valid_sample;

    p_rb_ack : process (jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            rb_meta_toggle_sync1 <= rb_meta_toggle_sample;
            rb_meta_toggle_sync2 <= rb_meta_toggle_sync1;
            if rb_meta_take = '1' then
                rb_meta_ack_toggle_jtag <= rb_meta_toggle_sync2;
            end if;
        end if;
    end process;

    p_rb_jtag : process (jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            rb_done_jtag            <= '0';
            rb_capture_len_jtag     <= (others => '0');
            rb_start_ptr_jtag       <= (others => '0');
        elsif rising_edge(jtag_clk) then
            if rb_meta_copy = '1' then
                rb_capture_len_jtag     <= rb_capture_len_sample;
                rb_start_ptr_jtag       <= rb_start_ptr_sample;
                -- Done counts only for the latest ARM / RESET.
                if rb_done_sample = '1'
                   and rb_gen_sample = (arm_toggle_jtag & reset_toggle_jtag) then
                    rb_done_jtag <= '1';
                else
                    rb_done_jtag <= '0';
                end if;
            end if;
            if ctrl_cmd_write = '1' then
                rb_done_jtag <= '0';
            end if;
        end if;
    end process;

    -- ---- Burst start (jtag_clk) ---------------------------------------------
    p_burst : process (jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            burst_start_r     <= '0';
            burst_start_ptr_r <= (others => '0');
        elsif rising_edge(jtag_clk) then
            if jtag_wr_en = '1' and to_integer(unsigned(jtag_addr)) = ADDR_BURST_PTR then
                burst_start_ptr_r <= rb_start_ptr_jtag;
                burst_start_r     <= not burst_start_r;
            end if;
        end if;
    end process;

    burst_start     <= burst_start_r;
    burst_start_ptr <= std_logic_vector(burst_start_ptr_r);

    -- ---- DATA window readout (jtag_clk) -------------------------------------
    datawin_hit   <= '1' when unsigned(jtag_addr) >= ADDR_DATA_BASE else '0';
    datawin_index <= unsigned(jtag_addr(15 downto 2)) - to_unsigned(ADDR_DATA_BASE / 4, 14);
    -- Words past the buffer read 0 too (see fcapz_ela_tiny.v).
    datawin_oob   <= '1' when datawin_index >= DEPTH or
                              datawin_index >= rb_capture_len_jtag else '0';
    mem_addr_b    <= unsigned(burst_rd_addr) when burst_rd_active = '1'
                     else rb_start_ptr_jtag + datawin_index(PTR_W - 1 downto 0);

    p_rdata_mux : process (all)
    begin
        case to_integer(unsigned(jtag_addr)) is
            when ADDR_VERSION =>
                jtag_rdata_mux <= FCAPZ_ELA_VERSION_REG;
            when ADDR_STATUS =>
                jtag_rdata_mux <= (31 downto 5 => '0') & ctrl_cmd_busy & overflow_sync2
                                  & rb_done_jtag & triggered_sync2 & armed_sync2;
            when ADDR_SAMPLE_W =>
                jtag_rdata_mux <= std_logic_vector(to_unsigned(SAMPLE_W, 32));
            when ADDR_DEPTH =>
                jtag_rdata_mux <= std_logic_vector(to_unsigned(DEPTH, 32));
            when ADDR_PRETRIG =>
                jtag_rdata_mux <= std_logic_vector(resize(jtag_pretrig_len, 32));
            when ADDR_POSTTRIG =>
                jtag_rdata_mux <= std_logic_vector(resize(jtag_posttrig_len, 32));
            when ADDR_CAPTURE_LEN =>
                jtag_rdata_mux <= std_logic_vector(resize(rb_capture_len_jtag, 32));
            when ADDR_TRIG_MODE =>
                jtag_rdata_mux <= (31 downto 2 => '0') & jtag_trig_mode;
            when ADDR_TRIG_VALUE =>
                jtag_rdata_mux <= std_logic_vector(resize(unsigned(jtag_trig_value), 32));
            when ADDR_TRIG_MASK =>
                jtag_rdata_mux <= std_logic_vector(resize(unsigned(jtag_trig_mask), 32));
            when ADDR_FEATURES =>
                jtag_rdata_mux <= FEATURES;
            when ADDR_NUM_CHAN =>
                jtag_rdata_mux <= x"00000001";
            when ADDR_NUM_SEGMENTS =>
                jtag_rdata_mux <= x"00000001";
            when ADDR_SEG_STATUS =>
                jtag_rdata_mux <= x"80000000";
            when ADDR_SEG_START =>
                jtag_rdata_mux <= std_logic_vector(resize(rb_start_ptr_jtag, 32));
            when ADDR_STARTUP_ARM =>
                jtag_rdata_mux <= (31 downto 1 => '0') & jtag_startup_arm;
            when ADDR_COMPARE_CAPS =>
                jtag_rdata_mux <= COMPARE_CAPS;
            when others =>
                jtag_rdata_mux <= (others => '0');
        end case;
    end process;

    p_rdata : process (jtag_clk, jtag_rst)
    begin
        if jtag_rst = '1' then
            jtag_rdata_r    <= (others => '0');
            datawin_reply_q <= '0';
            datawin_zero_q  <= '0';
        elsif rising_edge(jtag_clk) then
            datawin_reply_q <= jtag_rd_en and datawin_hit;
            -- A burst owns the RAM read port: the window reads 0 meanwhile.
            datawin_zero_q  <= datawin_oob or burst_rd_active;
            if jtag_rd_en = '1' and datawin_hit = '0' then
                jtag_rdata_r <= jtag_rdata_mux;
            end if;
            if datawin_reply_q = '1' then
                if datawin_zero_q = '1' then
                    jtag_rdata_r <= (others => '0');
                else
                    jtag_rdata_r <= std_logic_vector(resize(unsigned(mem_dout_b), 32));
                end if;
            end if;
        end if;
    end process;

    jtag_rdata <= jtag_rdata_r;

end architecture rtl;
