// SPDX-License-Identifier: Apache-2.0

`timescale 1ns/1ps

module fcapz_debug_multi_reset_tb;
    reg sample_clk = 0;
    reg [1:0] board_rst = 0;
    reg axi_aresetn = 1;
    reg jtag_clk = 0;
    reg jtag_rst = 1;
    reg jtag_wr_en = 0;

    always #7 jtag_clk = ~jtag_clk;

    fcapz_debug_multi_core #(
        .NUM_ELAS(2), .NUM_EIOS(0), .SAMPLE_W(8), .DEPTH(64),
        .EIO_IN_W(8), .INPUT_PIPE(1), .BURST_EN(0), .SYNC_SAMPLE_RST(1)
    ) dut (
        .ela_sample_clk({2{sample_clk}}), .ela_sample_rst(board_rst),
        .ela_probe_in(16'b0), .ela_trigger_in(2'b0), .eio_probe_in(8'b0),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst), .proto_rst(jtag_rst),
        .tlr(1'b0), .jtag_wr_en(jtag_wr_en), .jtag_rd_en(1'b0),
        .jtag_addr(16'hF028), .jtag_wdata(32'h2),
        .burst_rd_addr(6'b0), .burst_rd_active(1'b0)
    );

    fcapz_debug_multi_axi_core #(
        .NUM_ELAS(0), .NUM_EIOS(0), .SAMPLE_W(8), .DEPTH(64),
        .BURST_EN(0), .SYNC_SAMPLE_RST(1), .AXI_MON_EN(1)
    ) axi_dut (
        .ela_sample_clk(1'b0), .ela_sample_rst(1'b0),
        .ela_probe_in(8'b0), .ela_trigger_in(1'b0), .eio_probe_in(1'b0),
        .jtag_clk(jtag_clk), .jtag_rst(jtag_rst), .proto_rst(jtag_rst),
        .tlr(1'b0), .jtag_wr_en(1'b0), .jtag_rd_en(1'b0),
        .jtag_addr(16'b0), .jtag_wdata(32'b0),
        .burst_rd_addr(6'b0), .burst_rd_active(1'b0),
        .axi_aclk(sample_clk), .axi_aresetn(axi_aresetn),
        .axi_awaddr(32'b0), .axi_awprot(3'b0), .axi_awvalid(1'b0), .axi_awready(1'b0),
        .axi_wdata(32'b0), .axi_wstrb(4'b0), .axi_wvalid(1'b0), .axi_wready(1'b0),
        .axi_bresp(2'b0), .axi_bvalid(1'b0), .axi_bready(1'b0),
        .axi_araddr(32'b0), .axi_arprot(3'b0), .axi_arvalid(1'b0), .axi_arready(1'b0),
        .axi_rdata(32'b0), .axi_rresp(2'b0), .axi_rvalid(1'b0), .axi_rready(1'b0),
        .axi_trigger_in(1'b0)
    );

    wire axi_rst = axi_dut.g_axi_mon.axi_rst;
    wire [1:0] sample_rst = {dut.u_hub.g_elas[1].ela_reset, dut.u_hub.g_elas[0].ela_reset};

    task automatic tick_sample;
        #5 sample_clk = 1;
        #5 sample_clk = 0;
    endtask

    task automatic check_reset_release;
        // The request has ended with the sample clock stopped.
        repeat (3) @(negedge jtag_clk);
        if (sample_rst !== 2'b01 || dut.u_hub.slot_rst !== 2'b01)
            $fatal(1, "slot 0 reset must stay asserted while the sample clock is stopped");

        tick_sample();
        if (sample_rst !== 2'b01)
            $fatal(1, "slot 0 released before two sample edges");
        tick_sample();
        if (sample_rst !== 2'b00 || dut.u_hub.slot_rst !== 2'b01)
            $fatal(1, "sample reset must release before the JTAG register side");
        repeat (3) @(negedge jtag_clk);
        if (dut.u_hub.slot_rst !== 2'b00)
            $fatal(1, "JTAG register side did not release");
    endtask

    initial begin
        repeat (3) @(negedge jtag_clk);
        jtag_rst = 0;
        tick_sample();
        tick_sample();
        repeat (3) @(negedge jtag_clk);
        if (sample_rst !== 2'b00 || dut.u_hub.slot_rst !== 2'b00)
            $fatal(1, "slots did not leave the power-up reset");

        board_rst[0] = 1;
        #1;
        if (sample_rst !== 2'b01 || dut.u_hub.slot_rst !== 2'b01)
            $fatal(1, "board reset did not assert asynchronously for slot 0");
        board_rst[0] = 0;
        check_reset_release();

        // Reset the selected slot with a one-JTAG-clock MGR_CTRL request.
        jtag_wr_en = 1;
        @(posedge jtag_clk);
        #1;
        if (sample_rst !== 2'b01 || dut.u_hub.slot_rst !== 2'b01)
            $fatal(1, "MGR_CTRL did not assert reset asynchronously for slot 0");
        @(negedge jtag_clk);
        jtag_wr_en = 0;
        check_reset_release();

        if (axi_rst !== 1'b0 || axi_dut.slot_rst !== 1'b0)
            $fatal(1, "AXI slot did not leave the power-up reset");
        axi_aresetn = 0;
        #1;
        if (axi_rst !== 1'b1 || axi_dut.slot_rst !== 1'b1)
            $fatal(1, "AXI reset did not assert asynchronously");
        axi_aresetn = 1;
        repeat (3) @(negedge jtag_clk);
        if (axi_rst !== 1'b1 || axi_dut.slot_rst !== 1'b1)
            $fatal(1, "AXI slot reset must stay asserted while ACLK is stopped");
        tick_sample();
        if (axi_rst !== 1'b1)
            $fatal(1, "AXI sample reset released before two ACLK edges");
        tick_sample();
        if (axi_rst !== 1'b0)
            $fatal(1, "AXI sample reset did not release after two ACLK edges");
        repeat (3) @(negedge jtag_clk);
        if (axi_dut.slot_rst !== 1'b0)
            $fatal(1, "AXI register side did not release");

        $display("fcapz_debug_multi_reset_tb PASS");
        $finish;
    end
endmodule
