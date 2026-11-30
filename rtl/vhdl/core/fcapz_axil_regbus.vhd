-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- AXI4-Lite slave -> fpgacapZero register-bus ("jtag_*" seam) bridge.
-- VHDL parity of rtl/fcapz_axil_regbus.v -- see that file for the full contract.
--
-- Replaces the BSCAN/JTAG front end with an AXI4-Lite slave; register map is
-- unchanged (AXI byte address maps 1:1 to the core register offset). Writes pulse
-- reg_wr_en one axi_clk cycle; reads pulse reg_rd_en and capture reg_rdata two
-- cycles later. Control registers hold reg_rdata from one cycle after reg_rd_en;
-- the USER1 sample data window (addr >= ADDR_DATA_BASE) presents it two cycles
-- after, so capturing at the later instant serves both -- single-word sample
-- readback works over this same AXI-Lite aperture. The single seam is shared, so
-- read and write are serialized (writes first). wstrb is accepted but not honored
-- (word-only register file). Bulk (burst / AXI-Full) readback remains P1.

library ieee;
use ieee.std_logic_1164.all;

entity fcapz_axil_regbus is
    generic (
        ADDR_W : positive := 16   -- core register-offset width (byte address, 1:1)
    );
    port (
        axi_clk       : in  std_logic;
        axi_rst       : in  std_logic;   -- active-high

        -- AXI4-Lite slave
        s_axi_awaddr  : in  std_logic_vector(ADDR_W - 1 downto 0);
        s_axi_awvalid : in  std_logic;
        s_axi_awready : out std_logic;
        s_axi_wdata   : in  std_logic_vector(31 downto 0);
        s_axi_wstrb   : in  std_logic_vector(3 downto 0);
        s_axi_wvalid  : in  std_logic;
        s_axi_wready  : out std_logic;
        s_axi_bresp   : out std_logic_vector(1 downto 0);
        s_axi_bvalid  : out std_logic;
        s_axi_bready  : in  std_logic;
        s_axi_araddr  : in  std_logic_vector(ADDR_W - 1 downto 0);
        s_axi_arvalid : in  std_logic;
        s_axi_arready : out std_logic;
        s_axi_rdata   : out std_logic_vector(31 downto 0);
        s_axi_rresp   : out std_logic_vector(1 downto 0);
        s_axi_rvalid  : out std_logic;
        s_axi_rready  : in  std_logic;

        -- Register-bus seam (drives fcapz_ela / fcapz_eio jtag_* ports)
        reg_wr_en     : out std_logic;
        reg_rd_en     : out std_logic;
        reg_addr      : out std_logic_vector(15 downto 0);
        reg_wdata     : out std_logic_vector(31 downto 0);
        reg_rdata     : in  std_logic_vector(31 downto 0)
    );
end entity fcapz_axil_regbus;

architecture rtl of fcapz_axil_regbus is

    constant RESP_OKAY : std_logic_vector(1 downto 0) := "00";

    type state_t is (S_IDLE, S_WR, S_WRESP, S_RD, S_RWAIT, S_RCAP, S_RRESP);
    signal state : state_t := S_IDLE;

    signal aw_seen, w_seen, ar_seen : std_logic := '0';
    signal awaddr_l, araddr_l : std_logic_vector(15 downto 0) := (others => '0');
    signal wdata_l : std_logic_vector(31 downto 0) := (others => '0');

    -- Registered outputs (mirrored to ports at the bottom).
    signal awready_r, wready_r, bvalid_r, arready_r, rvalid_r : std_logic := '0';
    signal bresp_r, rresp_r : std_logic_vector(1 downto 0) := RESP_OKAY;
    signal rdata_r : std_logic_vector(31 downto 0) := (others => '0');
    signal reg_wr_en_r, reg_rd_en_r : std_logic := '0';
    signal reg_addr_r : std_logic_vector(15 downto 0) := (others => '0');
    signal reg_wdata_r : std_logic_vector(31 downto 0) := (others => '0');

begin

    process(axi_clk, axi_rst)
    begin
        if axi_rst = '1' then
            state       <= S_IDLE;
            awready_r   <= '1';
            wready_r    <= '1';
            arready_r   <= '1';
            bvalid_r    <= '0';
            bresp_r     <= RESP_OKAY;
            rvalid_r    <= '0';
            rresp_r     <= RESP_OKAY;
            rdata_r     <= (others => '0');
            reg_wr_en_r <= '0';
            reg_rd_en_r <= '0';
            reg_addr_r  <= (others => '0');
            reg_wdata_r <= (others => '0');
            aw_seen     <= '0';
            w_seen      <= '0';
            ar_seen     <= '0';
            awaddr_l    <= (others => '0');
            araddr_l    <= (others => '0');
            wdata_l     <= (others => '0');
        elsif rising_edge(axi_clk) then
            reg_wr_en_r <= '0';
            reg_rd_en_r <= '0';
            case state is
                when S_IDLE =>
                    -- Accept each channel independently; latch as it handshakes.
                    if awready_r = '1' and s_axi_awvalid = '1' then
                        awaddr_l  <= s_axi_awaddr(15 downto 0);
                        awready_r <= '0';
                        aw_seen   <= '1';
                    end if;
                    if wready_r = '1' and s_axi_wvalid = '1' then
                        wdata_l  <= s_axi_wdata;
                        wready_r <= '0';
                        w_seen   <= '1';
                    end if;
                    if arready_r = '1' and s_axi_arvalid = '1' then
                        araddr_l  <= s_axi_araddr(15 downto 0);
                        arready_r <= '0';
                        ar_seen   <= '1';
                    end if;
                    -- Dispatch from registered flags; writes take priority.
                    if aw_seen = '1' and w_seen = '1' then
                        reg_addr_r  <= awaddr_l;
                        reg_wdata_r <= wdata_l;
                        reg_wr_en_r <= '1';
                        arready_r   <= '0';   -- no new reads mid-write
                        state       <= S_WR;
                    elsif ar_seen = '1' then
                        reg_addr_r  <= araddr_l;
                        reg_rd_en_r <= '1';
                        awready_r   <= '0';   -- no new writes mid-read
                        wready_r    <= '0';
                        state       <= S_RD;
                    end if;

                when S_WR =>
                    bvalid_r <= '1';
                    bresp_r  <= RESP_OKAY;
                    state    <= S_WRESP;

                when S_WRESP =>
                    if s_axi_bready = '1' then
                        bvalid_r  <= '0';
                        aw_seen   <= '0';
                        w_seen    <= '0';
                        awready_r <= '1';
                        wready_r  <= '1';
                        arready_r <= not ar_seen;
                        state     <= S_IDLE;
                    end if;

                when S_RD =>
                    -- Wait for the later valid instant so both control regs and the
                    -- data window (reg_rdata at N+2) are captured correctly.
                    state <= S_RWAIT;

                when S_RWAIT =>
                    state <= S_RCAP;

                when S_RCAP =>
                    rdata_r  <= reg_rdata;   -- valid two cycles after reg_rd_en
                    rresp_r  <= RESP_OKAY;
                    rvalid_r <= '1';
                    state    <= S_RRESP;

                when S_RRESP =>
                    if s_axi_rready = '1' then
                        rvalid_r  <= '0';
                        ar_seen   <= '0';
                        awready_r <= not aw_seen;
                        wready_r  <= not w_seen;
                        arready_r <= '1';
                        state     <= S_IDLE;
                    end if;

                when others =>
                    state <= S_IDLE;
            end case;
        end if;
    end process;

    s_axi_awready <= awready_r;
    s_axi_wready  <= wready_r;
    s_axi_bresp   <= bresp_r;
    s_axi_bvalid  <= bvalid_r;
    s_axi_arready <= arready_r;
    s_axi_rdata   <= rdata_r;
    s_axi_rresp   <= rresp_r;
    s_axi_rvalid  <= rvalid_r;
    reg_wr_en     <= reg_wr_en_r;
    reg_rd_en     <= reg_rd_en_r;
    reg_addr      <= reg_addr_r;
    reg_wdata     <= reg_wdata_r;

end architecture rtl;
