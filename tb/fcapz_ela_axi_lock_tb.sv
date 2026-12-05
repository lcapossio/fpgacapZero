// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// The P4 advisory lock exercised THROUGH the real AXI4-Lite wrapper.
//
// tb/fcapz_seam_lock_tb.sv checks the shim in isolation against a stub core.
// That leaves the two claims only the integration can settle:
//
//   1. The shim's combinational return mux really is seen by the adapter's N+2
//      read capture (S_RD -> S_RWAIT -> S_RCAP).  In isolation the bench drove
//      the address itself; here the address comes from fcapz_axil_regbus and the
//      lock registers must read back correctly over AXI, alongside ordinary core
//      registers, with no extra latency and no SLVERR.
//
//   2. A lock write really never reaches the ELA.  The lock's registers sit on
//      top of the core's DATA window, so a leaked write would land in the core's
//      decode.  This bench counts the core's seam write strobes across both
//      kinds of write, with a control showing an ordinary config write does
//      reach it.
//
// It then runs the sequence a driver will actually run -- claim, configure, arm,
// capture, read samples back, release -- with the lock held throughout, to show
// the lock does not disturb the data plane.
//
// Runs on iverilog -g2012.

`timescale 1ns/1ps
`include "fcapz_version.vh"

module fcapz_ela_axi_lock_tb;

    localparam SAMPLE_W = 8;
    localparam DEPTH    = 16;

    localparam [15:0] ADDR_VERSION    = 16'h0000;
    localparam [15:0] ADDR_CTRL       = 16'h0004;
    localparam [15:0] ADDR_STATUS     = 16'h0008;
    localparam [15:0] ADDR_DEPTH      = 16'h0010;
    localparam [15:0] ADDR_PRETRIG    = 16'h0014;
    localparam [15:0] ADDR_POSTTRIG   = 16'h0018;
    localparam [15:0] ADDR_TRIG_VALUE = 16'h0024;
    localparam [15:0] ADDR_TRIG_MASK  = 16'h0028;
    localparam [15:0] ADDR_DATA_BASE  = 16'h0100;

    localparam [15:0] ADDR_CAPS = 16'hFFF4;
    localparam [15:0] ADDR_LOCK = 16'hFFF8;
    localparam [15:0] ADDR_REL  = 16'hFFFC;
    localparam [31:0] CAPS_MAGIC = 32'h4C4B_0001;

    localparam [31:0] TOK_HOST = 32'h4A54_4147;   // JTAG host
    localparam [31:0] TOK_CPU  = 32'h4350_5530;   // on-chip CPU

    localparam [31:0] TRIG_VAL = 32'h0000_005A;

    integer passed = 0, failed = 0;

    reg axi_clk = 1'b0;    always #5 axi_clk = ~axi_clk;
    reg sample_clk = 1'b0; always #4 sample_clk = ~sample_clk;
    reg axi_rst = 1'b1;
    reg sample_rst = 1'b1;

    reg  [15:0] s_axi_awaddr;  reg s_axi_awvalid;  wire s_axi_awready;
    reg  [31:0] s_axi_wdata;   reg [3:0] s_axi_wstrb; reg s_axi_wvalid; wire s_axi_wready;
    wire [1:0]  s_axi_bresp;   wire s_axi_bvalid;   reg  s_axi_bready;
    reg  [15:0] s_axi_araddr; reg s_axi_arvalid;  wire s_axi_arready;
    wire [31:0] s_axi_rdata;   wire [1:0] s_axi_rresp; wire s_axi_rvalid; reg s_axi_rready;
    reg  [7:0]  s_axi_arlen;
    wire s_axi_rlast;

    wire trigger_out, armed_out, irq_out;

    wire [15:0] rd_addr;
    wire [7:0] rd_len;
    wire ctrl_arvalid, ctrl_arready, ctrl_rvalid, ctrl_rready;
    wire sample_arvalid, sample_arready, sample_rvalid, sample_rready, sample_rlast;
    wire [31:0] ctrl_rdata, sample_rdata;
    wire [1:0] ctrl_rresp, sample_rresp;

    fcapz_axi_guard #(.ELA_DATA_PORT(1), .ELA_LOCK_EN(1)) u_read_guard (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awaddr(32'd0), .s_awlen(8'd0), .s_awsize(3'd2), .s_awburst(2'b01),
        .s_awvalid(1'b0), .s_awready(),
        .s_wdata(32'd0), .s_wstrb(4'd0), .s_wlast(1'b0), .s_wvalid(1'b0),
        .s_wready(), .s_bresp(), .s_bvalid(), .s_bready(1'b0),
        .m_awaddr(), .m_awvalid(), .m_awready(1'b0),
        .m_wdata(), .m_wstrb(), .m_wvalid(), .m_wready(1'b0),
        .m_bresp(2'd0), .m_bvalid(1'b0), .m_bready(),
        .s_araddr({16'd0, s_axi_araddr}), .s_arlen(s_axi_arlen),
        .s_arsize(3'd2), .s_arburst(2'b01),
        .s_arvalid(s_axi_arvalid), .s_arready(s_axi_arready),
        .s_rdata(s_axi_rdata), .s_rresp(s_axi_rresp), .s_rlast(s_axi_rlast),
        .s_rvalid(s_axi_rvalid), .s_rready(s_axi_rready),
        .m_araddr(rd_addr), .m_arlen(rd_len), .m_arvalid(ctrl_arvalid), .m_arready(ctrl_arready),
        .m_rdata(ctrl_rdata), .m_rresp(ctrl_rresp), .m_rlast(ctrl_rvalid),
        .m_rvalid(ctrl_rvalid), .m_rready(ctrl_rready),
        .sample_arvalid(sample_arvalid), .sample_arready(sample_arready),
        .sample_rdata(sample_rdata), .sample_rresp(sample_rresp), .sample_rlast(sample_rlast),
        .sample_rvalid(sample_rvalid), .sample_rready(sample_rready)
    );

    // Free-running probe so the capture has something to trigger on.
    reg [SAMPLE_W-1:0] probe_ctr = {SAMPLE_W{1'b0}};
    always @(posedge sample_clk) probe_ctr <= probe_ctr + 1'b1;

    fcapz_ela_axi #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .DECIM_EN(1), .EXT_TRIG_EN(1),
        .LOCK_EN(1)
    ) dut (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(rd_addr), .s_axi_arvalid(ctrl_arvalid), .s_axi_arready(ctrl_arready),
        .s_axi_rdata(ctrl_rdata), .s_axi_rresp(ctrl_rresp), .s_axi_rvalid(ctrl_rvalid),
        .s_axi_rready(ctrl_rready),
        .s_sample_axi_araddr(rd_addr), .s_sample_axi_arid(4'd0),
        .s_sample_axi_arlen(rd_len), .s_sample_axi_arsize(3'd2), .s_sample_axi_arburst(2'b01),
        .s_sample_axi_arvalid(sample_arvalid), .s_sample_axi_arready(sample_arready),
        .s_sample_axi_rdata(sample_rdata), .s_sample_axi_rid(), .s_sample_axi_rresp(sample_rresp),
        .s_sample_axi_rlast(sample_rlast), .s_sample_axi_rvalid(sample_rvalid),
        .s_sample_axi_rready(sample_rready),
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_ctr),
        .trigger_in(1'b0), .trigger_out(trigger_out), .armed_out(armed_out),
        .irq_out(irq_out)
    );

    reg [1:0] last_bresp, last_rresp;

    task axi_write(input [15:0] addr, input [31:0] data);
        begin
            @(posedge axi_clk); #1;
            s_axi_awaddr = addr; s_axi_awvalid = 1'b1;
            s_axi_wdata  = data; s_axi_wstrb = 4'hF; s_axi_wvalid = 1'b1;
            s_axi_bready = 1'b1;
            wait (s_axi_awready && s_axi_wready);
            @(posedge axi_clk); #1;
            s_axi_awvalid = 1'b0; s_axi_wvalid = 1'b0;
            wait (s_axi_bvalid);
            last_bresp = s_axi_bresp;
            @(posedge axi_clk); #1;
            s_axi_bready = 1'b0;
        end
    endtask

    task axi_read(input [15:0] addr, output [31:0] data);
        begin
            @(posedge axi_clk); #1;
            s_axi_araddr = addr; s_axi_arlen = 8'd0; s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;
            s_axi_arvalid = 1'b0;
            wait (s_axi_rvalid);
            @(posedge axi_clk);
            last_rresp = s_axi_rresp; data = s_axi_rdata;
            #1; s_axi_rready = 1'b0;
        end
    endtask

    task axi_read_two_beats(
        input [15:0] addr,
        input [31:0] first,
        input [31:0] second,
        input [1:0] response
    );
        integer beat;
        begin
            @(posedge axi_clk); #1;
            s_axi_araddr = addr; s_axi_arlen = 8'd1;
            s_axi_arvalid = 1'b1; s_axi_rready = 1'b0;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;
            s_axi_arvalid = 1'b0;
            for (beat = 0; beat < 2; beat = beat + 1) begin
                wait (s_axi_rvalid);
                repeat (2) @(posedge axi_clk);
                check("burst RVALID under backpressure", {31'd0, s_axi_rvalid}, 32'd1);
                #1; s_axi_rready = 1'b1;
                @(posedge axi_clk);
                check("burst RDATA", s_axi_rdata, beat == 0 ? first : second);
                check("burst RRESP", {30'd0, s_axi_rresp}, {30'd0, response});
                check("burst RLAST", {31'd0, s_axi_rlast}, beat);
                #1; s_axi_rready = 1'b0;
            end
        end
    endtask

    task check(input [511:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin passed = passed + 1; $display("  PASS: %0s = 0x%08x", name, got); end
            else begin failed = failed + 1; $display("  FAIL: %0s = 0x%08x (expected 0x%08x)", name, got, exp); end
        end
    endtask

    reg [31:0] rd, ep_before, ep_after, s0;

    // Seam write strobes that reach the core (jtag_clk is axi_clk here).
    reg [31:0] core_writes = 32'h0;
    always @(posedge axi_clk) if (dut.u_ela.jtag_wr_en) core_writes <= core_writes + 1'b1;
    integer i;
    integer done_seen;

    initial begin
        s_axi_awvalid=0; s_axi_wvalid=0; s_axi_bready=0; s_axi_arvalid=0; s_axi_rready=0;
        s_axi_wstrb=4'hF; s_axi_awaddr=0; s_axi_wdata=0; s_axi_araddr=0; s_axi_arlen=0;
        repeat (6) @(posedge axi_clk);
        axi_rst = 1'b0; sample_rst = 1'b0;
        repeat (4) @(posedge axi_clk);

        axi_read_two_beats(16'h00FC, 0, 0, 2'b10);
        axi_read_two_beats(ADDR_CAPS - 16'd4, 0, 0, 2'b10);
        axi_read_two_beats(ADDR_CAPS, CAPS_MAGIC, 0, 2'b00);

        // ---- 1. lock registers survive the adapter's N+2 read capture --------
        axi_read(ADDR_CAPS, rd);
        check("CAPS over AXI reads the magic", rd, CAPS_MAGIC);
        check("CAPS read response is OKAY", {30'h0, last_rresp}, 32'h0);
        axi_read(ADDR_LOCK, rd);
        check("LOCK over AXI starts free", rd, 32'h0);

        // An ordinary core register straight after a lock register: proves the
        // combinational mux left nothing stale latched in the adapter.
        axi_read(ADDR_VERSION, rd);
        check("VERSION still reads correctly after a lock read", rd, `FCAPZ_ELA_VERSION_REG);
        axi_read(ADDR_DEPTH, rd);
        check("DEPTH still reads correctly", rd, DEPTH);

        // ---- 2. a lock write must never reach the core -----------------------
        ep_before = core_writes;
        axi_write(ADDR_LOCK, TOK_HOST);
        check("claim write response is OKAY", {30'h0, last_bresp}, 32'h0);
        @(posedge axi_clk); #1;
        ep_after = core_writes;
        check("a lock write never reaches the core", ep_after, ep_before);

        axi_read(ADDR_LOCK, rd);
        check("the claim landed and reads back", rd, TOK_HOST);

        // Control: an ordinary config write DOES reach the core, so the check
        // above is measuring a live signal rather than a dead one.
        ep_before = core_writes;
        axi_write(ADDR_TRIG_VALUE, TRIG_VAL);
        @(posedge axi_clk); #1;
        ep_after = core_writes;
        check("a config write does reach the core", ep_after, ep_before + 32'h1);

        // ---- 3. contention over the real bus ---------------------------------
        axi_write(ADDR_LOCK, TOK_CPU);
        axi_read (ADDR_LOCK, rd);
        check("a second master's claim does not steal the lock", rd, TOK_HOST);
        axi_write(ADDR_REL, TOK_CPU);
        axi_read (ADDR_LOCK, rd);
        check("a non-owner cannot release over AXI", rd, TOK_HOST);

        // ---- 4. the sequence a driver runs, lock held throughout -------------
        // The lock traffic above sits between config writes, so a lock write
        // that disturbed the core's settings would show up here.
        axi_write(ADDR_TRIG_MASK, 32'h0000_00FF);
        axi_read_two_beats(ADDR_TRIG_VALUE, TRIG_VAL, 32'h0000_00FF, 2'b00);
        axi_read (ADDR_TRIG_VALUE, rd);
        check("TRIG_VALUE survived the interleaved lock traffic", rd, TRIG_VAL);
        axi_write(ADDR_PRETRIG,  32'h0000_0002);
        axi_write(ADDR_POSTTRIG, 32'h0000_0004);
        axi_write(ADDR_CTRL,     32'h0000_0001);   // arm

        for (i = 0; i < 40 && !armed_out; i = i + 1) @(posedge sample_clk);
        check("armed with the lock held", {31'h0, armed_out}, 32'h1);

        // probe_ctr sweeps every value, so it reaches TRIG_VAL within 256 counts.
        done_seen = 0;
        for (i = 0; i < 2000 && done_seen == 0; i = i + 1) begin
            axi_read(ADDR_STATUS, rd);
            if (rd[2]) done_seen = 1;
        end
        check("capture triggered and completed", rd & 32'h6, 32'h6);
        check("irq_out asserted", {31'h0, irq_out}, 32'h1);

        // Sample readback through the data window, still holding the lock.
        axi_read(ADDR_DATA_BASE, s0);
        check("sample readback response is OKAY", {30'h0, last_rresp}, 32'h0);
        // With PRETRIG=2 the trigger sample sits two words into the window, and
        // probe_ctr makes the window a contiguous count sweep.
        axi_read(ADDR_DATA_BASE + 16'd8, rd);
        check("the trigger sample is at the pre-trigger offset", rd & 32'hFF, TRIG_VAL);
        check("the window is a contiguous sweep", (s0 + 32'd2) & 32'hFF, TRIG_VAL);

        // The lock is still ours after a whole capture.
        axi_read(ADDR_LOCK, rd);
        check("ownership survived the whole capture", rd, TOK_HOST);

        axi_write(ADDR_REL, TOK_HOST);
        axi_read (ADDR_LOCK, rd);
        check("the owner releases over AXI", rd, 32'h0);

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "fcapz_ela_axi lock testbench: failures detected");
        $finish;
    end

    initial begin
        #2000000;
        $display("  FAIL: timeout");
        $fatal(1, "fcapz_ela_axi lock testbench: timeout");
    end

endmodule
