// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - www.bard0.com - <hello@bard0.com>


`ifndef FCAPZ_DEBUG_MULTI_CORE_V
`define FCAPZ_DEBUG_MULTI_CORE_V
`timescale 1ns/1ps

`include "fcapz_version.vh"

// Vendor-free body of the mixed debug wrapper: the core manager and its
// ELA, EIO and AXI monitor slots behind one register bus plus one burst-read bus.
// Slot order is ELAs, then EIOs, then the optional AXI monitor.
//
// Driven by a JTAG adapter: fcapz_debug_multi_axi (jtag_pipe_iface, register and
// burst on one chain) for the vendors whose TAP wrapper has the standard
// tck/tdi/tdo/capture/shift/update/sel shape, or a register-only adapter
// with BURST_EN=0. jtag_clk/jtag_rst come from the adapter, already
// conditioned; the burst bus is read synchronously on jtag_clk.
//
// jtag_rst is the hub's power-up reset (fcapz_hub_reset): it resets the
// manager and the EIOs.  Each ELA is reset in its own domain instead, by its
// sample reset or by MGR_CTRL, with the sample side and the register side
// together: resetting only one side of an ELA's arm/reset toggles leaves the
// other side's copy behind, which reads as a phantom arm or reset.

// ELA/EIO hub with the original Verilog interface.
// Use fcapz_debug_multi_axi_core to wire an AXI monitor.
module fcapz_debug_multi_core #(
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
    // 0 for an adapter with no burst path: no slot then advertises burst in
    // its descriptor, so the host reads captures through the register window.
    parameter BURST_EN = 1,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    // The adapter loads burst_header into each burst's priming scan.
    parameter HEADER_EN = 0,
    // The adapter's proto_rst includes the TAP's Test-Logic-Reset.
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
    parameter READBACK_RAM = 1,     // fcapz_ela READBACK_RAM; 0 on iCE40 / Efinix
    parameter [ELA_PORT_COUNT*32-1:0] ELA_BUILD_IDS = 0,
    parameter SYNC_SAMPLE_RST = 0,  // synchronize board reset release in this slot
    // fcapz_ela SEAM_RD_PIPE for every ELA: DATA window reads answer one
    // register-bus cycle later.  For a fast register bus that can wait
    // (fcapz_udp_reg_iface with RD_WAIT=3), never for a JTAG front end.
    parameter SEAM_RD_PIPE = 0
) (
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_clk,
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_rst,
    input  wire [ELA_PORT_COUNT*(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] ela_probe_in,
    input  wire [ELA_PORT_COUNT-1:0] ela_trigger_in,
    output wire [ELA_PORT_COUNT-1:0] ela_trigger_out,
    output wire [ELA_PORT_COUNT-1:0] ela_armed_out,
    input  wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_IN_W-1:0] eio_probe_in,
    output wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_OUT_W-1:0] eio_probe_out,

    // Register bus from the JTAG adapter
    input  wire        jtag_clk,
    input  wire        jtag_rst,
    // Burst protocol reset: the adapter's own reset (tie to jtag_rst without one)
    input  wire        proto_rst,
    // TAP in Test-Logic-Reset, synchronised to jtag_clk (0 if unknown); counted
    input  wire        tlr,
    input  wire        jtag_wr_en,
    input  wire        jtag_rd_en,
    input  wire [15:0] jtag_addr,
    input  wire [31:0] jtag_wdata,
    output wire [31:0] jtag_rdata,

    // Burst-read bus from the JTAG adapter (tie burst_rd_active low without one)
    input  wire [$clog2(DEPTH)-1:0] burst_rd_addr,
    input  wire                     burst_rd_active,
    output wire [SAMPLE_W-1:0]      burst_rd_data,
    output wire [((TIMESTAMP_W > 0) ? TIMESTAMP_W : 1)-1:0] burst_rd_ts_data,
    output wire                     burst_start,
    output wire                     burst_timestamp,
    output wire [$clog2(DEPTH)-1:0] burst_start_ptr,
    output wire [159:0]             burst_header
);
    fcapz_debug_multi_axi_core #(
        .NUM_ELAS(NUM_ELAS), .EIO_EN(EIO_EN), .NUM_EIOS(NUM_EIOS), .SAMPLE_W(SAMPLE_W),
        .DEPTH(DEPTH), .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL), .INPUT_PIPE(INPUT_PIPE),
        .NUM_CHANNELS(NUM_CHANNELS), .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS), .PROBE_MUX_W(PROBE_MUX_W),
        .STARTUP_ARM(STARTUP_ARM), .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .BURST_EN(BURST_EN),
        .REL_COMPARE(REL_COMPARE), .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN),
        .HEADER_EN(HEADER_EN), .TLR_RESET_EN(TLR_RESET_EN), .EIO_IN_W(EIO_IN_W),
        .EIO_OUT_W(EIO_OUT_W), .ELA_PORT_COUNT(ELA_PORT_COUNT), .ELA_SAMPLE_WS(ELA_SAMPLE_WS),
        .ELA_DEPTHS(ELA_DEPTHS), .ELA_TRIG_STAGES(ELA_TRIG_STAGES),
        .ELA_STOR_QUALS(ELA_STOR_QUALS), .ELA_INPUT_PIPES(ELA_INPUT_PIPES),
        .ELA_NUM_CHANNELS(ELA_NUM_CHANNELS), .ELA_DECIM_ENS(ELA_DECIM_ENS),
        .ELA_EXT_TRIG_ENS(ELA_EXT_TRIG_ENS), .ELA_TIMESTAMP_WS(ELA_TIMESTAMP_WS),
        .ELA_NUM_SEGMENTS(ELA_NUM_SEGMENTS), .ELA_PROBE_MUX_WS(ELA_PROBE_MUX_WS),
        .ELA_STARTUP_ARMS(ELA_STARTUP_ARMS), .ELA_DEFAULT_TRIG_EXTS(ELA_DEFAULT_TRIG_EXTS),
        .ELA_REL_COMPARES(ELA_REL_COMPARES), .ELA_DUAL_COMPARES(ELA_DUAL_COMPARES),
        .ELA_USER1_DATA_ENS(ELA_USER1_DATA_ENS), .EIO_IN_WS(EIO_IN_WS), .EIO_OUT_WS(EIO_OUT_WS),
        .READBACK_RAM(READBACK_RAM), .ELA_BUILD_IDS(ELA_BUILD_IDS),
        .SYNC_SAMPLE_RST(SYNC_SAMPLE_RST), .SEAM_RD_PIPE(SEAM_RD_PIPE), .AXI_MON_EN(0)
    ) u_hub (
        .ela_sample_clk(ela_sample_clk), .ela_sample_rst(ela_sample_rst),
        .ela_probe_in(ela_probe_in), .ela_trigger_in(ela_trigger_in),
        .ela_trigger_out(ela_trigger_out), .ela_armed_out(ela_armed_out),
        .eio_probe_in(eio_probe_in), .eio_probe_out(eio_probe_out), .jtag_clk(jtag_clk),
        .jtag_rst(jtag_rst), .proto_rst(proto_rst), .tlr(tlr), .jtag_wr_en(jtag_wr_en),
        .jtag_rd_en(jtag_rd_en), .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata), .burst_rd_addr(burst_rd_addr), .burst_rd_active(burst_rd_active),
        .burst_rd_data(burst_rd_data), .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start), .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr), .burst_header(burst_header), .axi_aclk(1'b0),
        .axi_aresetn(1'b1), .axi_awaddr(32'b0), .axi_awprot(3'b0), .axi_awvalid(1'b0),
        .axi_awready(1'b0), .axi_wdata(32'b0), .axi_wstrb(4'b0), .axi_wvalid(1'b0),
        .axi_wready(1'b0), .axi_bresp(2'b0), .axi_bvalid(1'b0), .axi_bready(1'b0),
        .axi_araddr(32'b0), .axi_arprot(3'b0), .axi_arvalid(1'b0), .axi_arready(1'b0),
        .axi_rdata(32'b0), .axi_rresp(2'b0), .axi_rvalid(1'b0), .axi_rready(1'b0),
        .axi_trigger_in(1'b0), .axi_trigger_out(), .axi_armed_out()
    );
endmodule

module fcapz_debug_multi_axi_core #(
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
    // 0 for an adapter with no burst path: no slot then advertises burst in
    // its descriptor, so the host reads captures through the register window.
    parameter BURST_EN = 1,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    // The adapter loads burst_header into each burst's priming scan.
    parameter HEADER_EN = 0,
    // The adapter's proto_rst includes the TAP's Test-Logic-Reset.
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
    parameter [ELA_PORT_COUNT*32-1:0] ELA_BUILD_IDS = 0,
    parameter SYNC_SAMPLE_RST = 0,
    parameter AXI_MON_EN = 0,
    parameter AXI_ADDR_W = 32,
    parameter AXI_DATA_W = 32,
    parameter AXI_MON_DEPTH = DEPTH,
    parameter AXI_MON_TIMESTAMP_W = TIMESTAMP_W,
    parameter AXI_MON_NUM_SEGMENTS = NUM_SEGMENTS,
    parameter AXI_MON_TRIG_STAGES = TRIG_STAGES,
    parameter AXI_MON_DECODE_EN = 0,
    parameter AXI_MON_USER1_DATA_EN = 1,
    parameter SEAM_RD_PIPE = 0      // fcapz_ela SEAM_RD_PIPE for every ELA (last: keeps
                                    // positional overrides of the others as they were)
) (
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_clk,
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_rst,
    input  wire [ELA_PORT_COUNT*(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] ela_probe_in,
    input  wire [ELA_PORT_COUNT-1:0] ela_trigger_in,
    output wire [ELA_PORT_COUNT-1:0] ela_trigger_out,
    output wire [ELA_PORT_COUNT-1:0] ela_armed_out,
    input  wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_IN_W-1:0] eio_probe_in,
    output wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_OUT_W-1:0] eio_probe_out,

    // Register bus from the JTAG adapter
    input  wire        jtag_clk,
    input  wire        jtag_rst,
    // Burst protocol reset: the adapter's own reset (tie to jtag_rst without one)
    input  wire        proto_rst,
    // TAP in Test-Logic-Reset, synchronised to jtag_clk (0 if unknown); counted
    input  wire        tlr,
    input  wire        jtag_wr_en,
    input  wire        jtag_rd_en,
    input  wire [15:0] jtag_addr,
    input  wire [31:0] jtag_wdata,
    output wire [31:0] jtag_rdata,

    // Burst-read bus from the JTAG adapter (tie burst_rd_active low without one)
    input  wire [$clog2(DEPTH)-1:0] burst_rd_addr,
    input  wire                     burst_rd_active,
    output wire [SAMPLE_W-1:0]      burst_rd_data,
    output wire [((TIMESTAMP_W > 0) ? TIMESTAMP_W : 1)-1:0] burst_rd_ts_data,
    output wire                     burst_start,
    output wire                     burst_timestamp,
    output wire [$clog2(DEPTH)-1:0] burst_start_ptr,
    output wire [159:0]             burst_header,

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

    localparam EIO_COUNT = (NUM_EIOS > 0) ? NUM_EIOS : 0;
    localparam EIO_PORT_COUNT = (NUM_EIOS > 0) ? NUM_EIOS : 1;
    localparam AXI_SLOT = NUM_ELAS + EIO_COUNT;
    localparam NUM_SLOTS = AXI_SLOT + (AXI_MON_EN != 0);
    localparam AXI_SAMPLE_W = 2*AXI_ADDR_W + 2*AXI_DATA_W + AXI_DATA_W/8 + 20
                             + ((AXI_MON_DECODE_EN != 0) ? 8 : 0);
    localparam AXI_HAS_BURST = (BURST_EN != 0) && (AXI_SAMPLE_W == SAMPLE_W)
        && (AXI_MON_DEPTH == DEPTH) && (AXI_MON_TIMESTAMP_W == TIMESTAMP_W)
        && (AXI_MON_NUM_SEGMENTS == NUM_SEGMENTS);
    localparam PTR_W = $clog2(DEPTH);
    localparam TS_W_SAFE = (TIMESTAMP_W > 0) ? TIMESTAMP_W : 1;
    localparam PROBE_W = (PROBE_MUX_W > 0) ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS;
    localparam EIO_SLOT_BASE = NUM_ELAS;
    function [NUM_SLOTS*16-1:0] make_slot_core_ids;
        input integer unused;
        integer idx;
        begin
            make_slot_core_ids = {NUM_SLOTS{16'h0000}};
            for (idx = 0; idx < NUM_ELAS; idx = idx + 1)
                make_slot_core_ids[idx*16 +: 16] = `FCAPZ_ELA_CORE_ID;
            for (idx = 0; idx < EIO_COUNT; idx = idx + 1)
                make_slot_core_ids[(EIO_SLOT_BASE + idx)*16 +: 16] = `FCAPZ_EIO_CORE_ID;
            // When present, the AXI monitor is the highest allocated slot.
            if (AXI_MON_EN != 0)
                make_slot_core_ids[NUM_SLOTS*16-1 -: 16] = `FCAPZ_AXIMON_CORE_ID;
        end
    endfunction

    localparam [NUM_SLOTS*16-1:0] SLOT_CORE_IDS = make_slot_core_ids(0);

    function integer ela_param32;
        input [ELA_PORT_COUNT*32-1:0] values;
        input integer idx;
        begin
            ela_param32 = values[idx*32 +: 32];
        end
    endfunction

    function integer eio_param32;
        input [EIO_PORT_COUNT*32-1:0] values;
        input integer idx;
        begin
            eio_param32 = values[idx*32 +: 32];
        end
    endfunction

    // A slot bursts only when its geometry matches the shared burst engine's.
    function [NUM_SLOTS-1:0] make_slot_has_burst;
        input integer unused;
        integer idx;
        begin
            make_slot_has_burst = {NUM_SLOTS{1'b0}};
            for (idx = 0; idx < NUM_ELAS; idx = idx + 1) begin
                make_slot_has_burst[idx] =
                    (BURST_EN != 0) &&
                    (ela_param32(ELA_SAMPLE_WS, idx) == SAMPLE_W) &&
                    (ela_param32(ELA_DEPTHS, idx) == DEPTH) &&
                    (ela_param32(ELA_TIMESTAMP_WS, idx) == TIMESTAMP_W) &&
                    (ela_param32(ELA_NUM_SEGMENTS, idx) == NUM_SEGMENTS);
            end
            if (AXI_MON_EN != 0)
                make_slot_has_burst[NUM_SLOTS-1] = AXI_HAS_BURST;
        end
    endfunction

    localparam [NUM_SLOTS-1:0] SLOT_HAS_BURST = make_slot_has_burst(0);

    wire [NUM_SLOTS-1:0] slot_wr_en;
    wire [NUM_SLOTS-1:0] slot_rd_en;
    wire [NUM_SLOTS*16-1:0] slot_addr;
    wire [NUM_SLOTS*32-1:0] slot_wdata;
    wire [NUM_SLOTS*32-1:0] slot_rdata;
    wire [NUM_SLOTS*PTR_W-1:0] slot_burst_rd_addr;
    wire [NUM_SLOTS-1:0] slot_burst_rd_active;
    wire [NUM_SLOTS*SAMPLE_W-1:0] slot_burst_rd_data;
    wire [NUM_SLOTS*TS_W_SAFE-1:0] slot_burst_rd_ts_data;
    wire [NUM_SLOTS-1:0] slot_burst_start;
    wire [NUM_SLOTS-1:0] slot_burst_timestamp;
    wire [NUM_SLOTS*PTR_W-1:0] slot_burst_start_ptr;
    wire [NUM_SLOTS-1:0] slot_rst;
    wire [NUM_SLOTS-1:0] slot_rst_req;

    fcapz_core_manager #(
        .NUM_SLOTS(NUM_SLOTS),
        .SAMPLE_W(SAMPLE_W),
        .TIMESTAMP_W(TIMESTAMP_W),
        .DEPTH(DEPTH),
        .SLOT_CORE_IDS(SLOT_CORE_IDS),
        .SLOT_HAS_BURST(SLOT_HAS_BURST),
        .HEADER_EN(HEADER_EN),
        .TLR_RESET_EN(TLR_RESET_EN)
    ) u_manager (
        .jtag_clk(jtag_clk),
        .jtag_rst(jtag_rst),
        .proto_rst(proto_rst),
        .tlr(tlr),
        .jtag_wr_en(jtag_wr_en),
        .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr),
        .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .slot_wr_en(slot_wr_en),
        .slot_rd_en(slot_rd_en),
        .slot_addr(slot_addr),
        .slot_wdata(slot_wdata),
        .slot_rdata(slot_rdata),
        .slot_rst(slot_rst),
        .slot_rst_req(slot_rst_req),
        .burst_rd_addr(burst_rd_addr),
        .burst_rd_active(burst_rd_active),
        .slot_burst_rd_addr(slot_burst_rd_addr),
        .slot_burst_rd_active(slot_burst_rd_active),
        .slot_burst_rd_data(slot_burst_rd_data),
        .slot_burst_rd_ts_data(slot_burst_rd_ts_data),
        .slot_burst_start(slot_burst_start),
        .slot_burst_timestamp(slot_burst_timestamp),
        .slot_burst_start_ptr(slot_burst_start_ptr),
        .burst_rd_data(burst_rd_data),
        .burst_rd_ts_data(burst_rd_ts_data),
        .burst_start(burst_start),
        .burst_timestamp(burst_timestamp),
        .burst_start_ptr(burst_start_ptr),
        .burst_header(burst_header)
    );

    genvar i;
    generate
        for (i = 0; i < NUM_ELAS; i = i + 1) begin : g_elas
            localparam integer ELA_SAMPLE_W = ela_param32(ELA_SAMPLE_WS, i);
            localparam integer ELA_DEPTH = ela_param32(ELA_DEPTHS, i);
            localparam integer ELA_TRIG_STAGES_I = ela_param32(ELA_TRIG_STAGES, i);
            localparam integer ELA_STOR_QUAL = ela_param32(ELA_STOR_QUALS, i);
            localparam integer ELA_INPUT_PIPE = ela_param32(ELA_INPUT_PIPES, i);
            localparam integer ELA_NUM_CHANNELS_I = ela_param32(ELA_NUM_CHANNELS, i);
            localparam integer ELA_DECIM_EN = ela_param32(ELA_DECIM_ENS, i);
            localparam integer ELA_EXT_TRIG_EN = ela_param32(ELA_EXT_TRIG_ENS, i);
            localparam integer ELA_TIMESTAMP_W = ela_param32(ELA_TIMESTAMP_WS, i);
            localparam integer ELA_NUM_SEGMENTS_I = ela_param32(ELA_NUM_SEGMENTS, i);
            localparam integer ELA_PROBE_MUX_W = ela_param32(ELA_PROBE_MUX_WS, i);
            localparam integer ELA_STARTUP_ARM = ela_param32(ELA_STARTUP_ARMS, i);
            localparam integer ELA_DEFAULT_TRIG_EXT = ela_param32(ELA_DEFAULT_TRIG_EXTS, i);
            localparam integer ELA_REL_COMPARE = ela_param32(ELA_REL_COMPARES, i);
            localparam integer ELA_DUAL_COMPARE = ela_param32(ELA_DUAL_COMPARES, i);
            localparam integer ELA_USER1_DATA_EN = ela_param32(ELA_USER1_DATA_ENS, i);
            localparam integer ELA_PROBE_W =
                (ELA_PROBE_MUX_W > 0) ? ELA_PROBE_MUX_W : ELA_SAMPLE_W*ELA_NUM_CHANNELS_I;
            localparam integer ELA_PTR_W = $clog2(ELA_DEPTH);
            localparam integer ELA_TS_W_SAFE = (ELA_TIMESTAMP_W > 0) ? ELA_TIMESTAMP_W : 1;
            wire [ELA_SAMPLE_W-1:0] ela_burst_rd_data;
            wire [ELA_TS_W_SAFE-1:0] ela_burst_rd_ts_data;
            wire [ELA_PTR_W-1:0] ela_burst_start_ptr;
            wire ela_rst;
            wire ela_jtag_rst;
            wire ela_reset = SYNC_SAMPLE_RST ? ela_rst : (ela_sample_rst[i] | ela_rst);

            initial begin
                if (ELA_PROBE_W > PROBE_W) begin
                    $error("fcapz_debug_multi: ELA %0d probe width %0d exceeds scalar slot width %0d",
                           i, ELA_PROBE_W, PROBE_W);
                end
                if (ELA_SAMPLE_W > SAMPLE_W) begin
                    $error("fcapz_debug_multi: ELA %0d SAMPLE_W %0d exceeds scalar SAMPLE_W %0d",
                           i, ELA_SAMPLE_W, SAMPLE_W);
                end
                if (ELA_TS_W_SAFE > TS_W_SAFE) begin
                    $error("fcapz_debug_multi: ELA %0d TIMESTAMP_W %0d exceeds scalar TIMESTAMP_W %0d",
                           i, ELA_TIMESTAMP_W, TIMESTAMP_W);
                end
                if (ELA_PTR_W > PTR_W) begin
                    $error("fcapz_debug_multi: ELA %0d DEPTH %0d exceeds scalar DEPTH %0d",
                           i, ELA_DEPTH, DEPTH);
                end
                // Without burst the capture is read only through the register
                // window (paged with DATA_OFFSET past the manager's 0xF000),
                // which must exist.
                if (!SLOT_HAS_BURST[i] && ELA_USER1_DATA_EN == 0) begin
                    $error("fcapz_debug_multi: ELA %0d has no burst and USER1_DATA_EN=0, so its capture cannot be read",
                           i);
                end
            end

            // The slot request always waits for the sample clock to release.
            // An opt-in board reset shares this synchronizer for the same behavior.
            reset_sync u_soft_rst (
                .clk(ela_sample_clk[i]),
                .arst(slot_rst_req[i] | (SYNC_SAMPLE_RST && ela_sample_rst[i])),
                .srst(ela_rst)
            );
            // The register side follows the sample side, as in a standalone
            // ELA wrapper.
            reset_sync u_jtag_rst (
                .clk(jtag_clk),
                .arst(ela_reset),
                .srst(ela_jtag_rst)
            );
            assign slot_rst[i] = ela_jtag_rst;

            fcapz_ela #(
                .BUILD_ID(ELA_BUILD_IDS[i*32 +: 32]),
                .SAMPLE_W(ELA_SAMPLE_W),
                .DEPTH(ELA_DEPTH),
                .TRIG_STAGES(ELA_TRIG_STAGES_I),
                .STOR_QUAL(ELA_STOR_QUAL),
                .INPUT_PIPE(ELA_INPUT_PIPE),
                .NUM_CHANNELS(ELA_NUM_CHANNELS_I),
                .DECIM_EN(ELA_DECIM_EN),
                .EXT_TRIG_EN(ELA_EXT_TRIG_EN),
                .TIMESTAMP_W(ELA_TIMESTAMP_W),
                .NUM_SEGMENTS(ELA_NUM_SEGMENTS_I),
                .PROBE_MUX_W(ELA_PROBE_MUX_W),
                .STARTUP_ARM(ELA_STARTUP_ARM),
                .DEFAULT_TRIG_EXT(ELA_DEFAULT_TRIG_EXT),
                .REL_COMPARE(ELA_REL_COMPARE),
                .DUAL_COMPARE(ELA_DUAL_COMPARE),
                .USER1_DATA_EN(ELA_USER1_DATA_EN),
                .READBACK_RAM(READBACK_RAM),
                .SEAM_RD_PIPE(SEAM_RD_PIPE)
            ) u_ela (
                .sample_clk(ela_sample_clk[i]),
                .sample_rst(ela_reset),
                .probe_in(ela_probe_in[i*PROBE_W +: ELA_PROBE_W]),
                .trigger_in(ela_trigger_in[i]),
                .trigger_out(ela_trigger_out[i]),
                .armed_out(ela_armed_out[i]),
                .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
                .jtag_clk(jtag_clk),
                .jtag_rst(ela_jtag_rst),
                .jtag_wr_en(slot_wr_en[i]),
                .jtag_rd_en(slot_rd_en[i]),
                .jtag_addr(slot_addr[i*16 +: 16]),
                .jtag_wdata(slot_wdata[i*32 +: 32]),
                .jtag_rdata(slot_rdata[i*32 +: 32]),
                .burst_rd_active(slot_burst_rd_active[i]),
                .burst_rd_addr(slot_burst_rd_addr[i*PTR_W +: ELA_PTR_W]),
                .burst_rd_data(ela_burst_rd_data),
                .burst_rd_ts_data(ela_burst_rd_ts_data),
                .burst_start(slot_burst_start[i]),
                .burst_timestamp(slot_burst_timestamp[i]),
                .burst_start_ptr(ela_burst_start_ptr),
                .done_out()
            );

            if (ELA_SAMPLE_W < SAMPLE_W) begin : g_data_pad
                assign slot_burst_rd_data[i*SAMPLE_W +: SAMPLE_W] =
                    {{(SAMPLE_W-ELA_SAMPLE_W){1'b0}}, ela_burst_rd_data};
            end else begin : g_data_no_pad
                assign slot_burst_rd_data[i*SAMPLE_W +: SAMPLE_W] = ela_burst_rd_data[SAMPLE_W-1:0];
            end

            if (ELA_TS_W_SAFE < TS_W_SAFE) begin : g_ts_pad
                assign slot_burst_rd_ts_data[i*TS_W_SAFE +: TS_W_SAFE] =
                    {{(TS_W_SAFE-ELA_TS_W_SAFE){1'b0}}, ela_burst_rd_ts_data};
            end else begin : g_ts_no_pad
                assign slot_burst_rd_ts_data[i*TS_W_SAFE +: TS_W_SAFE] = ela_burst_rd_ts_data[TS_W_SAFE-1:0];
            end

            if (ELA_PTR_W < PTR_W) begin : g_ptr_pad
                assign slot_burst_start_ptr[i*PTR_W +: PTR_W] =
                    {{(PTR_W-ELA_PTR_W){1'b0}}, ela_burst_start_ptr};
            end else begin : g_ptr_no_pad
                assign slot_burst_start_ptr[i*PTR_W +: PTR_W] = ela_burst_start_ptr[PTR_W-1:0];
            end
        end

        if (AXI_MON_EN != 0) begin : g_axi_mon
            localparam AXI_PTR_W = $clog2(AXI_MON_DEPTH);
            localparam AXI_TS_W = (AXI_MON_TIMESTAMP_W > 0) ? AXI_MON_TIMESTAMP_W : 1;
            wire axi_soft_rst, axi_rst, axi_jtag_rst;
            wire [AXI_PTR_W-1:0] mon_rd_addr, mon_start_ptr;
            wire [AXI_SAMPLE_W-1:0] mon_rd_data;
            wire [AXI_TS_W-1:0] mon_rd_ts_data;
            wire mon_start, mon_timestamp;

            initial begin
                if (!AXI_HAS_BURST && AXI_MON_USER1_DATA_EN == 0)
                    $error("fcapz_debug_multi: AXI monitor has no burst and AXI_MON_USER1_DATA_EN=0");
            end

            reset_sync u_soft_rst (
                .clk(axi_aclk),
                .arst(slot_rst_req[AXI_SLOT] | (SYNC_SAMPLE_RST && ~axi_aresetn)),
                .srst(axi_soft_rst)
            );
            assign axi_rst = SYNC_SAMPLE_RST ? axi_soft_rst : (~axi_aresetn | axi_soft_rst);
            reset_sync u_jtag_rst (
                .clk(jtag_clk), .arst(axi_rst), .srst(axi_jtag_rst)
            );
            assign slot_rst[AXI_SLOT] = axi_jtag_rst;

            fcapz_axi_mon #(
                .ADDR_W(AXI_ADDR_W), .DATA_W(AXI_DATA_W),
                .DEPTH(AXI_MON_DEPTH), .TRIG_STAGES(AXI_MON_TRIG_STAGES),
                .NUM_SEGMENTS(AXI_MON_NUM_SEGMENTS), .TIMESTAMP_W(AXI_MON_TIMESTAMP_W),
                .EXT_TRIG_EN(EXT_TRIG_EN), .DECODE_EN(AXI_MON_DECODE_EN),
                .USER1_DATA_EN(AXI_MON_USER1_DATA_EN), .READBACK_RAM(READBACK_RAM),
                .SEAM_RD_PIPE(SEAM_RD_PIPE)
            ) u_mon (
                .ACLK(axi_aclk), .ARESETN(~axi_rst),
                .AWADDR(axi_awaddr), .AWPROT(axi_awprot),
                .AWVALID(axi_awvalid), .AWREADY(axi_awready),
                .WDATA(axi_wdata), .WSTRB(axi_wstrb),
                .WVALID(axi_wvalid), .WREADY(axi_wready),
                .BRESP(axi_bresp), .BVALID(axi_bvalid), .BREADY(axi_bready),
                .ARADDR(axi_araddr), .ARPROT(axi_arprot),
                .ARVALID(axi_arvalid), .ARREADY(axi_arready),
                .RDATA(axi_rdata), .RRESP(axi_rresp), .RVALID(axi_rvalid), .RREADY(axi_rready),
                .trigger_in(axi_trigger_in), .trigger_out(axi_trigger_out), .armed_out(axi_armed_out),
                .jtag_clk(jtag_clk), .jtag_rst(axi_jtag_rst),
                .jtag_wr_en(slot_wr_en[AXI_SLOT]), .jtag_rd_en(slot_rd_en[AXI_SLOT]),
                .jtag_addr(slot_addr[AXI_SLOT*16 +: 16]),
                .jtag_wdata(slot_wdata[AXI_SLOT*32 +: 32]),
                .jtag_rdata(slot_rdata[AXI_SLOT*32 +: 32]),
                .burst_rd_active(slot_burst_rd_active[AXI_SLOT]), .burst_rd_addr(mon_rd_addr),
                .burst_rd_data(mon_rd_data), .burst_rd_ts_data(mon_rd_ts_data),
                .burst_start(mon_start), .burst_timestamp(mon_timestamp),
                .burst_start_ptr(mon_start_ptr)
            );

            if (AXI_HAS_BURST) begin : g_burst
                assign mon_rd_addr = slot_burst_rd_addr[AXI_SLOT*PTR_W +: PTR_W];
                assign slot_burst_rd_data[AXI_SLOT*SAMPLE_W +: SAMPLE_W] = mon_rd_data;
                assign slot_burst_rd_ts_data[AXI_SLOT*TS_W_SAFE +: TS_W_SAFE] = mon_rd_ts_data;
                assign slot_burst_start[AXI_SLOT] = mon_start;
                assign slot_burst_timestamp[AXI_SLOT] = mon_timestamp;
                assign slot_burst_start_ptr[AXI_SLOT*PTR_W +: PTR_W] = mon_start_ptr;
            end else begin : g_register_only
                assign mon_rd_addr = {AXI_PTR_W{1'b0}};
                assign slot_burst_rd_data[AXI_SLOT*SAMPLE_W +: SAMPLE_W] = {SAMPLE_W{1'b0}};
                assign slot_burst_rd_ts_data[AXI_SLOT*TS_W_SAFE +: TS_W_SAFE] = {TS_W_SAFE{1'b0}};
                assign slot_burst_start[AXI_SLOT] = 1'b0;
                assign slot_burst_timestamp[AXI_SLOT] = 1'b0;
                assign slot_burst_start_ptr[AXI_SLOT*PTR_W +: PTR_W] = {PTR_W{1'b0}};
            end
        end else begin : g_no_axi_mon
            assign axi_trigger_out = 1'b0;
            assign axi_armed_out = 1'b0;
        end

        for (i = 0; i < EIO_COUNT; i = i + 1) begin : g_eios
            localparam integer EIO_IN_W_I = eio_param32(EIO_IN_WS, i);
            localparam integer EIO_OUT_W_I = eio_param32(EIO_OUT_WS, i);
            wire [EIO_OUT_W_I-1:0] eio_probe_out_i;
            wire eio_rst = jtag_rst | slot_rst_req[EIO_SLOT_BASE+i];
            assign slot_rst[EIO_SLOT_BASE+i] = eio_rst;

            initial begin
                if (EIO_IN_W_I > EIO_IN_W) begin
                    $error("fcapz_debug_multi: EIO %0d IN_W %0d exceeds scalar EIO_IN_W %0d",
                           i, EIO_IN_W_I, EIO_IN_W);
                end
                if (EIO_OUT_W_I > EIO_OUT_W) begin
                    $error("fcapz_debug_multi: EIO %0d OUT_W %0d exceeds scalar EIO_OUT_W %0d",
                           i, EIO_OUT_W_I, EIO_OUT_W);
                end
            end

            fcapz_eio #(
                .IN_W(EIO_IN_W_I),
                .OUT_W(EIO_OUT_W_I)
            ) u_eio (
                .probe_in(eio_probe_in[i*EIO_IN_W +: EIO_IN_W_I]),
                .probe_out(eio_probe_out_i),
                .jtag_clk(jtag_clk),
                .jtag_rst(eio_rst),
                .jtag_wr_en(slot_wr_en[EIO_SLOT_BASE+i]),
                .jtag_addr(slot_addr[(EIO_SLOT_BASE+i)*16 +: 16]),
                .jtag_wdata(slot_wdata[(EIO_SLOT_BASE+i)*32 +: 32]),
                .jtag_rdata(slot_rdata[(EIO_SLOT_BASE+i)*32 +: 32])
            );

            if (EIO_OUT_W_I < EIO_OUT_W) begin : g_eio_out_pad
                assign eio_probe_out[i*EIO_OUT_W +: EIO_OUT_W] =
                    {{(EIO_OUT_W-EIO_OUT_W_I){1'b0}}, eio_probe_out_i};
            end else begin : g_eio_out_no_pad
                assign eio_probe_out[i*EIO_OUT_W +: EIO_OUT_W] = eio_probe_out_i[EIO_OUT_W-1:0];
            end
            assign slot_burst_rd_data[(EIO_SLOT_BASE+i)*SAMPLE_W +: SAMPLE_W] = {SAMPLE_W{1'b0}};
            assign slot_burst_rd_ts_data[(EIO_SLOT_BASE+i)*TS_W_SAFE +: TS_W_SAFE] = {TS_W_SAFE{1'b0}};
            assign slot_burst_start[EIO_SLOT_BASE+i] = 1'b0;
            assign slot_burst_timestamp[EIO_SLOT_BASE+i] = 1'b0;
            assign slot_burst_start_ptr[(EIO_SLOT_BASE+i)*PTR_W +: PTR_W] = {PTR_W{1'b0}};
        end

        if (EIO_COUNT == 0) begin : g_no_eio
            assign eio_probe_out = {EIO_PORT_COUNT*EIO_OUT_W{1'b0}};
        end
    endgenerate

endmodule

`endif
