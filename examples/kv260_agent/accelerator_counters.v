// SPDX-License-Identifier: Apache-2.0
// Full-session counters on the accelerator-facing AXI interfaces.
// Snapshot readout is a periodic, tagged sequence through one FCAPZ probe
// bank. Counts freeze after the session and clear before the next one.
module accelerator_counters (
    input wire clk, rst,
    input wire session_active_e,
    input wire [31:0] hp1_read, hp3_read, hp1_write, hp3_write,
    output reg [63:0] counter_sample
);
    localparam METRICS = 9;
    localparam COUNTERS = 1 + 2*METRICS;
    localparam SLOTS = 2*COUNTERS;

    (* ASYNC_REG = "TRUE" *) reg active_sync1, active_sync2;
    reg active_d;
    always @(posedge clk) begin
        if (rst) begin
            active_sync1 <= 0;
            active_sync2 <= 0;
            active_d <= 0;
        end else begin
            active_sync1 <= session_active_e;
            active_sync2 <= active_sync1;
            active_d <= active_sync2;
        end
    end
    wire begin_session = active_sync2 && !active_d;
    wire counting = active_sync2 && active_d;
    wire end_session = !active_sync2 && active_d;

    // Event definitions mirror the physical FCAPZ AXI probe fields.
    function [METRICS-1:0] events;
        input [31:0] rd;
        input [31:0] wr;
        begin
            events[0] = rd[0] && rd[1];            // AR accepted
            events[1] = rd[0] && !rd[1];           // AR blocked
            events[2] = rd[2] && rd[3];            // R beat accepted
            events[3] = rd[5] && rd[3] && !rd[2];  // response wait, read outstanding
            events[4] = rd[2] && !rd[3];           // R backpressure
            events[5] = wr[0] && wr[1];            // AW accepted
            events[6] = wr[0] && !wr[1];           // AW blocked
            events[7] = wr[2] && wr[3];            // W beat accepted
            events[8] = wr[2] && !wr[3];           // W backpressure
        end
    endfunction
    wire [COUNTERS-1:0] increments = {
        events(hp3_read, hp3_write), events(hp1_read, hp1_write), 1'b1
    };
    wire [32*COUNTERS-1:0] values;
    genvar i;
    generate for (i = 0; i < COUNTERS; i=i+1) begin : g_count
        // CE-controlled accumulator, mapped to the spare DSP48s by Vivado.
        (* use_dsp = "yes" *) reg [31:0] count;
        always @(posedge clk) begin
            if (rst || begin_session) count <= 0;
            else if (counting && increments[i]) count <= count + 32'd1;
        end
        assign values[32*i +: 32] = count;
    end endgenerate

    function response_error;
        input [31:0] rd;
        input [31:0] wr;
        begin
            response_error = (rd[2] && rd[3] && |rd[7:6]) ||
                             (wr[5] && wr[6] && |wr[8:7]);
        end
    endfunction
    reg [7:0] epoch;
    reg completed, overflow, error0, error1;
    reg [5:0] slot;
    // Each 32-bit counter appears as two consecutive tagged 16-bit halves.
    // All 38 slots occur in a single 64-sample acquisition, regardless of phase.
    wire [15:0] halfword = values[16*slot +: 16];
    always @(posedge clk) begin
        if (rst) begin
            epoch <= 0;
            completed <= 0;
            overflow <= 0;
            error0 <= 0;
            error1 <= 0;
            slot <= 0;
            counter_sample <= 0;
        end else begin
            if (begin_session) begin
                epoch <= epoch + 1'b1;
                completed <= 0;
                overflow <= 0;
                error0 <= 0;
                error1 <= 0;
            end else if (counting) begin
                if (&values[31:0]) overflow <= 1;
                if (response_error(hp1_read, hp1_write)) error0 <= 1;
                if (response_error(hp3_read, hp3_write)) error1 <= 1;
            end else if (end_session) begin
                completed <= 1;
            end
            slot <= slot == SLOTS-1 ? 0 : slot + 1'b1;
            counter_sample <= {{12'hc37, epoch, completed, active_sync2, overflow,
                                error0, error1, 1'b0, slot}, 16'b0, halfword};
        end
    end
endmodule
