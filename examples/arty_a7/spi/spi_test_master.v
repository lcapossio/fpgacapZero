// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// SPI mode 0 master for the hardware test of fcapz_spi_reg_iface.  The PC sets
// it up through registers on a JTAG chain, so the FPGA can be its own SPI host.
// SCK runs only during a transfer, as from a real host.
//
//   0x0000  ID      "SPIM"
//   0x0004  START   [6:0] SCK cycles (1..127), [8] keep CS high.  A write starts,
//                   unless busy.
//   0x0008  STATUS  [0] busy
//   0x000C  HALF    clk cycles per SCK half period, 2 or more
//   0x0010  TX_HI, 0x0014 TX_LO    first bit sent is TX_HI[31]; zeros follow bit 64
//   0x0018  RX_HI, 0x001C RX_LO    first bit received is RX_HI[31]; 64 bits kept
//   0x0020  OE_HI, 0x0024 OE_LO    the target's MISO enable at each of those bits
//   0x0028  PINS    the target's EIO outputs, read without going through SPI
//   0x002C  OE_LATE MISO enable [0] at a bit after the 64th, [1] before CS fell
//
// The registers are written on tck and used on clk.  Only START crosses as an
// event, and the transfer copies what it needs then: write the others before
// it, and read results once busy is low.

module spi_test_master (
    input  wire        tck,
    input  wire        reg_wr_en,
    input  wire [15:0] reg_addr,
    input  wire [31:0] reg_wdata,
    output reg  [31:0] reg_rdata,
    input  wire [31:0] pins,

    input  wire        clk,
    (* IOB = "TRUE" *) output reg         spi_sck,
    (* IOB = "TRUE" *) output reg         spi_cs_n,
    (* IOB = "TRUE" *) output reg         spi_mosi,
    input  wire        spi_miso,
    input  wire        spi_miso_oe
);
    // ---- registers, tck ----
    reg        start_tck = 1'b0;
    reg [6:0]  cycles = 7'd0;
    reg        keep_cs_high = 1'b0;
    reg [15:0] half = 16'd50;
    reg [63:0] tx = 64'd0;
    (* ASYNC_REG = "TRUE" *) reg [1:0] done_sync = 2'b00;
    reg        done_clk = 1'b0;
    reg [63:0] rx = 64'd0;
    reg [63:0] oe = 64'd0;
    reg [1:0]  oe_late = 2'b00;
    wire       busy = start_tck != done_sync[1];

    always @(posedge tck) begin
        done_sync <= {done_sync[0], done_clk};
        if (reg_wr_en) begin
            case (reg_addr)
                16'h0004: if (!busy) begin
                    cycles <= reg_wdata[6:0];
                    keep_cs_high <= reg_wdata[8];
                    start_tck <= ~start_tck;
                end
                16'h000C: half <= reg_wdata[15:0];
                16'h0010: tx[63:32] <= reg_wdata;
                16'h0014: tx[31:0] <= reg_wdata;
                default: ;
            endcase
        end
    end

    always @* begin
        case (reg_addr)
            16'h0000: reg_rdata = 32'h5350_494D;
            16'h0008: reg_rdata = {31'd0, busy};
            16'h000C: reg_rdata = {16'd0, half};
            16'h0018: reg_rdata = rx[63:32];
            16'h001C: reg_rdata = rx[31:0];
            16'h0020: reg_rdata = oe[63:32];
            16'h0024: reg_rdata = oe[31:0];
            16'h0028: reg_rdata = pins;
            16'h002C: reg_rdata = {30'd0, oe_late};
            default:  reg_rdata = 32'd0;
        endcase
    end

    // ---- transfer, clk ----
    localparam IDLE = 3'd0, LOW = 3'd1, HIGH = 3'd2, GAP = 3'd3, GAP_HIGH = 3'd4;

    (* ASYNC_REG = "TRUE" *) reg [2:0] start_sync = 3'b000;
    reg [2:0]  state = IDLE;
    reg [15:0] wait_cnt = 16'd0;
    reg [6:0]  index = 7'd0;
    reg [6:0]  last = 7'd0;
    reg [15:0] half_last = 16'd1;
    reg [63:0] shift = 64'd0;
    // MISO goes straight into a register at its pad, as SCK, CS and MOSI come
    // straight from one, and is filed one clk later.
    (* IOB = "TRUE" *) reg miso_q = 1'b0;
    reg        oe_q = 1'b0;
    reg        take = 1'b0;
    reg        kept = 1'b0;
    reg [5:0]  slot = 6'd0;
    // The timing constraints rely on this minimum.
    wire [15:0] half_next = (half < 16'd2) ? 16'd1 : half - 16'd1;

    initial begin
        spi_sck = 1'b0;
        spi_cs_n = 1'b1;
        spi_mosi = 1'b0;
    end

    always @(posedge clk) begin
        start_sync <= {start_sync[1:0], start_tck};
        wait_cnt <= wait_cnt - 1'b1;
        miso_q <= spi_miso;
        oe_q <= spi_miso_oe;
        take <= 1'b0;
        if (take && kept) begin
            rx[slot] <= miso_q;
            oe[slot] <= oe_q;
        end else if (take && oe_q) begin
            oe_late[0] <= 1'b1;
        end
        case (state)
            IDLE: if (start_sync[2] != done_clk) begin
                spi_cs_n <= keep_cs_high;
                spi_mosi <= tx[63];
                shift <= {tx[62:0], 1'b0};
                index <= 7'd0;
                rx <= 64'd0;
                oe <= 64'd0;
                oe_late <= {oe_q, 1'b0};
                last <= cycles;
                half_last <= half_next;
                wait_cnt <= half_next;
                state <= LOW;
            end
            // MISO and its enable are taken on the clk edge that raises SCK.
            LOW: if (wait_cnt == 0) begin
                spi_sck <= 1'b1;
                take <= 1'b1;
                kept <= !index[6];
                slot <= 6'd63 - index[5:0];
                index <= index + 1'b1;
                wait_cnt <= half_last;
                state <= HIGH;
            end
            HIGH: if (wait_cnt == 0) begin
                spi_sck <= 1'b0;
                wait_cnt <= half_last;
                if (index == last) begin
                    state <= GAP;
                end else begin
                    spi_mosi <= shift[63];
                    shift <= {shift[62:0], 1'b0};
                    state <= LOW;
                end
            end
            // Hold CS low for half a period, then high for half a period.
            GAP: if (wait_cnt == 0) begin
                wait_cnt <= half_last;
                spi_cs_n <= 1'b1;
                state <= GAP_HIGH;
            end
            GAP_HIGH: if (wait_cnt == 0) begin
                done_clk <= start_sync[2];
                state <= IDLE;
            end
            default: state <= IDLE;
        endcase
    end
endmodule
