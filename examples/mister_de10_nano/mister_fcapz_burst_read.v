// SPDX-License-Identifier: Apache-2.0

`timescale 1ns/1ps

// Stream captured NES samples over Intel Virtual JTAG. The host primes the
// reader after writing BURST_PTR, then reads sixteen 16-bit words per scan.
module mister_fcapz_burst_read #(
    parameter SAMPLE_W = 16,
    parameter TIMESTAMP_W = 0,
    parameter DEPTH = 1024,
    parameter BURST_W = 256,
    parameter SEG_DEPTH = DEPTH
) (
    input  wire        arst,
    input  wire        tck,
    input  wire        tdi,
    output wire        tdo,
    output wire        tdo_next,
    input  wire        capture,
    input  wire        shift_en,
    input  wire        update,
    input  wire        sel,

    output wire [9:0]  mem_addr,
    output wire        mem_active,
    input  wire [15:0] sample_data,
    input  wire        timestamp_data,
    input  wire        burst_start,
    input  wire        burst_timestamp,
    input  wire [9:0]  burst_ptr_in
);

    generate
        if (SAMPLE_W != 16 || TIMESTAMP_W != 0 || DEPTH != 1024 ||
            BURST_W != 256 || SEG_DEPTH != DEPTH) begin : g_unsupported_configuration
            mister_fcapz_burst_read_requires_16x1024_samples invalid();
        end
    endgenerate

    reg        burst_start_seen;
    reg        streaming;
    reg  [7:0] bit_index;
    reg  [9:0] scan_addr;
    reg  [9:0] prefetch_addr;
    reg        first_prefetch;
    reg        read_head_delayed;
    reg        read_word_delayed;
    reg [15:0] scan_head;
    reg [15:0] prefetched_word;
    reg [15:0] shift_word;

    wire capture_scan = sel && capture;
    wire prime = burst_start ^ burst_start_seen;
    wire shift_bit = sel && shift_en && streaming;
    wire word_boundary = bit_index[3:0] == 4'd15;
    wire last_bit = bit_index == 8'd255;
    // Read the following scan's head on CAPTURE and its successor only when
    // that scan begins. While shifting, request the next word at each boundary.
    wire read_word = !capture_scan && (first_prefetch ||
                     (shift_bit && word_boundary && bit_index[7:4] < 4'd14));
    wire [9:0] following_scan = scan_addr + 10'd16;

    assign mem_active = capture_scan || read_word;
    assign mem_addr = capture_scan ? (prime ? burst_ptr_in : following_scan) : prefetch_addr;

    assign tdo = shift_word[0];
    assign tdo_next = arst ? 1'b0 :
                      capture_scan ? (prime ? 1'b0 : scan_head[0]) :
                      shift_bit ? (last_bit ? 1'b0 :
                                   word_boundary ? prefetched_word[0] : shift_word[1]) : tdo;

    always @(posedge tck or posedge arst) begin
        if (arst) begin
            burst_start_seen  <= 1'b0;
            streaming         <= 1'b0;
            bit_index         <= 8'd0;
            scan_addr         <= 10'd0;
            prefetch_addr     <= 10'd0;
            first_prefetch    <= 1'b0;
            read_head_delayed <= 1'b0;
            read_word_delayed <= 1'b0;
            scan_head         <= 16'd0;
            prefetched_word   <= 16'd0;
            shift_word        <= 16'd0;
        end else begin
            // The shared sample RAM registers its output on the request edge.
            read_head_delayed <= capture_scan;
            read_word_delayed <= read_word;
            if (read_head_delayed)
                scan_head <= sample_data;
            if (read_word_delayed)
                prefetched_word <= sample_data;

            first_prefetch <= capture_scan && !prime;
            if (capture_scan) begin
                burst_start_seen <= burst_start;
                bit_index <= 8'd0;
                streaming <= !prime;
                if (prime) begin
                    scan_addr <= burst_ptr_in;
                    shift_word <= 16'd0;
                end else begin
                    scan_addr <= following_scan;
                    prefetch_addr <= scan_addr + 10'd1;
                    shift_word <= scan_head;
                end
            end else begin
                if (read_word)
                    prefetch_addr <= prefetch_addr + 10'd1;
                if (shift_bit) begin
                    bit_index <= bit_index + 1'b1;
                    if (last_bit) begin
                        shift_word <= 16'd0;
                        streaming <= 1'b0;
                    end else if (word_boundary) begin
                        shift_word <= prefetched_word;
                    end else begin
                        shift_word <= {1'b0, shift_word[15:1]};
                    end
                end
            end
        end
    end

endmodule
