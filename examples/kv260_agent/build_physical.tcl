# SPDX-License-Identifier: Apache-2.0
# Build the combined bn3/FCAPZ design using the original bn3 physical checks.
# vivado -mode batch -source build_physical.tcl -tclargs TAGENT_ROOT GENERICS OUT ?SLICES? ?STRATEGY?

if {[llength $argv] < 3 || [llength $argv] > 5} {
    error "expected TAGENT_ROOT GENERICS OUT ?SLICES? ?STRATEGY?"
}
set fcapz_demo_dir [file normalize [file dirname [info script]]]
set fcapz_tagent_root [file normalize [lindex $argv 0]]
set argv [lrange $argv 1 end]
set fcapz_out [file normalize [lindex $argv 1]]
file mkdir $fcapz_out

# Derive only the block-design shell: extend its control aperture to 256 KiB
# and insert the decoder. Keep u_bench and the DDR pins/parameters intact so
# the existing CDC constraints and implementation checks remain applicable.
set input [open $fcapz_tagent_root/hw/rtl/bn3_top_bd.v r]
set shell [read $input]
close $input
set shell [string map {"module bn3_top_bd " "module bn3_agent_top_bd "
    "DATA_WIDTH 32, ADDR_WIDTH 16" "DATA_WIDTH 32, ADDR_WIDTH 18"
    "\[15:0\] s_axi_awaddr" "\[17:0\] s_axi_awaddr"
    "\[15:0\] s_axi_araddr" "\[17:0\] s_axi_araddr"} $shell]
if {[regsub -all {\.s_axi_([a-z]+)\(s_axi_([a-z]+)\)} $shell {.s_axi_\1(bench_\2)} shell] != 19} {
    error "bn3 AXI-Lite interface changed"
}
if {[regsub {\.locked\(locked\),} $shell {.locked(locked), .debug_session_active(debug_session_active),} shell] != 1} {
    error "bn3 session observation connection missing"
}
set declarations ""
append declarations {  wire [63:0] hp1_read, hp1_write, hp3_read, hp3_write;
  wire [63:0] counter_sample;
  wire debug_session_active;
  wire [319:0] accelerator_probes = {counter_sample, hp3_write, hp1_write, hp3_read, hp1_read};
  wire probe_rst;
  reset_sync u_probe_rst (.clk(tclk), .arst(!aresetn || !locked), .srst(probe_rst));
  accelerator_counters u_counters (
    .clk(tclk), .rst(probe_rst), .session_active_e(debug_session_active),
    .hp1_read(hp1_read[31:0]), .hp3_read(hp3_read[31:0]),
    .hp1_write(hp1_write[31:0]), .hp3_write(hp3_write[31:0]),
    .counter_sample(counter_sample)
  );
}
foreach {port name} {m0 hp1 m1 hp3} {
    set taps [list ".clk(tclk)" ".rst(probe_rst)" ".read_sample(${name}_read)" ".write_sample(${name}_write)"]
    foreach signal {arvalid arready rvalid rready rlast araddr arlen arid rid rresp awvalid awready wvalid wready wlast bvalid bready awaddr awlen awid bid bresp} {
        lappend taps ".${signal}(${port}_axi_${signal})"
    }
    append declarations "  accelerator_probe u_${name}_probe (\n    [join $taps ",\n    "]\n  );\n"
}
set connections [list ".aclk(aclk)" ".aresetn(aresetn)" ".tclk(tclk)" ".locked(locked)" ".accelerator_probes(accelerator_probes)"]
foreach f {awaddr awprot awvalid awready wdata wstrb wvalid wready bresp bvalid bready araddr arprot arvalid arready rdata rresp rvalid rready} {
    set width [dict get {awaddr 16 awprot 3 awvalid 1 awready 1 wdata 32 wstrb 4 wvalid 1 wready 1 bresp 2 bvalid 1 bready 1 araddr 16 arprot 3 arvalid 1 arready 1 rdata 32 rresp 2 rvalid 1 rready 1} $f]
    set bits [expr {$width == 1 ? "" : [format {[%d:0] } [expr {$width-1}]]}]
    append declarations "  wire ${bits}bench_$f;\n"
    lappend connections ".s_axi_${f}(s_axi_${f})" ".m_axi_${f}(bench_${f})"
}
append declarations "  kv260_agent_control u_control (\n    [join $connections ",\n    "]\n  );\n"
if {[regsub -line {^  bn3_top #} $shell "${declarations}&" shell] != 1} {
    error "bn3 shell instantiation changed"
}
set derived $fcapz_out/bn3_agent_top_bd.v
set output [open $derived w]
fconfigure $output -translation lf
puts -nonewline $output $shell
close $output
if {[info exists ::env(FCAPZ_AGENT_SHELL_ONLY)] && $::env(FCAPZ_AGENT_SHELL_ONLY) eq "1"} { return }

proc fcapz_add_physical_sources {} {
    global fcapz_demo_dir derived
    set rtl [file normalize $fcapz_demo_dir/../../rtl]
    set sources [list $derived $rtl/fcapz_version.vh]
    foreach name {kv260_agent_control axiZeroLite_agent kv260_agent_debug stream_fixture accelerator_probe accelerator_counters} {
        lappend sources $fcapz_demo_dir/$name.v
    }
    foreach name {fcapz_ela_axi fcapz_axil_regbus fcapz_eio_axil fcapz_eio fcapz_seam_lock
                  fcapz_ela trig_compare dpram reset_sync dff_sync dff_reg_sync} {
        lappend sources $rtl/$name.v
    }
    add_files -norecurse $sources
    set_property file_type {Verilog Header} [get_files $rtl/fcapz_version.vh]
    set_property include_dirs [concat [get_property include_dirs [current_fileset]] [list $rtl]] [current_fileset]
    update_compile_order -fileset sources_1
}

set input [open $fcapz_tagent_root/hw/vivado/board_bonsai3.tcl r]
set body [read $input]
close $input
if {[regsub -line {^set root +\[file normalize \[file dirname \[info script\]\]/\.\./\.\.\]$} $body {set root $fcapz_tagent_root} body] != 1 ||
    [regsub -line {^add_files -norecurse \$srcs$} $body "&\nfcapz_add_physical_sources" body] != 1 ||
    [regsub -line {^create_bd_cell -type module -reference bn3_top_bd bench$} $body {create_bd_cell -type module -reference bn3_agent_top_bd bench} body] != 1 ||
    [regsub -line {^set_property range 64K \$seg$} $body {set_property range 256K $seg} body] != 1} {
    error "expected the original bn3 block design and register aperture"
}
set jobs 2
if {[info exists ::env(FCAPZ_AGENT_JOBS)]} { set jobs $::env(FCAPZ_AGENT_JOBS) }
if {![string is integer -strict $jobs] || $jobs < 1} { error "invalid FCAPZ_AGENT_JOBS" }
regsub -line -all {^(launch_runs .+ -jobs )8$} $body [format {\1 %d} $jobs] body
if {![info exists ::env(TSLM_MAX_THREADS)]} { set ::env(TSLM_MAX_THREADS) 4 }
if {[info exists ::env(FCAPZ_AGENT_BD_ONLY)] && $::env(FCAPZ_AGENT_BD_ONLY) eq "1"} {
    if {[regsub -line {^launch_runs synth_1 -jobs [0-9]+$} $body {puts "FCAPZ_AGENT: block design validated"; exit 0} body] != 1} {
        error "expected synthesis launch"
    }
}
eval $body
