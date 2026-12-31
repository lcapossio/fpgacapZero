-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

-- VHDL counterpart of rtl/fcapz_udp_tx_frame.v.
--
-- Wraps one UDP payload in Ethernet II, IPv4 and UDP headers.  Takes the
-- reply stream of fcapz_udp_reg_iface (s_*: payload bytes plus s_len, s_sum
-- and the destination, all valid from the first byte to the last) and sends
-- an 8-bit AXI-Stream frame for a MAC: 14 bytes of Ethernet header, 20 of
-- IPv4 (version 4, IHL 5, DF, TTL 64, identification counting frames) and 8
-- of UDP with a valid checksum, then the payload.  The MAC adds the
-- preamble, padding, FCS and inter-frame gap.
--
-- The payload is passed through with its own back-pressure, so the frame has
-- no gaps when the source has none.  The headers are computed in two clocks
-- after s_valid rises; s_sum is the payload's ones' complement sum, folded
-- to 16 bits.
entity fcapz_udp_tx_frame is
    port (
        clk        : in  std_logic;
        rst        : in  std_logic;

        our_mac    : in  std_logic_vector(47 downto 0);
        our_ip     : in  std_logic_vector(31 downto 0);
        our_port   : in  std_logic_vector(15 downto 0);

        s_data     : in  std_logic_vector(7 downto 0);
        s_valid    : in  std_logic;
        s_ready    : out std_logic;
        s_last     : in  std_logic;
        s_len      : in  std_logic_vector(15 downto 0);
        s_sum      : in  std_logic_vector(15 downto 0);
        s_dst_mac  : in  std_logic_vector(47 downto 0);
        s_dst_ip   : in  std_logic_vector(31 downto 0);
        s_dst_port : in  std_logic_vector(15 downto 0);

        m_tdata    : out std_logic_vector(7 downto 0);
        m_tvalid   : out std_logic;
        m_tready   : in  std_logic;
        m_tlast    : out std_logic
    );
end entity;

architecture rtl of fcapz_udp_tx_frame is
    constant F_IDLE : unsigned(1 downto 0) := "00";
    constant F_SUM  : unsigned(1 downto 0) := "01";
    constant F_HDR  : unsigned(1 downto 0) := "10";
    constant F_PAY  : unsigned(1 downto 0) := "11";

    function fold16(x : unsigned(31 downto 0)) return unsigned is
        variable t  : unsigned(16 downto 0);
        variable t2 : unsigned(16 downto 0);
    begin
        t  := ('0' & x(15 downto 0)) + ('0' & x(31 downto 16));
        t2 := ('0' & t(15 downto 0)) + resize(t(16 downto 16), 17);
        return t2(15 downto 0);
    end function;

    -- A 16-bit field zero-extended to 32 bits.
    function z32(x : std_logic_vector(15 downto 0)) return unsigned is
    begin
        return resize(unsigned(x), 32);
    end function;

    signal state    : unsigned(1 downto 0);
    signal idx      : unsigned(5 downto 0);
    signal ip_id    : unsigned(15 downto 0);
    signal dst_mac  : std_logic_vector(47 downto 0);
    signal dst_ip   : std_logic_vector(31 downto 0);
    signal dst_port : std_logic_vector(15 downto 0);
    signal ip_total : unsigned(15 downto 0);
    signal udp_len  : unsigned(15 downto 0);
    signal ip_acc   : unsigned(31 downto 0);
    signal udp_acc  : unsigned(31 downto 0);
    signal ip_csum  : unsigned(15 downto 0);
    signal udp_csum : unsigned(15 downto 0);

    signal udp_fold : unsigned(15 downto 0);
    signal udp_cs_n : unsigned(15 downto 0);
    signal hdr_byte : std_logic_vector(7 downto 0);
begin
    udp_fold <= fold16(udp_acc);
    udp_cs_n <= not udp_fold;

    process (clk)
    begin
        if rising_edge(clk) then
            if rst = '1' then
                state <= F_IDLE;
                ip_id <= (others => '0');
                idx   <= (others => '0');
            else
                case state is
                    when F_IDLE =>
                        if s_valid = '1' then
                            dst_mac  <= s_dst_mac;
                            dst_ip   <= s_dst_ip;
                            dst_port <= s_dst_port;
                            ip_total <= unsigned(s_len) + 28;
                            udp_len  <= unsigned(s_len) + 8;
                            -- IPv4 header words: 4500, total, id, 4000, 4011, the IPs.
                            ip_acc   <= x"00004500" + z32(s_len) + 28 + resize(ip_id, 32) +
                                        x"00004000" + x"00004011" +
                                        z32(our_ip(31 downto 16)) + z32(our_ip(15 downto 0)) +
                                        z32(s_dst_ip(31 downto 16)) + z32(s_dst_ip(15 downto 0));
                            -- Pseudo-header (IPs, protocol 17, UDP length), UDP
                            -- header (ports, length, checksum 0) and the payload.
                            udp_acc  <= z32(our_ip(31 downto 16)) + z32(our_ip(15 downto 0)) +
                                        z32(s_dst_ip(31 downto 16)) + z32(s_dst_ip(15 downto 0)) +
                                        17 + unsigned("000000000000000" & s_len & '0') + 16 +
                                        z32(our_port) + z32(s_dst_port) +
                                        z32(s_sum);
                            state    <= F_SUM;
                        end if;
                    when F_SUM =>
                        ip_csum <= not fold16(ip_acc);
                        -- A computed checksum of zero is sent as all ones.
                        if udp_cs_n = 0 then
                            udp_csum <= x"FFFF";
                        else
                            udp_csum <= udp_cs_n;
                        end if;
                        idx   <= (others => '0');
                        state <= F_HDR;
                    when F_HDR =>
                        if m_tready = '1' then
                            idx <= idx + 1;
                            if idx = 41 then
                                state <= F_PAY;
                            end if;
                        end if;
                    when others =>  -- F_PAY
                        if s_valid = '1' and m_tready = '1' and s_last = '1' then
                            ip_id <= ip_id + 1;
                            state <= F_IDLE;
                        end if;
                end case;
            end if;
        end if;
    end process;

    process (all)
    begin
        case to_integer(idx) is
            when 0  => hdr_byte <= dst_mac(47 downto 40);
            when 1  => hdr_byte <= dst_mac(39 downto 32);
            when 2  => hdr_byte <= dst_mac(31 downto 24);
            when 3  => hdr_byte <= dst_mac(23 downto 16);
            when 4  => hdr_byte <= dst_mac(15 downto 8);
            when 5  => hdr_byte <= dst_mac(7 downto 0);
            when 6  => hdr_byte <= our_mac(47 downto 40);
            when 7  => hdr_byte <= our_mac(39 downto 32);
            when 8  => hdr_byte <= our_mac(31 downto 24);
            when 9  => hdr_byte <= our_mac(23 downto 16);
            when 10 => hdr_byte <= our_mac(15 downto 8);
            when 11 => hdr_byte <= our_mac(7 downto 0);
            when 12 => hdr_byte <= x"08";           -- EtherType IPv4
            when 13 => hdr_byte <= x"00";
            when 14 => hdr_byte <= x"45";           -- version 4, IHL 5
            when 15 => hdr_byte <= x"00";
            when 16 => hdr_byte <= std_logic_vector(ip_total(15 downto 8));
            when 17 => hdr_byte <= std_logic_vector(ip_total(7 downto 0));
            when 18 => hdr_byte <= std_logic_vector(ip_id(15 downto 8));
            when 19 => hdr_byte <= std_logic_vector(ip_id(7 downto 0));
            when 20 => hdr_byte <= x"40";           -- DF
            when 21 => hdr_byte <= x"00";
            when 22 => hdr_byte <= x"40";           -- TTL 64
            when 23 => hdr_byte <= x"11";           -- UDP
            when 24 => hdr_byte <= std_logic_vector(ip_csum(15 downto 8));
            when 25 => hdr_byte <= std_logic_vector(ip_csum(7 downto 0));
            when 26 => hdr_byte <= our_ip(31 downto 24);
            when 27 => hdr_byte <= our_ip(23 downto 16);
            when 28 => hdr_byte <= our_ip(15 downto 8);
            when 29 => hdr_byte <= our_ip(7 downto 0);
            when 30 => hdr_byte <= dst_ip(31 downto 24);
            when 31 => hdr_byte <= dst_ip(23 downto 16);
            when 32 => hdr_byte <= dst_ip(15 downto 8);
            when 33 => hdr_byte <= dst_ip(7 downto 0);
            when 34 => hdr_byte <= our_port(15 downto 8);
            when 35 => hdr_byte <= our_port(7 downto 0);
            when 36 => hdr_byte <= dst_port(15 downto 8);
            when 37 => hdr_byte <= dst_port(7 downto 0);
            when 38 => hdr_byte <= std_logic_vector(udp_len(15 downto 8));
            when 39 => hdr_byte <= std_logic_vector(udp_len(7 downto 0));
            when 40 => hdr_byte <= std_logic_vector(udp_csum(15 downto 8));
            when others => hdr_byte <= std_logic_vector(udp_csum(7 downto 0));
        end case;
    end process;

    m_tdata  <= s_data when state = F_PAY else hdr_byte;
    m_tvalid <= '1' when state = F_HDR or (state = F_PAY and s_valid = '1') else '0';
    m_tlast  <= '1' when state = F_PAY and s_last = '1' else '0';
    s_ready  <= '1' when state = F_PAY and m_tready = '1' else '0';
end architecture;
