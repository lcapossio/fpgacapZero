-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- Deep ELA: VHDL translation of rtl/fcapz_ela_deep.v.
--
-- The fcapz_ela trigger engine recording into external memory through a
-- fcapz_dcb recording engine, behind one register seam.  rtl/fcapz_ela_deep.v
-- is the source of truth and documents the run, the register map (the
-- ELA's own, with the recorder's in the page at 0x7F00-0x7FFF) and the v1
-- restrictions; this file follows it signal for signal.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;


entity fcapz_ela_deep is
    generic (
        -- Trigger engine (fcapz_ela)
        SAMPLE_W         : positive := 32;
        TRIG_STAGES      : positive := 1;
        INPUT_PIPE       : natural  := 0;
        EXT_TRIG_EN      : natural  := 0;
        DEFAULT_TRIG_EXT : natural  := 0;
        REL_COMPARE      : natural  := 0;
        DUAL_COMPARE     : natural  := 1;
        WIDE_TRIG        : natural  := 0;
        -- Recording engine (fcapz_dcb)
        AXI_DATA_W       : positive := 128;
        AXI_ADDR_W       : positive := 32;
        AXI_ID_W         : positive := 4;
        BURST_LEN        : positive := 16;
        MAX_OUTSTANDING  : positive := 4;
        FIFO_DEPTH       : positive := 512;
        ASYNC_FIFO_IMPL  : integer  := 0;
        XPM_FIFO_MEMORY_TYPE : string := "auto"
    );
    port (
        sample_clk    : in  std_logic;
        sample_rst    : in  std_logic;
        probe_in      : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        trigger_in    : in  std_logic;     -- ELA external trigger (EXT_TRIG_EN)
        trigger_out   : out std_logic;     -- ELA trigger pulse
        armed_out     : out std_logic;     -- a run is waiting for its trigger

        jtag_clk      : in  std_logic;
        jtag_rst      : in  std_logic;
        jtag_wr_en    : in  std_logic;
        jtag_rd_en    : in  std_logic;
        jtag_addr     : in  std_logic_vector(15 downto 0);
        jtag_wdata    : in  std_logic_vector(31 downto 0);
        jtag_rdata    : out std_logic_vector(31 downto 0);

        axi_clk       : in  std_logic;
        axi_rst       : in  std_logic;
        m_axi_awid    : out std_logic_vector(AXI_ID_W - 1 downto 0);
        m_axi_awaddr  : out std_logic_vector(AXI_ADDR_W - 1 downto 0);
        m_axi_awlen   : out std_logic_vector(7 downto 0);
        m_axi_awsize  : out std_logic_vector(2 downto 0);
        m_axi_awburst : out std_logic_vector(1 downto 0);
        m_axi_awlock  : out std_logic;
        m_axi_awcache : out std_logic_vector(3 downto 0);
        m_axi_awprot  : out std_logic_vector(2 downto 0);
        m_axi_awqos   : out std_logic_vector(3 downto 0);
        m_axi_awvalid : out std_logic;
        m_axi_awready : in  std_logic;
        m_axi_wdata   : out std_logic_vector(AXI_DATA_W - 1 downto 0);
        m_axi_wstrb   : out std_logic_vector(AXI_DATA_W / 8 - 1 downto 0);
        m_axi_wlast   : out std_logic;
        m_axi_wvalid  : out std_logic;
        m_axi_wready  : in  std_logic;
        m_axi_bid     : in  std_logic_vector(AXI_ID_W - 1 downto 0);
        m_axi_bresp   : in  std_logic_vector(1 downto 0);
        m_axi_bvalid  : in  std_logic;
        m_axi_bready  : out std_logic
    );
end entity fcapz_ela_deep;

architecture rtl of fcapz_ela_deep is
    constant DEEP_PAGE     : std_logic_vector(7 downto 0)  := x"7F";  -- recorder registers: 0x7F00-0x7FFF
    constant ELA_CTRL      : std_logic_vector(15 downto 0) := x"0004";
    constant ELA_CAPS      : std_logic_vector(15 downto 0) := x"00E0";
    constant CAPS_HAS_DEEP : std_logic_vector(31 downto 0) := x"01000000";
    constant ELA_DEPTH     : positive := 16;                          -- smallest window; never read

    -- ---- Register seam split
    signal deep_sel  : std_logic;
    signal ela_wr    : std_logic;
    signal ela_rd    : std_logic;
    signal dcb_wr    : std_logic;
    signal dcb_rd    : std_logic;
    signal seq_bump  : std_logic;
    signal dcb_addr  : std_logic_vector(15 downto 0);

    signal rd_dcb_q  : std_logic := '0';
    signal rd_caps_q : std_logic := '0';
    signal ela_rdata, dcb_rdata : std_logic_vector(31 downto 0);

    -- ---- Arming the ELA from the recorder's run
    signal arm_launch  : std_logic;     -- jtag_clk
    signal arm_take    : std_logic;     -- sample_clk: a run started
    signal trig_ready  : std_logic;     -- sample_clk: the run takes a trigger now
    signal dcb_armed   : std_logic;
    signal tap_sample  : std_logic_vector(SAMPLE_W - 1 downto 0);
    signal tap_trigger : std_logic;
    signal dcb_trig    : std_logic;

    signal ela_pend, ela_stage, ela_arm, ela_ours : std_logic;
begin
    deep_sel <= '1' when jtag_addr(15 downto 8) = DEEP_PAGE else '0';
    ela_wr   <= jtag_wr_en and not deep_sel and not (jtag_addr ?= ELA_CTRL);
    ela_rd   <= jtag_rd_en and not deep_sel;
    dcb_wr   <= jtag_wr_en and deep_sel;
    dcb_rd   <= jtag_rd_en and deep_sel;
    -- Any write to the ELA's registers (dropped CTRL included) is an event
    -- for the recorder's SEQ.
    seq_bump <= jtag_wr_en and not deep_sel;
    dcb_addr <= x"00" & jtag_addr(7 downto 0);

    -- Both cores answer a read on the next jtag_clk; the reply comes from
    -- the one the read went to.
    p_rd_sel : process(jtag_clk)
    begin
        if rising_edge(jtag_clk) then
            if jtag_rd_en = '1' then
                rd_dcb_q  <= deep_sel;
                rd_caps_q <= jtag_addr ?= ELA_CAPS;
            end if;
        end if;
    end process;
    jtag_rdata <= dcb_rdata when rd_dcb_q = '1' else
                  (ela_rdata or CAPS_HAS_DEEP) when rd_caps_q = '1' else
                  ela_rdata;

    -- ela_pend: this run has still to arm the ELA.  ela_stage / ela_arm:
    -- the two-clock arming sequence.  ela_ours: the ELA was armed by this
    -- run, so its trigger is this run's.  A run that ends (or triggers by
    -- other means) before the ELA is armed cancels the arming.
    p_arm : process(sample_clk, sample_rst)
    begin
        if sample_rst = '1' then
            ela_pend  <= '0';
            ela_stage <= '0';
            ela_arm   <= '0';
            ela_ours  <= '0';
        elsif rising_edge(sample_clk) then
            ela_stage <= '0';
            ela_arm   <= ela_stage;
            if arm_take = '1' then
                ela_pend <= '1';
                ela_ours <= '0';
            elsif dcb_armed = '0' then
                ela_pend <= '0';
                ela_ours <= '0';
            else
                if ela_pend = '1' and trig_ready = '1' then
                    ela_pend  <= '0';
                    ela_stage <= '1';
                end if;
                if ela_arm = '1' then
                    ela_ours <= '1';
                end if;
            end if;
        end if;
    end process;

    u_ela : entity work.fcapz_ela
        generic map (
            SAMPLE_W => SAMPLE_W, DEPTH => ELA_DEPTH, TRIG_STAGES => TRIG_STAGES,
            STOR_QUAL => 0, NUM_CHANNELS => 1, INPUT_PIPE => INPUT_PIPE, DECIM_EN => 0,
            EXT_TRIG_EN => EXT_TRIG_EN, TIMESTAMP_W => 0, NUM_SEGMENTS => 1, PROBE_MUX_W => 0,
            STARTUP_ARM => 0, DEFAULT_TRIG_EXT => DEFAULT_TRIG_EXT, REL_COMPARE => REL_COMPARE,
            DUAL_COMPARE => DUAL_COMPARE, USER1_DATA_EN => 0, RLE_W => 0, WIDE_TRIG => WIDE_TRIG,
            EXT_ARM_EN => 1
        )
        port map (
            sample_clk => sample_clk, sample_rst => sample_rst, probe_in => probe_in,
            trigger_in => trigger_in, trigger_out => trigger_out, armed_out => open,
            jtag_clk => jtag_clk, jtag_rst => jtag_rst,
            jtag_wr_en => ela_wr, jtag_rd_en => ela_rd, jtag_addr => jtag_addr,
            jtag_wdata => jtag_wdata, jtag_rdata => ela_rdata,
            burst_rd_addr => (others => '0'),
            burst_rd_active => '0',
            burst_rd_data => open, burst_rd_ts_data => open,
            burst_start => open, burst_timestamp => open, burst_start_ptr => open,
            data_rd_en => '0', data_addr => (others => '0'), data_rdata => open,
            done_out => open,
            ext_snapshot => arm_launch, ext_stage => ela_stage, ext_arm => ela_arm,
            tap_sample => tap_sample, tap_trigger => tap_trigger
        );

    dcb_trig <= tap_trigger and ela_ours;

    u_dcb : entity work.fcapz_dcb
        generic map (
            SAMPLE_W => SAMPLE_W, AXI_DATA_W => AXI_DATA_W, AXI_ADDR_W => AXI_ADDR_W,
            AXI_ID_W => AXI_ID_W, BURST_LEN => BURST_LEN, MAX_OUTSTANDING => MAX_OUTSTANDING,
            FIFO_DEPTH => FIFO_DEPTH, ALIGN_MAX => 0, ALIGN_DEFAULT => 0,
            ASYNC_FIFO_IMPL => ASYNC_FIFO_IMPL, XPM_FIFO_MEMORY_TYPE => XPM_FIFO_MEMORY_TYPE
        )
        port map (
            sample_clk => sample_clk, sample_rst => sample_rst,
            probe_in => tap_sample, trigger_in => dcb_trig,
            armed_out => dcb_armed,
            jtag_clk => jtag_clk, jtag_rst => jtag_rst,
            jtag_wr_en => dcb_wr, jtag_rd_en => dcb_rd, jtag_addr => dcb_addr,
            jtag_wdata => jtag_wdata, jtag_rdata => dcb_rdata,
            axi_clk => axi_clk, axi_rst => axi_rst,
            m_axi_awid => m_axi_awid, m_axi_awaddr => m_axi_awaddr, m_axi_awlen => m_axi_awlen,
            m_axi_awsize => m_axi_awsize, m_axi_awburst => m_axi_awburst,
            m_axi_awlock => m_axi_awlock, m_axi_awcache => m_axi_awcache,
            m_axi_awprot => m_axi_awprot, m_axi_awqos => m_axi_awqos,
            m_axi_awvalid => m_axi_awvalid, m_axi_awready => m_axi_awready,
            m_axi_wdata => m_axi_wdata, m_axi_wstrb => m_axi_wstrb, m_axi_wlast => m_axi_wlast,
            m_axi_wvalid => m_axi_wvalid, m_axi_wready => m_axi_wready,
            m_axi_bid => m_axi_bid, m_axi_bresp => m_axi_bresp, m_axi_bvalid => m_axi_bvalid,
            m_axi_bready => m_axi_bready,
            seq_bump => seq_bump, arm_launch_out => arm_launch,
            arm_take_out => arm_take, trig_ready_out => trig_ready
        );

    armed_out <= dcb_armed;
end architecture rtl;
