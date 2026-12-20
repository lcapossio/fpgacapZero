-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

-- VHDL mirror of fcapz_ela_tiny_polarfire.v: see that file for the description.

library ieee;
use ieee.std_logic_1164.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_ela_tiny_polarfire is
    generic (
        SAMPLE_W    : positive := 8;
        DEPTH       : positive := 1024;
        STARTUP_ARM : natural  := 0;
        BURST_W     : positive := 256;
        BURST_EN    : natural  := 1;
        SINGLE_CHAIN_BURST : natural := 1;
        IR_USER1    : std_logic_vector(7 downto 0) := x"20";
        IR_USER2    : std_logic_vector(7 downto 0) := x"21"
    );
    port (
        sample_clk : in  std_logic;
        sample_rst : in  std_logic;
        probe_in   : in  std_logic_vector(SAMPLE_W - 1 downto 0);
        armed_out  : out std_logic;
        tck_pad_i   : in  std_logic;
        tms_pad_i   : in  std_logic;
        tdi_pad_i   : in  std_logic;
        trstb_pad_i : in  std_logic;
        tdo_pad_o   : out std_logic
    );
end entity fcapz_ela_tiny_polarfire;

architecture rtl of fcapz_ela_tiny_polarfire is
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

    -- These sit in generate branches that may be off. Libero leaves the files of
    -- unused entities out of synthesis, and Synplify rejects a direct entity
    -- instantiation of an entity it has not read, even in an off branch. Keep
    -- the declarations in step with the entities.
    component jtag_pipe_iface is
        generic (
            SAMPLE_W       : positive := 8;
            TIMESTAMP_W    : natural := 0;
            DEPTH          : positive := 1024;
            BURST_W        : integer range 50 to integer'high := 256;
            SEG_DEPTH      : positive := 1024;
            BURST_PTR_ADDR : natural := 16#002C#;
            HEADER_EN      : natural := 0
        );
        port (
            arst            : in  std_logic;
            tck             : in  std_logic;
            tdi             : in  std_logic;
            tdo             : out std_logic;
            tdo_next        : out std_logic;
            capture         : in  std_logic;
            shift_en        : in  std_logic;
            update          : in  std_logic;
            sel             : in  std_logic;
            reg_clk         : out std_logic;
            reg_rst         : out std_logic;
            reg_wr_en       : out std_logic;
            reg_rd_en       : out std_logic;
            reg_addr        : out std_logic_vector(15 downto 0);
            reg_wdata       : out std_logic_vector(31 downto 0);
            reg_rdata       : in  std_logic_vector(31 downto 0);
            mem_addr        : out std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0);
            mem_active      : out std_logic;
            sample_data     : in  std_logic_vector(SAMPLE_W - 1 downto 0);
            timestamp_data  : in  std_logic_vector(fcapz_nonzero_width(TIMESTAMP_W) - 1 downto 0);
            burst_start     : in  std_logic;
            burst_timestamp : in  std_logic;
            burst_ptr_in    : in  std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0);
            burst_header    : in  std_logic_vector(BURST_W - 1 downto 0) := (others => '0')
        );
    end component;

    component jtag_reg_iface is
        port (
            arst      : in  std_logic;
            tck       : in  std_logic;
            tdi       : in  std_logic;
            tdo       : out std_logic;
            tdo_next  : out std_logic;
            capture   : in  std_logic;
            shift_en  : in  std_logic;
            update    : in  std_logic;
            sel       : in  std_logic;
            reg_clk   : out std_logic;
            reg_rst   : out std_logic;
            reg_wr_en : out std_logic;
            reg_rd_en : out std_logic;
            reg_addr  : out std_logic_vector(15 downto 0);
            reg_wdata : out std_logic_vector(31 downto 0);
            reg_rdata : in  std_logic_vector(31 downto 0)
        );
    end component;

    component jtag_burst_read is
        generic (
            SAMPLE_W    : positive := 8;
            TIMESTAMP_W : natural := 0;
            DEPTH       : positive := 1024;
            BURST_W     : positive := 256;
            SEG_DEPTH   : positive := 1024
        );
        port (
            arst            : in  std_logic;
            tck             : in  std_logic;
            tdi             : in  std_logic;
            tdo             : out std_logic;
            tdo_next        : out std_logic;
            capture         : in  std_logic;
            shift_en        : in  std_logic;
            update          : in  std_logic;
            sel             : in  std_logic;
            mem_addr        : out std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0);
            mem_active      : out std_logic;
            sample_data     : in  std_logic_vector(SAMPLE_W - 1 downto 0);
            timestamp_data  : in  std_logic_vector(fcapz_nonzero_width(TIMESTAMP_W) - 1 downto 0);
            burst_start     : in  std_logic;
            burst_timestamp : in  std_logic;
            burst_ptr_in    : in  std_logic_vector(fcapz_clog2(DEPTH) - 1 downto 0)
        );
    end component;
begin
    u_tap : entity work.jtag_tap_polarfire
        generic map (
            IR_USER1 => IR_USER1,
            IR_USER2 => IR_USER2,
            CH2_EN   => boolean'pos(BURST_EN /= 0 and SINGLE_CHAIN_BURST = 0)
        )
        port map (
            tck_pad_i => tck_pad_i, tms_pad_i => tms_pad_i, tdi_pad_i => tdi_pad_i,
            trstb_pad_i => trstb_pad_i, tdo_pad_o => tdo_pad_o,
            ch1_tck => tap1_tck, ch1_tdi => tap1_tdi, ch1_tdo => tap1_tdo,
            ch1_capture => tap1_capture, ch1_shift => tap1_shift,
            ch1_update => tap1_update, ch1_sel => tap1_sel,
            ch2_tck => tap2_tck, ch2_tdi => tap2_tdi, ch2_tdo => tap2_tdo,
            ch2_capture => tap2_capture, ch2_shift => tap2_shift,
            ch2_update => tap2_update, ch2_sel => tap2_sel
        );

    u_rst_sync_ctrl : entity work.reset_sync
        port map (clk => tap1_tck, arst => sample_rst, srst => jtag_rst_ctrl);

    g_pipe_iface : if SINGLE_CHAIN_BURST /= 0 generate
    begin
        u_pipe : jtag_pipe_iface
            generic map (
                SAMPLE_W => SAMPLE_W, TIMESTAMP_W => 0,
                DEPTH => DEPTH, BURST_W => BURST_W, SEG_DEPTH => DEPTH,
                BURST_PTR_ADDR => 16#002C#
            )
            port map (
                arst => jtag_rst_ctrl,
                tck => tap1_tck, tdi => tap1_tdi, tdo => tap1_tdo,
                capture => tap1_capture, shift_en => tap1_shift,
                update => tap1_update, sel => tap1_sel,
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

    g_reg_iface : if SINGLE_CHAIN_BURST = 0 generate
    begin
        u_reg : jtag_reg_iface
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
    end generate;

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

    g_burst : if BURST_EN /= 0 and SINGLE_CHAIN_BURST = 0 generate
    begin
        u_rst_sync_data : entity work.reset_sync
            port map (clk => tap2_tck, arst => sample_rst, srst => jtag_rst_data);

        u_burst : jtag_burst_read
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
    end generate;

    -- USER2 is unused: tie its TDO off so UJTAG shifts zeros there.
    g_no_user2 : if not (BURST_EN /= 0 and SINGLE_CHAIN_BURST = 0) generate
    begin
        tap2_tdo      <= '0';
        jtag_rst_data <= '0';
    end generate;

    g_no_burst : if BURST_EN = 0 and SINGLE_CHAIN_BURST = 0 generate
    begin
        burst_rd_addr   <= (others => '0');
        burst_rd_active <= '0';
    end generate;
end architecture rtl;
