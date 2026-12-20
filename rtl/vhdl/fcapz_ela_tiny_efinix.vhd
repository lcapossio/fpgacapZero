-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- VHDL mirror of fcapz_ela_tiny_efinix.v: see that file for the description.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_ela_tiny_efinix is
    generic (
        SAMPLE_W    : positive := 8;
        DEPTH       : positive := 1024;
        STARTUP_ARM : natural  := 0;
        BURST_W     : positive := 256
    );
    port (
        sample_clk : in  std_logic;
        sample_rst : in  std_logic;
        probe_in   : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        armed_out  : out std_logic;
        jtag1_tck     : in  std_logic;
        jtag1_drck    : in  std_logic;
        jtag1_tdi     : in  std_logic;
        jtag1_tdo     : out std_logic;
        jtag1_capture : in  std_logic;
        jtag1_shift   : in  std_logic;
        jtag1_update  : in  std_logic;
        jtag1_sel     : in  std_logic;
        jtag2_tck     : in  std_logic;
        jtag2_drck    : in  std_logic;
        jtag2_tdi     : in  std_logic;
        jtag2_tdo     : out std_logic;
        jtag2_capture : in  std_logic;
        jtag2_shift   : in  std_logic;
        jtag2_update  : in  std_logic;
        jtag2_sel     : in  std_logic
    );
end entity fcapz_ela_tiny_efinix;

architecture rtl of fcapz_ela_tiny_efinix is
    constant PTR_W : positive := fcapz_clog2(DEPTH);

    signal tap1_tck, tap1_tdi, tap1_tdo : std_logic;
    signal tap1_capture, tap1_shift, tap1_update, tap1_sel : std_logic;
    signal tap2_tck, tap2_tdi, tap2_tdo : std_logic;
    signal tap2_capture, tap2_shift, tap2_update, tap2_sel : std_logic;

    -- Do not clock the core from the interface's reg_clk output: without flattening,
    -- yosys can chain two clock buffers on TCK, and reads fail (issue 108).
    signal jtag_rst   : std_logic;
    signal jtag_wr_en : std_logic;
    signal jtag_rd_en : std_logic;
    signal jtag_addr  : std_logic_vector(15 downto 0);
    signal jtag_wdata : std_logic_vector(31 downto 0);
    signal jtag_rdata : std_logic_vector(31 downto 0);

    signal burst_rd_addr    : std_logic_vector(PTR_W - 1 downto 0);
    signal burst_rd_active  : std_logic;
    signal burst_rd_data    : std_logic_vector(SAMPLE_W - 1 downto 0);
    signal burst_rd_ts_data : std_logic_vector(0 downto 0);
    signal burst_start      : std_logic;
    signal burst_timestamp  : std_logic;
    signal burst_start_ptr  : std_logic_vector(PTR_W - 1 downto 0);
    signal jtag_rst_ctrl    : std_logic;
    signal jtag_rst_data    : std_logic;
begin
    u_tap_ctrl : entity work.jtag_tap_efinix
        port map (
            user_tck => jtag1_tck, user_drck => jtag1_drck,
            user_tdi => jtag1_tdi, user_tdo => jtag1_tdo,
            user_capture => jtag1_capture, user_shift => jtag1_shift,
            user_update => jtag1_update, user_sel => jtag1_sel,
            tck => tap1_tck, tdi => tap1_tdi, tdo => tap1_tdo,
            capture => tap1_capture, shift => tap1_shift,
            update => tap1_update, sel => tap1_sel
        );

    u_tap_data : entity work.jtag_tap_efinix
        port map (
            user_tck => jtag2_tck, user_drck => jtag2_drck,
            user_tdi => jtag2_tdi, user_tdo => jtag2_tdo,
            user_capture => jtag2_capture, user_shift => jtag2_shift,
            user_update => jtag2_update, user_sel => jtag2_sel,
            tck => tap2_tck, tdi => tap2_tdi, tdo => tap2_tdo,
            capture => tap2_capture, shift => tap2_shift,
            update => tap2_update, sel => tap2_sel
        );

    u_rst_sync_ctrl : entity work.reset_sync
        port map (clk => tap1_tck, arst => sample_rst, srst => jtag_rst_ctrl);

    u_rst_sync_data : entity work.reset_sync
        port map (clk => tap2_tck, arst => sample_rst, srst => jtag_rst_data);

    u_reg : entity work.jtag_reg_iface
        port map (
            arst => jtag_rst_ctrl,
            tck => tap1_tck, tdi => tap1_tdi, tdo => tap1_tdo,
            capture => tap1_capture, shift_en => tap1_shift,
            update => tap1_update, sel => tap1_sel,
            reg_clk => open, reg_rst => jtag_rst,
            reg_wr_en => jtag_wr_en, reg_rd_en => jtag_rd_en,
            reg_addr => jtag_addr, reg_wdata => jtag_wdata,
            reg_rdata => jtag_rdata
        );

    u_ela : entity work.fcapz_ela_tiny
        generic map (SAMPLE_W => SAMPLE_W, DEPTH => DEPTH, STARTUP_ARM => STARTUP_ARM)
        port map (
            sample_clk => sample_clk, sample_rst => sample_rst,
            probe_in => probe_in,
            trigger_in => '0', trigger_out => open, armed_out => armed_out,
            jtag_clk => tap1_tck, jtag_rst => jtag_rst,
            jtag_wr_en => jtag_wr_en, jtag_rd_en => jtag_rd_en,
            jtag_addr => jtag_addr, jtag_wdata => jtag_wdata,
            jtag_rdata => jtag_rdata,
            burst_rd_addr => burst_rd_addr, burst_rd_active => burst_rd_active,
            burst_rd_data => burst_rd_data, burst_rd_ts_data => burst_rd_ts_data,
            burst_start => burst_start, burst_timestamp => burst_timestamp,
            burst_start_ptr => burst_start_ptr
        );

    u_burst : entity work.jtag_burst_read
        generic map (
            SAMPLE_W => SAMPLE_W, TIMESTAMP_W => 0,
            DEPTH => DEPTH, BURST_W => BURST_W, SEG_DEPTH => DEPTH
        )
        port map (
            arst => jtag_rst_data,
            tck => tap2_tck, tdi => tap2_tdi, tdo => tap2_tdo,
            capture => tap2_capture, shift_en => tap2_shift,
            update => tap2_update, sel => tap2_sel,
            mem_addr => burst_rd_addr, mem_active => burst_rd_active,
            sample_data => burst_rd_data, timestamp_data => burst_rd_ts_data,
            burst_start => burst_start, burst_timestamp => burst_timestamp,
            burst_ptr_in => burst_start_ptr
        );
end architecture rtl;
