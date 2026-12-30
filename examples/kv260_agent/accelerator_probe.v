// SPDX-License-Identifier: Apache-2.0
// Passive taps at the accelerator-facing AXI4 boundary.
module accelerator_probe (
    input wire clk, rst,
    input wire arvalid, arready, rvalid, rready, rlast,
    input wire [39:0] araddr,
    input wire [7:0] arlen,
    input wire [5:0] arid, rid,
    input wire [1:0] rresp,
    input wire awvalid, awready, wvalid, wready, wlast, bvalid, bready,
    input wire [39:0] awaddr,
    input wire [7:0] awlen,
    input wire [5:0] awid, bid,
    input wire [1:0] bresp,
    output wire [63:0] read_sample, write_sample
);
    reg [7:0] read_pending, write_pending;
    always @(posedge clk) begin
        if (rst) begin
            read_pending <= 0;
            write_pending <= 0;
        end else begin
            case ({arvalid && arready, rvalid && rready && rlast})
                2'b10: read_pending <= read_pending + 1'b1;
                2'b01: read_pending <= read_pending - 1'b1;
                default: ;
            endcase
            case ({awvalid && awready, bvalid && bready})
                2'b10: write_pending <= write_pending + 1'b1;
                2'b01: write_pending <= write_pending - 1'b1;
                default: ;
            endcase
        end
    end
    assign read_sample = {araddr[35:4], araddr[39:36], rid, arid, arlen,
                          rresp, (|read_pending), rlast, rready, rvalid, arready, arvalid};
    assign write_sample = {awaddr[35:4], awaddr[39:36], (|write_pending), bid, awid,
                           awlen[5:0], bresp, bready, bvalid, wlast, wready, wvalid, awready, awvalid};
endmodule
