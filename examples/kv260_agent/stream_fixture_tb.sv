// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module stream_fixture_tb;
    reg clk = 0;
    reg aresetn = 0;
    always #5 clk = ~clk;
    reg  [15:0] control_awaddr = 0;
    reg  control_awvalid = 0;
    wire control_awready;
    reg  [31:0] control_wdata = 0;
    reg  [3:0] control_wstrb = 0;
    reg  control_wvalid = 0;
    wire control_wready;
    wire [1:0] control_bresp;
    wire control_bvalid;
    reg  control_bready = 0;
    reg  [15:0] control_araddr = 0;
    reg  control_arvalid = 0;
    wire control_arready;
    wire [31:0] control_rdata;
    wire [1:0] control_rresp;
    wire control_rvalid;
    reg  control_rready = 0;
    reg  [15:0] sample_araddr = 0;
    reg  [3:0] sample_arid = 0;
    reg  [7:0] sample_arlen = 0;
    reg  [2:0] sample_arsize = 0;
    reg  [1:0] sample_arburst = 0;
    reg  sample_arvalid = 0;
    wire sample_arready;
    wire [31:0] sample_rdata;
    wire [3:0] sample_rid;
    wire [1:0] sample_rresp;
    wire sample_rlast;
    wire sample_rvalid;
    reg  sample_rready = 0;
    reg  [15:0] io_awaddr = 0;
    reg  io_awvalid = 0;
    wire io_awready;
    reg  [31:0] io_wdata = 0;
    reg  [3:0] io_wstrb = 0;
    reg  io_wvalid = 0;
    wire io_wready;
    wire [1:0] io_bresp;
    wire io_bvalid;
    reg  io_bready = 0;
    reg  [15:0] io_araddr = 0;
    reg  io_arvalid = 0;
    wire io_arready;
    wire [31:0] io_rdata;
    wire [1:0] io_rresp;
    wire io_rvalid;
    reg  io_rready = 0;
    kv260_agent_debug dut (
        .aclk(clk), .aresetn(aresetn),
        .control_awaddr(control_awaddr),
        .control_awvalid(control_awvalid),
        .control_awready(control_awready),
        .control_wdata(control_wdata),
        .control_wstrb(control_wstrb),
        .control_wvalid(control_wvalid),
        .control_wready(control_wready),
        .control_bresp(control_bresp),
        .control_bvalid(control_bvalid),
        .control_bready(control_bready),
        .control_araddr(control_araddr),
        .control_arvalid(control_arvalid),
        .control_arready(control_arready),
        .control_rdata(control_rdata),
        .control_rresp(control_rresp),
        .control_rvalid(control_rvalid),
        .control_rready(control_rready),
        .sample_araddr(sample_araddr),
        .sample_arid(sample_arid),
        .sample_arlen(sample_arlen),
        .sample_arsize(sample_arsize),
        .sample_arburst(sample_arburst),
        .sample_arvalid(sample_arvalid),
        .sample_arready(sample_arready),
        .sample_rdata(sample_rdata),
        .sample_rid(sample_rid),
        .sample_rresp(sample_rresp),
        .sample_rlast(sample_rlast),
        .sample_rvalid(sample_rvalid),
        .sample_rready(sample_rready),
        .io_awaddr(io_awaddr),
        .io_awvalid(io_awvalid),
        .io_awready(io_awready),
        .io_wdata(io_wdata),
        .io_wstrb(io_wstrb),
        .io_wvalid(io_wvalid),
        .io_wready(io_wready),
        .io_bresp(io_bresp),
        .io_bvalid(io_bvalid),
        .io_bready(io_bready),
        .io_araddr(io_araddr),
        .io_arvalid(io_arvalid),
        .io_arready(io_arready),
        .io_rdata(io_rdata),
        .io_rresp(io_rresp),
        .io_rvalid(io_rvalid),
        .io_rready(io_rready)
    );

    task control_write(input [15:0] addr, input [31:0] value);
        begin
            @(negedge clk);
            control_awaddr = addr;
            control_awvalid = 1;
            control_wdata = value;
            control_wstrb = 4'hf;
            control_wvalid = 1;
            control_bready = 1;
            fork
                begin
                    do @(posedge clk); while (!control_awready);
                    @(negedge clk); control_awvalid = 0;
                end
                begin
                    do @(posedge clk); while (!control_wready);
                    @(negedge clk); control_wvalid = 0;
                end
            join
            do @(posedge clk); while (!control_bvalid);
            if (control_bresp != 0) $fatal(1, "control write response: %d", control_bresp);
            @(negedge clk); control_bready = 0;
        end
    endtask

    task control_read(input [15:0] addr, output [31:0] value);
        begin
            @(negedge clk);
            control_araddr = addr;
            control_arvalid = 1;
            control_rready = 1;
            do @(posedge clk); while (!control_arready);
            @(negedge clk); control_arvalid = 0;
            do @(posedge clk); while (!control_rvalid);
            if (control_rresp != 0) $fatal(1, "control read response: %d", control_rresp);
            value = control_rdata;
            @(negedge clk); control_rready = 0;
        end
    endtask

    task io_write(input [15:0] addr, input [31:0] value);
        begin
            @(negedge clk);
            io_awaddr = addr;
            io_awvalid = 1;
            io_wdata = value;
            io_wstrb = 4'hf;
            io_wvalid = 1;
            io_bready = 1;
            fork
                begin
                    do @(posedge clk); while (!io_awready);
                    @(negedge clk); io_awvalid = 0;
                end
                begin
                    do @(posedge clk); while (!io_wready);
                    @(negedge clk); io_wvalid = 0;
                end
            join
            do @(posedge clk); while (!io_bvalid);
            if (io_bresp != 0) $fatal(1, "io write response: %d", io_bresp);
            @(negedge clk); io_bready = 0;
        end
    endtask

    task io_read(input [15:0] addr, output [31:0] value);
        begin
            @(negedge clk);
            io_araddr = addr;
            io_arvalid = 1;
            io_rready = 1;
            do @(posedge clk); while (!io_arready);
            @(negedge clk); io_arvalid = 0;
            do @(posedge clk); while (!io_rvalid);
            if (io_rresp != 0) $fatal(1, "io read response: %d", io_rresp);
            value = io_rdata;
            @(negedge clk); io_rready = 0;
        end
    endtask

    task sample_read(input [15:0] address, input integer count);
        reg [31:0] value;
        integer i;
        begin
            @(negedge clk);
            sample_araddr = address;
            sample_arid = 4'd3;
            sample_arlen = count-1;
            sample_arsize = 3'd2;
            sample_arburst = 2'b01;
            sample_arvalid = 1;
            sample_rready = 1;
            do @(posedge clk); while (!sample_arready);
            @(negedge clk); sample_arvalid = 0;
            for (i = 0; i < count; i = i + 1) begin
                do @(posedge clk); while (!sample_rvalid);
                if (sample_rresp != 0 || sample_rid != 3 || sample_rlast != (i == count-1))
                    $fatal(1, "Invalid sample response at %d", i);
                value = sample_rdata;
                $write(" %08x", value);
            end
            @(negedge clk); sample_rready = 0;
        end
    endtask

    task capture(input integer window, input single_reads);
        reg [31:0] value;
        integer i;
        begin
            // Immediate trigger, then collect the requested window.
            control_write(16'h0004, 2);
            do control_read(16'h0008, value); while (|value[4:0]);
            control_write(16'h0014, 0);
            control_write(16'h0018, window-1);
            control_write(16'h0020, 1);
            control_write(16'h0028, 0);
            control_write(16'h0004, 1);
            do control_read(16'h0008, value); while (!value[2] || value[4]);
            control_read(16'h001c, value);
            if (value != window) $fatal(1, "Capture length %d != %d", value, window);
            io_read(16'h0010, value);
            $write("%08x", value);

            // The board uses CPU word loads. The other episodes check bursts.
            if (single_reads)
                for (i = 0; i < window; i = i + 1)
                    sample_read(16'h0100 + i * 4, 1);
            else
                sample_read(16'h0100, window);
            $display("");
        end
    endtask

    integer variant, fault;
    integer window;
    reg [7:0] setting;

    initial begin
        for (variant = 0; variant < 13; variant = variant + 1) begin
            for (fault = 0; fault < 4; fault = fault + 1) begin
                @(negedge clk); aresetn = 0;
                repeat (10) @(negedge clk);
                aresetn = 1;
                repeat (10) @(negedge clk);

                setting = (((variant * 3) % 4) << 3) | ((variant % 2) << 2);
                if (fault != 2) begin
                    // Seed real accepted payloads before interrupting traffic.
                    io_write(16'h0100, setting);
                    repeat (8 + variant * 5) @(negedge clk);
                end
                io_write(16'h0100, setting | fault);
                repeat (4 + variant) @(negedge clk);
                window = variant == 12 ? 16 : 8 + variant % 4 * 4;
                $write("BEFORE %0d %0d ", variant, fault);
                capture(window, variant == 12);

                if (fault == 1 || fault == 2) begin
                    io_write(16'h0100, setting);
                    repeat (4) @(negedge clk);
                    $write("AFTER %0d %0d ", variant, fault);
                    capture(window, variant == 12);
                end
            end
        end
        $display("RESULT: PASS");
        $finish;
    end

    initial begin
        #1_000_000;
        $fatal(1, "AXI capture test timed out");
    end
endmodule
