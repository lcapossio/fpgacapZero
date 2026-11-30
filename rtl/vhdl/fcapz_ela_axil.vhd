-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- AXI4-Lite control and burst sample readback for the fpgacapZero ELA.
-- See rtl/fcapz_ela_axil.v for the clocks, register map and reset contract.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_pkg.all;
use work.fcapz_util_pkg.all;

entity fcapz_ela_axil is
    generic (
        SAMPLE_W         : positive := 8;
        DEPTH            : positive := 1024;
        TRIG_STAGES      : positive := 1;
        STOR_QUAL        : natural  := 0;
        INPUT_PIPE       : natural  := 0;
        NUM_CHANNELS     : positive := 1;
        DECIM_EN         : natural  := 0;
        EXT_TRIG_EN      : natural  := 0;
        TIMESTAMP_W      : natural  := 0;
        NUM_SEGMENTS     : positive := 1;
        PROBE_MUX_W      : natural  := 0;
        STARTUP_ARM      : natural  := 0;
        DEFAULT_TRIG_EXT : natural  := 0;
        REL_COMPARE      : natural  := 0;
        DUAL_COMPARE     : natural  := 1;
        USER1_DATA_EN    : natural  := 1;
        AXI_ADDR_W       : positive := 16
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
        s_axi_arlen   : in  std_logic_vector(7 downto 0);   -- read burst length - 1 (P1)
        s_axi_arvalid : in  std_logic;
        s_axi_arready : out std_logic;
        s_axi_rdata   : out std_logic_vector(31 downto 0);
        s_axi_rresp   : out std_logic_vector(1 downto 0);
        s_axi_rlast   : out std_logic;                      -- last read-burst beat (P1)
        s_axi_rvalid  : out std_logic;
        s_axi_rready  : in  std_logic;

        -- Capture-side interface
        sample_clk    : in  std_logic;
        sample_rst    : in  std_logic;   -- active-high
        probe_in      : in  std_logic_vector(fcapz_probe_width(PROBE_MUX_W, NUM_CHANNELS, SAMPLE_W) - 1 downto 0);
        trigger_in    : in  std_logic;
        trigger_out   : out std_logic;
        armed_out     : out std_logic;

        -- Level interrupt: capture complete (axi_clk domain)
        irq_out       : out std_logic
    );
end entity fcapz_ela_axil;

architecture rtl of fcapz_ela_axil is

    signal arst_common : std_logic;
    signal seam_rst    : std_logic;
    signal samp_rst    : std_logic;

    signal reg_wr_en : std_logic;
    signal reg_rd_en : std_logic;
    signal reg_addr  : std_logic_vector(15 downto 0);
    signal reg_wdata : std_logic_vector(31 downto 0);
    signal reg_rdata : std_logic_vector(31 downto 0);

    -- Burst/sample-readback tie-offs (P0: control aperture only).
    signal tie_burst_addr : std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0) := (others => '0');

begin

    -- Coherent reset: assert to both domains together, sync-release per clock.
    arst_common <= axi_rst or sample_rst;

    u_rst_seam : entity work.reset_sync
        port map (clk => axi_clk, arst => arst_common, srst => seam_rst);

    u_rst_samp : entity work.reset_sync
        port map (clk => sample_clk, arst => arst_common, srst => samp_rst);

    u_regbus : entity work.fcapz_axil_regbus
        generic map (ADDR_W => AXI_ADDR_W, EXTRA_RD_WAIT => 1)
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

    u_ela : entity work.fcapz_ela
        generic map (
            SAMPLE_W => SAMPLE_W, DEPTH => DEPTH,
            TRIG_STAGES => TRIG_STAGES, STOR_QUAL => STOR_QUAL,
            NUM_CHANNELS => NUM_CHANNELS, INPUT_PIPE => INPUT_PIPE,
            DECIM_EN => DECIM_EN, EXT_TRIG_EN => EXT_TRIG_EN,
            TIMESTAMP_W => TIMESTAMP_W, NUM_SEGMENTS => NUM_SEGMENTS,
            PROBE_MUX_W => PROBE_MUX_W, STARTUP_ARM => STARTUP_ARM,
            DEFAULT_TRIG_EXT => DEFAULT_TRIG_EXT,
            REL_COMPARE => REL_COMPARE, DUAL_COMPARE => DUAL_COMPARE,
            USER1_DATA_EN => USER1_DATA_EN, SEAM_RD_PIPE => 1
        )
        port map (
            sample_clk => sample_clk, sample_rst => samp_rst,
            probe_in => probe_in,
            trigger_in => trigger_in, trigger_out => trigger_out, armed_out => armed_out,
            done_out => irq_out,
            jtag_clk => axi_clk, jtag_rst => seam_rst,
            jtag_wr_en => reg_wr_en, jtag_rd_en => reg_rd_en,
            jtag_addr => reg_addr, jtag_wdata => reg_wdata, jtag_rdata => reg_rdata,
            burst_rd_addr => tie_burst_addr, burst_rd_active => '0',
            burst_rd_data => open, burst_rd_ts_data => open,
            burst_start => open, burst_timestamp => open, burst_start_ptr => open
        );

end architecture rtl;
