// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Self-checking testbench for fcapz_seam_lock (advisory ownership lock).
//
// Two DUTs are instantiated side by side: LOCK_EN=1 (the lock) and LOCK_EN=0
// (the bypass), both in front of a stub core model.  The bypass instance is not
// decoration -- LOCK_EN=0 is the default every existing build uses, so
// "transparent when disabled" is the property that keeps the lock from regressing
// those builds, and it is checked on the same stimulus.
//
// Beyond the obvious claim/release behaviour, the checks that matter are:
//   * a claim against a live owner leaves ownership UNCHANGED (the loser must be
//     able to detect the loss, which is the whole advisory contract);
//   * token 0 is rejected, because 0 is the "free" encoding;
//   * a non-owner cannot release;
//   * CAPS distinguishes "not implemented" from "free" -- without it a driver
//     on a LOCK_EN=0 build reads owner=0 and concludes it won;
//   * NO write to a lock address ever reaches the core.  The lock's registers
//     sit on top of the core's DATA window, so a leaked write would land in
//     whatever the core decodes there;
//   * the return path is combinational, adding no pipeline stage, so the front
//     end's N+2 read-capture contract still holds.
//
// Runs on iverilog -g2012.

`timescale 1ns/1ps

module fcapz_seam_lock_tb;

    localparam [15:0] ADDR_CAPS = 16'hFFF4;
    localparam [15:0] ADDR_LOCK = 16'hFFF8;
    localparam [15:0] ADDR_REL  = 16'hFFFC;
    localparam [31:0] CAPS_MAGIC = 32'h4C4B_0001;
    localparam [31:0] FORCE_KEY  = 32'h464F_5243;

    localparam [15:0] ADDR_CORE = 16'h0024;   // an ordinary core register

    integer passed = 0, failed = 0;

    reg clk = 1'b0; always #5 clk = ~clk;
    reg rst = 1'b1;

    reg         u_wr_en, u_rd_en;
    reg  [15:0] u_addr;
    reg  [31:0] u_wdata;

    // ---- LOCK_EN=1 instance -------------------------------------------------
    wire [31:0] u_rdata_on;
    wire        d_wr_en_on, d_rd_en_on;
    wire [15:0] d_addr_on;
    wire [31:0] d_wdata_on, d_rdata_on, owner_on;

    fcapz_seam_lock #(.LOCK_EN(1)) dut_on (
        .clk(clk), .rst(rst),
        .u_wr_en(u_wr_en), .u_rd_en(u_rd_en), .u_addr(u_addr),
        .u_wdata(u_wdata), .u_rdata(u_rdata_on),
        .d_wr_en(d_wr_en_on), .d_rd_en(d_rd_en_on), .d_addr(d_addr_on),
        .d_wdata(d_wdata_on), .d_rdata(d_rdata_on),
        .lock_owner(owner_on)
    );

    // ---- LOCK_EN=0 instance (the default every existing build uses) ---------
    wire [31:0] u_rdata_off;
    wire        d_wr_en_off, d_rd_en_off;
    wire [15:0] d_addr_off;
    wire [31:0] d_wdata_off, d_rdata_off, owner_off;

    fcapz_seam_lock #(.LOCK_EN(0)) dut_off (
        .clk(clk), .rst(rst),
        .u_wr_en(u_wr_en), .u_rd_en(u_rd_en), .u_addr(u_addr),
        .u_wdata(u_wdata), .u_rdata(u_rdata_off),
        .d_wr_en(d_wr_en_off), .d_rd_en(d_rd_en_off), .d_addr(d_addr_off),
        .d_wdata(d_wdata_off), .d_rdata(d_rdata_off),
        .lock_owner(owner_off)
    );

    // ---- Stub core: a tiny register file plus a write counter.
    // The counter is what proves lock writes never reach the core.
    reg [31:0] core_mem_on, core_mem_off;
    reg [31:0] core_writes_on, core_writes_off;

    always @(posedge clk or posedge rst) begin
        if (rst) begin
            core_mem_on <= 32'h0; core_writes_on <= 32'h0;
        end else if (d_wr_en_on) begin
            core_writes_on <= core_writes_on + 1'b1;
            if (d_addr_on == ADDR_CORE) core_mem_on <= d_wdata_on;
        end
    end
    always @(posedge clk or posedge rst) begin
        if (rst) begin
            core_mem_off <= 32'h0; core_writes_off <= 32'h0;
        end else if (d_wr_en_off) begin
            core_writes_off <= core_writes_off + 1'b1;
            if (d_addr_off == ADDR_CORE) core_mem_off <= d_wdata_off;
        end
    end

    // Core read mux: ADDR_CORE returns the stored word, everything else 0 --
    // including the lock addresses, so the bypass instance genuinely reads 0
    // there (the "not implemented" answer).
    assign d_rdata_on  = (d_addr_on  == ADDR_CORE) ? core_mem_on  : 32'h0;
    assign d_rdata_off = (d_addr_off == ADDR_CORE) ? core_mem_off : 32'h0;

    integer total_writes = 0;

    task seam_write(input [15:0] addr, input [31:0] data);
        begin
            total_writes = total_writes + 1;
            @(posedge clk); #1;
            u_addr = addr; u_wdata = data; u_wr_en = 1'b1;
            @(posedge clk); #1;
            u_wr_en = 1'b0;
        end
    endtask

    // Reads are combinational on the held address, mirroring how the adapter
    // parks reg_addr across S_RD..S_RCAP.
    task seam_read(input [15:0] addr, output [31:0] data);
        begin
            @(posedge clk); #1;
            u_addr = addr; u_rd_en = 1'b1;
            #1; data = u_rdata_on;
            @(posedge clk); #1;
            u_rd_en = 1'b0;
        end
    endtask

    task check(input [511:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin passed = passed + 1; $display("  PASS: %0s = 0x%08x", name, got); end
            else begin failed = failed + 1; $display("  FAIL: %0s = 0x%08x (expected 0x%08x)", name, got, exp); end
        end
    endtask

    localparam [31:0] TOK_A = 32'hA1A1_0001;   // "CPU"
    localparam [31:0] TOK_B = 32'hB2B2_0002;   // "JTAG host"

    reg [31:0] rd, w_before, w_after;

    initial begin
        u_wr_en=0; u_rd_en=0; u_addr=0; u_wdata=0;
        repeat (4) @(posedge clk);
        rst = 1'b0;
        repeat (2) @(posedge clk);

        // ---- capability discovery -------------------------------------------
        seam_read(ADDR_CAPS, rd);
        check("CAPS reads magic when LOCK_EN=1", rd, CAPS_MAGIC);
        #1;
        check("CAPS reads 0 when LOCK_EN=0 (not implemented)", u_rdata_off, 32'h0);

        seam_read(ADDR_LOCK, rd);
        check("lock starts free", rd, 32'h0);

        seam_write(ADDR_LOCK, FORCE_KEY);
        seam_read (ADDR_LOCK, rd);
        check("force-release key cannot be claimed as a token", rd, 32'h0);

        // ---- claim / contend -------------------------------------------------
        seam_write(ADDR_LOCK, TOK_A);
        seam_read (ADDR_LOCK, rd);
        check("A's claim on a free lock succeeds", rd, TOK_A);

        seam_write(ADDR_LOCK, TOK_B);            // B contends
        seam_read (ADDR_LOCK, rd);
        check("B's claim against a live owner leaves ownership unchanged", rd, TOK_A);

        seam_write(ADDR_LOCK, TOK_A);            // idempotent re-claim
        seam_read (ADDR_LOCK, rd);
        check("A re-claiming its own lock is idempotent", rd, TOK_A);

        seam_write(ADDR_LOCK, 32'h0);            // token 0 is not a claim
        seam_read (ADDR_LOCK, rd);
        check("token 0 is rejected as a claim", rd, TOK_A);

        // ---- release ---------------------------------------------------------
        seam_write(ADDR_REL, TOK_B);             // non-owner tries to release
        seam_read (ADDR_LOCK, rd);
        check("a non-owner cannot release", rd, TOK_A);

        seam_write(ADDR_REL, TOK_A);
        seam_read (ADDR_LOCK, rd);
        check("the owner can release", rd, 32'h0);

        seam_write(ADDR_LOCK, TOK_B);
        seam_read (ADDR_LOCK, rd);
        check("B can claim once the lock is free", rd, TOK_B);

        // ---- force release (revocation) --------------------------------------
        seam_write(ADDR_REL, FORCE_KEY);
        seam_read (ADDR_LOCK, rd);
        check("the force key breaks a lock held by someone else", rd, 32'h0);

        // ---- lock writes must never reach the core ---------------------------
        // The lock shadows core addresses, so its writes must stop here.
        w_before = core_writes_on;
        seam_write(ADDR_LOCK, TOK_A);            // accepted claim
        seam_write(ADDR_LOCK, TOK_B);            // rejected claim
        seam_write(ADDR_REL,  TOK_B);            // rejected release
        seam_write(ADDR_REL,  TOK_A);            // accepted release
        seam_write(ADDR_CAPS, 32'hDEAD_BEEF);    // write to a RO lock reg
        w_after = core_writes_on;
        check("no lock write of any kind reaches the core", w_after - w_before, 32'd0);

        // ---- ordinary traffic is untouched -----------------------------------
        w_before = core_writes_on;
        seam_write(ADDR_CORE, 32'h1234_5678);
        w_after = core_writes_on;
        check("an ordinary write still reaches the core", w_after - w_before, 32'd1);
        seam_read(ADDR_CORE, rd);
        check("an ordinary read still returns core data", rd, 32'h1234_5678);
        check("the core saw the ordinary write", core_mem_on, 32'h1234_5678);

        // LOCK_EN=0 must be indistinguishable from no shim at all.
        check("bypass passed the same ordinary write", core_mem_off, 32'h1234_5678);
        // Transparency, stated exactly: with LOCK_EN=0 EVERY write the tb issued
        // reached the core, including all the lock-register traffic.
        check("bypass passed every write through", core_writes_off, total_writes);

        // ---- ownership survives everything except seam reset ------------------
        seam_write(ADDR_LOCK, TOK_A);
        seam_read (ADDR_LOCK, rd);
        check("A holds the lock again", rd, TOK_A);
        // Ordinary traffic (as force_idle's CTRL soft reset would be) must not
        // drop the claim -- force_idle runs mid-sequence while the caller owns it.
        seam_write(16'h0004, 32'h2);             // CTRL soft reset, passes through
        seam_read (ADDR_LOCK, rd);
        check("a CTRL soft reset does not drop ownership", rd, TOK_A);

        @(posedge clk); #1; rst = 1'b1;
        repeat (2) @(posedge clk); #1; rst = 1'b0;
        repeat (2) @(posedge clk);
        seam_read(ADDR_LOCK, rd);
        check("seam reset clears ownership", rd, 32'h0);

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "fcapz_seam_lock testbench: failures detected");
        $finish;
    end

    initial begin
        #200000;
        $fatal(1, "fcapz_seam_lock testbench: timeout");
    end

endmodule
