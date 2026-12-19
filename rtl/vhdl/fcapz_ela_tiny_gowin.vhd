-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- VHDL mirror of fcapz_ela_tiny_gowin.v: see that file for the description.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_ela_tiny_gowin is
    generic (
        SAMPLE_W    : positive := 8;
        DEPTH       : positive := 1024;
        STARTUP_ARM : natural  := 0;
        CHAIN       : positive := 1
    );
    port (
        clk           : in  std_logic;
        jtag_activity : out std_logic;
        sample_clk    : in  std_logic;
        sample_rst    : in  std_logic;
        probe_in      : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        armed_out     : out std_logic;
        tms_pad_i     : in  std_logic;
        tck_pad_i     : in  std_logic;
        tdi_pad_i     : in  std_logic;
        tdo_pad_o     : out std_logic
    );
end entity fcapz_ela_tiny_gowin;

architecture rtl of fcapz_ela_tiny_gowin is
    constant PTR_W     : positive := fcapz_clog2(DEPTH);
    constant CHAIN_IDX : natural := CHAIN - 1;

    signal tap_tdi       : std_logic;
    signal tap_tdo       : std_logic_vector(1 downto 0);
    signal tap_capture   : std_logic_vector(1 downto 0);
    signal tap_shift_in  : std_logic_vector(1 downto 0);
    signal tap_shift_out : std_logic_vector(1 downto 0);
    signal tap_update    : std_logic_vector(1 downto 0);
    signal tap_sel       : std_logic_vector(1 downto 0);

    -- Do not clock the core from the interface's reg_clk output: without flattening,
    -- yosys can chain two clock buffers, and reads fail (issue 108).
    signal jtag_rst   : std_logic;
    signal jtag_wr_en : std_logic;
    signal jtag_rd_en : std_logic;
    signal jtag_addr  : std_logic_vector(15 downto 0);
    signal jtag_wdata : std_logic_vector(31 downto 0);
    signal jtag_rdata : std_logic_vector(31 downto 0);
    signal jtag_rst_ctrl : std_logic;
begin
    assert CHAIN >= 1 and CHAIN <= 2
        report "fcapz_ela_tiny_gowin CHAIN must be 1 or 2"
        severity failure;

    -- The other user chain has no register interface; drive its TDO low.
    tap_tdo(1 - CHAIN_IDX) <= '0';

    u_tap_ctrl : entity work.jtag_tap_gowin
        port map (
            sysclk => clk,
            activity => jtag_activity,
            tdi => tap_tdi,
            tdo => tap_tdo,
            capture => tap_capture,
            shift_in => tap_shift_in,
            shift_out => tap_shift_out,
            update => tap_update,
            sel => tap_sel,
            tms_pad_i => tms_pad_i,
            tck_pad_i => tck_pad_i,
            tdi_pad_i => tdi_pad_i,
            tdo_pad_o => tdo_pad_o
        );

    u_rst_sync_ctrl : entity work.reset_sync
        port map (clk => clk, arst => sample_rst, srst => jtag_rst_ctrl);

    u_reg : entity work.jtag_reg_iface_gowin
        port map (
            arst => jtag_rst_ctrl,
            tck => clk,
            tdi => tap_tdi,
            tdo => tap_tdo(CHAIN_IDX),
            capture => tap_capture(CHAIN_IDX),
            shift_in_en => tap_shift_in(CHAIN_IDX),
            shift_out_en => tap_shift_out(CHAIN_IDX),
            update => tap_update(CHAIN_IDX),
            sel => tap_sel(CHAIN_IDX),
            reg_clk => open,
            reg_rst => jtag_rst,
            reg_wr_en => jtag_wr_en,
            reg_rd_en => jtag_rd_en,
            reg_addr => jtag_addr,
            reg_wdata => jtag_wdata,
            reg_rdata => jtag_rdata
        );

    -- No burst engine: samples come back through the DATA register window.
    u_ela : entity work.fcapz_ela_tiny
        generic map (SAMPLE_W => SAMPLE_W, DEPTH => DEPTH, STARTUP_ARM => STARTUP_ARM)
        port map (
            sample_clk => sample_clk, sample_rst => sample_rst,
            probe_in => probe_in,
            trigger_in => '0', trigger_out => open, armed_out => armed_out,
            jtag_clk => clk, jtag_rst => jtag_rst,
            jtag_wr_en => jtag_wr_en, jtag_rd_en => jtag_rd_en,
            jtag_addr => jtag_addr, jtag_wdata => jtag_wdata,
            jtag_rdata => jtag_rdata,
            burst_rd_addr => (PTR_W - 1 downto 0 => '0'), burst_rd_active => '0',
            burst_rd_data => open, burst_rd_ts_data => open,
            burst_start => open, burst_timestamp => open,
            burst_start_ptr => open
        );

end architecture rtl;
