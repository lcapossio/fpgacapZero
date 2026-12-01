// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

// Simulate the board's oscillator at the divider used by icey_top.
module SB_HFOSC #(
    parameter CLKHF_DIV = "0b00"
) (
    input wire CLKHFPU, CLKHFEN,
    output reg CLKHF = 1'b0
);
    initial if (CLKHF_DIV != "0b10") $fatal(1, "Expected a 12 MHz oscillator");
    always #41.667 if (CLKHFPU && CLKHFEN) CLKHF = ~CLKHF;
endmodule

module icey_uart_link #(
    parameter BAUD_RATE = 115_200
);
    localparam BIT_NS = 1_000_000_000 / BAUD_RATE;
    localparam STDIN = 32'h80000000;

    reg host_tx = 1'b1;
    reg button_n = 1'b1;
    wire board_tx, led;
    icey_top #(.BAUD_RATE(BAUD_RATE)) dut (
        .uart_rx(host_tx), .uart_tx(board_tx), .button_n(button_n), .led(led)
    );

    reg [7:0] response [0:255];
    integer response_size = 0;
    initial forever begin
        @(negedge board_tx);
        #(BIT_NS / 2);
        if (board_tx !== 1'b0) $fatal(1, "Invalid start bit");
        for (int i = 0; i < 8; i++) begin
            #(BIT_NS);
            response[response_size][i] = board_tx;
        end
        #(BIT_NS);
        if (board_tx !== 1'b1) $fatal(1, "Invalid stop bit");
        response_size++;
        if (response_size == 256) $fatal(1, "UART response too large");
    end

    integer command, length, value, previous_size;
    initial begin
        #1000;
        // Positive lengths send UART bytes. A negative command sets SW2 and
        // returns the LED pin. Zero ends the simulation.
        while ($fscanf(STDIN, "%d", command) == 1 && command != 0) begin
            if (command < 0) begin
                button_n = (command == -1);
                #(4 * BIT_NS);
                $display("%b", led);
            end else begin
                response_size = 0;
                length = command;
                repeat (length) begin
                    if ($fscanf(STDIN, "%h", value) != 1) $fatal(1, "Missing UART byte");
                    host_tx = 1'b0;
                    #(BIT_NS);
                    for (int i = 0; i < 8; i++) begin
                        host_tx = value[i];
                        #(BIT_NS);
                    end
                    host_tx = 1'b1;
                    #(BIT_NS);
                end
                // A reply can start near the end of the final incoming stop
                // bit. Wait until two byte times pass without another byte.
                do begin
                    previous_size = response_size;
                    #(20 * BIT_NS);
                end while (response_size != previous_size);
                for (int i = 0; i < response_size; i++) $write("%02x", response[i]);
                $write("\n");
            end
            $fflush();
        end
        $finish;
    end
endmodule
