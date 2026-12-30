// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module stream_fixture (
    input  wire        clk,
    input  wire        rst,
    input  wire [7:0]  control,
    output wire [31:0] probe,
    output wire [31:0] state_probe,
    output wire [31:0] status
);
    reg        tvalid;
    reg [15:0] sequence_no;
    reg [15:0] transfers;
    reg [3:0]  phase;

    wire paused = control[0];
    wire stopped = control[1];
    wire periodic_stall = control[2] && (phase[2:0] < 3'd3);
    wire tready = !paused && !periodic_stall;
    wire transfer = tvalid && tready;

    always @(posedge clk) begin
        if (rst) begin
            tvalid <= 1'b0;
            sequence_no <= 16'd0;
            transfers <= 16'd0;
            phase <= 4'd0;
        end else begin
            phase <= phase + 1'b1;
            if (transfer) begin
                sequence_no <= sequence_no + 1'b1;
                transfers <= transfers + 1'b1;
            end
            // An in-flight beat remains valid until accepted, even if the
            // operator disables the source while the consumer is paused.
            if (!tvalid || transfer)
                tvalid <= !stopped && (phase[3:1] >= control[5:3]);
        end
    end

    assign probe = {14'd0, sequence_no, tready, tvalid};
    // Probe bank 1 exposes the gating and phase of the actual endpoints.
    assign state_probe = {2'b0, transfers, control[5:0], phase,
                          periodic_stall, transfer, tready, tvalid};
    assign status = {transfers, 14'd0, stopped, paused};
endmodule
