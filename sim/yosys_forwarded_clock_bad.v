// SPDX-License-Identifier: Apache-2.0
// Deliberately bad RTL used by sim/run_yosys_clock_tree.py --self-test.
// A child module passes its clock back out, and the parent clocks another
// register from that output. Without -flatten, yosys adds a clock buffer at
// each level, so q_b is clocked later than q_a and the path between them can
// fail on hold. The child is kept, so the check must look inside it.

(* keep_hierarchy *)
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

// As above, but the only load of the passed-back clock is a DDR output register.
module yosys_forwarded_ddr_clock_bad (
    output wire q_b
);
    wire tck, tdi, q_a, fwd_clk;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q_a), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    yosys_forwarded_clock_child u_child (.clk(tck), .d(tdi), .q(q_a), .clk_out(fwd_clk));
    ODDR u_oddr (
        .C(fwd_clk), .CE(1'b1), .D1(q_a), .D2(1'b0), .R(1'b0), .S(1'b0), .Q(q_b)
    );
endmodule

// Every register is behind the same two buffers: no split, but TCK arrives late.
module yosys_series_buffers_bad (
    output reg q
);
    wire tck, tdi, tck_a, tck_b;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    BUFG u_buf_a (.I(tck), .O(tck_a));
    BUFG u_buf_b (.I(tck_a), .O(tck_b));
    always @(posedge tck_b) q <= tdi;
endmodule

// The second register runs on a gated clock instead of TCK. The gated clock is also
// an output: only input ports are clock sources.
module yosys_derived_clock_bad (
    input  wire en,
    output wire gated_tck,
    output reg  q_b
);
    wire tck, tdi;
    reg  q_a;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q_b), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    assign gated_tck = tck & en;
    always @(posedge tck) q_a <= tdi;
    always @(posedge gated_tck) q_b <= q_a;
endmodule

// The second register runs on TCK divided by a register.
module yosys_divided_clock_bad (
    output reg q_b
);
    wire tck, tdi;
    reg  q_a, half;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q_b), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    always @(posedge tck) begin
        q_a  <= tdi;
        half <= ~half;
    end
    always @(posedge half) q_b <= q_a;
endmodule

// The second register runs on a LUT RAM's read data, which is logic, although the
// RAM cell has a clock of its own.
module yosys_lutram_clock_bad (
    input  wire [4:0] addr,
    output reg        q_b
);
    wire tck, tdi, ram_out;
    reg  q_a;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q_b), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    RAM32X1D u_ram (
        .WCLK(tck), .WE(1'b1), .D(tdi), .SPO(), .DPO(ram_out),
        .A0(addr[0]), .A1(addr[1]), .A2(addr[2]), .A3(addr[3]), .A4(addr[4]),
        .DPRA0(addr[0]), .DPRA1(addr[1]), .DPRA2(addr[2]), .DPRA3(addr[3]), .DPRA4(addr[4])
    );
    always @(posedge tck) q_a <= tdi;
    always @(posedge ram_out) q_b <= q_a;
endmodule

// The second register runs on a mux of TCK and another clock.
module yosys_muxed_clock_bad (
    input  wire clk,
    input  wire sel,
    output reg  q_b
);
    wire tck, tdi, mux_clk;
    reg  q_a;

    BSCANE2 #(.JTAG_CHAIN(1)) u_bscan (
        .TCK(tck), .TDI(tdi), .TDO(q_b), .CAPTURE(), .SHIFT(), .UPDATE(),
        .SEL(), .DRCK(), .RUNTEST(), .RESET()
    );
    BUFGCTRL u_mux (
        .I0(tck), .I1(clk), .S0(~sel), .S1(sel), .CE0(1'b1), .CE1(1'b1),
        .IGNORE0(1'b0), .IGNORE1(1'b0), .O(mux_clk)
    );
    always @(posedge tck) q_a <= tdi;
    always @(posedge mux_clk) q_b <= q_a;
endmodule

// No TAP at all, only a sample clock.
module yosys_no_tap_bad (
    input  wire clk,
    input  wire d,
    output reg  q
);
    always @(posedge clk) q <= d;
endmodule
