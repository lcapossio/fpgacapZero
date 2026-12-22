// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Whole-SoC simulation of examples/arty_a7/arty_a7_vex_ela_top: the REAL top,
// the real VexRiscv core running the real firmware image (vex_ela/fw/fw.mem),
// the real interconnect, demux, guards, mailbox and both ELAs. Only the three
// things iverilog cannot model are replaced, by the stubs at the bottom of this
// file: the MMCM (fixed 100 MHz / 76.92 MHz clocks), BUFG, and the JTAG-to-AXI
// bridge, which becomes a bench-driven AXI master in the same slot -- so the
// bench plays the host exactly as hw_mb_capture.py does over JTAG.
//
// What it proves that no other bench does: the completion INTERRUPT path, end
// to end. Each ELA's irq_out reaches a CPU interrupt line, the firmware's trap
// handler records it, and the capture's completion is detected from that. The
// checks mirror hw_mb_capture.py's, plus the negative control:
//
//   * boot: READY published, core 1 came up armed (STARTUP_ARM=1)
//   * per request, per core: RESULT 0, DONE, raw CAPTURE_LEN 6, samples
//     {V-2 .. V+3}, and IRQ_COUNT advancing by exactly one per core
//   * IRQ_CUT set: the captures still complete with correct samples, every core
//     reports ERR_IRQ_TIMEOUT, and IRQ_COUNT does NOT advance -- so completion
//     really was arriving by interrupt
//   * IRQ_CUT cleared: interrupt-driven again
//
// Run with examples/arty_a7/sim_vex_ela_soc.py, which builds the firmware with
// short spin budgets (so the negative control's timeouts are cheap to simulate)
// and runs this bench next to the resulting fw.mem.

module arty_vex_ela_soc_tb;
    localparam [31:0] MB = 32'h4001_0000;
    localparam [31:0] MB_REQ = 32'h00, MB_ACK = 32'h04, MB_TRIGVAL = 32'h08;
    localparam [31:0] MB_READY = 32'h10, MB_IRQ_COUNT = 32'h18;
    localparam [31:0] MB_BOOT_STATUS1 = 32'h1C, MB_IRQ_CUT = 32'h40;
    localparam [31:0] MB_CORE0 = 32'h20, MB_CORE1 = 32'h30;
    localparam [31:0] OFF_CAPLEN = 32'h0, OFF_CAPLEN_RAW = 32'h4;
    localparam [31:0] OFF_STATUS = 32'h8, OFF_RESULT = 32'hC;
    localparam [31:0] MB_SAMPLES0 = 32'h80, MB_SAMPLES1 = 32'hC0;
    localparam [31:0] READY_MAGIC = 32'hFCA2_0A01;
    localparam [31:0] ERR_IRQ_TIMEOUT = 32'h10;
    localparam [31:0] STATUS_DONE = 32'h4;
    localparam integer PRETRIG = 2, CAP_LEN = 6;

    reg        clk = 1'b0;
    reg  [3:0] btn = 4'h0;
    wire [3:0] led;

    always #5 clk = ~clk;

    arty_a7_vex_ela_top dut (.clk(clk), .btn(btn), .led(led));

    integer passed = 0;
    integer failed = 0;

    task check(input [511:0] name, input [31:0] got, input [31:0] exp);
        begin
            if (got === exp) begin
                passed = passed + 1;
            end else begin
                failed = failed + 1;
                $display("FAIL: %0s: got 0x%08x, expected 0x%08x", name, got, exp);
            end
        end
    endtask

    // Host accesses through the bridge's slot.
    task hw(input [31:0] addr, input [31:0] data);
        dut.u_ejtagaxi.write(addr, data);
    endtask

    task hr(input [31:0] addr, output [31:0] data);
        dut.u_ejtagaxi.read(addr, data);
    endtask

    reg [31:0] req_id;
    reg [31:0] irq_prev;

    // One host request, checked the way hw_mb_capture.py checks it. cut=1 is
    // the negative control: completion must still happen, but late and
    // reported as ERR_IRQ_TIMEOUT, with no interrupt counted.
    task request(input [7:0] value, input cut);
        reg [31:0] v, ack, irq_now, exp_result;
        integer c, j, spins;
        reg [31:0] core_off, samp_off;
        begin
            req_id = req_id + 1;
            hw(MB + MB_ACK, ~req_id);
            hw(MB + MB_IRQ_COUNT, 32'h0);
            for (c = 0; c < 2; c = c + 1) begin
                core_off = c ? MB_CORE1 : MB_CORE0;
                samp_off = c ? MB_SAMPLES1 : MB_SAMPLES0;
                hw(MB + core_off + OFF_CAPLEN, 0);
                hw(MB + core_off + OFF_CAPLEN_RAW, 0);
                hw(MB + core_off + OFF_STATUS, 0);
                hw(MB + core_off + OFF_RESULT, 32'hFFFF_FFFF);
                for (j = 0; j < CAP_LEN; j = j + 1)
                    hw(MB + samp_off + 4 * j, 32'hDEAD_0000 | j);
            end
            hw(MB + MB_TRIGVAL, {24'h0, value});
            hw(MB + MB_REQ, req_id);

            spins = 0;
            ack = 0;
            while (ack !== req_id && spins < 20000) begin
                hr(MB + MB_ACK, ack);
                spins = spins + 1;
            end
            check("request acknowledged", ack, req_id);

            exp_result = cut ? ERR_IRQ_TIMEOUT : 32'h0;
            for (c = 0; c < 2; c = c + 1) begin
                core_off = c ? MB_CORE1 : MB_CORE0;
                samp_off = c ? MB_SAMPLES1 : MB_SAMPLES0;
                hr(MB + core_off + OFF_RESULT, v);
                check(c ? "core1 RESULT" : "core0 RESULT", v, exp_result);
                hr(MB + core_off + OFF_STATUS, v);
                check(c ? "core1 STATUS has DONE" : "core0 STATUS has DONE",
                      v & STATUS_DONE, STATUS_DONE);
                hr(MB + core_off + OFF_CAPLEN_RAW, v);
                check(c ? "core1 raw CAPTURE_LEN" : "core0 raw CAPTURE_LEN", v, CAP_LEN);
                for (j = 0; j < CAP_LEN; j = j + 1) begin
                    hr(MB + samp_off + 4 * j, v);
                    check(c ? "core1 sample" : "core0 sample",
                          v & 32'hFF, (value - PRETRIG + j) & 8'hFF);
                end
            end

            hr(MB + MB_IRQ_COUNT, irq_now);
            check(cut ? "IRQ_COUNT did not advance with the interrupt cut"
                      : "IRQ_COUNT advanced by one per core",
                  irq_now - irq_prev, cut ? 32'd0 : 32'd2);
            $display("[soc] value=0x%02x cut=%0d: IRQ_COUNT %0d -> %0d",
                     value, cut, irq_prev, irq_now);
            irq_prev = irq_now;
        end
    endtask

    reg [31:0] r;
    integer k;

    initial begin
        $timeformat(-9, 0, " ns", 0);
        btn = 4'h1;
        repeat (20) @(posedge clk);
        btn = 4'h0;
        wait (dut.axi_rst === 1'b0);

        // ---- boot ------------------------------------------------------------
        r = 0;
        k = 0;
        while (r !== READY_MAGIC && k < 20000) begin
            hr(MB + MB_READY, r);
            k = k + 1;
        end
        check("firmware published READY", r, READY_MAGIC);
        hr(MB + MB_BOOT_STATUS1, r);
        check("core1 came up armed, never triggered (BOOT_STATUS1)", r, 32'h1);
        hr(MB + MB_IRQ_CUT, r);
        check("firmware cleared IRQ_CUT at boot", r, 32'h0);

        hr(MB + MB_REQ, req_id);
        irq_prev = 0;

        // ---- interrupt-driven captures ---------------------------------------
        request(8'h40, 1'b0);
        request(8'h47, 1'b0);
        request(8'hFF, 1'b0);   // the window wraps through 0x00

        // ---- negative control: interrupt lines left masked -------------------
        hw(MB + MB_IRQ_CUT, 32'h1);
        request(8'h55, 1'b1);
        request(8'h01, 1'b1);   // the window wraps the other way

        // ---- and back ---------------------------------------------------------
        hw(MB + MB_IRQ_CUT, 32'h0);
        request(8'h80, 1'b0);

        $display("=== Summary: %0d passed, %0d failed ===", passed, failed);
        if (failed != 0) $display("RESULT: FAIL");
        else             $display("RESULT: PASS");
        $finish;
    end

    initial begin
        #20_000_000;
        $display("FAIL: global timeout");
        $display("=== Summary: %0d passed, %0d failed ===", passed, failed + 1);
        $display("RESULT: FAIL");
        $finish;
    end
endmodule

// ============================================================================
// Stubs for the vendor-only pieces of the top.
// ============================================================================

// Two free-running clocks at the frequencies the real MMCM makes, and LOCKED
// after a short delay. Their edges never align for long (10 ns vs 13 ns), so
// every CDC in the ELAs is exercised across a moving phase, as on silicon.
module MMCME2_BASE #(
    parameter BANDWIDTH = "OPTIMIZED",
    parameter real CLKIN1_PERIOD = 10.0,
    parameter integer DIVCLK_DIVIDE = 1,
    parameter real CLKFBOUT_MULT_F = 10.0,
    parameter real CLKOUT0_DIVIDE_F = 10.0,
    parameter integer CLKOUT1_DIVIDE = 13,
    parameter real CLKOUT0_DUTY_CYCLE = 0.5,
    parameter real CLKOUT1_DUTY_CYCLE = 0.5,
    parameter real CLKOUT0_PHASE = 0.0,
    parameter real CLKOUT1_PHASE = 0.0
) (
    input  wire CLKIN1, CLKFBIN, RST, PWRDWN,
    output wire CLKFBOUT, CLKFBOUTB,
    output reg  CLKOUT0 = 1'b0,
    output wire CLKOUT0B,
    output reg  CLKOUT1 = 1'b0,
    output wire CLKOUT1B, CLKOUT2, CLKOUT2B, CLKOUT3, CLKOUT3B,
    output wire CLKOUT4, CLKOUT5, CLKOUT6,
    output reg  LOCKED = 1'b0
);
    always #5.0 CLKOUT0 = ~CLKOUT0;   // 100.00 MHz
    always #6.5 CLKOUT1 = ~CLKOUT1;   //  76.92 MHz
    initial #500 LOCKED = 1'b1;
    assign CLKFBOUT = CLKIN1;
    assign {CLKFBOUTB, CLKOUT0B, CLKOUT1B, CLKOUT2, CLKOUT2B, CLKOUT3,
            CLKOUT3B, CLKOUT4, CLKOUT5, CLKOUT6} = 10'b0;
endmodule

module BUFG (input wire I, output wire O);
    assign O = I;
endmodule

// The JTAG-to-AXI bridge's slot, driven by the bench instead of a JTAG host:
// single-beat INCR accesses, one at a time, as the bridge issues them.
module fcapz_ejtagaxi_xilinx7 #(
    parameter ADDR_W = 32,
    parameter DATA_W = 32,
    parameter FIFO_DEPTH = 16,
    parameter CMD_FIFO_DEPTH = 16,
    parameter RESP_FIFO_DEPTH = 16,
    parameter CMD_FIFO_MEMORY_TYPE = "distributed",
    parameter TIMEOUT = 4096,
    parameter DEBUG_EN = 0,
    parameter CHAIN = 4
) (
    input  wire              axi_clk,
    input  wire              axi_rst,
    output reg  [ADDR_W-1:0] m_axi_awaddr = 0,
    output wire [7:0]        m_axi_awlen,
    output wire [2:0]        m_axi_awsize,
    output wire [1:0]        m_axi_awburst,
    output reg               m_axi_awvalid = 1'b0,
    input  wire              m_axi_awready,
    output wire [2:0]        m_axi_awprot,
    output reg  [DATA_W-1:0] m_axi_wdata = 0,
    output wire [3:0]        m_axi_wstrb,
    output reg               m_axi_wvalid = 1'b0,
    input  wire              m_axi_wready,
    output wire              m_axi_wlast,
    input  wire [1:0]        m_axi_bresp,
    input  wire              m_axi_bvalid,
    output reg               m_axi_bready = 1'b0,
    output reg  [ADDR_W-1:0] m_axi_araddr = 0,
    output wire [7:0]        m_axi_arlen,
    output wire [2:0]        m_axi_arsize,
    output wire [1:0]        m_axi_arburst,
    output reg               m_axi_arvalid = 1'b0,
    input  wire              m_axi_arready,
    output wire [2:0]        m_axi_arprot,
    input  wire [DATA_W-1:0] m_axi_rdata,
    input  wire [1:0]        m_axi_rresp,
    input  wire              m_axi_rvalid,
    output reg               m_axi_rready = 1'b0,
    input  wire              m_axi_rlast
);
    assign m_axi_awlen = 8'd0, m_axi_arlen = 8'd0;
    assign m_axi_awsize = 3'd2, m_axi_arsize = 3'd2;
    assign m_axi_awburst = 2'b01, m_axi_arburst = 2'b01;
    assign m_axi_awprot = 3'b000, m_axi_arprot = 3'b000;
    assign m_axi_wstrb = 4'hF;
    assign m_axi_wlast = 1'b1;

    task write(input [ADDR_W-1:0] addr, input [DATA_W-1:0] data);
        reg aw_done, w_done;
        begin
            @(posedge axi_clk); #1;
            m_axi_awaddr = addr; m_axi_awvalid = 1'b1;
            m_axi_wdata = data;  m_axi_wvalid = 1'b1;
            aw_done = 1'b0; w_done = 1'b0;
            while (!(aw_done && w_done)) begin
                @(posedge axi_clk);
                if (m_axi_awvalid && m_axi_awready) aw_done = 1'b1;
                if (m_axi_wvalid && m_axi_wready)   w_done = 1'b1;
                #1;
                if (aw_done) m_axi_awvalid = 1'b0;
                if (w_done)  m_axi_wvalid = 1'b0;
            end
            m_axi_bready = 1'b1;
            @(posedge axi_clk);
            while (!m_axi_bvalid) @(posedge axi_clk);
            if (m_axi_bresp != 2'b00) begin
                arty_vex_ela_soc_tb.failed = arty_vex_ela_soc_tb.failed + 1;
                $display("FAIL: bridge write 0x%08x got BRESP %0d", addr, m_axi_bresp);
            end
            #1 m_axi_bready = 1'b0;
        end
    endtask

    task read(input [ADDR_W-1:0] addr, output [DATA_W-1:0] data);
        begin
            @(posedge axi_clk); #1;
            m_axi_araddr = addr; m_axi_arvalid = 1'b1;
            @(posedge axi_clk);
            while (!m_axi_arready) @(posedge axi_clk);
            #1 m_axi_arvalid = 1'b0;
            m_axi_rready = 1'b1;
            @(posedge axi_clk);
            while (!m_axi_rvalid) @(posedge axi_clk);
            data = m_axi_rdata;
            if (m_axi_rresp != 2'b00) begin
                arty_vex_ela_soc_tb.failed = arty_vex_ela_soc_tb.failed + 1;
                $display("FAIL: bridge read 0x%08x got RRESP %0d", addr, m_axi_rresp);
            end
            #1 m_axi_rready = 1'b0;
        end
    endtask
endmodule
