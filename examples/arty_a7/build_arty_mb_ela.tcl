# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Vivado build for P2a: the MicroBlaze drives the ELA over AXI
# (arty_a7_mb_ela_top).  Block design mb_ela_sys = create_mb_bd.tcl with
# with_ela=1, i.e. two external masters: M_ELA (0x4000_0000 -> fcapz_ela_axi)
# and M_MB (0x4001_0000 -> the CPU<->host mailbox).  The firmware ELF is baked
# into the LMB BRAM so the CPU runs a capture with no debugger attached.
#
# Usage (from project root):
#   vivado -mode batch -source examples/arty_a7/build_arty_mb_ela.tcl

set project_name fpgacapZero_arty_mb_ela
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
    $root/rtl/fcapz_async_fifo.v \
    $root/rtl/fcapz_ejtagaxi.v \
    $root/rtl/fcapz_ejtagaxi_xilinx7.v \
    $root/rtl/jtag_tap/jtag_tap_xilinx7.v \
    $example_dir/fcapz_axi_guard.v \
    $example_dir/arty_a7_ela_dma.v \
    $example_dir/arty_a7_ela.v \
    $example_dir/fcapz_axi_mailbox.v \
    $example_dir/arty_a7_mb_ela_top.v \
]

# The reuse branch adds any source newer than the project. Without that, a
# reopened project rebuilds its OLD file list and silently ignores a new file,
# which looks like a mysteriously unchanged bitstream rather than an error.
# A project whose block design predates the sys_rst port is built anew.
set reuse [file exists $project_xpr]
set bd_file $project_dir/$project_name.srcs/sources_1/bd/mb_ela_sys/mb_ela_sys.bd
if {$reuse && [file exists $bd_file]} {
    set fh [open $bd_file r]
    if {[string first {"sys_rst"} [read $fh]] < 0} { set reuse 0 }
    close $fh
}
if {$reuse} {
    open_project $project_xpr
    set old_ela_source [get_files -quiet $root/rtl/fcapz_ela_axil.v]
    if {[llength $old_ela_source] != 0} { remove_files $old_ela_source }
    if {[get_runs -quiet impl_1]  ne {}} { reset_run impl_1 }
    if {[get_runs -quiet synth_1] ne {}} { reset_run synth_1 }
    foreach src $src_list {
        if {[llength [get_files -quiet $src]] == 0} { add_files $src }
    }
} else {
    file mkdir $project_dir
    create_project $project_name $project_dir -part $part -force
    add_files $src_list
    set_property file_type "Verilog Header" [get_files $root/rtl/fcapz_version.vh]
    set_property is_global_include true     [get_files $root/rtl/fcapz_version.vh]
    add_files -fileset constrs_1 $example_dir/arty_a7_mb_ela.xdc
}

# â”€â”€ MicroBlaze block design (with_ela=1) + HDL wrapper â”€â”€â”€â”€â”€â”€â”€â”€â”€
source $example_dir/legacy-microblaze/create_mb_bd.tcl
source $example_dir/legacy-microblaze/build_fw.tcl
if {[llength [get_files -quiet mb_ela_sys.bd]] == 0} {
    fcapz_build_mb_bd mb_ela_sys 1
    make_wrapper -files [get_files mb_ela_sys.bd] -top -import
}
set_property top arty_a7_mb_ela_top [current_fileset]

# â”€â”€ Firmware ELF baked into the LMB BRAM â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
set fw_elf [fcapz_build_fw $project_dir ela]
if {[llength [get_files -quiet mb_fw.elf]] == 0} {
    add_files -norecurse $fw_elf
}
set_property SCOPED_TO_REF   mb_ela_sys   [get_files -quiet mb_fw.elf]
set_property SCOPED_TO_CELLS microblaze_0 [get_files -quiet mb_fw.elf]

source [file join $example_dir build_timed_bitstream.tcl]

file copy -force \
    $project_dir/${project_name}.runs/impl_1/arty_a7_mb_ela_top.bit \
    $example_dir/arty_a7_mb_ela_top.bit

puts "\n=== Build complete: examples/arty_a7/arty_a7_mb_ela_top.bit ==="
