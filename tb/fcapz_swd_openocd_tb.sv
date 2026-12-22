// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// An ELA and an EIO behind a core manager and the SWD port, with the two
// wires driven by OpenOCD.  Takes OpenOCD's remote_bitbang characters on
// stdin and answers each SWDIO read with "0" or "1" on stdout, until stdin
// closes.  tests/swd_sim.py runs it and carries the characters.
module fcapz_swd_openocd_tb;
    integer ch;
    reg  swclk = 1'b0;
    reg  host_o = 1'b1, host_oe = 1'b1;
    wire swdio_o, swdio_oe;
    wire swdio = host_oe ? host_o : swdio_oe ? swdio_o : 1'b1;  // pull-up

    reg  sample_clk = 1'b0;
    reg  sample_rst = 1'b1;
    reg  [7:0] probe = 8'h0;
    wire [31:0] eio_out;
    wire reg_wr_en, reg_rd_en, hub_rst, proto_rst;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    always #19 sample_clk = ~sample_clk;
    always @(negedge sample_clk) probe <= probe + 8'd1;

    fcapz_swd_reg_iface dut (
        .arst(1'b0), .swclk(swclk), .swdio_i(swdio),
        .swdio_o(swdio_o), .swdio_oe(swdio_oe),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    fcapz_hub_reset #(.TLR_RESET_EN(0)) hub_reset (
        .tck(swclk), .any_sample_rst(sample_rst), .hub_por(1'b0), .tlr(1'b0),
        .por_rst(hub_rst), .proto_rst(proto_rst), .tlr_sync()
    );

    // The EIO reads back the inverse of what it drives.
    fcapz_debug_multi_core #(
        .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(8), .DEPTH(1024),
        .BURST_EN(0), .USER1_DATA_EN(1), .HEADER_EN(0), .TLR_RESET_EN(0),
        .EIO_IN_W(32), .EIO_OUT_W(32)
    ) target (
        .ela_sample_clk(sample_clk), .ela_sample_rst(sample_rst),
        .ela_probe_in(probe), .ela_trigger_in(1'b0),
        .eio_probe_in(~eio_out), .eio_probe_out(eio_out),
        .jtag_clk(swclk), .jtag_rst(hub_rst), .proto_rst(proto_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_addr(10'b0), .burst_rd_active(1'b0)
    );

    // Time moves only with the probe, 20 ns for each clock level.
    initial begin
        repeat (4) @(negedge sample_clk);
        sample_rst = 1'b0;
        ch = $fgetc(32'h8000_0000);
        while (ch != -1) begin
            case (ch)
                "O": host_oe = 1'b1;
                "o": host_oe = 1'b0;
                "c": begin
                    if (host_oe) $fatal(1, "The probe samples a bit it drives");
                    $write("%b", swdio);
                    $fflush;
                end
                "d", "e", "f", "g": begin
                    if (host_oe && swdio_oe)
                        $fatal(1, "The probe and the port both drive SWDIO");
                    ch = ch - "d";
                    host_o = ch[0];
                    swclk = ch[1];
                    #20;
                end
                default: ;
            endcase
            ch = $fgetc(32'h8000_0000);
        end
        $finish;
    end
endmodule
