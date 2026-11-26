# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Non-project Vivado build of the Arty A7 tiny ELA example.
#
#   vivado -mode batch -source examples/arty_a7/tiny/build_tiny.tcl \
#          -tclargs <verilog|vhdl> <output_dir>
#
# Writes <output_dir>/arty_a7_tiny_top[_vhdl].bit plus utilization and
# timing reports.  build_tiny.py wraps this.

set hdl     [lindex $argv 0]
set out_dir [file normalize [lindex $argv 1]]
set here    [file dirname [file normalize [info script]]]
set root    [file normalize $here/../../..]
set part    xc7a100tcsg324-1
file mkdir $out_dir

if {$hdl eq "vhdl"} {
    set vhdl_sources [list \
        $root/rtl/vhdl/pkg/fcapz_pkg.vhd \
        $root/rtl/vhdl/pkg/fcapz_util_pkg.vhd \
        $root/rtl/vhdl/core/reset_sync.vhd \
        $root/rtl/vhdl/core/fcapz_dpram.vhd \
        $root/rtl/vhdl/core/fcapz_ela_tiny.vhd \
        $root/rtl/vhdl/core/jtag_reg_iface.vhd \
        $root/rtl/vhdl/core/jtag_pipe_iface.vhd \
        $root/rtl/vhdl/core/jtag_burst_read.vhd \
        $root/rtl/vhdl/jtag_tap/jtag_tap_xilinx7.vhd \
        $root/rtl/vhdl/fcapz_ela_tiny_xilinx7.vhd \
        $here/arty_a7_tiny_top.vhd]
    read_vhdl -vhdl2008 $vhdl_sources
    set suffix _vhdl
} elseif {$hdl eq "verilog"} {
    read_verilog [list \
        $root/rtl/reset_sync.v \
        $root/rtl/dpram.v \
        $root/rtl/fcapz_ela_tiny.v \
        $root/rtl/jtag_reg_iface.v \
        $root/rtl/jtag_pipe_iface.v \
        $root/rtl/jtag_burst_read.v \
        $root/rtl/jtag_tap/jtag_tap_xilinx7.v \
        $root/rtl/fcapz_ela_tiny_xilinx7.v \
        $here/arty_a7_tiny_top.v]
    set suffix ""
} else {
    error "usage: -tclargs <verilog|vhdl> <output_dir>"
}

# The board pins and the BSCANE2 TCK clock come from the main Arty example.
read_xdc $root/examples/arty_a7/arty_a7.xdc

synth_design -top arty_a7_tiny_top -part $part -include_dirs [list $root/rtl]
opt_design
place_design
route_design

report_utilization -hierarchical -file $out_dir/arty_a7_tiny_top${suffix}_util.rpt
report_timing_summary -file $out_dir/arty_a7_tiny_top${suffix}_timing.rpt
set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]
if {$wns < 0} {
    error "timing not met: WNS $wns ns"
}
write_bitstream -force $out_dir/arty_a7_tiny_top${suffix}.bit
puts "=== Build complete: $out_dir/arty_a7_tiny_top${suffix}.bit (WNS $wns ns) ==="
