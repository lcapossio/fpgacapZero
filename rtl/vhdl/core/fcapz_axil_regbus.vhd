-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- AXI4 slave -> fpgacapZero register-bus ("jtag_*" seam) bridge.
-- VHDL parity of rtl/fcapz_axil_regbus.v -- see that file for the full contract.
--
-- Replaces the BSCAN/JTAG front end with an AXI slave; register map is unchanged
-- (AXI byte address maps 1:1 to the core register offset). Writes stay single-beat
-- and pulse reg_wr_en one axi_clk cycle; reads honour AR bursts (P1): a read of
-- ARLEN+1 beats walks consecutive word addresses araddr, araddr+4, ... issuing one
-- reg_rd_en per beat and returning each reg_rdata as an R beat, RLAST on the last.
-- ARLEN=0 is the old single-beat read, so control-register reads and bulk
-- data-window bursts share one FSM. reg_rdata is captured two cycles after
-- reg_rd_en (control regs valid at N+1, the sample data window at N+2; the later
-- instant serves both). The single seam is shared, so read and write are
-- serialized (writes first). The register seam supports full 32-bit writes.
-- REQUIRE_FULL_STRB=1 returns SLVERR for a partial write without updating the
-- register. With REQUIRE_FULL_STRB=0, the full word is written regardless of WSTRB.
-- REQUIRE_ALIGNED=1 returns SLVERR, without accessing a register, for a write or
-- for every beat of a read whose address is not word aligned.
-- REJECT_DATA_READS=1 returns SLVERR, without accessing a register, for a read
-- that starts in the DATA window (0x0100 up to the lock words at 0xFFF4), for a
-- core whose samples are on a separate port. Its control window would read 0,
-- which a host cannot tell from samples.
-- Burst contract (cooperative, unbounded): beats walk araddr+4 with no window /
-- segment / 4 KB guard -- the host's read_block enforces the splits; each beat
-- waits N+2 (not pipelined). See rtl/fcapz_axil_regbus.v and the spec's
-- "Burst contract & limits".

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity fcapz_axil_regbus is
    generic (
        ADDR_W        : positive := 16;  -- core register-offset width (byte address, 1:1)
        -- 1 = capture reg_rdata three cycles after reg_rd_en, for a core built
        -- with SEAM_RD_PIPE = 1 (fcapz_ela), as in rtl/fcapz_axil_regbus.v.
        EXTRA_RD_WAIT : natural  := 0;
        REQUIRE_FULL_STRB : natural := 0;
        REQUIRE_ALIGNED : natural := 0;
        REG_RESET_EN  : natural := 0;
        REJECT_DATA_READS : natural := 0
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
        s_axi_arlen   : in  std_logic_vector(7 downto 0);   -- read burst length - 1
        s_axi_arvalid : in  std_logic;
        s_axi_arready : out std_logic;
        s_axi_rdata   : out std_logic_vector(31 downto 0);
        s_axi_rresp   : out std_logic_vector(1 downto 0);
        s_axi_rlast   : out std_logic;                      -- last read-burst beat
        s_axi_rvalid  : out std_logic;
        s_axi_rready  : in  std_logic;

        -- Register-bus seam (drives fcapz_ela / fcapz_eio jtag_* ports)
        reg_wr_en     : out std_logic;
        reg_rd_en     : out std_logic;
        reg_addr      : out std_logic_vector(15 downto 0);
        reg_wdata     : out std_logic_vector(31 downto 0);
        reg_rdata     : in  std_logic_vector(31 downto 0);
        reg_rst       : in  std_logic := '0'
    );
end entity fcapz_axil_regbus;

architecture rtl of fcapz_axil_regbus is

    constant RESP_OKAY : std_logic_vector(1 downto 0) := "00";
    constant RESP_SLVERR : std_logic_vector(1 downto 0) := "10";

    type state_t is (S_IDLE, S_WR, S_WRESP, S_RD, S_RWAIT, S_RCAP, S_RRESP, S_RWAIT2, S_RESET);
    signal state : state_t := S_RESET;

    signal aw_seen, w_seen, ar_seen : std_logic := '0';
    signal write_aborted, read_aborted : std_logic := '0';
    signal reg_resetting, write_ok, read_ok : boolean;
    signal awaddr_l, araddr_l : std_logic_vector(15 downto 0) := (others => '0');
    signal wdata_l : std_logic_vector(31 downto 0) := (others => '0');
    signal wstrb_ok : std_logic := '0';

    -- Read-burst state.
    signal arlen_l  : std_logic_vector(7 downto 0) := (others => '0'); -- burst len - 1
    signal beat_cnt : unsigned(8 downto 0) := (others => '0');         -- 0 .. arlen_l
    signal rd_addr  : unsigned(15 downto 0) := (others => '0');        -- current beat addr

    -- Registered outputs (mirrored to ports at the bottom).
    signal awready_r, wready_r, bvalid_r, arready_r, rvalid_r : std_logic := '0';
    signal rlast_r : std_logic := '0';
    signal bresp_r, rresp_r : std_logic_vector(1 downto 0) := RESP_OKAY;
    signal rdata_r : std_logic_vector(31 downto 0) := (others => '0');
    signal reg_wr_en_r, reg_rd_en_r : std_logic := '0';
    signal reg_addr_r : std_logic_vector(15 downto 0) := (others => '0');
    signal reg_wdata_r : std_logic_vector(31 downto 0) := (others => '0');

begin
    reg_resetting <= REG_RESET_EN /= 0 and reg_rst = '1';
    write_ok <= (REQUIRE_FULL_STRB = 0 or wstrb_ok = '1') and
                (REQUIRE_ALIGNED = 0 or awaddr_l(1 downto 0) = "00") and
                write_aborted = '0' and not reg_resetting;
    read_ok <= (REQUIRE_ALIGNED = 0 or araddr_l(1 downto 0) = "00") and
               (REJECT_DATA_READS = 0 or unsigned(araddr_l) < 16#0100# or
                unsigned(araddr_l) >= 16#FFF4#) and
               read_aborted = '0' and not reg_resetting;

    process(axi_clk, axi_rst)
    begin
        if axi_rst = '1' then
            state       <= S_RESET;
            awready_r   <= '0';
            wready_r    <= '0';
            arready_r   <= '0';
            bvalid_r    <= '0';
            bresp_r     <= RESP_OKAY;
            rvalid_r    <= '0';
            rlast_r     <= '0';
            rresp_r     <= RESP_OKAY;
            rdata_r     <= (others => '0');
            reg_wr_en_r <= '0';
            reg_rd_en_r <= '0';
            reg_addr_r  <= (others => '0');
            reg_wdata_r <= (others => '0');
            aw_seen     <= '0';
            w_seen      <= '0';
            ar_seen     <= '0';
            write_aborted <= '0';
            read_aborted  <= '0';
            awaddr_l    <= (others => '0');
            araddr_l    <= (others => '0');
            wdata_l     <= (others => '0');
            wstrb_ok    <= '0';
            arlen_l     <= (others => '0');
            beat_cnt    <= (others => '0');
            rd_addr     <= (others => '0');
        elsif rising_edge(axi_clk) then
            reg_wr_en_r <= '0';
            reg_rd_en_r <= '0';
            -- Keep accepted channels and any response already offered.
            if reg_resetting then
                if aw_seen = '1' or w_seen = '1' or
                   (awready_r = '1' and s_axi_awvalid = '1') or
                   (wready_r = '1' and s_axi_wvalid = '1') then
                    write_aborted <= '1';
                end if;
                if ar_seen = '1' or (arready_r = '1' and s_axi_arvalid = '1') then
                    read_aborted <= '1';
                end if;
            end if;
            case state is
                when S_RESET =>
                    -- Advertise empty slots once the local reset has cleared.
                    awready_r <= '1';
                    wready_r  <= '1';
                    arready_r <= '1';
                    state     <= S_IDLE;

                when S_IDLE =>
                    -- Accept each channel independently; latch as it handshakes.
                    if awready_r = '1' and s_axi_awvalid = '1' then
                        awaddr_l  <= std_logic_vector(resize(unsigned(s_axi_awaddr), awaddr_l'length));
                        awready_r <= '0';
                        aw_seen   <= '1';
                    end if;
                    if wready_r = '1' and s_axi_wvalid = '1' then
                        wdata_l  <= s_axi_wdata;
                        wstrb_ok <= '1' when s_axi_wstrb = "1111" else '0';
                        wready_r <= '0';
                        w_seen   <= '1';
                    end if;
                    if arready_r = '1' and s_axi_arvalid = '1' then
                        araddr_l  <= std_logic_vector(resize(unsigned(s_axi_araddr), araddr_l'length));
                        arlen_l   <= s_axi_arlen;
                        arready_r <= '0';
                        ar_seen   <= '1';
                    end if;
                    -- Dispatch from registered flags; writes take priority.
                    if aw_seen = '1' and w_seen = '1' then
                        reg_addr_r  <= awaddr_l;
                        reg_wdata_r <= wdata_l;
                        reg_wr_en_r <= '1' when write_ok else '0';
                        arready_r   <= '0';   -- no new reads mid-write
                        state       <= S_WR;
                    elsif ar_seen = '1' then
                        reg_addr_r  <= araddr_l;
                        reg_rd_en_r <= '1' when read_ok else '0';
                        rd_addr     <= unsigned(araddr_l);
                        beat_cnt    <= (others => '0');
                        awready_r   <= '0';   -- no new writes mid-read
                        wready_r    <= '0';
                        state       <= S_RD;
                    end if;

                when S_WR =>
                    bvalid_r <= '1';
                    bresp_r  <= RESP_OKAY when write_ok else RESP_SLVERR;
                    state    <= S_WRESP;

                when S_WRESP =>
                    if s_axi_bready = '1' then
                        bvalid_r  <= '0';
                        aw_seen   <= '0';
                        w_seen    <= '0';
                        write_aborted <= '0';
                        awready_r <= '1';   -- slot just freed
                        wready_r  <= '1';   -- slot just freed
                        -- Each READY means "my holding slot is free". The read
                        -- slot is NOT freed here: an AR buffered behind this
                        -- write is still unserved, and re-raising ARREADY would
                        -- let a second AR overwrite araddr_l/arlen_l.
                        arready_r <= not ar_seen;
                        state     <= S_IDLE;
                    end if;

                when S_RD =>
                    -- Wait for the later valid instant so both control regs and the
                    -- data window (reg_rdata at N+2) are captured correctly.
                    state <= S_RWAIT;

                when S_RWAIT =>
                    if EXTRA_RD_WAIT /= 0 then
                        state <= S_RWAIT2;
                    else
                        state <= S_RCAP;
                    end if;

                when S_RWAIT2 =>
                    state <= S_RCAP;

                when S_RCAP =>
                    rdata_r  <= reg_rdata when read_ok else (others => '0');
                    rresp_r  <= RESP_OKAY when read_ok else RESP_SLVERR;
                    if beat_cnt = unsigned('0' & arlen_l) then
                        rlast_r <= '1';
                    else
                        rlast_r <= '0';
                    end if;
                    rvalid_r <= '1';
                    state    <= S_RRESP;

                when S_RRESP =>
                    if s_axi_rready = '1' then
                        rvalid_r <= '0';
                        if beat_cnt = unsigned('0' & arlen_l) then
                            -- Last beat accepted -- read transaction complete.
                            rlast_r   <= '0';
                            ar_seen   <= '0';
                            read_aborted <= '0';
                            -- Same rule as S_WRESP: only re-open a slot that is
                            -- actually free, or a second AW would overwrite a
                            -- buffered one and commit the first master's W data
                            -- at the second master's address.
                            awready_r <= not aw_seen;
                            wready_r  <= not w_seen;
                            arready_r <= '1';   -- slot just freed
                            state     <= S_IDLE;
                        else
                            -- Advance to the next beat: re-pulse reg_rd_en at the
                            -- next word address and run the N+2 wait again.
                            beat_cnt    <= beat_cnt + 1;
                            rd_addr     <= rd_addr + 4;
                            reg_addr_r  <= std_logic_vector(rd_addr + 4);
                            reg_rd_en_r <= '1' when read_ok else '0';
                            state       <= S_RD;
                        end if;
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
    s_axi_rlast   <= rlast_r;
    s_axi_rvalid  <= rvalid_r;
    reg_wr_en     <= reg_wr_en_r;
    reg_rd_en     <= reg_rd_en_r;
    reg_addr      <= reg_addr_r;
    reg_wdata     <= reg_wdata_r;

end architecture rtl;
