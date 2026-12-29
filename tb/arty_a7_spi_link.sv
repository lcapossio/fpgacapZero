// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Run 49-bit JTAG scans read from stdin on arty_a7_spi_top and print what they
// return.  tests/test_arty_spi_rtl.py drives it with the host code and checks
// that the hardware test uses.  The Xilinx primitives below model only what
// that design needs.

module BSCANE2 #(parameter JTAG_CHAIN = 1) (
    output wire TCK, TDI, CAPTURE, SHIFT, UPDATE, SEL, DRCK, RUNTEST, RESET,
    input  wire TDO
);
    reg tck = 1'b0, tdi = 1'b0, capture = 1'b0, shift = 1'b0, update = 1'b0;
    assign {TCK, TDI, CAPTURE, SHIFT, UPDATE} = {tck, tdi, capture, shift, update};
    assign {SEL, DRCK, RUNTEST, RESET} = 4'b1000;
endmodule

module IOBUF (inout wire IO, input wire I, T, output wire O);
    assign #3 IO = T ? 1'bz : I;
    assign #1 O = IO;
endmodule

module BUFG (input wire I, output wire O);
    assign #3 O = I;
endmodule

module PLLE2_BASE #(
    parameter real CLKIN1_PERIOD = 10.0,
    parameter integer CLKFBOUT_MULT = 5, CLKOUT0_DIVIDE = 1
) (
    input  wire CLKIN1, CLKFBIN, PWRDWN, RST,
    output wire CLKFBOUT, CLKOUT1, CLKOUT2, CLKOUT3, CLKOUT4, CLKOUT5,
    output reg  CLKOUT0, LOCKED
);
    initial begin
        CLKOUT0 = 1'b0;
        LOCKED = 1'b0;
        #300 LOCKED = 1'b1;
    end
    always #(CLKIN1_PERIOD * CLKOUT0_DIVIDE / CLKFBOUT_MULT / 2.0) CLKOUT0 = ~CLKOUT0;
endmodule

module arty_a7_spi_link;
    localparam STDIN = 32'h8000_0000;
    // Faster than a cable, to shorten the simulation.
    localparam HALF_TCK = 4.1;

    reg clk = 1'b0;
    wire [3:0] sw, led;
    always #5 clk = ~clk;

    arty_a7_spi_top dut (.clk(clk), .sw(sw), .led(led));
    pullup (sw[3]);  // MISO reads as ones while the adapter releases it.

    task automatic tick;
        #(HALF_TCK) dut.u_tap.u_bscan.tck = 1'b1;
        #(HALF_TCK) dut.u_tap.u_bscan.tck = 1'b0;
    endtask

    task automatic scan(input [48:0] frame, output reg [48:0] got);
        dut.u_tap.u_bscan.capture = 1'b1;
        tick;
        dut.u_tap.u_bscan.capture = 1'b0;
        dut.u_tap.u_bscan.shift = 1'b1;
        for (int i = 0; i < 49; i++) begin
            dut.u_tap.u_bscan.tdi = frame[i];
            got[i] = dut.u_tap.u_bscan.TDO;
            tick;
        end
        dut.u_tap.u_bscan.shift = 1'b0;
        dut.u_tap.u_bscan.update = 1'b1;
        tick;
        dut.u_tap.u_bscan.update = 1'b0;
        repeat (8) tick;
    endtask

    integer count;
    reg [48:0] frame, got;
    initial begin
        #1000;
        // The JTAG shift register has no initial value in simulation.
        scan(49'd0, got);
        while ($fscanf(STDIN, "%d", count) == 1 && count != 0) begin
            repeat (count) begin
                if ($fscanf(STDIN, "%h", frame) != 1) $fatal(1, "Missing scan data");
                scan(frame, got);
                $write("%h ", got);
            end
            $write("\n");
            $fflush();
        end
        $finish;
    end
endmodule
