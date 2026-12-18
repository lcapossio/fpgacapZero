// SPDX-License-Identifier: Apache-2.0
// Deliberately bad RTL used by sim/run_yosys_clock_tree.py --self-test.
// A child module passes its clock back out, and the parent clocks another
// register from that output. Without -flatten, yosys adds a clock buffer at
// each level, so q_b is clocked later than q_a and the path between them can
// fail on hold.

module yosys_forwarded_clock_child (
    input  wire clk,
    input  wire d,
    output reg  q,
    output wire clk_out
);
    assign clk_out = clk;
    always @(posedge clk) q <= d;
endmodule

module yosys_forwarded_clock_bad (
    output reg q_b
);
    wire tck, tdi, q_a, fwd_clk;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q_b), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    yosys_forwarded_clock_child u_child (.clk(tck), .d(tdi), .q(q_a), .clk_out(fwd_clk));
    always @(posedge fwd_clk) q_b <= q_a;
endmodule
