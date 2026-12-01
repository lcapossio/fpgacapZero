// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module soan_papdi_uart_link #(
    parameter BAUD_RATE = 115_200
);
    localparam BIT_NS = 1_000_000_000 / BAUD_RATE;
    localparam STDIN = 32'h80000000;

    reg clk = 1'b0;
    always #41.667 clk = ~clk;

    reg host_tx = 1'b1;
    reg a0 = 1'b0;
    wire board_tx, d0;
    soan_papdi_top #(.BAUD_RATE(BAUD_RATE)) dut (
        .clk(clk), .uart_rx(host_tx), .uart_tx(board_tx), .a0(a0), .d0(d0)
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

    integer command, value, previous_size;
    initial begin
        #1000;
        // Positive lengths send UART bytes. -1/-2 set A0 low/high and
        // return D0's pin level. Zero ends the simulation.
        while ($fscanf(STDIN, "%d", command) == 1 && command != 0) begin
            if (command < 0) begin
                a0 = (command == -2);
                repeat (4) @(negedge clk);
                $display("%b", d0);
            end else begin
                response_size = 0;
                repeat (command) begin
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
                // Wait two byte times after the most recent reply byte.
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
