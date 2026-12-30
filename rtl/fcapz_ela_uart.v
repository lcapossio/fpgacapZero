// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Same header fcapz_ela includes, so this wrapper's BUILD_ID default
// is the probe layout ID.
`include "fcapz_build_id.vh"
`ifndef FCAPZ_BUILD_ID
  `define FCAPZ_BUILD_ID 32'h0000_0000
`endif

// ELA wrapper driven over a UART instead of JTAG (vendor-agnostic).
//
// Structurally identical to the vendor wrappers (fcapz_ela_xilinx7,
// fcapz_ela_efinix, ...): the same fcapz_ela core, the same jtag_reg_iface on
// the control chain and jtag_burst_read on the burst chain.  The only
// difference is where the DR scans come from -- fcapz_uart_tap synthesises the
// TAP contract from a serial byte stream instead of a hard TAP block.
//
// Use this on boards whose fabric has no JTAG at all.  The reference target is
// the Forgix board (Efinix Trion T8F49 + RP2354), where the FPGA's JTAG pins
// are bonded out nowhere and the only host link is a UART; see
// examples/forgix/.  Nothing here is vendor-specific.
//
// Chain map (the sel[] index of fcapz_uart_tap):
//   chain 1 -> control registers (jtag_reg_iface)
//   chain 2 -> burst sample readout (jtag_burst_read)
//
// Host side: fcapz.transport.SerialTapTransport.

module fcapz_ela_uart #(
    // UART front-end
    parameter CLK_HZ      = 50_000_000,
    parameter BAUD_RATE   = 1_000_000,
    // Drop a command that stalls mid-parse for this long (0 = never); see
    // fcapz_uart_tap.v.
    parameter RX_TIMEOUT_US = 10_000,
    // ELA core -- mirrors the vendor wrappers
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter TRIG_STAGES = 1,
    parameter STOR_QUAL   = 0,
    parameter INPUT_PIPE  = 0,
    parameter NUM_CHANNELS = 1,
    parameter DECIM_EN    = 0,
    parameter EXT_TRIG_EN = 0,
    parameter TIMESTAMP_W = 0,
    parameter NUM_SEGMENTS = 1,
    parameter PROBE_MUX_W = 0,
    parameter STARTUP_ARM = 0,
    parameter DEFAULT_TRIG_EXT = 0,
    // Width of one burst-chain scan, and therefore the bridge's widest DR.
    // 64 rather than the 256 the hard-TAP wrappers use: on a byte-stream
    // link CMD_BREAD returns one byte per 8-bit sample whatever the scan
    // width, so a wider DR buys no throughput -- it is very slightly worse,
    // because the discarded priming scan grows with it.  It does cost
    // buffer: measured on a Trion T8F49, 256 rather than 64 is ~620 extra
    // logic cells and ~590 extra flops, split between this module's scan
    // buffer and jtag_burst_read's sr/staging pair.  Raise it only if a
    // probe or timestamp is wider than 64 bits.
    parameter BURST_W     = 64,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    parameter RLE_W = 0, // 0=no run-length capture, 1..16=run-count width
    // ADDR_BUILD_ID, from the included fcapz_build_id.vh.
    parameter BUILD_ID = `FCAPZ_BUILD_ID
) (
    input  wire                          sample_clk,
    input  wire                          sample_rst,
    // Same width as the core's own port: the full mux input when
    // PROBE_MUX_W is set, otherwise one SAMPLE_W slice per channel.
    input  wire [(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] probe_in,
    input  wire                          trigger_in,
    output wire                          trigger_out,
    output wire                          armed_out,

    // Host link.  On Forgix these are the FPGA's CCK/CDI configuration pins,
    // which the RP2354 re-uses as UART0 once DONE is high (see
    // examples/forgix/README.md); on any other board they can go straight to a
    // USB-serial cable.
    input  wire                          uart_rxd,
    output wire                          uart_txd
);

    // Aux lane: timestamps, or run counts on a core without timestamps.
    localparam AUX_W = (TIMESTAMP_W > 0) ? TIMESTAMP_W : RLE_W;
    localparam PTR_W = $clog2(DEPTH);
    localparam BURST_SEG_DEPTH = DEPTH / NUM_SEGMENTS;

    localparam NUM_CHAINS = 2;

    // BURST_W is shared by the burst chain and the bridge's scan buffer, so it
    // has to hold the widest thing either of them ever carries: a burst element
    // on one side, the 49-bit control frame (32 data + 16 addr + 1 rnw) on the
    // other.  Getting this wrong truncates silently rather than failing, so
    // check it at elaboration.
    initial begin
        if (BURST_W < 49)
            $error("BURST_W must be >= 49 to carry the control-chain DR");
        if (BURST_W < SAMPLE_W)
            $error("BURST_W must be >= SAMPLE_W");
        if (BURST_W < AUX_W)
            $error("BURST_W must be >= TIMESTAMP_W and RLE_W");
    end

    // TAP signals -- shared strobes, per-chain select, exactly as a real TAP
    // presents them.
    wire tap_tck, tap_tdi;
    wire tap_capture, tap_shift, tap_update;
    wire [NUM_CHAINS-1:0] tap_sel;
    wire [NUM_CHAINS-1:0] tap_tdo;

    // Register bus
    // Do not clock the core from the interface's reg_clk output: without -flatten,
    // yosys then chains two clock buffers on TCK and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;

    // Burst interface
    wire [PTR_W-1:0]    burst_rd_addr;
    wire                burst_rd_active;
    wire [SAMPLE_W-1:0] burst_rd_data;
    wire [((AUX_W > 0) ? AUX_W : 1)-1:0] burst_rd_ts_data;
    wire                burst_start;
    wire                burst_timestamp;
    wire [PTR_W-1:0]    burst_start_ptr;
    wire                jtag_rst_sync;

    // ---- UART virtual TAP ----
    // BURST_W sets the widest DR the burst chain will ever scan, so it is also
    // the bridge's MAX_DR_BITS; the control chain's 49 bits fit inside it,
    // which is what puts the floor under BURST_W (see the guard above).
    fcapz_uart_tap #(
        .CLK_HZ(CLK_HZ), .BAUD_RATE(BAUD_RATE),
        .NUM_CHAINS(NUM_CHAINS), .MAX_DR_BITS(BURST_W),
        .RX_TIMEOUT_US(RX_TIMEOUT_US)
    ) u_tap (
        .clk(sample_clk), .arst(sample_rst),
        .uart_rxd(uart_rxd), .uart_txd(uart_txd),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel)
    );

    // Both chains share one tck, so one synchroniser serves both.
    //
    // Clocked by sample_clk, NOT by tap_tck: tck is generated by the bridge and
    // stands still until the host starts a scan.  Synchronising on it would
    // hold the chains in reset until two tck edges had already happened -- i.e.
    // through CAPTURE and the first SHIFT of the very first scan, which would
    // silently lose its first bit.  tck is derived from sample_clk, so a
    // release timed in that domain is deasserted well before the bridge can
    // issue an edge (it must receive an entire UART byte first).
    reset_sync u_rst_sync (
        .clk(sample_clk),
        .arst(sample_rst),
        .srst(jtag_rst_sync)
    );

    // ---- Chain 1: control registers ----
    jtag_reg_iface u_reg (
        .arst(jtag_rst_sync),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo[0]), .tdo_next(),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel[0]),
        .reg_clk(), .reg_rst(jtag_rst),
        .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
        .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
        .reg_rdata(jtag_rdata)
    );

    // ---- ELA core ----
    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
        .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
        .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS),
        .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS),
        .PROBE_MUX_W(PROBE_MUX_W), .STARTUP_ARM(STARTUP_ARM),
        .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .REL_COMPARE(REL_COMPARE),
        .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN),
        .RLE_W(RLE_W), .BUILD_ID(BUILD_ID)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(trigger_in),
        .trigger_out(trigger_out),
        .armed_out(armed_out),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
        .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_active(burst_rd_active),
        .burst_rd_addr(burst_rd_addr), .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr),
        .done_out(),
        .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .tap_sample(), .tap_trigger()
    );

    // ---- Chain 2: burst read engine ----
    jtag_burst_read #(
        .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(AUX_W),
        .DEPTH(DEPTH), .BURST_W(BURST_W), .SEG_DEPTH(BURST_SEG_DEPTH)
    ) u_burst (
        .arst(jtag_rst_sync),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo[1]), .tdo_next(),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel[1]),
        .mem_addr(burst_rd_addr),
        .mem_active(burst_rd_active),
        .sample_data(burst_rd_data), .timestamp_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_ptr_in(burst_start_ptr)
    );

endmodule
