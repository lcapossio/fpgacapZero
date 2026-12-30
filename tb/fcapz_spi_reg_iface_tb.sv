// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps
`include "fcapz_version.vh"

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

module fcapz_spi_reg_iface_test_bus (
    output wire        reg_clk,
    output wire        reg_wr_en,
    output wire        reg_rd_en,
    output wire [15:0] reg_addr,
    output wire [31:0] reg_wdata,
    input  wire [31:0] reg_rdata
);
    reg spi_sck = 1'b0;
    reg spi_cs_n = 1'b1;
    reg spi_mosi = 1'b0;
    wire spi_miso, spi_miso_oe;

    fcapz_spi_reg_iface bridge (
        .spi_sck(spi_sck), .spi_cs_n(spi_cs_n), .spi_mosi(spi_mosi),
        .spi_miso(spi_miso), .spi_miso_oe(spi_miso_oe),
        .reg_clk(reg_clk), .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    task automatic shift_bit(input bit value, output reg miso);
        spi_mosi = value;
        #5;
        miso = spi_miso;
        spi_sck = 1'b1;
        #5;
        spi_sck = 1'b0;
        #1;
    endtask

    task automatic idle_clocks(input int count);
        reg unused_bit;
        repeat (count) shift_bit(1'b1, unused_bit);
    endtask

    task automatic clock_deselected_write(input [15:0] address, input [31:0] value);
        reg [63:0] frame;
        reg unused_bit;
        frame = {8'h80, address, value, 8'b0};
        for (int index = 63; index >= 0; index--)
            shift_bit(frame[index], unused_bit);
    endtask

    task automatic transfer(input [63:0] request, input bit pause_after_strobe,
                            output reg [31:0] reply);
        reg miso;
        bit reading;
        reading = request[63:56] == 8'h00;
        spi_cs_n = 1'b0;
        #5;
        for (int index = 63; index >= 0; index--) begin
            if (pause_after_strobe && index == 38)
                #97;  // Pause SCK just after the target samples the read request.
            if (reading && index < 32 && spi_miso_oe !== 1'b1)
                $fatal(1, "Missing SPI reply at bit %0d in %m", index);
            shift_bit(request[index], miso);
            if (index < 32)
                reply[index] = miso;
        end
        #5;
        spi_cs_n = 1'b1;
        #10;
    endtask

    task automatic check_read(input [15:0] address, input [31:0] expected,
                              input [31:0] mask = 32'hFFFF_FFFF,
                              input bit pause_after_strobe = 1'b0);
        reg [31:0] value;
        transfer({8'h00, address, 40'b0}, pause_after_strobe, value);
        if ((value & mask) !== expected)
            $fatal(1, "SPI read %h expected %h with mask %h, got %h in %m",
                   address, expected, mask, value);
    endtask

    task automatic write_reg(input [15:0] address, input [31:0] value);
        reg [31:0] unused_reply;
        transfer({8'h80, address, value, 8'b0}, 1'b0, unused_reply);
    endtask
endmodule

module fcapz_spi_reg_iface_managed_case (
    output reg done = 1'b0
);
    localparam [15:0] VERSION = 16'h0000;
    localparam [15:0] ELA_CTRL = 16'h0004;
    localparam [15:0] ELA_STATUS = 16'h0008;
    localparam [15:0] ELA_PRETRIG = 16'h0014;
    localparam [15:0] ELA_POSTTRIG = 16'h0018;
    localparam [15:0] ELA_CAPTURE_LEN = 16'h001C;
    localparam [15:0] ELA_TRIG_MODE = 16'h0020;
    localparam [15:0] ELA_TRIG_VALUE = 16'h0024;
    localparam [15:0] ELA_TRIG_MASK = 16'h0028;
    localparam [15:0] ELA_DATA = 16'h0100;
    localparam [15:0] EIO_INPUT = 16'h0010;
    localparam [15:0] EIO_OUTPUT = 16'h0100;
    localparam [15:0] MGR_COUNT = 16'hF004;
    localparam [15:0] MGR_ACTIVE = 16'hF008;
    localparam [15:0] MGR_DESC_CAPS = 16'hF01C;
    localparam [7:0] PRETRIGGER_PROBE = 8'h19;
    localparam [7:0] TRIGGER_PROBE = 8'hA6;
    localparam [31:0] EIO_INPUT_DATA = 32'h6789_ABCD;
    localparam [31:0] EIO_OUTPUT_DATA = 32'hCDEF_1234;

    reg sample_clk = 1'b0;
    reg sample_rst = 1'b0;
    reg [7:0] probe = PRETRIGGER_PROBE;
    wire [31:0] eio_out;
    wire reg_clk, reg_wr_en, reg_rd_en, hub_rst, proto_rst;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    always #7 sample_clk = ~sample_clk;

    fcapz_spi_reg_iface_test_bus bus (
        .reg_clk(reg_clk), .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    fcapz_hub_reset #(.TLR_RESET_EN(0)) hub_reset (
        .tck(reg_clk), .any_sample_rst(sample_rst), .hub_por(1'b0), .tlr(1'b0),
        .por_rst(hub_rst), .proto_rst(proto_rst), .tlr_sync()
    );

    fcapz_debug_multi_core #(
        .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(8), .DEPTH(16),
        .BURST_EN(0), .USER1_DATA_EN(1), .HEADER_EN(0), .TLR_RESET_EN(0),
        .EIO_IN_W(32), .EIO_OUT_W(32)
    ) target (
        .ela_sample_clk(sample_clk), .ela_sample_rst(sample_rst),
        .ela_probe_in(probe), .ela_trigger_in(1'b0),
        .eio_probe_in(EIO_INPUT_DATA), .eio_probe_out(eio_out),
        .jtag_clk(reg_clk), .jtag_rst(hub_rst), .proto_rst(proto_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_addr(4'b0), .burst_rd_active(1'b0)
    );

    initial begin
        #1 sample_rst = 1'b1;
        repeat (4) @(negedge sample_clk);
        sample_rst = 1'b0;

        // The first frame releases the hub reset before its read strobe.
        bus.check_read(MGR_COUNT, 32'd2);
        bus.check_read(MGR_DESC_CAPS, 32'b0);
        bus.check_read(VERSION, `FCAPZ_ELA_VERSION_REG);
        bus.write_reg(ELA_PRETRIG, 32'd1);
        bus.write_reg(ELA_POSTTRIG, 32'd1);
        bus.write_reg(ELA_TRIG_MODE, 32'd1);
        bus.write_reg(ELA_TRIG_VALUE, {24'b0, TRIGGER_PROBE});
        bus.write_reg(ELA_TRIG_MASK, 32'hFF);
        bus.write_reg(ELA_CTRL, 32'd1);
        // The capture completes in the sample domain while SCK is stopped.
        repeat (16) @(negedge sample_clk);
        probe = TRIGGER_PROBE;
        repeat (16) @(negedge sample_clk);
        bus.check_read(ELA_STATUS, 32'h6, 32'hF);
        bus.check_read(ELA_CAPTURE_LEN, 32'd3);
        bus.check_read(ELA_DATA, {24'b0, PRETRIGGER_PROBE});
        bus.check_read(ELA_DATA + 16'd4, {24'b0, TRIGGER_PROBE}, 32'hFFFF_FFFF, 1'b1);
        bus.check_read(ELA_DATA + 16'd8, {24'b0, TRIGGER_PROBE});

        bus.write_reg(MGR_ACTIVE, 32'd1);
        bus.check_read(VERSION, `FCAPZ_EIO_VERSION_REG);
        bus.check_read(EIO_INPUT, EIO_INPUT_DATA);
        bus.write_reg(EIO_OUTPUT, EIO_OUTPUT_DATA);
        bus.clock_deselected_write(EIO_OUTPUT, ~EIO_OUTPUT_DATA);
        bus.check_read(MGR_ACTIVE, 32'd1);
        bus.check_read(EIO_OUTPUT, EIO_OUTPUT_DATA);
        if (eio_out !== EIO_OUTPUT_DATA)
            $fatal(1, "Managed SPI write did not persist at the EIO pins");

        done = 1'b1;
    end
endmodule

module fcapz_spi_reg_iface_standalone_case (
    output reg done = 1'b0
);
    localparam [15:0] ELA_VERSION = 16'h0000;
    localparam [15:0] ELA_PRETRIG = 16'h0014;
    localparam [15:0] EIO_VERSION = 16'h8000;
    localparam [15:0] EIO_OUTPUT = 16'h8100;
    localparam [31:0] EIO_OUTPUT_DATA = 32'h93A2_4B15;

    reg sample_clk = 1'b0;
    reg sample_rst = 1'b0;
    wire reg_clk, reg_rst, reg_wr_en, reg_rd_en;
    wire ela_wr_en, ela_rd_en, eio_wr_en;
    wire [15:0] reg_addr, ela_addr, eio_addr;
    wire [31:0] reg_wdata, reg_rdata, ela_wdata, ela_rdata, eio_wdata, eio_rdata, eio_out;

    always #7 sample_clk = ~sample_clk;

    fcapz_spi_reg_iface_test_bus bus (
        .reg_clk(reg_clk), .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    reset_sync target_reset (.clk(reg_clk), .arst(sample_rst), .srst(reg_rst));

    // The mux lets both standalone targets share the same SPI connection.
    fcapz_regbus_mux mux (
        .addr(reg_addr), .wr_en(reg_wr_en), .rd_en(reg_rd_en),
        .wdata(reg_wdata), .rdata(reg_rdata),
        .a_wr_en(ela_wr_en), .a_rd_en(ela_rd_en), .a_addr(ela_addr),
        .a_wdata(ela_wdata), .a_rdata(ela_rdata),
        .b_wr_en(eio_wr_en), .b_rd_en(), .b_addr(eio_addr),
        .b_wdata(eio_wdata), .b_rdata(eio_rdata)
    );

    fcapz_ela #(.SAMPLE_W(8), .DEPTH(16), .USER1_DATA_EN(1)) ela (
        .sample_clk(sample_clk), .sample_rst(sample_rst), .probe_in(8'b0),
        .trigger_in(1'b0), .data_rd_en(1'b0), .data_addr(16'd0), .data_rdata(), .ext_snapshot(1'b0), .ext_stage(1'b0), .ext_arm(1'b0),
        .jtag_clk(reg_clk), .jtag_rst(reg_rst),
        .jtag_wr_en(ela_wr_en), .jtag_rd_en(ela_rd_en), .jtag_addr(ela_addr),
        .jtag_wdata(ela_wdata), .jtag_rdata(ela_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr(4'b0)
    );

    fcapz_eio eio (
        .probe_in(32'b0), .probe_out(eio_out), .jtag_clk(reg_clk), .jtag_rst(reg_rst),
        .jtag_wr_en(eio_wr_en), .jtag_addr(eio_addr),
        .jtag_wdata(eio_wdata), .jtag_rdata(eio_rdata)
    );

    initial begin
        #1 sample_rst = 1'b1;
        repeat (4) @(negedge sample_clk);
        sample_rst = 1'b0;
        // The first frame also releases the standalone register reset.
        bus.check_read(ELA_VERSION, `FCAPZ_ELA_VERSION_REG);
        bus.check_read(EIO_VERSION, `FCAPZ_EIO_VERSION_REG);
        bus.write_reg(ELA_PRETRIG, 32'd5);
        bus.write_reg(EIO_OUTPUT, EIO_OUTPUT_DATA);
        bus.clock_deselected_write(EIO_OUTPUT, ~EIO_OUTPUT_DATA);
        bus.check_read(ELA_PRETRIG, 32'd5);
        bus.check_read(EIO_OUTPUT, EIO_OUTPUT_DATA);
        if (eio_out !== EIO_OUTPUT_DATA)
            $fatal(1, "Standalone SPI write did not persist at the EIO pins");

        // Reset the targets while the SPI bus is deselected and SCK is stopped.
        @(negedge sample_clk);
        sample_rst = 1'b1;
        #1;
        if (reg_rst !== 1'b1 || eio_out !== 32'b0)
            $fatal(1, "Standalone target reset did not assert without SCK");
        repeat (4) @(negedge sample_clk);
        sample_rst = 1'b0;
        #20;
        if (reg_rst !== 1'b1)
            $fatal(1, "Standalone target reset released before SCK resumed");
        bus.idle_clocks(4);
        bus.check_read(ELA_PRETRIG, 32'b0);
        bus.check_read(EIO_OUTPUT, 32'b0);
        done = 1'b1;
    end
endmodule

module fcapz_spi_reg_iface_tb;
    wire default_done, custom_done, managed_done, standalone_done;
    fcapz_spi_reg_iface_case u_default (.done(default_done));
    fcapz_spi_reg_iface_case #(.READ_OPCODE(8'h37), .WRITE_OPCODE(8'hF2))
        u_custom (.done(custom_done));
    fcapz_spi_reg_iface_managed_case u_managed (.done(managed_done));
    fcapz_spi_reg_iface_standalone_case u_standalone (.done(standalone_done));

    initial begin
        wait (default_done && custom_done && managed_done && standalone_done);
        $display("fcapz_spi_reg_iface_tb PASS (protocol, managed cores, standalone cores)");
        $finish;
    end
endmodule
