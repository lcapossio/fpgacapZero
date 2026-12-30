// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps
module accelerator_probe_tb;
    reg clk=0, rst=1;
    always #2 clk=~clk;
    reg arvalid=0, arready=1, rvalid=0, rready=1, rlast=0;
    reg awvalid=0, awready=1, wvalid=0, wready=1, wlast=0, bvalid=0, bready=1;
    wire [63:0] rd, wr;
    accelerator_probe dut(
        .clk(clk), .rst(rst),
        .arvalid(arvalid), .arready(arready), .rvalid(rvalid), .rready(rready), .rlast(rlast),
        .araddr(40'ha123456780), .arlen(8'd63), .arid(6'd3), .rid(6'd5), .rresp(2'b00),
        .awvalid(awvalid), .awready(awready), .wvalid(wvalid), .wready(wready),
        .wlast(wlast), .bvalid(bvalid), .bready(bready), .awaddr(40'hb765432100),
        .awlen(8'd31), .awid(6'd2), .bid(6'd1), .bresp(2'b00),
        .read_sample(rd), .write_sample(wr)
    );
    initial begin
        repeat(3) @(negedge clk);
        rst=0; arvalid=1; awvalid=1;
        #1;
        if (rd[31:0] !== {4'ha,6'd5,6'd3,8'd63,2'b00,1'b0,5'b01011}
            || rd[63:32] !== 32'h12345678) $fatal(1,"read address encode");
        if (wr[63:32] !== 32'h76543210 || wr[14:9] !== 6'd31
            || wr[20:15] !== 6'd2 || wr[26:21] !== 6'd1) $fatal(1,"write address encode");
        @(negedge clk); arvalid=0; awvalid=0;
        #1;
        if ((rd[31:0]&32'h2c)!==32'h28 || !wr[27]) $fatal(1,"pending flags missing");
        @(negedge clk); rvalid=1; rlast=1; bvalid=1;
        #1;
        if ((rd[31:0]&32'h3c)!==32'h3c || (wr[31:0]&32'h60)!==32'h60) $fatal(1,"completion not visible");
        @(negedge clk); rvalid=0; rlast=0; bvalid=0;
        #1;
        if (rd[5] || wr[27]) $fatal(1,"retired pending flag");
        $display("ACCELERATOR_PROBE_PASS");
        $finish;
    end
endmodule
