// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module icey_top (
    input  wire spi_sck,
    input  wire spi_cs_n,
    input  wire spi_mosi,
    output wire spi_miso,
    input  wire button_n,
    output wire led
);
    localparam SAMPLE_W = 8;
    localparam DEPTH = 128;
    localparam PTR_W = $clog2(DEPTH);

    wire clk;
    SB_HFOSC #(.CLKHF_DIV("0b10")) u_osc (
        .CLKHFPU(1'b1), .CLKHFEN(1'b1), .CLKHF(clk)
    );

    wire reset;
    reset_sync u_por (.clk(clk), .arst(1'b0), .srst(reset));

    wire [1:0] eio_out;
    (* ASYNC_REG = "TRUE" *) reg [2:0] controls_meta, controls;
    reg [4:0] counter;
    wire paused = controls[2];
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

    wire reg_clk, reg_rst, reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;
    wire miso_data, miso_enable;

    // F1/F2 are distinct from W25Q128JV instructions and from the leading
    // bytes in the Icey SRAM load. The shared MISO stays high-Z until reply.
    fcapz_spi_reg_iface #(.CMD_READ(8'hF1), .CMD_WRITE(8'hF2)) u_reg (
        .spi_sck(spi_sck), .spi_cs_n(spi_cs_n), .spi_mosi(spi_mosi),
        .spi_miso(miso_data), .spi_miso_oe(miso_enable), .reg_clk(reg_clk),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en),
        .reg_addr(reg_addr), .reg_wdata(reg_wdata), .reg_rdata(reg_rdata)
    );
    assign spi_miso = miso_enable && !spi_cs_n && !reg_rst ? miso_data : 1'bz;
    // The opcode and address clocks release reset before any register strobe.
    reset_sync u_reg_rst (.clk(reg_clk), .arst(reset), .srst(reg_rst));

    // Slot 0 is the tiny ELA and slot 1 is EIO. Both use register-window
    // access through the SPI interface.
    wire [1:0] slot_wr_en, slot_rd_en, slot_rst_req;
    wire [31:0] slot_addr;
    wire [63:0] slot_wdata, slot_rdata;
    wire ela_rst, ela_reg_rst;
    wire eio_rst = reg_rst | slot_rst_req[1];
    fcapz_core_manager #(
        .NUM_SLOTS(2), .SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH),
        .SLOT_CORE_IDS({16'h494F, 16'h4C41}), .SLOT_HAS_BURST(2'b00)
    ) u_manager (
        .jtag_clk(reg_clk), .jtag_rst(reg_rst), .proto_rst(reg_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .slot_wr_en(slot_wr_en), .slot_rd_en(slot_rd_en), .slot_addr(slot_addr),
        .slot_wdata(slot_wdata), .slot_rdata(slot_rdata),
        .slot_rst({eio_rst, ela_reg_rst}), .slot_rst_req(slot_rst_req),
        .burst_rd_addr({PTR_W{1'b0}}), .burst_rd_active(1'b0),
        .slot_burst_rd_addr(), .slot_burst_rd_active(),
        .slot_burst_rd_data({2*SAMPLE_W{1'b0}}), .slot_burst_rd_ts_data(2'b00),
        .slot_burst_start(2'b00), .slot_burst_timestamp(2'b00),
        .slot_burst_start_ptr({2*PTR_W{1'b0}}),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr(), .burst_header()
    );

    // A manager reset request must reach both ELA domains, even with TCK idle.
    reset_sync u_ela_rst (
        .clk(clk), .arst(reset | slot_rst_req[0]), .srst(ela_rst)
    );
    reset_sync u_ela_reg_rst (.clk(reg_clk), .arst(ela_rst), .srst(ela_reg_rst));

    fcapz_ela_tiny #(.SAMPLE_W(SAMPLE_W), .DEPTH(DEPTH)) u_ela (
        .sample_clk(clk), .sample_rst(ela_rst), .probe_in({controls, counter}),
        .trigger_in(1'b0), .trigger_out(), .armed_out(),
        .jtag_clk(reg_clk), .jtag_rst(ela_reg_rst),
        .jtag_wr_en(slot_wr_en[0]), .jtag_rd_en(slot_rd_en[0]),
        .jtag_addr(slot_addr[15:0]), .jtag_wdata(slot_wdata[31:0]),
        .jtag_rdata(slot_rdata[31:0]),
        .burst_rd_addr({PTR_W{1'b0}}), .burst_rd_active(1'b0),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr()
    );

    fcapz_eio #(.IN_W(3), .OUT_W(2)) u_eio (
        .probe_in(controls), .probe_out(eio_out),
        .jtag_clk(reg_clk), .jtag_rst(eio_rst), .jtag_wr_en(slot_wr_en[1]),
        .jtag_addr(slot_addr[31:16]), .jtag_wdata(slot_wdata[63:32]),
        .jtag_rdata(slot_rdata[63:32])
    );
endmodule
