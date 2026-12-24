// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Copy the completed Arty ELA capture into a local RAM with one AXI burst.
// The system bus reads the RAM through the existing DATA window addresses.
// The read master is wired directly to the ELA's sample port.
module arty_a7_ela_dma (
    input  wire        clk,
    input  wire        rst,
    input  wire        capture_done,
    input  wire        capture_clear,  // ARM or RESET on the ELA control port
    input  wire        pause,
    output wire        stalled,
    output reg         done,

    // Dedicated ELA sample master. Address and length are fixed at the top.
    output wire        m_arvalid,
    input  wire        m_arready,
    input  wire [7:0]  m_rdata,
    input  wire [1:0]  m_rresp,
    input  wire        m_rlast,
    input  wire        m_rvalid,
    output wire        m_rready,

    // DATA window on the system bus. The upstream guard checks size and type,
    // and raises s_arvalid on the clock after it accepted the read.
    input  wire [4:0]  data_offset,  // clamped to 16 words
    input  wire [15:0] s_araddr,
    input  wire [7:0]  s_arlen,
    input  wire        s_arvalid,
    output wire        s_arready,
    output reg  [31:0] s_rdata,
    output reg  [1:0]  s_rresp,
    output reg         s_rlast,
    output reg         s_rvalid,
    input  wire        s_rready
);
    localparam [1:0] DMA_IDLE = 2'd0, DMA_ADDR = 2'd1, DMA_COPY = 2'd2;
    localparam [1:0] AXI_OKAY = 2'b00, AXI_SLVERR = 2'b10;

    reg [1:0] state;
    reg [3:0] write_index;
    reg       started, stale, transfer_error, failed;
    wire      invalidated = capture_clear || !capture_done;
    wire      beat_error = (m_rresp != AXI_OKAY) || (m_rlast != (write_index == 4'd15));
    wire      store_beat = m_rvalid && m_rready && !invalidated && !stale;

    reg [7:0] ram [0:15];
    always @(posedge clk) begin
        if (store_beat)
            ram[write_index] <= m_rdata;
    end

    assign m_arvalid = !rst && state == DMA_ADDR;
    // A superseded burst must drain even if the test pause is asserted.
    assign m_rready = !rst && state == DMA_COPY && (!pause || stale || invalidated);
    assign stalled = state == DMA_COPY && m_rvalid && !m_rready;

    always @(posedge clk) begin
        if (rst) begin
            state <= DMA_IDLE;
            write_index <= 4'd0;
            started <= 1'b0;
            stale <= 1'b0;
            transfer_error <= 1'b0;
            done <= 1'b0;
            failed <= 1'b0;
        end else begin
            if (!capture_done)
                started <= 1'b0;
            if (capture_clear && capture_done)
                started <= 1'b1;
            if (invalidated) begin
                done <= 1'b0;
                failed <= 1'b0;
                stale <= 1'b1;
            end

            case (state)
                DMA_IDLE: if (capture_done && !started && !capture_clear) begin
                    started <= 1'b1;
                    stale <= 1'b0;
                    transfer_error <= 1'b0;
                    write_index <= 4'd0;
                    state <= DMA_ADDR;
                end
                DMA_ADDR: if (m_arvalid && m_arready)
                    state <= DMA_COPY;
                DMA_COPY: if (m_rvalid && m_rready) begin
                    transfer_error <= transfer_error || beat_error;
                    write_index <= write_index + 4'd1;
                    if (m_rlast) begin
                        state <= DMA_IDLE;
                        if (!stale && !invalidated) begin
                            done <= !(transfer_error || beat_error);
                            failed <= transfer_error || beat_error;
                        end
                    end
                end
                default: state <= DMA_IDLE;
            endcase
        end
    end

    reg        read_active, read_error, read_empty;
    reg [14:0] read_index;
    reg [7:0]  beats_left;
    wire [12:0] last_page_byte = {1'b0, s_araddr[11:0]} + {3'b0, s_arlen, 2'b00};
    wire valid_read = (s_araddr >= 16'h0100) && (s_araddr[1:0] == 2'b00) &&
                      !last_page_byte[12];
    wire capture_lost = !read_empty && invalidated;
    wire response_error = read_error || capture_lost || (!read_empty && failed);

    assign s_arready = !rst && !read_active;

    // Whether the capture was invalid on the clock the guard accepted the read,
    // which decides what the read is of. One accepted for a capture that has
    // gone since must fail: zeros would pass for its samples.
    reg invalidated_q;
    always @(posedge clk) invalidated_q <= rst || invalidated;

    // A read sent after the ELA IRQ can wait for the DMA. Reads before a
    // completed capture return zero throughout the burst. If the capture
    // changes mid-burst, preserve any presented beat and fail the rest.
    always @(posedge clk) begin
        if (rst) begin
            read_active <= 1'b0;
            read_error <= 1'b0;
            read_empty <= 1'b0;
            read_index <= 15'd0;
            beats_left <= 8'd0;
            s_rdata <= 32'd0;
            s_rresp <= AXI_OKAY;
            s_rlast <= 1'b0;
            s_rvalid <= 1'b0;
        end else begin
            if (s_arvalid && s_arready) begin
                read_active <= 1'b1;
                read_error <= !valid_read || (!invalidated_q && invalidated);
                read_empty <= invalidated_q;
                read_index <= {1'b0, s_araddr[15:2]} - 15'd64 + {10'd0, data_offset};
                beats_left <= s_arlen;
            end else if (read_active && capture_lost) begin
                read_error <= 1'b1;
            end

            if (s_rvalid) begin
                if (s_rready) begin
                    s_rvalid <= 1'b0;
                    if (s_rlast)
                        read_active <= 1'b0;
                    else begin
                        read_index <= read_index + 15'd1;
                        beats_left <= beats_left - 8'd1;
                    end
                end
            end else if (read_active && (response_error || read_empty || done)) begin
                s_rdata <= (!response_error && !read_empty && read_index < 15'd16)
                           ? {24'd0, ram[read_index[3:0]]} : 32'd0;
                s_rresp <= response_error ? AXI_SLVERR : AXI_OKAY;
                s_rlast <= (beats_left == 8'd0);
                s_rvalid <= 1'b1;
            end
        end
    end
endmodule
