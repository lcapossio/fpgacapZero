// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps
module accelerator_counters_tb;
    reg clk=0, rst=1, active=0;
    always #2 clk=~clk;
    reg [31:0] hp1_rd=0, hp3_rd=0, hp1_wr=0, hp3_wr=0;
    wire [63:0] sample;
    accelerator_counters dut(.clk(clk), .rst(rst), .session_active_e(active),
        .hp1_read(hp1_rd), .hp3_read(hp3_rd), .hp1_write(hp1_wr), .hp3_write(hp3_wr),
        .counter_sample(sample));

    reg [15:0] halves [0:37];
    reg [37:0] seen;
    integer index, i, expected_cycles;
    function [31:0] metric(input integer n);
        metric = {halves[2*n+1], halves[2*n]};
    endfunction
    task drive(input [31:0] a,b,c,d, input integer cycles);
        hp1_rd=a; hp3_rd=b; hp1_wr=c; hp3_wr=d;
        repeat(cycles) @(negedge clk);
    endtask
    task snapshot(input [7:0] epoch, input bit err0, err1);
        seen=0;
        repeat(64) begin
            @(negedge clk);
            index=sample[37:32];
            if(sample[63:52] != 12'hc37 || sample[51:44] != epoch ||
               !sample[43] || sample[42] || sample[41] ||
               sample[40] != err0 || sample[39] != err1 || index>37)
                $fatal(1,"invalid snapshot tag %h",sample);
            if(seen[index] && halves[index] !== sample[15:0]) $fatal(1,"unstable frozen count");
            halves[index]=sample[15:0];
            seen[index]=1'b1;
        end
        if(!(&seen)) $fatal(1,"incomplete snapshot");
    endtask
    always @(posedge clk) begin
        if (rst || dut.begin_session) expected_cycles=0;
        else if (dut.counting) expected_cycles=expected_cycles+1;
    end
    initial begin
        repeat(4) @(negedge clk);
        rst=0; active=1;
        repeat(6) @(negedge clk);
        // HP1: three accepted ARs and AWs; HP3: three blocked requests.
        drive(3,1,3,1,3);
        // Response wait and W backpressure on HP1, accepted R and W on HP3.
        drive('h28,'hc,'h4,'hc,5);
        // R backpressure and accepted W on HP1, wait and AW accepted on HP3.
        drive('h4,'h28,'hc,'h3,7);
        // HP1 valid R + error, HP3 W backpressure.
        drive('h8c,3,1,'h4,2);
        drive(0,0,0,0,1);
        active=0;
        repeat(10) @(negedge clk);
        snapshot(1,1,0);
        if(metric(0) != expected_cycles ||
            metric(1)!=3 || metric(2)!=0 || metric(3)!=2 || metric(4)!=5 || metric(5)!=7 ||
            metric(6)!=3 || metric(7)!=2 || metric(8)!=7 || metric(9)!=5 ||
            metric(10)!=2 || metric(11)!=3 || metric(12)!=5 || metric(13)!=7 || metric(14)!=0 ||
            metric(15)!=7 || metric(16)!=3 || metric(17)!=5 || metric(18)!=2)
            $fatal(1,"unexpected full-session counter totals");
        active=1;
        repeat(6) @(negedge clk);
        drive('hc,'hc,0,0,4);
        drive(0,0,0,0,1);
        active=0;
        repeat(10) @(negedge clk);
        snapshot(2,0,0);
        if(metric(0)!=expected_cycles || metric(3)!=4 || metric(12)!=4)
            $fatal(1,"second session incorrect");
        for(i=1;i<19;i=i+1)
            if(i!=3 && i!=12 && metric(i)!=0) $fatal(1,"stale counter %0d",i);
        $display("COUNTER_SESSION_PASS");
        $finish;
    end
    initial begin #10000; $fatal(1,"timeout"); end
endmodule
