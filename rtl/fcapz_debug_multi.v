// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - www.bard0.com - <hello@bard0.com>


`ifndef FCAPZ_DEBUG_MULTI_V
`define FCAPZ_DEBUG_MULTI_V
`timescale 1ns/1ps

// Vendor-free mixed debug wrapper: ELAs, EIOs and an optional AXI monitor behind
// one JTAG chain, driven by any TAP wrapper with the standard
// tck/tdi/tdo/capture/shift/update/sel interface (jtag_tap_<vendor>).
// Slot order is ELAs, then EIOs, then the optional AXI monitor.
//
// Registers and burst readout share the one chain (jtag_pipe_iface). The
// per-vendor fcapz_debug_multi_<vendor> wrappers only add the TAP instance.
//
// Resets (fcapz_hub_reset): the slots' sample resets reset the hub only until
// the first release; after that each slot resets alone.  The pipe also resets
// on the TAP's Test-Logic-Reset when TLR_RESET_EN (tie tlr to 0 if the TAP
// has no such output).  hub_por, a power-on reset for flows that drop
// register initial values, resets the hub and every slot while high (tie it
// to 0 elsewhere).  Each burst's first scan carries a header naming the
// slot, pointer and epochs it belongs to.

// ELA/EIO hub with the original Verilog interface.
// Use fcapz_debug_multi_axi to wire an AXI monitor.
module fcapz_debug_multi #(
    parameter NUM_ELAS = 2,
    parameter EIO_EN = 1,
    parameter NUM_EIOS = EIO_EN,
    parameter SAMPLE_W = 8,
    parameter DEPTH = 1024,
    parameter TRIG_STAGES = 1,
    parameter STOR_QUAL = 0,
    parameter INPUT_PIPE = 0,
    parameter NUM_CHANNELS = 1,
    parameter DECIM_EN = 0,
    parameter EXT_TRIG_EN = 0,
    parameter TIMESTAMP_W = 0,
    parameter NUM_SEGMENTS = 1,
    parameter PROBE_MUX_W = 0,
    parameter STARTUP_ARM = 0,
    parameter DEFAULT_TRIG_EXT = 0,
    parameter BURST_W = 256,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    // 1: the TAP's Test-Logic-Reset also resets the burst protocol.
    parameter TLR_RESET_EN = 0,
    parameter EIO_IN_W = 1,
    parameter EIO_OUT_W = 1,
    parameter ELA_PORT_COUNT = (NUM_ELAS > 0) ? NUM_ELAS : 1,
    // Per-slot overrides. The scalar parameters above remain the max/default
    // shape so existing instantiations can keep using one shared setting.
    parameter [ELA_PORT_COUNT*32-1:0] ELA_SAMPLE_WS = {ELA_PORT_COUNT{(SAMPLE_W + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DEPTHS = {ELA_PORT_COUNT{(DEPTH + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_TRIG_STAGES = {ELA_PORT_COUNT{(TRIG_STAGES + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_STOR_QUALS = {ELA_PORT_COUNT{(STOR_QUAL + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_INPUT_PIPES = {ELA_PORT_COUNT{(INPUT_PIPE + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_NUM_CHANNELS = {ELA_PORT_COUNT{(NUM_CHANNELS + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DECIM_ENS = {ELA_PORT_COUNT{(DECIM_EN + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_EXT_TRIG_ENS = {ELA_PORT_COUNT{(EXT_TRIG_EN + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_TIMESTAMP_WS = {ELA_PORT_COUNT{(TIMESTAMP_W + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_NUM_SEGMENTS = {ELA_PORT_COUNT{(NUM_SEGMENTS + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_PROBE_MUX_WS = {ELA_PORT_COUNT{(PROBE_MUX_W + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_STARTUP_ARMS = {ELA_PORT_COUNT{(STARTUP_ARM + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DEFAULT_TRIG_EXTS = {ELA_PORT_COUNT{(DEFAULT_TRIG_EXT + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_REL_COMPARES = {ELA_PORT_COUNT{(REL_COMPARE + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DUAL_COMPARES = {ELA_PORT_COUNT{(DUAL_COMPARE + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_USER1_DATA_ENS = {ELA_PORT_COUNT{(USER1_DATA_EN + 32'd0)}},
    parameter [((NUM_EIOS > 0) ? NUM_EIOS : 1)*32-1:0] EIO_IN_WS =
        {((NUM_EIOS > 0) ? NUM_EIOS : 1){(EIO_IN_W + 32'd0)}},
    parameter [((NUM_EIOS > 0) ? NUM_EIOS : 1)*32-1:0] EIO_OUT_WS =
        {((NUM_EIOS > 0) ? NUM_EIOS : 1){(EIO_OUT_W + 32'd0)}},
    parameter READBACK_RAM = 1,  // fcapz_ela READBACK_RAM; 0 on iCE40 / Efinix
    parameter [ELA_PORT_COUNT*32-1:0] ELA_BUILD_IDS = 0
) (
    // TAP signals (from the vendor's jtag_tap_<vendor>)
    input  wire tck,
    input  wire tdi,
    output wire tdo,
    // tdo at the next tck edge; only jtag_tap_ecp5 uses it
    output wire tdo_next,
    input  wire capture,
    input  wire shift,
    input  wire update,
    input  wire sel,
    input  wire tlr,
    // Power-on reset, active high; 0 where initial values are kept
    input  wire hub_por,

    input  wire [ELA_PORT_COUNT-1:0] ela_sample_clk,
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_rst,
    input  wire [ELA_PORT_COUNT*(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] ela_probe_in,
    input  wire [ELA_PORT_COUNT-1:0] ela_trigger_in,
    output wire [ELA_PORT_COUNT-1:0] ela_trigger_out,
    output wire [ELA_PORT_COUNT-1:0] ela_armed_out,
    input  wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_IN_W-1:0] eio_probe_in,
    output wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_OUT_W-1:0] eio_probe_out
);
    fcapz_debug_multi_axi #(
        .NUM_ELAS(NUM_ELAS), .EIO_EN(EIO_EN), .NUM_EIOS(NUM_EIOS), .SAMPLE_W(SAMPLE_W),
        .DEPTH(DEPTH), .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL), .INPUT_PIPE(INPUT_PIPE),
        .NUM_CHANNELS(NUM_CHANNELS), .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS), .PROBE_MUX_W(PROBE_MUX_W),
        .STARTUP_ARM(STARTUP_ARM), .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .BURST_W(BURST_W),
        .REL_COMPARE(REL_COMPARE), .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN),
        .TLR_RESET_EN(TLR_RESET_EN), .EIO_IN_W(EIO_IN_W), .EIO_OUT_W(EIO_OUT_W),
        .ELA_PORT_COUNT(ELA_PORT_COUNT), .ELA_SAMPLE_WS(ELA_SAMPLE_WS), .ELA_DEPTHS(ELA_DEPTHS), .ELA_BUILD_IDS(ELA_BUILD_IDS),
        .ELA_TRIG_STAGES(ELA_TRIG_STAGES), .ELA_STOR_QUALS(ELA_STOR_QUALS),
        .ELA_INPUT_PIPES(ELA_INPUT_PIPES), .ELA_NUM_CHANNELS(ELA_NUM_CHANNELS),
        .ELA_DECIM_ENS(ELA_DECIM_ENS), .ELA_EXT_TRIG_ENS(ELA_EXT_TRIG_ENS),
        .ELA_TIMESTAMP_WS(ELA_TIMESTAMP_WS), .ELA_NUM_SEGMENTS(ELA_NUM_SEGMENTS),
        .ELA_PROBE_MUX_WS(ELA_PROBE_MUX_WS), .ELA_STARTUP_ARMS(ELA_STARTUP_ARMS),
        .ELA_DEFAULT_TRIG_EXTS(ELA_DEFAULT_TRIG_EXTS), .ELA_REL_COMPARES(ELA_REL_COMPARES),
        .ELA_DUAL_COMPARES(ELA_DUAL_COMPARES), .ELA_USER1_DATA_ENS(ELA_USER1_DATA_ENS),
        .EIO_IN_WS(EIO_IN_WS), .EIO_OUT_WS(EIO_OUT_WS), .READBACK_RAM(READBACK_RAM),
        .AXI_MON_EN(0)
    ) u_hub (
        .tck(tck), .tdi(tdi), .tdo(tdo), .tdo_next(tdo_next), .capture(capture), .shift(shift),
        .update(update), .sel(sel), .tlr(tlr), .hub_por(hub_por), .ela_sample_clk(ela_sample_clk),
        .ela_sample_rst(ela_sample_rst), .ela_probe_in(ela_probe_in),
        .ela_trigger_in(ela_trigger_in), .ela_trigger_out(ela_trigger_out),
        .ela_armed_out(ela_armed_out), .eio_probe_in(eio_probe_in), .eio_probe_out(eio_probe_out),
        .axi_aclk(1'b0), .axi_aresetn(1'b1), .axi_awaddr(32'b0), .axi_awprot(3'b0),
        .axi_awvalid(1'b0), .axi_awready(1'b0), .axi_wdata(32'b0), .axi_wstrb(4'b0),
        .axi_wvalid(1'b0), .axi_wready(1'b0), .axi_bresp(2'b0), .axi_bvalid(1'b0),
        .axi_bready(1'b0), .axi_araddr(32'b0), .axi_arprot(3'b0), .axi_arvalid(1'b0),
        .axi_arready(1'b0), .axi_rdata(32'b0), .axi_rresp(2'b0), .axi_rvalid(1'b0),
        .axi_rready(1'b0), .axi_trigger_in(1'b0), .axi_trigger_out(), .axi_armed_out()
    );
endmodule

module fcapz_debug_multi_axi #(
    parameter NUM_ELAS = 2,
    parameter EIO_EN = 1,
    parameter NUM_EIOS = EIO_EN,
    parameter SAMPLE_W = 8,
    parameter DEPTH = 1024,
    parameter TRIG_STAGES = 1,
    parameter STOR_QUAL = 0,
    parameter INPUT_PIPE = 0,
    parameter NUM_CHANNELS = 1,
    parameter DECIM_EN = 0,
    parameter EXT_TRIG_EN = 0,
    parameter TIMESTAMP_W = 0,
    parameter NUM_SEGMENTS = 1,
    parameter PROBE_MUX_W = 0,
    parameter STARTUP_ARM = 0,
    parameter DEFAULT_TRIG_EXT = 0,
    parameter BURST_W = 256,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    // 1: the TAP's Test-Logic-Reset also resets the burst protocol.
    parameter TLR_RESET_EN = 0,
    parameter EIO_IN_W = 1,
    parameter EIO_OUT_W = 1,
    parameter ELA_PORT_COUNT = (NUM_ELAS > 0) ? NUM_ELAS : 1,
    // Per-slot overrides. The scalar parameters above remain the max/default
    // shape so existing instantiations can keep using one shared setting.
    parameter [ELA_PORT_COUNT*32-1:0] ELA_SAMPLE_WS = {ELA_PORT_COUNT{(SAMPLE_W + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DEPTHS = {ELA_PORT_COUNT{(DEPTH + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_BUILD_IDS = 0,
    parameter [ELA_PORT_COUNT*32-1:0] ELA_TRIG_STAGES = {ELA_PORT_COUNT{(TRIG_STAGES + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_STOR_QUALS = {ELA_PORT_COUNT{(STOR_QUAL + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_INPUT_PIPES = {ELA_PORT_COUNT{(INPUT_PIPE + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_NUM_CHANNELS = {ELA_PORT_COUNT{(NUM_CHANNELS + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DECIM_ENS = {ELA_PORT_COUNT{(DECIM_EN + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_EXT_TRIG_ENS = {ELA_PORT_COUNT{(EXT_TRIG_EN + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_TIMESTAMP_WS = {ELA_PORT_COUNT{(TIMESTAMP_W + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_NUM_SEGMENTS = {ELA_PORT_COUNT{(NUM_SEGMENTS + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_PROBE_MUX_WS = {ELA_PORT_COUNT{(PROBE_MUX_W + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_STARTUP_ARMS = {ELA_PORT_COUNT{(STARTUP_ARM + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DEFAULT_TRIG_EXTS = {ELA_PORT_COUNT{(DEFAULT_TRIG_EXT + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_REL_COMPARES = {ELA_PORT_COUNT{(REL_COMPARE + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_DUAL_COMPARES = {ELA_PORT_COUNT{(DUAL_COMPARE + 32'd0)}},
    parameter [ELA_PORT_COUNT*32-1:0] ELA_USER1_DATA_ENS = {ELA_PORT_COUNT{(USER1_DATA_EN + 32'd0)}},
    parameter [((NUM_EIOS > 0) ? NUM_EIOS : 1)*32-1:0] EIO_IN_WS =
        {((NUM_EIOS > 0) ? NUM_EIOS : 1){(EIO_IN_W + 32'd0)}},
    parameter [((NUM_EIOS > 0) ? NUM_EIOS : 1)*32-1:0] EIO_OUT_WS =
        {((NUM_EIOS > 0) ? NUM_EIOS : 1){(EIO_OUT_W + 32'd0)}},
    parameter READBACK_RAM = 1,  // fcapz_ela READBACK_RAM; 0 on iCE40 / Efinix

    parameter AXI_MON_EN = 0,
    parameter AXI_ADDR_W = 32,
    parameter AXI_DATA_W = 32,
    parameter AXI_MON_DEPTH = DEPTH,
    parameter AXI_MON_TIMESTAMP_W = TIMESTAMP_W,
    parameter AXI_MON_NUM_SEGMENTS = NUM_SEGMENTS,
    parameter AXI_MON_TRIG_STAGES = TRIG_STAGES,
    parameter AXI_MON_DECODE_EN = 0,
    parameter AXI_MON_USER1_DATA_EN = 1
) (
    // TAP signals (from the vendor's jtag_tap_<vendor>)
    input  wire tck,
    input  wire tdi,
    output wire tdo,
    // tdo at the next tck edge; only jtag_tap_ecp5 uses it
    output wire tdo_next,
    input  wire capture,
    input  wire shift,
    input  wire update,
    input  wire sel,
    input  wire tlr,
    // Power-on reset, active high; 0 where initial values are kept
    input  wire hub_por,

    input  wire [ELA_PORT_COUNT-1:0] ela_sample_clk,
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_rst,
    input  wire [ELA_PORT_COUNT*(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] ela_probe_in,
    input  wire [ELA_PORT_COUNT-1:0] ela_trigger_in,
    output wire [ELA_PORT_COUNT-1:0] ela_trigger_out,
    output wire [ELA_PORT_COUNT-1:0] ela_armed_out,
    input  wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_IN_W-1:0] eio_probe_in,
    output wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_OUT_W-1:0] eio_probe_out,

    // Optional passive AXI4-Lite tap.
    input  wire axi_aclk,
    input  wire axi_aresetn,
    input  wire [AXI_ADDR_W-1:0] axi_awaddr,
    input  wire [2:0] axi_awprot,
    input  wire axi_awvalid,
    input  wire axi_awready,
    input  wire [AXI_DATA_W-1:0] axi_wdata,
    input  wire [AXI_DATA_W / 8-1:0] axi_wstrb,
    input  wire axi_wvalid,
    input  wire axi_wready,
    input  wire [1:0] axi_bresp,
    input  wire axi_bvalid,
    input  wire axi_bready,
    input  wire [AXI_ADDR_W-1:0] axi_araddr,
    input  wire [2:0] axi_arprot,
    input  wire axi_arvalid,
    input  wire axi_arready,
    input  wire [AXI_DATA_W-1:0] axi_rdata,
    input  wire [1:0] axi_rresp,
    input  wire axi_rvalid,
    input  wire axi_rready,
    input  wire axi_trigger_in,
    output wire axi_trigger_out,
    output wire axi_armed_out
);

    localparam PTR_W = $clog2(DEPTH);
    localparam TS_W_SAFE = (TIMESTAMP_W > 0) ? TIMESTAMP_W : 1;
    localparam BURST_SEG_DEPTH = DEPTH / NUM_SEGMENTS;
    localparam HEADER_W = 160;

    wire por_rst, proto_rst, tlr_sync;
    wire [ELA_PORT_COUNT-1:0] sample_rst = ela_sample_rst | {ELA_PORT_COUNT{hub_por}};
    // Do not clock the core from the interface's reg_clk output: without -flatten,
    // yosys then chains two clock buffers on TCK and reads fail (issue 108).
    wire pipe_reg_rst;
    wire jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;

    wire [PTR_W-1:0] burst_rd_addr;
    wire burst_rd_active;
    wire [SAMPLE_W-1:0] burst_rd_data;
    wire [TS_W_SAFE-1:0] burst_rd_ts_data;
    wire burst_start;
    wire burst_timestamp;
    wire [PTR_W-1:0] burst_start_ptr;
    wire [HEADER_W-1:0] burst_header;
    // Zero-extended to the scan; BURST_W is 256 (checked below).
    wire [BURST_W-1:0] pipe_header = burst_header;

    // The host shifts 256-bit burst scans (Transport.BURST_DR_BITS).
    initial begin
        if (BURST_W != 256) begin
            $error("fcapz_debug_multi: BURST_W %0d is not 256, the host burst scan width",
                   BURST_W);
        end
    end

    fcapz_hub_reset #(
        .TLR_RESET_EN(TLR_RESET_EN)
    ) u_hub_reset (
        .tck(tck),
        .any_sample_rst((|sample_rst) | ((AXI_MON_EN != 0) & ~axi_aresetn)),
        .hub_por(hub_por),
        .tlr(tlr),
        .por_rst(por_rst),
        .proto_rst(proto_rst),
        .tlr_sync(tlr_sync)
    );

    jtag_pipe_iface #(
        .SAMPLE_W(SAMPLE_W),
        .TIMESTAMP_W(TIMESTAMP_W),
        .DEPTH(DEPTH),
        .BURST_W(BURST_W),
        .SEG_DEPTH(BURST_SEG_DEPTH),
        .BURST_PTR_ADDR(16'h002C),
        .HEADER_EN(1)
    ) u_pipe (
        .arst(proto_rst),
        .tck(tck), .tdi(tdi), .tdo(tdo), .tdo_next(tdo_next),
        .capture(capture), .shift_en(shift),
        .update(update), .sel(sel),
        .reg_clk(), .reg_rst(pipe_reg_rst),
        .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
        .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
        .reg_rdata(jtag_rdata),
        .mem_addr(burst_rd_addr),
        .mem_active(burst_rd_active),
        .sample_data(burst_rd_data),
        .timestamp_data(burst_rd_ts_data),
        .burst_start(burst_start),
        .burst_timestamp(burst_timestamp),
        .burst_ptr_in(burst_start_ptr),
        .burst_header(pipe_header)
    );

    fcapz_debug_multi_axi_core #(
        .NUM_ELAS(NUM_ELAS), .EIO_EN(EIO_EN), .NUM_EIOS(NUM_EIOS),
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
        .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
        .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS),
        .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS),
        .PROBE_MUX_W(PROBE_MUX_W), .STARTUP_ARM(STARTUP_ARM),
        .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .BURST_EN(1),
        .REL_COMPARE(REL_COMPARE), .DUAL_COMPARE(DUAL_COMPARE),
        .USER1_DATA_EN(USER1_DATA_EN),
        .HEADER_EN(1), .TLR_RESET_EN(TLR_RESET_EN),
        .EIO_IN_W(EIO_IN_W), .EIO_OUT_W(EIO_OUT_W),
        .ELA_PORT_COUNT(ELA_PORT_COUNT),
        .ELA_SAMPLE_WS(ELA_SAMPLE_WS), .ELA_DEPTHS(ELA_DEPTHS), .ELA_BUILD_IDS(ELA_BUILD_IDS),
        .ELA_TRIG_STAGES(ELA_TRIG_STAGES), .ELA_STOR_QUALS(ELA_STOR_QUALS),
        .ELA_INPUT_PIPES(ELA_INPUT_PIPES), .ELA_NUM_CHANNELS(ELA_NUM_CHANNELS),
        .ELA_DECIM_ENS(ELA_DECIM_ENS), .ELA_EXT_TRIG_ENS(ELA_EXT_TRIG_ENS),
        .ELA_TIMESTAMP_WS(ELA_TIMESTAMP_WS), .ELA_NUM_SEGMENTS(ELA_NUM_SEGMENTS),
        .ELA_PROBE_MUX_WS(ELA_PROBE_MUX_WS), .ELA_STARTUP_ARMS(ELA_STARTUP_ARMS),
        .ELA_DEFAULT_TRIG_EXTS(ELA_DEFAULT_TRIG_EXTS),
        .ELA_REL_COMPARES(ELA_REL_COMPARES), .ELA_DUAL_COMPARES(ELA_DUAL_COMPARES),
        .ELA_USER1_DATA_ENS(ELA_USER1_DATA_ENS), .READBACK_RAM(READBACK_RAM),
        .EIO_IN_WS(EIO_IN_WS), .EIO_OUT_WS(EIO_OUT_WS),
        .AXI_MON_EN(AXI_MON_EN), .AXI_ADDR_W(AXI_ADDR_W),
        .AXI_DATA_W(AXI_DATA_W), .AXI_MON_DEPTH(AXI_MON_DEPTH),
        .AXI_MON_TIMESTAMP_W(AXI_MON_TIMESTAMP_W), .AXI_MON_NUM_SEGMENTS(AXI_MON_NUM_SEGMENTS),
        .AXI_MON_TRIG_STAGES(AXI_MON_TRIG_STAGES), .AXI_MON_DECODE_EN(AXI_MON_DECODE_EN),
        .AXI_MON_USER1_DATA_EN(AXI_MON_USER1_DATA_EN)
    ) u_core (
        .ela_sample_clk(ela_sample_clk),
        .ela_sample_rst(sample_rst),
        .ela_probe_in(ela_probe_in),
        .ela_trigger_in(ela_trigger_in),
        .ela_trigger_out(ela_trigger_out),
        .ela_armed_out(ela_armed_out),
        .eio_probe_in(eio_probe_in),
        .eio_probe_out(eio_probe_out),
        .jtag_clk(tck),
        .jtag_rst(por_rst),
        .proto_rst(proto_rst),
        .tlr(tlr_sync),
        .jtag_wr_en(jtag_wr_en),
        .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr),
        .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_addr(burst_rd_addr),
        .burst_rd_active(burst_rd_active),
        .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start),
        .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr),
        .burst_header(burst_header),
        .axi_aclk(axi_aclk), .axi_aresetn(axi_aresetn & ~hub_por),
        .axi_awaddr(axi_awaddr), .axi_awprot(axi_awprot),
        .axi_awvalid(axi_awvalid), .axi_awready(axi_awready),
        .axi_wdata(axi_wdata), .axi_wstrb(axi_wstrb),
        .axi_wvalid(axi_wvalid), .axi_wready(axi_wready),
        .axi_bresp(axi_bresp), .axi_bvalid(axi_bvalid),
        .axi_bready(axi_bready), .axi_araddr(axi_araddr),
        .axi_arprot(axi_arprot), .axi_arvalid(axi_arvalid),
        .axi_arready(axi_arready), .axi_rdata(axi_rdata),
        .axi_rresp(axi_rresp), .axi_rvalid(axi_rvalid),
        .axi_rready(axi_rready), .axi_trigger_in(axi_trigger_in),
        .axi_trigger_out(axi_trigger_out), .axi_armed_out(axi_armed_out)
    );

endmodule

`endif
