// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fpgacapZero AXI Monitor wrapper for Efinix Trion / Titanium.
//
// Single-instantiation wrapper: bundles fcapz_axi_mon (AXI4-Lite passive tap +
// embedded ELA) and the single-chain register/burst pipe interface, and maps
// one Efinix JTAG User TAP block onto it. Identical to fcapz_axi_mon_xilinx7
// except the TAP; the core, register pipe and burst path are shared. See
// docs/19_axi_monitor.md.
//
// The JTAG User TAP is configured in the Efinity Interface Designer, not
// instantiated as an RTL primitive, so its signals reach the fabric as
// top-level ports: wire the jtag1_* group to one Interface Designer JTAG User
// TAP block at your design top. Other fcapz cores can use the device's other
// User TAP blocks. See jtag_tap_efinix.v for the signal mapping.
//
// Usage (top level):
//   fcapz_axi_mon_efinix #(.ADDR_W(32), .DATA_W(32), .DEPTH(1024)) u_mon (
//       .ACLK(aclk), .ARESETN(aresetn),
//       .AWADDR(s_awaddr), .AWPROT(s_awprot), .AWVALID(s_awvalid), .AWREADY(s_awready),
//       .WDATA(s_wdata), .WSTRB(s_wstrb), .WVALID(s_wvalid), .WREADY(s_wready),
//       .BRESP(s_bresp), .BVALID(s_bvalid), .BREADY(s_bready),
//       .ARADDR(s_araddr), .ARPROT(s_arprot), .ARVALID(s_arvalid), .ARREADY(s_arready),
//       .RDATA(s_rdata), .RRESP(s_rresp), .RVALID(s_rvalid), .RREADY(s_rready),
//       .trigger_in(1'b0), .trigger_out(), .armed_out(),
//       .jtag1_tck(u1_tck), .jtag1_drck(u1_drck), .jtag1_tdi(u1_tdi),
//       .jtag1_tdo(u1_tdo), .jtag1_capture(u1_cap), .jtag1_shift(u1_sh),
//       .jtag1_update(u1_up), .jtag1_sel(u1_sel)
//   );

module fcapz_axi_mon_efinix #(
    parameter PROTO        = "AXI4LITE",
    parameter ADDR_W       = 32,
    parameter DATA_W       = 32,
    parameter DEPTH        = 1024,
    parameter TRIG_STAGES  = 4,
    parameter STOR_QUAL    = 1,
    parameter NUM_SEGMENTS = 1,
    parameter TIMESTAMP_W  = 32,
    parameter INPUT_PIPE   = 1,
    parameter DECIM_EN     = 0,
    parameter EXT_TRIG_EN  = 0,
    parameter STARTUP_ARM  = 0,
    parameter REL_COMPARE  = 1,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    parameter WIDE_TRIG    = 1,    // full-width comparator A (trigger on any field)
    parameter DECODE_EN    = 0,    // P2 transaction-events word at the LSB
    parameter BURST_W      = 256,
    // derived (must match fcapz_axi_mon)
    localparam STRB_W      = DATA_W / 8,
    localparam SAMPLE_W    = 2*ADDR_W + 2*DATA_W + STRB_W + 20 + ((DECODE_EN != 0) ? 8 : 0),
    localparam PTR_W       = $clog2(DEPTH),
    localparam TS_W        = (TIMESTAMP_W > 0) ? TIMESTAMP_W : 1,
    localparam BURST_SEG_DEPTH = DEPTH / NUM_SEGMENTS
) (
    // ---- Passive AXI4-Lite monitor tap (inputs only) ----
    input  wire                 ACLK,
    input  wire                 ARESETN,
    input  wire [ADDR_W-1:0]    AWADDR,
    input  wire [2:0]           AWPROT,
    input  wire                 AWVALID,
    input  wire                 AWREADY,
    input  wire [DATA_W-1:0]    WDATA,
    input  wire [STRB_W-1:0]    WSTRB,
    input  wire                 WVALID,
    input  wire                 WREADY,
    input  wire [1:0]           BRESP,
    input  wire                 BVALID,
    input  wire                 BREADY,
    input  wire [ADDR_W-1:0]    ARADDR,
    input  wire [2:0]           ARPROT,
    input  wire                 ARVALID,
    input  wire                 ARREADY,
    input  wire [DATA_W-1:0]    RDATA,
    input  wire [1:0]           RRESP,
    input  wire                 RVALID,
    input  wire                 RREADY,
    // External trigger I/O
    input  wire                 trigger_in,
    output wire                 trigger_out,
    output wire                 armed_out,
    // Efinix JTAG User TAP block -- wire to an Interface Designer block.
    input  wire                 jtag1_tck,
    input  wire                 jtag1_drck,
    input  wire                 jtag1_tdi,
    output wire                 jtag1_tdo,
    input  wire                 jtag1_capture,
    input  wire                 jtag1_shift,
    input  wire                 jtag1_update,
    input  wire                 jtag1_sel
);

    // ---- TAP (Interface Designer JTAG User TAP block) ----
    wire tap_tck, tap_tdi, tap_tdo;
    wire tap_capture, tap_shift, tap_update, tap_sel;

    // Register / burst bus
    // Do not clock the core from the interface's reg_clk output: without flattening,
    // yosys can chain two clock buffers on TCK, and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;

    wire [PTR_W-1:0]    burst_rd_addr;
    wire                burst_rd_active;
    wire [SAMPLE_W-1:0] burst_rd_data;
    wire [TS_W-1:0]     burst_rd_ts_data;
    wire                burst_start;
    wire                burst_timestamp;
    wire [PTR_W-1:0]    burst_start_ptr;
    wire                jtag_rst_ctrl;

    jtag_tap_efinix u_tap_ctrl (
        .user_tck(jtag1_tck), .user_drck(jtag1_drck), .user_tdi(jtag1_tdi),
        .user_tdo(jtag1_tdo), .user_capture(jtag1_capture),
        .user_shift(jtag1_shift), .user_update(jtag1_update),
        .user_sel(jtag1_sel),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel)
    );

    reset_sync u_rst_sync_ctrl (
        .clk(tap_tck),
        .arst(~ARESETN),
        .srst(jtag_rst_ctrl)
    );

    jtag_pipe_iface #(
        .SAMPLE_W(SAMPLE_W), .TIMESTAMP_W(TIMESTAMP_W),
        .DEPTH(DEPTH), .BURST_W(BURST_W), .SEG_DEPTH(BURST_SEG_DEPTH),
        .BURST_PTR_ADDR(16'h002C)
    ) u_pipe (
        .arst(jtag_rst_ctrl),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo), .tdo_next(),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel),
        .reg_clk(), .reg_rst(jtag_rst),
        .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
        .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
        .reg_rdata(jtag_rdata),
        .mem_addr(burst_rd_addr),
        .mem_active(burst_rd_active),
        .sample_data(burst_rd_data), .timestamp_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_ptr_in(burst_start_ptr),
        .burst_header({BURST_W{1'b0}})
    );

    fcapz_axi_mon #(
        .PROTO(PROTO), .ADDR_W(ADDR_W), .DATA_W(DATA_W),
        .DEPTH(DEPTH), .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
        .NUM_SEGMENTS(NUM_SEGMENTS), .TIMESTAMP_W(TIMESTAMP_W),
        .INPUT_PIPE(INPUT_PIPE), .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .STARTUP_ARM(STARTUP_ARM), .REL_COMPARE(REL_COMPARE),
        .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN),
        .WIDE_TRIG(WIDE_TRIG), .DECODE_EN(DECODE_EN)
    ) u_mon (
        .ACLK(ACLK), .ARESETN(ARESETN),
        .AWADDR(AWADDR), .AWPROT(AWPROT), .AWVALID(AWVALID), .AWREADY(AWREADY),
        .WDATA(WDATA), .WSTRB(WSTRB), .WVALID(WVALID), .WREADY(WREADY),
        .BRESP(BRESP), .BVALID(BVALID), .BREADY(BREADY),
        .ARADDR(ARADDR), .ARPROT(ARPROT), .ARVALID(ARVALID), .ARREADY(ARREADY),
        .RDATA(RDATA), .RRESP(RRESP), .RVALID(RVALID), .RREADY(RREADY),
        .trigger_in(trigger_in), .trigger_out(trigger_out), .armed_out(armed_out),
        .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata), .jtag_rdata(jtag_rdata),
        .burst_rd_active(burst_rd_active),
        .burst_rd_addr(burst_rd_addr), .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr)
    );

endmodule
