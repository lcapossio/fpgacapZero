// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module icey_top #(
    parameter BAUD_RATE = 115_200
) (
    input  wire uart_rx,
    output wire uart_tx,
    input  wire button_n,
    output wire led
);
    localparam SAMPLE_HZ = 12_000_000;
    localparam DEPTH = 128;

    wire clk;
    SB_HFOSC #(.CLKHF_DIV("0b10")) u_osc (
        .CLKHFPU(1'b1), .CLKHFEN(1'b1), .CLKHF(clk)
    );

    // The UART generates TCK only during a command. Release the adapter and
    // manager reset on the running clock before the first scan arrives.
    wire reset;
    reset_sync u_por (.clk(clk), .arst(1'b0), .srst(reset));

    wire [1:0] eio_out;
    (* ASYNC_REG = "TRUE" *) reg [2:0] controls_meta, controls;
    reg [4:0] counter;
    wire paused = controls[2];
    wire pressed = controls[0];
    assign led = controls[1];

    always @(posedge clk) begin
        if (reset) begin
            controls_meta <= 3'b0;
            controls <= 3'b0;
            counter <= 5'b0;
        end else begin
            controls_meta <= {eio_out, ~button_n};
            controls <= controls_meta;
            if (!paused)
                counter <= counter + 1'b1;
        end
    end

    wire tck, tdi, tdo, capture, shift, update, sel;
    fcapz_uart_tap #(
        .CLK_HZ(SAMPLE_HZ), .BAUD_RATE(BAUD_RATE),
        .NUM_CHAINS(1), .MAX_DR_BITS(49)
    ) u_tap (
        .clk(clk), .arst(reset), .uart_rxd(uart_rx), .uart_txd(uart_tx),
        .tck(tck), .tdi(tdi), .tdo(tdo),
        .capture(capture), .shift(shift), .update(update), .sel(sel)
    );

    wire reg_clk, reg_rst, reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;
    jtag_reg_iface u_reg (
        .arst(reset), .tck(tck), .tdi(tdi), .tdo(tdo), .tdo_next(),
        .capture(capture), .shift_en(shift), .update(update), .sel(sel),
        .reg_clk(reg_clk), .reg_rst(reg_rst),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );

    // Slot 0 is ELA; slot 1 is EIO. Both use the same virtual chain.
    fcapz_debug_multi_core #(
        .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(8), .DEPTH(DEPTH),
        .DUAL_COMPARE(0), .USER1_DATA_EN(1), .BURST_EN(0), .READBACK_RAM(0),
        .EIO_IN_W(3), .EIO_OUT_W(2)
    ) u_debug (
        .ela_sample_clk(clk), .ela_sample_rst(reset),
        .ela_probe_in({controls, counter}), .ela_trigger_in(1'b0),
        .ela_trigger_out(), .ela_armed_out(),
        .eio_probe_in(controls), .eio_probe_out(eio_out),
        .jtag_clk(reg_clk), .jtag_rst(reg_rst), .proto_rst(reg_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_addr({$clog2(DEPTH){1'b0}}), .burst_rd_active(1'b0),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr(), .burst_header()
    );
endmodule
