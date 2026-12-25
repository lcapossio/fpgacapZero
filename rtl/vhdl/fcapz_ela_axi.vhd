-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
--
-- Separate AXI4-Lite control and read-only AXI4 sample ports for one ELA.
-- See rtl/fcapz_ela_axi.v for the interface and reset contract.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_pkg.all;
use work.fcapz_util_pkg.all;

entity fcapz_ela_axi is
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
        AXI_ADDR_W       : positive := 16;   -- control port address bits (at least 8)
        -- Enable the advisory ownership registers on the control port, at 0xFFF4
        -- to 0xFFFC: needs AXI_ADDR_W of at least 16.
        LOCK_EN          : natural  := 0;
        AXI_ID_W         : positive := 4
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
        s_axi_arvalid : in  std_logic;
        s_axi_arready : out std_logic;
        s_axi_rdata   : out std_logic_vector(31 downto 0);
        s_axi_rresp   : out std_logic_vector(1 downto 0);
        s_axi_rvalid  : out std_logic;
        s_axi_rready  : in  std_logic;

        -- Read-only AXI4 sample interface
        s_sample_axi_araddr  : in  std_logic_vector(15 downto 0);
        s_sample_axi_arid    : in  std_logic_vector(AXI_ID_W - 1 downto 0);
        s_sample_axi_arlen   : in  std_logic_vector(7 downto 0);
        s_sample_axi_arsize  : in  std_logic_vector(2 downto 0);
        s_sample_axi_arburst : in  std_logic_vector(1 downto 0);
        s_sample_axi_arvalid : in  std_logic;
        s_sample_axi_arready : out std_logic;
        s_sample_axi_rdata   : out std_logic_vector(31 downto 0);
        s_sample_axi_rid     : out std_logic_vector(AXI_ID_W - 1 downto 0);
        s_sample_axi_rresp   : out std_logic_vector(1 downto 0);
        s_sample_axi_rlast   : out std_logic;
        s_sample_axi_rvalid  : out std_logic;
        s_sample_axi_rready  : in  std_logic;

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
end entity fcapz_ela_axi;

architecture rtl of fcapz_ela_axi is

    signal arst_common : std_logic;
    signal bus_rst     : std_logic;
    signal capture_req : std_logic;
    signal seam_rst    : std_logic;
    signal seam_rst_ff : std_logic_vector(1 downto 0) := "11";
    attribute ASYNC_REG : string;
    attribute ASYNC_REG of seam_rst_ff : signal is "TRUE";
    signal samp_req    : std_logic := '1';
    signal samp_rst    : std_logic;

    signal reg_wr_en : std_logic;
    signal reg_rd_en : std_logic;
    signal reg_addr  : std_logic_vector(15 downto 0);
    signal reg_wdata : std_logic_vector(31 downto 0);
    signal reg_rdata : std_logic_vector(31 downto 0);
    signal ctrl_awready, ctrl_wready, ctrl_arready : std_logic;

    -- Core-side seam, downstream of the optional ownership lock.
    signal core_wr_en : std_logic;
    signal core_rd_en : std_logic;
    signal core_addr  : std_logic_vector(15 downto 0);
    signal core_wdata : std_logic_vector(31 downto 0);
    signal core_rdata : std_logic_vector(31 downto 0);
    signal lock_owner_open : std_logic_vector(31 downto 0);

    -- Tie off the core's direct-JTAG burst interface.
    signal tie_burst_addr : std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0) := (others => '0');

    type data_state_t is (DATA_IDLE, DATA_ISSUE, DATA_WAIT, DATA_SETTLE, DATA_RESP);
    signal data_state : data_state_t;
    signal data_aborted : std_logic;
    signal data_failed : boolean;
    signal data_addr : unsigned(15 downto 0);
    signal beats_left : unsigned(7 downto 0);
    signal data_rd_en : std_logic;
    signal data_rdata : std_logic_vector(31 downto 0);
    signal last_page_byte : unsigned(12 downto 0);
    signal valid_request : boolean;
    constant RESP_OKAY   : std_logic_vector(1 downto 0) := "00";
    constant RESP_SLVERR : std_logic_vector(1 downto 0) := "10";

    -- A port too narrow for a register would leave the core advertising what
    -- no address can reach.  See fcapz_require for the one-value range.
    constant AXI_ADDR_W_must_be_at_least_8 : natural range 1 to 1 :=
        fcapz_require(AXI_ADDR_W >= 8, "fcapz_ela_axi: AXI_ADDR_W must be at least 8");
    constant LOCK_EN_needs_AXI_ADDR_W_of_at_least_16 : natural range 1 to 1 :=
        fcapz_require(LOCK_EN = 0 or AXI_ADDR_W >= 16,
                      "fcapz_ela_axi: LOCK_EN needs AXI_ADDR_W of at least 16");

begin

    -- Reset the capture CDC together. Only AXI reset may discard transactions
    -- already accepted by the AXI interfaces.
    --
    -- sample_rst is asynchronous to axi_clk, and seam_rst gates live AXI
    -- handshakes, so only axi_rst may assert seam_rst between clock edges.
    -- capture_req takes sample_rst at once and holds it for four axi_clk
    -- edges, so that a short pulse is not missed. seam_rst follows two edges
    -- later and fails every sample read in progress. Only then does samp_req
    -- reset the sample side, whose first clocks in reset can overwrite the
    -- capture RAM: resetting it sooner lets a read return those samples as good.
    -- samp_req releases one edge before seam_rst, so the two resets overlap.
    -- It holds itself while capture_req is high: if sample_rst comes back during
    -- the release, seam_rst drops for one edge, and the sample side must not
    -- leave reset with it.
    arst_common <= axi_rst or sample_rst;

    u_rst_bus : entity work.reset_sync
        port map (clk => axi_clk, arst => axi_rst, srst => bus_rst);

    u_rst_req : entity work.reset_sync
        generic map (STAGES => 4)
        port map (clk => axi_clk, arst => arst_common, srst => capture_req);

    u_rst_samp : entity work.reset_sync
        port map (clk => sample_clk, arst => samp_req, srst => samp_rst);

    p_seam_rst : process(axi_clk, axi_rst)
    begin
        if axi_rst = '1' then
            seam_rst_ff <= "11";
            samp_req <= '1';
        elsif rising_edge(axi_clk) then
            seam_rst_ff <= seam_rst_ff(0) & capture_req;
            samp_req <= capture_req and (seam_rst or samp_req);
        end if;
    end process;
    seam_rst <= seam_rst_ff(1);

    -- Backpressure new requests during capture reset and drain accepted ones.
    s_axi_awready <= ctrl_awready and not seam_rst;
    s_axi_wready  <= ctrl_wready and not seam_rst;
    s_axi_arready <= ctrl_arready and not seam_rst;

    u_regbus : entity work.fcapz_axil_regbus
        generic map (ADDR_W => AXI_ADDR_W, REQUIRE_FULL_STRB => 1, REQUIRE_ALIGNED => 1, REJECT_DATA_READS => 1, REG_RESET_EN => 1)
        port map (
            axi_clk => axi_clk, axi_rst => bus_rst, reg_rst => seam_rst,
            s_axi_awaddr => s_axi_awaddr, s_axi_awvalid => s_axi_awvalid and not seam_rst,
            s_axi_awready => ctrl_awready,
            s_axi_wdata => s_axi_wdata, s_axi_wstrb => s_axi_wstrb,
            s_axi_wvalid => s_axi_wvalid and not seam_rst, s_axi_wready => ctrl_wready,
            s_axi_bresp => s_axi_bresp, s_axi_bvalid => s_axi_bvalid, s_axi_bready => s_axi_bready,
            s_axi_araddr => s_axi_araddr, s_axi_arlen => x"00",
            s_axi_arvalid => s_axi_arvalid and not seam_rst, s_axi_arready => ctrl_arready,
            s_axi_rdata => s_axi_rdata, s_axi_rresp => s_axi_rresp, s_axi_rlast => open, s_axi_rvalid => s_axi_rvalid, s_axi_rready => s_axi_rready,
            reg_wr_en => reg_wr_en, reg_rd_en => reg_rd_en, reg_addr => reg_addr,
            reg_wdata => reg_wdata, reg_rdata => reg_rdata
        );

    -- Advisory ownership lock (transparent when LOCK_EN=0). Upstream of the
    -- core so lock writes are consumed before the core sees them.
    u_lock : entity work.fcapz_seam_lock
        generic map (LOCK_EN => LOCK_EN)
        port map (
            clk => axi_clk, rst => seam_rst,
            u_wr_en => reg_wr_en, u_rd_en => reg_rd_en, u_addr => reg_addr,
            u_wdata => reg_wdata, u_rdata => reg_rdata,
            d_wr_en => core_wr_en, d_rd_en => core_rd_en, d_addr => core_addr,
            d_wdata => core_wdata, d_rdata => core_rdata,
            lock_owner => lock_owner_open
        );

    last_page_byte <= ('0' & unsigned(s_sample_axi_araddr(11 downto 0))) +
                      resize(unsigned(s_sample_axi_arlen) & "00", last_page_byte'length);
    valid_request <= USER1_DATA_EN /= 0 and
                     unsigned(s_sample_axi_araddr) >= 16#0100# and
                     s_sample_axi_araddr(1 downto 0) = "00" and
                     s_sample_axi_arsize = "010" and
                     s_sample_axi_arburst = "01" and last_page_byte(12) = '0';
    data_failed <= seam_rst = '1' or data_aborted = '1';
    s_sample_axi_arready <= '1' when bus_rst = '0' and seam_rst = '0' and
                                    data_state = DATA_IDLE else '0';
    s_sample_axi_rvalid <= '1' when data_state = DATA_RESP else '0';
    s_sample_axi_rlast <= '1' when data_state = DATA_RESP and beats_left = 0 else '0';
    s_sample_axi_rdata <= data_rdata when s_sample_axi_rvalid = '1' and
                                        s_sample_axi_rresp = RESP_OKAY else (others => '0');
    data_rd_en <= '1' when data_state = DATA_ISSUE and not data_failed else '0';

    p_sample_read : process(axi_clk, bus_rst)
    begin
        if bus_rst = '1' then
            data_state <= DATA_IDLE;
            data_aborted <= '0';
            data_addr <= (others => '0');
            beats_left <= (others => '0');
            s_sample_axi_rid <= (others => '0');
            s_sample_axi_rresp <= RESP_OKAY;
        elsif rising_edge(axi_clk) then
            if seam_rst = '1' and data_state /= DATA_IDLE then
                data_aborted <= '1';
            end if;

            -- A presented beat stays valid through a capture seam reset.
            if data_failed and data_state /= DATA_IDLE and data_state /= DATA_RESP then
                s_sample_axi_rresp <= RESP_SLVERR;
                data_state <= DATA_RESP;
            else
                case data_state is
                    when DATA_IDLE =>
                        if s_sample_axi_arvalid = '1' and s_sample_axi_arready = '1' then
                            data_aborted <= '0';
                            data_addr <= unsigned(s_sample_axi_araddr);
                            beats_left <= unsigned(s_sample_axi_arlen);
                            s_sample_axi_rid <= s_sample_axi_arid;
                            if valid_request then
                                s_sample_axi_rresp <= RESP_OKAY;
                                data_state <= DATA_ISSUE;
                            else
                                s_sample_axi_rresp <= RESP_SLVERR;
                                data_state <= DATA_RESP;
                            end if;
                        end if;
                    when DATA_ISSUE => data_state <= DATA_WAIT;
                    when DATA_WAIT => data_state <= DATA_SETTLE;
                    when DATA_SETTLE => data_state <= DATA_RESP;
                    when DATA_RESP =>
                        if s_sample_axi_rready = '1' then
                            if beats_left = 0 then
                                data_state <= DATA_IDLE;
                            else
                                beats_left <= beats_left - 1;
                                if data_failed then
                                    s_sample_axi_rresp <= RESP_SLVERR;
                                elsif s_sample_axi_rresp = RESP_OKAY then
                                    data_addr <= data_addr + 4;
                                    data_state <= DATA_ISSUE;
                                end if;
                            end if;
                        end if;
                end case;
            end if;
        end if;
    end process;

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
            USER1_DATA_EN => USER1_DATA_EN,
            SEAM_RD_PIPE => 1, SPLIT_DATA_PORT => 1
        )
        port map (
            sample_clk => sample_clk, sample_rst => samp_rst,
            probe_in => probe_in,
            trigger_in => trigger_in, trigger_out => trigger_out, armed_out => armed_out,
            done_out => irq_out,
            jtag_clk => axi_clk, jtag_rst => seam_rst,
            jtag_wr_en => core_wr_en, jtag_rd_en => core_rd_en,
            jtag_addr => core_addr, jtag_wdata => core_wdata, jtag_rdata => core_rdata,
            data_rd_en => data_rd_en, data_addr => std_logic_vector(data_addr),
            data_rdata => data_rdata,
            burst_rd_addr => tie_burst_addr, burst_rd_active => '0',
            burst_rd_data => open, burst_rd_ts_data => open,
            burst_start => open, burst_timestamp => open, burst_start_ptr => open
        );

end architecture rtl;
