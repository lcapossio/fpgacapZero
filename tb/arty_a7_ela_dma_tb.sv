// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
`timescale 1ns/1ps

module arty_a7_ela_dma_tb;
    reg clk = 0;
    always #5 clk = !clk;

    reg rst = 1, capture_done = 0, capture_clear = 0, pause = 0;
    wire stalled, done;
    wire m_arvalid, m_rready;
    reg sending = 0;
    reg [3:0] index = 0;
    reg [7:0] sample_base = 0;
    reg inject_error = 0;
    wire [7:0] m_rdata = sample_base + {4'd0, index};
    wire [1:0] m_rresp = inject_error && index == 4'd2 ? 2'b10 : 2'b00;

    reg [4:0] data_offset = 0;
    reg [15:0] araddr = 0;
    reg [7:0] arlen = 0;
    reg arvalid = 0, rready = 0;
    wire arready, rlast, rvalid;
    wire [31:0] rdata;
    wire [1:0] rresp;

    arty_a7_ela_dma dut (
        .clk(clk), .rst(rst), .capture_done(capture_done), .capture_clear(capture_clear),
        .pause(pause), .stalled(stalled), .done(done),
        .m_arvalid(m_arvalid), .m_arready(!sending), .m_rdata(m_rdata), .m_rresp(m_rresp),
        .m_rlast(index == 4'd15), .m_rvalid(sending), .m_rready(m_rready),
        .data_offset(data_offset), .s_araddr(araddr), .s_arlen(arlen),
        .s_arvalid(arvalid), .s_arready(arready), .s_rdata(rdata), .s_rresp(rresp),
        .s_rlast(rlast), .s_rvalid(rvalid), .s_rready(rready)
    );

    always @(posedge clk) begin
        if (rst) begin
            sending <= 0;
            index <= 0;
        end else if (m_arvalid && !sending) begin
            sending <= 1;
            index <= 0;
        end else if (sending && m_rready) begin
            index <= index + 4'd1;
            if (index == 4'd15)
                sending <= 0;
        end
    end

    task request(input [15:0] addr, input [7:0] len);
        begin
            @(negedge clk);
            araddr = addr;
            arlen = len;
            arvalid = 1;
            @(posedge clk);
            while (!arready) @(posedge clk);
            @(negedge clk);
            arvalid = 0;
        end
    endtask

    task reply(input [31:0] word, input [1:0] response, input last);
        begin
            wait (rvalid);
            @(negedge clk);
            if (rdata !== word || rresp !== response || rlast !== last)
                $fatal(1, "got DATA=%08x RESP=%b LAST=%b, expected %08x %b %b",
                       rdata, rresp, rlast, word, response, last);
            repeat (2) @(negedge clk);
            if (!rvalid || rdata !== word || rresp !== response || rlast !== last)
                $fatal(1, "RAM response changed under backpressure");
            rready = 1;
            @(negedge clk);
            rready = 0;
        end
    endtask

    initial begin
        repeat (3) @(negedge clk);
        rst = 0;
        request(16'h0100, 1);
        wait (rvalid);

        pause = 1;
        sample_base = 8'h20;
        capture_done = 1;
        wait (stalled);
        // The first burst was accepted before capture completion.
        reply(0, 0, 0);
        reply(0, 0, 1);

        data_offset = 2;
        request(16'h0100, 2);
        repeat (4) @(negedge clk);
        if (rvalid || done || index != 0)
            $fatal(1, "RAM read completed before the paused DMA");
        pause = 0;
        reply(32'h22, 0, 0);
        reply(32'h23, 0, 0);
        reply(32'h24, 0, 1);
        if (!done) $fatal(1, "DMA completion not published");

        // Abort a capture while its first DMA response is held. The source
        // must drain despite the pause, and the next capture must fill RAM.
        capture_done = 0;
        @(negedge clk);
        pause = 1;
        sample_base = 8'h50;
        capture_done = 1;
        wait (stalled);
        request(16'h0100, 0);
        @(negedge clk);
        capture_done = 0;
        capture_clear = 1;
        @(negedge clk);
        capture_clear = 0;
        wait (!sending);
        @(negedge clk);
        if (done) $fatal(1, "aborted capture published as ready");
        reply(0, 2, 1);
        pause = 0;
        sample_base = 8'h80;
        capture_done = 1;
        data_offset = 0;
        request(16'h0100, 0);
        reply(32'h80, 0, 1);

        // Hold one host read beat while ARM invalidates RAM and the next
        // capture refills it. Only a new request can read the replacement.
        request(16'h0100, 2);
        wait (rvalid);
        @(negedge clk);
        capture_done = 0;
        capture_clear = 1;
        @(negedge clk);
        capture_clear = 0;
        sample_base = 8'hB0;
        capture_done = 1;
        wait (done);
        reply(32'h80, 0, 0);
        reply(0, 2, 0);
        reply(0, 2, 1);
        request(16'h0100, 1);
        reply(32'hB0, 0, 0);
        reply(32'hB1, 0, 1);

        // The guard accepts a read one clock before it reaches the DMA. ARM on
        // that second clock must fail the read, not answer it with zeros.
        wait (done);
        @(negedge clk);
        capture_done = 0;
        capture_clear = 1;
        araddr = 16'h0100;
        arlen = 1;
        arvalid = 1;
        @(negedge clk);
        capture_clear = 0;
        arvalid = 0;
        reply(0, 2, 0);
        reply(0, 2, 1);
        // One accepted after the ARM is of no capture, and reads zeros.
        request(16'h0100, 0);
        reply(0, 0, 1);
        sample_base = 8'hC0;
        capture_done = 1;
        wait (done);

        request(16'h0FFC, 1);
        reply(0, 2, 0);
        reply(0, 2, 1);

        capture_done = 0;
        @(negedge clk);
        inject_error = 1;
        capture_done = 1;
        request(16'h0100, 0);
        reply(0, 2, 1);
        if (done) $fatal(1, "DMA error published as ready");
        $display("ARTY ELA DMA TB: PASS");
        $finish;
    end

    initial begin
        #20000;
        $fatal(1, "DMA test timed out");
    end
endmodule
