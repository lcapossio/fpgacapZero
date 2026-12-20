-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- VHDL mirror of fcapz_ela_tiny_ecp5.v: see that file for the description.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_ela_tiny_ecp5 is
    generic (
        SAMPLE_W    : positive := 8;
        DEPTH       : positive := 1024;
        STARTUP_ARM : natural  := 0;
        BURST_W     : positive := 256;
        BURST_EN    : natural  := 1;  -- 0 = registers only, no burst readout
        CTRL_CHAIN  : positive := 1   -- 1 = ER1, 2 = ER2
    );
    port (
        sample_clk : in  std_logic;
        sample_rst : in  std_logic;
        probe_in   : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        armed_out  : out std_logic
    );
end entity fcapz_ela_tiny_ecp5;

architecture rtl of fcapz_ela_tiny_ecp5 is
    constant PTR_W : positive := fcapz_clog2(DEPTH);

    signal tap_tck, tap_tdi, tap_tdo_next : std_logic;
    signal tap_capture, tap_shift, tap_update, tap_sel : std_logic;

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
begin
    assert CTRL_CHAIN = 1 or CTRL_CHAIN = 2
        report "fcapz_ela_tiny_ecp5: CTRL_CHAIN must be 1 (ER1) or 2 (ER2)"
        severity failure;

    u_tap_ctrl : entity work.jtag_tap_ecp5
        generic map (CHAIN => CTRL_CHAIN)
        port map (
            tck => tap_tck, tdi => tap_tdi, tdo_next => tap_tdo_next,
            capture => tap_capture, shift => tap_shift,
            update => tap_update, sel => tap_sel
        );

    u_rst_sync_ctrl : entity work.reset_sync
        port map (clk => tap_tck, arst => sample_rst, srst => jtag_rst_ctrl);

    g_pipe_iface : if BURST_EN /= 0 generate
    begin
        u_pipe : entity work.jtag_pipe_iface
            generic map (
                SAMPLE_W => SAMPLE_W, TIMESTAMP_W => 0,
                DEPTH => DEPTH, BURST_W => BURST_W, SEG_DEPTH => DEPTH,
                BURST_PTR_ADDR => 16#002C#
            )
            port map (
                arst => jtag_rst_ctrl,
                tck => tap_tck, tdi => tap_tdi, tdo => open, tdo_next => tap_tdo_next,
                capture => tap_capture, shift_en => tap_shift,
                update => tap_update, sel => tap_sel,
                reg_clk => open, reg_rst => jtag_rst,
                reg_wr_en => jtag_wr_en, reg_rd_en => jtag_rd_en,
                reg_addr => jtag_addr, reg_wdata => jtag_wdata,
                reg_rdata => jtag_rdata,
                mem_addr => burst_rd_addr, mem_active => burst_rd_active,
                sample_data => burst_rd_data, timestamp_data => burst_rd_ts_data,
                burst_start => burst_start, burst_timestamp => burst_timestamp,
                burst_ptr_in => burst_start_ptr
            );
    end generate;

    g_reg_iface : if BURST_EN = 0 generate
    begin
        u_reg : entity work.jtag_reg_iface
            port map (
                arst => jtag_rst_ctrl,
                tck => tap_tck, tdi => tap_tdi, tdo => open, tdo_next => tap_tdo_next,
                capture => tap_capture, shift_en => tap_shift,
                update => tap_update, sel => tap_sel,
                reg_clk => open, reg_rst => jtag_rst,
                reg_wr_en => jtag_wr_en, reg_rd_en => jtag_rd_en,
                reg_addr => jtag_addr, reg_wdata => jtag_wdata,
                reg_rdata => jtag_rdata
            );
        burst_rd_addr   <= (others => '0');
        burst_rd_active <= '0';
    end generate;

    u_ela : entity work.fcapz_ela_tiny
        generic map (SAMPLE_W => SAMPLE_W, DEPTH => DEPTH, STARTUP_ARM => STARTUP_ARM)
        port map (
            sample_clk => sample_clk, sample_rst => sample_rst,
            probe_in => probe_in,
            trigger_in => '0', trigger_out => open, armed_out => armed_out,
            jtag_clk => tap_tck, jtag_rst => jtag_rst,
            jtag_wr_en => jtag_wr_en, jtag_rd_en => jtag_rd_en,
            jtag_addr => jtag_addr, jtag_wdata => jtag_wdata,
            jtag_rdata => jtag_rdata,
            burst_rd_addr => burst_rd_addr, burst_rd_active => burst_rd_active,
            burst_rd_data => burst_rd_data, burst_rd_ts_data => burst_rd_ts_data,
            burst_start => burst_start, burst_timestamp => burst_timestamp,
            burst_start_ptr => burst_start_ptr
        );
end architecture rtl;
