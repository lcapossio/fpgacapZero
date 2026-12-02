// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

// Mode 0, MSB first. Byte 0 selects read/write and bytes 1-2 are the
// address. Reads use one dummy byte for register-window latency and reply
// in bytes 4-7. Writes carry the word in bytes 3-6 and commit on the first
// clock of byte 7. CS high ends the transaction and releases MISO.
module fcapz_spi_reg_iface #(
    parameter [7:0] CMD_READ = 8'h00,
    parameter [7:0] CMD_WRITE = 8'h80
) (
    input  wire        spi_sck,
    input  wire        spi_cs_n,
    input  wire        spi_mosi,
    output reg         spi_miso = 1'b0,
    output reg         spi_miso_oe = 1'b0,
    output wire        reg_clk,
    output wire        reg_wr_en,
    output wire        reg_rd_en,
    output reg  [15:0] reg_addr = 16'b0,
    output reg  [31:0] reg_wdata = 32'b0,
    input  wire [31:0] reg_rdata
);
    reg [2:0] bit_index = 3'b0;
    reg [3:0] byte_index = 4'b0;
    reg [6:0] rx_shift = 7'b0;
    reg [31:0] tx_shift = 32'b0;
    reg read_cmd = 1'b0;
    reg write_cmd = 1'b0;
    wire [7:0] rx_byte = {rx_shift, spi_mosi};
    wire replying = read_cmd && byte_index >= 4 && byte_index < 8;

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
