// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Ethernet frames through emacZero's net_rx, fcapz_udp_reg_iface,
// fcapz_udp_tx_frame and a real fcapz_debug_multi_core (one ELA, one EIO),
// as wired in examples/arty_a7/eth, with emacZero's ARP responder and ping
// sharing the transmitter through the Arty example's arbiter.  Frames and
// the exact replies expected, headers and checksums included, come from
// tb/gen_udp_eth_vectors.py.
//
// emacZero's PHY setup sequencer runs too, wired as in the example: it holds
// the transmitter (and keeps the ARP responder off) until it has checked the
// link.  A small model of the MAC's registers answers it, with the PHY's link
// up when SEQ_LINK is 1 (the sequencer then sends a gratuitous ARP first) and
// down when it is 0 (it must still hand the transmitter over).  Only the
// sequencer's 3 s link wait is skipped, by moving its timer to the end.
//
// Needs third_party/emaczero (git submodule update --init third_party/emaczero).

module fcapz_udp_eth_tb #(
    parameter integer SEQ_LINK = 1
);
    localparam [31:0] FORCED_CYCLE_COUNT = 32'h89AB_CDEF;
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
    wire [7:0]  icmp_data;
    wire        icmp_valid, icmp_last, icmp_err;
    wire [31:0] icmp_src_ip;

    net_rx u_net_rx (
        .clk(clk), .rst_n(~rst),
        .s_axis_tdata(rx_tdata), .s_axis_tvalid(rx_tvalid), .s_axis_tlast(rx_tlast),
        .s_axis_tsof(rx_tsof), .s_axis_terror(1'b0),
        .arp_data(), .arp_valid(), .arp_last(),
        .icmp_data(icmp_data), .icmp_valid(icmp_valid), .icmp_last(icmp_last),
        .icmp_err(icmp_err), .icmp_src_ip(icmp_src_ip),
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

    wire [7:0] fcz_tdata, arp_tdata, icmp_tdata, tx_tdata;
    wire       fcz_tvalid, fcz_tready, fcz_tlast;
    wire       arp_tvalid, arp_tready, arp_tlast;
    wire       icmp_tvalid, icmp_tready, icmp_tlast;
    wire       tx_tvalid, tx_tlast;
    reg        tx_tready = 1'b0;

    fcapz_udp_tx_frame u_tx (
        .clk(clk), .rst(rst),
        .our_mac(BOARD_MAC), .our_ip(BOARD_IP), .our_port(16'hFCA0),
        .s_data(rep_data), .s_valid(rep_valid), .s_ready(rep_ready), .s_last(rep_last),
        .s_len(rep_len), .s_sum(rep_sum), .s_dst_mac(rep_dst_mac),
        .s_dst_ip(rep_dst_ip), .s_dst_port(rep_dst_port),
        .m_tdata(fcz_tdata), .m_tvalid(fcz_tvalid), .m_tready(fcz_tready),
        .m_tlast(fcz_tlast)
    );

    // ---- emacZero's PHY setup sequencer, as in the Arty example ----
    wire [7:0]  axi_awaddr, axi_araddr;
    wire [31:0] axi_wdata;
    wire [3:0]  axi_wstrb;
    wire        axi_awvalid, axi_wvalid, axi_bready, axi_arvalid, axi_rready;
    reg         axi_awready = 1'b0, axi_wready = 1'b0, axi_bvalid = 1'b0;
    reg         axi_arready = 1'b0, axi_rvalid = 1'b0;
    reg  [31:0] axi_rdata = 32'd0;
    wire [7:0]  seq_tdata;
    wire        seq_tvalid, seq_tready, seq_tlast;
    wire        arp_tx_active;

    test_sequencer #(.OUR_MAC(BOARD_MAC)) u_seq (
        .clk(clk), .rst_n(~rst), .phy_rst_done(~rst),
        .m_axi_awaddr(axi_awaddr), .m_axi_awvalid(axi_awvalid), .m_axi_awready(axi_awready),
        .m_axi_wdata(axi_wdata), .m_axi_wstrb(axi_wstrb), .m_axi_wvalid(axi_wvalid),
        .m_axi_wready(axi_wready), .m_axi_bvalid(axi_bvalid), .m_axi_bready(axi_bready),
        .m_axi_araddr(axi_araddr), .m_axi_arvalid(axi_arvalid), .m_axi_arready(axi_arready),
        .m_axi_rdata(axi_rdata), .m_axi_rvalid(axi_rvalid), .m_axi_rready(axi_rready),
        .tx_tdata(seq_tdata), .tx_tvalid(seq_tvalid), .tx_tready(seq_tready),
        .tx_tlast(seq_tlast),
        .uart_data(), .uart_valid(), .uart_busy(1'b0),
        .link_up(), .phy_id_ok(), .tx_done(), .rx_done(),
        .arp_tx_active(arp_tx_active)
    );

    // The MAC's registers as the sequencer uses them: MDIO never busy, PHY ID
    // and BMCR as the Arty's DP83848 reads, BMSR link bit from SEQ_LINK, and
    // frame counters that are not zero.
    reg [4:0]  mdio_reg = 5'd0;
    reg [31:0] scratch = 32'd0;
    always @(posedge clk) begin
        axi_awready <= 1'b0;
        axi_wready  <= 1'b0;
        axi_arready <= 1'b0;
        if (axi_bvalid && axi_bready) axi_bvalid <= 1'b0;
        else if (axi_awvalid && axi_wvalid && !axi_awready && !axi_bvalid) begin
            axi_awready <= 1'b1;
            axi_wready  <= 1'b1;
            axi_bvalid  <= 1'b1;
            if (axi_awaddr == 8'h14) mdio_reg <= axi_wdata[4:0];
            if (axi_awaddr == 8'h3C) scratch  <= axi_wdata;
        end
        if (axi_rvalid && axi_rready) axi_rvalid <= 1'b0;
        else if (axi_arvalid && !axi_arready && !axi_rvalid) begin
            axi_arready <= 1'b1;
            axi_rvalid  <= 1'b1;
            case (axi_araddr)
                8'h00: axi_rdata <= 32'h0002_454D;        // VERSION
                8'h1C: case (mdio_reg)                    // MDIO_RDATA
                           5'd0: axi_rdata <= 32'h0000_1000;
                           5'd1: axi_rdata <= SEQ_LINK ? 32'h0000_786D : 32'h0000_7849;
                           5'd2: axi_rdata <= 32'h0000_2000;
                           5'd3: axi_rdata <= 32'h0000_5C90;
                           default: axi_rdata <= 32'd0;
                       endcase
                8'h28, 8'h30: axi_rdata <= 32'd1;         // TX_FRAME, RX_FRAME
                8'h3C: axi_rdata <= scratch;
                default: axi_rdata <= 32'd0;              // STATUS: MDIO idle
            endcase
        end
    end

    // ---- ARP and ping, sharing the transmitter as in the Arty example ----
    arp_responder u_arp (
        .clk(clk), .rst_n(~rst), .enable(~arp_tx_active),
        .rx_tdata(rx_tdata), .rx_tvalid(rx_tvalid), .rx_tlast(rx_tlast),
        .rx_terror(1'b0), .rx_tsof(rx_tsof),
        .tx_tdata(arp_tdata), .tx_tvalid(arp_tvalid), .tx_tready(arp_tready),
        .tx_tlast(arp_tlast), .our_mac(BOARD_MAC), .our_ip(BOARD_IP),
        .arp_reply_sent()
    );

    icmp_echo u_icmp (
        .clk(clk), .rst_n(~rst), .our_mac(BOARD_MAC), .our_ip(BOARD_IP),
        .icmp_rx_data(icmp_data), .icmp_rx_valid(icmp_valid), .icmp_rx_last(icmp_last),
        .icmp_rx_err(icmp_err), .icmp_rx_src_ip(icmp_src_ip), .rx_src_mac(rx_src_mac),
        .tx_data(icmp_tdata), .tx_valid(icmp_tvalid), .tx_last(icmp_tlast),
        .tx_ready(icmp_tready), .tx_start()
    );

    arty_tx_arbiter u_tx_arb (
        .clk(clk), .rst_n(~rst), .arp_tx_active(arp_tx_active),
        .seq_tdata(seq_tdata), .seq_tvalid(seq_tvalid), .seq_tready(seq_tready),
        .seq_tlast(seq_tlast),
        .arp_tdata(arp_tdata), .arp_tvalid(arp_tvalid),
        .arp_tready(arp_tready), .arp_tlast(arp_tlast),
        .icmp_tdata(icmp_tdata), .icmp_tvalid(icmp_tvalid),
        .icmp_tready(icmp_tready), .icmp_tlast(icmp_tlast),
        .stats_tdata(8'd0), .stats_tvalid(1'b0), .stats_tready(), .stats_tlast(1'b0),
        .udp_tdata(fcz_tdata), .udp_tvalid(fcz_tvalid),
        .udp_tready(fcz_tready), .udp_tlast(fcz_tlast),
        .blast_tdata(8'd0), .blast_tvalid(1'b0), .blast_tready(), .blast_tlast(1'b0),
        .m_axis_tdata(tx_tdata), .m_axis_tvalid(tx_tvalid),
        .m_axis_tready(tx_tready), .m_axis_tlast(tx_tlast)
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

    // ---- frames out: a queue of whole frames ----
    // Back-pressure: random, with a frame's last byte usually held for a
    // few clocks (another source may be waiting for the transmitter then).
    // HOLD 1 takes nothing; HOLD 2 takes about one byte in 16, so a reply
    // is still going out while the next requests arrive.
    reg [31:0] lfsr = 32'h2026_1229;
    reg [1:0]  tx_hold = 2'd0;
    always @(posedge clk) begin
        lfsr <= {lfsr[30:0], lfsr[31] ^ lfsr[21] ^ lfsr[1] ^ lfsr[0]};
        tx_tready <= tx_hold == 2'd1 ? 1'b0 :
                     tx_hold == 2'd2 ? lfsr[6:3] == 4'd0 :
                     lfsr[2:1] != 2'b00 && !(tx_tvalid && tx_tlast && lfsr[5:4] != 2'b00);
    end

    // A beat not taken stays as it was until it is taken.
    reg       tx_waiting = 1'b0;
    reg [7:0] tx_held_data;
    reg       tx_held_last;
    integer   last_stalls = 0, rx_tx_overlap = 0, held_frames = 0;
    always @(posedge clk) begin
        if (!rst && tx_waiting &&
            (!tx_tvalid || tx_tdata !== tx_held_data || tx_tlast !== tx_held_last))
            $fatal(1, "a transmit beat changed or left before it was taken");
        tx_waiting   <= !rst && tx_tvalid && !tx_tready;
        tx_held_data <= tx_tdata;
        tx_held_last <= tx_tlast;
        if (tx_tvalid && tx_tlast && !tx_tready && (arp_tvalid || icmp_tvalid || fcz_tvalid))
            last_stalls = last_stalls + 1;
        if (tx_tvalid && tx_tready && rx_tvalid) rx_tx_overlap = rx_tx_overlap + 1;
        if (tx_tvalid && tx_tready && tx_tlast && arp_tx_active) held_frames = held_frames + 1;
    end

    localparam integer MAXB = 2048, MAXF = 8;
    reg [7:0] got [0:MAXF*MAXB-1];
    integer   got_len [0:MAXF-1];
    integer   f_done = 0, f_taken = 0, f_n = 0, fq;
    reg       in_frame = 1'b0;
    always @(posedge clk) begin
        if (tx_tvalid && tx_tready) begin
            fq = f_done % MAXF;
            if (!in_frame) begin
                if (f_done - f_taken >= MAXF) $fatal(1, "frame queue overflow");
                in_frame = 1'b1;
                f_n = 0;
            end
            if (f_n < MAXB) got[fq * MAXB + f_n] = tx_tdata;
            f_n = f_n + 1;
            if (tx_tlast) begin
                in_frame = 1'b0;
                got_len[fq] = f_n;
                f_done = f_done + 1;
            end
        end
    end

    reg [7:0] vec [0:65535];
    integer   vp = 0, k, n, t, m, j, q, nframes = 0, nreplies = 0, bad;
    reg [MAXF-1:0] used;
    reg [1023:0] vec_path;
    reg [7:0] garp [0:41];
    wire [8*4-1:0] link_word = SEQ_LINK ? "up" : "down";

    task wait_frames(input integer count);
        begin
            t = 0;
            while (f_done - f_taken < count && t < 200000) begin @(posedge clk); t = t + 1; end
            if (f_done - f_taken < count)
                $fatal(1, "reply %0d: %0d frames, want %0d", nreplies, f_done - f_taken, count);
        end
    endtask

    // Bytes of queued frame q against the expected frame at vec[p]; returns the count that differ.
    function integer differ(input integer q, input integer p, input integer len, input integer show);
        integer b, d;
        begin
            d = 0;
            if (got_len[q % MAXF] != len) begin
                if (show) $display("  %0d bytes, want %0d", got_len[q % MAXF], len);
                d = len + 1;
            end else begin
                for (b = 0; b < len; b = b + 1)
                    if (got[(q % MAXF) * MAXB + b] !== vec[p + b]) begin
                        if (show && d < 8)
                            $display("  byte %0d: got %02x want %02x", b,
                                     got[(q % MAXF) * MAXB + b], vec[p + b]);
                        d = d + 1;
                    end
            end
            differ = d;
        end
    endfunction

    initial begin
        if (!$value$plusargs("vectors=%s", vec_path)) vec_path = "sim/udp_eth_vectors.hex";
        for (k = 0; k < 65536; k = k + 1) vec[k] = 8'hFF;
        $readmemh(vec_path, vec, 0);
        repeat (10) @(posedge clk);
        #1 rst = 1'b0;
        sample_rst = 1'b0;
        // The sequencer's start-up: with no link, skip its 3 s wait by moving
        // its timer near the end once it starts polling the link.
        if (!SEQ_LINK) begin
            t = 0;
            while (u_seq.state !== 6'd21 && t < 500000) begin @(negedge clk); t = t + 1; end
            if (u_seq.state !== 6'd21) $fatal(1, "the sequencer never polled the link");
            u_seq.wait_cnt = 32'd299_999_000;
        end
        t = 0;
        while (arp_tx_active !== 1'b0 && t < 2000000) begin @(posedge clk); t = t + 1; end
        if (arp_tx_active !== 1'b0)
            $fatal(1, "the sequencer kept the transmitter (link %0s at start-up)", link_word);
        repeat (100) @(posedge clk);
        // With the link up, its gratuitous ARP was the only frame out while
        // it held the transmitter; with the link down, nothing was.
        if (held_frames != (SEQ_LINK ? 1 : 0) || f_done != held_frames)
            $fatal(1, "%0d frames out during start-up, %0d while held", f_done, held_frames);
        if (SEQ_LINK) begin
            for (k = 0; k < 42; k = k + 1) garp[k] = 8'h00;
            for (k = 0; k < 6; k = k + 1) begin
                garp[k]      = 8'hFF;
                garp[6 + k]  = BOARD_MAC[47 - 8*k -: 8];
                garp[22 + k] = BOARD_MAC[47 - 8*k -: 8];
            end
            {garp[12], garp[13]} = 16'h0806;                  // ARP
            {garp[14], garp[15], garp[16], garp[17]} = 32'h0001_0800;
            {garp[18], garp[19], garp[20], garp[21]} = 32'h0604_0001;  // request
            {garp[28], garp[29], garp[30], garp[31]} = BOARD_IP;
            {garp[38], garp[39], garp[40], garp[41]} = BOARD_IP;
            bad = got_len[0] != 42;
            for (k = 0; k < 42 && !bad; k = k + 1) if (got[k] !== garp[k]) bad = 1;
            if (bad) $fatal(1, "the gratuitous ARP differs");
            f_taken = 1;
        end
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
                    wait_frames(1);
                    bad = differ(f_taken, vp + 3, n, 1);
                    if (bad) $fatal(1, "reply %0d: differs", nreplies);
                    f_taken = f_taken + 1;
                    nreplies = nreplies + 1;
                    vp = vp + 3 + n;
                end
                8'h03: begin
                    repeat (5000) @(posedge clk);
                    if (f_done != f_taken || in_frame) $fatal(1, "an unexpected frame");
                    vp = vp + 1;
                end
                8'h04: begin
                    // SET m, then m frames (len[2] data each) in any order.
                    m = vec[vp+1];
                    vp = vp + 2;
                    wait_frames(m);
                    used = 0;
                    for (j = 0; j < m; j = j + 1) begin
                        n = {vec[vp], vec[vp+1]};
                        bad = 1;
                        for (q = 0; q < m && bad; q = q + 1)
                            if (!used[q] && differ(f_taken + q, vp + 2, n, 0) == 0) begin
                                used[q] = 1'b1;
                                bad = 0;
                            end
                        if (bad) $fatal(1, "reply %0d: frame %0d of the set did not come",
                                        nreplies, j);
                        nreplies = nreplies + 1;
                        vp = vp + 2 + n;
                    end
                    f_taken = f_taken + m;
                end
                8'h05: begin
                    // Release only once the last request's reply is ready
                    // too, so every held reply competes for the arbiter.
                    if (vec[vp+1] == 8'd0) repeat (3000) @(posedge clk);
                    tx_hold = vec[vp+1][1:0];
                    vp = vp + 2;
                end
                default: $fatal(1, "bad vector record %02x at %0d", vec[vp], vp);
            endcase
        end
        // The handoff cases must really have happened.
        if (last_stalls == 0) $fatal(1, "no last byte was held while another source waited");
        if (rx_tx_overlap == 0) $fatal(1, "no frame arrived while a reply went out");
        $display("PASS: fcapz_udp_eth link %0s at start-up, %0d frames in, %0d replies checked, %0d held last bytes with a source waiting, %0d bytes out during a frame in",
                 link_word, nframes, nreplies, last_stalls, rx_tx_overlap);
        $finish;
    end

    initial begin
        #100_000_000;
        $fatal(1, "timeout");
    end
endmodule
