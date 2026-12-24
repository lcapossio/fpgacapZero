# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
# Implement the Arty AXI examples and check timing before publishing a bitfile.
set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED true [get_runs impl_1]
set_property STEPS.POST_ROUTE_PHYS_OPT_DESIGN.ARGS.DIRECTIVE AggressiveExplore [get_runs impl_1]
launch_runs impl_1 -to_step write_bitstream -jobs 4
wait_on_run impl_1
if {[get_property PROGRESS [get_runs impl_1]] ne "100%"} {
    error "impl_1 did not complete (bitstream not written)"
}

open_run impl_1
set timing_report [file join [get_property DIRECTORY [get_runs impl_1]] timing_checked.rpt]
report_timing_summary -file $timing_report
set summary [report_timing_summary -no_detailed_paths -return_string]
if {![string match "*All user specified timing constraints are met.*" $summary]} {
    error "implemented design misses timing; see $timing_report"
}
close_design
