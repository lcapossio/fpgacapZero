-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - www.bard0.com - <hello@bard0.com>

-- Vendor-free body of the mixed debug wrapper: the core manager and its
-- ELA, EIO and AXI monitor slots behind one register bus plus one burst-read bus.
-- Slot order is ELAs, then EIOs, then the optional AXI monitor.
--
-- Driven by a JTAG adapter: fcapz_debug_multi (jtag_pipe_iface, register and
-- burst on one chain) for the vendors whose TAP wrapper has the standard
-- tck/tdi/tdo/capture/shift/update/sel shape, or a register-only adapter
-- with BURST_EN=0. jtag_clk/jtag_rst come from the adapter, already
-- conditioned; the burst bus is read synchronously on jtag_clk.
--
-- jtag_rst is the hub's power-up reset; each ELA is reset in its own domain.
-- See fcapz_debug_multi_core.v.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_pkg.all;
use work.fcapz_util_pkg.all;

entity fcapz_debug_multi_core is
    generic (
        NUM_ELAS         : natural := 2;
        EIO_EN           : natural := 1;
        NUM_EIOS         : natural := EIO_EN;
        SAMPLE_W         : positive := 8;
        DEPTH            : positive := 1024;
        TRIG_STAGES      : positive := 1;
        STOR_QUAL        : natural := 0;
        INPUT_PIPE       : natural := 0;
        NUM_CHANNELS     : positive := 1;
        DECIM_EN         : natural := 0;
        EXT_TRIG_EN      : natural := 0;
        TIMESTAMP_W      : natural := 0;
        NUM_SEGMENTS     : positive := 1;
        PROBE_MUX_W      : natural := 0;
        STARTUP_ARM      : natural := 0;
        DEFAULT_TRIG_EXT : natural := 0;
        -- 0 for an adapter with no burst path: no slot then advertises burst
        -- in its descriptor, so the host reads captures through the register
        -- window.
        BURST_EN         : natural := 1;
        REL_COMPARE      : natural := 0;
        DUAL_COMPARE     : natural := 1;
        USER1_DATA_EN    : natural := 1;
        HEADER_EN        : natural := 0;
        TLR_RESET_EN     : natural := 0;
        EIO_IN_W         : positive := 1;
        EIO_OUT_W        : positive := 1;
        ELA_PORT_COUNT   : positive := fcapz_nonzero_width(NUM_ELAS);
        ELA_SAMPLE_WS    : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, SAMPLE_W);
        ELA_DEPTHS       : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, DEPTH);
        ELA_TRIG_STAGES  : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, TRIG_STAGES);
        ELA_STOR_QUALS   : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, STOR_QUAL);
        ELA_INPUT_PIPES  : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, INPUT_PIPE);
        ELA_NUM_CHANNELS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, NUM_CHANNELS);
        ELA_DECIM_ENS    : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, DECIM_EN);
        ELA_EXT_TRIG_ENS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, EXT_TRIG_EN);
        ELA_TIMESTAMP_WS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, TIMESTAMP_W);
        ELA_NUM_SEGMENTS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, NUM_SEGMENTS);
        ELA_PROBE_MUX_WS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, PROBE_MUX_W);
        ELA_STARTUP_ARMS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, STARTUP_ARM);
        ELA_DEFAULT_TRIG_EXTS : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, DEFAULT_TRIG_EXT);
        ELA_REL_COMPARES      : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, REL_COMPARE);
        ELA_DUAL_COMPARES     : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, DUAL_COMPARE);
        ELA_USER1_DATA_ENS    : std_logic_vector(ELA_PORT_COUNT * 32 - 1 downto 0) := fcapz_repeat_u32(ELA_PORT_COUNT, USER1_DATA_EN);
        EIO_IN_WS        : std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * 32 - 1 downto 0) := fcapz_repeat_u32(fcapz_nonzero_width(NUM_EIOS), EIO_IN_W);
        EIO_OUT_WS       : std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * 32 - 1 downto 0) := fcapz_repeat_u32(fcapz_nonzero_width(NUM_EIOS), EIO_OUT_W);
        READBACK_RAM     : natural := 1;  -- fcapz_ela READBACK_RAM; 0 on iCE40 / Efinix
        ELA_BUILD_IDS : std_logic_vector(ELA_PORT_COUNT*32-1 downto 0) := (others => '0');
        SYNC_SAMPLE_RST  : natural := 0;  -- synchronize board reset release in this slot
        AXI_MON_EN             : natural  := 0;
        AXI_ADDR_W             : positive := 32;
        AXI_DATA_W             : positive := 32;
        AXI_MON_DEPTH          : positive := DEPTH;
        AXI_MON_TIMESTAMP_W    : natural  := TIMESTAMP_W;
        AXI_MON_NUM_SEGMENTS   : positive := NUM_SEGMENTS;
        AXI_MON_TRIG_STAGES    : positive := TRIG_STAGES;
        AXI_MON_DECODE_EN      : natural  := 0;
        AXI_MON_USER1_DATA_EN  : natural  := 1;
        -- fcapz_ela SEAM_RD_PIPE for every ELA: DATA window reads answer one
        -- register-bus cycle later.  For a fast register bus that can wait
        -- (fcapz_udp_reg_iface with RD_WAIT=3), never for a JTAG front end.
        -- Last, so positional maps of the others stay as they were.
        SEAM_RD_PIPE           : natural  := 0
    );
    port (
        ela_sample_clk  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_sample_rst  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_probe_in    : in  std_logic_vector(ELA_PORT_COUNT * fcapz_probe_width(PROBE_MUX_W, NUM_CHANNELS, SAMPLE_W) - 1 downto 0);
        ela_trigger_in  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_trigger_out : out std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_armed_out   : out std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        eio_probe_in    : in  std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * EIO_IN_W - 1 downto 0);
        eio_probe_out   : out std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * EIO_OUT_W - 1 downto 0);

        -- Register bus from the JTAG adapter
        jtag_clk        : in  std_logic;
        jtag_rst        : in  std_logic;
        proto_rst       : in  std_logic;
        tlr             : in  std_logic;
        jtag_wr_en      : in  std_logic;
        jtag_rd_en      : in  std_logic;
        jtag_addr       : in  std_logic_vector(15 downto 0);
        jtag_wdata      : in  std_logic_vector(31 downto 0);
        jtag_rdata      : out std_logic_vector(31 downto 0);

        -- Burst-read bus from the JTAG adapter (tie burst_rd_active low without one)
        burst_rd_addr    : in  std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0);
        burst_rd_active  : in  std_logic;
        burst_rd_data    : out std_logic_vector(SAMPLE_W - 1 downto 0);
        burst_rd_ts_data : out std_logic_vector(fcapz_nonzero_width(TIMESTAMP_W) - 1 downto 0);
        burst_start      : out std_logic;
        burst_timestamp  : out std_logic;
        burst_start_ptr  : out std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0);
        burst_header     : out std_logic_vector(159 downto 0);

        -- Optional passive AXI4-Lite tap.
        axi_aclk         : in  std_logic := '0';
        axi_aresetn      : in  std_logic := '1';
        axi_awaddr       : in  std_logic_vector(AXI_ADDR_W - 1 downto 0) := (others => '0');
        axi_awprot       : in  std_logic_vector(2 downto 0) := (others => '0');
        axi_awvalid      : in  std_logic := '0';
        axi_awready      : in  std_logic := '0';
        axi_wdata        : in  std_logic_vector(AXI_DATA_W - 1 downto 0) := (others => '0');
        axi_wstrb        : in  std_logic_vector(AXI_DATA_W / 8 - 1 downto 0) := (others => '0');
        axi_wvalid       : in  std_logic := '0';
        axi_wready       : in  std_logic := '0';
        axi_bresp        : in  std_logic_vector(1 downto 0) := (others => '0');
        axi_bvalid       : in  std_logic := '0';
        axi_bready       : in  std_logic := '0';
        axi_araddr       : in  std_logic_vector(AXI_ADDR_W - 1 downto 0) := (others => '0');
        axi_arprot       : in  std_logic_vector(2 downto 0) := (others => '0');
        axi_arvalid      : in  std_logic := '0';
        axi_arready      : in  std_logic := '0';
        axi_rdata        : in  std_logic_vector(AXI_DATA_W - 1 downto 0) := (others => '0');
        axi_rresp        : in  std_logic_vector(1 downto 0) := (others => '0');
        axi_rvalid       : in  std_logic := '0';
        axi_rready       : in  std_logic := '0';
        axi_trigger_in   : in  std_logic := '0';
        axi_trigger_out  : out std_logic := '0';
        axi_armed_out    : out std_logic := '0'
    );
end entity fcapz_debug_multi_core;

architecture rtl of fcapz_debug_multi_core is
    function ela_param32(values : std_logic_vector; idx : natural) return natural is
    begin
        return to_integer(unsigned(values(idx * 32 + 31 downto idx * 32)));
    end function;

    function eio_param32(values : std_logic_vector; idx : natural) return natural is
    begin
        return to_integer(unsigned(values(idx * 32 + 31 downto idx * 32)));
    end function;

    constant AXI_SLOT        : natural := NUM_ELAS + NUM_EIOS;
    constant NUM_SLOTS       : positive := AXI_SLOT + boolean'pos(AXI_MON_EN /= 0);
    constant AXI_SAMPLE_W    : positive := fcapz_axi_mon_sample_w(AXI_ADDR_W, AXI_DATA_W, AXI_MON_DECODE_EN);
    constant AXI_HAS_BURST   : boolean := BURST_EN /= 0 and AXI_SAMPLE_W = SAMPLE_W and
        AXI_MON_DEPTH = DEPTH and AXI_MON_TIMESTAMP_W = TIMESTAMP_W and
        AXI_MON_NUM_SEGMENTS = NUM_SEGMENTS;

    function make_core_ids return std_logic_vector is
        variable result : std_logic_vector(NUM_SLOTS * 16 - 1 downto 0) := (others => '0');
    begin
        for i in 0 to NUM_ELAS - 1 loop
            result(i * 16 + 15 downto i * 16) := FCAPZ_ELA_CORE_ID;
        end loop;
        for i in 0 to NUM_EIOS - 1 loop
            result((NUM_ELAS + i) * 16 + 15 downto (NUM_ELAS + i) * 16) := FCAPZ_EIO_CORE_ID;
        end loop;
        if AXI_MON_EN /= 0 then
            result(AXI_SLOT * 16 + 15 downto AXI_SLOT * 16) := FCAPZ_AXIMON_CORE_ID;
        end if;
        return result;
    end function;

    -- A slot bursts only when its geometry matches the shared burst engine's.
    function make_has_burst return std_logic_vector is
        variable result : std_logic_vector(NUM_SLOTS - 1 downto 0) := (others => '0');
    begin
        for i in 0 to NUM_ELAS - 1 loop
            if BURST_EN /= 0 and
               ela_param32(ELA_SAMPLE_WS, i) = SAMPLE_W and
               ela_param32(ELA_DEPTHS, i) = DEPTH and
               ela_param32(ELA_TIMESTAMP_WS, i) = TIMESTAMP_W and
               ela_param32(ELA_NUM_SEGMENTS, i) = NUM_SEGMENTS then
                result(i) := '1';
            end if;
        end loop;
        if AXI_MON_EN /= 0 and AXI_HAS_BURST then
            result(AXI_SLOT) := '1';
        end if;
        return result;
    end function;

    constant EIO_COUNT       : natural := NUM_EIOS;
    constant EIO_PORT_COUNT  : positive := fcapz_nonzero_width(NUM_EIOS);
    constant PTR_W           : positive := fcapz_clog2(DEPTH);
    constant TS_W_SAFE       : positive := fcapz_nonzero_width(TIMESTAMP_W);
    constant PROBE_W         : positive := fcapz_probe_width(PROBE_MUX_W, NUM_CHANNELS, SAMPLE_W);
    constant SLOT_CORE_IDS   : std_logic_vector(NUM_SLOTS * 16 - 1 downto 0) := make_core_ids;
    constant SLOT_HAS_BURST  : std_logic_vector(NUM_SLOTS - 1 downto 0) := make_has_burst;

    signal slot_wr_en, slot_rd_en : std_logic_vector(NUM_SLOTS - 1 downto 0);
    signal slot_addr : std_logic_vector(NUM_SLOTS * 16 - 1 downto 0);
    signal slot_wdata, slot_rdata : std_logic_vector(NUM_SLOTS * 32 - 1 downto 0);
    signal slot_burst_rd_addr : std_logic_vector(NUM_SLOTS * PTR_W - 1 downto 0);
    signal slot_burst_rd_active : std_logic_vector(NUM_SLOTS - 1 downto 0);
    signal slot_burst_rd_data : std_logic_vector(NUM_SLOTS * SAMPLE_W - 1 downto 0);
    signal slot_burst_rd_ts_data : std_logic_vector(NUM_SLOTS * TS_W_SAFE - 1 downto 0);
    signal slot_burst_start, slot_burst_timestamp : std_logic_vector(NUM_SLOTS - 1 downto 0);
    signal slot_burst_start_ptr : std_logic_vector(NUM_SLOTS * PTR_W - 1 downto 0);
    signal slot_rst, slot_rst_req : std_logic_vector(NUM_SLOTS - 1 downto 0);
begin
    assert ELA_PORT_COUNT >= NUM_ELAS
        report "fcapz_debug_multi ELA_PORT_COUNT must cover NUM_ELAS"
        severity failure;

    u_manager : entity work.fcapz_core_manager
        generic map (
            NUM_SLOTS => NUM_SLOTS,
            SAMPLE_W => SAMPLE_W,
            TIMESTAMP_W => TIMESTAMP_W,
            DEPTH => DEPTH,
            SLOT_CORE_IDS => SLOT_CORE_IDS,
            SLOT_HAS_BURST => SLOT_HAS_BURST,
            HEADER_EN => HEADER_EN,
            TLR_RESET_EN => TLR_RESET_EN
        )
        port map (
            jtag_clk => jtag_clk, jtag_rst => jtag_rst,
            proto_rst => proto_rst, tlr => tlr,
            jtag_wr_en => jtag_wr_en, jtag_rd_en => jtag_rd_en,
            jtag_addr => jtag_addr, jtag_wdata => jtag_wdata,
            jtag_rdata => jtag_rdata,
            slot_wr_en => slot_wr_en, slot_rd_en => slot_rd_en,
            slot_addr => slot_addr, slot_wdata => slot_wdata, slot_rdata => slot_rdata,
            slot_rst => slot_rst, slot_rst_req => slot_rst_req,
            burst_rd_addr => burst_rd_addr,
            burst_rd_active => burst_rd_active,
            slot_burst_rd_addr => slot_burst_rd_addr,
            slot_burst_rd_active => slot_burst_rd_active,
            slot_burst_rd_data => slot_burst_rd_data,
            slot_burst_rd_ts_data => slot_burst_rd_ts_data,
            slot_burst_start => slot_burst_start,
            slot_burst_timestamp => slot_burst_timestamp,
            slot_burst_start_ptr => slot_burst_start_ptr,
            burst_rd_data => burst_rd_data,
            burst_rd_ts_data => burst_rd_ts_data,
            burst_start => burst_start,
            burst_timestamp => burst_timestamp,
            burst_start_ptr => burst_start_ptr,
            burst_header => burst_header
        );

    g_elas : for i in 0 to NUM_ELAS - 1 generate
        constant ELA_SAMPLE_W_I        : positive := ela_param32(ELA_SAMPLE_WS, i);
        constant ELA_DEPTH_I           : positive := ela_param32(ELA_DEPTHS, i);
        constant ELA_TRIG_STAGES_I     : positive := ela_param32(ELA_TRIG_STAGES, i);
        constant ELA_STOR_QUAL_I       : natural := ela_param32(ELA_STOR_QUALS, i);
        constant ELA_INPUT_PIPE_I      : natural := ela_param32(ELA_INPUT_PIPES, i);
        constant ELA_NUM_CHANNELS_I    : positive := ela_param32(ELA_NUM_CHANNELS, i);
        constant ELA_DECIM_EN_I        : natural := ela_param32(ELA_DECIM_ENS, i);
        constant ELA_EXT_TRIG_EN_I     : natural := ela_param32(ELA_EXT_TRIG_ENS, i);
        constant ELA_TIMESTAMP_W_I     : natural := ela_param32(ELA_TIMESTAMP_WS, i);
        constant ELA_NUM_SEGMENTS_I    : positive := ela_param32(ELA_NUM_SEGMENTS, i);
        constant ELA_PROBE_MUX_W_I     : natural := ela_param32(ELA_PROBE_MUX_WS, i);
        constant ELA_STARTUP_ARM_I     : natural := ela_param32(ELA_STARTUP_ARMS, i);
        constant ELA_DEFAULT_TRIG_EXT_I : natural := ela_param32(ELA_DEFAULT_TRIG_EXTS, i);
        constant ELA_REL_COMPARE_I     : natural := ela_param32(ELA_REL_COMPARES, i);
        constant ELA_DUAL_COMPARE_I    : natural := ela_param32(ELA_DUAL_COMPARES, i);
        constant ELA_USER1_DATA_EN_I   : natural := ela_param32(ELA_USER1_DATA_ENS, i);
        constant ELA_PROBE_W_I         : positive := fcapz_probe_width(ELA_PROBE_MUX_W_I, ELA_NUM_CHANNELS_I, ELA_SAMPLE_W_I);
        constant ELA_PTR_W_I           : positive := fcapz_clog2(ELA_DEPTH_I);
        constant ELA_TS_W_SAFE_I       : positive := fcapz_nonzero_width(ELA_TIMESTAMP_W_I);
        signal ela_burst_rd_data_i     : std_logic_vector(ELA_SAMPLE_W_I - 1 downto 0);
        signal ela_burst_rd_ts_data_i  : std_logic_vector(ELA_TS_W_SAFE_I - 1 downto 0);
        signal ela_burst_start_ptr_i   : std_logic_vector(ELA_PTR_W_I - 1 downto 0);
        signal ela_rst                 : std_logic;
        signal ela_reset_req           : std_logic;
        signal ela_reset               : std_logic;
        signal ela_jtag_rst            : std_logic;
    begin
        assert ELA_PROBE_W_I <= PROBE_W
            report "fcapz_debug_multi ELA probe width exceeds scalar slot width"
            severity failure;
        assert ELA_SAMPLE_W_I <= SAMPLE_W
            report "fcapz_debug_multi ELA SAMPLE_W exceeds scalar SAMPLE_W"
            severity failure;
        assert ELA_TS_W_SAFE_I <= TS_W_SAFE
            report "fcapz_debug_multi ELA TIMESTAMP_W exceeds scalar TIMESTAMP_W"
            severity failure;
        assert ELA_PTR_W_I <= PTR_W
            report "fcapz_debug_multi ELA DEPTH exceeds scalar DEPTH"
            severity failure;
        -- Without burst the capture is read only through the register window
        -- (paged with DATA_OFFSET past the manager's 0xF000), which must exist.
        assert SLOT_HAS_BURST(i) = '1' or ELA_USER1_DATA_EN_I /= 0
            report "fcapz_debug_multi ELA " & integer'image(i) &
                   " has no burst and USER1_DATA_EN=0, so its capture cannot be read"
            severity failure;

        -- The slot request always waits for the sample clock to release.
        -- An opt-in board reset shares this synchronizer for the same behavior.
        ela_reset_req <= (slot_rst_req(i) or ela_sample_rst(i)) when SYNC_SAMPLE_RST /= 0
                         else slot_rst_req(i);
        ela_reset <= ela_rst when SYNC_SAMPLE_RST /= 0 else ela_sample_rst(i) or ela_rst;
        u_soft_rst : entity work.reset_sync
            port map (
                clk => ela_sample_clk(i),
                arst => ela_reset_req,
                srst => ela_rst
            );
        u_jtag_rst : entity work.reset_sync
            port map (clk => jtag_clk, arst => ela_reset, srst => ela_jtag_rst);
        slot_rst(i) <= ela_jtag_rst;

        u_ela : entity work.fcapz_ela
            generic map (
                BUILD_ID => ELA_BUILD_IDS((i+1)*32-1 downto i*32),
                SAMPLE_W => ELA_SAMPLE_W_I, DEPTH => ELA_DEPTH_I,
                TRIG_STAGES => ELA_TRIG_STAGES_I, STOR_QUAL => ELA_STOR_QUAL_I,
                INPUT_PIPE => ELA_INPUT_PIPE_I, NUM_CHANNELS => ELA_NUM_CHANNELS_I,
                DECIM_EN => ELA_DECIM_EN_I, EXT_TRIG_EN => ELA_EXT_TRIG_EN_I,
                TIMESTAMP_W => ELA_TIMESTAMP_W_I, NUM_SEGMENTS => ELA_NUM_SEGMENTS_I,
                PROBE_MUX_W => ELA_PROBE_MUX_W_I, STARTUP_ARM => ELA_STARTUP_ARM_I,
                DEFAULT_TRIG_EXT => ELA_DEFAULT_TRIG_EXT_I,
                REL_COMPARE => ELA_REL_COMPARE_I, DUAL_COMPARE => ELA_DUAL_COMPARE_I,
                USER1_DATA_EN => ELA_USER1_DATA_EN_I, READBACK_RAM => READBACK_RAM,
                SEAM_RD_PIPE => SEAM_RD_PIPE
            )
            port map (
                sample_clk => ela_sample_clk(i),
                sample_rst => ela_reset,
                probe_in => ela_probe_in(i * PROBE_W + ELA_PROBE_W_I - 1 downto i * PROBE_W),
                trigger_in => ela_trigger_in(i),
                trigger_out => ela_trigger_out(i),
                armed_out => ela_armed_out(i),
                jtag_clk => jtag_clk,
                jtag_rst => ela_jtag_rst,
                jtag_wr_en => slot_wr_en(i),
                jtag_rd_en => slot_rd_en(i),
                jtag_addr => slot_addr((i + 1) * 16 - 1 downto i * 16),
                jtag_wdata => slot_wdata((i + 1) * 32 - 1 downto i * 32),
                jtag_rdata => slot_rdata((i + 1) * 32 - 1 downto i * 32),
                burst_rd_addr => slot_burst_rd_addr(i * PTR_W + ELA_PTR_W_I - 1 downto i * PTR_W),
                burst_rd_active => slot_burst_rd_active(i),
                burst_rd_data => ela_burst_rd_data_i,
                burst_rd_ts_data => ela_burst_rd_ts_data_i,
                burst_start => slot_burst_start(i),
                burst_timestamp => slot_burst_timestamp(i),
                burst_start_ptr => ela_burst_start_ptr_i
            );

        p_pad_burst_data : process(all)
        begin
            slot_burst_rd_data((i + 1) * SAMPLE_W - 1 downto i * SAMPLE_W) <= (others => '0');
            slot_burst_rd_data(i * SAMPLE_W + ELA_SAMPLE_W_I - 1 downto i * SAMPLE_W) <= ela_burst_rd_data_i;
        end process;

        p_pad_burst_ts : process(all)
        begin
            slot_burst_rd_ts_data((i + 1) * TS_W_SAFE - 1 downto i * TS_W_SAFE) <= (others => '0');
            slot_burst_rd_ts_data(i * TS_W_SAFE + ELA_TS_W_SAFE_I - 1 downto i * TS_W_SAFE) <= ela_burst_rd_ts_data_i;
        end process;

        p_pad_start_ptr : process(all)
        begin
            slot_burst_start_ptr((i + 1) * PTR_W - 1 downto i * PTR_W) <= (others => '0');
            slot_burst_start_ptr(i * PTR_W + ELA_PTR_W_I - 1 downto i * PTR_W) <= ela_burst_start_ptr_i;
        end process;
    end generate;

    g_axi_mon : if AXI_MON_EN /= 0 generate
        constant AXI_PTR_W : positive := fcapz_clog2(AXI_MON_DEPTH);
        constant AXI_TS_W : positive := fcapz_nonzero_width(AXI_MON_TIMESTAMP_W);
        signal axi_reset_req, axi_soft_rst, axi_rst, axi_jtag_rst : std_logic;
        signal mon_rd_addr, mon_start_ptr : std_logic_vector(AXI_PTR_W - 1 downto 0);
        signal mon_rd_data : std_logic_vector(AXI_SAMPLE_W - 1 downto 0);
        signal mon_rd_ts_data : std_logic_vector(AXI_TS_W - 1 downto 0);
        signal mon_start, mon_timestamp : std_logic;
    begin
        assert AXI_HAS_BURST or AXI_MON_USER1_DATA_EN /= 0
            report "fcapz_debug_multi: AXI monitor has no burst and AXI_MON_USER1_DATA_EN=0"
            severity failure;

        axi_reset_req <= slot_rst_req(AXI_SLOT) or not axi_aresetn when SYNC_SAMPLE_RST /= 0
                         else slot_rst_req(AXI_SLOT);
        u_soft_rst : entity work.reset_sync
            port map (clk => axi_aclk, arst => axi_reset_req, srst => axi_soft_rst);
        axi_rst <= axi_soft_rst when SYNC_SAMPLE_RST /= 0 else not axi_aresetn or axi_soft_rst;
        u_jtag_rst : entity work.reset_sync
            port map (clk => jtag_clk, arst => axi_rst, srst => axi_jtag_rst);
        slot_rst(AXI_SLOT) <= axi_jtag_rst;

        u_mon : entity work.fcapz_axi_mon
            generic map (
                ADDR_W => AXI_ADDR_W, DATA_W => AXI_DATA_W,
                DEPTH => AXI_MON_DEPTH, TRIG_STAGES => AXI_MON_TRIG_STAGES,
                NUM_SEGMENTS => AXI_MON_NUM_SEGMENTS, TIMESTAMP_W => AXI_MON_TIMESTAMP_W,
                EXT_TRIG_EN => EXT_TRIG_EN, DECODE_EN => AXI_MON_DECODE_EN,
                USER1_DATA_EN => AXI_MON_USER1_DATA_EN, READBACK_RAM => READBACK_RAM,
                SEAM_RD_PIPE => SEAM_RD_PIPE
            )
            port map (
                ACLK => axi_aclk, ARESETN => not axi_rst,
                AWADDR => axi_awaddr, AWPROT => axi_awprot,
                AWVALID => axi_awvalid, AWREADY => axi_awready,
                WDATA => axi_wdata, WSTRB => axi_wstrb,
                WVALID => axi_wvalid, WREADY => axi_wready,
                BRESP => axi_bresp, BVALID => axi_bvalid, BREADY => axi_bready,
                ARADDR => axi_araddr, ARPROT => axi_arprot,
                ARVALID => axi_arvalid, ARREADY => axi_arready,
                RDATA => axi_rdata, RRESP => axi_rresp, RVALID => axi_rvalid, RREADY => axi_rready,
                trigger_in => axi_trigger_in, trigger_out => axi_trigger_out, armed_out => axi_armed_out,
                jtag_clk => jtag_clk, jtag_rst => axi_jtag_rst,
                jtag_wr_en => slot_wr_en(AXI_SLOT), jtag_rd_en => slot_rd_en(AXI_SLOT),
                jtag_addr => slot_addr((AXI_SLOT + 1) * 16 - 1 downto AXI_SLOT * 16),
                jtag_wdata => slot_wdata((AXI_SLOT + 1) * 32 - 1 downto AXI_SLOT * 32),
                jtag_rdata => slot_rdata((AXI_SLOT + 1) * 32 - 1 downto AXI_SLOT * 32),
                burst_rd_active => slot_burst_rd_active(AXI_SLOT), burst_rd_addr => mon_rd_addr,
                burst_rd_data => mon_rd_data, burst_rd_ts_data => mon_rd_ts_data,
                burst_start => mon_start, burst_timestamp => mon_timestamp,
                burst_start_ptr => mon_start_ptr
            );

        g_burst : if AXI_HAS_BURST generate
            mon_rd_addr <= slot_burst_rd_addr((AXI_SLOT + 1) * PTR_W - 1 downto AXI_SLOT * PTR_W);
            slot_burst_rd_data((AXI_SLOT + 1) * SAMPLE_W - 1 downto AXI_SLOT * SAMPLE_W) <= mon_rd_data;
            slot_burst_rd_ts_data((AXI_SLOT + 1) * TS_W_SAFE - 1 downto AXI_SLOT * TS_W_SAFE) <= mon_rd_ts_data;
            slot_burst_start(AXI_SLOT) <= mon_start;
            slot_burst_timestamp(AXI_SLOT) <= mon_timestamp;
            slot_burst_start_ptr((AXI_SLOT + 1) * PTR_W - 1 downto AXI_SLOT * PTR_W) <= mon_start_ptr;
        end generate;

        g_register_only : if not AXI_HAS_BURST generate
            mon_rd_addr <= (others => '0');
            slot_burst_rd_data((AXI_SLOT + 1) * SAMPLE_W - 1 downto AXI_SLOT * SAMPLE_W) <= (others => '0');
            slot_burst_rd_ts_data((AXI_SLOT + 1) * TS_W_SAFE - 1 downto AXI_SLOT * TS_W_SAFE) <= (others => '0');
            slot_burst_start(AXI_SLOT) <= '0';
            slot_burst_timestamp(AXI_SLOT) <= '0';
            slot_burst_start_ptr((AXI_SLOT + 1) * PTR_W - 1 downto AXI_SLOT * PTR_W) <= (others => '0');
        end generate;
    end generate;

    g_no_axi_mon : if AXI_MON_EN = 0 generate
        axi_trigger_out <= '0';
        axi_armed_out <= '0';
    end generate;

    g_eios : for i in 0 to EIO_PORT_COUNT - 1 generate
        g_have_eio : if i < EIO_COUNT generate
            constant slot_i : natural := NUM_ELAS + i;
            constant EIO_IN_W_I : positive := eio_param32(EIO_IN_WS, i);
            constant EIO_OUT_W_I : positive := eio_param32(EIO_OUT_WS, i);
            signal eio_probe_out_i : std_logic_vector(EIO_OUT_W_I - 1 downto 0);
            signal eio_rst : std_logic;
        begin
            eio_rst <= jtag_rst or slot_rst_req(slot_i);
            slot_rst(slot_i) <= eio_rst;

            assert EIO_IN_W_I <= EIO_IN_W
                report "fcapz_debug_multi EIO IN_W exceeds scalar EIO_IN_W"
                severity failure;
            assert EIO_OUT_W_I <= EIO_OUT_W
                report "fcapz_debug_multi EIO OUT_W exceeds scalar EIO_OUT_W"
                severity failure;

            u_eio : entity work.fcapz_eio
                generic map (IN_W => EIO_IN_W_I, OUT_W => EIO_OUT_W_I)
                port map (
                    probe_in => eio_probe_in(i * EIO_IN_W + EIO_IN_W_I - 1 downto i * EIO_IN_W),
                    probe_out => eio_probe_out_i,
                    jtag_clk => jtag_clk, jtag_rst => eio_rst,
                    jtag_wr_en => slot_wr_en(slot_i),
                    jtag_addr => slot_addr((slot_i + 1) * 16 - 1 downto slot_i * 16),
                    jtag_wdata => slot_wdata((slot_i + 1) * 32 - 1 downto slot_i * 32),
                    jtag_rdata => slot_rdata((slot_i + 1) * 32 - 1 downto slot_i * 32)
                );

            p_pad_eio_out : process(all)
            begin
                eio_probe_out((i + 1) * EIO_OUT_W - 1 downto i * EIO_OUT_W) <= (others => '0');
                eio_probe_out(i * EIO_OUT_W + EIO_OUT_W_I - 1 downto i * EIO_OUT_W) <= eio_probe_out_i;
            end process;

            slot_burst_rd_data((slot_i + 1) * SAMPLE_W - 1 downto slot_i * SAMPLE_W) <= (others => '0');
            slot_burst_rd_ts_data((slot_i + 1) * TS_W_SAFE - 1 downto slot_i * TS_W_SAFE) <= (others => '0');
            slot_burst_start(slot_i) <= '0';
            slot_burst_timestamp(slot_i) <= '0';
            slot_burst_start_ptr((slot_i + 1) * PTR_W - 1 downto slot_i * PTR_W) <= (others => '0');
        end generate;

        g_unused_eio_port : if i >= EIO_COUNT generate
        begin
            eio_probe_out((i + 1) * EIO_OUT_W - 1 downto i * EIO_OUT_W) <= (others => '0');
        end generate;
    end generate;
end architecture rtl;
