-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

-- VHDL counterpart of rtl/fcapz_spi_reg_iface.v.
-- SPI mode 0, MSB first, one access per CS assertion. CS asynchronously
-- resets the frame parser and releases MISO. The target has its own reset.
entity fcapz_spi_reg_iface is
    generic (
        CMD_READ  : natural range 0 to 255 := 16#00#;
        CMD_WRITE : natural range 0 to 255 := 16#80#
    );
    port (
        spi_sck     : in  std_logic;
        spi_cs_n    : in  std_logic;
        spi_mosi    : in  std_logic;
        spi_miso    : out std_logic;
        spi_miso_oe : out std_logic;
        -- Same net as spi_sck. Clock the logic behind this interface from spi_sck itself:
        -- using this output can put a second clock buffer in series (issue 108).
        reg_clk     : out std_logic;
        reg_wr_en   : out std_logic;
        reg_rd_en   : out std_logic;
        reg_addr    : out std_logic_vector(15 downto 0);
        reg_wdata   : out std_logic_vector(31 downto 0);
        reg_rdata   : in  std_logic_vector(31 downto 0)
    );
end entity;

architecture rtl of fcapz_spi_reg_iface is
    constant READ_OPCODE  : std_logic_vector(7 downto 0) :=
        std_logic_vector(to_unsigned(CMD_READ, 8));
    constant WRITE_OPCODE : std_logic_vector(7 downto 0) :=
        std_logic_vector(to_unsigned(CMD_WRITE, 8));

    signal bit_index  : unsigned(2 downto 0) := (others => '0');
    signal byte_index : unsigned(3 downto 0) := (others => '0');
    signal rx_shift   : std_logic_vector(6 downto 0) := (others => '0');
    signal tx_shift   : std_logic_vector(31 downto 0) := (others => '0');
    signal read_cmd   : std_logic := '0';
    signal write_cmd  : std_logic := '0';
    -- Initialize the backing registers, since GHDL synthesis drops defaults
    -- on output ports.
    signal spi_miso_r    : std_logic := '0';
    signal spi_miso_oe_r : std_logic := '0';
    signal reg_addr_r    : std_logic_vector(15 downto 0) := (others => '0');
    signal reg_wdata_r   : std_logic_vector(31 downto 0) := (others => '0');

    signal rx_byte    : std_logic_vector(7 downto 0);
    signal replying   : std_logic;
begin
    assert CMD_READ /= CMD_WRITE
        report "CMD_READ and CMD_WRITE must differ" severity failure;

    rx_byte <= rx_shift & spi_mosi;
    replying <= read_cmd when byte_index >= 4 and byte_index < 8 else '0';

    reg_clk <= spi_sck;
    reg_rd_en <= read_cmd and not spi_cs_n when byte_index = 3 and bit_index = 0 else '0';
    reg_wr_en <= write_cmd and not spi_cs_n when byte_index = 7 and bit_index = 0 else '0';
    spi_miso    <= spi_miso_r;
    spi_miso_oe <= spi_miso_oe_r;
    reg_addr    <= reg_addr_r;
    reg_wdata   <= reg_wdata_r;

    process (spi_sck, spi_cs_n)
    begin
        if spi_cs_n = '1' then
            bit_index  <= (others => '0');
            byte_index <= (others => '0');
            rx_shift   <= (others => '0');
            tx_shift   <= (others => '0');
            read_cmd   <= '0';
            write_cmd  <= '0';
            reg_addr_r  <= (others => '0');
            reg_wdata_r <= (others => '0');
        elsif rising_edge(spi_sck) then
            if byte_index < 8 then
                rx_shift <= rx_byte(6 downto 0);
                bit_index <= bit_index + 1;
                if replying = '1' then
                    tx_shift <= tx_shift(30 downto 0) & '0';
                end if;

                if bit_index = 7 then
                    byte_index <= byte_index + 1;
                    case byte_index is
                        when "0000" =>
                            read_cmd <= '1' when rx_byte = READ_OPCODE else '0';
                            write_cmd <= '1' when rx_byte = WRITE_OPCODE else '0';
                        when "0001" =>
                            reg_addr_r(15 downto 8) <= rx_byte;
                        when "0010" =>
                            reg_addr_r(7 downto 0) <= rx_byte;
                        when "0011" =>
                            if read_cmd = '1' then
                                tx_shift <= reg_rdata;
                            end if;
                            if write_cmd = '1' then
                                reg_wdata_r(31 downto 24) <= rx_byte;
                            end if;
                        when "0100" =>
                            if write_cmd = '1' then
                                reg_wdata_r(23 downto 16) <= rx_byte;
                            end if;
                        when "0101" =>
                            if write_cmd = '1' then
                                reg_wdata_r(15 downto 8) <= rx_byte;
                            end if;
                        when "0110" =>
                            if write_cmd = '1' then
                                reg_wdata_r(7 downto 0) <= rx_byte;
                            end if;
                        when others =>
                            null;
                    end case;
                end if;
            end if;
        end if;
    end process;

    process (spi_sck, spi_cs_n)
    begin
        if spi_cs_n = '1' then
            spi_miso_r    <= '0';
            spi_miso_oe_r <= '0';
        elsif falling_edge(spi_sck) then
            spi_miso_r    <= tx_shift(31);
            spi_miso_oe_r <= replying;
        end if;
    end process;
end architecture;
