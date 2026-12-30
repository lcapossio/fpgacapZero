// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// fcapz_axil_regbus: request-slot admission under overlapped channel traffic.
//
// The adapter buffers one AW, one W and one AR in holding registers and
// dispatches from the registered *_seen flags.  Each READY must therefore mean
// "my holding slot is free".  Two places got that wrong by re-raising READY
// unconditionally at the end of a transaction:
//
//   * S_WRESP raised ARREADY even with ar_seen=1, so a second AR could be
//     accepted on top of a buffered-but-unserved first one.  Because the
//     dispatch in the same cycle reads the OLD araddr_l (non-blocking) but the
//     beat counter later compares against the NEW arlen_l, the adapter serves
//     the first address for the second burst's length -- wrong data, a protocol
//     violation, and the second read never gets its own response.
//   * the final S_RRESP raised AWREADY/WREADY even with aw_seen/w_seen set, so a
//     second AW could overwrite a buffered first one and the first master's W
//     data would commit at the second master's address.
//
// Neither is reachable through examples/arty_a7/fcapz_axi_guard.v, whose read
// and write FSMs are strictly single-outstanding -- but the guard is
// example-level, and rtl/fcapz_eio_axil.v exposes this adapter directly
// with no guard.  A reusable AXI slave must not depend on an undocumented
// restriction supplied by an optional wrapper.
//
// Both sequences below are legal AXI: a master may hold ARVALID/AWVALID high
// with the next request already presented, and may delay W after AW.  The
// existing regbus bench misses them because it drives fully sequential blocking
// transactions.
//
// Runs on iverilog -g2012.

`timescale 1ns/1ps

module fcapz_axil_regbus_slots_tb;

    localparam SAMPLE_W = 8;
    localparam DEPTH    = 16;

    localparam [15:0] ADDR_STATUS     = 16'h0008;
    localparam [15:0] ADDR_DEPTH      = 16'h0010;
    localparam [15:0] ADDR_TRIG_VALUE = 16'h0024;
    localparam [15:0] ADDR_TRIG_MASK  = 16'h0028;

    integer passed = 0, failed = 0;

    reg axi_clk = 1'b0;
    reg axi_rst = 1'b1;
    always #5 axi_clk = ~axi_clk;

    reg  [15:0] s_axi_awaddr;  reg s_axi_awvalid;  wire s_axi_awready;
    reg  [31:0] s_axi_wdata;   reg [3:0] s_axi_wstrb; reg s_axi_wvalid; wire s_axi_wready;
    wire [1:0]  s_axi_bresp;   wire s_axi_bvalid;   reg  s_axi_bready;
    reg  [15:0] s_axi_araddr;  reg [7:0] s_axi_arlen; reg s_axi_arvalid;  wire s_axi_arready;
    wire [31:0] s_axi_rdata;   wire [1:0] s_axi_rresp; wire s_axi_rlast; wire s_axi_rvalid; reg s_axi_rready;

    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    fcapz_axil_regbus #(.ADDR_W(16)) u_bridge (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_axi_awaddr(s_axi_awaddr), .s_axi_awvalid(s_axi_awvalid), .s_axi_awready(s_axi_awready),
        .s_axi_wdata(s_axi_wdata), .s_axi_wstrb(s_axi_wstrb), .s_axi_wvalid(s_axi_wvalid), .s_axi_wready(s_axi_wready),
        .s_axi_bresp(s_axi_bresp), .s_axi_bvalid(s_axi_bvalid), .s_axi_bready(s_axi_bready),
        .s_axi_araddr(s_axi_araddr), .s_axi_arlen(s_axi_arlen), .s_axi_arvalid(s_axi_arvalid), .s_axi_arready(s_axi_arready),
        .s_axi_rdata(s_axi_rdata), .s_axi_rresp(s_axi_rresp), .s_axi_rlast(s_axi_rlast), .s_axi_rvalid(s_axi_rvalid), .s_axi_rready(s_axi_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata), .reg_rst(1'b0)
    );

    fcapz_ela #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .DECIM_EN(1), .EXT_TRIG_EN(1)
    ) u_ela (
        .sample_clk(axi_clk), .sample_rst(axi_rst),
        .probe_in({SAMPLE_W{1'b0}}),
        .trigger_in(1'b0), .trigger_out(), .armed_out(),
        .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(), .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .jtag_clk(axi_clk), .jtag_rst(axi_rst),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en),
        .jtag_addr(reg_addr), .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr({$clog2(DEPTH){1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr()
    );

    task check(input [511:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin passed = passed + 1; $display("  PASS: %0s = 0x%08x", name, got); end
            else begin failed = failed + 1; $display("  FAIL: %0s = 0x%08x (expected 0x%08x)", name, got, exp); end
        end
    endtask

    // Plain sequential accesses, used only to set up and check state.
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
            s_axi_araddr = addr; s_axi_arlen = 8'd0; s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
            wait (s_axi_arready);
            @(posedge axi_clk); #1;
            s_axi_arvalid = 1'b0;
            wait (s_axi_rvalid);
            @(posedge axi_clk); #1;
            data = s_axi_rdata; s_axi_rready = 1'b0;
        end
    endtask

    // Everything that handshakes, seen on the clock edge that transfers it, so
    // that a request accepted and then dropped cannot go unnoticed.
    integer aw_count = 0, w_count = 0, ar_count = 0;
    integer b_count = 0, r_beats = 0, r_bursts = 0, bad_resps = 0;
    integer burst_start = 0;
    integer burst_beats [0:7];
    reg [31:0] beat_data [0:15];
    always @(posedge axi_clk) if (!axi_rst) begin
        if (s_axi_awvalid && s_axi_awready) aw_count = aw_count + 1;
        if (s_axi_wvalid && s_axi_wready)   w_count = w_count + 1;
        if (s_axi_arvalid && s_axi_arready) ar_count = ar_count + 1;
        if (s_axi_bvalid && s_axi_bready) begin
            b_count = b_count + 1;
            if (s_axi_bresp != 2'b00) bad_resps = bad_resps + 1;
        end
        if (s_axi_rvalid && s_axi_rready) begin
            if (r_beats < 16) beat_data[r_beats] = s_axi_rdata;
            r_beats = r_beats + 1;
            if (s_axi_rresp != 2'b00) bad_resps = bad_resps + 1;
            if (s_axi_rlast) begin
                if (r_bursts < 8) burst_beats[r_bursts] = r_beats - burst_start;
                burst_start = r_beats;
                r_bursts = r_bursts + 1;
            end
        end
    end

    task clear_counts;
        begin
            aw_count = 0; w_count = 0; ar_count = 0; b_count = 0;
            r_beats = 0; r_bursts = 0; burst_start = 0;
        end
    endtask

    reg [31:0] rd;

    initial begin
        s_axi_awvalid=0; s_axi_wvalid=0; s_axi_bready=0; s_axi_arvalid=0; s_axi_rready=0;
        s_axi_wstrb=4'hF; s_axi_awaddr=0; s_axi_wdata=0; s_axi_araddr=0; s_axi_arlen=0;
        repeat (6) @(posedge axi_clk);
        axi_rst = 1'b0;
        repeat (4) @(posedge axi_clk);

        // ---------------------------------------------------------------------
        // Case 1 -- read slot reopened while still occupied.
        //
        // Present AW+W and AR-A together so the write wins dispatch and AR-A sits
        // buffered.  Keep ARVALID asserted with AR-B (a 4-beat burst at a
        // different address) already presented, so the moment S_WRESP re-raises
        // ARREADY the adapter accepts AR-B on top of the unserved AR-A.
        //
        // Correct behaviour: ARREADY stays low while ar_seen=1, so AR-A is served
        // as its own single beat and AR-B is accepted only afterwards.
        // ---------------------------------------------------------------------
        $display("Case 1: second AR accepted while first is still buffered");

        @(posedge axi_clk); #1;
        clear_counts;
        s_axi_awaddr = ADDR_TRIG_VALUE; s_axi_awvalid = 1'b1;
        s_axi_wdata  = 32'h0000_0077;   s_axi_wvalid  = 1'b1;
        s_axi_bready = 1'b1;
        s_axi_araddr = ADDR_DEPTH;      s_axi_arlen   = 8'd0;   // AR-A: 1 beat
        s_axi_arvalid = 1'b1;
        s_axi_rready  = 1'b1;

        // Let AW/W/AR all handshake, then drop AW/W but immediately present AR-B
        // and hold ARVALID high so it is taken the instant ARREADY reopens.
        wait (s_axi_awready && s_axi_wready && s_axi_arready);
        @(posedge axi_clk); #1;
        s_axi_awvalid = 1'b0; s_axi_wvalid = 1'b0;
        s_axi_araddr  = ADDR_STATUS; s_axi_arlen = 8'd3;        // AR-B: 4 beats
        // ARVALID stays high.

        // A master must hold a request until it is accepted.
        wait (ar_count == 2);
        #1 s_axi_arvalid = 1'b0;
        wait (r_bursts == 2 && b_count == 1);
        repeat (8) @(posedge axi_clk);
        #1 s_axi_rready = 1'b0; s_axi_bready = 1'b0;

        // AR-A asked for one beat and AR-B for four.  A slot reopened early
        // gives AR-A the length of AR-B and loses the other response.
        check("read responses", r_bursts, 32'd2);
        check("AR-A response beat count", burst_beats[0], 32'd1);
        check("AR-A data", beat_data[0], DEPTH);
        check("AR-B response beat count", burst_beats[1], 32'd4);
        check("AR-B data, SAMPLE_W word", beat_data[2], SAMPLE_W);
        check("AR-B data, DEPTH word", beat_data[3], DEPTH);
        check("write response", b_count, 32'd1);

        // ---------------------------------------------------------------------
        // Case 2 -- write-address slot reopened while still occupied.
        //
        // Present AW-A alone (no W yet), then a read.  With w_seen still 0 the
        // read dispatches and closes AWREADY/WREADY.  When the final S_RRESP
        // re-raises them, present AW-B together with W -- on the buggy RTL AW-B
        // overwrites AW-A and the data commits at B's address.
        //
        // Correct behaviour: AWREADY stays low while aw_seen=1, so W pairs with
        // AW-A and the data lands at A.
        // ---------------------------------------------------------------------
        $display("Case 2: second AW accepted while first is still buffered");

        // Known starting values, written the ordinary way.
        axi_write(ADDR_TRIG_VALUE, 32'h0000_0000);
        axi_write(ADDR_TRIG_MASK,  32'h0000_00FF);
        repeat (2) @(posedge axi_clk);

        @(posedge axi_clk); #1;
        clear_counts;
        s_axi_awaddr = ADDR_TRIG_VALUE; s_axi_awvalid = 1'b1;   // AW-A
        s_axi_wvalid = 1'b0;                                    // W withheld
        s_axi_bready = 1'b1;
        wait (s_axi_awready);
        @(posedge axi_clk); #1;
        s_axi_awvalid = 1'b0;

        // Now a read, which dispatches because the write is incomplete.  W must
        // stay low throughout: if it were presented now it would be latched
        // before the read dispatches, AW-A would still be the buffered address,
        // and the sequence would pass for the wrong reason.
        s_axi_araddr = ADDR_DEPTH; s_axi_arlen = 8'd0;
        s_axi_arvalid = 1'b1; s_axi_rready = 1'b1;
        wait (s_axi_arready);
        @(posedge axi_clk); #1;
        s_axi_arvalid = 1'b0;

        // Present AW-B while the read is in flight, still with no W, so that the
        // only thing that can accept it is the final S_RRESP re-raising AWREADY.
        s_axi_awaddr = ADDR_TRIG_MASK; s_axi_awvalid = 1'b1;    // AW-B
        wait (s_axi_rvalid && s_axi_rlast);
        repeat (3) @(posedge axi_clk);
        #1 s_axi_rready = 1'b0;

        // AW-B stays up until it is accepted, while W-A and then W-B follow.
        fork
            begin
                wait (aw_count == 2);
                #1 s_axi_awvalid = 1'b0;
            end
            begin
                @(posedge axi_clk); #1;
                s_axi_wdata = 32'h0000_00AB; s_axi_wvalid = 1'b1;
                wait (w_count == 1);
                #1 s_axi_wdata = 32'h0000_00CD;
                wait (w_count == 2);
                #1 s_axi_wvalid = 1'b0;
            end
        join
        wait (b_count == 2);
        repeat (6) @(posedge axi_clk);
        #1 s_axi_bready = 1'b0;
        check("write responses", b_count, 32'd2);

        // Each W belongs to the AW presented in the same order.
        axi_read(ADDR_TRIG_VALUE, rd);
        check("first W written to the first AW", rd, 32'h0000_00AB);
        axi_read(ADDR_TRIG_MASK, rd);
        check("second W written to the second AW", rd, 32'h0000_00CD);
        check("responses that were not OKAY", bad_resps, 32'd0);

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "fcapz_axil_regbus slot-admission testbench: failures detected");
        $finish;
    end

    initial begin
        #500000;
        $fatal(1, "fcapz_axil_regbus slot-admission testbench: timeout");
    end

endmodule
