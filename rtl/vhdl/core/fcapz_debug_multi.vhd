-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - www.bard0.com - <hello@bard0.com>

-- Vendor-free mixed debug wrapper: multiple ELAs plus optional EIOs behind
-- one JTAG chain, driven by any TAP wrapper with the standard
-- tck/tdi/tdo/capture/shift/update/sel interface (jtag_tap_<vendor>).
-- Slot order is ELAs, then EIOs, then the optional AXI monitor.
--
-- Registers and burst readout share the one chain (jtag_pipe_iface). The
-- per-vendor fcapz_debug_multi_<vendor> wrappers only add the TAP instance.
-- Resets and the burst header: see fcapz_debug_multi.v.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_debug_multi is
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
        BURST_W          : positive := 256;
        REL_COMPARE      : natural := 0;
        DUAL_COMPARE     : natural := 1;
        USER1_DATA_EN    : natural := 1;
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
        AXI_MON_EN             : natural  := 0;
        AXI_ADDR_W             : positive := 32;
        AXI_DATA_W             : positive := 32;
        AXI_MON_DEPTH          : positive := DEPTH;
        AXI_MON_TIMESTAMP_W    : natural  := TIMESTAMP_W;
        AXI_MON_NUM_SEGMENTS   : positive := NUM_SEGMENTS;
        AXI_MON_TRIG_STAGES    : positive := TRIG_STAGES;
        AXI_MON_DECODE_EN      : natural  := 0;
        AXI_MON_USER1_DATA_EN  : natural  := 1
    );
    port (
        -- TAP signals (from the vendor's jtag_tap_<vendor>)
        tck     : in  std_logic;
        tdi     : in  std_logic;
        tdo     : out std_logic;
        -- tdo at the next tck edge; only jtag_tap_ecp5 uses it
        tdo_next : out std_logic;
        capture : in  std_logic;
        shift   : in  std_logic;
        update  : in  std_logic;
        sel     : in  std_logic;
        tlr     : in  std_logic;
        -- Power-on reset, active high; '0' where initial values are kept
        hub_por : in  std_logic;

        ela_sample_clk  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_sample_rst  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_probe_in    : in  std_logic_vector(ELA_PORT_COUNT * fcapz_probe_width(PROBE_MUX_W, NUM_CHANNELS, SAMPLE_W) - 1 downto 0);
        ela_trigger_in  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_trigger_out : out std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_armed_out   : out std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        eio_probe_in    : in  std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * EIO_IN_W - 1 downto 0);
        eio_probe_out   : out std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * EIO_OUT_W - 1 downto 0);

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
end entity fcapz_debug_multi;

architecture rtl of fcapz_debug_multi is
    constant PTR_W           : positive := fcapz_clog2(DEPTH);
    constant TS_W_SAFE       : positive := fcapz_nonzero_width(TIMESTAMP_W);
    constant BURST_SEG_DEPTH : positive := DEPTH / NUM_SEGMENTS;

    constant HEADER_W        : positive := 160;

    signal any_sample_rst : std_logic;
    signal sample_rst     : std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
    signal por_rst, proto_rst, tlr_sync : std_logic;
    -- Do not clock the core from the interface's reg_clk output: without flattening,
    -- yosys can chain two clock buffers on TCK, and reads fail (issue 108).
    signal pipe_reg_rst, jtag_wr_en, jtag_rd_en : std_logic;
    signal jtag_addr : std_logic_vector(15 downto 0);
    signal jtag_wdata, jtag_rdata : std_logic_vector(31 downto 0);
    signal burst_rd_addr : std_logic_vector(PTR_W - 1 downto 0);
    signal burst_rd_active : std_logic;
    signal burst_rd_data : std_logic_vector(SAMPLE_W - 1 downto 0);
    signal burst_rd_ts_data : std_logic_vector(TS_W_SAFE - 1 downto 0);
    signal burst_start, burst_timestamp : std_logic;
    signal burst_start_ptr : std_logic_vector(PTR_W - 1 downto 0);
    signal burst_header : std_logic_vector(HEADER_W - 1 downto 0);
    signal pipe_header : std_logic_vector(BURST_W - 1 downto 0);
begin
    -- The host shifts 256-bit burst scans (Transport.BURST_DR_BITS).
    assert BURST_W = 256
        report "fcapz_debug_multi BURST_W " & integer'image(BURST_W) &
               " is not 256, the host burst scan width"
        severity failure;

    sample_rst <= ela_sample_rst or (ela_sample_rst'range => hub_por);
    any_sample_rst <= '1' when sample_rst /= (sample_rst'range => '0') or
                              (AXI_MON_EN /= 0 and axi_aresetn = '0') else '0';

    u_hub_reset : entity work.fcapz_hub_reset
        generic map (TLR_RESET_EN => TLR_RESET_EN)
        port map (
            tck => tck, any_sample_rst => any_sample_rst, hub_por => hub_por, tlr => tlr,
            por_rst => por_rst, proto_rst => proto_rst, tlr_sync => tlr_sync
        );

    pipe_header <= std_logic_vector(resize(unsigned(burst_header), BURST_W));

    u_pipe : entity work.jtag_pipe_iface
        generic map (
            SAMPLE_W => SAMPLE_W, TIMESTAMP_W => TIMESTAMP_W,
            DEPTH => DEPTH, BURST_W => BURST_W,
            SEG_DEPTH => BURST_SEG_DEPTH, BURST_PTR_ADDR => 16#002C#,
            HEADER_EN => 1
        )
        port map (
            arst => proto_rst,
            tck => tck, tdi => tdi, tdo => tdo, tdo_next => tdo_next,
            capture => capture, shift_en => shift,
            update => update, sel => sel,
            reg_clk => open, reg_rst => pipe_reg_rst,
            reg_wr_en => jtag_wr_en, reg_rd_en => jtag_rd_en,
            reg_addr => jtag_addr, reg_wdata => jtag_wdata,
            reg_rdata => jtag_rdata,
            mem_addr => burst_rd_addr,
            mem_active => burst_rd_active,
            sample_data => burst_rd_data,
            timestamp_data => burst_rd_ts_data,
            burst_start => burst_start,
            burst_timestamp => burst_timestamp,
            burst_ptr_in => burst_start_ptr,
            burst_header => pipe_header
        );

    u_core : entity work.fcapz_debug_multi_core
        generic map (
            NUM_ELAS => NUM_ELAS, EIO_EN => EIO_EN, NUM_EIOS => NUM_EIOS,
            SAMPLE_W => SAMPLE_W, DEPTH => DEPTH,
            TRIG_STAGES => TRIG_STAGES, STOR_QUAL => STOR_QUAL,
            INPUT_PIPE => INPUT_PIPE, NUM_CHANNELS => NUM_CHANNELS,
            DECIM_EN => DECIM_EN, EXT_TRIG_EN => EXT_TRIG_EN,
            TIMESTAMP_W => TIMESTAMP_W, NUM_SEGMENTS => NUM_SEGMENTS,
            PROBE_MUX_W => PROBE_MUX_W, STARTUP_ARM => STARTUP_ARM,
            DEFAULT_TRIG_EXT => DEFAULT_TRIG_EXT, BURST_EN => 1,
            REL_COMPARE => REL_COMPARE, DUAL_COMPARE => DUAL_COMPARE,
            USER1_DATA_EN => USER1_DATA_EN,
            HEADER_EN => 1, TLR_RESET_EN => TLR_RESET_EN,
            EIO_IN_W => EIO_IN_W, EIO_OUT_W => EIO_OUT_W,
            ELA_PORT_COUNT => ELA_PORT_COUNT,
            ELA_SAMPLE_WS => ELA_SAMPLE_WS, ELA_DEPTHS => ELA_DEPTHS, ELA_BUILD_IDS => ELA_BUILD_IDS,
            ELA_TRIG_STAGES => ELA_TRIG_STAGES, ELA_STOR_QUALS => ELA_STOR_QUALS,
            ELA_INPUT_PIPES => ELA_INPUT_PIPES, ELA_NUM_CHANNELS => ELA_NUM_CHANNELS,
            ELA_DECIM_ENS => ELA_DECIM_ENS, ELA_EXT_TRIG_ENS => ELA_EXT_TRIG_ENS,
            ELA_TIMESTAMP_WS => ELA_TIMESTAMP_WS, ELA_NUM_SEGMENTS => ELA_NUM_SEGMENTS,
            ELA_PROBE_MUX_WS => ELA_PROBE_MUX_WS, ELA_STARTUP_ARMS => ELA_STARTUP_ARMS,
            ELA_DEFAULT_TRIG_EXTS => ELA_DEFAULT_TRIG_EXTS,
            ELA_REL_COMPARES => ELA_REL_COMPARES, ELA_DUAL_COMPARES => ELA_DUAL_COMPARES,
            ELA_USER1_DATA_ENS => ELA_USER1_DATA_ENS, READBACK_RAM => READBACK_RAM,
            EIO_IN_WS => EIO_IN_WS, EIO_OUT_WS => EIO_OUT_WS,
            AXI_MON_EN => AXI_MON_EN, AXI_ADDR_W => AXI_ADDR_W,
            AXI_DATA_W => AXI_DATA_W, AXI_MON_DEPTH => AXI_MON_DEPTH,
            AXI_MON_TIMESTAMP_W => AXI_MON_TIMESTAMP_W, AXI_MON_NUM_SEGMENTS => AXI_MON_NUM_SEGMENTS,
            AXI_MON_TRIG_STAGES => AXI_MON_TRIG_STAGES, AXI_MON_DECODE_EN => AXI_MON_DECODE_EN,
            AXI_MON_USER1_DATA_EN => AXI_MON_USER1_DATA_EN
        )
        port map (
            ela_sample_clk => ela_sample_clk, ela_sample_rst => sample_rst,
            ela_probe_in => ela_probe_in, ela_trigger_in => ela_trigger_in,
            ela_trigger_out => ela_trigger_out, ela_armed_out => ela_armed_out,
            eio_probe_in => eio_probe_in, eio_probe_out => eio_probe_out,
            jtag_clk => tck, jtag_rst => por_rst,
            proto_rst => proto_rst, tlr => tlr_sync,
            jtag_wr_en => jtag_wr_en, jtag_rd_en => jtag_rd_en,
            jtag_addr => jtag_addr, jtag_wdata => jtag_wdata,
            jtag_rdata => jtag_rdata,
            burst_rd_addr => burst_rd_addr,
            burst_rd_active => burst_rd_active,
            burst_rd_data => burst_rd_data,
            burst_rd_ts_data => burst_rd_ts_data,
            burst_start => burst_start,
            burst_timestamp => burst_timestamp,
            burst_start_ptr => burst_start_ptr,
            burst_header => burst_header,

            axi_aclk => axi_aclk, axi_aresetn => axi_aresetn and not hub_por,
            axi_awaddr => axi_awaddr, axi_awprot => axi_awprot,
            axi_awvalid => axi_awvalid, axi_awready => axi_awready,
            axi_wdata => axi_wdata, axi_wstrb => axi_wstrb,
            axi_wvalid => axi_wvalid, axi_wready => axi_wready,
            axi_bresp => axi_bresp, axi_bvalid => axi_bvalid,
            axi_bready => axi_bready, axi_araddr => axi_araddr,
            axi_arprot => axi_arprot, axi_arvalid => axi_arvalid,
            axi_arready => axi_arready, axi_rdata => axi_rdata,
            axi_rresp => axi_rresp, axi_rvalid => axi_rvalid,
            axi_rready => axi_rready, axi_trigger_in => axi_trigger_in,
            axi_trigger_out => axi_trigger_out, axi_armed_out => axi_armed_out
        );
end architecture rtl;
