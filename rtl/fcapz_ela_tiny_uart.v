// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Tiny ELA over a UART: the smallest fcapz logic analyzer.
//
// fcapz_ela_tiny behind a single-chain fcapz_uart_tap, for boards whose fabric
// has no JTAG (iCE40 on the pico-ice, Trion T8F49 on Forgix, ...) and little
// room.  Next to fcapz_ela_uart it drops the burst chain (jtag_burst_read and
// the bridge's second chain) as well as the full core's options: samples come
// back through the control chain's DATA register window, one word per scan.
//
// Chain map (the sel[] index of fcapz_uart_tap):
//   chain 1 -> control registers (jtag_reg_iface)
//
// Host side: fcapz.transport.SerialTapTransport, unchanged.  The bridge
// reports one chain, so the host reads samples through the register window
// without being told (no --no-burst needed).
//
// Measured with yosys + nextpnr on an iCE40UP5K (24 MHz, 1 Mbaud, 8 bits x
// 1024 samples): 1,288 logic cells and 2 EBR, sample clock Fmax about 36 MHz.
// On the same part fcapz_ela with every option off behind the same bridge
// takes about 2,080 cells, and fcapz_ela_uart with its default parameters
// (comparator B, burst chain) 2,348, closing at about 27 MHz.

module fcapz_ela_tiny_uart #(
    // UART front-end
    parameter CLK_HZ        = 50_000_000,
    parameter BAUD_RATE     = 1_000_000,
    // Drop a command that stalls mid-parse for this long (0 = never); see
    // fcapz_uart_tap.v.
    parameter RX_TIMEOUT_US = 10_000,
    // Tiny ELA core
    parameter SAMPLE_W      = 8,
    parameter DEPTH         = 1024,
    parameter STARTUP_ARM   = 0
) (
    input  wire                sample_clk,
    input  wire                sample_rst,
    input  wire [SAMPLE_W-1:0] probe_in,
    output wire                armed_out,

    // Host link: straight to a USB-serial bridge (an RP2040 UART on the
    // pico-ice, the configuration pins on Forgix).
    input  wire                uart_rxd,
    output wire                uart_txd
);

    // The widest DR is the control chain's 49-bit frame
    // (32 data + 16 address + 1 read/write).
    localparam DR_BITS = 49;

    wire       tap_tck, tap_tdi;
    wire       tap_capture, tap_shift, tap_update;
    wire [0:0] tap_sel;
    wire [0:0] tap_tdo;

    // Do not clock the core from the interface's reg_clk output: without -flatten,
    // yosys then chains two clock buffers on TCK and reads fail (issue 108).
    wire        jtag_rst;
    wire        jtag_wr_en, jtag_rd_en;
    wire [15:0] jtag_addr;
    wire [31:0] jtag_wdata, jtag_rdata;
    wire        jtag_rst_sync;

    fcapz_uart_tap #(
        .CLK_HZ(CLK_HZ), .BAUD_RATE(BAUD_RATE),
        .NUM_CHAINS(1), .MAX_DR_BITS(DR_BITS),
        .RX_TIMEOUT_US(RX_TIMEOUT_US)
    ) u_tap (
        .clk(sample_clk), .arst(sample_rst),
        .uart_rxd(uart_rxd), .uart_txd(uart_txd),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo),
        .capture(tap_capture), .shift(tap_shift),
        .update(tap_update), .sel(tap_sel)
    );

    // Released in sample_clk, as in fcapz_ela_uart: tck is generated from
    // sample_clk by the bridge and stands still until the first scan, so a
    // synchroniser on tck would hold the chain in reset into that scan.
    reset_sync u_rst_sync (
        .clk(sample_clk),
        .arst(sample_rst),
        .srst(jtag_rst_sync)
    );

    jtag_reg_iface u_reg (
        .arst(jtag_rst_sync),
        .tck(tap_tck), .tdi(tap_tdi), .tdo(tap_tdo[0]), .tdo_next(),
        .capture(tap_capture), .shift_en(tap_shift),
        .update(tap_update), .sel(tap_sel[0]),
        .reg_clk(), .reg_rst(jtag_rst),
        .reg_wr_en(jtag_wr_en), .reg_rd_en(jtag_rd_en),
        .reg_addr(jtag_addr), .reg_wdata(jtag_wdata),
        .reg_rdata(jtag_rdata)
    );

    fcapz_ela_tiny #(
        .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH), .STARTUP_ARM(STARTUP_ARM)
    ) u_ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst),
        .probe_in(probe_in),
        .trigger_in(1'b0), .trigger_out(),
        .armed_out(armed_out),
        .jtag_clk(tap_tck), .jtag_rst(jtag_rst),
        .jtag_wr_en(jtag_wr_en), .jtag_rd_en(jtag_rd_en),
        .jtag_addr(jtag_addr), .jtag_wdata(jtag_wdata),
        .jtag_rdata(jtag_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr({$clog2(DEPTH){1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(),
        .burst_start(), .burst_timestamp(), .burst_start_ptr()
    );

endmodule
