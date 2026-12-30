// SPDX-License-Identifier: Apache-2.0
`timescale 1ns/1ps
`default_nettype none

// Single 256 KiB AXI-Lite aperture. Bank 0 is bn3, 1 is ELA control,
// 2 is ELA samples (read-only, single-beat AXI4), 3 is EIO.
module kv260_agent_control (
    input wire aclk,
    input wire tclk,
    input wire locked,
    input wire [319:0] accelerator_probes,
    input wire aresetn,
    input wire [17:0] s_axi_awaddr,
    input wire [2:0] s_axi_awprot,
    input wire s_axi_awvalid,
    output wire s_axi_awready,
    input wire [31:0] s_axi_wdata,
    input wire [3:0] s_axi_wstrb,
    input wire s_axi_wvalid,
    output wire s_axi_wready,
    output wire [1:0] s_axi_bresp,
    output wire s_axi_bvalid,
    input wire s_axi_bready,
    input wire [17:0] s_axi_araddr,
    input wire [2:0] s_axi_arprot,
    input wire s_axi_arvalid,
    output wire s_axi_arready,
    output wire [31:0] s_axi_rdata,
    output wire [1:0] s_axi_rresp,
    output wire s_axi_rvalid,
    input wire s_axi_rready,
    output wire [15:0] m_axi_awaddr,
    output wire [2:0] m_axi_awprot,
    output wire m_axi_awvalid,
    input wire m_axi_awready,
    output wire [31:0] m_axi_wdata,
    output wire [3:0] m_axi_wstrb,
    output wire m_axi_wvalid,
    input wire m_axi_wready,
    input wire [1:0] m_axi_bresp,
    input wire m_axi_bvalid,
    output wire m_axi_bready,
    output wire [15:0] m_axi_araddr,
    output wire [2:0] m_axi_arprot,
    output wire m_axi_arvalid,
    input wire m_axi_arready,
    input wire [31:0] m_axi_rdata,
    input wire [1:0] m_axi_rresp,
    input wire m_axi_rvalid,
    output wire m_axi_rready
);

wire [31:0] bench_awaddr;
wire [2:0] bench_awprot;
wire bench_awvalid;
wire bench_awready;
wire [31:0] bench_wdata;
wire [3:0] bench_wstrb;
wire bench_wvalid;
wire bench_wready;
wire [1:0] bench_bresp;
wire bench_bvalid;
wire bench_bready;
wire [31:0] bench_araddr;
wire [2:0] bench_arprot;
wire bench_arvalid;
wire bench_arready;
wire [31:0] bench_rdata;
wire [1:0] bench_rresp;
wire bench_rvalid;
wire bench_rready;
wire [31:0] control_awaddr;
wire [2:0] control_awprot;
wire control_awvalid;
wire control_awready;
wire [31:0] control_wdata;
wire [3:0] control_wstrb;
wire control_wvalid;
wire control_wready;
wire [1:0] control_bresp;
wire control_bvalid;
wire control_bready;
wire [31:0] control_araddr;
wire [2:0] control_arprot;
wire control_arvalid;
wire control_arready;
wire [31:0] control_rdata;
wire [1:0] control_rresp;
wire control_rvalid;
wire control_rready;
wire [31:0] sample_awaddr;
wire [2:0] sample_awprot;
wire sample_awvalid;
wire sample_awready;
wire [31:0] sample_wdata;
wire [3:0] sample_wstrb;
wire sample_wvalid;
wire sample_wready;
wire [1:0] sample_bresp;
wire sample_bvalid;
wire sample_bready;
wire [31:0] sample_araddr;
wire [2:0] sample_arprot;
wire sample_arvalid;
wire sample_arready;
wire [31:0] sample_rdata;
wire [1:0] sample_rresp;
wire sample_rvalid;
wire sample_rready;
wire [31:0] io_awaddr;
wire [2:0] io_awprot;
wire io_awvalid;
wire io_awready;
wire [31:0] io_wdata;
wire [3:0] io_wstrb;
wire io_wvalid;
wire io_wready;
wire [1:0] io_bresp;
wire io_bvalid;
wire io_bready;
wire [31:0] io_araddr;
wire [2:0] io_arprot;
wire io_arvalid;
wire io_arready;
wire [31:0] io_rdata;
wire [1:0] io_rresp;
wire io_rvalid;
wire io_rready;

// The engine keeps its original full 16-bit register addresses.
assign m_axi_awaddr = bench_awaddr[15:0];
assign m_axi_awprot = bench_awprot;
assign m_axi_awvalid = bench_awvalid;
assign bench_awready = m_axi_awready;
assign m_axi_wdata = bench_wdata;
assign m_axi_wstrb = bench_wstrb;
assign m_axi_wvalid = bench_wvalid;
assign bench_wready = m_axi_wready;
assign bench_bresp = m_axi_bresp;
assign bench_bvalid = m_axi_bvalid;
assign m_axi_bready = bench_bready;
assign m_axi_araddr = bench_araddr[15:0];
assign m_axi_arprot = bench_arprot;
assign m_axi_arvalid = bench_arvalid;
assign bench_arready = m_axi_arready;
assign bench_rdata = m_axi_rdata;
assign bench_rresp = m_axi_rresp;
assign bench_rvalid = m_axi_rvalid;
assign m_axi_rready = bench_rready;

// SmartConnect performs the 128-to-32 bit conversion once.
AxiZeroLite_agent u_decode (
    .io_masters_0_aw_payload_addr({14'b0, s_axi_awaddr}),
    .io_masters_0_aw_payload_prot(s_axi_awprot),
    .io_masters_0_aw_valid(s_axi_awvalid),
    .io_masters_0_aw_ready(s_axi_awready),
    .io_masters_0_w_payload_data(s_axi_wdata),
    .io_masters_0_w_payload_strb(s_axi_wstrb),
    .io_masters_0_w_valid(s_axi_wvalid),
    .io_masters_0_w_ready(s_axi_wready),
    .io_masters_0_b_payload_resp(s_axi_bresp),
    .io_masters_0_b_valid(s_axi_bvalid),
    .io_masters_0_b_ready(s_axi_bready),
    .io_masters_0_ar_payload_addr({14'b0, s_axi_araddr}),
    .io_masters_0_ar_payload_prot(s_axi_arprot),
    .io_masters_0_ar_valid(s_axi_arvalid),
    .io_masters_0_ar_ready(s_axi_arready),
    .io_masters_0_r_payload_data(s_axi_rdata),
    .io_masters_0_r_payload_resp(s_axi_rresp),
    .io_masters_0_r_valid(s_axi_rvalid),
    .io_masters_0_r_ready(s_axi_rready),
    .io_slaves_0_aw_payload_addr(bench_awaddr),
    .io_slaves_0_aw_payload_prot(bench_awprot),
    .io_slaves_0_aw_valid(bench_awvalid),
    .io_slaves_0_aw_ready(bench_awready),
    .io_slaves_0_w_payload_data(bench_wdata),
    .io_slaves_0_w_payload_strb(bench_wstrb),
    .io_slaves_0_w_valid(bench_wvalid),
    .io_slaves_0_w_ready(bench_wready),
    .io_slaves_0_b_payload_resp(bench_bresp),
    .io_slaves_0_b_valid(bench_bvalid),
    .io_slaves_0_b_ready(bench_bready),
    .io_slaves_0_ar_payload_addr(bench_araddr),
    .io_slaves_0_ar_payload_prot(bench_arprot),
    .io_slaves_0_ar_valid(bench_arvalid),
    .io_slaves_0_ar_ready(bench_arready),
    .io_slaves_0_r_payload_data(bench_rdata),
    .io_slaves_0_r_payload_resp(bench_rresp),
    .io_slaves_0_r_valid(bench_rvalid),
    .io_slaves_0_r_ready(bench_rready),
    .io_slaves_1_aw_payload_addr(control_awaddr),
    .io_slaves_1_aw_payload_prot(control_awprot),
    .io_slaves_1_aw_valid(control_awvalid),
    .io_slaves_1_aw_ready(control_awready),
    .io_slaves_1_w_payload_data(control_wdata),
    .io_slaves_1_w_payload_strb(control_wstrb),
    .io_slaves_1_w_valid(control_wvalid),
    .io_slaves_1_w_ready(control_wready),
    .io_slaves_1_b_payload_resp(control_bresp),
    .io_slaves_1_b_valid(control_bvalid),
    .io_slaves_1_b_ready(control_bready),
    .io_slaves_1_ar_payload_addr(control_araddr),
    .io_slaves_1_ar_payload_prot(control_arprot),
    .io_slaves_1_ar_valid(control_arvalid),
    .io_slaves_1_ar_ready(control_arready),
    .io_slaves_1_r_payload_data(control_rdata),
    .io_slaves_1_r_payload_resp(control_rresp),
    .io_slaves_1_r_valid(control_rvalid),
    .io_slaves_1_r_ready(control_rready),
    .io_slaves_2_aw_payload_addr(sample_awaddr),
    .io_slaves_2_aw_payload_prot(sample_awprot),
    .io_slaves_2_aw_valid(sample_awvalid),
    .io_slaves_2_aw_ready(sample_awready),
    .io_slaves_2_w_payload_data(sample_wdata),
    .io_slaves_2_w_payload_strb(sample_wstrb),
    .io_slaves_2_w_valid(sample_wvalid),
    .io_slaves_2_w_ready(sample_wready),
    .io_slaves_2_b_payload_resp(sample_bresp),
    .io_slaves_2_b_valid(sample_bvalid),
    .io_slaves_2_b_ready(sample_bready),
    .io_slaves_2_ar_payload_addr(sample_araddr),
    .io_slaves_2_ar_payload_prot(sample_arprot),
    .io_slaves_2_ar_valid(sample_arvalid),
    .io_slaves_2_ar_ready(sample_arready),
    .io_slaves_2_r_payload_data(sample_rdata),
    .io_slaves_2_r_payload_resp(sample_rresp),
    .io_slaves_2_r_valid(sample_rvalid),
    .io_slaves_2_r_ready(sample_rready),
    .io_slaves_3_aw_payload_addr(io_awaddr),
    .io_slaves_3_aw_payload_prot(io_awprot),
    .io_slaves_3_aw_valid(io_awvalid),
    .io_slaves_3_aw_ready(io_awready),
    .io_slaves_3_w_payload_data(io_wdata),
    .io_slaves_3_w_payload_strb(io_wstrb),
    .io_slaves_3_w_valid(io_wvalid),
    .io_slaves_3_w_ready(io_wready),
    .io_slaves_3_b_payload_resp(io_bresp),
    .io_slaves_3_b_valid(io_bvalid),
    .io_slaves_3_b_ready(io_bready),
    .io_slaves_3_ar_payload_addr(io_araddr),
    .io_slaves_3_ar_payload_prot(io_arprot),
    .io_slaves_3_ar_valid(io_arvalid),
    .io_slaves_3_ar_ready(io_arready),
    .io_slaves_3_r_payload_data(io_rdata),
    .io_slaves_3_r_payload_resp(io_rresp),
    .io_slaves_3_r_valid(io_rvalid),
    .io_slaves_3_r_ready(io_rready),
    .clk(aclk),
    .resetn(aresetn)
);

// Unsupported writes to ELA sample memory get DECERR.
AxiZeroLite_agent_Axi4DecErrSlave u_sample_write_error (
    .io_axi_aw_payload_addr(sample_awaddr),
    .io_axi_aw_payload_prot(sample_awprot),
    .io_axi_aw_valid(sample_awvalid),
    .io_axi_aw_ready(sample_awready),
    .io_axi_w_payload_data(sample_wdata),
    .io_axi_w_payload_strb(sample_wstrb),
    .io_axi_w_valid(sample_wvalid),
    .io_axi_w_ready(sample_wready),
    .io_axi_b_payload_resp(sample_bresp),
    .io_axi_b_valid(sample_bvalid),
    .io_axi_b_ready(sample_bready),
    .io_axi_ar_valid(1'b0),
    .io_axi_ar_ready(),
    .io_axi_ar_payload_addr(32'b0),
    .io_axi_ar_payload_prot(3'b0),
    .io_axi_r_valid(),
    .io_axi_r_ready(1'b0),
    .io_axi_r_payload_data(),
    .io_axi_r_payload_resp(),
    .clk(aclk),
    .resetn(aresetn)
);

kv260_agent_debug u_debug (
    .aclk(aclk), .tclk(tclk), .locked(locked), .accelerator_probes(accelerator_probes),
    .aresetn(aresetn),
    .control_awaddr(control_awaddr[15:0]),
    .control_awvalid(control_awvalid),
    .control_awready(control_awready),
    .control_wdata(control_wdata),
    .control_wstrb(control_wstrb),
    .control_wvalid(control_wvalid),
    .control_wready(control_wready),
    .control_bresp(control_bresp),
    .control_bvalid(control_bvalid),
    .control_bready(control_bready),
    .control_araddr(control_araddr[15:0]),
    .control_arvalid(control_arvalid),
    .control_arready(control_arready),
    .control_rdata(control_rdata),
    .control_rresp(control_rresp),
    .control_rvalid(control_rvalid),
    .control_rready(control_rready),
    .io_awaddr(io_awaddr[15:0]),
    .io_awvalid(io_awvalid),
    .io_awready(io_awready),
    .io_wdata(io_wdata),
    .io_wstrb(io_wstrb),
    .io_wvalid(io_wvalid),
    .io_wready(io_wready),
    .io_bresp(io_bresp),
    .io_bvalid(io_bvalid),
    .io_bready(io_bready),
    .io_araddr(io_araddr[15:0]),
    .io_arvalid(io_arvalid),
    .io_arready(io_arready),
    .io_rdata(io_rdata),
    .io_rresp(io_rresp),
    .io_rvalid(io_rvalid),
    .io_rready(io_rready),
    .sample_araddr(sample_araddr[15:0]),
    .sample_arvalid(sample_arvalid),
    .sample_arready(sample_arready),
    .sample_rdata(sample_rdata),
    .sample_rresp(sample_rresp),
    .sample_rvalid(sample_rvalid),
    .sample_rready(sample_rready),
    .sample_arid(4'b0),
    .sample_arlen(8'b0),
    .sample_arsize(3'd2),
    .sample_arburst(2'b01),
    .sample_rid(),
    .sample_rlast()
);

endmodule
`default_nettype wire
