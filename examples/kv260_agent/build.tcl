# SPDX-License-Identifier: Apache-2.0
# Run Tagent's own checked KV260 build and extend its block design before validation.
# vivado -mode batch -source build.tcl -tclargs TAGENT_ROOT GENERICS OUT ?SLICES? ?STRATEGY?

if {[llength $argv] < 3 || [llength $argv] > 5} {
    error "expected TAGENT_ROOT GENERICS OUT ?SLICES? ?STRATEGY?"
}
set fcapz_demo_dir [file normalize [file dirname [info script]]]
set fcapz_tagent_root [file normalize [lindex $argv 0]]
set argv [lrange $argv 1 end]

proc fcapz_add_demo {} {
    global fcapz_demo_dir
    if {[llength [get_bd_cells -quiet bench]] != 1 ||
        [llength [get_bd_addr_segs -quiet -of_objects [get_bd_addr_spaces ps/Data] \
            -filter {NAME =~ *bench*}]] != 1} {
        error "expected the assigned Tagent bench in the current block design"
    }

    set rtl [file normalize $fcapz_demo_dir/../../rtl]
    set sources [list $rtl/fcapz_version.vh $fcapz_demo_dir/kv260_agent_debug.v $fcapz_demo_dir/stream_fixture.v]
    foreach module {fcapz_ela_axi fcapz_axil_regbus fcapz_eio_axil fcapz_eio fcapz_seam_lock
                    fcapz_ela trig_compare dpram reset_sync dff_sync dff_reg_sync} {
        lappend sources $rtl/$module.v
    }
    add_files -norecurse $sources
    set_property file_type {Verilog Header} [get_files $rtl/fcapz_version.vh]
    set_property include_dirs [concat [get_property include_dirs [current_fileset]] [list $rtl]] [current_fileset]
    update_compile_order -fileset sources_1

    create_bd_cell -type module -reference kv260_agent_debug debug
    set_property CONFIG.NUM_MI 4 [get_bd_cells smc]
    connect_bd_net [get_bd_pins ps/pl_clk0] [get_bd_pins debug/aclk]
    connect_bd_net [get_bd_pins rst0/peripheral_aresetn] [get_bd_pins debug/aresetn]
    foreach {port mi address} {control M01_AXI 0xA0010000 sample M02_AXI 0xA0020000 io M03_AXI 0xA0030000} {
        set interface [get_bd_intf_pins debug/$port]
        connect_bd_intf_net [get_bd_intf_pins smc/$mi] $interface
        set segment [get_bd_addr_segs -of_objects $interface]
        if {[llength $segment] != 1} { error "expected one segment for $interface, got $segment" }
        assign_bd_address -offset $address -range 64K -target_address_space [get_bd_addr_spaces ps/Data] $segment
    }
    puts "FCAPZ_AGENT: ELA control, ELA samples and EIO attached to HPM0"
}

# Keep the external checkout intact. This integration targets the Tagent build
# that has a single top-level validate_bd_design after the address checks.
set fcapz_source [open $fcapz_tagent_root/hw/vivado/board_bonsai3.tcl r]
set fcapz_body [read $fcapz_source]
close $fcapz_source
if {[regsub -line -all {^set root +\[file normalize \[file dirname \[info script\]\]/\.\./\.\.\]$} \
    $fcapz_body {set root $fcapz_tagent_root} fcapz_body] != 1 ||
    [regsub -line -all {^validate_bd_design$} $fcapz_body "fcapz_add_demo\n&" fcapz_body] != 1} {
    error "Tagent build script changed; expected one project-root line and one validation call"
}
if {[info exists ::env(FCAPZ_AGENT_JOBS)]} {
    set fcapz_jobs $::env(FCAPZ_AGENT_JOBS)
    if {![string is integer -strict $fcapz_jobs] || $fcapz_jobs < 1} {
        error "FCAPZ_AGENT_JOBS must be a positive integer"
    }
    regsub -line -all {^(launch_runs .+ -jobs )8$} $fcapz_body "\\1$fcapz_jobs" fcapz_body
}
if {[info exists ::env(FCAPZ_AGENT_BD_ONLY)] && $::env(FCAPZ_AGENT_BD_ONLY) eq "1"} {
    if {[regsub -line -all {^launch_runs synth_1 -jobs [0-9]+$} $fcapz_body \
        {puts "FCAPZ_AGENT: block design validated and products generated"; exit 0} fcapz_body] != 1} {
        error "Tagent build script changed; expected one synthesis launch"
    }
}
eval $fcapz_body
