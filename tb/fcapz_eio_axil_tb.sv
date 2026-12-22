// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Self-checking testbench for fcapz_eio_axil (EIO behind AXI4-Lite).  P3a.
//
// The acceptance criterion is EIO in/out parity vs. the JTAG path, so this bench
// is built as a differential test rather than a list of expected constants: a
// REFERENCE bare fcapz_eio is driven directly on its jtag_* seam alongside the
// AXI-wrapped DUT, both fed the same probe_in and the same register traffic, and
// every readback is compared word-for-word.  A wrapper that mangled an address,
// dropped a write strobe or mis-padded a partial word would diverge from the
// reference even if it looked self-consistent.
//
// Also covered:
//   * probe_out actually reaches the fabric port (not just the register file),
//   * probe_in reaches the host after the core's 2-FF synchroniser,
//   * an AR burst walks the IN[] words -- the regbus burst path applied to a
//     core with NO data window, which is what makes P0's adapter core-agnostic,
//   * a lone axi_rst clears the output registers and drops probe_out.
//
// Widths are deliberately non-multiples of 32 (IN_W=65, OUT_W=33) so the core's
// word padding is exercised on both paths.
// Runs on iverilog -g2012.

`timescale 1ns/1ps
`include "fcapz_version.vh"

module fcapz_eio_axil_tb;

    localparam IN_W  = 65;
    localparam OUT_W = 33;
    localparam IN_WORDS  = (IN_W  + 31) / 32;
    localparam OUT_WORDS = (OUT_W + 31) / 32;

    localparam [15:0] ADDR_VERSION  = 16'h0000;
    localparam [15:0] ADDR_IN_W     = 16'h0004;
    localparam [15:0] ADDR_OUT_W    = 16'h0008;
    localparam [15:0] ADDR_IN_BASE  = 16'h0010;
    localparam [15:0] ADDR_OUT_BASE = 16'h0100;

    integer passed = 0, failed = 0;

    reg axi_clk = 1'b0;  always #5 axi_clk = ~axi_clk;
    reg axi_rst = 1'b1;

    reg  [15:0] s_axi_awaddr;  reg s_axi_awvalid;  wire s_axi_awready;
    reg  [31:0] s_axi_wdata;   reg [3:0] s_axi_wstrb; reg s_axi_wvalid; wire s_axi_wready;
    wire [1:0]  s_axi_bresp;   wire s_axi_bvalid;   reg  s_axi_bready;
    reg  [15:0] s_axi_araddr;  reg [7:0] s_axi_arlen; reg s_axi_arvalid;  wire s_axi_arready;
    wire [31:0] s_axi_rdata;   wire [1:0] s_axi_rresp; wire s_axi_rlast; wire s_axi_rvalid; reg s_axi_rready;

    reg  [IN_W-1:0]  probe_in;
    wire [OUT_W-1:0] probe_out;

    fcapz_eio_axil #(
        .IN_W(IN_W), .OUT_W(OUT_W)
    ) dut (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(s_axi_arlen), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(s_axi_rlast), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .probe_in(probe_in), .probe_out(probe_out)
    );

    // ---- Reference: the same EIO on its native JTAG-style seam ----------------
    reg         ref_wr_en;
    reg  [15:0] ref_addr;
    reg  [31:0] ref_wdata;
    wire [31:0] ref_rdata;
    wire [OUT_W-1:0] ref_probe_out;
    wire        ref_rst;

    // Same reset treatment as the wrapper gives the core, so the two cores see
    // the same release instant and a comparison cannot be a reset-skew artefact.
    reset_sync u_ref_rst (.clk(axi_clk), .arst(axi_rst), .srst(ref_rst));

    fcapz_eio #(.IN_W(IN_W), .OUT_W(OUT_W)) u_ref (
        .probe_in(probe_in), .probe_out(ref_probe_out),
        .jtag_clk(axi_clk), .jtag_rst(ref_rst),
        .jtag_wr_en(ref_wr_en), .jtag_addr(ref_addr),
        .jtag_wdata(ref_wdata), .jtag_rdata(ref_rdata)
    );

    // ---- BFMs -----------------------------------------------------------------
    task axi_write(input [15:0] addr, input [31:0] data, input [3:0] strobes = 4'hF);
        begin
            @(posedge axi_clk); #1;
            s_axi_awaddr = addr; s_axi_awvalid = 1'b1;
            s_axi_wdata  = data; s_axi_wstrb = strobes; s_axi_wvalid = 1'b1;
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
            s_axi_araddr = addr; s_axi_arlen = 8'd0; s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;
            s_axi_arvalid = 1'b0;
            wait (s_axi_rvalid);
            @(posedge axi_clk); #1;
            data = s_axi_rdata; s_axi_rready = 1'b0;
        end
    endtask

    task ref_write(input [15:0] addr, input [31:0] data);
        begin
            @(posedge axi_clk); #1;
            ref_addr = addr; ref_wdata = data; ref_wr_en = 1'b1;
            @(posedge axi_clk); #1;
            ref_wr_en = 1'b0;
        end
    endtask

    task ref_read(input [15:0] addr, output [31:0] data);
        begin
            ref_addr = addr; #1; data = ref_rdata;
        end
    endtask

    task check(input [511:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin passed = passed + 1; $display("  PASS: %0s = 0x%08x", name, got); end
            else begin failed = failed + 1; $display("  FAIL: %0s = 0x%08x (expected 0x%08x)", name, got, exp); end
        end
    endtask

    // Read one register over BOTH paths and require they agree.
    task check_parity(input [511:0] name, input [15:0] addr);
        reg [31:0] a, b;
        begin
            axi_read(addr, a);
            ref_read(addr, b);
            if (a === b) begin
                passed = passed + 1;
                $display("  PASS: %0s @0x%04x: AXI == JTAG = 0x%08x", name, addr, a);
            end else begin
                failed = failed + 1;
                $display("  FAIL: %0s @0x%04x: AXI = 0x%08x, JTAG = 0x%08x", name, addr, a, b);
            end
        end
    endtask

    task check_probe_out(input [511:0] name);
        begin
            if (probe_out === ref_probe_out) begin
                passed = passed + 1;
                $display("  PASS: %0s: probe_out == JTAG path = 0x%0h", name, probe_out);
            end else begin
                failed = failed + 1;
                $display("  FAIL: %0s: probe_out = 0x%0h, JTAG path = 0x%0h",
                         name, probe_out, ref_probe_out);
            end
        end
    endtask

    reg [31:0] rd;
    reg [31:0] burst_word [0:7];
    reg [31:0] seed;
    integer i, beats;
    initial begin
        s_axi_awvalid=0; s_axi_wvalid=0; s_axi_bready=0; s_axi_arvalid=0; s_axi_rready=0;
        s_axi_wstrb=4'hF; s_axi_awaddr=0; s_axi_wdata=0; s_axi_araddr=0; s_axi_arlen=0;
        ref_wr_en=0; ref_addr=0; ref_wdata=0;
        probe_in = {IN_W{1'b0}};
        repeat (6) @(posedge axi_clk);
        axi_rst = 1'b0;
        repeat (6) @(posedge axi_clk);

        // --- identity, straight through the wrapper ---
        axi_read(ADDR_VERSION, rd); check("VERSION", rd, `FCAPZ_EIO_VERSION_REG);
        check("VERSION core_id is 'IO'", rd & 32'h0000_FFFF, 32'h0000_494F);
        axi_read(ADDR_IN_W,  rd);   check("EIO_IN_W", rd, IN_W);
        axi_read(ADDR_OUT_W, rd);   check("EIO_OUT_W", rd, OUT_W);

        axi_write(ADDR_OUT_BASE, 32'hAABB_CCDD, 4'b0001);
        check("partial OUT write returns SLVERR", {30'd0, s_axi_bresp}, 32'd2);
        axi_read(ADDR_OUT_BASE, rd);
        check("partial OUT write leaves the register clear", rd, 32'd0);
        check_probe_out("after rejected partial write");

        axi_write(ADDR_OUT_BASE + 16'd1, 32'hAABB_CCDD);
        check("unaligned OUT write returns SLVERR", {30'd0, s_axi_bresp}, 32'd2);
        axi_read(ADDR_OUT_BASE, rd);
        check("unaligned OUT write leaves the register clear", rd, 32'd0);
        check_probe_out("after rejected unaligned write");
        for (i = 1; i < 4; i = i + 1) begin
            axi_read(ADDR_VERSION + i, rd);
            check("unaligned read returns SLVERR", {30'd0, s_axi_rresp}, 32'd2);
        end
        axi_read(ADDR_VERSION, rd);
        check("aligned read after them returns OKAY", {30'd0, s_axi_rresp}, 32'd0);

        // --- outputs: same writes down both paths, then compare everything ---
        for (i = 0; i < OUT_WORDS; i = i + 1) begin
            seed = 32'hA5A5_0000 + i * 32'h1111_1111;
            axi_write(ADDR_OUT_BASE + i * 4, seed);
            ref_write(ADDR_OUT_BASE + i * 4, seed);
        end
        for (i = 0; i < OUT_WORDS; i = i + 1) begin
            check_parity("OUT word readback", ADDR_OUT_BASE + i * 4);
        end
        // The port, not just the register file: OUT_W=33 means the top word is
        // truncated to one bit, which a naive wrapper could get wrong.
        check_probe_out("after OUT writes");

        // --- inputs: drive the fabric side, let the 2-FF sync settle, compare ---
        probe_in = {1'b1, 32'hDEAD_BEEF, 32'h1234_5678};
        repeat (6) @(posedge axi_clk);
        for (i = 0; i < IN_WORDS; i = i + 1) begin
            check_parity("IN word readback", ADDR_IN_BASE + i * 4);
        end
        axi_read(ADDR_IN_BASE + 0, rd); check("IN[0] value", rd, 32'h1234_5678);
        axi_read(ADDR_IN_BASE + 4, rd); check("IN[1] value", rd, 32'hDEAD_BEEF);
        axi_read(ADDR_IN_BASE + 8, rd); check("IN[2] value (padded)", rd, 32'h0000_0001);

        // --- AR burst over IN[]: the P0 regbus burst path on a buffer-less core ---
        beats = IN_WORDS;
        @(posedge axi_clk); #1;
        s_axi_araddr = ADDR_IN_BASE; s_axi_arlen = beats - 1;
        s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
        wait (s_axi_arready);
        @(posedge axi_clk); #1;
        s_axi_arvalid = 1'b0;
        i = 0;
        while (i < beats) begin
            @(posedge axi_clk); #1;
            if (s_axi_rvalid) begin
                burst_word[i] = s_axi_rdata;
                if (i == beats - 1) check("burst RLAST on final beat", {31'h0, s_axi_rlast}, 32'h1);
                else                check("burst RLAST low mid-burst", {31'h0, s_axi_rlast}, 32'h0);
                i = i + 1;
            end
        end
        s_axi_rready = 1'b0;
        check("burst IN[0]", burst_word[0], 32'h1234_5678);
        check("burst IN[1]", burst_word[1], 32'hDEAD_BEEF);
        check("burst IN[2]", burst_word[2], 32'h0000_0001);

        // --- reset drops the outputs on both paths ---
        @(posedge axi_clk); #1; axi_rst = 1'b1;
        repeat (4) @(posedge axi_clk);
        @(posedge axi_clk); #1; axi_rst = 1'b0;
        repeat (6) @(posedge axi_clk);
        check_probe_out("after reset");
        check("probe_out low bits cleared", {31'h0, |probe_out}, 32'h0);
        for (i = 0; i < OUT_WORDS; i = i + 1) begin
            axi_read(ADDR_OUT_BASE + i * 4, rd);
            check("OUT word cleared by reset", rd, 32'h0);
        end

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "fcapz_eio_axil testbench: failures detected");
        $finish;
    end

    initial begin
        #200000;
        $fatal(1, "fcapz_eio_axil testbench: timeout");
    end

endmodule
