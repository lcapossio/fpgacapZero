# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Standalone Vivado build for the AXI-attached ELA hardware bring-up
# (arty_a7_axil_top): EJTAG-AXI bridge master -> demux -> fcapz_ela_axi and
# fcapz_eio_axil slaves, no MicroBlaze/BD. Fast to build and self-contained.
#
# Usage (from project root):
#   vivado -mode batch -source examples/arty_a7/build_arty_axil.tcl

set project_name fpgacapZero_arty_axil
set part         xc7a100tcsg324-1
set example_dir  [file normalize [file dirname [info script]]]
set root         [file normalize $example_dir/../..]
set project_dir  $root/vivado/$project_name
set project_xpr  $project_dir/$project_name.xpr

if {[llength [current_project -quiet]] > 0} { close_project }

# Clear any stale dirs from a killed prior build (Tcl file delete, not shell).
if {![file exists $project_xpr]} {
    foreach stale_dir [list \
        $project_dir/$project_name.runs \
        $project_dir/$project_name.cache \
        $project_dir/$project_name.hw \
        $project_dir/$project_name.ip_user_files \
        $project_dir/$project_name.sim \
    ] {
        if {[file exists $stale_dir]} {
            puts "Removing stale Vivado dir: $stale_dir"
            catch {file delete -force -- $stale_dir}
        }
    }
}

set src_list [list \
    $root/rtl/fcapz_version.vh \
    $root/rtl/reset_sync.v \
    $root/rtl/dpram.v \
    $root/rtl/trig_compare.v \
    $root/rtl/fcapz_ela.v \
    $root/rtl/fcapz_axil_regbus.v \
    $root/rtl/fcapz_seam_lock.v \
    $root/rtl/fcapz_ela_axi.v \
    $root/rtl/fcapz_eio.v \
    $root/rtl/fcapz_eio_axil.v \
    $example_dir/arty_a7_axi_route.v \
    $example_dir/fcapz_axi_guard.v \
    $example_dir/arty_a7_ela_dma.v \
    $example_dir/arty_a7_ela.v \
    $root/rtl/fcapz_async_fifo.v \
    $root/rtl/fcapz_ejtagaxi.v \
    $root/rtl/fcapz_ejtagaxi_xilinx7.v \
    $root/rtl/jtag_tap/jtag_tap_xilinx7.v \
    $example_dir/arty_a7_axil_top.v \
]

if {[file exists $project_xpr]} {
    open_project $project_xpr
    set old_ela_source [get_files -quiet $root/rtl/fcapz_ela_axil.v]
    if {[llength $old_ela_source] != 0} { remove_files $old_ela_source }
    if {[get_runs -quiet impl_1]  ne {}} { reset_run impl_1 }
    if {[get_runs -quiet synth_1] ne {}} { reset_run synth_1 }
    # Add any source newer than the project, so a reopened project never
    # builds a stale file list.
    foreach src $src_list {
        if {[llength [get_files -quiet $src]] == 0} { add_files $src }
    }
} else {
    file mkdir $project_dir
    create_project $project_name $project_dir -part $part -force
    add_files $src_list
    set_property file_type "Verilog Header" [get_files $root/rtl/fcapz_version.vh]
    set_property is_global_include true     [get_files $root/rtl/fcapz_version.vh]
    add_files -fileset constrs_1 $example_dir/arty_a7_axil.xdc
}

set_property top arty_a7_axil_top [current_fileset]

source [file join $example_dir build_timed_bitstream.tcl]

file copy -force \
    $project_dir/${project_name}.runs/impl_1/arty_a7_axil_top.bit \
    $example_dir/arty_a7_axil_top.bit

puts "\n=== Build complete: examples/arty_a7/arty_a7_axil_top.bit ==="
