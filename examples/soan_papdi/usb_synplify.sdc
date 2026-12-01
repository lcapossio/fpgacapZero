# SPDX-License-Identifier: Apache-2.0

set BIT_SAMPLES 4
set app_nets [get_nets {u_board.app_clk}]
set usb_nets [get_nets {u_board.usb_clk}]
if {[llength [c_list $app_nets]] == 0 || [llength [c_list $usb_nets]] == 0} {
    error "Could not resolve the Soan Papdi PLL output clocks"
}

create_clock -name {clk} -period [expr {1000.0 / 12.0}] [get_ports {clk}]
create_clock -name {clk_app} -period [expr {1000.0 / 12.0}] $app_nets
create_clock -name {clk_usb} -period [expr {1000.0 / (12.0 * $BIT_SAMPLES)}] $usb_nets
set_clock_groups -asynchronous -group {clk} -group {clk_app} -group {clk_usb}

set root_path {u_board.u_usb_debug.u_usb}
source [file join [file dirname [info script]] usb_cdc.sdc]

# Check the two groups that bracket the control logic's multicycle budget.
# The upstream file writes all matched objects to mylog.txt.
foreach group {ctrl_gated_cells clk_gate_cell} {
    if {[llength [c_list [set $group]]] == 0} {
        error "No registers matched USB timing group '$group' under '$root_path'"
    }
}
