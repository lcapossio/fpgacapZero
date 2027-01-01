// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Arty A7: fcapz cores reached over Ethernet (docs/specs/udp_register_link.md).
//
// The emacZero MAC (third_party/emaczero) runs the board's 100 Mbit/s MII PHY,
// with its PHY setup sequencer, ARP and ping responders.  UDP datagrams to
// port 0xFCA0 reach fcapz_udp_reg_iface, which drives the register bus of two
// ELAs and an EIO; its replies go out through fcapz_udp_tx_frame and emacZero's
// transmit arbiter.  The board's address is emacZero's default, 192.168.137.200,
// with MAC 02:00:00:00:00:01.
//
// Both ELAs sample a free-running 32-bit counter on a 125 MHz clock: slot 0
// its low 16 bits, 16384 samples deep, and slot 1 a 100-bit word made from
// it, {count[3:0] ^ 4'hA, count ^ 32'h5A5AA5A5, ~count, count}, 4096 deep with
// 48-bit timestamps, in 4 segments for continuous capture.  The EIO, slot 2, reads back its outputs
// XORed with 0xA5A55A5A.
//
// LEDs: 0 PHY link up, 1 a host holds the session, 2 toggles on each accepted
// request, 3 toggles on each reply sent.

module arty_a7_eth_top (
    input  wire        CLK100MHZ,
    input  wire        BTN0,
    output wire [3:0]  ETH_TXD,
    output wire        ETH_TX_EN,
    input  wire        ETH_TX_CLK,
    input  wire [3:0]  ETH_RXD,
    input  wire        ETH_RX_DV,
    input  wire        ETH_RXERR,
    input  wire        ETH_RX_CLK,
    input  wire        ETH_CRS,
    input  wire        ETH_COL,
    output wire        ETH_MDC,
    inout  wire        ETH_MDIO,
    output wire        ETH_REF_CLK,
    output wire        ETH_RSTN,
    output wire        UART_TXD,
    output wire [3:0]  LED
);
    localparam [47:0] OUR_MAC  = 48'h02_00_00_00_00_01;
    localparam [15:0] FCZ_PORT = 16'hFCA0;

    wire sys_clk   = CLK100MHZ;
    wire sys_rst_n = ~BTN0;

    // ---- PHY clock and reset (as in emacZero's Arty top) ----
    wire clk_25, mmcm_locked;
    clk_gen u_clk_gen (.clk_in(sys_clk), .clk_25(clk_25), .locked(mmcm_locked));
    ddr_output u_ref_clk (.clk(clk_25), .d1(1'b1), .d2(1'b0), .q(ETH_REF_CLK));

    reg [24:0] phy_rst_cnt;
    reg        phy_rst_done_r;
    localparam PHY_RST_CYCLES = 25'd20_000_000;   // 200 ms
    always @(posedge sys_clk or negedge sys_rst_n) begin
        if (!sys_rst_n) begin
            phy_rst_cnt    <= 25'd0;
            phy_rst_done_r <= 1'b0;
        end else if (mmcm_locked) begin
            if (phy_rst_cnt < PHY_RST_CYCLES)
                phy_rst_cnt <= phy_rst_cnt + 25'd1;
            else
                phy_rst_done_r <= 1'b1;
        end
    end
    assign ETH_RSTN = phy_rst_done_r;
    wire int_rst_n = sys_rst_n & mmcm_locked & phy_rst_done_r;

    wire mdio_o, mdio_oe, mdio_i;
    assign ETH_MDIO = mdio_oe ? mdio_o : 1'bz;
    assign mdio_i   = ETH_MDIO;

    // ---- CSR bus: the sequencer sets up the MAC and PHY ----
    wire [7:0]  axi_awaddr, axi_araddr;
    wire        axi_awvalid, axi_awready, axi_wvalid, axi_wready;
    wire [31:0] axi_wdata, axi_rdata;
    wire [3:0]  axi_wstrb;
    wire [1:0]  axi_bresp, axi_rresp;
    wire        axi_bvalid, axi_bready, axi_arvalid, axi_arready, axi_rvalid, axi_rready;

    // ---- transmit arbiter ----
    wire        arp_tx_active;
    wire [31:0] cfg_ip_addr;
    wire [7:0]  seq_tx_tdata, arp_tx_tdata, icmp_tx_tdata, fcz_tx_tdata, mac_tx_tdata;
    wire        seq_tx_tvalid, seq_tx_tready, seq_tx_tlast;
    wire        arp_tx_tvalid, arp_tx_tready, arp_tx_tlast;
    wire        icmp_tx_tvalid, icmp_tx_tready, icmp_tx_tlast;
    wire        fcz_tx_tvalid, fcz_tx_tready, fcz_tx_tlast;
    wire        mac_tx_tvalid, mac_tx_tready, mac_tx_tlast;

    arty_tx_arbiter u_tx_arb (
        .clk(sys_clk), .rst_n(int_rst_n), .arp_tx_active(arp_tx_active),
        .seq_tdata(seq_tx_tdata), .seq_tvalid(seq_tx_tvalid),
        .seq_tready(seq_tx_tready), .seq_tlast(seq_tx_tlast),
        .arp_tdata(arp_tx_tdata), .arp_tvalid(arp_tx_tvalid),
        .arp_tready(arp_tx_tready), .arp_tlast(arp_tx_tlast),
        .icmp_tdata(icmp_tx_tdata), .icmp_tvalid(icmp_tx_tvalid),
        .icmp_tready(icmp_tx_tready), .icmp_tlast(icmp_tx_tlast),
        .stats_tdata(8'd0), .stats_tvalid(1'b0), .stats_tready(), .stats_tlast(1'b0),
        .udp_tdata(fcz_tx_tdata), .udp_tvalid(fcz_tx_tvalid),
        .udp_tready(fcz_tx_tready), .udp_tlast(fcz_tx_tlast),
        .blast_tdata(8'd0), .blast_tvalid(1'b0), .blast_tready(), .blast_tlast(1'b0),
        .m_axis_tdata(mac_tx_tdata), .m_axis_tvalid(mac_tx_tvalid),
        .m_axis_tready(mac_tx_tready), .m_axis_tlast(mac_tx_tlast)
    );

    // ---- MAC ----
    wire [7:0] mac_rx_tdata;
    wire       mac_rx_tvalid, mac_rx_tlast, mac_rx_terror, mac_rx_tsof;

    eth_mac_sys #(.PHY_INTERFACE("MII"), .MAX_FRAME(1518), .TXRX_EN_AT_RESET(1)) u_mac_sys (
        .clk(sys_clk), .rst_n(int_rst_n),
        .s_axi_awaddr(axi_awaddr), .s_axi_awvalid(axi_awvalid), .s_axi_awready(axi_awready),
        .s_axi_wdata(axi_wdata), .s_axi_wstrb(axi_wstrb), .s_axi_wvalid(axi_wvalid),
        .s_axi_wready(axi_wready), .s_axi_bresp(axi_bresp), .s_axi_bvalid(axi_bvalid),
        .s_axi_bready(axi_bready), .s_axi_araddr(axi_araddr), .s_axi_arvalid(axi_arvalid),
        .s_axi_arready(axi_arready), .s_axi_rdata(axi_rdata), .s_axi_rresp(axi_rresp),
        .s_axi_rvalid(axi_rvalid), .s_axi_rready(axi_rready),
        .s_axis_tdata(mac_tx_tdata), .s_axis_tvalid(mac_tx_tvalid),
        .s_axis_tready(mac_tx_tready), .s_axis_tlast(mac_tx_tlast),
        .m_axis_tdata(mac_rx_tdata), .m_axis_tvalid(mac_rx_tvalid), .m_axis_tready(1'b1),
        .m_axis_tlast(mac_rx_tlast), .m_axis_terror(mac_rx_terror), .m_axis_tsof(mac_rx_tsof),
        .mii_txd(ETH_TXD), .mii_tx_en(ETH_TX_EN), .mii_tx_clk(ETH_TX_CLK),
        .mii_rxd(ETH_RXD), .mii_rx_dv(ETH_RX_DV), .mii_rx_er(ETH_RXERR),
        .mii_rx_clk(ETH_RX_CLK), .mii_col(ETH_COL), .mii_crs(ETH_CRS),
        .clk_125(1'b0), .clk_125_90(1'b0), .clk_25(1'b0), .clk_2_5(1'b0),
        .rgmii_txd(), .rgmii_tx_ctl(), .rgmii_txc(),
        .rgmii_rxd(4'd0), .rgmii_rx_ctl(1'b0), .rgmii_rxc(1'b0),
        .mdc(ETH_MDC), .mdio_i(mdio_i), .mdio_o(mdio_o), .mdio_oe(mdio_oe),
        .cfg_ip_addr(cfg_ip_addr), .irq()
    );

    // ---- PHY setup sequencer, with its UART report ----
    wire [7:0] uart_data;
    wire       uart_valid, uart_busy;
    uart_tx #(.CLK_FREQ(100_000_000), .BAUD(115200)) u_uart (
        .clk(sys_clk), .rst_n(int_rst_n), .data(uart_data), .data_valid(uart_valid),
        .busy(uart_busy), .txd(UART_TXD)
    );

    wire seq_link_up;
    test_sequencer #(.OUR_MAC(OUR_MAC)) u_seq (
        .clk(sys_clk), .rst_n(int_rst_n), .phy_rst_done(phy_rst_done_r),
        .m_axi_awaddr(axi_awaddr), .m_axi_awvalid(axi_awvalid), .m_axi_awready(axi_awready),
        .m_axi_wdata(axi_wdata), .m_axi_wstrb(axi_wstrb), .m_axi_wvalid(axi_wvalid),
        .m_axi_wready(axi_wready), .m_axi_bvalid(axi_bvalid), .m_axi_bready(axi_bready),
        .m_axi_araddr(axi_araddr), .m_axi_arvalid(axi_arvalid), .m_axi_arready(axi_arready),
        .m_axi_rdata(axi_rdata), .m_axi_rvalid(axi_rvalid), .m_axi_rready(axi_rready),
        .tx_tdata(seq_tx_tdata), .tx_tvalid(seq_tx_tvalid), .tx_tready(seq_tx_tready),
        .tx_tlast(seq_tx_tlast),
        .uart_data(uart_data), .uart_valid(uart_valid), .uart_busy(uart_busy),
        .link_up(seq_link_up), .phy_id_ok(), .tx_done(), .rx_done(),
        .arp_tx_active(arp_tx_active)
    );

    // ---- ARP, IPv4 receive, ping ----
    arp_responder u_arp (
        .clk(sys_clk), .rst_n(int_rst_n), .enable(~arp_tx_active),
        .rx_tdata(mac_rx_tdata), .rx_tvalid(mac_rx_tvalid), .rx_tlast(mac_rx_tlast),
        .rx_terror(mac_rx_terror), .rx_tsof(mac_rx_tsof),
        .tx_tdata(arp_tx_tdata), .tx_tvalid(arp_tx_tvalid), .tx_tready(arp_tx_tready),
        .tx_tlast(arp_tx_tlast), .our_mac(OUR_MAC), .our_ip(cfg_ip_addr),
        .arp_reply_sent()
    );

    wire [7:0]  icmp_data, udp_data;
    wire        icmp_valid, icmp_last, icmp_err;
    wire        udp_valid, udp_last, udp_err;
    wire [31:0] icmp_src_ip, udp_src_ip;
    wire [15:0] udp_src_port, udp_dst_port, udp_length;
    wire [47:0] rx_src_mac;

    net_rx u_net_rx (
        .clk(sys_clk), .rst_n(int_rst_n),
        .s_axis_tdata(mac_rx_tdata), .s_axis_tvalid(mac_rx_tvalid),
        .s_axis_tlast(mac_rx_tlast), .s_axis_tsof(mac_rx_tsof),
        .s_axis_terror(mac_rx_terror),
        .arp_data(), .arp_valid(), .arp_last(),
        .icmp_data(icmp_data), .icmp_valid(icmp_valid), .icmp_last(icmp_last),
        .icmp_err(icmp_err), .icmp_src_ip(icmp_src_ip),
        .udp_data(udp_data), .udp_valid(udp_valid), .udp_last(udp_last),
        .udp_err(udp_err), .udp_src_ip(udp_src_ip), .udp_src_port(udp_src_port),
        .udp_dst_port(udp_dst_port), .udp_length(udp_length),
        .rx_src_mac(rx_src_mac), .our_ip(cfg_ip_addr)
    );

    icmp_echo u_icmp (
        .clk(sys_clk), .rst_n(int_rst_n), .our_mac(OUR_MAC), .our_ip(cfg_ip_addr),
        .icmp_rx_data(icmp_data), .icmp_rx_valid(icmp_valid), .icmp_rx_last(icmp_last),
        .icmp_rx_err(icmp_err), .icmp_rx_src_ip(icmp_src_ip), .rx_src_mac(rx_src_mac),
        .tx_data(icmp_tx_tdata), .tx_valid(icmp_tx_tvalid), .tx_last(icmp_tx_tlast),
        .tx_ready(icmp_tx_tready), .tx_start()
    );

    // net_rx passes datagrams to our address and to 255.255.255.255; the
    // adapter must drop the broadcasts, so note the IPv4 destination of each
    // untagged frame (bytes 30-33).
    reg  [10:0] rx_pos;        // index of the next frame byte
    reg  [23:0] rx_dst_hi;
    reg         rx_bcast;
    wire [10:0] rx_cur = mac_rx_tsof ? 11'd0 : rx_pos;
    always @(posedge sys_clk) begin
        if (!int_rst_n) begin
            rx_pos   <= 11'd0;
            rx_bcast <= 1'b0;
        end else if (mac_rx_tvalid) begin
            rx_pos <= mac_rx_tlast ? 11'd0 : (&rx_cur ? rx_cur : rx_cur + 11'd1);
            if (rx_cur >= 11'd30 && rx_cur <= 11'd32)
                rx_dst_hi <= {rx_dst_hi[15:0], mac_rx_tdata};
            if (rx_cur == 11'd33)
                rx_bcast <= ({rx_dst_hi, mac_rx_tdata} == 32'hFFFF_FFFF);
        end
    end

    // ---- UDP register link ----
    wire fcz_rst;
    reset_sync u_fcz_rst (.clk(sys_clk), .arst(~int_rst_n), .srst(fcz_rst));

    wire [7:0]  rep_data;
    wire        rep_valid, rep_ready, rep_last;
    wire [15:0] rep_len, rep_sum, rep_dst_port;
    wire [47:0] rep_dst_mac;
    wire [31:0] rep_dst_ip;
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;
    wire        session_active, rx_good;

    fcapz_udp_reg_iface #(
        .LISTEN_PORT(FCZ_PORT), .RD_WAIT(3), .SESSION_TIMEOUT(32'd500_000_000)
    ) u_fcz (
        .clk(sys_clk), .rst(fcz_rst),
        .rx_data(udp_data), .rx_valid(udp_valid), .rx_last(udp_last), .rx_err(udp_err),
        .rx_bcast(rx_bcast), .rx_src_mac(rx_src_mac), .rx_src_ip(udp_src_ip),
        .rx_src_port(udp_src_port), .rx_dst_port(udp_dst_port),
        .rx_udp_length(udp_length),
        .tx_data(rep_data), .tx_valid(rep_valid), .tx_ready(rep_ready), .tx_last(rep_last),
        .tx_len(rep_len), .tx_sum(rep_sum), .tx_dst_mac(rep_dst_mac),
        .tx_dst_ip(rep_dst_ip), .tx_dst_port(rep_dst_port),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata),
        .session_active(session_active), .rx_good(rx_good)
    );

    fcapz_udp_tx_frame u_fcz_tx (
        .clk(sys_clk), .rst(fcz_rst),
        .our_mac(OUR_MAC), .our_ip(cfg_ip_addr), .our_port(FCZ_PORT),
        .s_data(rep_data), .s_valid(rep_valid), .s_ready(rep_ready), .s_last(rep_last),
        .s_len(rep_len), .s_sum(rep_sum), .s_dst_mac(rep_dst_mac),
        .s_dst_ip(rep_dst_ip), .s_dst_port(rep_dst_port),
        .m_tdata(fcz_tx_tdata), .m_tvalid(fcz_tx_tvalid), .m_tready(fcz_tx_tready),
        .m_tlast(fcz_tx_tlast)
    );

    // ---- fcapz cores ----
    wire pll_fb, pll_out, pll_locked, sample_clk, sample_rst;
    PLLE2_BASE #(
        .CLKIN1_PERIOD(10.0), .CLKFBOUT_MULT(10), .CLKOUT0_DIVIDE(8)
    ) u_pll (
        .CLKIN1(sys_clk), .CLKFBIN(pll_fb), .CLKFBOUT(pll_fb), .CLKOUT0(pll_out),
        .CLKOUT1(), .CLKOUT2(), .CLKOUT3(), .CLKOUT4(), .CLKOUT5(),
        .LOCKED(pll_locked), .PWRDWN(1'b0), .RST(1'b0)
    );
    BUFG u_sample_bufg (.I(pll_out), .O(sample_clk));
    reset_sync u_sample_rst (.clk(sample_clk), .arst(~pll_locked), .srst(sample_rst));

    // Slot 0 samples the low 16 bits of a 32-bit counter; slot 1 a 100-bit
    // word built from all of it, which a host can check sample by sample.
    reg [31:0] counter = 32'd0;
    always @(posedge sample_clk) counter <= counter + 32'd1;
    wire [99:0] wide_probe = {counter[3:0] ^ 4'hA, counter ^ 32'h5A5A_A5A5, ~counter, counter};

    wire hub_rst, proto_rst;
    fcapz_hub_reset #(.TLR_RESET_EN(0)) u_hub_reset (
        .tck(sys_clk), .any_sample_rst(sample_rst), .hub_por(1'b0), .tlr(1'b0),
        .por_rst(hub_rst), .proto_rst(proto_rst), .tlr_sync()
    );

    wire [31:0] eio_out;
    // Slot 0: 16-bit ELA, 16384 deep, one capture (paged readout).  Slot 1:
    // 100-bit ELA (4 words a sample), 4096 deep with 48-bit timestamps and
    // decimation, in 4 segments of 1024 for continuous capture, its probe
    // registered on the way in.  Slot 2: the EIO.
    fcapz_debug_multi_core #(
        .NUM_ELAS(2), .NUM_EIOS(1), .SAMPLE_W(100), .DEPTH(16384),
        .TIMESTAMP_W(48), .NUM_SEGMENTS(4),
        .ELA_SAMPLE_WS({32'd100, 32'd16}), .ELA_DEPTHS({32'd4096, 32'd16384}),
        .ELA_TIMESTAMP_WS({32'd48, 32'd0}), .ELA_NUM_SEGMENTS({32'd4, 32'd1}),
        .ELA_DECIM_ENS({32'd1, 32'd0}), .ELA_INPUT_PIPES({32'd1, 32'd0}),
        // The wide slot's window address math does not fit one 100 MHz bus
        // cycle: register it, and read with RD_WAIT=3.  (A sample of 3, 5, 6
        // or 7 words, which needs a multiply there, does not fit even so.)
        .SEAM_RD_PIPE(1),
        .BURST_EN(0), .USER1_DATA_EN(1), .HEADER_EN(0), .TLR_RESET_EN(0),
        .EIO_IN_W(32), .EIO_OUT_W(32)
    ) u_debug (
        .ela_sample_clk({2{sample_clk}}), .ela_sample_rst({2{sample_rst}}),
        .ela_probe_in({wide_probe, 84'd0, counter[15:0]}), .ela_trigger_in(2'b00),
        .ela_trigger_out(), .ela_armed_out(),
        .eio_probe_in(eio_out ^ 32'hA5A5_5A5A), .eio_probe_out(eio_out),
        .jtag_clk(sys_clk), .jtag_rst(hub_rst), .proto_rst(proto_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_addr(14'd0), .burst_rd_active(1'b0),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr(), .burst_header()
    );

    // ---- LEDs ----
    reg led_rx = 1'b0, led_tx = 1'b0;
    always @(posedge sys_clk) begin
        if (rx_good) led_rx <= ~led_rx;
        if (fcz_tx_tvalid && fcz_tx_tready && fcz_tx_tlast) led_tx <= ~led_tx;
    end
    assign LED = {led_tx, led_rx, session_active, seq_link_up};
endmodule
