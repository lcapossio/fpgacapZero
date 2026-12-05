// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Self-checking testbench for fcapz_ela_axi (ELA behind AXI4-Lite).
// Proves, over AXI with sample_clk != axi_clk (CDC exercised):
//   * register config round-trips through the full wrapper (1:1 map),
//   * arm over AXI reaches the capture domain (armed_out asserts),
//   * irq_out is idle-low when no capture has completed,
//   * coherent reset: pulsing axi_rst alone does NOT manufacture a phantom arm
//     (spike hazard 2 at wrapper level), and resets the whole core.
// Full capture -> irq assertion is covered by the core cocotb suite.
// Runs on iverilog -g2012.

`timescale 1ns/1ps
`include "fcapz_version.vh"

module fcapz_ela_axi_tb;

    localparam SAMPLE_W = 8;
    localparam DEPTH    = 16;

    localparam [15:0] ADDR_VERSION    = 16'h0000;
    localparam [15:0] ADDR_CTRL       = 16'h0004;
    localparam [15:0] ADDR_STATUS     = 16'h0008;
    localparam [15:0] ADDR_SAMPLE_W   = 16'h000C;
    localparam [15:0] ADDR_DEPTH      = 16'h0010;
    localparam [15:0] ADDR_PRETRIG    = 16'h0014;
    localparam [15:0] ADDR_POSTTRIG   = 16'h0018;
    localparam [15:0] ADDR_TRIG_VALUE = 16'h0024;
    localparam [15:0] ADDR_TRIG_MASK  = 16'h0028;

    integer passed = 0, failed = 0;

    // Distinct clocks: seam (axi) 10ns, sample 8ns -> exercises the config/arm CDC.
    reg axi_clk = 1'b0;    always #5 axi_clk = ~axi_clk;
    reg sample_clk = 1'b0; always #4 sample_clk = ~sample_clk;
    reg axi_rst = 1'b1;
    reg sample_rst = 1'b1;

    reg  [15:0] s_axi_awaddr;  reg s_axi_awvalid;  wire s_axi_awready;
    reg  [31:0] s_axi_wdata;   reg [3:0] s_axi_wstrb; reg s_axi_wvalid; wire s_axi_wready;
    wire [1:0]  s_axi_bresp;   wire s_axi_bvalid;   reg  s_axi_bready;
    reg  [15:0] s_axi_araddr; reg s_axi_arvalid;  wire s_axi_arready;
    wire [31:0] s_axi_rdata;   wire [1:0] s_axi_rresp; wire s_axi_rvalid; reg s_axi_rready;

    wire trigger_out, armed_out, irq_out;

    fcapz_ela_axi #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .DECIM_EN(1), .EXT_TRIG_EN(1)
    ) dut (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .s_sample_axi_araddr(16'd0), .s_sample_axi_arid(4'd0),
        .s_sample_axi_arlen(8'd0), .s_sample_axi_arsize(3'd2), .s_sample_axi_arburst(2'b01),
        .s_sample_axi_arvalid(1'b0), .s_sample_axi_arready(),
        .s_sample_axi_rdata(), .s_sample_axi_rid(), .s_sample_axi_rresp(),
        .s_sample_axi_rlast(), .s_sample_axi_rvalid(), .s_sample_axi_rready(1'b0),
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in({SAMPLE_W{1'b0}}),
        .trigger_in(1'b0), .trigger_out(trigger_out), .armed_out(armed_out),
        .irq_out(irq_out)
    );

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
            @(posedge axi_clk); #1;
            s_axi_bready = 1'b0;
        end
    endtask

    task axi_read(input [15:0] addr, output [31:0] data);
        begin
            @(posedge axi_clk); #1;
            s_axi_araddr = addr; s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;
            s_axi_arvalid = 1'b0;
            wait (s_axi_rvalid);
            @(posedge axi_clk); #1;
            data = s_axi_rdata; s_axi_rready = 1'b0;
        end
    endtask

    task check(input [511:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin passed = passed + 1; $display("  PASS: %0s = 0x%08x", name, got); end
            else begin failed = failed + 1; $display("  FAIL: %0s = 0x%08x (expected 0x%08x)", name, got, exp); end
        end
    endtask

    reg [31:0] rd;
    integer i;
    initial begin
        s_axi_awvalid=0; s_axi_wvalid=0; s_axi_bready=0; s_axi_arvalid=0; s_axi_rready=0;
        s_axi_wstrb=4'hF; s_axi_awaddr=0; s_axi_wdata=0; s_axi_araddr=0;
        repeat (6) @(posedge axi_clk);
        axi_rst = 1'b0; sample_rst = 1'b0;
        repeat (4) @(posedge axi_clk);

        // --- register access through the wrapper ---
        axi_read(ADDR_VERSION, rd);  check("VERSION", rd, `FCAPZ_ELA_VERSION_REG);
        axi_read(ADDR_SAMPLE_W, rd); check("SAMPLE_W", rd, SAMPLE_W);
        axi_read(ADDR_DEPTH, rd);    check("DEPTH", rd, DEPTH);

        axi_write(ADDR_TRIG_VALUE, 32'hCAFE_0042);
        axi_read (ADDR_TRIG_VALUE, rd); check("TRIG_VALUE round-trip", rd, 32'hCAFE_0042);
        axi_write(ADDR_TRIG_MASK, 32'h0000_00FF);
        axi_read (ADDR_TRIG_MASK, rd);  check("TRIG_MASK round-trip", rd, 32'h0000_00FF);

        // irq idle-low before any capture
        check("irq_out idle low", {31'h0, irq_out}, 32'h0);

        // --- arm over AXI, expect armed_out to assert in the sample domain ---
        axi_write(ADDR_PRETRIG,  32'h0000_0002);
        axi_write(ADDR_POSTTRIG, 32'h0000_0002);
        axi_write(ADDR_CTRL,     32'h0000_0001);   // arm
        // wait for the arm toggle to cross into the sample domain
        for (i = 0; i < 40 && !armed_out; i = i + 1) @(posedge sample_clk);
        check("armed_out after AXI arm", {31'h0, armed_out}, 32'h1);
        // STATUS armed bit visible over AXI too
        axi_read(ADDR_STATUS, rd);
        check("STATUS armed bit", rd & 32'h1, 32'h1);

        // --- coherent reset: pulse axi_rst alone; whole core resets, no phantom ---
        @(posedge axi_clk); #1; axi_rst = 1'b1;
        repeat (4) @(posedge axi_clk);
        @(posedge axi_clk); #1; axi_rst = 1'b0;
        // let both domains release and settle
        repeat (20) @(posedge sample_clk);
        check("armed_out cleared by reset", {31'h0, armed_out}, 32'h0);
        check("irq_out low after reset", {31'h0, irq_out}, 32'h0);

        // --- pure phantom check: from idle, pulse axi_rst alone again ---
        repeat (10) @(posedge sample_clk);
        @(posedge axi_clk); #1; axi_rst = 1'b1;
        repeat (3) @(posedge axi_clk);
        @(posedge axi_clk); #1; axi_rst = 1'b0;
        repeat (30) @(posedge sample_clk);
        check("no phantom arm after lone axi_rst", {31'h0, armed_out}, 32'h0);
        check("no phantom irq after lone axi_rst", {31'h0, irq_out}, 32'h0);

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "fcapz_ela_axi testbench: failures detected");
        $finish;
    end

    initial begin
        #200000;
        $display("  FAIL: timeout");
        $fatal(1, "timeout");
    end

endmodule
