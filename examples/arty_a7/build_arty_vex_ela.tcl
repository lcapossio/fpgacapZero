# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Vivado build script for the fpgacapZero Arty A7-100T VexRiscv ELA design:
# a vendor-neutral CPU drives two ELAs over AXI. Sibling of
# build_arty_mb_ela.tcl (same design, MicroBlaze) and build_arty_vex.tcl (same
# CPU, traffic-generator payload).
#
# Unlike the MicroBlaze build this needs NO block design and no SmartConnect:
# vex_sys merges the CPU and the EJTAG bridge with the vendor-neutral
# fcapz_axi_interconnect, and arty_a7_axi_route fans its single downstream port
# out to the three slaves. So there is nothing to generate before synthesis.
#
# Prerequisites (done by build_arty_vex_ela.py before Vivado): the vendored
# third_party/vexriscv/VexRiscv_Lite.v is verified and vex_ela/fw/fw.mem is
# built from the ELA firmware + the shared ELA driver.
# Usage (from project root):
#   vivado -mode batch -source examples/arty_a7/build_arty_vex_ela.tcl

set project_name fpgacapZero_arty_vex_ela
set part         xc7a100tcsg324-1
set example_dir  [file normalize [file dirname [info script]]]
set root         [file normalize $example_dir/../..]

if {[info exists ::env(FPGACAP_PROJECT_DIR)]} {
    set override_project_dir [file normalize $::env(FPGACAP_PROJECT_DIR)]
} else {
    set override_project_dir ""
}

if {[llength [current_project -quiet]] > 0} {
    close_project
}

if {$override_project_dir ne ""} {
    set project_dir $override_project_dir
    puts "Using override project dir: $project_dir"
} else {
    set project_dir $root/vivado/$project_name
}
set project_xpr $project_dir/$project_name.xpr

# Clear stale peripheral dirs if the .xpr is gone but a killed build left them.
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
            if {[catch {file delete -force -- $stale_dir} err]} {
                puts "WARNING: could not delete $stale_dir: $err"
                after 2000
                catch {file delete -force -- $stale_dir}
            }
        }
    }
}

# Source list shared by the create and open paths.
#
# fw.mem is added as a project file so vex_cpu.v's bare $readmemh "fw.mem"
# resolves to THIS design's image. Only one fw.mem is ever in this project --
# the traffic-generator design's vex/fw/fw.mem lives in a different project, so
# the two cannot shadow each other.
set src_list [list \
    $root/rtl/fcapz_version.vh \
    $root/rtl/reset_sync.v \
    $root/rtl/dpram.v \
    $root/rtl/trig_compare.v \
    $root/rtl/dff_sync.v \
    $root/rtl/dff_reg_sync.v \
    $root/rtl/fcapz_ela.v \
    $root/rtl/fcapz_axil_regbus.v \
    $root/rtl/fcapz_seam_lock.v \
    $root/rtl/fcapz_ela_axi.v \
    $root/rtl/jtag_tap/jtag_tap_xilinx7.v \
    $root/rtl/fcapz_async_fifo.v \
    $root/rtl/fcapz_ejtagaxi.v \
    $root/rtl/fcapz_ejtagaxi_xilinx7.v \
    $root/rtl/fcapz_axi_interconnect.v \
    $example_dir/arty_a7_axi_route.v \
    $example_dir/fcapz_axi_guard.v \
    $example_dir/arty_a7_ela_dma.v \
    $example_dir/arty_a7_ela.v \
    $example_dir/fcapz_axi_mailbox.v \
    $example_dir/arty_a7_vex_ela_top.v \
    $root/third_party/vexriscv/VexRiscv_Lite.v \
    $root/examples/common/vexriscv/vex_cpu.v \
    $example_dir/vex/vex_sys.v \
    $example_dir/vex_ela/fw/fw.mem \
]

proc _mark_version_header {root} {
    set_property file_type "Verilog Header" [get_files $root/rtl/fcapz_version.vh]
    set_property is_global_include true     [get_files $root/rtl/fcapz_version.vh]
}

if {[file exists $project_xpr]} {
    open_project $project_xpr
    set old_ela_source [get_files -quiet $root/rtl/fcapz_ela_axil.v]
    if {[llength $old_ela_source] != 0} { remove_files $old_ela_source }
    if {[get_runs -quiet impl_1]  ne {}} { reset_run impl_1 }
    if {[get_runs -quiet synth_1] ne {}} { reset_run synth_1 }
    foreach src $src_list {
        if {[llength [get_files -quiet $src]] == 0} {
            add_files $src
        }
    }
    _mark_version_header $root
} else {
    file mkdir $project_dir
    create_project $project_name $project_dir -part $part -force
    add_files $src_list
    _mark_version_header $root
    add_files -fileset constrs_1 $example_dir/arty_a7_vex_ela.xdc
    set_property top arty_a7_vex_ela_top [current_fileset]
}

set_property top arty_a7_vex_ela_top [current_fileset]

# â”€â”€ Synthesise + implement + write bitstream â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
source [file join $example_dir build_timed_bitstream.tcl]

# â”€â”€ Copy bitfile to example directory â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
file copy -force \
    $project_dir/${project_name}.runs/impl_1/arty_a7_vex_ela_top.bit \
    $example_dir/arty_a7_vex_ela_top.bit

puts "\n=== Build complete: examples/arty_a7/arty_a7_vex_ela_top.bit ==="
