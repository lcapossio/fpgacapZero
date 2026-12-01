// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps
`define BIT_TIME (1000.0/12)

module soan_papdi_usb_link;
    `define USB_CDC_INST soan_papdi_usb_link.dut.u_usb
    localparam MAX_BITS = 128;
    localparam MAX_BYTES = 128;
    localparam MAX_STRING = 128;
    localparam [3:0] ENDP_BULK = 1;
    localparam [55:0] DEFAULT_CODING = 56'h00_c2_01_00_00_00_08; // 115200, 8N1 on the wire
    localparam [55:0] UPDATED_CODING = 56'h00_e1_00_00_02_02_07; // 57600, 7E2 on the wire
    localparam BULK_PACKET_SIZE = 8;

    reg dp_force = 1'bz, dn_force = 1'bz, power_on = 1'b1;
    wire dp_sense, dn_sense;
    integer errors = 0, warnings = 0;

    `include "usb_tasks.v"

    reg clk = 0, usb_clk = 0;
    always #41.667 clk = ~clk;
    always #10.417 usb_clk = ~usb_clk;
    wire reset;
    reset_sync u_por (.clk(clk), .arst(!power_on), .srst(reset));
    wire dp_tx, dn_tx, tx_en, pullup_en;
    tri dp, dn;
    assign (pull1, highz0) dp = pullup_en ? 1'b1 : 1'bz;
    pulldown (weak0) (dp), (dn);
    assign dp = dp_force;
    assign dn = dn_force;
    assign dp = tx_en ? dp_tx : 1'bz;
    assign dn = tx_en ? dn_tx : 1'bz;
    assign dp_sense = dp;
    assign dn_sense = dn;
    soan_papdi_usb_debug dut (
        .clk(clk), .reset(reset), .usb_clk(usb_clk), .usb_reset(reset),
        .a0(1'b0), .d0(), .dp_rx(dp), .dn_rx(dn), .dp_tx(dp_tx), .dn_tx(dn_tx),
        .tx_en(tx_en), .pullup_en(pullup_en)
    );

    reg [6:0] address = 0;
    reg [15:0] datain_toggle = 0, dataout_toggle = 0;

    task automatic read_line_coding(input [55:0] expected);
        test_setup_in(address, 8'hA1, ACM_REQ_GET_LINE_CODING, 0, 0, 7,
                      expected, 7, PID_ACK, NO_ZLP);
    endtask

    task automatic queue_tap_reply;
        test_data_out(address, ENDP_BULK, 16'h5a0f, 2, PID_ACK, BULK_PACKET_SIZE,
                      100_000, 0, dataout_toggle);
        #2000;
    endtask

    task automatic check_fresh_session;
        datain_toggle = 0;
        dataout_toggle = 0;
        test_data_in(address, ENDP_BULK, 8'd0, 1, PID_NAK, BULK_PACKET_SIZE,
                     0, 0, datain_toggle, ZLP);
        test_data_out(address, ENDP_BULK, 16'h5a03, 2, PID_ACK, BULK_PACKET_SIZE,
                      100_000, 0, dataout_toggle);
        test_data_in(address, ENDP_BULK, 88'ha5_00_46_43_5a_55_02_01_31_00_00, 11,
                     PID_ACK, BULK_PACKET_SIZE, 100_000, 0, datain_toggle, ZLP);
    endtask

    initial begin
        $timeformat(-6, 3, " us", 3);
        wait_idle(20_000_000);
        #100_000;
        $display("Bus reset and enumeration");
        test_usb_reset(address);
        #10_000;
        test_set_address(7'd3, address);
        test_set_configuration(address);

        $display("CDC line coding");
        read_line_coding(DEFAULT_CODING);
        test_setup_out(address, 8'h21, ACM_REQ_SET_LINE_CODING, 0, 0, 7,
                       UPDATED_CODING, 7, PID_ACK);
        read_line_coding(UPDATED_CODING);
        test_setup_out(address, 8'h21, ACM_REQ_SET_LINE_CODING, 0, 0, 7, 0, 0, PID_STALL);
        read_line_coding(UPDATED_CODING);

        $display("Configuration zero followed by one");
        queue_tap_reply();
        test_setup_out(address, 8'h00, STD_REQ_SET_CONFIGURATION, 0, 0, 0, 0, 0, PID_ACK);
        #2000;
        if (dut.usb_configured || !dut.tap_reset ||
            dut.u_usb.in_bulk_endps != 0 || dut.u_usb.out_bulk_endps != 0)
            $fatal(1, "Bulk endpoints or TAP still enabled when unconfigured");
        test_set_configuration(address);
        check_fresh_session();

        $display("Repeated configuration one");
        queue_tap_reply();
        test_set_configuration(address);
        check_fresh_session();

        $display("Bus reset and default line coding");
        test_usb_reset(address);
        #10_000;
        test_set_address(7'd3, address);
        test_set_configuration(address);
        read_line_coding(DEFAULT_CODING);
        $display("Soan Papdi CDC session and line coding passed");
        $finish;
    end

    initial begin
        #100_000_000;
        $fatal(1, "USB simulation timed out");
    end
endmodule
