// SPDX-License-Identifier: Apache-2.0

module mister_fcapz_ela (
    input  wire        sample_clk,
    input  wire        reset,
    input  wire [15:0] probes
);

    wire sample_rst;
    reset_sync u_sample_reset (
        .clk(sample_clk),
        .arst(reset),
        .srst(sample_rst)
    );

    fcapz_ela_intel #(
        .SAMPLE_W(16),
        .DEPTH(1024),
        .CTRL_CHAIN(1),
        .DATA_CHAIN(2)
    ) u_ela (
        .sample_clk(sample_clk),
        .sample_rst(sample_rst),
        .probe_in(probes),
        .trigger_in(1'b0),
        .trigger_out(),
        .armed_out()
    );

endmodule
