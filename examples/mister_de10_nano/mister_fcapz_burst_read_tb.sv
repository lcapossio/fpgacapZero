// SPDX-License-Identifier: Apache-2.0

`timescale 1ns/1ps

module mister_fcapz_burst_read_tb;
    reg tck = 0;
    always #5 tck = ~tck;

    reg arst = 1;
    reg capture = 0;
    reg shift_en = 0;
    reg burst_start = 0;
    reg [9:0] burst_ptr = 0;
    reg [9:0] control_addr = 0;
    wire tdo, tdo_next, reference_tdo;
    wire [9:0] mem_addr, reference_addr;
    wire mem_active, reference_active;
    reg [15:0] sample_data, reference_data;

    function automatic [15:0] sample(input [9:0] addr);
        sample = (16'h4e47 * {6'd0, addr}) ^ 16'h95ac;
    endfunction

    // Model the shared address mux and one-cycle RAM read in the Intel ELA.
    always @(posedge tck) begin
        sample_data <= sample(mem_active ? mem_addr : control_addr);
        reference_data <= sample(reference_active ? reference_addr : control_addr);
    end

    mister_fcapz_burst_read dut (
        .arst(arst), .tck(tck), .tdi(1'b0), .tdo(tdo), .tdo_next(tdo_next),
        .capture(capture), .shift_en(shift_en), .update(1'b0), .sel(1'b1),
        .mem_addr(mem_addr), .mem_active(mem_active), .sample_data(sample_data),
        .timestamp_data(1'b0), .burst_timestamp(1'b0),
        .burst_start(burst_start), .burst_ptr_in(burst_ptr)
    );

    jtag_burst_read #(.SAMPLE_W(16)) reference_reader (
        .arst(arst), .tck(tck), .tdi(1'b0), .tdo(reference_tdo), .tdo_next(),
        .capture(capture), .shift_en(shift_en), .update(1'b0), .sel(1'b1),
        .mem_addr(reference_addr), .mem_active(reference_active),
        .sample_data(reference_data), .timestamp_data(1'b0), .burst_timestamp(1'b0),
        .burst_start(burst_start), .burst_ptr_in(burst_ptr)
    );

    task automatic tick(input bit capture_bit, input bit shift_bit);
        bit next_bit;
        capture = capture_bit;
        shift_en = shift_bit;
        #1 next_bit = tdo_next;
        @(negedge tck);
        if (tdo !== next_bit)
            $fatal(1, "tdo_next did not match tdo after TCK");
    endtask

    task automatic prime(input [9:0] addr);
        burst_ptr = addr;
        burst_start = ~burst_start;
        repeat (160) tick(0, 0);
        tick(1, 0);
        repeat (256) tick(0, 1);
        repeat (3) tick(0, 0);
    endtask

    task automatic scan(input [9:0] addr, input int count, input bit pause_midway);
        reg [15:0] expected_word;
        tick(1, 0);
        for (int bit_num = 0; bit_num < count; bit_num++) begin
            if (pause_midway && bit_num == 29)
                repeat (5) tick(0, 0);
            expected_word = sample(addr + 10'(bit_num / 16));
            if (tdo !== expected_word[bit_num % 16] || tdo !== reference_tdo)
                $fatal(1, "scan at %d, bit %d: got %b, expected %b (reference %b)",
                       addr, bit_num, tdo, expected_word[bit_num % 16], reference_tdo);
            tick(0, 1);
        end
        repeat (3) tick(0, 0);
    endtask

    initial begin
        repeat (2) @(negedge tck);
        arst = 0;
        prime(10'd1017);
        for (int block = 0; block < 64; block++)
            scan(10'(1017 + block * 16), 256, block == 1);

        control_addr = 10'd83;
        tick(0, 0);
        if (mem_active !== 1'b0 || sample_data !== sample(control_addr))
            $fatal(1, "control TAP did not regain the RAM read port");

        prime(10'd345);
        scan(10'd345, 37, 0);
        scan(10'd361, 256, 0);
        prime(10'd1023);
        scan(10'd1023, 256, 0);
        $display("PASS: NES burst readout matches the original reader");
        $finish;
    end
endmodule
