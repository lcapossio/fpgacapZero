// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Self-checking testbench: fcapz_axil_regbus -> fcapz_ela over AXI4-Lite.
// Proves the AXI->seam bridge: register round-trips, read-only ID registers,
// the seam read latency (control regs + the deeper USER1 data-window pipeline),
// and that the register map is byte-address 1:1. Also captures a counter and
// reads the samples back through the AXI data window (addr >= ADDR_DATA_BASE).
// Runs on iverilog -g2012.  seam clock == axi_clk (the wrapper's reclock case).

`timescale 1ns/1ps
`include "fcapz_version.vh"

module fcapz_axil_regbus_tb #(
    parameter RD_PIPE = 0  // 1: core with SEAM_RD_PIPE, bridge with EXTRA_RD_WAIT
);

    localparam SAMPLE_W = 8;
    localparam DEPTH    = 16;

    // Register offsets (mirror fcapz_ela localparams; 1:1 byte address).
    localparam [15:0] ADDR_VERSION    = 16'h0000;
    localparam [15:0] ADDR_CTRL       = 16'h0004;
    localparam [15:0] ADDR_STATUS     = 16'h0008;
    localparam [15:0] ADDR_SAMPLE_W   = 16'h000C;
    localparam [15:0] ADDR_DEPTH      = 16'h0010;
    localparam [15:0] ADDR_PRETRIG    = 16'h0014;
    localparam [15:0] ADDR_POSTTRIG   = 16'h0018;
    localparam [15:0] ADDR_CAPTURE_LEN= 16'h001C;
    localparam [15:0] ADDR_TRIG_MODE  = 16'h0020;
    localparam [15:0] ADDR_TRIG_VALUE = 16'h0024;
    localparam [15:0] ADDR_TRIG_MASK  = 16'h0028;
    localparam [15:0] ADDR_DATA_BASE  = 16'h0100;   // USER1 sample data window

    integer passed = 0, failed = 0;

    reg axi_clk = 1'b0;
    reg axi_rst = 1'b1;
    always #5 axi_clk = ~axi_clk;   // 100 MHz

    // AXI4-Lite master-driven signals
    reg  [15:0] s_axi_awaddr;  reg s_axi_awvalid;  wire s_axi_awready;
    reg  [31:0] s_axi_wdata;   reg [3:0] s_axi_wstrb; reg s_axi_wvalid; wire s_axi_wready;
    wire [1:0]  s_axi_bresp;   wire s_axi_bvalid;   reg  s_axi_bready;
    reg  [15:0] s_axi_araddr;  reg [7:0] s_axi_arlen; reg s_axi_arvalid;  wire s_axi_arready;
    wire [31:0] s_axi_rdata;   wire [1:0] s_axi_rresp; wire s_axi_rlast; wire s_axi_rvalid; reg s_axi_rready;

    // Seam between bridge and core
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    fcapz_axil_regbus #(.ADDR_W(16), .EXTRA_RD_WAIT(RD_PIPE)) u_bridge (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(s_axi_arlen), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(s_axi_rlast), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata), .reg_rst(1'b0)
    );

    // Free-running probe counter for the sample-readback test (gated by probe_run
    // so the register round-trip tests above see a quiet, unarmed core).
    reg [SAMPLE_W-1:0] probe_in = {SAMPLE_W{1'b0}};
    reg                probe_run = 1'b0;
    always @(posedge axi_clk) if (probe_run) probe_in <= probe_in + 1'b1;

    // Seam clock == axi_clk; seam reset == axi_rst (coherent-reset case).
    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .DECIM_EN(1), .EXT_TRIG_EN(1),
        .SEAM_RD_PIPE(RD_PIPE)
    ) u_ela (
        .sample_clk(axi_clk), .sample_rst(axi_rst),
        .probe_in(probe_in),
        .trigger_in(1'b0), .trigger_out(), .armed_out(),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(), .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .jtag_clk(axi_clk), .jtag_rst(axi_rst),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en),
        .jtag_addr(reg_addr), .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr({$clog2(DEPTH){1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr()
    );

    // ---- AXI4-Lite master tasks ----
    // Master handshake pattern: assert valid, wait until the slave's ready is
    // observed high, then let the clock edge complete the transfer and deassert.
    // (Sampling ready *after* the edge would miss it — the slave registers ready
    // low on the same-edge handshake.)
    task axi_write(input [15:0] addr, input [31:0] data);
        begin
            @(posedge axi_clk); #1;
            s_axi_awaddr = addr; s_axi_awvalid = 1'b1;
            s_axi_wdata  = data; s_axi_wstrb = 4'hF; s_axi_wvalid = 1'b1;
            s_axi_bready = 1'b1;
            wait (s_axi_awready && s_axi_wready);   // both high together in S_IDLE
            @(posedge axi_clk); #1;                 // transfer edge
            s_axi_awvalid = 1'b0; s_axi_wvalid = 1'b0;
            wait (s_axi_bvalid);
            @(posedge axi_clk); #1;                 // B handshake edge
            s_axi_bready = 1'b0;
        end
    endtask

    task axi_read(input [15:0] addr, output [31:0] data);
        begin
            @(posedge axi_clk); #1;
            s_axi_araddr = addr; s_axi_arlen = 8'd0; s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;                 // AR transfer edge
            s_axi_arvalid = 1'b0;
            wait (s_axi_rvalid);
            @(posedge axi_clk); #1;                 // R handshake edge
            data = s_axi_rdata; s_axi_rready = 1'b0;
        end
    endtask

    // AXI4 read burst: len+1 beats starting at addr, into burst_data[0..len].
    // Checks RLAST is asserted on (and only on) the final beat.
    reg [31:0] burst_data [0:255];
    task axi_burst_read(input [15:0] addr, input [7:0] len);
        integer b;
        begin
            @(posedge axi_clk); #1;
            s_axi_araddr = addr; s_axi_arlen = len; s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;                 // AR transfer edge
            s_axi_arvalid = 1'b0;
            for (b = 0; b <= len; b = b + 1) begin
                wait (s_axi_rvalid); #1;            // beat presented; sample before edge
                burst_data[b] = s_axi_rdata;
                if (s_axi_rlast !== (b == len)) begin
                    failed = failed + 1;
                    $display("  FAIL: RLAST=%b on burst beat %0d/%0d", s_axi_rlast, b, len);
                end
                @(posedge axi_clk); #1;             // R handshake edge
            end
            s_axi_rready = 1'b0;
        end
    endtask

    task check(input [255:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin
                passed = passed + 1;
                $display("  PASS: %0s = 0x%08x", name, got);
            end else begin
                failed = failed + 1;
                $display("  FAIL: %0s = 0x%08x (expected 0x%08x)", name, got, exp);
            end
        end
    endtask

    reg [31:0] rd;
    integer i;
    initial begin
        s_axi_awvalid = 0; s_axi_wvalid = 0; s_axi_bready = 0;
        s_axi_arvalid = 0; s_axi_rready = 0; s_axi_wstrb = 4'hF;
        s_axi_awaddr = 0; s_axi_wdata = 0; s_axi_araddr = 0; s_axi_arlen = 0;
        repeat (4) @(posedge axi_clk);
        axi_rst = 1'b0;
        repeat (2) @(posedge axi_clk);

        // --- read-only identity/parameter registers ---
        axi_read(ADDR_VERSION, rd);
        check("VERSION", rd, `FCAPZ_ELA_VERSION_REG);
        axi_read(ADDR_SAMPLE_W, rd);
        check("SAMPLE_W", rd, SAMPLE_W);
        axi_read(ADDR_DEPTH, rd);
        check("DEPTH", rd, DEPTH);

        // --- writable register round-trips (proves AW/W/B + AR/R + 1:1 map) ---
        axi_write(ADDR_PRETRIG, 32'h0000_0005);
        axi_read (ADDR_PRETRIG, rd);
        check("PRETRIG round-trip", rd, 32'h0000_0005);

        axi_write(ADDR_POSTTRIG, 32'h0000_0007);
        axi_read (ADDR_POSTTRIG, rd);
        check("POSTTRIG round-trip", rd, 32'h0000_0007);

        axi_write(ADDR_TRIG_VALUE, 32'hDEAD_BEEF);
        axi_read (ADDR_TRIG_VALUE, rd);
        check("TRIG_VALUE round-trip", rd, 32'hDEAD_BEEF);

        axi_write(ADDR_TRIG_MASK, 32'h0000_00FF);
        axi_read (ADDR_TRIG_MASK, rd);
        check("TRIG_MASK round-trip", rd, 32'h0000_00FF);

        // --- CTRL write + readback (bits held in seam domain) ---
        axi_write(ADDR_CTRL, 32'h0000_0000);
        axi_read (ADDR_CTRL, rd);
        check("CTRL readback", rd, 32'h0000_0000);

        // --- STATUS readable (armed=0 before arming); just exercise the path ---
        axi_read(ADDR_STATUS, rd);
        check("STATUS (idle, armed=0)", rd & 32'h1, 32'h0);

        // --- back-to-back writes then reads (no bus stall bug) ---
        axi_write(ADDR_PRETRIG, 32'h0000_0002);
        axi_write(ADDR_POSTTRIG, 32'h0000_0003);
        axi_read (ADDR_PRETRIG, rd);
        check("PRETRIG after b2b", rd, 32'h0000_0002);
        axi_read (ADDR_POSTTRIG, rd);
        check("POSTTRIG after b2b", rd, 32'h0000_0003);

        // --- BRESP/RRESP are OKAY ---
        check("last BRESP OKAY", {30'h0, s_axi_bresp}, 32'h0);
        check("last RRESP OKAY", {30'h0, s_axi_rresp}, 32'h0);

        // --- sample readback through the AXI data window (deeper read latency) ---
        // Value-trigger a counter capture: pre=2, post=3, trig value=0x20.
        // Expected 6-sample window = [0x1e,0x1f,0x20,0x21,0x22,0x23].
        axi_write(ADDR_PRETRIG,   32'h0000_0002);
        axi_write(ADDR_POSTTRIG,  32'h0000_0003);
        axi_write(ADDR_TRIG_MODE, 32'h0000_0001);   // value trigger
        axi_write(ADDR_TRIG_VALUE,32'h0000_0020);
        axi_write(ADDR_TRIG_MASK, 32'h0000_00FF);
        probe_run = 1'b1;                            // start the counter (probe_in==0)
        axi_write(ADDR_CTRL, 32'h0000_0001);         // arm
        // poll STATUS.done over AXI
        rd = 0;
        for (i = 0; i < 400 && !(rd & 32'h4); i = i + 1) axi_read(ADDR_STATUS, rd);
        check("capture done (data window)", rd & 32'h4, 32'h4);
        probe_run = 1'b0;
        axi_read(ADDR_CAPTURE_LEN, rd);
        check("CAPTURE_LEN", rd, 32'd6);
        axi_read(ADDR_DATA_BASE + 16'd0,  rd); check("sample[0] window", rd & 32'hFF, 32'h1e);
        axi_read(ADDR_DATA_BASE + 16'd4,  rd); check("sample[1] window", rd & 32'hFF, 32'h1f);
        axi_read(ADDR_DATA_BASE + 16'd8,  rd); check("sample[2] window", rd & 32'hFF, 32'h20);
        axi_read(ADDR_DATA_BASE + 16'd12, rd); check("sample[3] window", rd & 32'hFF, 32'h21);
        axi_read(ADDR_DATA_BASE + 16'd16, rd); check("sample[4] window", rd & 32'hFF, 32'h22);
        axi_read(ADDR_DATA_BASE + 16'd20, rd); check("sample[5] window", rd & 32'hFF, 32'h23);

        // --- same 6-sample window read back as ONE AXI4 read burst ---
        // A single AR (arlen=5) must return the identical ordered sequence, with
        // RLAST only on the final beat (checked inside axi_burst_read).
        axi_burst_read(ADDR_DATA_BASE, 8'd5);
        check("burst sample[0]", burst_data[0] & 32'hFF, 32'h1e);
        check("burst sample[1]", burst_data[1] & 32'hFF, 32'h1f);
        check("burst sample[2]", burst_data[2] & 32'hFF, 32'h20);
        check("burst sample[3]", burst_data[3] & 32'hFF, 32'h21);
        check("burst sample[4]", burst_data[4] & 32'hFF, 32'h22);
        check("burst sample[5]", burst_data[5] & 32'hFF, 32'h23);

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "AXI-Lite regbus testbench: failures detected");
        $finish;
    end

    // watchdog
    initial begin
        #100000;
        $display("  FAIL: timeout");
        $fatal(1, "timeout");
    end

endmodule
