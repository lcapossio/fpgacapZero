# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Vivado build of the KV260 deep capture buffer bring-up design.
#
# Usage (from the project root):
#   vivado -mode batch -source examples/kv260_dcb/build.tcl
#   vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs ddr
#   vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs deep
#
# The default builds the block-RAM ring (kv260_dcb_top.bit); "ddr"
# builds the PS-DDR variant, whose ring sits in the PS DDR behind
# S_AXI_HP0_FPD (kv260_dcb_ps_top.bit); "deep" the PS-DDR variant with
# one fcapz_ela_deep in place of the ELA and the recorder
# (kv260_ela_deep_ps_top.bit).
#
# Each build also writes the PS initialisation Vivado generated for its
# block design (kv260_ps_psu_init.tcl or kv260_ps_hp_psu_init.tcl), which
# ps_init_jtag.tcl uses to start the PS without Linux.
#
# Needs the KV260 SOM board files (Vivado's board store: "kv260_som").
# Fails if timing is not met.

set variant [expr {[llength $argv] ? [lindex $argv 0] : "bram"}]
switch -- $variant {
    bram {
        set project_name fpgacapZero_kv260_dcb
        set top          kv260_dcb_top
    }
    ddr {
        set project_name fpgacapZero_kv260_dcb_ps
        set top          kv260_dcb_ps_top
    }
    deep {
        set project_name fpgacapZero_kv260_ela_deep
        set top          kv260_ela_deep_ps_top
    }
    default { error "unknown variant '$variant': use bram, ddr or deep" }
}
set part         xck26-sfvc784-2LV-c
set example_dir  [file normalize [file dirname [info script]]]
set root         [file normalize $example_dir/../..]

if {[info exists ::env(FPGACAP_PROJECT_DIR)]} {
    set project_dir [file normalize $::env(FPGACAP_PROJECT_DIR)]
} else {
    set project_dir [file normalize $root/vivado/$project_name]
}

create_project $project_name $project_dir -part $part -force

set board [lindex [lsort -dictionary [get_board_parts -quiet *:kv260_som:*]] end]
if {$board eq ""} {
    error "KV260 SOM board files not found; install kv260_som from the\
           Vivado board store (Tools > Vivado Store > Boards)"
}
set_property board_part $board [current_project]

add_files [list \
    $root/rtl/fcapz_version.vh \
    $root/rtl/fcapz_build_id.vh \
    $root/rtl/reset_sync.v \
    $root/rtl/dpram.v \
    $root/rtl/trig_compare.v \
    $root/rtl/fcapz_ela.v \
    $root/rtl/fcapz_eio.v \
    $root/rtl/fcapz_regbus_mux.v \
    $root/rtl/fcapz_ela_xilinx7.v \
    $root/rtl/fcapz_ela_xilinxus.v \
    $root/rtl/jtag_reg_iface.v \
    $root/rtl/jtag_pipe_iface.v \
    $root/rtl/jtag_burst_read.v \
    $root/rtl/jtag_tap/jtag_tap_xilinx7.v \
    $root/rtl/fcapz_async_fifo.v \
    $root/rtl/fcapz_ejtagaxi.v \
    $root/rtl/fcapz_ejtagaxi_xilinx7.v \
    $root/rtl/fcapz_ejtagaxi_xilinxus.v \
    $root/rtl/fcapz_dcb.v \
    $root/rtl/fcapz_ela_deep.v \
    $example_dir/$top.v \
]
if {$variant eq "bram"} {
    add_files [list \
        $root/rtl/fcapz_axi_interconnect.v \
        $example_dir/axi4_bram.v \
        $example_dir/dcb_demo_core.v \
    ]
}
foreach h {fcapz_version.vh fcapz_build_id.vh} {
    set_property file_type "Verilog Header" [get_files $root/rtl/$h]
}
set_property is_global_include true [get_files $root/rtl/fcapz_version.vh]
add_files -fileset constrs_1 $example_dir/kv260_dcb.xdc
set_property USED_IN_SYNTHESIS false [get_files $example_dir/kv260_dcb.xdc]

if {$variant eq "bram"} {
    # The same PS block design as the KV260 reference design: pl_clk0 only.
    source $root/examples/kv260/create_ps_bd.tcl
    set bd kv260_ps
    fcapz_create_ps_bd $bd
} else {
    # pl_clk0 plus S_AXI_HP0_FPD behind a SmartConnect.
    source $example_dir/create_ps_hp_bd.tcl
    set bd kv260_ps_hp
    fcapz_create_ps_hp_bd $bd
}
generate_target all [get_files $bd.bd]
make_wrapper -files [get_files $bd.bd] -top -import

# The PS's own initialisation (clocks, DDR, HP port widths) as Vivado
# generated it for this block design, for ps_init_jtag.tcl: it starts the
# PS over JTAG, with no boot firmware, SD card or Linux.
set psu_init [glob -nocomplain $project_dir/$project_name.gen/sources_1/bd/$bd/ip/*/psu_init.tcl]
if {[llength $psu_init] != 1} {
    error "expected one psu_init.tcl for $bd, found: $psu_init"
}
file copy -force [lindex $psu_init 0] $example_dir/${bd}_psu_init.tcl

set_property top $top [current_fileset]

launch_runs impl_1 -to_step write_bitstream -jobs 4
wait_on_run impl_1

set impl_status [get_property STATUS [get_runs impl_1]]
if {![string match "*Complete*" $impl_status]} {
    error "impl_1 did not complete: $impl_status"
}

open_run impl_1
set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]
puts "Worst setup slack: $wns ns"
if {$wns < 0} {
    error "timing not met (WNS $wns ns)"
}
report_utilization -file $project_dir/utilization.rpt
report_utilization -hierarchical -hierarchical_depth 4 \
    -file $project_dir/utilization_hier.rpt

file copy -force \
    $project_dir/${project_name}.runs/impl_1/$top.bit \
    $example_dir/$top.bit

puts "\n=== Build complete: examples/kv260_dcb/$top.bit and ${bd}_psu_init.tcl ==="
