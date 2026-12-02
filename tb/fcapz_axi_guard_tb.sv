// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tests the two example-level AXI slaves added for the P2a MicroBlaze bring-up:
//
//   fcapz_axi_guard   - enforces the transaction shapes the ELA register seam can
//                       actually service, so an unsupported one is answered with
//                       SLVERR instead of silently mis-serviced.
//   fcapz_axi_mailbox - a range-checked CPU<->host scratch slave (replaces the
//                       simulation-only tb/axi4_test_slave in silicon).
//
// The headline case is test 3: a rejected write burst must not leave a stranded
// W beat behind, because in the unguarded design that beat pairs with the NEXT
// write's address and corrupts it -- silently, and arbitrarily later.

module fcapz_axi_guard_tb;

    localparam RESP_OKAY   = 2'b00;
    localparam RESP_SLVERR = 2'b10;

    reg clk = 1'b0;
    reg rst = 1'b1;
    always #5 clk = ~clk;

    integer errors = 0;

    task check(input cond, input [511:0] name);
        begin
            if (cond) $display("  PASS  %0s", name);
            else begin
                $display("  FAIL  %0s", name);
                errors = errors + 1;
            end
        end
    endtask

    // =====================================================================
    // DUT 1: guard in front of the real reduced-interface regbus
    // =====================================================================
    reg  [31:0] g_awaddr, g_wdata, g_araddr;
    reg  [7:0]  g_awlen, g_arlen;
    reg  [2:0]  g_awsize, g_arsize;
    reg  [1:0]  g_awburst, g_arburst;
    reg  [3:0]  g_wstrb;
    reg         g_awvalid, g_wvalid, g_wlast, g_bready, g_arvalid, g_rready;
    wire        g_awready, g_wready, g_bvalid, g_arready, g_rvalid, g_rlast;
    wire [1:0]  g_bresp, g_rresp;
    wire [31:0] g_rdata;

    wire [15:0] m_awaddr, m_araddr;
    wire [31:0] m_wdata;
    wire [7:0]  m_arlen;
    wire [3:0]  m_wstrb;
    wire        m_awvalid, m_awready, m_wvalid, m_wready;
    wire        m_bvalid, m_bready, m_arvalid, m_arready;
    wire        m_rvalid, m_rready, m_rlast;
    wire [1:0]  m_bresp, m_rresp;
    wire [31:0] m_rdata;

    fcapz_axi_guard #(.ADDR_W(16)) dut_guard (
        .axi_clk(clk), .axi_rst(rst),
        .s_awaddr(g_awaddr), .s_awlen(g_awlen), .s_awsize(g_awsize),
        .s_awburst(g_awburst), .s_awvalid(g_awvalid), .s_awready(g_awready),
        .s_wdata(g_wdata), .s_wstrb(g_wstrb), .s_wlast(g_wlast),
        .s_wvalid(g_wvalid), .s_wready(g_wready),
        .s_bresp(g_bresp), .s_bvalid(g_bvalid), .s_bready(g_bready),
        .s_araddr(g_araddr), .s_arlen(g_arlen), .s_arsize(g_arsize),
        .s_arburst(g_arburst), .s_arvalid(g_arvalid), .s_arready(g_arready),
        .s_rdata(g_rdata), .s_rresp(g_rresp), .s_rlast(g_rlast),
        .s_rvalid(g_rvalid), .s_rready(g_rready),
        .m_awaddr(m_awaddr), .m_awvalid(m_awvalid), .m_awready(m_awready),
        .m_wdata(m_wdata), .m_wstrb(m_wstrb), .m_wvalid(m_wvalid), .m_wready(m_wready),
        .m_bresp(m_bresp), .m_bvalid(m_bvalid), .m_bready(m_bready),
        .m_araddr(m_araddr), .m_arlen(m_arlen), .m_arvalid(m_arvalid),
        .m_arready(m_arready),
        .m_rdata(m_rdata), .m_rresp(m_rresp), .m_rlast(m_rlast),
        .m_rvalid(m_rvalid), .m_rready(m_rready),
        .sample_arvalid(), .sample_arready(1'b0),
        .sample_rdata(32'd0), .sample_rresp(2'd0), .sample_rlast(1'b0),
        .sample_rvalid(1'b0), .sample_rready()
    );

    // The real seam adapter, so the guard is tested against the actual slave
    // behaviour rather than a convenient model.
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata;
    wire [31:0] seam_rdata;

    fcapz_axil_regbus #(.ADDR_W(16)) dut_regbus (
        .axi_clk(clk), .axi_rst(rst),
        .s_axi_awaddr(m_awaddr), .s_axi_awvalid(m_awvalid), .s_axi_awready(m_awready),
        .s_axi_wdata(m_wdata), .s_axi_wstrb(m_wstrb),
        .s_axi_wvalid(m_wvalid), .s_axi_wready(m_wready),
        .s_axi_bresp(m_bresp), .s_axi_bvalid(m_bvalid), .s_axi_bready(m_bready),
        .s_axi_araddr(m_araddr), .s_axi_arlen(m_arlen),
        .s_axi_arvalid(m_arvalid), .s_axi_arready(m_arready),
        .s_axi_rdata(m_rdata), .s_axi_rresp(m_rresp), .s_axi_rlast(m_rlast),
        .s_axi_rvalid(m_rvalid), .s_axi_rready(m_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(seam_rdata), .reg_rst(1'b0)
    );

    // Tiny register file on the seam (16 words at 0x00..0x3C).
    reg [31:0] seam_mem [0:15];
    assign seam_rdata = seam_mem[reg_addr[5:2]];
    integer si;
    always @(posedge clk) begin
        if (reg_wr_en) seam_mem[reg_addr[5:2]] <= reg_wdata;
    end

    // ---- AXI master tasks (guard side) ----
    task g_write(input [31:0] addr, input [7:0] len, input [2:0] size,
                 input [1:0] burst, input [3:0] strb, input [31:0] d0,
                 input [31:0] d1, output [1:0] resp);
        integer beat;
        begin
            @(posedge clk);
            g_awaddr <= addr; g_awlen <= len; g_awsize <= size;
            g_awburst <= burst; g_awvalid <= 1'b1;
            @(posedge clk);
            while (!g_awready) @(posedge clk);
            g_awvalid <= 1'b0;

            for (beat = 0; beat <= len; beat = beat + 1) begin
                g_wdata  <= (beat == 0) ? d0 : d1;
                g_wstrb  <= strb;
                g_wlast  <= (beat == len);
                g_wvalid <= 1'b1;
                @(posedge clk);
                while (!g_wready) @(posedge clk);
            end
            g_wvalid <= 1'b0; g_wlast <= 1'b0;

            g_bready <= 1'b1;
            @(posedge clk);
            while (!g_bvalid) @(posedge clk);
            resp = g_bresp;
            g_bready <= 1'b0;
            @(posedge clk);
        end
    endtask

    task g_read(input [31:0] addr, input [7:0] len, input [2:0] size,
                input [1:0] burst, output [31:0] first, output [1:0] resp,
                output integer beats);
        begin
            beats = 0; first = 32'hX; resp = RESP_OKAY;
            @(posedge clk);
            g_araddr <= addr; g_arlen <= len; g_arsize <= size;
            g_arburst <= burst; g_arvalid <= 1'b1;
            @(posedge clk);
            while (!g_arready) @(posedge clk);
            g_arvalid <= 1'b0;

            g_rready <= 1'b1;
            forever begin
                @(posedge clk);
                if (g_rvalid) begin
                    if (beats == 0) first = g_rdata;
                    if (g_rresp != RESP_OKAY) resp = g_rresp;
                    beats = beats + 1;
                    if (g_rlast) begin
                        g_rready <= 1'b0;
                        @(posedge clk);
                        disable g_read;
                    end
                end
            end
        end
    endtask

    // =====================================================================
    // DUT 2: the mailbox
    // =====================================================================
    reg  [31:0] b_awaddr, b_wdata, b_araddr;
    reg  [7:0]  b_awlen, b_arlen;
    reg  [2:0]  b_awsize, b_arsize;
    reg  [1:0]  b_awburst, b_arburst;
    reg  [3:0]  b_wstrb;
    reg         b_awvalid, b_wvalid, b_wlast, b_bready, b_arvalid, b_rready;
    wire        b_awready, b_wready, b_bvalid, b_arready, b_rvalid, b_rlast;
    wire [1:0]  b_bresp, b_rresp;
    wire [31:0] b_rdata;

    fcapz_axi_mailbox #(.NUM_WORDS(32)) dut_mbox (
        .clk(clk), .rst(rst),
        .s_axi_awaddr(b_awaddr), .s_axi_awlen(b_awlen), .s_axi_awsize(b_awsize),
        .s_axi_awburst(b_awburst), .s_axi_awvalid(b_awvalid), .s_axi_awready(b_awready),
        .s_axi_wdata(b_wdata), .s_axi_wstrb(b_wstrb), .s_axi_wlast(b_wlast),
        .s_axi_wvalid(b_wvalid), .s_axi_wready(b_wready),
        .s_axi_bresp(b_bresp), .s_axi_bvalid(b_bvalid), .s_axi_bready(b_bready),
        .s_axi_araddr(b_araddr), .s_axi_arlen(b_arlen), .s_axi_arsize(b_arsize),
        .s_axi_arburst(b_arburst), .s_axi_arvalid(b_arvalid), .s_axi_arready(b_arready),
        .s_axi_rdata(b_rdata), .s_axi_rresp(b_rresp), .s_axi_rlast(b_rlast),
        .s_axi_rvalid(b_rvalid), .s_axi_rready(b_rready)
    );

    task b_write(input [31:0] addr, input [3:0] strb, input [31:0] d,
                 output [1:0] resp);
        begin
            @(posedge clk);
            b_awaddr <= addr; b_awlen <= 8'd0; b_awsize <= 3'b010;
            b_awburst <= 2'b01; b_awvalid <= 1'b1;
            @(posedge clk);
            while (!b_awready) @(posedge clk);
            b_awvalid <= 1'b0;
            b_wdata <= d; b_wstrb <= strb; b_wlast <= 1'b1; b_wvalid <= 1'b1;
            @(posedge clk);
            while (!b_wready) @(posedge clk);
            b_wvalid <= 1'b0; b_wlast <= 1'b0;
            b_bready <= 1'b1;
            @(posedge clk);
            while (!b_bvalid) @(posedge clk);
            resp = b_bresp;
            b_bready <= 1'b0;
            @(posedge clk);
        end
    endtask

    task b_read(input [31:0] addr, input [7:0] len, output [31:0] first,
                output [1:0] resp, output integer beats);
        begin
            beats = 0; first = 32'hX; resp = RESP_OKAY;
            @(posedge clk);
            b_araddr <= addr; b_arlen <= len; b_arsize <= 3'b010;
            b_arburst <= 2'b01; b_arvalid <= 1'b1;
            @(posedge clk);
            while (!b_arready) @(posedge clk);
            b_arvalid <= 1'b0;
            b_rready <= 1'b1;
            forever begin
                @(posedge clk);
                if (b_rvalid) begin
                    if (beats == 0) first = b_rdata;
                    if (b_rresp != RESP_OKAY) resp = b_rresp;
                    beats = beats + 1;
                    if (b_rlast) begin
                        b_rready <= 1'b0;
                        @(posedge clk);
                        disable b_read;
                    end
                end
            end
        end
    endtask

    // =====================================================================
    // Stimulus
    // =====================================================================
    reg [1:0]  resp;
    reg [31:0] rd;
    integer    beats;

    initial begin
        g_awvalid = 0; g_wvalid = 0; g_wlast = 0; g_bready = 0;
        g_arvalid = 0; g_rready = 0;
        g_awaddr = 0; g_awlen = 0; g_awsize = 3'b010; g_awburst = 2'b01;
        g_wdata = 0; g_wstrb = 4'hF; g_araddr = 0; g_arlen = 0;
        g_arsize = 3'b010; g_arburst = 2'b01;
        b_awvalid = 0; b_wvalid = 0; b_wlast = 0; b_bready = 0;
        b_arvalid = 0; b_rready = 0;
        b_awaddr = 0; b_awlen = 0; b_awsize = 3'b010; b_awburst = 2'b01;
        b_wdata = 0; b_wstrb = 4'hF; b_araddr = 0; b_arlen = 0;
        b_arsize = 3'b010; b_arburst = 2'b01;
        for (si = 0; si < 16; si = si + 1) seam_mem[si] = 32'h0;

        repeat (5) @(posedge clk);
        rst = 1'b0;
        repeat (5) @(posedge clk);

        $display("\n-- fcapz_axi_guard --");

        // 1. Legal single word write, then read it back.
        g_write(32'h0010, 8'd0, 3'b010, 2'b01, 4'hF, 32'hA5A5_1234, 32'h0, resp);
        check(resp === RESP_OKAY, "legal single write -> OKAY");
        check(seam_mem[4] === 32'hA5A5_1234, "legal single write reached the seam");

        g_read(32'h0010, 8'd0, 3'b010, 2'b01, rd, resp, beats);
        check(resp === RESP_OKAY && beats == 1 && rd === 32'hA5A5_1234,
              "legal ARLEN=0 read -> OKAY, 1 beat, correct data");

        // 2. Legal burst read (the P1 path) still works through the guard.
        g_read(32'h0000, 8'd3, 3'b010, 2'b01, rd, resp, beats);
        check(resp === RESP_OKAY && beats == 4, "legal ARLEN=3 burst read -> 4 beats OKAY");

        // 3. THE REGRESSION: a rejected write burst must not corrupt the NEXT
        //    write. Unguarded, its stranded second beat pairs with the next
        //    address and silently overwrites it.
        seam_mem[8] = 32'hCAFE_0000;
        g_write(32'h0020, 8'd1, 3'b010, 2'b01, 4'hF, 32'hDEAD_0001, 32'hDEAD_0002, resp);
        check(resp === RESP_SLVERR, "write burst (AWLEN=1) -> SLVERR");
        check(seam_mem[8] === 32'hCAFE_0000, "rejected burst did not reach the seam");

        g_write(32'h0014, 8'd0, 3'b010, 2'b01, 4'hF, 32'h600D_600D, 32'h0, resp);
        check(resp === RESP_OKAY, "write after rejected burst -> OKAY");
        check(seam_mem[5] === 32'h600D_600D,
              "write after rejected burst got the RIGHT data (no stranded beat)");

        // 4. Narrow write is refused rather than committed whole.
        seam_mem[6] = 32'h1111_2222;
        g_write(32'h0018, 8'd0, 3'b010, 2'b01, 4'h3, 32'hFFFF_FFFF, 32'h0, resp);
        check(resp === RESP_SLVERR, "sub-word write (WSTRB=0x3) -> SLVERR");
        check(seam_mem[6] === 32'h1111_2222, "sub-word write did not reach the seam");

        // 5. Bad burst type / size on the read channel.
        g_read(32'h0000, 8'd3, 3'b010, 2'b10, rd, resp, beats);
        check(resp === RESP_SLVERR && beats == 4,
              "WRAP read -> 4 SLVERR beats (correct beat count, RLAST honoured)");

        g_read(32'h0000, 8'd0, 3'b001, 2'b01, rd, resp, beats);
        check(resp === RESP_SLVERR && beats == 1, "narrow read (ARSIZE=1) -> SLVERR");

        // 6. Still alive after all those rejections.
        g_write(32'h001C, 8'd0, 3'b010, 2'b01, 4'hF, 32'h0BAD_F00D, 32'h0, resp);
        g_read(32'h001C, 8'd0, 3'b010, 2'b01, rd, resp, beats);
        check(resp === RESP_OKAY && rd === 32'h0BAD_F00D,
              "guard still serves legal traffic after rejections");

        $display("\n-- fcapz_axi_mailbox --");

        // 7. In-range write/read at both ends of the file.
        b_write(32'h4001_0000, 4'hF, 32'h1234_5678, resp);
        check(resp === RESP_OKAY, "mailbox word 0 write -> OKAY");
        b_read(32'h4001_0000, 8'd0, rd, resp, beats);
        check(resp === RESP_OKAY && rd === 32'h1234_5678, "mailbox word 0 reads back");

        b_write(32'h4001_007C, 4'hF, 32'hFEED_BEEF, resp);
        b_read(32'h4001_007C, 8'd0, rd, resp, beats);
        check(resp === RESP_OKAY && rd === 32'hFEED_BEEF, "mailbox word 31 reads back");

        // 8. THE ALIASING REGRESSION: base+0x80 is past the file. The old
        //    tb model wrapped it onto word 0 (REQ); this one must fault and
        //    leave word 0 alone.
        b_write(32'h4001_0080, 4'hF, 32'hBAAD_BAAD, resp);
        check(resp === RESP_SLVERR, "out-of-range write -> SLVERR");
        b_read(32'h4001_0000, 8'd0, rd, resp, beats);
        check(rd === 32'h1234_5678, "out-of-range write did NOT alias onto word 0");

        b_read(32'h4001_0080, 8'd0, rd, resp, beats);
        check(resp === RESP_SLVERR, "out-of-range read -> SLVERR");

        // 9. Byte enables are honoured (the tb model's were, the seam's are not).
        b_write(32'h4001_0004, 4'hF, 32'hFFFF_FFFF, resp);
        b_write(32'h4001_0004, 4'h1, 32'h0000_00AA, resp);
        b_read(32'h4001_0004, 8'd0, rd, resp, beats);
        check(rd === 32'hFFFF_FFAA, "mailbox honours WSTRB");

        // 10. Burst read.
        b_read(32'h4001_0000, 8'd3, rd, resp, beats);
        check(resp === RESP_OKAY && beats == 4 && rd === 32'h1234_5678,
              "mailbox ARLEN=3 burst read -> 4 beats OKAY");

        $display("");
        if (errors == 0) $display("fcapz_axi_guard_tb: ALL TESTS PASSED");
        else             $display("fcapz_axi_guard_tb: %0d FAILURE(S)", errors);
        $finish;
    end

    initial begin
        #200000;
        $display("fcapz_axi_guard_tb: TIMEOUT");
        $finish;
    end

endmodule
