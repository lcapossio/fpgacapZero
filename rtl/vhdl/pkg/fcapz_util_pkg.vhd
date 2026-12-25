-- SPDX-License-Identifier: Apache-2.0
-- Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

package fcapz_util_pkg is
    function fcapz_clog2(n : positive) return positive;
    function fcapz_nonzero_width(n : natural) return positive;
    function fcapz_probe_width(probe_mux_w : natural; num_channels : positive; sample_w : positive) return positive;
    function fcapz_repeat_u32(count : positive; value : natural) return std_logic_vector;
    -- Capture-vector width of fcapz_axi_mon: the five AXI4-Lite channels plus an
    -- optional 8-bit transaction-events word (DECODE_EN). Mirrors the Verilog
    -- SAMPLE_W localparam so the VHDL port widths stay in lockstep.
    function fcapz_axi_mon_sample_w(addr_w : positive; data_w : positive; decode_en : natural) return positive;
    -- Width of the ELA aux lane (burst_rd_ts_data and the timestamp DATA
    -- window): timestamps, or run counts on a core without timestamps.
    -- Mirrors AUX_W in rtl/fcapz_ela.v.
    function fcapz_ela_aux_w(timestamp_w : natural; rle_w : natural) return natural;
    -- Parameter check that also stops synthesis: 1 if ok, else 0 and the
    -- message.  Assign it to a constant of type natural range 1 to 1.  Vivado
    -- skips assertions without synth_design -assert, but not a constant that
    -- is out of range, and its error names the constant's line.
    function fcapz_require(ok : boolean; message : string) return natural;
end package fcapz_util_pkg;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

package body fcapz_util_pkg is
    function fcapz_clog2(n : positive) return positive is
        variable value : natural := n - 1;
        variable width : natural := 0;
    begin
        while value > 0 loop
            width := width + 1;
            value := value / 2;
        end loop;
        if width = 0 then
            return 1;
        end if;
        return width;
    end function;

    function fcapz_nonzero_width(n : natural) return positive is
    begin
        if n = 0 then
            return 1;
        end if;
        return n;
    end function;

    function fcapz_probe_width(probe_mux_w : natural; num_channels : positive; sample_w : positive) return positive is
    begin
        if probe_mux_w > 0 then
            return probe_mux_w;
        end if;
        return num_channels * sample_w;
    end function;

    function fcapz_repeat_u32(count : positive; value : natural) return std_logic_vector is
        variable result : std_logic_vector(count * 32 - 1 downto 0) := (others => '0');
    begin
        for i in 0 to count - 1 loop
            result(i * 32 + 31 downto i * 32) := std_logic_vector(to_unsigned(value, 32));
        end loop;
        return result;
    end function;

    function fcapz_axi_mon_sample_w(addr_w : positive; data_w : positive; decode_en : natural) return positive is
        variable events_w : natural := 0;
    begin
        if decode_en /= 0 then
            events_w := 8;
        end if;
        -- AW(addr_w+5) + W(data_w + data_w/8 + 2) + B(4) + AR(addr_w+5) + R(data_w+4)
        --   = 2*addr_w + 2*data_w + data_w/8 + 20, plus the optional events word.
        return 2 * addr_w + 2 * data_w + data_w / 8 + 20 + events_w;
    end function;

    function fcapz_ela_aux_w(timestamp_w : natural; rle_w : natural) return natural is
    begin
        if timestamp_w > 0 then
            return timestamp_w;
        end if;
        return rle_w;
    end function;

    function fcapz_require(ok : boolean; message : string) return natural is
    begin
        assert ok report message severity failure;
        if ok then
            return 1;
        end if;
        return 0;
    end function;
end package body fcapz_util_pkg;
