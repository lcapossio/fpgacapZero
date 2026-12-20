-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- VHDL version of arty_a7_tiny_top.v: fcapz_ela_tiny_xilinx7 (the VHDL
-- wrapper) watching a free-running 8-bit counter.  btn[0] resets, led[0] is
-- the ELA's armed flag, led[3] a heartbeat.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity arty_a7_tiny_top is
    port (
        clk : in  std_logic;   -- 100 MHz
        btn : in  std_logic_vector(3 downto 0);
        led : out std_logic_vector(3 downto 0)
    );
end entity arty_a7_tiny_top;

architecture rtl of arty_a7_tiny_top is
    signal rst_sync  : std_logic_vector(1 downto 0) := "11";
    signal rst       : std_logic;
    signal counter   : unsigned(7 downto 0) := (others => '0');
    signal armed     : std_logic;
    signal heartbeat : unsigned(25 downto 0) := (others => '0');
begin
    rst <= rst_sync(1);

    p_clk : process (clk)
    begin
        if rising_edge(clk) then
            rst_sync  <= rst_sync(0) & btn(0);
            heartbeat <= heartbeat + 1;
            if rst = '1' then
                counter <= (others => '0');
            else
                counter <= counter + 1;
            end if;
        end if;
    end process;

    u_ela : entity work.fcapz_ela_tiny_xilinx7
        generic map (
            SAMPLE_W => 8,
            DEPTH    => 1024
        )
        port map (
            sample_clk => clk,
            sample_rst => rst,
            probe_in   => std_logic_vector(counter),
            armed_out  => armed
        );

    led <= heartbeat(25) & "00" & armed;
end architecture rtl;
