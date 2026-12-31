# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

# Start the KV260's PS over JTAG, with no SD card, boot firmware or Linux,
# so the PS-DDR designs of this example run on a board as it comes.
#
# Usage (from the project root, hw_server running, the board powered):
#   xsdb examples/kv260_dcb/ps_init_jtag.tcl [psu_init.tcl]
#
# psu_init.tcl defaults to examples/kv260_dcb/kv260_ps_hp_psu_init.tcl, which
# build.tcl writes for the "ddr" and "deep" builds.  HW_SERVER_URL overrides
# the hw_server address (default tcp:localhost:3121).  The script acts only
# on the PS of the cable whose chain holds an xck26; with more than one such
# cable, name it with JTAG_CABLE_SERIAL.  Other boards on the same hw_server
# are left alone.
#
# What it does:
#   1. switches the boot mode to JTAG (CRL_APB.BOOT_MODE_USER) and resets
#      the whole system, so the boot ROM loads nothing and waits;
#   2. runs psu_init from the design: PLLs and pl_clk0 at the frequency the
#      design was built for, the DDR controller and PHY, the HP port widths;
#   3. removes the PS-PL isolation and releases the PL resets;
#   4. writes and reads back a word of DDR as a check.
#
# The CPUs stay in reset, so nothing else uses the DDR and no cache holds
# any of it: the ring may sit anywhere in the low 2 GB the HP port maps.
# Program the PL afterwards (the hardware tests do it).  Whatever the board
# was running is gone until its next power cycle.

set here [file dirname [file normalize [info script]]]
set psu  [expr {[llength $argv] ? [lindex $argv 0] : "$here/kv260_ps_hp_psu_init.tcl"}]
if {![file exists $psu]} {
    error "$psu not found: build the design first\
           (vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs deep)"
}
set url "tcp:localhost:3121"
if {[info exists ::env(HW_SERVER_URL)]} { set url $::env(HW_SERVER_URL) }

# The serial of the cable whose chain holds the KV260's xck26.
proc kv260_cable {} {
    set serials {}
    foreach t [targets -target-properties -filter {name == "PL"}] {
        if {[string match -nocase "xck26*" [dict get $t jtag_device_name]]} {
            lappend serials [dict get $t jtag_cable_serial]
        }
    }
    set serials [lsort -unique $serials]
    if {[info exists ::env(JTAG_CABLE_SERIAL)]} {
        if {[lsearch -exact $serials $::env(JTAG_CABLE_SERIAL)] < 0} {
            error "no xck26 on cable $::env(JTAG_CABLE_SERIAL) (xck26 cables: $serials)"
        }
        return $::env(JTAG_CABLE_SERIAL)
    }
    if {[llength $serials] != 1} {
        error "expected one cable with an xck26, found [llength $serials]:\
               $serials; set JTAG_CABLE_SERIAL"
    }
    return [lindex $serials 0]
}

# Select that cable's PSU target (target ids change across a reset).
proc psu_target {serial} {
    set ids {}
    foreach t [targets -target-properties -filter {name == "PSU"}] {
        if {[dict get $t jtag_cable_serial] eq $serial} {
            lappend ids [dict get $t target_id]
        }
    }
    if {[llength $ids] != 1} {
        error "expected one PSU target on cable $serial, found: $ids"
    }
    targets -set [lindex $ids 0]
}

connect -url $url
set cable [kv260_cable]
puts "KV260 on cable $cable"
psu_target $cable

# CRL_APB.BOOT_MODE_USER: bit 8 selects ALT_BOOT_MODE ([3:0]), 0 is JTAG.
# A system reset keeps it (only a power-on reset clears it).
puts "Switching to JTAG boot and resetting the system"
mwr -force 0xFF5E0200 0x0100
rst -system
after 2000
psu_target $cable
set mode [mrd -force -value 0xFF5E0200]
if {($mode & 0x10F) != 0x100} {
    error [format "boot mode did not stick: BOOT_MODE_USER = 0x%X" $mode]
}

puts "Running psu_init from $psu"
source $psu
psu_init
after 1000
psu_ps_pl_isolation_removal
after 1000
psu_ps_pl_reset_config

set probe_addr 0x10000000
foreach pattern {0x5AA5C33C 0xA55A3CC3} {
    mwr -force $probe_addr $pattern
    set got [mrd -force -value $probe_addr]
    if {$got != $pattern} {
        error [format "DDR check failed at 0x%08X: wrote 0x%08X, read 0x%08X" \
               $probe_addr $pattern $got]
    }
}

puts "PS ready: DDR up, pl_clk0 running, CPUs held in reset. Program the PL next."
disconnect
