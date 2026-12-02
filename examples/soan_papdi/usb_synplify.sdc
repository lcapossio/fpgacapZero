# SPDX-License-Identifier: Apache-2.0

set BIT_SAMPLES 4
set clk_port [get_ports {clk}]
set app_pin [get_pins {u_board.u_usb_pll.PLLOUTGLOBALA}]
set usb_nets [get_nets {u_board.usb_clk}]
set tap_nets [get_nets {u_board.u_usb_debug.tck}]
foreach {name objects} [list clk $clk_port clk_app $app_pin clk_usb $usb_nets clk_tap $tap_nets] {
    if {[llength [c_list $objects]] == 0} {
        error "Could not resolve the Soan Papdi clock '$name'"
    }
}

create_clock -name {clk} -period [expr {1000.0 / 12.0}] $clk_port
# The 12 MHz FIFO implementation samples bundled data across the two
# PLL clocks, so setup and hold must include paths in both directions.
create_generated_clock -name {clk_app} -source $clk_port -divide_by 1 $app_pin
create_generated_clock -name {clk_usb} -source $clk_port -multiply_by $BIT_SAMPLES $usb_nets
# The TAP bridge can toggle TCK on every application-clock edge.
create_generated_clock -name {clk_tap} -source $app_pin -divide_by 2 $tap_nets

set root_path {u_board.u_usb_debug.u_usb}
source [file join [file dirname [info script]] usb_cdc.sdc]

# Check the two groups that bracket the control logic's multicycle budget.
# The upstream file writes all matched objects to mylog.txt.
foreach group {ctrl_gated_cells clk_gate_cell} {
    if {[llength [c_list [set $group]]] == 0} {
        error "No registers matched USB timing group '$group' under '$root_path'"
    }
}
