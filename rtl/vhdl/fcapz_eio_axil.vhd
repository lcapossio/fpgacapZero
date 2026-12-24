-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- fpgacapZero EIO behind an AXI4-Lite slave (no BSCAN/JTAG).
-- VHDL parity of rtl/fcapz_eio_axil.v -- see that file for the full contract.
--
-- fcapz_eio + fcapz_axil_regbus, mirroring fcapz_ela_axi minus the data plane.
-- The AXI byte address maps 1:1 to the core register offset.  Single clock
-- domain: the EIO has no config/arm toggle CDC, so the ELA's CDC risk does not
-- transfer and this parity is single-clock.  probe_in is synchronised per word
-- inside fcapz_eio, not captured coherently across the bus.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_pkg.all;

entity fcapz_eio_axil is
    generic (
        IN_W       : positive := 32;
        OUT_W      : positive := 32;
        -- AXI address bits mapped to the register offset. They must reach the
        -- last OUT word: at least 9.
        AXI_ADDR_W : positive := 16
    );
    port (
        -- AXI4-Lite control interface
        axi_clk       : in  std_logic;
        axi_rst       : in  std_logic;   -- active-high
        s_axi_awaddr  : in  std_logic_vector(AXI_ADDR_W - 1 downto 0);
        s_axi_awvalid : in  std_logic;
        s_axi_awready : out std_logic;
        s_axi_wdata   : in  std_logic_vector(31 downto 0);
        s_axi_wstrb   : in  std_logic_vector(3 downto 0);
        s_axi_wvalid  : in  std_logic;
        s_axi_wready  : out std_logic;
        s_axi_bresp   : out std_logic_vector(1 downto 0);
        s_axi_bvalid  : out std_logic;
        s_axi_bready  : in  std_logic;
        s_axi_araddr  : in  std_logic_vector(AXI_ADDR_W - 1 downto 0);
        -- Read burst length - 1. AXI4-Lite has no ARLEN: tie it to 0 for such a
        -- master.
        s_axi_arlen   : in  std_logic_vector(7 downto 0);
        s_axi_arvalid : in  std_logic;
        s_axi_arready : out std_logic;
        s_axi_rdata   : out std_logic_vector(31 downto 0);
        s_axi_rresp   : out std_logic_vector(1 downto 0);
        s_axi_rlast   : out std_logic;                      -- last read-burst beat
        s_axi_rvalid  : out std_logic;
        s_axi_rready  : in  std_logic;

        -- Fabric-side probes
        probe_in      : in  std_logic_vector(IN_W - 1 downto 0);
        probe_out     : out std_logic_vector(OUT_W - 1 downto 0)
    );
end entity fcapz_eio_axil;

architecture rtl of fcapz_eio_axil is

    signal seam_rst : std_logic;

    signal reg_wr_en : std_logic;
    signal reg_rd_en : std_logic;
    signal reg_addr  : std_logic_vector(15 downto 0);
    signal reg_wdata : std_logic_vector(31 downto 0);
    signal reg_rdata : std_logic_vector(31 downto 0);

begin

    -- Outputs past the port's range could not be driven.
    assert AXI_ADDR_W > 30 or 2 ** AXI_ADDR_W >= 16#0100# + 4 * ((OUT_W + 31) / 32)
        report "fcapz_eio_axil: AXI_ADDR_W must reach the last OUT word"
        severity failure;

    u_rst_seam : entity work.reset_sync
        port map (clk => axi_clk, arst => axi_rst, srst => seam_rst);

    u_regbus : entity work.fcapz_axil_regbus
        generic map (ADDR_W => AXI_ADDR_W, REQUIRE_FULL_STRB => 1, REQUIRE_ALIGNED => 1)
        port map (
            axi_clk => axi_clk, axi_rst => seam_rst,
            s_axi_awaddr => s_axi_awaddr, s_axi_awvalid => s_axi_awvalid, s_axi_awready => s_axi_awready,
            s_axi_wdata => s_axi_wdata, s_axi_wstrb => s_axi_wstrb, s_axi_wvalid => s_axi_wvalid, s_axi_wready => s_axi_wready,
            s_axi_bresp => s_axi_bresp, s_axi_bvalid => s_axi_bvalid, s_axi_bready => s_axi_bready,
            s_axi_araddr => s_axi_araddr, s_axi_arlen => s_axi_arlen, s_axi_arvalid => s_axi_arvalid, s_axi_arready => s_axi_arready,
            s_axi_rdata => s_axi_rdata, s_axi_rresp => s_axi_rresp, s_axi_rlast => s_axi_rlast, s_axi_rvalid => s_axi_rvalid, s_axi_rready => s_axi_rready,
            reg_wr_en => reg_wr_en, reg_rd_en => reg_rd_en, reg_addr => reg_addr,
            reg_wdata => reg_wdata, reg_rdata => reg_rdata
        );

    -- reg_rd_en is deliberately unused: the EIO read mux is combinational and
    -- side-effect free, and the regbus holds reg_addr stable through the N+2
    -- capture instant, so there is nothing to strobe.

    u_eio : entity work.fcapz_eio
        generic map (IN_W => IN_W, OUT_W => OUT_W)
        port map (
            probe_in => probe_in, probe_out => probe_out,
            jtag_clk => axi_clk, jtag_rst => seam_rst,
            jtag_wr_en => reg_wr_en,
            jtag_addr => reg_addr, jtag_wdata => reg_wdata, jtag_rdata => reg_rdata
        );

end architecture rtl;
