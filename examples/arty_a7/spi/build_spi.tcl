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
proc spi_path {what from to {checks {setup hold}}} {
    foreach check $checks {
        set path [get_timing_paths -$check -from $from -to $to]
        set slack [expr {[llength $path] ? [get_property SLACK $path] : ""}]
        # A path without a requirement has an empty or infinite slack.
        if {![string is double -strict $slack] || abs($slack) > 1e6} {
            error "the $what path has no $check check"
        }
        puts "SPI $what $check slack: $slack ns"
    }
}
proc check_spi_paths {} {
    set sck    [get_clocks spi_sck]
    set jtag   [get_clocks tck_bscan]
    set board  [get_clocks board_clk]
    set sample [get_clocks -of_objects [get_pins u_pll/CLKOUT0]]
    set spi    [get_cells -hierarchical -filter {IS_SEQUENTIAL && NAME =~ u_spi/*}]
    set target [get_cells -hierarchical -filter {IS_SEQUENTIAL && NAME =~ u_debug/*}]
    # The VHDL adapter's registers have an _r in their names.
    set miso    [get_cells -regexp {u_spi/spi_miso(_r)?_reg}]
    set miso_oe [get_cells -regexp {u_spi/spi_miso_oe(_r)?_reg}]

    spi_path "MOSI to pad"        [get_cells u_master/spi_mosi_reg] [get_ports {sw[0]}]
    spi_path "MOSI from pad"      [get_ports {sw[0]}] $spi
    spi_path "CS to pad"          [get_cells u_master/spi_cs_n_reg] [get_ports {sw[2]}]
    spi_path "CS from pad"        [get_ports {sw[2]}] $spi
    spi_path "MISO to pad"        $miso [get_ports {sw[3]}]
    spi_path "MISO enable to pad" $miso_oe [get_ports {sw[3]}]
    spi_path "MISO from pad"      [get_ports {sw[3]}] [get_cells u_master/miso_q_reg]
    spi_path "MISO enable"        $miso_oe [get_cells u_master/oe_q_reg]
    spi_path "register request"   $spi $target
    spi_path "register reply"     $target $spi

    # Crossings between unrelated clocks: only their longest delay is limited.
    spi_path "to sample clock"      $sck $sample setup
    spi_path "from sample clock"    $sample $sck setup
    spi_path "JTAG to master"       $jtag $board setup
    spi_path "master to JTAG"       $board $jtag setup
    spi_path "EIO outputs to JTAG"  $sck $jtag setup

    set report [check_timing -return_string]
    foreach item {no_clock unconstrained_internal_endpoints no_input_delay generated_clocks} {
        if {![regexp "checking $item \\((\\d+)\\)" $report -> count]} {
            error "check_timing did not report $item"
        }
        if {$count > 0} { error "check_timing: $count $item" }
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

synth_design -top arty_a7_spi_top -part $part -include_dirs [list $root/rtl]
opt_design
check_spi_paths
place_design
route_design

report_utilization -hierarchical -file ${stem}_util.rpt
report_timing_summary -file ${stem}_timing.rpt
puts "=== After routing ==="
check_spi_paths

set timing [check_timing_met [report_timing_summary -return_string]]
write_bitstream -force $stem.bit
puts "=== Build complete: $stem.bit ($timing) ==="
