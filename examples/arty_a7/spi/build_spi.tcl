# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Non-project Vivado build of the Arty A7 SPI adapter test.
#
#   vivado -mode batch -source examples/arty_a7/spi/build_spi.tcl \
#          -tclargs <verilog|vhdl> <output_dir>
#
# The argument selects the language of the SPI adapter; the rest is Verilog.
# build_spi.py wraps this.

set hdl     [lindex $argv 0]
set out_dir [file normalize [lindex $argv 1]]
set here    [file dirname [file normalize [info script]]]
set root    [file normalize $here/../../..]
set part    xc7a100tcsg324-1
file mkdir $out_dir

if {$hdl eq "vhdl"} {
    read_vhdl -vhdl2008 $root/rtl/vhdl/core/fcapz_spi_reg_iface.vhd
    set stem $out_dir/arty_a7_spi_top_vhdl
} elseif {$hdl eq "verilog"} {
    read_verilog $root/rtl/fcapz_spi_reg_iface.v
    set stem $out_dir/arty_a7_spi_top
} else {
    error "usage: -tclargs <verilog|vhdl> <output_dir>"
}
read_verilog [list \
    $root/rtl/reset_sync.v \
    $root/rtl/dpram.v \
    $root/rtl/trig_compare.v \
    $root/rtl/fcapz_ela.v \
    $root/rtl/fcapz_eio.v \
    $root/rtl/fcapz_core_manager.v \
    $root/rtl/fcapz_debug_multi_core.v \
    $root/rtl/fcapz_hub_reset.v \
    $root/rtl/jtag_reg_iface.v \
    $root/rtl/jtag_tap/jtag_tap_xilinx7.v \
    $here/spi_test_master.v \
    $here/arty_a7_spi_top.v]
read_xdc $here/arty_a7_spi.xdc

# "Timing met" means little if the SPI paths were never timed, so require them.
proc spi_path {what from to} {
    foreach {check option} {setup -setup hold -hold} {
        set path [get_timing_paths $option -from $from -to $to]
        if {[llength $path] == 0 || [get_property SLACK $path] eq ""} {
            error "the $what path has no $check check"
        }
        puts "SPI $what $check slack: [get_property SLACK $path] ns"
    }
}
proc check_spi_paths {} {
    set sck [get_clocks spi_sck]
    spi_path "MOSI to pad"   [get_cells u_master/spi_mosi_reg] [get_ports {sw[0]}]
    spi_path "MOSI from pad" [get_ports {sw[0]}] $sck
    spi_path "CS to pad"     [get_cells u_master/spi_cs_n_reg] [get_ports {sw[2]}]
    spi_path "CS from pad"   [get_ports {sw[2]}] $sck
    spi_path "MISO to pad"   $sck [get_ports {sw[3]}]
    spi_path "MISO from pad" [get_ports {sw[3]}] [get_cells u_master/miso_q_reg]
    spi_path "register bus"  $sck $sck
    set report [check_timing -return_string]
    foreach {- count what} [regexp -all -inline \
            {There are (\d+) (register/latch pins with no clock|pins that are not constrained for maximum delay)} \
            $report] {
        if {$count > 0} { error "$count $what" }
    }
}

synth_design -top arty_a7_spi_top -part $part -include_dirs [list $root/rtl]
opt_design
check_spi_paths
place_design
route_design

report_utilization -hierarchical -file ${stem}_util.rpt
report_timing_summary -file ${stem}_timing.rpt
puts "=== After routing ==="
check_spi_paths

set wns [get_property SLACK [get_timing_paths -setup]]
set whs [get_property SLACK [get_timing_paths -hold]]
if {$wns < 0 || $whs < 0} {
    error "timing not met: setup $wns ns, hold $whs ns"
}
write_bitstream -force $stem.bit
puts "=== Build complete: $stem.bit (setup $wns ns, hold $whs ns) ==="
