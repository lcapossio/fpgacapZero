# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Program the Arty A7 with the Ethernet example's bitstream over JTAG.
# The design has no JTAG register interface, so nothing else runs here:
#
#   vivado -mode batch -source examples/arty_a7/eth/program_eth.tcl \
#       [-tclargs BITFILE [HW_SERVER_URL]]
#
# BITFILE defaults to build/arty_a7_eth/arty_a7_eth_top.bit, the hw_server
# URL to localhost:3121.

set script_dir [file dirname [file normalize [info script]]]
set bit [file normalize [file join $script_dir .. .. .. build arty_a7_eth arty_a7_eth_top.bit]]
set url localhost:3121
if {[llength $argv] >= 1} { set bit [file normalize [lindex $argv 0]] }
if {[llength $argv] >= 2} { set url [lindex $argv 1] }
if {![file exists $bit]} { error "no bitstream at $bit; run build_eth.py first" }

open_hw_manager
connect_hw_server -url $url
open_hw_target
set dev [lindex [get_hw_devices xc7a100t*] 0]
if {$dev eq ""} { error "no xc7a100t on the JTAG chain" }
current_hw_device $dev
set_property PROGRAM.FILE $bit $dev
program_hw_devices $dev
puts "programmed $dev with $bit"
close_hw_target
disconnect_hw_server
close_hw_manager
