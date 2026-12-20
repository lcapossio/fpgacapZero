// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps
`include "fcapz_version.vh"

// SWD probe model plus the bridge under test.  The probe changes SWDIO with
// SWCLK low and samples it just before the rising edge, as CMSIS-DAP does.
module fcapz_swd_test_bus (
    output reg         swclk,
    output wire        reg_wr_en,
    output wire        reg_rd_en,
    output wire [15:0] reg_addr,
    output wire [31:0] reg_wdata,
    input  wire [31:0] reg_rdata
);
    localparam [2:0] OK = 3'b001, FAULT = 3'b100, NO_REPLY = 3'b111;
    localparam bit DP = 1'b0, AP = 1'b1;
    localparam [3:0] DPIDR = 4'h0, ABORT = 4'h0, CTRL_STAT = 4'h4,
                     RESEND = 4'h8, SELECT = 4'h8, RDBUFF = 4'hC;
    localparam [3:0] CSW = 4'h0, TAR = 4'h4, DRW = 4'hC;
    localparam [31:0] DPIDR_VALUE = 32'h0FC1_1001;
    localparam [31:0] POWER_UP = 32'h5000_0000;

    reg  arst = 1'b0;
    reg  host_o = 1'b1, host_oe = 1'b1;
    wire swdio_o, swdio_oe;
    wire swdio = host_oe ? host_o : swdio_oe ? swdio_o : 1'b1;  // pull-up
    bit  orundetect = 0;  // the probe must know, to clock the data phase

    initial swclk = 1'b0;

    fcapz_swd_reg_iface dut (
        .arst(arst), .swclk(swclk), .swdio_i(swdio),
        .swdio_o(swdio_o), .swdio_oe(swdio_oe),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    always @(swclk or host_oe or swdio_oe) begin
        #1 if (host_oe && swdio_oe && !arst)
            $fatal(1, "SWDIO driven from both ends in %m");
    end

    task automatic clock_bit(output bit sampled);
        #5 sampled = swdio;
        swclk = 1'b1;
        #5 swclk = 1'b0;
        #2;
    endtask

    task automatic send(input logic [63:0] bits, input int count);
        bit unused;
        host_oe = 1'b1;
        for (int i = 0; i < count; i++) begin
            host_o = bits[i];
            clock_bit(unused);
        end
    endtask

    task automatic turnaround;
        bit unused;
        host_oe = 1'b0;
        clock_bit(unused);
    endtask

    task automatic idle(input int count = 8);
        repeat (count) send(0, 1);
    endtask

    task automatic line_reset(input int count = 50);
        repeat (count) send(1, 1);
    endtask

    function automatic [7:0] request(input bit ap, input bit rd, input [3:0] a);
        return {1'b1, 1'b0, ap ^ rd ^ a[2] ^ a[3], a[3], a[2], rd, ap, 1'b1};
    endfunction

    // One transfer, 46 clocks (13 on a FAULT without ORUNDETECT).
    task automatic transfer(input bit ap, input bit rd, input [3:0] a,
                            input [31:0] wdata, input bit bad_parity,
                            output reg [2:0] ack, output reg [31:0] rdata);
        bit b, par;
        rdata = 32'hDEAD_DEAD;
        send(request(ap, rd, a), 8);
        turnaround();
        for (int i = 0; i < 3; i++) begin
            clock_bit(b);
            ack[i] = b;
        end
        if (swdio_oe !== (ack == OK && rd))
            $fatal(1, "SWDIO enable is %b after ACK %b in %m", swdio_oe, ack);
        if (ack == OK && rd) begin
            par = 0;
            for (int i = 0; i < 32; i++) begin
                clock_bit(b);
                rdata[i] = b;
                par ^= b;
            end
            clock_bit(b);
            if (b !== par) $fatal(1, "Bad read parity in %m");
            // Released at the edge that samples the parity bit, not later:
            // the turnaround clock is the probe's to take the line over.
            if (swdio_oe) $fatal(1, "SWDIO still driven after the parity bit in %m");
            turnaround();
        end else if (ack == OK) begin
            turnaround();
            send(wdata, 32);
            send({63'b0, ^wdata ^ bad_parity}, 1);
        end else if (orundetect) begin
            turnaround();
            if (rd) repeat (33) turnaround();
            else    send({31'b0, 1'b1, 32'hFFFF_FFFF}, 33);
        end else begin
            turnaround();
        end
        host_oe = 1'b1;
        host_o  = 1'b0;
        #1;
        if (swdio_oe) $fatal(1, "SWDIO not released after a transfer in %m");
    endtask

    task automatic expect_ack(input bit ap, input bit rd, input [3:0] a,
                              input [31:0] wdata, input [2:0] expected);
        reg [2:0] ack;
        reg [31:0] unused;
        transfer(ap, rd, a, wdata, 1'b0, ack, unused);
        if (ack !== expected)
            $fatal(1, "ap=%b rd=%b a=%h: ACK %b, expected %b in %m",
                   ap, rd, a, ack, expected);
    endtask

    task automatic write(input bit ap, input [3:0] a, input [31:0] value);
        expect_ack(ap, 1'b0, a, value, OK);
    endtask

    task automatic read(input bit ap, input [3:0] a, output reg [31:0] value);
        reg [2:0] ack;
        transfer(ap, 1'b1, a, 0, 1'b0, ack, value);
        if (ack !== OK) $fatal(1, "Read ap=%b a=%h: ACK %b in %m", ap, a, ack);
    endtask

    task automatic check(input bit ap, input [3:0] a, input [31:0] expected);
        reg [31:0] value;
        read(ap, a, value);
        if (value !== expected)
            $fatal(1, "ap=%b a=%h: read %h, expected %h in %m", ap, a, value, expected);
    endtask

    // AP register read, with its posted result collected from RDBUFF
    task automatic check_ap(input [3:0] a, input [31:0] expected);
        reg [31:0] unused;
        read(AP, a, unused);
        check(DP, RDBUFF, expected);
    endtask

    // The sequence a probe sends to select SWD, whatever the port was doing
    task automatic connect;
        reg [31:0] value;
        line_reset(51);
        send(16'hE79E, 16);  // JTAG-to-SWD
        line_reset(51);
        idle(2);
        check(DP, DPIDR, DPIDR_VALUE);
        write(DP, ABORT, 32'h1E);
        write(DP, SELECT, 0);
        write(DP, CTRL_STAT, POWER_UP);
        read(DP, CTRL_STAT, value);
        if ((value & ~32'h40) !== 32'hF000_0000)  // READOK may be left over
            $fatal(1, "No power-up acknowledge: CTRL/STAT %h in %m", value);
        write(AP, CSW, 32'h0000_0012);
    endtask

    task automatic write_reg(input [15:0] address, input [31:0] value);
        write(AP, TAR, {16'b0, address});
        write(AP, DRW, value);
        idle(8);
    endtask

    task automatic check_read(input [15:0] address, input [31:0] expected,
                              input [31:0] mask = 32'hFFFF_FFFF);
        reg [31:0] value;
        write(AP, TAR, {16'b0, address});
        read(AP, DRW, value);
        #97;  // SWCLK may stop between the posted read and its collection.
        read(DP, RDBUFF, value);
        if ((value & mask) !== expected)
            $fatal(1, "Register %h: read %h, expected %h (mask %h) in %m",
                   address, value, expected, mask);
    endtask
endmodule

// Protocol test against a register model that records every access.
module fcapz_swd_reg_iface_protocol_case (output reg done = 1'b0);
    localparam bit DP = 1'b0, AP = 1'b1;
    localparam [2:0] OK = 3'b001, FAULT = 3'b100, NO_REPLY = 3'b111;
    // SELECT values
    localparam [31:0] BANK_BD = 32'h10, BANK_ID = 32'hF0;

    wire swclk, reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata;
    reg  [31:0] reg_rdata = 32'h0;

    fcapz_swd_test_bus bus (
        .swclk(swclk), .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    function automatic [31:0] pattern(input [15:0] a);
        return {~a, a} ^ 32'h5A00_0081;
    endfunction

    // The slowest target allowed: data valid only for the clock edge at
    // which the bridge takes it, junk at every other one.
    localparam int LATENCY = 31;
    int reads = 0, writes = 0, countdown = 0;
    reg [15:0] last_addr = 0;
    reg [31:0] last_wdata = 0;
    always @(posedge swclk) begin
        reg_rdata <= 32'hBAD0_BAD0;
        if (countdown != 0) begin
            countdown <= countdown - 1;
            if (countdown == 1) reg_rdata <= pattern(last_addr);
            if (reg_addr !== last_addr) $fatal(1, "reg_addr moved during a read");
        end
        if (reg_rd_en) begin
            reads     <= reads + 1;
            last_addr <= reg_addr;
            countdown <= LATENCY - 1;
        end
        if (reg_wr_en) begin
            writes     <= writes + 1;
            last_addr  <= reg_addr;
            last_wdata <= reg_wdata;
        end
        if (reg_rd_en && reg_wr_en) $fatal(1, "Both strobes at once");
    end

    task automatic check_counts(input int r, input int w, input string what);
        if (reads != r || writes != w)
            $fatal(1, "%s: %0d reads, %0d writes; expected %0d and %0d",
                   what, reads, writes, r, w);
    endtask

    task automatic check_write(input [15:0] a, input [31:0] d, input string what);
        if (last_addr !== a || last_wdata !== d)
            $fatal(1, "%s: wrote %h to %h, expected %h to %h",
                   what, last_wdata, last_addr, d, a);
    endtask

    task automatic reconnect;
        bus.line_reset();
        bus.idle(1);
        bus.check(DP, bus.DPIDR, bus.DPIDR_VALUE);
    endtask

    reg [2:0]  ack;
    reg [31:0] value;
    int r, w;

    initial begin
        #10;
        // Silent until a line reset, and 49 clocks are not one.
        bus.idle(4);
        bus.expect_ack(DP, 1, bus.DPIDR, 0, NO_REPLY);
        bus.idle(1);
        bus.line_reset(49);
        bus.idle(2);
        bus.expect_ack(DP, 1, bus.DPIDR, 0, NO_REPLY);
        bus.idle(1);
        bus.line_reset(50);
        bus.idle(1);
        bus.check(DP, bus.DPIDR, bus.DPIDR_VALUE);

        // After a line reset only a DPIDR read is accepted.
        bus.line_reset();
        bus.idle(2);
        bus.expect_ack(DP, 1, bus.CTRL_STAT, 0, NO_REPLY);
        bus.idle(1);
        bus.expect_ack(DP, 1, bus.DPIDR, 0, NO_REPLY);
        bus.connect();

        // Identification registers
        bus.write(DP, bus.SELECT, BANK_ID);
        bus.check_ap(4'hC, 32'h0001_0002);  // IDR
        bus.check_ap(4'h8, 32'h0000_0002);  // BASE: nothing there
        bus.check_ap(4'h4, 32'h0);          // CFG
        bus.write(DP, bus.SELECT, 32'h0100_0000 | BANK_ID);
        bus.check_ap(4'hC, 32'h0);          // no AP 1
        bus.write(DP, bus.SELECT, 32'h1);
        bus.check(DP, bus.CTRL_STAT, 32'h0000_0040);  // DLCR
        bus.write(DP, bus.SELECT, 0);

        // CSW: 32-bit transfers only, no packed increment
        bus.write(AP, bus.CSW, 32'h0000_0010);
        bus.check_ap(bus.CSW, 32'h0000_0052);
        bus.write(AP, bus.CSW, 32'h0000_0021);
        bus.check_ap(bus.CSW, 32'h0000_0042);

        // Single accesses, back to back with no idle clocks between transfers
        check_counts(0, 0, "Setup");
        bus.write(AP, bus.TAR, 32'h0000_8124);
        bus.write(AP, bus.DRW, 32'h94E1_5AB7);
        bus.check_ap(bus.TAR, 32'h0000_8124);
        check_counts(0, 1, "Write");
        check_write(16'h8124, 32'h94E1_5AB7, "Write");
        bus.read(AP, bus.DRW, value);
        bus.check(DP, bus.RDBUFF, pattern(16'h8124));
        bus.check(DP, bus.RESEND, pattern(16'h8124));
        bus.check(DP, bus.RESEND, pattern(16'h8124));
        bus.check(DP, bus.RDBUFF, pattern(16'h8124));
        check_counts(1, 1, "Read");

        // The longest runs of ones must not look like a line reset.
        bus.write(AP, bus.DRW, 32'hFFFF_FFFF);
        bus.write(AP, bus.DRW, 32'hFFFF_FFFE);
        bus.read(AP, bus.DRW, value);
        bus.check(DP, bus.RDBUFF, pattern(16'h8124));
        check_write(16'h8124, 32'hFFFF_FFFE, "Ones");
        check_counts(2, 3, "Ones");

        // Incrementing block, posted: each read returns the previous word.
        // It crosses the 1 KB boundary many MEM-APs stop at.
        bus.write(AP, bus.CSW, 32'h0000_0012);
        bus.write(AP, bus.TAR, 32'h0000_03F8);
        for (int i = 0; i < 4; i++) begin
            bus.read(AP, bus.DRW, value);
            if (i > 0 && value !== pattern(16'h03F8 + 16'(4*(i-1))))
                $fatal(1, "Block read word %0d: %h", i - 1, value);
        end
        bus.check(DP, bus.RDBUFF, pattern(16'h0404));
        bus.check_ap(bus.TAR, 32'h0000_0408);
        for (int i = 0; i < 3; i++)
            bus.write(AP, bus.DRW, 32'h1000 + i);
        bus.idle(1);  // one idle clock is enough to commit the last write
        check_write(16'h0410, 32'h1002, "Block write");
        check_counts(6, 6, "Blocks");

        // Banked data registers: the 16 bytes around TAR, no increment
        bus.write(DP, bus.SELECT, BANK_BD);
        for (int i = 0; i < 4; i++) begin
            bus.read(AP, 4'(4*i), value);
            bus.check(DP, bus.RDBUFF, pattern(16'h0410 + 16'(4*i)));
        end
        bus.write(AP, 4'h8, 32'h600D_F00D);
        bus.write(DP, bus.SELECT, 0);
        check_write(16'h0418, 32'h600D_F00D, "BD write");
        bus.check_ap(bus.TAR, 32'h0000_0414);
        check_counts(10, 7, "BD");

        // Bad write parity: dropped, WDATAERR, and FAULT until cleared
        bus.transfer(AP, 0, bus.DRW, 32'h1234_5678, 1'b1, ack, value);
        if (ack !== OK) $fatal(1, "Bad parity write: ACK %b", ack);
        bus.expect_ack(AP, 0, bus.DRW, 32'h1, FAULT);
        bus.expect_ack(DP, 1, bus.RDBUFF, 0, FAULT);
        bus.expect_ack(DP, 0, bus.SELECT, 0, FAULT);
        bus.expect_ack(DP, 0, bus.CTRL_STAT, 0, FAULT);
        bus.check(DP, bus.DPIDR, bus.DPIDR_VALUE);
        bus.check(DP, bus.CTRL_STAT, 32'hF000_0080);
        bus.write(DP, bus.ABORT, 32'h16);  // everything but WDERRCLR
        bus.expect_ack(AP, 1, bus.DRW, 0, FAULT);
        bus.write(DP, bus.ABORT, 32'h08);
        bus.check_ap(bus.TAR, 32'h0000_0414);
        bus.check(DP, bus.CTRL_STAT, 32'hF000_0040);
        check_counts(10, 7, "Bad parity");

        // Above the 16-bit register space: STICKYERR, and no aliased access
        bus.write(AP, bus.TAR, 32'h0000_FFFC);
        bus.read(AP, bus.DRW, value);
        bus.check(DP, bus.RDBUFF, pattern(16'hFFFC));
        bus.read(AP, bus.DRW, value);  // TAR is now 0x10000
        bus.expect_ack(DP, 1, bus.RDBUFF, 0, FAULT);
        bus.check(DP, bus.CTRL_STAT, 32'hF000_0020);
        bus.write(DP, bus.ABORT, 32'h04);
        bus.write(AP, bus.TAR, 32'h8000_0000);
        bus.write(AP, bus.DRW, 32'h1);
        bus.expect_ack(AP, 1, bus.CSW, 0, FAULT);
        bus.write(DP, bus.ABORT, 32'h04);
        check_counts(11, 7, "Out of range");

        // ORUNDETECT: a data phase follows a FAULT too
        bus.write(DP, bus.CTRL_STAT, bus.POWER_UP | 32'h1);
        bus.orundetect = 1;
        bus.write(AP, bus.DRW, 32'h1);
        bus.expect_ack(AP, 0, bus.DRW, 0, FAULT);
        bus.expect_ack(AP, 1, bus.DRW, 0, FAULT);
        bus.expect_ack(DP, 1, bus.RDBUFF, 0, FAULT);
        bus.check(DP, bus.CTRL_STAT, 32'hF000_0023);
        bus.write(DP, bus.ABORT, 32'h04);
        bus.check(DP, bus.CTRL_STAT, 32'hF000_0003);
        bus.write(DP, bus.ABORT, 32'h10);
        bus.write(DP, bus.CTRL_STAT, bus.POWER_UP);
        bus.orundetect = 0;
        bus.write(AP, bus.TAR, 32'h0000_0040);
        check_counts(11, 7, "Overrun");

        // Malformed requests lock the port until a line reset, which keeps
        // the registers.
        for (int bad = 0; bad < 3; bad++) begin
            bus.send(bus.request(DP, 1, bus.DPIDR) ^
                     (bad == 0 ? 8'h20 : bad == 1 ? 8'h40 : 8'h80), 8);
            bus.idle(2);
            bus.expect_ack(DP, 1, bus.DPIDR, 0, NO_REPLY);
            bus.idle(1);
            reconnect();
        end
        bus.check_ap(bus.TAR, 32'h0000_0040);

        // A probe that gives up inside a write and sends a line reset gets
        // the port back.  The port cannot tell the reset from data until the
        // write's 33 bits are in, so the ones complete the word: parity drops
        // it when their number is even and lets it through when it is odd.
        for (int zeros = 10; zeros <= 11; zeros++) begin
            bus.send(bus.request(AP, 0, bus.DRW), 8);
            repeat (5) bus.turnaround();
            bus.send(64'h0, zeros);
            bus.line_reset(33 - zeros + 50);
            bus.idle(1);
            bus.check(DP, bus.DPIDR, bus.DPIDR_VALUE);
            bus.read(DP, bus.CTRL_STAT, value);
            if (value[7] !== (zeros == 10))
                $fatal(1, "WDATAERR is %b after %0d zeros", value[7], zeros);
            bus.write(DP, bus.ABORT, 32'h1E);
            check_counts(11, 7 + (zeros == 11 ? 1 : 0), "Abandoned write");
        end

        // Random traffic, checked against the register model
        bus.write(AP, bus.CSW, 32'h0000_0002);
        for (int i = 0; i < 300; i++) begin
            value = $urandom;
            r = reads;
            w = writes;
            bus.write(AP, bus.TAR, value & 32'h0000_FFFF);
            if (value[31]) begin
                bus.write(AP, bus.DRW, ~value);
                bus.idle($urandom_range(4, 1));
                check_write({value[15:2], 2'b00}, ~value, "Random write");
                check_counts(r, w + 1, "Random write");
            end else begin
                bus.check_ap(bus.DRW, pattern({value[15:2], 2'b00}));
                check_counts(r + 1, w, "Random read");
            end
        end

        // Power-on reset releases SWDIO without a clock and clears everything.
        bus.write(AP, bus.TAR, 32'h0000_0040);
        bus.send(bus.request(DP, 1, bus.DPIDR), 8);
        bus.turnaround();
        if (bus.swdio_oe !== 1'b1) $fatal(1, "No ACK to interrupt");
        bus.arst = 1'b1;
        #1;
        if (bus.swdio_oe !== 1'b0) $fatal(1, "Reset did not release SWDIO");
        bus.arst = 1'b0;
        reconnect();
        bus.check(DP, bus.CTRL_STAT, 32'h0);
        bus.check_ap(bus.TAR, 32'h0);
        done = 1'b1;
    end
endmodule

// The real cores behind the bridge, clocked from SWCLK alone
module fcapz_swd_reg_iface_managed_case (output reg done = 1'b0);
    localparam [15:0] VERSION = 16'h0000;
    localparam [15:0] ELA_CTRL = 16'h0004;
    localparam [15:0] ELA_STATUS = 16'h0008;
    localparam [15:0] ELA_PRETRIG = 16'h0014;
    localparam [15:0] ELA_POSTTRIG = 16'h0018;
    localparam [15:0] ELA_CAPTURE_LEN = 16'h001C;
    localparam [15:0] ELA_TRIG_MODE = 16'h0020;
    localparam [15:0] ELA_TRIG_VALUE = 16'h0024;
    localparam [15:0] ELA_TRIG_MASK = 16'h0028;
    localparam [15:0] ELA_DATA = 16'h0100;
    localparam [15:0] EIO_INPUT = 16'h0010;
    localparam [15:0] EIO_OUTPUT = 16'h0100;
    localparam [15:0] MGR_COUNT = 16'hF004;
    localparam [15:0] MGR_ACTIVE = 16'hF008;
    localparam [31:0] EIO_INPUT_DATA = 32'h6789_ABCD;
    localparam [31:0] EIO_OUTPUT_DATA = 32'hCDEF_1234;
    localparam [7:0] TRIGGER = 8'hA6;

    reg sample_clk = 1'b0;
    reg sample_rst = 1'b0;
    reg [7:0] probe = 8'h0;
    wire [31:0] eio_out;
    wire swclk, reg_wr_en, reg_rd_en, hub_rst, proto_rst;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    always #7 sample_clk = ~sample_clk;
    always @(negedge sample_clk) probe <= probe + 8'd1;

    fcapz_swd_test_bus bus (
        .swclk(swclk), .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    fcapz_hub_reset #(.TLR_RESET_EN(0)) hub_reset (
        .tck(swclk), .any_sample_rst(sample_rst), .hub_por(1'b0), .tlr(1'b0),
        .por_rst(hub_rst), .proto_rst(proto_rst), .tlr_sync()
    );

    fcapz_debug_multi_core #(
        .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(8), .DEPTH(16),
        .BURST_EN(0), .USER1_DATA_EN(1), .HEADER_EN(0), .TLR_RESET_EN(0),
        .EIO_IN_W(32), .EIO_OUT_W(32)
    ) target (
        .ela_sample_clk(sample_clk), .ela_sample_rst(sample_rst),
        .ela_probe_in(probe), .ela_trigger_in(1'b0),
        .eio_probe_in(EIO_INPUT_DATA), .eio_probe_out(eio_out),
        .jtag_clk(swclk), .jtag_rst(hub_rst), .proto_rst(proto_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_addr(4'b0), .burst_rd_active(1'b0)
    );

    reg [31:0] value;

    initial begin
        #1 sample_rst = 1'b1;
        repeat (4) @(negedge sample_clk);
        sample_rst = 1'b0;

        bus.connect();
        bus.check_read(MGR_COUNT, 32'd2);
        bus.check_read(VERSION, `FCAPZ_ELA_VERSION_REG);
        bus.write_reg(ELA_PRETRIG, 32'd3);
        bus.write_reg(ELA_POSTTRIG, 32'd8);
        bus.write_reg(ELA_TRIG_MODE, 32'd1);
        bus.write_reg(ELA_TRIG_VALUE, {24'b0, TRIGGER});
        bus.write_reg(ELA_TRIG_MASK, 32'hFF);
        bus.write_reg(ELA_CTRL, 32'd1);
        // The capture completes in the sample domain while SWCLK is stopped.
        repeat (600) @(negedge sample_clk);
        bus.check_read(ELA_STATUS, 32'h6, 32'hF);
        bus.check_read(ELA_CAPTURE_LEN, 32'd12);

        // The capture as one incrementing block, no idle clocks inside it
        bus.write(bus.AP, bus.TAR, {16'b0, ELA_DATA});
        bus.read(bus.AP, bus.DRW, value);
        for (int i = 0; i < 12; i++) begin
            if (i == 11) bus.read(bus.DP, bus.RDBUFF, value);
            else         bus.read(bus.AP, bus.DRW, value);
            if (value !== {24'b0, TRIGGER - 8'd3 + 8'(i)})
                $fatal(1, "Capture sample %0d: %h", i, value);
        end

        // Back-to-back slot select and read: no idle clocks to settle in
        bus.write(bus.AP, bus.CSW, 32'h0000_0002);
        bus.write(bus.AP, bus.TAR, {16'b0, MGR_ACTIVE});
        bus.write(bus.AP, bus.DRW, 32'd1);
        bus.check_ap(bus.DRW, 32'd1);
        bus.check_read(VERSION, `FCAPZ_EIO_VERSION_REG);
        bus.check_read(EIO_INPUT, EIO_INPUT_DATA);
        bus.write(bus.AP, bus.TAR, {16'b0, EIO_OUTPUT});
        bus.write(bus.AP, bus.DRW, EIO_OUTPUT_DATA);
        bus.check_ap(bus.DRW, EIO_OUTPUT_DATA);
        if (eio_out !== EIO_OUTPUT_DATA)
            $fatal(1, "EIO write did not reach the pins");

        // Reconnecting leaves the cores as they were.
        bus.connect();
        bus.check_read(MGR_ACTIVE, 32'd1);
        bus.check_read(EIO_OUTPUT, EIO_OUTPUT_DATA);
        done = 1'b1;
    end
endmodule

module fcapz_swd_reg_iface_tb;
    wire protocol_done, managed_done;
    fcapz_swd_reg_iface_protocol_case u_protocol (.done(protocol_done));
    fcapz_swd_reg_iface_managed_case  u_managed  (.done(managed_done));

    initial begin
        wait (protocol_done && managed_done);
        $display("fcapz_swd_reg_iface_tb PASS (protocol, managed cores)");
        $finish;
    end

    initial begin
        #20_000_000 $fatal(1, "Timeout: protocol=%b managed=%b", protocol_done, managed_done);
    end
endmodule
