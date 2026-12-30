// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps

module kv260_agent_debug (
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME aclk, ASSOCIATED_BUSIF control:sample:io, ASSOCIATED_RESET aresetn" *)
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 aclk CLK" *)
    input wire aclk,
    input wire tclk,
    input wire locked,
    input wire [319:0] accelerator_probes,
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME aresetn, POLARITY ACTIVE_LOW" *)
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 aresetn RST" *)
    input wire aresetn,
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME control, PROTOCOL AXI4LITE, ADDR_WIDTH 16, DATA_WIDTH 32" *)
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control AWADDR" *)
    input  wire [15:0] control_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control AWVALID" *)
    input  wire control_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control AWREADY" *)
    output wire control_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control WDATA" *)
    input  wire [31:0] control_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control WSTRB" *)
    input  wire [3:0] control_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control WVALID" *)
    input  wire control_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control WREADY" *)
    output wire control_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control BRESP" *)
    output wire [1:0] control_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control BVALID" *)
    output wire control_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control BREADY" *)
    input  wire control_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control ARADDR" *)
    input  wire [15:0] control_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control ARVALID" *)
    input  wire control_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control ARREADY" *)
    output wire control_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control RDATA" *)
    output wire [31:0] control_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control RRESP" *)
    output wire [1:0] control_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control RVALID" *)
    output wire control_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 control RREADY" *)
    input  wire control_rready,
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME sample, PROTOCOL AXI4, ADDR_WIDTH 16, DATA_WIDTH 32, ID_WIDTH 4, READ_WRITE_MODE READ_ONLY, HAS_BURST 1" *)
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARADDR" *)
    input  wire [15:0] sample_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARID" *)
    input  wire [3:0] sample_arid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARLEN" *)
    input  wire [7:0] sample_arlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARSIZE" *)
    input  wire [2:0] sample_arsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARBURST" *)
    input  wire [1:0] sample_arburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARVALID" *)
    input  wire sample_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample ARREADY" *)
    output wire sample_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample RDATA" *)
    output wire [31:0] sample_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample RID" *)
    output wire [3:0] sample_rid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample RRESP" *)
    output wire [1:0] sample_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample RLAST" *)
    output wire sample_rlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample RVALID" *)
    output wire sample_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 sample RREADY" *)
    input  wire sample_rready,
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME io, PROTOCOL AXI4LITE, ADDR_WIDTH 16, DATA_WIDTH 32" *)
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io AWADDR" *)
    input  wire [15:0] io_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io AWVALID" *)
    input  wire io_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io AWREADY" *)
    output wire io_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io WDATA" *)
    input  wire [31:0] io_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io WSTRB" *)
    input  wire [3:0] io_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io WVALID" *)
    input  wire io_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io WREADY" *)
    output wire io_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io BRESP" *)
    output wire [1:0] io_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io BVALID" *)
    output wire io_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io BREADY" *)
    input  wire io_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io ARADDR" *)
    input  wire [15:0] io_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io ARVALID" *)
    input  wire io_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io ARREADY" *)
    output wire io_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io RDATA" *)
    output wire [31:0] io_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io RRESP" *)
    output wire [1:0] io_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io RVALID" *)
    output wire io_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 io RREADY" *)
    input  wire io_rready
);
    wire        reset = !aresetn;
    wire [31:0] probe, state_probe, status;
    wire [7:0]  stream_control;

    stream_fixture u_fixture (
        .clk(aclk), .rst(reset), .control(stream_control), .probe(probe),
        .state_probe(state_probe), .status(status)
    );

    fcapz_ela_axi #(.SAMPLE_W(32), .DEPTH(32), .DUAL_COMPARE(0), .PROBE_MUX_W(64), .SAMPLE_RAM_STYLE("block")) u_ela (
        .axi_clk(aclk), .axi_rst(reset),
        .s_axi_awaddr(control_awaddr),
        .s_axi_awvalid(control_awvalid),
        .s_axi_awready(control_awready),
        .s_axi_wdata(control_wdata),
        .s_axi_wstrb(control_wstrb),
        .s_axi_wvalid(control_wvalid),
        .s_axi_wready(control_wready),
        .s_axi_bresp(control_bresp),
        .s_axi_bvalid(control_bvalid),
        .s_axi_bready(control_bready),
        .s_axi_araddr(control_araddr),
        .s_axi_arvalid(control_arvalid),
        .s_axi_arready(control_arready),
        .s_axi_rdata(control_rdata),
        .s_axi_rresp(control_rresp),
        .s_axi_rvalid(control_rvalid),
        .s_axi_rready(control_rready),
        .s_sample_axi_araddr(sample_araddr),
        .s_sample_axi_arid(sample_arid),
        .s_sample_axi_arlen(sample_arlen),
        .s_sample_axi_arsize(sample_arsize),
        .s_sample_axi_arburst(sample_arburst),
        .s_sample_axi_arvalid(sample_arvalid),
        .s_sample_axi_arready(sample_arready),
        .s_sample_axi_rdata(sample_rdata),
        .s_sample_axi_rid(sample_rid),
        .s_sample_axi_rresp(sample_rresp),
        .s_sample_axi_rlast(sample_rlast),
        .s_sample_axi_rvalid(sample_rvalid),
        .s_sample_axi_rready(sample_rready),
        .sample_clk(aclk), .sample_rst(reset), .probe_in({state_probe, probe}),
        .trigger_in(1'b0), .trigger_out(), .armed_out(), .irq_out()
    );

    wire seam_rst, capture_rst;
    reset_sync u_io_rst (.clk(aclk), .arst(reset), .srst(seam_rst));
    reset_sync u_capture_rst (.clk(tclk), .arst(reset || !locked), .srst(capture_rst));
    wire reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, eio_rdata, accelerator_rdata;
    wire selected = reg_addr[15];
    fcapz_axil_regbus #(.REQUIRE_FULL_STRB(1), .EXTRA_RD_WAIT(1)) u_io_bus (
        .axi_clk(aclk), .axi_rst(seam_rst),
        .s_axi_awaddr(io_awaddr),
        .s_axi_awvalid(io_awvalid),
        .s_axi_awready(io_awready),
        .s_axi_wdata(io_wdata),
        .s_axi_wstrb(io_wstrb),
        .s_axi_wvalid(io_wvalid),
        .s_axi_wready(io_wready),
        .s_axi_bresp(io_bresp),
        .s_axi_bvalid(io_bvalid),
        .s_axi_bready(io_bready),
        .s_axi_araddr(io_araddr),
        .s_axi_arvalid(io_arvalid),
        .s_axi_arready(io_arready),
        .s_axi_rdata(io_rdata),
        .s_axi_rresp(io_rresp),
        .s_axi_rvalid(io_rvalid),
        .s_axi_rready(io_rready),
        .s_axi_arlen(8'd0), .s_axi_rlast(),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(selected ? accelerator_rdata : eio_rdata),
        .reg_rst(1'b0)
    );
    fcapz_eio #(.IN_W(32), .OUT_W(8)) u_eio (
        .probe_in(status), .probe_out(stream_control),
        .jtag_clk(aclk), .jtag_rst(seam_rst),
        .jtag_wr_en(reg_wr_en && !selected), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(eio_rdata)
    );
    fcapz_ela #(.SAMPLE_W(64), .DEPTH(64), .DUAL_COMPARE(0),
                .PROBE_MUX_W(320), .INPUT_PIPE(1), .SEAM_RD_PIPE(1), .SAMPLE_RAM_STYLE("block")) u_accel_ela (
        .sample_clk(tclk), .sample_rst(capture_rst), .probe_in(accelerator_probes),
        .trigger_in(1'b0), .trigger_out(), .armed_out(), .done_out(),
        .jtag_clk(aclk), .jtag_rst(seam_rst),
        .jtag_wr_en(reg_wr_en && selected), .jtag_rd_en(reg_rd_en && selected),
        .jtag_addr({1'b0, reg_addr[14:0]}), .jtag_wdata(reg_wdata),
        .jtag_rdata(accelerator_rdata),
        .burst_rd_active(1'b0), .burst_rd_addr(6'b0),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr(),
        .data_rd_en(1'b0), .data_addr(16'b0), .data_rdata()
    );
endmodule
