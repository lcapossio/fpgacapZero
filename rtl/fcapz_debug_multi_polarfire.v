// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - www.bard0.com - <hello@bard0.com>


`ifndef FCAPZ_DEBUG_MULTI_POLARFIRE_V
`define FCAPZ_DEBUG_MULTI_POLARFIRE_V
`timescale 1ns/1ps

// Mixed debug wrapper: ELAs, EIOs and an optional AXI monitor behind one USER chain.
// Slot order is ELAs, then EIOs, then the optional AXI monitor.
//
// Microchip PolarFire / PolarFire SoC: the UJTAG user instruction IR_USER1.
// IR_USER2 is unused (the hub needs one chain) but kept so it matches
// fcapz_ela_polarfire.  UJTAG's JTAG pins must reach top-level ports:
// connect tck_pad_i, tms_pad_i, tdi_pad_i, trstb_pad_i and tdo_pad_o
// straight to ports of the same direction; Libero binds them to the
// dedicated JTAG pins.  Only one UJTAG is allowed per device, so this hub
// cannot coexist with fcapz_ela_polarfire or fcapz_eio_polarfire.
// UJTAG has no Test-Logic-Reset output, so TLR_RESET_EN is not offered.
// Libero ignores register initial values on PolarFire, so the hub cannot
// tell power-up from a later slot reset by itself: drive hub_por high from
// power-up until the fabric is initialised (the inverted FABRIC_POR_N of
// PF_INIT_MONITOR, or a CORERESET_PF reset).  It resets the hub and every
// slot.  Everything but the TAP lives in the vendor-free fcapz_debug_multi_axi.

// ELA/EIO hub with the original Verilog interface.
// Use fcapz_debug_multi_axi_polarfire to wire an AXI monitor.
module fcapz_debug_multi_polarfire #(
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
    // UJTAG user IR opcodes (16..127 are free; 0x10/0x11 belong to the
    // PolarFire SoC MSS debug module, see jtag_tap_polarfire.v).
    parameter [7:0] IR_USER1 = 8'h20,
    parameter [7:0] IR_USER2 = 8'h21,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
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
    parameter [ELA_PORT_COUNT*32-1:0] ELA_BUILD_IDS = 0
) (
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_clk,
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_rst,
    input  wire [ELA_PORT_COUNT*(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] ela_probe_in,
    input  wire [ELA_PORT_COUNT-1:0] ela_trigger_in,
    output wire [ELA_PORT_COUNT-1:0] ela_trigger_out,
    output wire [ELA_PORT_COUNT-1:0] ela_armed_out,
    input  wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_IN_W-1:0] eio_probe_in,
    output wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_OUT_W-1:0] eio_probe_out,

    // Power-on reset, active high: from power-up until the fabric is ready.
    input  wire hub_por,

    // UJTAG JTAG pins: wire straight to top-level ports.
    input  wire tck_pad_i,
    input  wire tms_pad_i,
    input  wire tdi_pad_i,
    input  wire trstb_pad_i,
    output wire tdo_pad_o
);
    fcapz_debug_multi_axi_polarfire #(
        .NUM_ELAS(NUM_ELAS), .EIO_EN(EIO_EN), .NUM_EIOS(NUM_EIOS), .SAMPLE_W(SAMPLE_W),
        .DEPTH(DEPTH), .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL), .INPUT_PIPE(INPUT_PIPE),
        .NUM_CHANNELS(NUM_CHANNELS), .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS), .PROBE_MUX_W(PROBE_MUX_W),
        .STARTUP_ARM(STARTUP_ARM), .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .BURST_W(BURST_W),
        .IR_USER1(IR_USER1), .IR_USER2(IR_USER2), .REL_COMPARE(REL_COMPARE),
        .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(USER1_DATA_EN), .EIO_IN_W(EIO_IN_W),
        .EIO_OUT_W(EIO_OUT_W), .ELA_PORT_COUNT(ELA_PORT_COUNT), .ELA_SAMPLE_WS(ELA_SAMPLE_WS),
        .ELA_DEPTHS(ELA_DEPTHS), .ELA_BUILD_IDS(ELA_BUILD_IDS), .ELA_TRIG_STAGES(ELA_TRIG_STAGES),
        .ELA_STOR_QUALS(ELA_STOR_QUALS), .ELA_INPUT_PIPES(ELA_INPUT_PIPES),
        .ELA_NUM_CHANNELS(ELA_NUM_CHANNELS), .ELA_DECIM_ENS(ELA_DECIM_ENS),
        .ELA_EXT_TRIG_ENS(ELA_EXT_TRIG_ENS), .ELA_TIMESTAMP_WS(ELA_TIMESTAMP_WS),
        .ELA_NUM_SEGMENTS(ELA_NUM_SEGMENTS), .ELA_PROBE_MUX_WS(ELA_PROBE_MUX_WS),
        .ELA_STARTUP_ARMS(ELA_STARTUP_ARMS), .ELA_DEFAULT_TRIG_EXTS(ELA_DEFAULT_TRIG_EXTS),
        .ELA_REL_COMPARES(ELA_REL_COMPARES), .ELA_DUAL_COMPARES(ELA_DUAL_COMPARES),
        .ELA_USER1_DATA_ENS(ELA_USER1_DATA_ENS), .EIO_IN_WS(EIO_IN_WS), .EIO_OUT_WS(EIO_OUT_WS),
        .AXI_MON_EN(0)
    ) u_hub (
        .ela_sample_clk(ela_sample_clk), .ela_sample_rst(ela_sample_rst),
        .ela_probe_in(ela_probe_in), .ela_trigger_in(ela_trigger_in),
        .ela_trigger_out(ela_trigger_out), .ela_armed_out(ela_armed_out),
        .eio_probe_in(eio_probe_in), .eio_probe_out(eio_probe_out), .hub_por(hub_por),
        .tck_pad_i(tck_pad_i), .tms_pad_i(tms_pad_i), .tdi_pad_i(tdi_pad_i),
        .trstb_pad_i(trstb_pad_i), .tdo_pad_o(tdo_pad_o), .axi_aclk(1'b0), .axi_aresetn(1'b1),
        .axi_awaddr(32'b0), .axi_awprot(3'b0), .axi_awvalid(1'b0), .axi_awready(1'b0),
        .axi_wdata(32'b0), .axi_wstrb(4'b0), .axi_wvalid(1'b0), .axi_wready(1'b0),
        .axi_bresp(2'b0), .axi_bvalid(1'b0), .axi_bready(1'b0), .axi_araddr(32'b0),
        .axi_arprot(3'b0), .axi_arvalid(1'b0), .axi_arready(1'b0), .axi_rdata(32'b0),
        .axi_rresp(2'b0), .axi_rvalid(1'b0), .axi_rready(1'b0), .axi_trigger_in(1'b0),
        .axi_trigger_out(), .axi_armed_out()
    );
endmodule

module fcapz_debug_multi_axi_polarfire #(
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
    // UJTAG user IR opcodes (16..127 are free; 0x10/0x11 belong to the
    // PolarFire SoC MSS debug module, see jtag_tap_polarfire.v).
    parameter [7:0] IR_USER1 = 8'h20,
    parameter [7:0] IR_USER2 = 8'h21,
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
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
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_clk,
    input  wire [ELA_PORT_COUNT-1:0] ela_sample_rst,
    input  wire [ELA_PORT_COUNT*(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] ela_probe_in,
    input  wire [ELA_PORT_COUNT-1:0] ela_trigger_in,
    output wire [ELA_PORT_COUNT-1:0] ela_trigger_out,
    output wire [ELA_PORT_COUNT-1:0] ela_armed_out,
    input  wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_IN_W-1:0] eio_probe_in,
    output wire [((NUM_EIOS > 0) ? NUM_EIOS : 1)*EIO_OUT_W-1:0] eio_probe_out,

    // Power-on reset, active high: from power-up until the fabric is ready.
    input  wire hub_por,

    // UJTAG JTAG pins: wire straight to top-level ports.
    input  wire tck_pad_i,
    input  wire tms_pad_i,
    input  wire tdi_pad_i,
    input  wire trstb_pad_i,
    output wire tdo_pad_o,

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

    wire tap_tck, tap_tdi, tap_tdo;
    wire tap_capture, tap_shift, tap_update, tap_sel;
    wire ch2_tck_unused, ch2_tdi_unused, ch2_capture_unused;
    wire ch2_shift_unused, ch2_update_unused, ch2_sel_unused;

    jtag_tap_polarfire #(
        .IR_USER1(IR_USER1), .IR_USER2(IR_USER2), .CH2_EN(0)
    ) u_tap_ctrl (
        .tck_pad_i(tck_pad_i), .tms_pad_i(tms_pad_i), .tdi_pad_i(tdi_pad_i),
        .trstb_pad_i(trstb_pad_i), .tdo_pad_o(tdo_pad_o),
        .ch1_tck(tap_tck), .ch1_tdi(tap_tdi), .ch1_tdo(tap_tdo),
        .ch1_capture(tap_capture), .ch1_shift(tap_shift),
        .ch1_update(tap_update), .ch1_sel(tap_sel),
        .ch2_tck(ch2_tck_unused), .ch2_tdi(ch2_tdi_unused), .ch2_tdo(1'b0),
        .ch2_capture(ch2_capture_unused), .ch2_shift(ch2_shift_unused),
        .ch2_update(ch2_update_unused), .ch2_sel(ch2_sel_unused)
    );

    fcapz_debug_multi_axi #(
        .NUM_ELAS(NUM_ELAS), .EIO_EN(EIO_EN), .NUM_EIOS(NUM_EIOS), .SAMPLE_W(SAMPLE_W),
        .DEPTH(DEPTH), .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
        .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS), .DECIM_EN(DECIM_EN),
        .EXT_TRIG_EN(EXT_TRIG_EN), .TIMESTAMP_W(TIMESTAMP_W),
        .NUM_SEGMENTS(NUM_SEGMENTS), .PROBE_MUX_W(PROBE_MUX_W),
        .STARTUP_ARM(STARTUP_ARM), .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT),
        .BURST_W(BURST_W), .REL_COMPARE(REL_COMPARE), .DUAL_COMPARE(DUAL_COMPARE),
        .USER1_DATA_EN(USER1_DATA_EN), .TLR_RESET_EN(0),
        .EIO_IN_W(EIO_IN_W), .EIO_OUT_W(EIO_OUT_W),
        .ELA_PORT_COUNT(ELA_PORT_COUNT), .ELA_SAMPLE_WS(ELA_SAMPLE_WS),
        .ELA_DEPTHS(ELA_DEPTHS), .ELA_BUILD_IDS(ELA_BUILD_IDS), .ELA_TRIG_STAGES(ELA_TRIG_STAGES),
        .ELA_STOR_QUALS(ELA_STOR_QUALS), .ELA_INPUT_PIPES(ELA_INPUT_PIPES),
        .ELA_NUM_CHANNELS(ELA_NUM_CHANNELS), .ELA_DECIM_ENS(ELA_DECIM_ENS),
        .ELA_EXT_TRIG_ENS(ELA_EXT_TRIG_ENS), .ELA_TIMESTAMP_WS(ELA_TIMESTAMP_WS),
        .ELA_NUM_SEGMENTS(ELA_NUM_SEGMENTS), .ELA_PROBE_MUX_WS(ELA_PROBE_MUX_WS),
        .ELA_STARTUP_ARMS(ELA_STARTUP_ARMS),
        .ELA_DEFAULT_TRIG_EXTS(ELA_DEFAULT_TRIG_EXTS),
        .ELA_REL_COMPARES(ELA_REL_COMPARES), .ELA_DUAL_COMPARES(ELA_DUAL_COMPARES),
        .ELA_USER1_DATA_ENS(ELA_USER1_DATA_ENS), .EIO_IN_WS(EIO_IN_WS),
        .EIO_OUT_WS(EIO_OUT_WS),
        .AXI_MON_EN(AXI_MON_EN), .AXI_ADDR_W(AXI_ADDR_W),
        .AXI_DATA_W(AXI_DATA_W), .AXI_MON_DEPTH(AXI_MON_DEPTH),
        .AXI_MON_TIMESTAMP_W(AXI_MON_TIMESTAMP_W), .AXI_MON_NUM_SEGMENTS(AXI_MON_NUM_SEGMENTS),
        .AXI_MON_TRIG_STAGES(AXI_MON_TRIG_STAGES), .AXI_MON_DECODE_EN(AXI_MON_DECODE_EN),
        .AXI_MON_USER1_DATA_EN(AXI_MON_USER1_DATA_EN)
    ) u_multi (
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo), .tdo_next(),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel),
        .tlr(1'b0),
        .hub_por(hub_por),
        .ela_sample_clk(ela_sample_clk),
        .ela_sample_rst(ela_sample_rst),
        .ela_probe_in(ela_probe_in),
        .ela_trigger_in(ela_trigger_in),
        .ela_trigger_out(ela_trigger_out),
        .ela_armed_out(ela_armed_out),
        .eio_probe_in(eio_probe_in),
        .eio_probe_out(eio_probe_out),
        .axi_aclk(axi_aclk), .axi_aresetn(axi_aresetn),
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
