// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Bench for arty_a7_axi_route: the 1-to-3 AXI4 address demux that puts two ELAs
// and the mailbox behind the shared interconnect's single downstream port.
//
// The checks that matter here are not "a write lands": they are the hazards
// that actually bit this repo before.
//
//   * OVERLAPPED AR + AW, to DIFFERENT slaves, in flight together. This is the
//     exact shape that exposed fcapz_axil_regbus dropping a request slot while
//     retiring the other channel's response (third erratum in
//     docs/specs/axi_slave_attach.md). Every pre-existing AXI bench in this
//     repo drove one transaction at a time, which is why that bug survived.
//   * ID return. The downstream slaves have no ID ports, so the demux owes the
//     master its awid/arid back on bid/rid. A test that ignores IDs cannot
//     tell a correct demux from one that returns zero.
//   * Back-to-back transactions to DIFFERENT slaves, so a stale latched select
//     would send the second one to the first one's slave.
//   * DECERR for an unmapped address, including a BURST read, which still owes
//     arlen+1 beats with rlast on the last or the master hangs.
//   * DECERR for an address OUTSIDE the demux window whose select bits match a
//     live slave (0x4004_0004 has ELA0's select bits): it must not alias.
//   * A slave that takes every W beat, WLAST included, BEFORE it takes AW.
//     That is legal AXI, and the demux must keep AW offered until it lands.
//     The default slave here takes AW first, which is why the first 35 checks
//     could never see a demux that withdrew AW after WLAST.

`timescale 1ns / 1ps

module arty_a7_axi_route_tb;

    localparam integer ID_W = 5;

    reg axi_clk = 1'b0;
    reg axi_rst = 1'b1;
    always #5 axi_clk = ~axi_clk;

    integer passed = 0;
    integer failed = 0;

    task check(input condition, input [8*96-1:0] name);
    begin
        if (condition) begin
            passed = passed + 1;
            $display("  PASS: %0s", name);
        end else begin
            failed = failed + 1;
            $display("  FAIL: %0s", name);
        end
    end
    endtask

    // ---- upstream (master) side ----
    reg [ID_W-1:0] s_awid = 0;
    reg [31:0]     s_awaddr = 0;
    reg [7:0]      s_awlen = 0;
    reg [2:0]      s_awsize = 3'd2;
    reg [1:0]      s_awburst = 2'b01;
    reg [2:0]      s_awprot = 0;
    reg            s_awvalid = 0;
    wire           s_awready;
    reg [31:0]     s_wdata = 0;
    reg [3:0]      s_wstrb = 4'hF;
    reg            s_wlast = 0;
    reg            s_wvalid = 0;
    wire           s_wready;
    wire [ID_W-1:0] s_bid;
    wire [1:0]     s_bresp;
    wire           s_bvalid;
    reg            s_bready = 0;
    reg [ID_W-1:0] s_arid = 0;
    reg [31:0]     s_araddr = 0;
    reg [7:0]      s_arlen = 0;
    reg [2:0]      s_arsize = 3'd2;
    reg [1:0]      s_arburst = 2'b01;
    reg [2:0]      s_arprot = 0;
    reg            s_arvalid = 0;
    wire           s_arready;
    wire [ID_W-1:0] s_rid;
    wire [31:0]    s_rdata;
    wire [1:0]     s_rresp;
    wire           s_rlast;
    wire           s_rvalid;
    reg            s_rready = 0;

    // ---- three downstream scratch slaves ----
    wire [31:0] m_awaddr  [0:2];
    wire [7:0]  m_awlen   [0:2];
    wire        m_awvalid [0:2];
    wire        m_awready [0:2];
    wire [31:0] m_wdata   [0:2];
    wire        m_wlast   [0:2];
    wire        m_wvalid  [0:2];
    wire        m_wready  [0:2];
    wire [1:0]  m_bresp   [0:2];
    wire        m_bvalid  [0:2];
    wire        m_bready  [0:2];
    wire [31:0] m_araddr  [0:2];
    wire [7:0]  m_arlen   [0:2];
    wire        m_arvalid [0:2];
    wire        m_arready [0:2];
    wire [31:0] m_rdata   [0:2];
    wire [1:0]  m_rresp   [0:2];
    wire        m_rlast   [0:2];
    wire        m_rvalid  [0:2];
    wire        m_rready  [0:2];

    // Per-slave write ordering: 0 = takes AW first (the default), 1 = takes
    // every W beat before AW. Only changed while that slave is idle.
    reg slave_w_first [0:2];
    initial begin
        slave_w_first[0] = 1'b0; slave_w_first[1] = 1'b0; slave_w_first[2] = 1'b0;
    end

    genvar gi;
    generate
        for (gi = 0; gi < 3; gi = gi + 1) begin : g_slave
            demux_tb_slave #(.TAG(gi)) u_slave (
                .axi_clk(axi_clk), .axi_rst(axi_rst), .w_first(slave_w_first[gi]),
                .awaddr(m_awaddr[gi]), .awlen(m_awlen[gi]),
                .awvalid(m_awvalid[gi]), .awready(m_awready[gi]),
                .wdata(m_wdata[gi]), .wlast(m_wlast[gi]),
                .wvalid(m_wvalid[gi]), .wready(m_wready[gi]),
                .bresp(m_bresp[gi]), .bvalid(m_bvalid[gi]), .bready(m_bready[gi]),
                .araddr(m_araddr[gi]), .arlen(m_arlen[gi]),
                .arvalid(m_arvalid[gi]), .arready(m_arready[gi]),
                .rdata(m_rdata[gi]), .rresp(m_rresp[gi]), .rlast(m_rlast[gi]),
                .rvalid(m_rvalid[gi]), .rready(m_rready[gi])
            );
        end
    endgenerate

    arty_a7_axi_route #(
        .ID_W(ID_W), .ADDR_SEL_HI(17), .ADDR_SEL_LO(16),
        .S0_SEL(2'b00), .S1_SEL(2'b01), .S2_SEL(2'b11),
        .MATCH_BASE(32'h4000_0000), .MATCH_MASK(32'hFFFC_0000)
    ) dut (
        .axi_clk(axi_clk), .axi_rst(axi_rst),
        .s_awid(s_awid), .s_awaddr(s_awaddr), .s_awlen(s_awlen),
        .s_awsize(s_awsize), .s_awburst(s_awburst), .s_awprot(s_awprot),
        .s_awvalid(s_awvalid), .s_awready(s_awready),
        .s_wdata(s_wdata), .s_wstrb(s_wstrb), .s_wlast(s_wlast),
        .s_wvalid(s_wvalid), .s_wready(s_wready),
        .s_bid(s_bid), .s_bresp(s_bresp), .s_bvalid(s_bvalid), .s_bready(s_bready),
        .s_arid(s_arid), .s_araddr(s_araddr), .s_arlen(s_arlen),
        .s_arsize(s_arsize), .s_arburst(s_arburst), .s_arprot(s_arprot),
        .s_arvalid(s_arvalid), .s_arready(s_arready),
        .s_rid(s_rid), .s_rdata(s_rdata), .s_rresp(s_rresp),
        .s_rlast(s_rlast), .s_rvalid(s_rvalid), .s_rready(s_rready),

        .m0_awaddr(m_awaddr[0]), .m0_awlen(m_awlen[0]), .m0_awsize(), .m0_awburst(), .m0_awprot(),
        .m0_awvalid(m_awvalid[0]), .m0_awready(m_awready[0]),
        .m0_wdata(m_wdata[0]), .m0_wstrb(), .m0_wlast(m_wlast[0]),
        .m0_wvalid(m_wvalid[0]), .m0_wready(m_wready[0]),
        .m0_bresp(m_bresp[0]), .m0_bvalid(m_bvalid[0]), .m0_bready(m_bready[0]),
        .m0_araddr(m_araddr[0]), .m0_arlen(m_arlen[0]), .m0_arsize(), .m0_arburst(), .m0_arprot(),
        .m0_arvalid(m_arvalid[0]), .m0_arready(m_arready[0]),
        .m0_rdata(m_rdata[0]), .m0_rresp(m_rresp[0]), .m0_rlast(m_rlast[0]),
        .m0_rvalid(m_rvalid[0]), .m0_rready(m_rready[0]),

        .m1_awaddr(m_awaddr[1]), .m1_awlen(m_awlen[1]), .m1_awsize(), .m1_awburst(), .m1_awprot(),
        .m1_awvalid(m_awvalid[1]), .m1_awready(m_awready[1]),
        .m1_wdata(m_wdata[1]), .m1_wstrb(), .m1_wlast(m_wlast[1]),
        .m1_wvalid(m_wvalid[1]), .m1_wready(m_wready[1]),
        .m1_bresp(m_bresp[1]), .m1_bvalid(m_bvalid[1]), .m1_bready(m_bready[1]),
        .m1_araddr(m_araddr[1]), .m1_arlen(m_arlen[1]), .m1_arsize(), .m1_arburst(), .m1_arprot(),
        .m1_arvalid(m_arvalid[1]), .m1_arready(m_arready[1]),
        .m1_rdata(m_rdata[1]), .m1_rresp(m_rresp[1]), .m1_rlast(m_rlast[1]),
        .m1_rvalid(m_rvalid[1]), .m1_rready(m_rready[1]),

        .m2_awaddr(m_awaddr[2]), .m2_awlen(m_awlen[2]), .m2_awsize(), .m2_awburst(), .m2_awprot(),
        .m2_awvalid(m_awvalid[2]), .m2_awready(m_awready[2]),
        .m2_wdata(m_wdata[2]), .m2_wstrb(), .m2_wlast(m_wlast[2]),
        .m2_wvalid(m_wvalid[2]), .m2_wready(m_wready[2]),
        .m2_bresp(m_bresp[2]), .m2_bvalid(m_bvalid[2]), .m2_bready(m_bready[2]),
        .m2_araddr(m_araddr[2]), .m2_arlen(m_arlen[2]), .m2_arsize(), .m2_arburst(), .m2_arprot(),
        .m2_arvalid(m_arvalid[2]), .m2_arready(m_arready[2]),
        .m2_rdata(m_rdata[2]), .m2_rresp(m_rresp[2]), .m2_rlast(m_rlast[2]),
        .m2_rvalid(m_rvalid[2]), .m2_rready(m_rready[2])
    );

    reg r_done_f;

    // R-channel monitor: counts beats and validates rid/source on every beat
    // that actually retires, independently of what the driving task is doing.
    reg            mon_en = 1'b0;
    reg [ID_W-1:0] mon_exp_rid = 0;
    reg [31:0]     mon_exp_tag = 0;
    integer        mon_beats = 0;
    integer        mon_bad_rid = 0;
    integer        mon_bad_tag = 0;
    reg            mon_saw_last = 1'b0;

    always @(posedge axi_clk) begin
        if (mon_en && s_rvalid && s_rready) begin
            mon_beats <= mon_beats + 1;
            if (s_rid != mon_exp_rid)   mon_bad_rid <= mon_bad_rid + 1;
            if (s_rdata != mon_exp_tag) mon_bad_tag <= mon_bad_tag + 1;
            if (s_rlast)                mon_saw_last <= 1'b1;
        end
    end

    task burst_write(input [31:0] addr, input integer nbeats, input [ID_W-1:0] id);
        integer i;
    begin
        @(posedge axi_clk); #0.1;
        s_awaddr = addr; s_awid = id; s_awlen = nbeats - 1; s_awvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_awready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_awvalid = 1'b0;

        for (i = 0; i < nbeats; i = i + 1) begin
            s_wdata = 32'h7000_0000 + i;
            s_wlast = (i == nbeats - 1);
            s_wvalid = 1'b1;
            @(negedge axi_clk);
            while (!s_wready) @(negedge axi_clk);
            @(posedge axi_clk); #0.1;
        end
        s_wvalid = 1'b0; s_wlast = 1'b0;

        s_bready = 1'b1;
        @(negedge axi_clk);
        while (!s_bvalid) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_bready = 1'b0;
    end
    endtask

    // ---- single-beat write, returns {bid, bresp} ----
    // Stimulus is driven #0.1 AFTER a rising edge and handshakes are sampled
    // mid-cycle on the falling edge, so the bench never changes a signal in the
    // same timestep the DUT samples it. Driving on the edge itself races the
    // DUT's own always block and loses transitions nondeterministically.
    task do_write(input [31:0] addr, input [31:0] data, input [ID_W-1:0] id,
                  output [ID_W-1:0] got_id, output [1:0] got_resp);
    begin
        @(posedge axi_clk); #0.1;
        s_awaddr = addr; s_awid = id; s_awlen = 8'h0; s_awvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_awready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_awvalid = 1'b0;

        s_wdata = data; s_wlast = 1'b1; s_wvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_wready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_wvalid = 1'b0; s_wlast = 1'b0;

        s_bready = 1'b1;
        @(negedge axi_clk);
        while (!s_bvalid) @(negedge axi_clk);
        got_id = s_bid; got_resp = s_bresp;
        @(posedge axi_clk); #0.1; s_bready = 1'b0;
    end
    endtask

    // ---- read of len+1 beats, returns first beat and {rid, rresp, beats} ----
    task do_read(input [31:0] addr, input [7:0] len, input [ID_W-1:0] id,
                 output [31:0] first, output [ID_W-1:0] got_id,
                 output [1:0] got_resp, output integer beats);
    begin
        @(posedge axi_clk); #0.1;
        s_araddr = addr; s_arid = id; s_arlen = len; s_arvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_arready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_arvalid = 1'b0;

        beats = 0; first = 32'hDEAD_DEAD; r_done_f = 1'b0;
        got_id = {ID_W{1'b0}}; got_resp = 2'b00;
        s_rready = 1'b1;
        while (!r_done_f) begin
            @(negedge axi_clk);
            if (s_rvalid) begin
                if (beats == 0) begin
                    first = s_rdata; got_id = s_rid; got_resp = s_rresp;
                end
                beats = beats + 1;
                if (s_rlast) r_done_f = 1'b1;
                @(posedge axi_clk); #0.1;
            end
        end
        s_rready = 1'b0;
    end
    endtask

    reg [ID_W-1:0]  bid_q;
    reg [1:0]       bresp_q;
    reg [31:0]      rdata_q;
    reg [ID_W-1:0]  rid_q;
    reg [1:0]       rresp_q;
    integer         beats_q;

    // Overlap bookkeeping, written by the two concurrent drivers below.
    reg [ID_W-1:0] ov_bid;
    reg [1:0]      ov_bresp;
    reg [31:0]     ov_rdata;
    reg [ID_W-1:0] ov_rid;
    reg [1:0]      ov_rresp;
    integer        ov_beats;
    reg            ov_wdone, ov_rdone;

    initial begin
        repeat (4) @(posedge axi_clk);
        axi_rst = 1'b0;
        repeat (2) @(posedge axi_clk);

        $display("== arty_a7_axi_route ==");

        // ---- 1. each mapped slave gets its own traffic ----
        do_write(32'h4000_0010, 32'hA0A0_0001, 5'h01, bid_q, bresp_q);
        check(bresp_q == 2'b00, "write to slave 0 (0x4000_xxxx) gets OKAY");
        check(bid_q == 5'h01, "write to slave 0 returns its own bid");
        check(g_slave[0].u_slave.last_wdata == 32'hA0A0_0001,
              "slave 0 received the write data");

        do_write(32'h4001_0020, 32'hB0B0_0002, 5'h02, bid_q, bresp_q);
        check(g_slave[1].u_slave.last_wdata == 32'hB0B0_0002,
              "write to slave 1 (0x4001_xxxx) landed on slave 1");
        check(g_slave[0].u_slave.last_wdata == 32'hA0A0_0001,
              "slave 0 was NOT disturbed by the slave-1 write");

        do_write(32'h4003_0030, 32'hC0C0_0003, 5'h03, bid_q, bresp_q);
        check(g_slave[2].u_slave.last_wdata == 32'hC0C0_0003,
              "write to slave 2 (0x4003_xxxx) landed on slave 2");
        check(bid_q == 5'h03, "back-to-back writes each return their own bid");

        // ---- 2. reads decode and return the right id ----
        do_read(32'h4000_0040, 8'h0, 5'h11, rdata_q, rid_q, rresp_q, beats_q);
        check(rdata_q == 32'h0000_0000, "read from slave 0 returns its tag word");
        check(rid_q == 5'h11, "read returns its own rid");
        check(beats_q == 1, "single-beat read returns exactly one beat");

        do_read(32'h4003_0040, 8'h0, 5'h12, rdata_q, rid_q, rresp_q, beats_q);
        check(rdata_q == 32'h0000_0002, "read from slave 2 returns SLAVE 2's tag");
        check(rid_q == 5'h12, "second read returns its own rid, not the first's");

        // ---- 3. the hazard: overlapped AR + AW to DIFFERENT slaves ----
        ov_wdone = 1'b0; ov_rdone = 1'b0;
        fork
            begin
                do_write(32'h4001_0050, 32'hDEAD_BEEF, 5'h1A, ov_bid, ov_bresp);
                ov_wdone = 1'b1;
            end
            begin
                do_read(32'h4003_0060, 8'h0, 5'h1B, ov_rdata, ov_rid, ov_rresp, ov_beats);
                ov_rdone = 1'b1;
            end
        join
        check(ov_wdone && ov_rdone, "overlapped AR+AW both completed (no hang)");
        check(ov_bid == 5'h1A, "overlapped write kept its own bid");
        check(ov_rid == 5'h1B, "overlapped read kept its own rid");
        check(ov_bresp == 2'b00 && ov_rresp == 2'b00,
              "overlapped AR+AW both OKAY");
        check(g_slave[1].u_slave.last_wdata == 32'hDEAD_BEEF,
              "overlapped write reached slave 1, not the read's slave");
        check(ov_rdata == 32'h0000_0002,
              "overlapped read came from slave 2, not the write's slave");

        // ---- 4. unmapped address -> DECERR, not a hang ----
        do_write(32'h4002_0000, 32'hFFFF_FFFF, 5'h07, bid_q, bresp_q);
        check(bresp_q == 2'b11, "write to an unmapped window returns DECERR");
        check(bid_q == 5'h07, "DECERR write still returns the right bid");
        check(g_slave[0].u_slave.last_wdata == 32'hA0A0_0001 &&
              g_slave[1].u_slave.last_wdata == 32'hDEAD_BEEF &&
              g_slave[2].u_slave.last_wdata == 32'hC0C0_0003,
              "an unmapped write touched NO slave");

        do_read(32'h4002_0000, 8'h0, 5'h08, rdata_q, rid_q, rresp_q, beats_q);
        check(rresp_q == 2'b11, "read from an unmapped window returns DECERR");
        check(beats_q == 1, "unmapped single read returns one beat");

        // A bursting master must still get all its beats back, or it hangs.
        do_read(32'h4002_0000, 8'h3, 5'h09, rdata_q, rid_q, rresp_q, beats_q);
        check(rresp_q == 2'b11, "unmapped BURST read returns DECERR");
        check(beats_q == 4, "unmapped burst read returns arlen+1 beats with rlast");

        // ---- 5. a multi-beat write to a real slave still works ----
        burst_write(32'h4000_0080, 4, 5'h0C);
        check(g_slave[0].u_slave.beat_count == 4,
              "4-beat burst write delivered 4 W beats to slave 0");

        // ---- 6. a second AW offered while the previous B is still outstanding ----
        // This is the request-slot hazard itself: if the demux accepts a new AW
        // before its B is retired, the latched select is overwritten and the
        // outstanding response is taken from the wrong slave. The sequential
        // tasks above can never produce this -- they wait for B first.
        @(posedge axi_clk); #0.1;
        s_awaddr = 32'h4000_00A0; s_awid = 5'h15; s_awlen = 8'h0; s_awvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_awready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_awvalid = 1'b0;
        s_wdata = 32'hAAAA_0001; s_wlast = 1'b1; s_wvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_wready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_wvalid = 1'b0; s_wlast = 1'b0;

        // B is now pending and deliberately NOT acknowledged.
        @(negedge axi_clk);
        while (!s_bvalid) @(negedge axi_clk);
        s_awaddr = 32'h4003_00B0; s_awid = 5'h16; s_awvalid = 1'b1;
        @(negedge axi_clk);
        check(!s_awready,
              "a second AW is refused while the previous B is outstanding");
        check(s_bvalid && (s_bid == 5'h15),
              "the outstanding B still carries the FIRST write's bid");

        s_bready = 1'b1;
        @(posedge axi_clk); #0.1; s_bready = 1'b0;
        @(negedge axi_clk);
        while (!s_awready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_awvalid = 1'b0;
        s_wdata = 32'hBBBB_0002; s_wlast = 1'b1; s_wvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_wready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_wvalid = 1'b0; s_wlast = 1'b0;
        s_bready = 1'b1;
        @(negedge axi_clk);
        while (!s_bvalid) @(negedge axi_clk);
        check(s_bid == 5'h16, "the deferred second write returns its own bid");
        @(posedge axi_clk); #0.1; s_bready = 1'b0;

        check(g_slave[0].u_slave.last_wdata == 32'hAAAA_0001,
              "pipelined write 1 landed on slave 0");
        check(g_slave[2].u_slave.last_wdata == 32'hBBBB_0002,
              "pipelined write 2 landed on slave 2, not slave 0");

        // ---- 7. a second AR offered while a read BURST is still streaming ----
        // The read-side twin of case 6. A demux that accepts it overwrites the
        // latched read select and the rest of the burst comes from the wrong
        // slave -- invisible to any single-beat test.
        mon_beats = 0; mon_bad_rid = 0; mon_bad_tag = 0; mon_saw_last = 1'b0;
        mon_exp_rid = 5'h17; mon_exp_tag = 32'd2; mon_en = 1'b1;

        @(posedge axi_clk); #0.1;
        s_araddr = 32'h4003_00C0; s_arid = 5'h17; s_arlen = 8'h3; s_arvalid = 1'b1;
        @(negedge axi_clk);
        while (!s_arready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_arvalid = 1'b0;
        s_rready = 1'b1;

        // Wait for the first beat to retire, then offer a second AR mid-burst.
        @(negedge axi_clk);
        while (mon_beats == 0) @(negedge axi_clk);
        s_araddr = 32'h4000_00D0; s_arid = 5'h18; s_arlen = 8'h0; s_arvalid = 1'b1;
        @(negedge axi_clk);
        check(!s_arready,
              "a second AR is refused while a read burst is still streaming");

        while (!mon_saw_last) @(negedge axi_clk);
        mon_en = 1'b0;
        check(mon_beats == 4, "the 4-beat burst delivered exactly 4 beats");
        check(mon_bad_rid == 0,
              "every beat of the burst carried the first read's rid");
        check(mon_bad_tag == 0,
              "every beat of the burst came from slave 2, not the second AR's slave");

        // AXI forbids withdrawing a raised ARVALID, so the refused second AR
        // is still offered. Once the burst is over it must be accepted and
        // answered by ITS slave with ITS rid. (Withdrawing it here instead
        // left it accepted with RREADY low, deadlocking the next read.)
        while (!s_arready) @(negedge axi_clk);
        @(posedge axi_clk); #0.1; s_arvalid = 1'b0;
        @(negedge axi_clk);
        while (!s_rvalid) @(negedge axi_clk);
        check(s_rid == 5'h18 && s_rdata == 32'd0 && s_rlast,
              "the refused AR completes after the burst, from slave 0, with its rid");
        @(posedge axi_clk); #0.1; s_rready = 1'b0;

        // ---- 8. outside the window: select bits match a slave, address doesn't ----
        do_write(32'h4004_0004, 32'h0000_0002, 5'h0D, bid_q, bresp_q);
        check(bresp_q == 2'b11,
              "write to 0x4004_0004 (ELA0's select bits, outside the window) is DECERR");
        check(bid_q == 5'h0D, "out-of-window DECERR write returns its own bid");
        check(g_slave[0].u_slave.last_wdata == 32'hAAAA_0001 &&
              g_slave[1].u_slave.last_wdata == 32'hDEAD_BEEF &&
              g_slave[2].u_slave.last_wdata == 32'hBBBB_0002,
              "an out-of-window write touched NO slave (no alias onto ELA0 CTRL)");

        do_read(32'h4005_0000, 8'h0, 5'h0E, rdata_q, rid_q, rresp_q, beats_q);
        check(rresp_q == 2'b11 && beats_q == 1,
              "read from 0x4005_0000 (mailbox select bits) is DECERR, one beat");
        check(rid_q == 5'h0E, "out-of-window DECERR read returns its own rid");

        do_read(32'h8000_0000, 8'h2, 5'h0F, rdata_q, rid_q, rresp_q, beats_q);
        check(rresp_q == 2'b11 && beats_q == 3,
              "out-of-window BURST read is DECERR with arlen+1 beats");

        // ---- 9. a slave that takes W (WLAST included) before AW ----
        slave_w_first[0] = 1'b1;
        do_write(32'h4000_00E0, 32'hE0E0_0001, 5'h1C, bid_q, bresp_q);
        check(bid_q == 5'h1C && bresp_q == 2'b00,
              "W-before-AW slave: single write completes with its own bid, OKAY");
        check(g_slave[0].u_slave.last_wdata == 32'hE0E0_0001,
              "W-before-AW slave: the write data landed");
        check(g_slave[0].u_slave.aw_count == g_slave[0].u_slave.b_count,
              "W-before-AW slave: AW was delivered once per write");

        burst_write(32'h4000_00F0, 4, 5'h1D);
        check(g_slave[0].u_slave.beat_count == 4,
              "W-before-AW slave: 4-beat burst delivered 4 W beats and completed");
        check(g_slave[0].u_slave.aw_count == g_slave[0].u_slave.b_count,
              "W-before-AW slave: burst AW delivered exactly once");
        slave_w_first[0] = 1'b0;

        // And the ordinary order still works after the switch back.
        do_write(32'h4000_0100, 32'hE0E0_0003, 5'h1E, bid_q, bresp_q);
        check(bid_q == 5'h1E && g_slave[0].u_slave.last_wdata == 32'hE0E0_0003,
              "AW-first slave still works after W-first traffic");

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $fatal(1, "arty_a7_axi_route_tb FAILED");
        $finish;
    end


    initial begin
        #200000;
        $display("  FAIL: timeout");
        $fatal(1, "arty_a7_axi_route_tb TIMEOUT");
    end

endmodule

// A deliberately simple AXI4 slave: returns TAG on every read so the bench can
// tell which slave answered, and records the last write data and beat count.
//
// w_first selects the write ordering: 0 takes AW and then the W beats; 1 takes
// every W beat, WLAST included, and only then AW. Both are legal AXI4. B is
// issued once both have landed.
module demux_tb_slave #(
    parameter integer TAG = 0
) (
    input  wire        axi_clk,
    input  wire        axi_rst,
    input  wire        w_first,
    input  wire [31:0] awaddr,
    input  wire [7:0]  awlen,
    input  wire        awvalid,
    output wire        awready,
    input  wire [31:0] wdata,
    input  wire        wlast,
    input  wire        wvalid,
    output wire        wready,
    output reg  [1:0]  bresp,
    output reg         bvalid,
    input  wire        bready,
    input  wire [31:0] araddr,
    input  wire [7:0]  arlen,
    input  wire        arvalid,
    output reg         arready,
    output reg  [31:0] rdata,
    output reg  [1:0]  rresp,
    output reg         rlast,
    output reg         rvalid,
    input  wire        rready
);
    reg [31:0] last_wdata;
    reg [31:0] beat_count;
    reg [31:0] aw_count;
    reg [31:0] b_count;
    reg [7:0]  r_left;
    reg        r_active;
    reg        aw_got;     // this transaction's AW has landed
    reg        w_started;  // ...its first W beat has landed
    reg        w_done;     // ...its WLAST has landed

    assign awready = !aw_got && !bvalid && (!w_first || w_done);
    assign wready  = !w_done && !bvalid && (w_first || aw_got);

    always @(posedge axi_clk) begin
        if (axi_rst) begin
            bvalid <= 1'b0; bresp <= 2'b00;
            arready <= 1'b1; rvalid <= 1'b0; rlast <= 1'b0; rresp <= 2'b00;
            rdata <= 32'h0; last_wdata <= 32'h0; beat_count <= 32'h0;
            aw_count <= 32'h0; b_count <= 32'h0;
            aw_got <= 1'b0; w_started <= 1'b0; w_done <= 1'b0;
            r_left <= 8'h0; r_active <= 1'b0;
        end else begin
            // write
            if (awready && awvalid) begin
                aw_got   <= 1'b1;
                aw_count <= aw_count + 1;
            end
            if (wready && wvalid) begin
                last_wdata <= wdata;
                beat_count <= w_started ? beat_count + 1 : 32'd1;
                w_started  <= 1'b1;
                if (wlast) w_done <= 1'b1;
            end
            if (bvalid && bready) begin
                bvalid    <= 1'b0;
                b_count   <= b_count + 1;
                aw_got    <= 1'b0;
                w_started <= 1'b0;
                w_done    <= 1'b0;
            end else if (aw_got && w_done && !bvalid) begin
                bvalid <= 1'b1;
                bresp  <= 2'b00;
            end
            // read: every beat carries TAG so the bench can identify the source
            if (arready && arvalid) begin
                arready  <= 1'b0;
                r_left   <= arlen;
                r_active <= 1'b1;
                rdata    <= TAG;
                rresp    <= 2'b00;
                rvalid   <= 1'b1;
                rlast    <= (arlen == 8'h0);
            end else if (r_active && rvalid && rready) begin
                if (rlast) begin
                    rvalid   <= 1'b0;
                    rlast    <= 1'b0;
                    r_active <= 1'b0;
                    arready  <= 1'b1;
                end else begin
                    r_left <= r_left - 8'd1;
                    rlast  <= (r_left == 8'd1);
                    rdata  <= TAG;
                end
            end
        end
    end
endmodule
