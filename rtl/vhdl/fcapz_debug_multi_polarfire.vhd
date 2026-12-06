-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - www.bard0.com - <hello@bard0.com>

-- Mixed debug wrapper for Microchip PolarFire / PolarFire SoC (UJTAG user
-- instruction IR_USER1): multiple ELAs plus optional EIOs behind the core
-- manager on one JTAG chain. IR_USER2 is unused but kept so it matches
-- fcapz_ela_polarfire. Connect the *_pad_i / tdo_pad_o ports straight to
-- top-level ports; Libero binds them to the dedicated JTAG pins. Only one
-- UJTAG is allowed per device, so this hub cannot coexist with
-- fcapz_ela_polarfire or fcapz_eio_polarfire. UJTAG has no Test-Logic-Reset
-- output, so TLR_RESET_EN is not offered. Libero ignores register initial
-- values on PolarFire: drive hub_por high from power-up until the fabric is
-- initialised (the inverted FABRIC_POR_N of PF_INIT_MONITOR, or a
-- CORERESET_PF reset); it resets the hub and every slot. Only the TAP is
-- vendor-specific; the rest is fcapz_debug_multi.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_debug_multi_polarfire is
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
        -- UJTAG user IR opcodes (16..127 are free; 0x10/0x11 belong to the
        -- PolarFire SoC MSS debug module, see jtag_tap_polarfire.vhd).
        IR_USER1         : std_logic_vector(7 downto 0) := x"20";
        IR_USER2         : std_logic_vector(7 downto 0) := x"21";
        REL_COMPARE      : natural := 0;
        DUAL_COMPARE     : natural := 1;
        USER1_DATA_EN    : natural := 1;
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
        ela_sample_clk  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_sample_rst  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_probe_in    : in  std_logic_vector(ELA_PORT_COUNT * fcapz_probe_width(PROBE_MUX_W, NUM_CHANNELS, SAMPLE_W) - 1 downto 0);
        ela_trigger_in  : in  std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_trigger_out : out std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        ela_armed_out   : out std_logic_vector(ELA_PORT_COUNT - 1 downto 0);
        eio_probe_in    : in  std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * EIO_IN_W - 1 downto 0);
        eio_probe_out   : out std_logic_vector(fcapz_nonzero_width(NUM_EIOS) * EIO_OUT_W - 1 downto 0);

        -- Power-on reset, active high: from power-up until the fabric is ready.
        hub_por         : in  std_logic;

        -- UJTAG JTAG pins: wire straight to top-level ports.
        tck_pad_i   : in  std_logic;
        tms_pad_i   : in  std_logic;
        tdi_pad_i   : in  std_logic;
        trstb_pad_i : in  std_logic;
        tdo_pad_o   : out std_logic;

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
end entity fcapz_debug_multi_polarfire;

architecture rtl of fcapz_debug_multi_polarfire is
    signal tap_tck, tap_tdi, tap_tdo : std_logic;
    signal tap_capture, tap_shift, tap_update, tap_sel : std_logic;
    signal ch2_tck_unused, ch2_tdi_unused, ch2_capture_unused : std_logic;
    signal ch2_shift_unused, ch2_update_unused, ch2_sel_unused : std_logic;
begin
    u_tap_ctrl : entity work.jtag_tap_polarfire
        generic map (IR_USER1 => IR_USER1, IR_USER2 => IR_USER2, CH2_EN => 0)
        port map (
            tck_pad_i => tck_pad_i, tms_pad_i => tms_pad_i, tdi_pad_i => tdi_pad_i,
            trstb_pad_i => trstb_pad_i, tdo_pad_o => tdo_pad_o,
            ch1_tck => tap_tck, ch1_tdi => tap_tdi, ch1_tdo => tap_tdo,
            ch1_capture => tap_capture, ch1_shift => tap_shift,
            ch1_update => tap_update, ch1_sel => tap_sel,
            ch2_tck => ch2_tck_unused, ch2_tdi => ch2_tdi_unused, ch2_tdo => '0',
            ch2_capture => ch2_capture_unused, ch2_shift => ch2_shift_unused,
            ch2_update => ch2_update_unused, ch2_sel => ch2_sel_unused
        );

    u_multi : entity work.fcapz_debug_multi
        generic map (
            NUM_ELAS => NUM_ELAS,
            EIO_EN => EIO_EN,
            NUM_EIOS => NUM_EIOS,
            SAMPLE_W => SAMPLE_W,
            DEPTH => DEPTH,
            TRIG_STAGES => TRIG_STAGES,
            STOR_QUAL => STOR_QUAL,
            INPUT_PIPE => INPUT_PIPE,
            NUM_CHANNELS => NUM_CHANNELS,
            DECIM_EN => DECIM_EN,
            EXT_TRIG_EN => EXT_TRIG_EN,
            TIMESTAMP_W => TIMESTAMP_W,
            NUM_SEGMENTS => NUM_SEGMENTS,
            PROBE_MUX_W => PROBE_MUX_W,
            STARTUP_ARM => STARTUP_ARM,
            DEFAULT_TRIG_EXT => DEFAULT_TRIG_EXT,
            BURST_W => BURST_W,
            REL_COMPARE => REL_COMPARE,
            DUAL_COMPARE => DUAL_COMPARE,
            USER1_DATA_EN => USER1_DATA_EN,
            TLR_RESET_EN => 0,
            EIO_IN_W => EIO_IN_W,
            EIO_OUT_W => EIO_OUT_W,
            ELA_PORT_COUNT => ELA_PORT_COUNT,
            ELA_SAMPLE_WS => ELA_SAMPLE_WS,
            ELA_DEPTHS => ELA_DEPTHS, ELA_BUILD_IDS => ELA_BUILD_IDS,
            ELA_TRIG_STAGES => ELA_TRIG_STAGES,
            ELA_STOR_QUALS => ELA_STOR_QUALS,
            ELA_INPUT_PIPES => ELA_INPUT_PIPES,
            ELA_NUM_CHANNELS => ELA_NUM_CHANNELS,
            ELA_DECIM_ENS => ELA_DECIM_ENS,
            ELA_EXT_TRIG_ENS => ELA_EXT_TRIG_ENS,
            ELA_TIMESTAMP_WS => ELA_TIMESTAMP_WS,
            ELA_NUM_SEGMENTS => ELA_NUM_SEGMENTS,
            ELA_PROBE_MUX_WS => ELA_PROBE_MUX_WS,
            ELA_STARTUP_ARMS => ELA_STARTUP_ARMS,
            ELA_DEFAULT_TRIG_EXTS => ELA_DEFAULT_TRIG_EXTS,
            ELA_REL_COMPARES => ELA_REL_COMPARES,
            ELA_DUAL_COMPARES => ELA_DUAL_COMPARES,
            ELA_USER1_DATA_ENS => ELA_USER1_DATA_ENS,
            EIO_IN_WS => EIO_IN_WS,
            EIO_OUT_WS => EIO_OUT_WS,
            AXI_MON_EN => AXI_MON_EN, AXI_ADDR_W => AXI_ADDR_W,
            AXI_DATA_W => AXI_DATA_W, AXI_MON_DEPTH => AXI_MON_DEPTH,
            AXI_MON_TIMESTAMP_W => AXI_MON_TIMESTAMP_W, AXI_MON_NUM_SEGMENTS => AXI_MON_NUM_SEGMENTS,
            AXI_MON_TRIG_STAGES => AXI_MON_TRIG_STAGES, AXI_MON_DECODE_EN => AXI_MON_DECODE_EN,
            AXI_MON_USER1_DATA_EN => AXI_MON_USER1_DATA_EN
        )
        port map (
            tck => tap_tck, tdi => tap_tdi, tdo => tap_tdo,
            capture => tap_capture, shift => tap_shift,
            update => tap_update, sel => tap_sel,
            tlr => '0',
            hub_por => hub_por,
            ela_sample_clk => ela_sample_clk,
            ela_sample_rst => ela_sample_rst,
            ela_probe_in => ela_probe_in,
            ela_trigger_in => ela_trigger_in,
            ela_trigger_out => ela_trigger_out,
            ela_armed_out => ela_armed_out,
            eio_probe_in => eio_probe_in,
            eio_probe_out => eio_probe_out,

            axi_aclk => axi_aclk, axi_aresetn => axi_aresetn,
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
