// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// SPI mode 0, MSB first. Each CS assertion carries one register access.
// Byte 0 is the opcode and bytes 1-2 carry the 16-bit address, high byte first.
// Read requests sample reg_rd_en on the first rising edge of byte 3. The
// target must provide reg_rdata by the last rising edge of that dummy byte,
// seven SCK cycles later. Bytes 4-7 shift out the word, high byte first.
// Writes receive the word in bytes 3-6 and sample reg_wr_en on the first
// rising edge of byte 7. Deselecting sooner discards a partial write. A
// deselect after a read or write strobe cannot undo that access. Extra clocks
// after byte 7 and frames with unknown opcodes generate no further accesses.
//
// The target runs on reg_clk (SCK), which can stop between clock edges and
// may run with CS high. Keep CS high at startup and between frames to reset
// the parser and release MISO asynchronously. Supply a separate target reset.
// Meet the reset minimum pulse width and recovery timing, and hold CS low
// past the final sampled SCK edge for the required hold time.
// During a reply MISO changes on falling edges, leaving the SCK low pulse
// before the master's rising-edge sample.
// The top level controls the MISO pad using spi_miso_oe.
module fcapz_spi_reg_iface #(
    parameter [7:0] CMD_READ = 8'h00,
    parameter [7:0] CMD_WRITE = 8'h80
) (
    input  wire        spi_sck,
    input  wire        spi_cs_n,
    input  wire        spi_mosi,
    output reg         spi_miso,
    output reg         spi_miso_oe,
    // Same net as spi_sck. Clock the target from spi_sck itself: using this
    // output can put a second clock buffer in series (issue 108).
    output wire        reg_clk,
    output wire        reg_wr_en,
    output wire        reg_rd_en,
    output reg  [15:0] reg_addr,
    output reg  [31:0] reg_wdata,
    input  wire [31:0] reg_rdata
);
    generate
        if (CMD_READ == CMD_WRITE) begin : g_invalid_opcodes
            CMD_READ_and_CMD_WRITE_must_differ _opcode_check_failed ();
        end
    endgenerate

    reg [2:0] bit_index;
    reg [3:0] byte_index;
    reg [6:0] rx_shift;
    reg [31:0] tx_shift;
    reg read_cmd;
    reg write_cmd;
    wire [7:0] rx_byte = {rx_shift, spi_mosi};
    wire replying = read_cmd && byte_index >= 4 && byte_index < 8;

    initial begin
        bit_index = 0;
        byte_index = 0;
        rx_shift = 0;
        tx_shift = 0;
        read_cmd = 0;
        write_cmd = 0;
        reg_addr = 0;
        reg_wdata = 0;
        spi_miso = 0;
        spi_miso_oe = 0;
    end

    assign reg_clk = spi_sck;
    assign reg_rd_en = !spi_cs_n && read_cmd && byte_index == 3 && bit_index == 0;
    assign reg_wr_en = !spi_cs_n && write_cmd && byte_index == 7 && bit_index == 0;

    always @(posedge spi_sck or posedge spi_cs_n) begin
        if (spi_cs_n) begin
            bit_index <= 0;
            byte_index <= 0;
            rx_shift <= 0;
            tx_shift <= 0;
            read_cmd <= 0;
            write_cmd <= 0;
            reg_addr <= 0;
            reg_wdata <= 0;
        end else if (byte_index < 8) begin
            rx_shift <= rx_byte[6:0];
            bit_index <= bit_index + 1'b1;
            if (replying)
                tx_shift <= {tx_shift[30:0], 1'b0};

            if (bit_index == 7) begin
                byte_index <= byte_index + 1'b1;
                case (byte_index)
                    0: begin
                        read_cmd <= rx_byte == CMD_READ;
                        write_cmd <= rx_byte == CMD_WRITE;
                    end
                    1: reg_addr[15:8] <= rx_byte;
                    2: reg_addr[7:0] <= rx_byte;
                    3: begin
                        if (read_cmd)
                            tx_shift <= reg_rdata;
                        if (write_cmd)
                            reg_wdata[31:24] <= rx_byte;
                    end
                    4: if (write_cmd) reg_wdata[23:16] <= rx_byte;
                    5: if (write_cmd) reg_wdata[15:8] <= rx_byte;
                    6: if (write_cmd) reg_wdata[7:0] <= rx_byte;
                    default: ;
                endcase
            end
        end
    end

    always @(negedge spi_sck or posedge spi_cs_n) begin
        if (spi_cs_n) begin
            spi_miso <= 0;
            spi_miso_oe <= 0;
        end else begin
            spi_miso <= tx_shift[31];
            spi_miso_oe <= replying;
        end
    end
endmodule
