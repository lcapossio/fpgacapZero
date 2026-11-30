// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// AXI4-Lite control and burst sample readback for the fpgacapZero ELA.
// AXI byte offsets match the ELA register map. axi_clk drives the register
// interface, and sample_clk drives capture. Either reset asserts both resets,
// which release synchronously in their respective domains.

module fcapz_ela_axil #(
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
    parameter REL_COMPARE = 0,
    parameter DUAL_COMPARE = 1,
    parameter USER1_DATA_EN = 1,
    parameter AXI_ADDR_W = 16,  // AXI address bits mapped to the register offset
    // P4: advisory ownership lock on the seam. 0 = absent and fully transparent
    // (the default, so every existing build is bit-identical). See
    // rtl/fcapz_seam_lock.v for what "advisory" does and does not guarantee.
    parameter LOCK_EN = 0
) (
    // ---- AXI4-Lite control interface ----
    input  wire                      axi_clk,
    input  wire                      axi_rst,       // active-high
    input  wire [AXI_ADDR_W-1:0]     s_axi_awaddr,
    input  wire                      s_axi_awvalid,
    output wire                      s_axi_awready,
    input  wire [31:0]               s_axi_wdata,
    input  wire [3:0]                s_axi_wstrb,
    input  wire                      s_axi_wvalid,
    output wire                      s_axi_wready,
    output wire [1:0]                s_axi_bresp,
    output wire                      s_axi_bvalid,
    input  wire                      s_axi_bready,
    input  wire [AXI_ADDR_W-1:0]     s_axi_araddr,
    input  wire [7:0]                s_axi_arlen,   // read burst length - 1 (P1)
    input  wire                      s_axi_arvalid,
    output wire                      s_axi_arready,
    output wire [31:0]               s_axi_rdata,
    output wire [1:0]                s_axi_rresp,
    output wire                      s_axi_rlast,   // last read-burst beat (P1)
    output wire                      s_axi_rvalid,
    input  wire                      s_axi_rready,

    // ---- Capture-side interface ----
    input  wire                      sample_clk,
    input  wire                      sample_rst,    // active-high
    input  wire [(PROBE_MUX_W > 0 ? PROBE_MUX_W : SAMPLE_W*NUM_CHANNELS)-1:0] probe_in,
    input  wire                      trigger_in,
    output wire                      trigger_out,
    output wire                      armed_out,

    // ---- Level interrupt: capture complete (axi_clk domain) ----
    output wire                      irq_out
);

    localparam PTR_W = $clog2(DEPTH);

    // ---- Coherent reset: assert to both domains together, sync-release each ----
    wire arst_common = axi_rst | sample_rst;
    wire seam_rst, samp_rst;

    reset_sync u_rst_seam (
        .clk(axi_clk),   .arst(arst_common), .srst(seam_rst)
    );
    reset_sync u_rst_samp (
        .clk(sample_clk), .arst(arst_common), .srst(samp_rst)
    );

    // ---- AXI4-Lite -> register-bus seam ----
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    // Core-side seam, downstream of the optional ownership lock.
    wire        core_wr_en, core_rd_en;
    wire [15:0] core_addr;
    wire [31:0] core_wdata, core_rdata;

    // The core registers its DATA window decode (SEAM_RD_PIPE=1): the seam runs
    // at axi_clk, where the decode does not fit one cycle, and the regbus can
    // wait the extra cycle (EXTRA_RD_WAIT=1).
    fcapz_axil_regbus #(.ADDR_W(AXI_ADDR_W), .EXTRA_RD_WAIT(1)) u_regbus (
        .axi_clk(axi_clk), .axi_rst(seam_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(s_axi_arlen), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(s_axi_rlast), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    // ---- P4: advisory ownership lock (transparent when LOCK_EN=0) ----
    // Placed between the adapter and the core, not inside it: it is single-clock
    // so its formal parity closes (the full-core miter does not), and consuming
    // lock writes upstream means the core never sees them.
    fcapz_seam_lock #(.LOCK_EN(LOCK_EN)) u_lock (
        .clk(axi_clk), .rst(seam_rst),
        .u_wr_en(reg_wr_en), .u_rd_en(reg_rd_en), .u_addr(reg_addr),
        .u_wdata(reg_wdata), .u_rdata(reg_rdata),
        .d_wr_en(core_wr_en), .d_rd_en(core_rd_en), .d_addr(core_addr),
        .d_wdata(core_wdata), .d_rdata(core_rdata),
        .lock_owner()
    );

    // ---- ELA core: seam clocked by axi_clk, capture by sample_clk ----
    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
        .TRIG_STAGES(TRIG_STAGES), .STOR_QUAL(STOR_QUAL),
        .INPUT_PIPE(INPUT_PIPE), .NUM_CHANNELS(NUM_CHANNELS),
        .DECIM_EN(DECIM_EN), .EXT_TRIG_EN(EXT_TRIG_EN),
        .TIMESTAMP_W(TIMESTAMP_W), .NUM_SEGMENTS(NUM_SEGMENTS),
        .PROBE_MUX_W(PROBE_MUX_W), .STARTUP_ARM(STARTUP_ARM),
        .DEFAULT_TRIG_EXT(DEFAULT_TRIG_EXT),
        .REL_COMPARE(REL_COMPARE), .DUAL_COMPARE(DUAL_COMPARE),
        .USER1_DATA_EN(USER1_DATA_EN),
        .SEAM_RD_PIPE(1)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(samp_rst),
        .probe_in(probe_in),
        .trigger_in(trigger_in), .trigger_out(trigger_out), .armed_out(armed_out),
        .done_out(irq_out),
        .jtag_clk(axi_clk), .jtag_rst(seam_rst),
        .jtag_wr_en(core_wr_en), .jtag_rd_en(core_rd_en),
        .jtag_addr(core_addr), .jtag_wdata(core_wdata), .jtag_rdata(core_rdata),
        // AXI sample readback uses the USER1 data window (regbus burst reads),
        // not the core's USER2 wide-DR burst port -- so tie that port off.
        .burst_rd_active(1'b0), .burst_rd_addr({PTR_W{1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr()
    );

endmodule
