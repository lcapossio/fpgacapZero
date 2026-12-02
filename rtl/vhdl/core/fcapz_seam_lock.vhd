-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- Advisory ownership lock on the register seam.  P4.
-- VHDL parity of rtl/fcapz_seam_lock.v -- see that file for the full contract,
-- including why this is advisory rather than enforced (the seam carries no
-- master identity, and SmartConnect IDs cannot supply one).
--
-- Summary of the guarantee: cooperating clients with distinct tokens serialize
-- complete capture operations; a conflicting claim leaves ownership unchanged
-- and the claimant detects the failure.  It does NOT exclude an uncooperative
-- client.
--
-- Registers (defaults 0xFFF4-0xFFFC, the top of the ELA's aperture): CAPS (RO
-- magic, the lock's version), LOCK (read owner / write test-and-set claim), REL
-- (write owner token to release, or FORCE_KEY to revoke).  A read of
-- ANNOUNCE_ADDR (the ELA's COMPARE_CAPS) comes back with ANNOUNCE_MASK (bit 31)
-- set, which is how a driver tells "not implemented" from "free".  Every write
-- to a lock address is consumed here and never reaches the core.  The return
-- mux is combinational, so the front end's N+2 capture still holds.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity fcapz_seam_lock is
    generic (
        LOCK_EN    : natural := 0;
        ADDR_CAPS  : std_logic_vector(15 downto 0) := x"FFF4";
        ADDR_LOCK  : std_logic_vector(15 downto 0) := x"FFF8";
        ADDR_REL   : std_logic_vector(15 downto 0) := x"FFFC";
        CAPS_MAGIC : std_logic_vector(31 downto 0) := x"4C4B0001";
        FORCE_KEY  : std_logic_vector(31 downto 0) := x"464F5243";
        ANNOUNCE_ADDR : std_logic_vector(15 downto 0) := x"00E0";  -- ELA COMPARE_CAPS
        ANNOUNCE_MASK : std_logic_vector(31 downto 0) := x"80000000"  -- bit 31: lock present
    );
    port (
        clk        : in  std_logic;
        rst        : in  std_logic;   -- active-high; use the coherent seam reset

        -- Upstream: from the front-end adapter
        u_wr_en    : in  std_logic;
        u_rd_en    : in  std_logic;
        u_addr     : in  std_logic_vector(15 downto 0);
        u_wdata    : in  std_logic_vector(31 downto 0);
        u_rdata    : out std_logic_vector(31 downto 0);

        -- Downstream: to the core
        d_wr_en    : out std_logic;
        d_rd_en    : out std_logic;
        d_addr     : out std_logic_vector(15 downto 0);
        d_wdata    : out std_logic_vector(31 downto 0);
        d_rdata    : in  std_logic_vector(31 downto 0);

        -- Observability
        lock_owner : out std_logic_vector(31 downto 0)
    );
end entity fcapz_seam_lock;

architecture rtl of fcapz_seam_lock is
begin

    g_lock : if LOCK_EN /= 0 generate
        signal owner : std_logic_vector(31 downto 0) := (others => '0');

        signal sel_caps : std_logic;
        signal sel_lock : std_logic;
        signal sel_rel  : std_logic;
        signal sel_any  : std_logic;
        signal sel_ann  : std_logic;
    begin
        sel_caps <= '1' when u_addr = ADDR_CAPS else '0';
        sel_lock <= '1' when u_addr = ADDR_LOCK else '0';
        sel_rel  <= '1' when u_addr = ADDR_REL  else '0';
        sel_any  <= sel_caps or sel_lock or sel_rel;
        sel_ann  <= '1' when u_addr = ANNOUNCE_ADDR else '0';

        process (clk, rst) is
        begin
            if rst = '1' then
                owner <= (others => '0');
            elsif rising_edge(clk) then
                if u_wr_en = '1' and sel_lock = '1' then
                    -- Test-and-set. Token 0 is not a valid claim (0 = free).
                    if u_wdata /= x"00000000" and u_wdata /= FORCE_KEY
                       and (owner = x"00000000" or owner = u_wdata) then
                        owner <= u_wdata;
                    end if;
                elsif u_wr_en = '1' and sel_rel = '1' then
                    if u_wdata = FORCE_KEY then
                        owner <= (others => '0');            -- revocation
                    elsif owner /= x"00000000" and u_wdata = owner then
                        owner <= (others => '0');            -- owner releases
                    end if;
                end if;
            end if;
        end process;

        -- Consume every lock write; pass everything else through untouched.
        d_wr_en <= u_wr_en and not sel_any;
        d_rd_en <= u_rd_en;
        d_addr  <= u_addr;
        d_wdata <= u_wdata;

        u_rdata <= CAPS_MAGIC     when sel_caps = '1' else
                   owner          when sel_lock = '1' else
                   x"00000000"    when sel_rel  = '1' else
                   (d_rdata or ANNOUNCE_MASK) when sel_ann = '1' else
                   d_rdata;

        lock_owner <= owner;
    end generate g_lock;

    g_bypass : if LOCK_EN = 0 generate
        -- Fully transparent. COMPARE_CAPS bit 31 stays clear, which is the "not
        -- implemented" answer drivers look for.
        d_wr_en    <= u_wr_en;
        d_rd_en    <= u_rd_en;
        d_addr     <= u_addr;
        d_wdata    <= u_wdata;
        u_rdata    <= d_rdata;
        lock_owner <= (others => '0');
    end generate g_bypass;

end architecture rtl;
