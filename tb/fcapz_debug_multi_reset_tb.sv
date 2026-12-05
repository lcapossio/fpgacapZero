// SPDX-License-Identifier: Apache-2.0

`timescale 1ns/1ps

module fcapz_debug_multi_reset_tb;
    reg sample_clk = 0;
    reg [1:0] board_rst = 0;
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

        $display("fcapz_debug_multi_reset_tb PASS");
        $finish;
    end
endmodule
