// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Ethernet frames through emacZero's net_rx, fcapz_udp_reg_iface,
// fcapz_udp_tx_frame and a real fcapz_debug_multi_core (one ELA, one EIO),
// as wired in examples/arty_a7/eth.  Frames and the exact replies expected,
// headers and checksums included, come from tb/gen_udp_eth_vectors.py.
//
// Needs third_party/emaczero (git submodule update --init third_party/emaczero).

module fcapz_udp_eth_tb;
    localparam [63:0] FORCED_CYCLE_COUNT = 64'h0123_4567_89AB_CDEF;
    localparam [47:0] BOARD_MAC = 48'h02_00_00_00_00_01;
    localparam [31:0] BOARD_IP  = 32'hC0A8_89C8;

    reg clk = 1'b0, sample_clk = 1'b0;
    always #5 clk = ~clk;
    always #4 sample_clk = ~sample_clk;
    reg rst = 1'b1, sample_rst = 1'b1;

    // ---- frames in ----
    reg  [7:0] rx_tdata = 8'd0;
    reg        rx_tvalid = 1'b0, rx_tlast = 1'b0, rx_tsof = 1'b0;

    wire [7:0]  udp_data;
    wire        udp_valid, udp_last, udp_err;
    wire [31:0] udp_src_ip;
    wire [15:0] udp_src_port, udp_dst_port, udp_length;
    wire [47:0] rx_src_mac;

    net_rx u_net_rx (
        .clk(clk), .rst_n(~rst),
        .s_axis_tdata(rx_tdata), .s_axis_tvalid(rx_tvalid), .s_axis_tlast(rx_tlast),
        .s_axis_tsof(rx_tsof), .s_axis_terror(1'b0),
        .arp_data(), .arp_valid(), .arp_last(),
        .icmp_data(), .icmp_valid(), .icmp_last(), .icmp_err(), .icmp_src_ip(),
        .udp_data(udp_data), .udp_valid(udp_valid), .udp_last(udp_last),
        .udp_err(udp_err), .udp_src_ip(udp_src_ip), .udp_src_port(udp_src_port),
        .udp_dst_port(udp_dst_port), .udp_length(udp_length),
        .rx_src_mac(rx_src_mac), .our_ip(BOARD_IP)
    );

    wire [7:0]  rep_data;
    wire        rep_valid, rep_ready, rep_last;
    wire [15:0] rep_len, rep_sum, rep_dst_port;
    wire [47:0] rep_dst_mac;
    wire [31:0] rep_dst_ip;
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata, reg_rdata;

    fcapz_udp_reg_iface #(.RD_WAIT(2), .SESSION_TIMEOUT(32'd1_000_000)) u_fcz (
        .clk(clk), .rst(rst),
        .rx_data(udp_data), .rx_valid(udp_valid), .rx_last(udp_last), .rx_err(udp_err),
        .rx_bcast(1'b0), .rx_src_mac(rx_src_mac), .rx_src_ip(udp_src_ip),
        .rx_src_port(udp_src_port), .rx_dst_port(udp_dst_port),
        .rx_udp_length(udp_length),
        .tx_data(rep_data), .tx_valid(rep_valid), .tx_ready(rep_ready), .tx_last(rep_last),
        .tx_len(rep_len), .tx_sum(rep_sum), .tx_dst_mac(rep_dst_mac),
        .tx_dst_ip(rep_dst_ip), .tx_dst_port(rep_dst_port),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata),
        .session_active(), .rx_good()
    );
    initial force u_fcz.cycle_cnt = FORCED_CYCLE_COUNT;

    wire [7:0] tx_tdata;
    wire       tx_tvalid, tx_tlast;
    reg        tx_tready = 1'b0;

    fcapz_udp_tx_frame u_tx (
        .clk(clk), .rst(rst),
        .our_mac(BOARD_MAC), .our_ip(BOARD_IP), .our_port(16'hFCA0),
        .s_data(rep_data), .s_valid(rep_valid), .s_ready(rep_ready), .s_last(rep_last),
        .s_len(rep_len), .s_sum(rep_sum), .s_dst_mac(rep_dst_mac),
        .s_dst_ip(rep_dst_ip), .s_dst_port(rep_dst_port),
        .m_tdata(tx_tdata), .m_tvalid(tx_tvalid), .m_tready(tx_tready), .m_tlast(tx_tlast)
    );

    // ---- the cores, as in the Arty example ----
    reg [15:0] counter = 16'd0;
    always @(posedge sample_clk) counter <= counter + 16'd1;

    wire hub_rst, proto_rst;
    fcapz_hub_reset #(.TLR_RESET_EN(0)) u_hub_reset (
        .tck(clk), .any_sample_rst(sample_rst), .hub_por(1'b0), .tlr(1'b0),
        .por_rst(hub_rst), .proto_rst(proto_rst), .tlr_sync()
    );

    wire [31:0] eio_out;
    fcapz_debug_multi_core #(
        .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(16), .DEPTH(1024),
        .BURST_EN(0), .USER1_DATA_EN(1), .HEADER_EN(0), .TLR_RESET_EN(0),
        .EIO_IN_W(32), .EIO_OUT_W(32)
    ) u_debug (
        .ela_sample_clk(sample_clk), .ela_sample_rst(sample_rst),
        .ela_probe_in(counter), .ela_trigger_in(1'b0),
        .ela_trigger_out(), .ela_armed_out(),
        .eio_probe_in(eio_out ^ 32'hA5A5_5A5A), .eio_probe_out(eio_out),
        .jtag_clk(clk), .jtag_rst(hub_rst), .proto_rst(proto_rst), .tlr(1'b0),
        .jtag_wr_en(reg_wr_en), .jtag_rd_en(reg_rd_en), .jtag_addr(reg_addr),
        .jtag_wdata(reg_wdata), .jtag_rdata(reg_rdata),
        .burst_rd_addr(10'd0), .burst_rd_active(1'b0),
        .burst_rd_data(), .burst_rd_ts_data(), .burst_start(),
        .burst_timestamp(), .burst_start_ptr(), .burst_header()
    );

    // ---- frames out ----
    reg [31:0] lfsr = 32'h2026_1229;
    always @(posedge clk) begin
        lfsr <= {lfsr[30:0], lfsr[31] ^ lfsr[21] ^ lfsr[1] ^ lfsr[0]};
        tx_tready <= lfsr[2:1] != 2'b00;
    end

    reg [7:0] got [0:2047];
    integer   got_n = 0;
    reg       got_done = 1'b0;
    always @(posedge clk) begin
        if (tx_tvalid && tx_tready) begin
            if (got_done) begin
                $fatal(1, "a frame before the last one was checked");
            end
            got[got_n] = tx_tdata;
            got_n = got_n + 1;
            if (tx_tlast) got_done <= 1'b1;
        end
    end

    reg [7:0] vec [0:65535];
    integer   vp = 0, k, n, t, nframes = 0, nreplies = 0, bad;
    reg [1023:0] vec_path;

    initial begin
        if (!$value$plusargs("vectors=%s", vec_path)) vec_path = "sim/udp_eth_vectors.hex";
        for (k = 0; k < 65536; k = k + 1) vec[k] = 8'hFF;
        $readmemh(vec_path, vec, 0);
        repeat (10) @(posedge clk);
        #1 rst = 1'b0;
        sample_rst = 1'b0;
        repeat (100) @(posedge clk);
        while (vec[vp] !== 8'hFF) begin
            case (vec[vp])
                8'h01: begin
                    n = {vec[vp+1], vec[vp+2]};
                    repeat (200) @(posedge clk);
                    for (k = 0; k < n; k = k + 1) begin
                        #1;
                        rx_tdata  = vec[vp+3+k];
                        rx_tvalid = 1'b1;
                        rx_tsof   = (k == 0);
                        rx_tlast  = (k == n - 1);
                        @(posedge clk);
                        // A 100 Mbit/s MAC gives a byte every 8 clocks.
                        #1 rx_tvalid = 1'b0;
                        repeat (7) @(posedge clk);
                    end
                    #1 rx_tlast = 1'b0;
                    rx_tsof = 1'b0;
                    nframes = nframes + 1;
                    vp = vp + 3 + n;
                end
                8'h02: begin
                    n = {vec[vp+1], vec[vp+2]};
                    t = 0;
                    while (!got_done && t < 100000) begin @(posedge clk); t = t + 1; end
                    if (!got_done) $fatal(1, "reply %0d: no frame", nreplies);
                    if (got_n != n) $fatal(1, "reply %0d: %0d bytes, want %0d", nreplies, got_n, n);
                    bad = 0;
                    for (k = 0; k < n; k = k + 1)
                        if (got[k] !== vec[vp+3+k]) begin
                            if (bad < 8)
                                $display("reply %0d byte %0d: got %02x want %02x",
                                         nreplies, k, got[k], vec[vp+3+k]);
                            bad = bad + 1;
                        end
                    if (bad) $fatal(1, "reply %0d: %0d bytes differ", nreplies, bad);
                    got_n = 0;
                    got_done = 1'b0;
                    nreplies = nreplies + 1;
                    vp = vp + 3 + n;
                end
                8'h03: begin
                    repeat (5000) @(posedge clk);
                    if (got_done || got_n != 0) $fatal(1, "an unexpected frame");
                    vp = vp + 1;
                end
                default: $fatal(1, "bad vector record %02x at %0d", vec[vp], vp);
            endcase
        end
        $display("PASS: fcapz_udp_eth, %0d frames in, %0d replies checked", nframes, nreplies);
        $finish;
    end

    initial begin
        #100_000_000;
        $fatal(1, "timeout");
    end
endmodule
