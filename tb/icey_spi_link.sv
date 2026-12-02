// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module SB_HFOSC #(
    parameter CLKHF_DIV = "0b00"
) (
    input wire CLKHFPU, CLKHFEN,
    output reg CLKHF = 1'b0
);
    initial if (CLKHF_DIV != "0b10") $fatal(1, "Expected a 12 MHz oscillator");
    always #41.667 if (CLKHFPU && CLKHFEN) CLKHF = ~CLKHF;
endmodule

module icey_spi_link;
    localparam HALF_PERIOD_NS = 500;
    localparam STDIN = 32'h80000000;
    localparam [23:0] FLASH_ID = 24'hEF4018;

    reg spi_sck = 1'b0, spi_cs_n = 1'b1, spi_mosi = 1'b0;
    tri1 spi_miso;
    reg button_n = 1'b1;
    reg press_during_capture = 1'b0;
    wire led;
    icey_top dut (
        .spi_sck(spi_sck), .spi_cs_n(spi_cs_n), .spi_mosi(spi_mosi),
        .spi_miso(spi_miso), .button_n(button_n), .led(led)
    );

    // Model the flash commands used on the shared bus. The flash drives
    // MISO only for JEDEC ID while it is awake.
    reg flash_awake = 1'b1;
    reg [7:0] flash_opcode = 8'b0;
    integer flash_bits = 0;
    reg flash_drives = 1'b0, flash_miso = 1'b0;
    assign spi_miso = flash_drives ? flash_miso : 1'bz;

    always @(posedge spi_sck or posedge spi_cs_n) begin
        if (spi_cs_n) begin
            if (flash_bits == 8 && flash_opcode == 8'hAB) flash_awake <= 1'b1;
            if (flash_bits == 8 && flash_opcode == 8'hB9) flash_awake <= 1'b0;
            flash_bits <= 0;
            flash_opcode <= 0;
        end else begin
            if (flash_drives && dut.miso_enable) $fatal(1, "Shared MISO contention");
            if (dut.miso_enable && (flash_opcode != 8'hF1 || flash_awake))
                $fatal(1, "FPGA drove MISO outside an isolated debug reply");
            if (flash_bits < 8) flash_opcode <= {flash_opcode[6:0], spi_mosi};
            flash_bits <= flash_bits + 1;
        end
    end

    always @(negedge spi_sck or posedge spi_cs_n) begin
        if (!spi_cs_n && flash_awake && flash_opcode == 8'h9F &&
            flash_bits >= 8 && flash_bits < 32) begin
            flash_drives <= 1'b1;
            flash_miso <= FLASH_ID[31-flash_bits];
        end else begin
            flash_drives <= 1'b0;
        end
    end

    // Place the next SW2-assisted trigger across the end of the ELA RAM.
    always @(negedge dut.clk) begin
        if (press_during_capture && dut.u_ela.armed_out && dut.u_ela.wr_ptr == 7'd92) begin
            button_n = 1'b0;
            press_during_capture = 1'b0;
        end
    end

    integer command, value;
    reg [7:0] response;
    initial begin
        #1000;
        // Positive counts exchange that many SPI bytes under a single CS.
        // Negative commands control SW2 and return LED1, zero exits.
        while ($fscanf(STDIN, "%d", command) == 1 && command != 0) begin
            if (command < 0) begin
                if (command == -3)
                    press_during_capture = 1'b1;
                else
                    button_n = (command == -1);
                #(2 * HALF_PERIOD_NS);
                $display("%b", led);
            end else begin
                spi_cs_n = 1'b0;
                repeat (command) begin
                    if ($fscanf(STDIN, "%h", value) != 1) $fatal(1, "Missing SPI byte");
                    for (int i = 7; i >= 0; i--) begin
                        spi_mosi = value[i];
                        #(HALF_PERIOD_NS);
                        response[i] = spi_miso;
                        spi_sck = 1'b1;
                        #(HALF_PERIOD_NS);
                        spi_sck = 1'b0;
                    end
                    $write("%02x", response);
                end
                #(HALF_PERIOD_NS);
                spi_cs_n = 1'b1;
                #(HALF_PERIOD_NS);
                if (spi_miso !== 1'b1 || dut.miso_enable)
                    $fatal(1, "MISO was not released on CS high");
                $write("\n");
            end
            $fflush();
        end
        $finish;
    end
endmodule
