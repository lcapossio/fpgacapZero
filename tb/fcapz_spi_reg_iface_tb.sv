// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module fcapz_spi_reg_iface_case #(
    parameter [7:0] READ_OPCODE = 8'h00,
    parameter [7:0] WRITE_OPCODE = 8'h80
) (
    output reg done = 1'b0
);
    // Differ from the read opcode at bit 7 and from the write opcode at bit 6.
    localparam [7:0] UNKNOWN_OPCODE = {~READ_OPCODE[7], ~WRITE_OPCODE[6], 6'b0};
    localparam [15:0] READ_ADDR = 16'hFEDC;
    localparam [15:0] WRITE_ADDR = 16'h8123;
    localparam [31:0] READ_DATA = 32'hA569_C73D;
    localparam [31:0] WRITE_DATA = 32'h94E1_5AB7;

    reg spi_sck = 1'b0;
    reg spi_cs_n = 1'b1;
    reg spi_mosi = 1'b0;
    wire spi_miso, spi_miso_oe;
    wire reg_clk, reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata;
    reg [31:0] reg_rdata = ~READ_DATA;

    fcapz_spi_reg_iface #(.CMD_READ(READ_OPCODE), .CMD_WRITE(WRITE_OPCODE)) dut (
        .spi_sck(spi_sck), .spi_cs_n(spi_cs_n), .spi_mosi(spi_mosi),
        .spi_miso(spi_miso), .spi_miso_oe(spi_miso_oe), .reg_clk(reg_clk),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    integer edge_index = 0;
    integer read_count = 0, write_count = 0;
    integer wait_for_response = 0;
    bit read_frame = 0, write_frame = 0;

    // Model a synchronous register target whose reply arrives at the edge
    // before the bridge latches it. Change the target data on the latch edge
    // so the SPI reply must come from the bridge's snapshot.
    always @(posedge reg_clk) begin
        if (reg_rd_en) begin
            wait_for_response <= 6;
            reg_rdata <= ~READ_DATA;
            read_count <= read_count + 1;
        end else if (wait_for_response != 0) begin
            wait_for_response <= wait_for_response - 1;
            if (wait_for_response == 1) reg_rdata <= READ_DATA;
        end else begin
            reg_rdata <= ~READ_DATA;
        end
        if (reg_wr_en)
            write_count <= write_count + 1;

        if (reg_rd_en !== (!spi_cs_n && read_frame && edge_index == 24))
            $fatal(1, "Unexpected read strobe at rising edge %0d", edge_index);
        if (reg_wr_en !== (!spi_cs_n && write_frame && edge_index == 56))
            $fatal(1, "Unexpected write strobe at rising edge %0d", edge_index);
        if (reg_rd_en && reg_addr !== READ_ADDR)
            $fatal(1, "Incorrect read address %h", reg_addr);
        if (reg_wr_en && (reg_addr !== WRITE_ADDR || reg_wdata !== WRITE_DATA))
            $fatal(1, "Incorrect write address or data %h %h", reg_addr, reg_wdata);
    end

    task automatic select_frame(input bit is_read, input bit is_write);
        read_frame = is_read;
        write_frame = is_write;
        edge_index = 0;
        spi_cs_n = 1'b0;
        #5;
    endtask

    task automatic deselect_frame;
        spi_cs_n = 1'b1;
        #2;
        if (spi_miso_oe !== 1'b0 || reg_rd_en !== 1'b0 || reg_wr_en !== 1'b0)
            $fatal(1, "Deselect did not immediately release MISO and clear strobes");
        if (reg_addr !== 16'b0 || reg_wdata !== 32'b0)
            $fatal(1, "Deselect did not clear the frame registers");
        spi_sck = 1'b0;
        #5;
    endtask

    task automatic check_reply;
        bit drive_reply;
        drive_reply = read_frame && edge_index >= 32 && edge_index < 64;
        if (spi_miso_oe !== drive_reply)
            $fatal(1, "Wrong MISO enable at bit %0d", edge_index);
        if (drive_reply && spi_miso !== READ_DATA[63-edge_index])
            $fatal(1, "Wrong MISO data at bit %0d", edge_index);
    endtask

    task automatic shift_bit(input bit value);
        spi_mosi = value;
        #5;
        check_reply();
        spi_sck = 1'b1;
        #5;
        if (reg_clk !== 1'b1) $fatal(1, "Register clock must follow SCK");
        check_reply();
        spi_sck = 1'b0;
        #1;
        edge_index = edge_index + 1;
        check_reply();
    endtask

    task automatic shift_byte(input logic [7:0] value);
        for (int bit_num = 7; bit_num >= 0; bit_num--)
            shift_bit(value[bit_num]);
    endtask

    task automatic start_read;
        select_frame(1, 0);
        shift_byte(READ_OPCODE);
        shift_byte(READ_ADDR[15:8]);
        shift_byte(READ_ADDR[7:0]);
    endtask

    task automatic start_write;
        select_frame(0, 1);
        shift_byte(WRITE_OPCODE);
        shift_byte(WRITE_ADDR[15:8]);
        shift_byte(WRITE_ADDR[7:0]);
        for (int byte_num = 3; byte_num >= 0; byte_num--)
            shift_byte(WRITE_DATA[byte_num*8 +: 8]);
    endtask

    initial begin
        #10;
        shift_bit(0);  // SCK can run with CS high.

        start_read();
        #90;
        shift_byte(8'hE7);  // The read dummy byte may contain any value.
        #90;
        repeat (20) shift_byte(8'h00);  // Read the reply and keep clocking.
        deselect_frame();

        start_read();
        deselect_frame();  // No dummy edge, so no read request.
        if (read_count != 1) $fatal(1, "Early deselect performed a read");

        start_read();
        shift_byte(8'h00);
        spi_sck = 1'b1;
        #5;
        deselect_frame();  // Deselect with SCK high and MISO enabled.
        if (read_count != 2) $fatal(1, "Read strobe was lost on deselect");

        start_write();
        deselect_frame();  // Seven bytes, but no commit edge.
        if (write_count != 0) $fatal(1, "Truncated write committed");

        start_write();
        shift_bit(1);  // Commit on the first padding edge, with any MOSI bit.
        deselect_frame();
        if (write_count != 1) $fatal(1, "First padding edge did not commit exactly once");

        start_write();
        repeat (20) shift_byte(WRITE_OPCODE);
        deselect_frame();
        if (write_count != 2) $fatal(1, "Overlong frame committed more than once");

        select_frame(0, 0);
        shift_byte(UNKNOWN_OPCODE);
        repeat (12) begin
            shift_byte(READ_OPCODE);
            shift_byte(WRITE_OPCODE);
        end
        deselect_frame();

        start_read();
        repeat (5) shift_byte(8'h00);
        deselect_frame();
        if (read_count != 3 || write_count != 2)
            $fatal(1, "Unexpected access totals: %0d reads, %0d writes", read_count, write_count);

        done = 1'b1;
    end
endmodule

module fcapz_spi_reg_iface_tb;
    wire default_done, custom_done;
    fcapz_spi_reg_iface_case u_default (.done(default_done));
    fcapz_spi_reg_iface_case #(.READ_OPCODE(8'h37), .WRITE_OPCODE(8'hF2))
        u_custom (.done(custom_done));

    initial begin
        wait (default_done && custom_done);
        $display("fcapz_spi_reg_iface_tb PASS (default and custom opcodes)");
        $finish;
    end
endmodule
