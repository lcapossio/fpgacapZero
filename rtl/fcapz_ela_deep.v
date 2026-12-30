// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Deep ELA: the fcapz_ela trigger engine recording into external memory.
//
// One core with one register seam: the ELA's comparators, sequencer and
// trigger options decide the trigger, and a fcapz_dcb recording engine
// writes every sample into a ring buffer in external memory through its own
// AXI4 write master.  The ELA keeps no samples of its own: its DATA window is
// off and its sample RAM has no reader, so synthesis removes it; what is left
// is the trigger logic, the DCB's packer, async FIFO and AXI writer.
//
// The recorder taps the ELA inside, after the input pipeline: it records the
// sample the trigger decision describes (the one the ELA's RAM would store)
// and marks the clock on which the ELA commits its trigger, so the recorded
// trigger sample is exactly the ELA's, with no ALIGN delay to set.  A
// TRIG_DELAY moves the mark to the delayed sample, as it does in the ELA.
//
// One command runs a capture: the DCB's guarded ARM (ARM_IF at 0x7F88, or
// CTRL ARM at 0x7F04).  When the seam launches it, the ELA's settings are
// taken as an ELA ARM would take them; when the capture side starts the run,
// the ELA is armed with them, once the run accepts a trigger (at once, or
// when the ring is full if TRIG_CFG[1] asks to wait for that).  An ARM the
// recorder refuses therefore never arms the ELA, and the ELA can trigger
// only a run that armed it.  ELA CTRL writes (ARM, RESET) are dropped: the
// recorder owns the run.  Every write to an ELA register steps the
// recorder's SEQ, so an ARM_IF covers the trigger settings too.
//
// Register map: the ELA's own (VERSION "LA", COMPARE_CAPS bit 24 set: deep
// capture present), with the recorder's map (VERSION "DC") in the page at
// 0x7F00-0x7FFF.  The ELA's pre/post-trigger lengths are not used (leave
// them 0); the recorder's POSTTRIG sets the window after the trigger.
//
// v1 restrictions: one channel, one segment, no probe mux, storage
// qualification, decimation, timestamps, RLE or startup arm; SAMPLE_W is a
// power of two from 8 to AXI_DATA_W (the recorder's rule) and at most 256
// (the ELA's).

module fcapz_ela_deep #(
    // Trigger engine (fcapz_ela)
    parameter SAMPLE_W        = 32,
    parameter TRIG_STAGES     = 1,
    parameter INPUT_PIPE      = 0,
    parameter EXT_TRIG_EN     = 0,
    parameter DEFAULT_TRIG_EXT = 0,
    parameter REL_COMPARE     = 0,
    parameter DUAL_COMPARE    = 1,
    parameter WIDE_TRIG       = 0,
    // Recording engine (fcapz_dcb)
    parameter AXI_DATA_W      = 128,
    parameter AXI_ADDR_W      = 32,
    parameter AXI_ID_W        = 4,
    parameter BURST_LEN       = 16,
    parameter MAX_OUTSTANDING = 4,
    parameter FIFO_DEPTH      = 512,
    parameter ASYNC_FIFO_IMPL = 0,
    parameter XPM_FIFO_MEMORY_TYPE = "auto"
) (
    input  wire                      sample_clk,
    input  wire                      sample_rst,
    input  wire [SAMPLE_W-1:0]       probe_in,
    input  wire                      trigger_in,    // ELA external trigger (EXT_TRIG_EN)
    output wire                      trigger_out,   // ELA trigger pulse
    output wire                      armed_out,     // a run is waiting for its trigger

    input  wire                      jtag_clk,
    input  wire                      jtag_rst,
    input  wire                      jtag_wr_en,
    input  wire                      jtag_rd_en,
    input  wire [15:0]               jtag_addr,
    input  wire [31:0]               jtag_wdata,
    output wire [31:0]               jtag_rdata,

    input  wire                      axi_clk,
    input  wire                      axi_rst,
    output wire [AXI_ID_W-1:0]       m_axi_awid,
    output wire [AXI_ADDR_W-1:0]     m_axi_awaddr,
    output wire [7:0]                m_axi_awlen,
    output wire [2:0]                m_axi_awsize,
    output wire [1:0]                m_axi_awburst,
    output wire                      m_axi_awlock,
    output wire [3:0]                m_axi_awcache,
    output wire [2:0]                m_axi_awprot,
    output wire [3:0]                m_axi_awqos,
    output wire                      m_axi_awvalid,
    input  wire                      m_axi_awready,
    output wire [AXI_DATA_W-1:0]     m_axi_wdata,
    output wire [AXI_DATA_W/8-1:0]   m_axi_wstrb,
    output wire                      m_axi_wlast,
    output wire                      m_axi_wvalid,
    input  wire                      m_axi_wready,
    input  wire [AXI_ID_W-1:0]       m_axi_bid,
    input  wire [1:0]                m_axi_bresp,
    input  wire                      m_axi_bvalid,
    output wire                      m_axi_bready
);

    localparam [7:0]  DEEP_PAGE     = 8'h7F;      // recorder registers: 0x7F00-0x7FFF
    localparam [15:0] ELA_CTRL      = 16'h0004;
    localparam [15:0] ELA_CAPS      = 16'h00E0;
    localparam [31:0] CAPS_HAS_DEEP = 32'h0100_0000;
    localparam        ELA_DEPTH     = 16;         // smallest window; never read

    // ---- Register seam split
    wire deep_sel = (jtag_addr[15:8] == DEEP_PAGE);
    wire ela_wr   = jtag_wr_en && !deep_sel && (jtag_addr != ELA_CTRL);
    wire ela_rd   = jtag_rd_en && !deep_sel;
    wire dcb_wr   = jtag_wr_en && deep_sel;
    wire dcb_rd   = jtag_rd_en && deep_sel;
    // Any write to the ELA's registers (dropped CTRL included) is an event
    // for the recorder's SEQ.
    wire seq_bump = jtag_wr_en && !deep_sel;

    // Both cores answer a read on the next jtag_clk; the reply comes from
    // the one the read went to.
    reg rd_dcb_q, rd_caps_q;
    initial begin
        rd_dcb_q  = 1'b0;
        rd_caps_q = 1'b0;
    end
    always @(posedge jtag_clk) begin
        if (jtag_rd_en) begin
            rd_dcb_q  <= deep_sel;
            rd_caps_q <= (jtag_addr == ELA_CAPS);
        end
    end
    wire [31:0] ela_rdata, dcb_rdata;
    assign jtag_rdata = rd_dcb_q  ? dcb_rdata :
                        rd_caps_q ? (ela_rdata | CAPS_HAS_DEEP) : ela_rdata;

    // ---- Arming the ELA from the recorder's run
    wire                arm_launch;     // jtag_clk
    wire                arm_take;       // sample_clk: a run started
    wire                trig_ready;     // sample_clk: the run takes a trigger now
    wire                dcb_armed;
    wire [SAMPLE_W-1:0] tap_sample;
    wire                tap_trigger;

    // ela_pend: this run has still to arm the ELA.  ela_stage / ela_arm:
    // the two-clock arming sequence.  ela_ours: the ELA was armed by this
    // run, so its trigger is this run's.  A run that ends (or triggers by
    // other means) before the ELA is armed cancels the arming.
    reg ela_pend, ela_stage, ela_arm, ela_ours;
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            ela_pend  <= 1'b0;
            ela_stage <= 1'b0;
            ela_arm   <= 1'b0;
            ela_ours  <= 1'b0;
        end else begin
            ela_stage <= 1'b0;
            ela_arm   <= ela_stage;
            if (arm_take) begin
                ela_pend <= 1'b1;
                ela_ours <= 1'b0;
            end else if (!dcb_armed) begin
                ela_pend <= 1'b0;
                ela_ours <= 1'b0;
            end else begin
                if (ela_pend && trig_ready) begin
                    ela_pend  <= 1'b0;
                    ela_stage <= 1'b1;
                end
                if (ela_arm)
                    ela_ours <= 1'b1;
            end
        end
    end

    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(ELA_DEPTH), .TRIG_STAGES(TRIG_STAGES),
        .STOR_QUAL(0), .NUM_CHANNELS(1), .INPUT_PIPE(INPUT_PIPE), .DECIM_EN(0),
        .EXT_TRIG_EN(EXT_TRIG_EN), .TIMESTAMP_W(0), .NUM_SEGMENTS(1), .PROBE_MUX_W(0),
        .STARTUP_ARM(0), .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT), .REL_COMPARE(REL_COMPARE),
        .DUAL_COMPARE(DUAL_COMPARE), .USER1_DATA_EN(0), .RLE_W(0), .WIDE_TRIG(WIDE_TRIG),
        .EXT_ARM_EN(1)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst), .probe_in(probe_in),
        .trigger_in(trigger_in), .trigger_out(trigger_out), .armed_out(),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst),
        .jtag_wr_en(ela_wr), .jtag_rd_en(ela_rd), .jtag_addr(jtag_addr),
        .jtag_wdata(jtag_wdata), .jtag_rdata(ela_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr({$clog2(ELA_DEPTH){1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr(),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(),
        .done_out(),
        .ext_snapshot(arm_launch), .ext_stage(ela_stage), .ext_arm(ela_arm),
        .tap_sample(tap_sample), .tap_trigger(tap_trigger)
    );

    fcapz_dcb #(
        .SAMPLE_W(SAMPLE_W), .AXI_DATA_W(AXI_DATA_W), .AXI_ADDR_W(AXI_ADDR_W),
        .AXI_ID_W(AXI_ID_W), .BURST_LEN(BURST_LEN), .MAX_OUTSTANDING(MAX_OUTSTANDING),
        .FIFO_DEPTH(FIFO_DEPTH), .ALIGN_MAX(0), .ALIGN_DEFAULT(0),
        .ASYNC_FIFO_IMPL(ASYNC_FIFO_IMPL), .XPM_FIFO_MEMORY_TYPE(XPM_FIFO_MEMORY_TYPE)
    ) u_dcb (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(tap_sample), .trigger_in(tap_trigger && ela_ours),
        .armed_out(dcb_armed),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst),
        .jtag_wr_en(dcb_wr), .jtag_rd_en(dcb_rd), .jtag_addr({8'h00, jtag_addr[7:0]}),
        .jtag_wdata(jtag_wdata), .jtag_rdata(dcb_rdata),
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .m_axi_awid(m_axi_awid), .m_axi_awaddr(m_axi_awaddr), .m_axi_awlen(m_axi_awlen),
        .m_axi_awsize(m_axi_awsize), .m_axi_awburst(m_axi_awburst),
        .m_axi_awlock(m_axi_awlock), .m_axi_awcache(m_axi_awcache),
        .m_axi_awprot(m_axi_awprot), .m_axi_awqos(m_axi_awqos),
        .m_axi_awvalid(m_axi_awvalid), .m_axi_awready(m_axi_awready),
        .m_axi_wdata(m_axi_wdata), .m_axi_wstrb(m_axi_wstrb), .m_axi_wlast(m_axi_wlast),
        .m_axi_wvalid(m_axi_wvalid), .m_axi_wready(m_axi_wready),
        .m_axi_bid(m_axi_bid), .m_axi_bresp(m_axi_bresp), .m_axi_bvalid(m_axi_bvalid),
        .m_axi_bready(m_axi_bready),
        .seq_bump(seq_bump), .arm_launch_out(arm_launch),
        .arm_take_out(arm_take), .trig_ready_out(trig_ready)
    );

    assign armed_out = dcb_armed;

endmodule
