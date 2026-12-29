# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Non-project Vivado build of the Arty A7 Ethernet debug example.
#
#   vivado -mode batch -source examples/arty_a7/eth/build_eth.tcl -tclargs <output_dir>
#
# build_eth.py wraps this.  Needs the emacZero submodule in third_party/emaczero.

set out_dir [file normalize [lindex $argv 0]]
set here    [file dirname [file normalize [info script]]]
set root    [file normalize $here/../../..]
set emac    $root/third_party/emaczero
set part    xc7a100tcsg324-1
set stem    $out_dir/arty_a7_eth_top
file mkdir $out_dir

if {![file exists $emac/rtl/eth_mac_sys.v]} {
    error "third_party/emaczero is empty: git submodule update --init --checkout third_party/emaczero"
}

proc read_filelist {base path} {
    set fh [open $path r]
    set files {}
    while {[gets $fh line] >= 0} {
        set line [string trim $line]
        if {$line eq "" || [string match "#*" $line]} continue
        lappend files $base/$line
    }
    close $fh
    read_verilog $files
}

# emacZero's MAC, its IPv4 receive and ping, and its Arty board modules.
read_filelist $emac $emac/rtl/eth_mac_sys.f
read_verilog [list $emac/rtl/net/net_rx.v $emac/rtl/net/icmp_echo.v]
read_verilog [list \
    $emac/fpga/arty_a7/rtl/clk_gen.v \
    $emac/fpga/arty_a7/rtl/uart_tx.v \
    $emac/fpga/arty_a7/rtl/test_sequencer.v \
    $emac/fpga/arty_a7/rtl/arp_responder.v \
    $emac/fpga/arty_a7/rtl/arty_tx_arbiter.v]

read_verilog [list \
    $root/rtl/fcapz_udp_reg_iface.v \
    $root/rtl/fcapz_udp_tx_frame.v \
    $root/rtl/reset_sync.v \
    $root/rtl/dpram.v \
    $root/rtl/trig_compare.v \
    $root/rtl/fcapz_ela.v \
    $root/rtl/fcapz_eio.v \
    $root/rtl/fcapz_core_manager.v \
    $root/rtl/fcapz_debug_multi_core.v \
    $root/rtl/fcapz_hub_reset.v \
    $here/arty_a7_eth_top.v]
read_xdc $emac/fpga/arty_a7/constraints/arty_a7.xdc
read_xdc $here/arty_a7_eth.xdc
set_property verilog_define {SYNTHESIS=1 XILINX_7SERIES=1} [current_fileset]

# The crossings to the sample clock must have been timed.
proc check_crossings {} {
    set sys    [get_clocks sys_clk]
    set sample [get_clocks -of_objects [get_pins u_pll/CLKOUT0]]
    foreach {what from to} [list "to sample clock" $sys $sample "from sample clock" $sample $sys] {
        set path [get_timing_paths -setup -from $from -to $to]
        set slack [expr {[llength $path] ? [get_property SLACK $path] : ""}]
        if {![string is double -strict $slack] || abs($slack) > 1e6} {
            error "the $what crossing has no setup check"
        }
        puts "Crossing $what slack: $slack ns"
    }
}
# Setup, hold and pulse width of the whole design, from the timing summary.
proc check_timing_met {report} {
    set lines [split $report \n]
    set head [lsearch -regexp $lines {WNS\(ns\).*WHS\(ns\).*WPWS\(ns\)}]
    set row [regexp -all -inline {\S+} [lindex $lines [expr {$head + 2}]]]
    if {$head < 0 || [llength $row] != 12} { error "cannot read the timing summary" }
    foreach {check slack failing} [list setup [lindex $row 0] [lindex $row 2] \
            hold [lindex $row 4] [lindex $row 6] {pulse width} [lindex $row 8] [lindex $row 10]] {
        if {![string is double -strict $slack] || $slack < 0 || $failing != 0} {
            error "timing not met: $check slack $slack ns, $failing failing endpoints"
        }
        lappend result "$check $slack ns"
    }
    return [join $result ", "]
}

synth_design -top arty_a7_eth_top -part $part -include_dirs [list $root/rtl $emac/rtl] \
    -flatten_hierarchy rebuilt
opt_design
place_design
route_design

report_utilization -hierarchical -file ${stem}_util.rpt
report_timing_summary -file ${stem}_timing.rpt
check_crossings
set timing [check_timing_met [report_timing_summary -return_string]]
write_bitstream -force $stem.bit
puts "=== Build complete: $stem.bit ($timing) ==="
