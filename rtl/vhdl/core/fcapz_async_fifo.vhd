-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

library work;
use work.fcapz_util_pkg.all;

entity fcapz_async_fifo is
    generic (
        DATA_W               : positive := 32;
        DEPTH                : positive := 16;
        USE_BEHAV_ASYNC_FIFO : natural := 1;
        ASYNC_FIFO_IMPL      : integer := -1;
        XPM_FIFO_MEMORY_TYPE : string := "auto"
    );
    port (
        wr_clk      : in  std_logic;
        wr_rst      : in  std_logic;
        wr_en       : in  std_logic;
        wr_data     : in  std_logic_vector(DATA_W - 1 downto 0);
        wr_full     : out std_logic;
        wr_rst_busy : out std_logic;

        rd_clk      : in  std_logic;
        rd_rst      : in  std_logic;
        rd_en       : in  std_logic;
        rd_data     : out std_logic_vector(DATA_W - 1 downto 0);
        rd_empty    : out std_logic;
        rd_rst_busy : out std_logic;

        rd_count : out std_logic_vector(fcapz_clog2(DEPTH) downto 0);
        wr_count : out std_logic_vector(fcapz_clog2(DEPTH) downto 0)
    );
end entity fcapz_async_fifo;

architecture rtl of fcapz_async_fifo is
    function is_power_of_two(n : positive) return boolean is
        variable value : positive := n;
    begin
        while value > 1 loop
            if value mod 2 /= 0 then
                return false;
            end if;
            value := value / 2;
        end loop;
        return true;
    end function;

    function effective_fifo_impl(use_behavioral : natural; impl : integer) return natural is
    begin
        if impl >= 0 then
            return natural(impl);
        elsif use_behavioral /= 0 then
            return 0;
        end if;
        return 1;
    end function;

    constant AW        : positive := fcapz_clog2(DEPTH);
    constant FIFO_IMPL : natural := effective_fifo_impl(USE_BEHAV_ASYNC_FIFO, ASYNC_FIFO_IMPL);

    component xpm_fifo_async is
        generic (
            CDC_SYNC_STAGES     : integer := 2;
            FIFO_MEMORY_TYPE    : string := "auto";
            FIFO_READ_LATENCY   : integer := 0;
            FIFO_WRITE_DEPTH    : integer := 16;
            READ_DATA_WIDTH     : integer := 32;
            READ_MODE           : string := "fwft";
            WRITE_DATA_WIDTH    : integer := 32;
            FULL_RESET_VALUE    : integer := 0;
            RD_DATA_COUNT_WIDTH : integer := 5;
            WR_DATA_COUNT_WIDTH : integer := 5;
            USE_ADV_FEATURES    : string := "0404"
        );
        port (
            wr_clk        : in  std_logic;
            rst           : in  std_logic;
            wr_en         : in  std_logic;
            din           : in  std_logic_vector(DATA_W - 1 downto 0);
            full          : out std_logic;
            rd_clk        : in  std_logic;
            rd_en         : in  std_logic;
            dout          : out std_logic_vector(DATA_W - 1 downto 0);
            empty         : out std_logic;
            rd_data_count : out std_logic_vector(AW downto 0);
            wr_data_count : out std_logic_vector(AW downto 0);
            wr_rst_busy   : out std_logic;
            rd_rst_busy   : out std_logic;
            almost_full   : out std_logic;
            almost_empty  : out std_logic;
            data_valid    : out std_logic;
            overflow      : out std_logic;
            underflow     : out std_logic;
            prog_full     : out std_logic;
            prog_empty    : out std_logic;
            sleep         : in  std_logic;
            injectsbiterr : in  std_logic;
            injectdbiterr : in  std_logic;
            sbiterr       : out std_logic;
            dbiterr       : out std_logic
        );
    end component;
begin
    assert is_power_of_two(DEPTH)
        report "fcapz_async_fifo: DEPTH must be a power of two"
        severity failure;

    g_xpm : if FIFO_IMPL = 1 generate
        signal unused_almost_full  : std_logic;
        signal unused_almost_empty : std_logic;
        signal unused_data_valid   : std_logic;
        signal unused_overflow     : std_logic;
        signal unused_underflow    : std_logic;
        signal unused_prog_full    : std_logic;
        signal unused_prog_empty   : std_logic;
        signal unused_sbiterr      : std_logic;
        signal unused_dbiterr      : std_logic;
        -- XPM's single rst, synchronous to wr_clk; see fcapz_async_fifo.v.
        signal xpm_arst        : std_logic;
        signal xpm_req_cap     : std_logic := '1';
        signal xpm_req_sync    : std_logic_vector(1 downto 0) := "11";
        signal xpm_req         : std_logic;
        signal xpm_rst         : std_logic := '1';
        signal xpm_rst_d       : std_logic := '0';
        signal xpm_rst_start   : std_logic;
        signal xpm_rst_pend    : std_logic := '1';
        signal rd_rst_pend_sync : std_logic_vector(1 downto 0) := "11";
        signal xpm_wr_rst_busy : std_logic;
        signal xpm_rd_rst_busy : std_logic;
        signal xpm_full        : std_logic;
        signal xpm_empty       : std_logic;
        signal wr_busy_i       : std_logic;
        signal rd_busy_i       : std_logic;
        attribute ASYNC_REG : string;
        attribute ASYNC_REG of xpm_req_sync : signal is "TRUE";
        attribute ASYNC_REG of rd_rst_pend_sync : signal is "TRUE";
    begin
        assert DEPTH >= 16
            report "fcapz_async_fifo: XPM FIFO depth must be >= 16"
            severity failure;

        xpm_arst <= wr_rst or rd_rst;
        xpm_req <= xpm_req_sync(1);
        xpm_rst_start <= xpm_req and not xpm_rst and not xpm_rst_d and
                         not xpm_wr_rst_busy;

        p_xpm_req_cap : process(wr_clk, xpm_arst)
        begin
            if xpm_arst = '1' then
                xpm_req_cap <= '1';
                xpm_rst_pend <= '1';
            elsif rising_edge(wr_clk) then
                if xpm_rst = '1' then
                    xpm_req_cap <= '0';
                end if;
                xpm_rst_pend <= xpm_req_cap or xpm_req or xpm_rst or
                                xpm_wr_rst_busy;
            end if;
        end process;

        p_xpm_rst : process(wr_clk)
        begin
            if rising_edge(wr_clk) then
                xpm_req_sync <= xpm_req_sync(0) & xpm_req_cap;
                xpm_rst_d <= xpm_rst;
                if xpm_rst_start = '1' then
                    xpm_rst <= '1';
                elsif xpm_rst_d = '1' then
                    xpm_rst <= '0';
                end if;
            end if;
        end process;

        p_rd_rst_pend : process(rd_clk, rd_rst)
        begin
            if rd_rst = '1' then
                rd_rst_pend_sync <= "11";
            elsif rising_edge(rd_clk) then
                rd_rst_pend_sync <= rd_rst_pend_sync(0) & xpm_rst_pend;
            end if;
        end process;

        wr_busy_i   <= xpm_req or xpm_rst or xpm_rst_d or xpm_wr_rst_busy;
        rd_busy_i   <= rd_rst_pend_sync(1) or xpm_rd_rst_busy;
        wr_rst_busy <= wr_busy_i;
        rd_rst_busy <= rd_busy_i;
        wr_full     <= xpm_full or wr_busy_i;
        rd_empty    <= xpm_empty or rd_busy_i;

        u_xpm_fifo : xpm_fifo_async
            generic map (
                CDC_SYNC_STAGES     => 2,
                FIFO_MEMORY_TYPE    => XPM_FIFO_MEMORY_TYPE,
                FIFO_READ_LATENCY   => 0,
                FIFO_WRITE_DEPTH    => DEPTH,
                READ_DATA_WIDTH     => DATA_W,
                READ_MODE           => "fwft",
                WRITE_DATA_WIDTH    => DATA_W,
                FULL_RESET_VALUE    => 0,
                RD_DATA_COUNT_WIDTH => AW + 1,
                WR_DATA_COUNT_WIDTH => AW + 1,
                USE_ADV_FEATURES    => "0404"
            )
            port map (
                wr_clk        => wr_clk,
                rst           => xpm_rst,
                wr_en         => wr_en and not wr_busy_i,
                din           => wr_data,
                full          => xpm_full,
                rd_clk        => rd_clk,
                rd_en         => rd_en and not rd_busy_i,
                dout          => rd_data,
                empty         => xpm_empty,
                rd_data_count => rd_count,
                wr_data_count => wr_count,
                wr_rst_busy   => xpm_wr_rst_busy,
                rd_rst_busy   => xpm_rd_rst_busy,
                almost_full   => unused_almost_full,
                almost_empty  => unused_almost_empty,
                data_valid    => unused_data_valid,
                overflow      => unused_overflow,
                underflow     => unused_underflow,
                prog_full     => unused_prog_full,
                prog_empty    => unused_prog_empty,
                sleep         => '0',
                injectsbiterr => '0',
                injectdbiterr => '0',
                sbiterr       => unused_sbiterr,
                dbiterr       => unused_dbiterr
            );
    end generate;

    -- Portable version: see the gen_behavioral comment in fcapz_async_fifo.v
    -- for how it reads the RAM and how a reset drains it.
    g_behavioral : if FIFO_IMPL /= 1 generate
        type mem_t is array (0 to DEPTH - 1) of std_logic_vector(DATA_W - 1 downto 0);

        function bin2gray(b : unsigned(AW downto 0)) return unsigned is
        begin
            return b xor shift_right(b, 1);
        end function;

        function gray2bin(g : unsigned(AW downto 0)) return unsigned is
            variable result : unsigned(AW downto 0);
        begin
            result(AW) := g(AW);
            for k in AW - 1 downto 0 loop
                result(k) := result(k + 1) xor g(k);
            end loop;
            return result;
        end function;

        signal mem : mem_t;

        -- Write side (wr_clk).  All zero is an empty FIFO with nothing in
        -- flight, so no register needs a reset.  The snap flags start at
        -- '1', as do their hold bits: their async-set value (see the
        -- Verilog initial block).
        signal wptr_bin  : unsigned(AW downto 0) := (others => '0');
        signal wptr_gray : unsigned(AW downto 0) := (others => '0');
        signal wr_snap   : std_logic := '1';
        signal wr_hold   : std_logic_vector(1 downto 0) := "11";
        signal flush_req : std_logic := '0';

        -- Read side (rd_clk)
        signal fetch_bin  : unsigned(AW downto 0) := (others => '0');
        signal rptr_gray  : unsigned(AW downto 0) := (others => '0');
        signal head_valid : std_logic := '0';
        signal rd_q       : std_logic_vector(DATA_W - 1 downto 0);
        signal rd_snap    : std_logic := '1';
        signal rd_hold    : std_logic_vector(1 downto 0) := "11";
        signal rd_drain   : std_logic := '0';
        signal drain_to   : unsigned(AW downto 0) := (others => '0');
        signal flush_ack  : std_logic := '0';

        -- Synchronizers
        signal rptr_sync1_w : unsigned(AW downto 0) := (others => '0');
        signal rptr_sync2_w : unsigned(AW downto 0) := (others => '0');
        signal fack_sync1_w : std_logic := '0';
        signal fack_sync2_w : std_logic := '0';
        signal wptr_sync1_r : unsigned(AW downto 0) := (others => '0');
        signal wptr_sync2_r : unsigned(AW downto 0) := (others => '0');
        signal freq_sync1_r : std_logic := '0';
        signal freq_sync2_r : std_logic := '0';

        signal wr_full_ptr   : std_logic;
        signal wr_seen_empty : std_logic;
        signal wr_snap_go    : std_logic;
        signal wr_busy       : std_logic;
        signal wr_push       : std_logic;

        signal rd_busy    : std_logic;
        signal available  : std_logic;
        signal at_target  : std_logic;
        signal rd_pop     : std_logic;
        signal rd_issue   : std_logic;
        signal rd_take    : std_logic;
        signal rd_empty_i : std_logic;

        signal wptr_bin_rd : unsigned(AW downto 0);
        signal rptr_bin_wr : unsigned(AW downto 0);
        signal wr_used     : unsigned(AW downto 0);
        signal wr_full_i   : std_logic;

        attribute ASYNC_REG : string;
        attribute ASYNC_REG of rptr_sync1_w : signal is "TRUE";
        attribute ASYNC_REG of rptr_sync2_w : signal is "TRUE";
        attribute ASYNC_REG of fack_sync1_w : signal is "TRUE";
        attribute ASYNC_REG of fack_sync2_w : signal is "TRUE";
        attribute ASYNC_REG of wptr_sync1_r : signal is "TRUE";
        attribute ASYNC_REG of wptr_sync2_r : signal is "TRUE";
        attribute ASYNC_REG of freq_sync1_r : signal is "TRUE";
        attribute ASYNC_REG of freq_sync2_r : signal is "TRUE";
        -- No reset, so Efinity ignores ASYNC_REG: without syn_srlstyle it
        -- packs each pair into a Titanium SRL8 shift register, and without
        -- syn_preserve its retiming moves the second stage into the logic
        -- after it.
        attribute syn_srlstyle : string;
        attribute syn_srlstyle of rptr_sync1_w : signal is "registers";
        attribute syn_srlstyle of rptr_sync2_w : signal is "registers";
        attribute syn_srlstyle of fack_sync1_w : signal is "registers";
        attribute syn_srlstyle of fack_sync2_w : signal is "registers";
        attribute syn_srlstyle of wptr_sync1_r : signal is "registers";
        attribute syn_srlstyle of wptr_sync2_r : signal is "registers";
        attribute syn_srlstyle of freq_sync1_r : signal is "registers";
        attribute syn_srlstyle of freq_sync2_r : signal is "registers";
        attribute syn_preserve : boolean;
        attribute syn_preserve of rptr_sync1_w : signal is true;
        attribute syn_preserve of rptr_sync2_w : signal is true;
        attribute syn_preserve of fack_sync1_w : signal is true;
        attribute syn_preserve of fack_sync2_w : signal is true;
        attribute syn_preserve of wptr_sync1_r : signal is true;
        attribute syn_preserve of wptr_sync2_r : signal is true;
        attribute syn_preserve of freq_sync1_r : signal is true;
        attribute syn_preserve of freq_sync2_r : signal is true;
    begin
        p_wr_sync : process(wr_clk)
        begin
            if rising_edge(wr_clk) then
                rptr_sync1_w <= rptr_gray;
                rptr_sync2_w <= rptr_sync1_w;
                fack_sync1_w <= flush_ack;
                fack_sync2_w <= fack_sync1_w;
            end if;
        end process;

        p_rd_sync : process(rd_clk)
        begin
            if rising_edge(rd_clk) then
                wptr_sync1_r <= wptr_gray;
                wptr_sync2_r <= wptr_sync1_r;
                freq_sync1_r <= flush_req;
                freq_sync2_r <= freq_sync1_r;
            end if;
        end process;

        -- ---- Write side ------------------------------------------------
        -- Full: DEPTH or more entries between the pointers, so pointers
        -- that power up further apart read full too (see the Verilog).
        rptr_bin_wr <= gray2bin(rptr_sync2_w);
        wr_used     <= wptr_bin - rptr_bin_wr;
        wr_full_ptr <= wr_used(AW);
        wr_seen_empty <= '1' when wptr_gray = rptr_sync2_w else '0';
        -- wr_snap acts no earlier than the third wr_clk edge after wr_rst
        -- (see the Verilog).  An empty FIFO need not wait for the last
        -- flush's ack to fall; a flush still does.
        wr_snap_go <= wr_snap and not wr_hold(1) and not flush_req
                      and (not fack_sync2_w or wr_seen_empty);
        wr_busy    <= wr_snap or (flush_req and not fack_sync2_w);
        wr_push    <= wr_en and not wr_full_ptr and not wr_busy;

        wr_full_i   <= wr_full_ptr or wr_busy;
        wr_full     <= wr_full_i;
        wr_rst_busy <= wr_busy;

        p_wr_snap : process(wr_clk, wr_rst)
        begin
            if wr_rst = '1' then
                wr_hold <= "11";
                wr_snap <= '1';
            elsif rising_edge(wr_clk) then
                wr_hold <= wr_hold(0) & '0';
                if wr_snap_go = '1' then
                    wr_snap <= '0';
                end if;
            end if;
        end process;

        p_wr_flush : process(wr_clk)
        begin
            if rising_edge(wr_clk) then
                if wr_snap_go = '1' and wr_seen_empty = '0' then
                    flush_req <= '1';
                elsif flush_req = '1' and fack_sync2_w = '1' then
                    flush_req <= '0';
                end if;
            end if;
        end process;

        -- The memory is written in a process of its own with no reset, so
        -- that synthesis can map it to RAM.
        p_mem : process(wr_clk)
        begin
            if rising_edge(wr_clk) then
                if wr_push = '1' then
                    mem(to_integer(wptr_bin(AW - 1 downto 0))) <= wr_data;
                end if;
            end if;
        end process;

        p_wr : process(wr_clk)
            variable wptr_next : unsigned(AW downto 0);
        begin
            if rising_edge(wr_clk) then
                if wr_snap = '1' then
                    wptr_bin <= gray2bin(wptr_gray);
                elsif wr_push = '1' then
                    wptr_next := wptr_bin + to_unsigned(1, AW + 1);
                    wptr_bin <= wptr_next;
                    wptr_gray <= bin2gray(wptr_next);
                end if;
            end if;
        end process;

        -- ---- Read side -------------------------------------------------
        rd_busy   <= rd_snap or rd_drain;
        available <= '1' when bin2gray(fetch_bin) /= wptr_sync2_r else '0';
        at_target <= '1' when rptr_gray = drain_to else '0';
        rd_pop    <= '0' when rd_snap = '1'
                     else head_valid and (rd_drain and not at_target) when rd_busy = '1'
                     else head_valid and rd_en;
        rd_issue  <= (not head_valid or rd_pop) and available and not rd_snap;
        rd_take   <= rd_snap or (freq_sync2_r and not flush_ack);

        p_rd_mem : process(rd_clk)
        begin
            if rising_edge(rd_clk) then
                if rd_issue = '1' then
                    rd_q <= mem(to_integer(fetch_bin(AW - 1 downto 0)));
                end if;
            end if;
        end process;

        p_rd : process(rd_clk)
        begin
            if rising_edge(rd_clk) then
                if rd_snap = '1' then
                    fetch_bin  <= gray2bin(rptr_gray);
                    head_valid <= '0';
                else
                    if rd_issue = '1' then
                        fetch_bin <= fetch_bin + to_unsigned(1, AW + 1);
                    end if;
                    if rd_pop = '1' then
                        rptr_gray <= bin2gray(fetch_bin);
                    end if;
                    if head_valid = '0' or rd_pop = '1' then
                        head_valid <= available;
                    end if;
                end if;
            end if;
        end process;

        -- rd_snap stays set for the first three rd_clk edges after rd_rst
        -- (see the Verilog).
        p_rd_snap : process(rd_clk, rd_rst)
        begin
            if rd_rst = '1' then
                rd_hold <= "11";
                rd_snap <= '1';
            elsif rising_edge(rd_clk) then
                rd_hold <= rd_hold(0) & '0';
                if rd_hold(1) = '0' then
                    rd_snap <= '0';
                end if;
            end if;
        end process;

        p_rd_drain : process(rd_clk)
        begin
            if rising_edge(rd_clk) then
                if rd_take = '1' then
                    drain_to <= wptr_sync2_r;
                    rd_drain <= '1';
                elsif at_target = '1' then
                    rd_drain <= '0';
                end if;
                if freq_sync2_r = '1' and flush_ack = '0' then
                    flush_ack <= '1';
                elsif freq_sync2_r = '0' and flush_ack = '1' then
                    flush_ack <= '0';
                end if;
            end if;
        end process;

        rd_empty_i  <= not head_valid or rd_busy;
        rd_data     <= rd_q;
        rd_empty    <= rd_empty_i;
        rd_rst_busy <= rd_busy;

        -- Entries the reader can pop now: the head and those behind it.
        wptr_bin_rd <= gray2bin(wptr_sync2_r);
        rd_count <= (others => '0') when rd_empty_i = '1'
                    else std_logic_vector(wptr_bin_rd - fetch_bin + to_unsigned(1, AW + 1));

        -- Never less than the true count; DEPTH whenever wr_full is set.
        wr_count <= std_logic_vector(to_unsigned(DEPTH, AW + 1)) when wr_full_i = '1'
                    else std_logic_vector(wr_used);
    end generate;
end architecture rtl;
