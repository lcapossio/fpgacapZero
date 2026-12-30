// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Separate AXI4-Lite control and read-only AXI4 sample ports for one ELA.
// Both AXI ports use axi_clk. The sample aperture starts at offset 0x0100
// and uses the core's DATA_OFFSET and SEG_SEL registers on the control port.

module fcapz_ela_axi #(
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
    parameter AXI_ADDR_W = 16,  // control port address bits (at least 8)
    // Enable the advisory ownership registers on the control port, at 0xFFF4
    // to 0xFFFC: needs AXI_ADDR_W of at least 16.
    parameter LOCK_EN = 0,
    parameter AXI_ID_W = 4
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
    input  wire                      s_axi_arvalid,
    output wire                      s_axi_arready,
    output wire [31:0]               s_axi_rdata,
    output wire [1:0]                s_axi_rresp,
    output wire                      s_axi_rvalid,
    input  wire                      s_axi_rready,

    // ---- Read-only AXI4 sample interface (one outstanding burst) ----
    input  wire [15:0]               s_sample_axi_araddr,
    input  wire [AXI_ID_W-1:0]       s_sample_axi_arid,
    input  wire [7:0]                s_sample_axi_arlen,
    input  wire [2:0]                s_sample_axi_arsize,
    input  wire [1:0]                s_sample_axi_arburst,
    input  wire                      s_sample_axi_arvalid,
    output wire                      s_sample_axi_arready,
    output wire [31:0]               s_sample_axi_rdata,
    output reg  [AXI_ID_W-1:0]       s_sample_axi_rid,
    output reg  [1:0]                s_sample_axi_rresp,
    output wire                      s_sample_axi_rlast,
    output wire                      s_sample_axi_rvalid,
    input  wire                      s_sample_axi_rready,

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

    // Synthesis-safe traps: a port too narrow for a register would leave the
    // core advertising what no address can reach.
    generate
        if (AXI_ADDR_W < 8)
            AXI_ADDR_W_must_be_at_least_8 _addr_w_check_FAILED();
        if (LOCK_EN != 0 && AXI_ADDR_W < 16)
            LOCK_EN_needs_AXI_ADDR_W_of_at_least_16 _lock_addr_w_check_FAILED();
    endgenerate

    // Reset both sides of the capture CDC together. Only AXI reset may
    // discard transactions already accepted by the AXI interfaces.
    //
    // sample_rst is asynchronous to axi_clk, and seam_rst gates live AXI
    // handshakes, so only axi_rst may assert seam_rst between clock edges.
    // capture_req takes sample_rst at once and holds it for four axi_clk
    // edges, so that a short pulse is not missed. seam_rst follows two edges
    // later and fails every sample read in progress. Only then does samp_req
    // reset the sample side, whose first clocks in reset can overwrite the
    // capture RAM: resetting it sooner lets a read return those samples as good.
    // samp_req releases one edge before seam_rst, so the two resets overlap.
    // It holds itself while capture_req is high: if sample_rst comes back during
    // the release, seam_rst drops for one edge, and the sample side must not
    // leave reset with it.
    wire arst_common = axi_rst | sample_rst;
    wire bus_rst, capture_req, samp_rst;
    (* ASYNC_REG = "TRUE" *) reg [1:0] seam_rst_ff;
    initial seam_rst_ff = 2'b11;
    wire seam_rst = seam_rst_ff[1];
    reg  samp_req;
    initial samp_req = 1'b1;

    reset_sync u_rst_bus (.clk(axi_clk), .arst(axi_rst), .srst(bus_rst));
    reset_sync #(.STAGES(4)) u_rst_req (
        .clk(axi_clk), .arst(arst_common), .srst(capture_req)
    );
    reset_sync u_rst_samp (
        .clk(sample_clk), .arst(samp_req), .srst(samp_rst)
    );

    always @(posedge axi_clk or posedge axi_rst) begin
        if (axi_rst) seam_rst_ff <= 2'b11;
        else         seam_rst_ff <= {seam_rst_ff[0], capture_req};
    end

    always @(posedge axi_clk or posedge axi_rst) begin
        if (axi_rst) samp_req <= 1'b1;
        else         samp_req <= capture_req && (seam_rst || samp_req);
    end

    // ---- AXI4-Lite -> register-bus seam ----
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;
    wire        ctrl_awready, ctrl_wready, ctrl_arready;

    // Backpressure new control requests during capture reset. The bridge
    // keeps its accepted address/data and can still drive B and R responses.
    assign s_axi_awready = ctrl_awready && !seam_rst;
    assign s_axi_wready = ctrl_wready && !seam_rst;
    assign s_axi_arready = ctrl_arready && !seam_rst;

    // Core-side seam, downstream of the optional ownership lock.
    wire        core_wr_en, core_rd_en;
    wire [15:0] core_addr;
    wire [31:0] core_wdata, core_rdata;

    fcapz_axil_regbus #(.ADDR_W(AXI_ADDR_W), .REQUIRE_FULL_STRB(1), .REQUIRE_ALIGNED(1), .REJECT_DATA_READS(1), .REG_RESET_EN(1)) u_regbus (
        .axi_clk(axi_clk), .axi_rst(bus_rst), .reg_rst(seam_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid && !seam_rst), .s_axi_awready(ctrl_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb),
        .s_axi_wvalid(s_axi_wvalid && !seam_rst), .s_axi_wready(ctrl_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(8'd0),
        .s_axi_arvalid(s_axi_arvalid && !seam_rst), .s_axi_arready(ctrl_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    // ---- Advisory ownership lock (transparent when LOCK_EN=0) ----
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

    localparam [2:0] DATA_IDLE = 3'd0,
                     DATA_ISSUE = 3'd1,
                     DATA_WAIT = 3'd2,
                     DATA_SETTLE = 3'd3,
                     DATA_RESP = 3'd4;
    localparam [1:0] RESP_OKAY = 2'b00, RESP_SLVERR = 2'b10;

    reg [2:0]  data_state;
    reg        data_aborted;
    reg [15:0] data_addr;
    reg [7:0]  beats_left;
    wire [31:0] data_rdata;
    wire [12:0] last_page_byte = {1'b0, s_sample_axi_araddr[11:0]} +
                                 {3'b0, s_sample_axi_arlen, 2'b00};
    wire valid_request = (USER1_DATA_EN != 0) &&
                         (s_sample_axi_araddr >= 16'h0100) &&
                         (s_sample_axi_araddr[1:0] == 2'b00) &&
                         (s_sample_axi_arsize == 3'd2) &&
                         (s_sample_axi_arburst == 2'b01) && !last_page_byte[12];

    wire data_failed = seam_rst || data_aborted;
    assign s_sample_axi_arready = !bus_rst && !seam_rst && (data_state == DATA_IDLE);
    assign s_sample_axi_rvalid = (data_state == DATA_RESP);
    assign s_sample_axi_rlast = s_sample_axi_rvalid && (beats_left == 8'd0);
    assign s_sample_axi_rdata = (s_sample_axi_rvalid && s_sample_axi_rresp == RESP_OKAY)
                                ? data_rdata : 32'd0;

    // The DATA window pipeline takes three edges from request to data ready
    // and holds its output until another read. Issue that read only after the
    // previous beat is accepted, so RDATA is stable under backpressure.
    always @(posedge axi_clk or posedge bus_rst) begin
        if (bus_rst) begin
            data_state <= DATA_IDLE;
            data_aborted <= 1'b0;
            data_addr <= 16'd0;
            beats_left <= 8'd0;
            s_sample_axi_rid <= {AXI_ID_W{1'b0}};
            s_sample_axi_rresp <= RESP_OKAY;
        end else begin
            if (seam_rst && data_state != DATA_IDLE)
                data_aborted <= 1'b1;

            // A seam reset invalidates data still in the capture pipeline.
            // Any beat already offered must keep its payload until accepted.
            if (data_failed && data_state != DATA_IDLE && data_state != DATA_RESP) begin
                s_sample_axi_rresp <= RESP_SLVERR;
                data_state <= DATA_RESP;
            end else case (data_state)
                DATA_IDLE: if (s_sample_axi_arvalid && s_sample_axi_arready) begin
                    data_aborted <= 1'b0;
                    data_addr <= s_sample_axi_araddr;
                    beats_left <= s_sample_axi_arlen;
                    s_sample_axi_rid <= s_sample_axi_arid;
                    s_sample_axi_rresp <= valid_request ? RESP_OKAY : RESP_SLVERR;
                    data_state <= valid_request ? DATA_ISSUE : DATA_RESP;
                end
                DATA_ISSUE:   data_state <= DATA_WAIT;
                DATA_WAIT:    data_state <= DATA_SETTLE;
                DATA_SETTLE:  data_state <= DATA_RESP;
                DATA_RESP: if (s_sample_axi_rready) begin
                    if (beats_left == 8'd0) begin
                        data_state <= DATA_IDLE;
                    end else begin
                        beats_left <= beats_left - 8'd1;
                        if (data_failed) begin
                            s_sample_axi_rresp <= RESP_SLVERR;
                        end else if (s_sample_axi_rresp == RESP_OKAY) begin
                            data_addr <= data_addr + 16'd4;
                            data_state <= DATA_ISSUE;
                        end
                    end
                end
                default: data_state <= DATA_IDLE;
            endcase
        end
    end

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
        .SEAM_RD_PIPE(1), .SPLIT_DATA_PORT(1)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(samp_rst),
        .probe_in(probe_in),
        .trigger_in(trigger_in), .trigger_out(trigger_out), .armed_out(armed_out),
        .done_out(irq_out),
        .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .tap_sample(), .tap_trigger(),
        .jtag_clk(axi_clk), .jtag_rst(seam_rst),
        .jtag_wr_en(core_wr_en), .jtag_rd_en(core_rd_en),
        .jtag_addr(core_addr), .jtag_wdata(core_wdata), .jtag_rdata(core_rdata),
        .data_rd_en(data_state == DATA_ISSUE && !data_failed),
        .data_addr(data_addr), .data_rdata(data_rdata),
        // AXI sample readback uses the USER1 data window (regbus burst reads),
        // not the core's USER2 wide-DR burst port -- so tie that port off.
        .burst_rd_active(1'b0), .burst_rd_addr({PTR_W{1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr()
    );

endmodule
