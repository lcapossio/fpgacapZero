# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Arty A7-100T pins and timing of arty_a7_spi_top.

set_property -dict {PACKAGE_PIN E3 IOSTANDARD LVCMOS33} [get_ports clk]
create_clock -period 10.000 -name board_clk [get_ports clk]

# The slide switches.  The board has series resistors between them and the FPGA,
# so driving these pins is safe in either switch position.  C11 is clock-capable.
set_property -dict {PACKAGE_PIN A8  IOSTANDARD LVCMOS33} [get_ports {sw[0]}]
set_property -dict {PACKAGE_PIN C11 IOSTANDARD LVCMOS33} [get_ports {sw[1]}]
set_property -dict {PACKAGE_PIN C10 IOSTANDARD LVCMOS33} [get_ports {sw[2]}]
set_property -dict {PACKAGE_PIN A10 IOSTANDARD LVCMOS33} [get_ports {sw[3]}]

set_property -dict {PACKAGE_PIN H5  IOSTANDARD LVCMOS33} [get_ports {led[0]}]
set_property -dict {PACKAGE_PIN J5  IOSTANDARD LVCMOS33} [get_ports {led[1]}]
set_property -dict {PACKAGE_PIN T9  IOSTANDARD LVCMOS33} [get_ports {led[2]}]
set_property -dict {PACKAGE_PIN T10 IOSTANDARD LVCMOS33} [get_ports {led[3]}]
set_false_path -to [get_ports {led[*]}]

# 30 MHz: the fastest TCK the board's FT2232H cable runs.
create_clock -name tck_bscan -period 33.333 [get_pins u_tap/u_bscan/TCK]

# ---- SPI, at the test master's fastest SCK: 100 MHz / 4 ----
# Vivado does not time through a pad that is both driven and read, so each
# signal is constrained in two halves that meet at the pad.  Times are relative
# to SCK at its own pad.
create_generated_clock -name spi_sck -source [get_pins u_master/spi_sck_reg/C] \
    -divide_by 4 [get_ports {sw[1]}]

# MOSI and CS# change with SCK's falling edge, within 3 ns of it at the pads.
set mosi_cs [get_ports {sw[0] sw[2]}]
set_output_delay -clock spi_sck -max  17.0 $mosi_cs
set_output_delay -clock spi_sck -min -17.0 $mosi_cs
set_input_delay  -clock spi_sck -clock_fall -max  3.0 $mosi_cs
set_input_delay  -clock spi_sck -clock_fall -min -3.0 $mosi_cs
# The master launches them 2 clk before a rising edge, and next 2 clk after it.
set to_pads [get_cells {u_master/spi_mosi_reg u_master/spi_cs_n_reg}]
set_multicycle_path -setup -start 2 -from $to_pads -to [get_clocks spi_sck]
set_multicycle_path -hold  -start 3 -from $to_pads -to [get_clocks spi_sck]
# CS# falls while SCK is stopped, so no falling SCK edge is near its release of
# the two registers that use that edge.
set_false_path -hold -from [get_ports {sw[2]}] -to [get_cells u_spi/spi_miso*_reg]

# MISO follows the falling edge by at most 13 ns at its pad.  The master takes
# it, and its enable, 2 clk after launching that edge.
set_output_delay -clock spi_sck -max 7.0 [get_ports {sw[3]}]
set_output_delay -clock spi_sck -min 0.0 [get_ports {sw[3]}]
set_input_delay  -clock spi_sck -clock_fall -max 13.0 [get_ports {sw[3]}]
set_input_delay  -clock spi_sck -clock_fall -min  0.0 [get_ports {sw[3]}]
# Hold has half an SCK period to spare, so leave out the hold delay that the
# input register would otherwise get.
set_property IOBDELAY NONE [get_nets -of_objects [get_pins u_miso_pad/O]]
set from_spi [get_cells {u_master/miso_q_reg u_master/oe_q_reg}]
set_multicycle_path -setup -end 2 -from [get_clocks spi_sck] -to $from_spi
set_multicycle_path -hold  -end 3 -from [get_clocks spi_sck] -to $from_spi

# The JTAG registers, the SPI side and the ELA's sample clock are unrelated.
# Settings and results cross between them as buses that must settle before the
# synchronized flag that announces them, so each crossing may take at most one
# period of the faster clock.  Clock groups would leave them unchecked.
set spi_side [get_clocks {board_clk spi_sck}]
set jtag     [get_clocks tck_bscan]
set sample   [get_clocks -of_objects [get_pins u_pll/CLKOUT0]]
set_max_delay -datapath_only -from $spi_side -to $sample   8.0
set_max_delay -datapath_only -from $sample   -to $spi_side 8.0
set_max_delay -datapath_only -from $jtag     -to $spi_side 10.0
set_max_delay -datapath_only -from $spi_side -to $jtag     10.0
set_max_delay -datapath_only -from $jtag     -to $sample   8.0
set_max_delay -datapath_only -from $sample   -to $jtag     8.0
