-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- VHDL mirror of fcapz_ela_tiny_xilinxus.v: see that file for the description.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_ela_tiny_xilinxus is
    generic (
        SAMPLE_W    : positive := 8;
        DEPTH       : positive := 1024;
        STARTUP_ARM : natural  := 0;
        BURST_W     : positive := 256;
        BURST_EN    : natural  := 1;
        SINGLE_CHAIN_BURST : natural := 1;
        CTRL_CHAIN  : positive := 1;
        DATA_CHAIN  : positive := 2
    );
    port (
        sample_clk : in  std_logic;
        sample_rst : in  std_logic;
        probe_in   : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        armed_out  : out std_logic
    );
end entity fcapz_ela_tiny_xilinxus;

architecture rtl of fcapz_ela_tiny_xilinxus is
begin
    u_inner : entity work.fcapz_ela_tiny_xilinx7
        generic map (
            SAMPLE_W => SAMPLE_W, DEPTH => DEPTH, STARTUP_ARM => STARTUP_ARM,
            BURST_W => BURST_W, BURST_EN => BURST_EN,
            SINGLE_CHAIN_BURST => SINGLE_CHAIN_BURST,
            CTRL_CHAIN => CTRL_CHAIN, DATA_CHAIN => DATA_CHAIN
        )
        port map (
            sample_clk => sample_clk, sample_rst => sample_rst,
            probe_in => probe_in, armed_out => armed_out
        );
end architecture rtl;
