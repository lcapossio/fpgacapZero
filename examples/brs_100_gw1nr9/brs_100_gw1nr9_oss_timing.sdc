# SPDX-License-Identifier: Apache-2.0

create_clock -period 37.037 [get_ports pad_clk_27Mhz]
create_clock -period 16.666667 [get_nets i_sysclk]
create_clock -period 55.555556 [get_nets i_jtagclk]
