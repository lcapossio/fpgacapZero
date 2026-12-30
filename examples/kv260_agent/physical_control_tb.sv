// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module physical_control_tb;
    reg clk = 0, resetn = 0;
    always #5 clk = ~clk;
    reg tclk = 0;
    always #2 tclk = ~tclk;
    reg [319:0] accelerator_probes = {64'hc370180000000123, 64'hfedcba9800000003, 64'h1122334400000003, 64'h1234567800000028, 64'h8765432100000003};
    reg [17:0] awaddr = 0, araddr = 0;
    reg awvalid = 0, wvalid = 0, bready = 0, arvalid = 0, rready = 0;
    reg [31:0] wdata = 0;
    wire awready, wready, bvalid, arready, rvalid;
    wire [31:0] rdata;
    wire [1:0] bresp, rresp;
    wire [15:0] m_awaddr, m_araddr, reg_addr;
    wire [31:0] m_wdata, m_rdata, reg_wdata;
    wire [3:0] m_wstrb;
    wire m_awvalid, m_awready, m_wvalid, m_wready, m_bvalid, m_bready;
    wire m_arvalid, m_arready, m_rvalid, m_rready, reg_wr_en;
    wire [1:0] m_bresp, m_rresp;

    kv260_agent_control dut (
        .aclk(clk), .aresetn(resetn), .tclk(tclk), .locked(resetn), .accelerator_probes(accelerator_probes),
        .s_axi_awaddr(awaddr), .s_axi_awprot(3'b0), .s_axi_awvalid(awvalid), .s_axi_awready(awready),
        .s_axi_wdata(wdata), .s_axi_wstrb(4'hf), .s_axi_wvalid(wvalid), .s_axi_wready(wready),
        .s_axi_bresp(bresp), .s_axi_bvalid(bvalid), .s_axi_bready(bready),
        .s_axi_araddr(araddr), .s_axi_arprot(3'b0), .s_axi_arvalid(arvalid), .s_axi_arready(arready),
        .s_axi_rdata(rdata), .s_axi_rresp(rresp), .s_axi_rvalid(rvalid), .s_axi_rready(rready),
        .m_axi_awaddr(m_awaddr), .m_axi_awprot(), .m_axi_awvalid(m_awvalid), .m_axi_awready(m_awready),
        .m_axi_wdata(m_wdata), .m_axi_wstrb(m_wstrb), .m_axi_wvalid(m_wvalid), .m_axi_wready(m_wready),
        .m_axi_bresp(m_bresp), .m_axi_bvalid(m_bvalid), .m_axi_bready(m_bready),
        .m_axi_araddr(m_araddr), .m_axi_arprot(), .m_axi_arvalid(m_arvalid), .m_axi_arready(m_arready),
        .m_axi_rdata(m_rdata), .m_axi_rresp(m_rresp), .m_axi_rvalid(m_rvalid), .m_axi_rready(m_rready)
    );

    // Register-bus stand-in for the accelerator: echo its full 16-bit address.
    fcapz_axil_regbus #(.ADDR_W(16), .REQUIRE_FULL_STRB(1)) bench (
        .axi_clk(clk), .axi_rst(!resetn),
        .s_axi_awaddr(m_awaddr), .s_axi_awvalid(m_awvalid), .s_axi_awready(m_awready),
        .s_axi_wdata(m_wdata), .s_axi_wstrb(m_wstrb), .s_axi_wvalid(m_wvalid), .s_axi_wready(m_wready),
        .s_axi_bresp(m_bresp), .s_axi_bvalid(m_bvalid), .s_axi_bready(m_bready),
        .s_axi_araddr(m_araddr), .s_axi_arlen(8'b0), .s_axi_arvalid(m_arvalid), .s_axi_arready(m_arready),
        .s_axi_rdata(m_rdata), .s_axi_rresp(m_rresp), .s_axi_rlast(), .s_axi_rvalid(m_rvalid), .s_axi_rready(m_rready),
        .reg_wr_en(reg_wr_en), .reg_rd_en(), .reg_addr(reg_addr), .reg_wdata(reg_wdata),
        .reg_rdata({16'h4abc,reg_addr}), .reg_rst(1'b0)
    );
    reg [15:0] last_write_addr;
    reg [31:0] last_write_data;
    always @(posedge clk) if (reg_wr_en) begin
        last_write_addr <= reg_addr;
        last_write_data <= reg_wdata;
    end

    task write_reg(input [17:0] addr, input [31:0] value, input [1:0] response);
        @(negedge clk);
        wdata = value; wvalid = 1;
        fork
            begin
                repeat (3) @(negedge clk);
                awaddr = addr; awvalid = 1;
                do @(posedge clk); while (!awready);
                @(negedge clk); awvalid = 0;
            end
            begin
                do @(posedge clk); while (!wready);
                @(negedge clk); wvalid = 0;
            end
        join
        do @(posedge clk); while (!bvalid);
        repeat (3) begin
            @(posedge clk);
            if (!bvalid || bresp != response) $fatal(1,"B changed under backpressure: %h",addr);
        end
        @(negedge clk); bready = 1;
        @(posedge clk);
        @(negedge clk); bready = 0;
    endtask

    task read_reg(input [17:0] addr, input [1:0] response, output [31:0] value);
        @(negedge clk); araddr = addr; arvalid = 1;
        do @(posedge clk); while (!arready);
        @(negedge clk); arvalid = 0;
        do @(posedge clk); while (!rvalid);
        value = rdata;
        repeat (3) begin
            @(posedge clk);
            if (!rvalid || rresp != response || rdata !== value)
                $fatal(1,"R changed under backpressure: %h",addr);
        end
        @(negedge clk); rready = 1;
        @(posedge clk);
        @(negedge clk); rready = 0;
    endtask

    task capture(input [5:0] setting, input integer expected_valid, expected_ready, expected_accepted);
        reg [31:0] value;
        integer valid_count, ready_count, accepted, i;
        reg [15:0] previous;
        write_reg(18'h30100, setting, 0);
        read_reg(18'h30100, 0, value);
        if (value != setting) $fatal(1,"EIO readback failed");
        write_reg(18'h10004, 2, 0);
        do read_reg(18'h10008, 0, value); while (|value[4:0]);
        write_reg(18'h10014, 0, 0);
        write_reg(18'h10018, 31, 0);
        write_reg(18'h10020, 1, 0);
        write_reg(18'h10028, 0, 0);
        write_reg(18'h100ac, 0, 0);
        write_reg(18'h10004, 1, 0);
        do read_reg(18'h10008, 0, value); while (!value[2] || value[4]);
        read_reg(18'h1001c, 0, value);
        if (value != 32) $fatal(1,"ELA length mismatch");
        valid_count = 0; ready_count = 0; accepted = 0;
        for (i=0; i<32; i=i+1) begin
            read_reg(18'h20100 + i*4, 0, value);
            valid_count += value[0]; ready_count += value[1];
            if (value[1:0] == 3) begin
                if (accepted && value[17:2] != 16'(previous+1)) $fatal(1,"Nonconsecutive accepted data");
                previous = value[17:2]; accepted += 1;
            end
        end
        if (valid_count != expected_valid || ready_count != expected_ready || accepted != expected_accepted)
            $fatal(1,"control=%d valid=%d ready=%d accepted=%d",setting,valid_count,ready_count,accepted);
        $display("FCAPZ_CAPTURE mode=%d valid=%0d ready=%0d accepted=%0d",setting,valid_count,ready_count,accepted);
    endtask

    task triggered_capture(input integer bank, input [31:0] mask, expected);
        reg [31:0] value;
        integer i;
        write_reg(18'h10004, 2, 0);
        do read_reg(18'h10008, 0, value); while (|value[4:0]);
        write_reg(18'h100ac, bank, 0);
        read_reg(18'h100ac, 0, value);
        if (value != bank) $fatal(1,"Probe mux selection failed");
        write_reg(18'h10014, 8, 0);
        write_reg(18'h10018, 23, 0);
        write_reg(18'h10020, 1, 0);
        write_reg(18'h10024, expected, 0);
        write_reg(18'h10028, mask, 0);
        write_reg(18'h10004, 1, 0);
        do read_reg(18'h10008, 0, value); while (!value[2] || value[4]);
        read_reg(18'h1001c, 0, value);
        if (value != 32) $fatal(1,"Triggered capture length mismatch");
        for (i=0; i<32; i=i+1) begin
            read_reg(18'h20100 + i*4, 0, value);
            if (i == 8 && (value & mask) != expected)
                $fatal(1,"Wrong trigger sample bank=%0d data=%h",bank,value);
            if (bank == 1 && value[13:8] != 6'd4)
                $fatal(1,"State probe did not capture endpoint controls");
        end
        $display("FCAPZ_TRIGGER_PASS bank=%0d mask=%h match=%h",bank,mask,expected);
    endtask

    reg [31:0] value;
    initial begin
        repeat (10) @(negedge clk);
        resetn = 1;
        repeat (10) @(negedge clk);
        read_reg(18'h0ffec, 0, value);
        if (value != 32'h4abcffec) $fatal(1,"Accelerator register high bits lost");
        write_reg(18'h05000, 32'h12345678, 0);
        if (last_write_addr != 16'h5000 || last_write_data != 32'h12345678) $fatal(1,"Accelerator write bank wrong");
        read_reg(18'h10000, 0, value);
        if (value[15:0] != 16'h4c41) $fatal(1,"ELA identity missing");
        read_reg(18'h100d0, 0, value);
        if (value != 64) $fatal(1,"ELA probe mux missing");
        read_reg(18'h30000, 0, value);
        if (value[15:0] != 16'h494f) $fatal(1,"EIO identity missing");
        write_reg(18'h20100, 32'h11111111, 3);
        capture(0,32,32,32);
        capture(1,32,0,0);
        capture(0,32,32,32);
        capture(2,0,32,0);
        capture(0,32,32,32);
        capture(4,32,20,20);
        triggered_capture(0, 32'h3, 32'h1);
        triggered_capture(1, 32'h8, 32'h8);
        capture(24,20,32,20);
        capture(0,32,32,32);
        read_reg(18'h38000, 0, value);
        if (value[15:0] != 16'h4c41) $fatal(1,"Accelerator ELA identity");
        read_reg(18'h380d0, 0, value);
        if (value != 320) $fatal(1,"Accelerator ELA probe width");
        write_reg(18'h38004, 2, 0);
        do read_reg(18'h38008, 0, value); while (|value[4:0]);
        write_reg(18'h380ac, 1, 0);
        write_reg(18'h38014, 8, 0);
        write_reg(18'h38018, 55, 0);
        write_reg(18'h38020, 1, 0);
        write_reg(18'h38024, 32'h28, 0);
        write_reg(18'h38028, 32'h2c, 0);
        write_reg(18'h38004, 1, 0);
        do read_reg(18'h38008, 0, value); while (!value[2] || value[4]);
        read_reg(18'h3801c, 0, value);
        if (value != 64) $fatal(1,"Accelerator ELA count");
        read_reg(18'h38140, 0, value);
        if (value != 32'h28) $fatal(1,"Accelerator capture low word");
        read_reg(18'h38144, 0, value);
        if (value != 32'h12345678) $fatal(1,"Accelerator capture high word");
        write_reg(18'h38004, 2, 0);
        do read_reg(18'h38008, 0, value); while (|value[4:0]);
        write_reg(18'h380ac, 4, 0);
        write_reg(18'h38014, 0, 0);
        write_reg(18'h38018, 63, 0);
        write_reg(18'h38028, 0, 0);
        write_reg(18'h38004, 1, 0);
        do read_reg(18'h38008, 0, value); while (!value[2] || value[4]);
        read_reg(18'h38100, 0, value);
        if (value != 32'h123) $fatal(1,"Counter bank low word");
        read_reg(18'h38104, 0, value);
        if (value != 32'hc3701800) $fatal(1,"Counter bank high word");
        read_reg(18'h30000, 0, value);
        if (value[15:0] != 16'h494f) $fatal(1,"EIO identity after accelerator capture");
        $display("ACCELERATOR_ELA_PASS");
        $display("PHYSICAL_CONTROL_PASS");
        $finish;
    end
    initial begin #2000000; $fatal(1,"AXI test timeout"); end
endmodule
