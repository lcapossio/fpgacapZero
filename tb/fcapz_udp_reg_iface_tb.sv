// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// fcapz_udp_reg_iface against vectors from tb/gen_udp_reg_vectors.py, whose
// expected replies come from the Python reference responder.
//
// The register model presents a read's data only in the clock RD_WAIT after
// reg_rd_en, so a wrong read latency fails.  Receive bytes come with random
// gaps; the reply sees random back-pressure, and must hold its byte, its last
// flag and its length, sum and destination while it waits.  Requests sent
// without waiting are answered in order; the monitor queues their replies.

module fcapz_udp_reg_iface_tb;
    parameter RD_WAIT = 2;
    parameter WINDOW = 4;
    parameter PACKED_EN = 1;
    parameter BATCH_EN = 1;
    parameter STREAM_EN = 1;
    localparam [31:0] FORCED_CYCLE_COUNT = 32'h89AB_CDEF;
    localparam integer SESSION_TIMEOUT = 50000;

    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;

    reg  [7:0]  rx_data = 8'd0;
    reg         rx_valid = 1'b0, rx_last = 1'b0, rx_err = 1'b0, rx_bcast = 1'b0;
    reg  [47:0] rx_src_mac = 48'd0;
    reg  [31:0] rx_src_ip = 32'd0;
    reg  [15:0] rx_src_port = 16'd0, rx_dst_port = 16'd0, rx_udp_length = 16'd0;
    wire [7:0]  tx_data;
    wire        tx_valid, tx_last;
    reg         tx_ready = 1'b0;
    wire [15:0] tx_len, tx_sum, tx_dst_port;
    wire [47:0] tx_dst_mac;
    wire [31:0] tx_dst_ip;
    wire        reg_wr_en, reg_rd_en;
    wire [15:0] reg_addr;
    wire [31:0] reg_wdata;
    reg  [31:0] reg_rdata = 32'd0;
    wire        session_active, rx_good;

    fcapz_udp_reg_iface #(
        .RD_WAIT(RD_WAIT), .SESSION_TIMEOUT(SESSION_TIMEOUT), .WINDOW(WINDOW),
        .PACKED_EN(PACKED_EN), .BATCH_EN(BATCH_EN), .STREAM_EN(STREAM_EN)
    ) dut (
        .clk(clk), .rst(rst),
        .rx_data(rx_data), .rx_valid(rx_valid), .rx_last(rx_last), .rx_err(rx_err),
        .rx_bcast(rx_bcast), .rx_src_mac(rx_src_mac), .rx_src_ip(rx_src_ip),
        .rx_src_port(rx_src_port), .rx_dst_port(rx_dst_port),
        .rx_udp_length(rx_udp_length),
        .tx_data(tx_data), .tx_valid(tx_valid), .tx_ready(tx_ready), .tx_last(tx_last),
        .tx_len(tx_len), .tx_sum(tx_sum), .tx_dst_mac(tx_dst_mac), .tx_dst_ip(tx_dst_ip),
        .tx_dst_port(tx_dst_port),
        .reg_wr_en(reg_wr_en), .reg_rd_en(reg_rd_en), .reg_addr(reg_addr),
        .reg_wdata(reg_wdata), .reg_rdata(reg_rdata),
        .session_active(session_active), .rx_good(rx_good)
    );

    initial force dut.cycle_cnt = FORCED_CYCLE_COUNT;

    integer errors = 0;
    task fail(input [8*96-1:0] what);
        begin
            errors = errors + 1;
            $display("[%0t] FAIL: %0s", $time, what);
            if (errors > 20) $fatal(1, "too many failures");
        end
    endtask

    // ---- random source ----
    reg [31:0] lfsr = 32'hACE1_2026;
    always @(posedge clk) lfsr <= {lfsr[30:0], lfsr[31] ^ lfsr[21] ^ lfsr[1] ^ lfsr[0]};

    // A reply's destination words never change while the transmitter reads
    // them (T_META): a replay rewrites the MAC words of its slot.  Words 376
    // to 379 only: slot 0's words from 384 up are the scratch areas.
    always @(posedge clk)
        if (!rst && dut.ram_we && dut.tstate == 2'd1 && !dut.t_scr && !dut.t_ext &&
            dut.ram_waddr[12:9] == {1'b0, dut.t_idx & dut.WMASK} &&
            dut.ram_waddr[8:0] >= 9'd376 && dut.ram_waddr[8:0] <= 9'd379)
            fail("reply destination rewritten while being read");

    // A stream buffer is never written while the transmitter sends from it.
    always @(posedge clk)
        if (!rst && dut.ram_we && dut.tstate != 2'd0 && dut.t_ext &&
            dut.ram_waddr >= dut.EXT_BASE &&
            ((dut.ram_waddr - dut.EXT_BASE) >> 9) == {12'd0, dut.t_idx[0]})
            fail("stream buffer written while being sent");

    // ---- register model ----
    reg [31:0] mem [0:16383];
    integer i;
    initial for (i = 0; i < 16384; i = i + 1) mem[i] = i * 32'h9E3779B1 + 32'h12345;

    integer wr_count = 0, rd_count = 0;
    reg [RD_WAIT:0] rd_pipe = 0;
    reg [31:0] rd_value;
    reg [15:0] rd_addr_held;
    always @(posedge clk) begin
        rd_pipe <= {rd_pipe[RD_WAIT-1:0], reg_rd_en};
        if (reg_wr_en && reg_rd_en) fail("read and write in the same clock");
        if (reg_wr_en) begin
            mem[reg_addr[15:2]] <= reg_wdata;
            wr_count = wr_count + 1;
        end
        if (reg_rd_en) begin
            if (rd_pipe[RD_WAIT-1:0] != 0) fail("read issued before the last one was sampled");
            rd_value     <= mem[reg_addr[15:2]] ^ {reg_addr[1:0], 30'd0};
            rd_addr_held <= reg_addr;
            rd_count = rd_count + 1;
        end else if (rd_pipe[RD_WAIT-1:0] != 0 && reg_addr != rd_addr_held) begin
            fail("reg_addr changed during a read");
        end
    end
    // Data only in the clock RD_WAIT after reg_rd_en; garbage otherwise.
    always @(*) reg_rdata = rd_pipe[RD_WAIT-1] ? rd_value : (lfsr ^ 32'hBAD0_0BAD);

    // ---- reply monitor: a queue of whole replies ----
    localparam integer MAXB = 2048, MAXQ = 16;
    reg [7:0]  repq [0:MAXQ*MAXB-1];
    integer    rq_n [0:MAXQ-1];
    reg [15:0] rq_len [0:MAXQ-1], rq_sum [0:MAXQ-1], rq_dport [0:MAXQ-1];
    reg [31:0] rq_dip [0:MAXQ-1];
    reg [47:0] rq_dmac [0:MAXQ-1];
    integer    rep_done = 0, rep_taken = 0, rep_n = 0;
    reg        in_rep = 1'b0;
    reg [15:0] cur_len, cur_sum, cur_dport;
    reg [31:0] cur_dip;
    reg [47:0] cur_dmac;
    reg        tx_backpressure = 1'b1;
    reg        tx_hold = 1'b0;          // STALL record: no tx_ready at all
    reg        held = 1'b0;
    reg [7:0]  held_data;
    reg        held_last;
    integer    qs;

    always @(posedge clk) begin
        tx_ready <= tx_hold ? 1'b0 : tx_backpressure ? (lfsr[3:2] != 2'b00) : 1'b1;
        if (held && !rst && (!tx_valid || tx_data !== held_data || tx_last !== held_last))
            fail("reply byte changed while waiting for tx_ready");
        held      <= tx_valid && !tx_ready && !rst;
        held_data <= tx_data;
        held_last <= tx_last;
        if (tx_valid && in_rep &&
            (tx_len !== cur_len || tx_sum !== cur_sum || tx_dst_ip !== cur_dip ||
             tx_dst_port !== cur_dport || tx_dst_mac !== cur_dmac))
            fail("tx_len, tx_sum or tx_dst changed during a reply");
        if (tx_valid && tx_ready) begin
            qs = rep_done % MAXQ;
            if (!in_rep) begin
                if (rep_done - rep_taken >= MAXQ) fail("reply queue overflow");
                in_rep <= 1'b1;
                rep_n = 0;
                cur_len <= tx_len; cur_sum <= tx_sum; cur_dip <= tx_dst_ip;
                cur_dport <= tx_dst_port; cur_dmac <= tx_dst_mac;
                rq_len[qs] <= tx_len; rq_sum[qs] <= tx_sum; rq_dip[qs] <= tx_dst_ip;
                rq_dport[qs] <= tx_dst_port; rq_dmac[qs] <= tx_dst_mac;
            end
            if (rep_n < MAXB) repq[qs * MAXB + rep_n] = tx_data;
            rep_n = rep_n + 1;
            if (tx_last) begin
                in_rep <= 1'b0;
                rq_n[qs] = rep_n;
                rep_done = rep_done + 1;
            end
        end
        if (rst) in_rep <= 1'b0;    // a reset cuts a reply short: forget it
    end

    // ---- RESET_DURING: a reset that lands part way through a request ----
    // Armed by its record, it fires rst_in clocks after the next datagram's
    // first byte, while the next records run.  What the interrupted request
    // did on the register bus is unknown, so the counts start again when the
    // reset ends.
    reg        rst_armed = 1'b0, rst_counting = 1'b0;
    integer    rst_in = 0, mid_resets = 0;
    initial forever begin
        @(posedge clk);
        if (rst_armed && rx_valid) rst_counting = 1'b1;
        if (rst_counting) begin
            if (rst_in == 0) begin
                rst_armed = 1'b0;
                rst_counting = 1'b0;
                #1 rst = 1'b1;
                repeat (3) @(posedge clk);
                #1 rst = 1'b0;
                wr_count = 0;
                rd_count = 0;
                mid_resets = mid_resets + 1;
            end else begin
                rst_in = rst_in - 1;
            end
        end
    end

    // ---- vectors ----
    reg [7:0] vec [0:(1<<18)-1];
    initial for (i = 0; i < (1<<18); i = i + 1) vec[i] = 8'hFF;
    integer vp = 0;
    reg [1023:0] vec_path;

    function [15:0] v16(input integer p);
        v16 = {vec[p], vec[p+1]};
    endfunction

    // Endpoint byte: bits 3:0 pick the IP and port, the whole byte the MAC.
    function [31:0] ep_ip(input integer ep);
        ep_ip = 32'hC0A8_8901 + (ep % 16);                // 192.168.137.(1+ep)
    endfunction
    function [15:0] ep_port(input integer ep);
        ep_port = 16'd50000 + (ep % 16);
    endfunction
    function [47:0] ep_mac(input integer ep);
        ep_mac = 48'h02_00_00_00_10_00 + ep;
    endfunction
    task set_endpoint(input integer ep);
        begin
            rx_src_mac  = ep_mac(ep);
            rx_src_ip   = ep_ip(ep);
            rx_src_port = ep_port(ep);
        end
    endtask

    task wait_idle;
        begin
            while (dut.state != 0 || dut.tstate != 0 || dut.rq_cnt != 0 ||
                   dut.desc_cnt != 0 || dut.rx_cmt || in_rep) @(posedge clk);
            repeat (3) @(posedge clk);
        end
    endtask

    task send_req;
        integer ep, opts, len, k, gap;
        begin
            ep   = vec[vp+1];
            opts = vec[vp+2];
            len  = v16(vp+7);
            if (!opts[2]) wait_idle;
            // opts[3]: the first byte on the clock right after the last
            // datagram's last byte (that one's commit clock).
            if (!opts[3]) @(posedge clk) #1;
            set_endpoint(ep);
            rx_dst_port   = v16(vp+3);
            rx_udp_length = v16(vp+5);
            for (k = 0; k < len; k = k + 1) begin
                // net_rx delivers a byte every 8 clocks at 100 Mbit/s; vary it.
                gap = (k == 0 && opts[3]) ? 0 : lfsr[2:0];
                rx_valid = 1'b0;
                repeat (gap) begin
                    rx_err   = lfsr[5];  // must only matter with rx_last
                    rx_bcast = lfsr[6];
                    @(posedge clk) #1;
                end
                rx_data  = vec[vp+9+k];
                rx_valid = 1'b1;
                rx_last  = (k == len - 1);
                rx_err   = rx_last ? opts[0] : lfsr[7];
                rx_bcast = rx_last ? opts[1] : lfsr[8];
                @(posedge clk) #1;
            end
            rx_valid = 1'b0;
            rx_last  = 1'b0;
            vp = vp + 9 + len;
        end
    endtask

    task check_reply;
        integer ep, len, sum, k, t, q;
        begin
            ep  = vec[vp+1];
            len = v16(vp+2);
            sum = v16(vp+4);
            t = 0;
            while (rep_done == rep_taken && t < 400000) begin @(posedge clk); t = t + 1; end
            if (rep_done == rep_taken) begin
                fail("expected a reply, none came");
            end else begin
                q = rep_taken % MAXQ;
                if (rq_n[q] != len) begin
                    $display("  got %0d bytes, want %0d", rq_n[q], len);
                    fail("reply length");
                end else begin
                    t = 0;
                    for (k = 0; k < len; k = k + 1)
                        if (repq[q * MAXB + k] !== vec[vp+6+k]) begin
                            if (t < 8)
                                $display("  byte %0d: got %02x want %02x", k,
                                         repq[q * MAXB + k], vec[vp+6+k]);
                            t = t + 1;
                        end
                    if (t) fail("reply bytes");
                end
                if (rq_len[q] != len) fail("tx_len");
                if (rq_sum[q] != sum) begin
                    $display("  tx_sum %04x want %04x", rq_sum[q], sum);
                    fail("tx_sum");
                end
                if (rq_dip[q] != ep_ip(ep) || rq_dport[q] != ep_port(ep) ||
                    rq_dmac[q] != ep_mac(ep)) begin
                    $display("  sent to %h %h:%0d, want endpoint %02x", rq_dmac[q],
                             rq_dip[q], rq_dport[q], ep);
                    fail("reply destination");
                end
                rep_taken = rep_taken + 1;
            end
            vp = vp + 6 + len;
        end
    endtask

    integer step = 0, nreq = 0, nrep = 0, last_errors = 0;
    initial begin
        if (!$value$plusargs("vectors=%s", vec_path)) vec_path = "sim/udp_reg_vectors.hex";
        $readmemh(vec_path, vec, 0);
        repeat (5) @(posedge clk);
        #1 rst = 1'b0;
        repeat (5) @(posedge clk);
        while (vec[vp] !== 8'hFF) begin
            step = step + 1;
            case (vec[vp])
                8'h01: begin send_req; nreq = nreq + 1; end
                8'h02: begin check_reply; nrep = nrep + 1; end
                8'h03: begin
                    repeat (4000) @(posedge clk);
                    if (rep_done != rep_taken || in_rep) begin
                        fail("unexpected reply");
                        rep_taken = rep_done;
                    end
                    vp = vp + 1;
                end
                8'h04: begin
                    wait_idle;
                    if (wr_count != v16(vp+1) || rd_count != v16(vp+3)) begin
                        $display("  writes %0d want %0d, reads %0d want %0d",
                                 wr_count, v16(vp+1), rd_count, v16(vp+3));
                        fail("register-bus activity");
                    end
                    wr_count = 0;
                    rd_count = 0;
                    vp = vp + 5;
                end
                8'h05: begin
                    repeat ({vec[vp+1], vec[vp+2], vec[vp+3], vec[vp+4]}) @(posedge clk);
                    vp = vp + 5;
                end
                8'h07: begin
                    tx_hold = vec[vp+1][0];
                    vp = vp + 2;
                end
                8'h08: begin
                    rst_in = {vec[vp+1], vec[vp+2], vec[vp+3], vec[vp+4]};
                    rst_armed = 1'b1;
                    vp = vp + 5;
                end
                8'h06: begin
                    @(posedge clk) #1 rst = 1'b1;
                    repeat (3) @(posedge clk);
                    #1 rst = 1'b0;
                    @(posedge clk);
                    vp = vp + 1;
                end
                default: begin
                    $fatal(1, "bad vector record %02x at %0d", vec[vp], vp);
                end
            endcase
            if (errors != last_errors) $display("  (at step %0d, record offset %0d)", step, vp);
            last_errors = errors;
        end
        if (rst_armed) fail("a RESET_DURING never fired");
        if (errors == 0)
            $display("PASS: fcapz_udp_reg_iface RD_WAIT=%0d WINDOW=%0d, %0d requests, %0d replies, %0d mid-request resets",
                     RD_WAIT, WINDOW, nreq, nrep, mid_resets);
        else
            $fatal(1, "FAIL: %0d errors", errors);
        $finish;
    end

    initial begin
        #200_000_000;
        $fatal(1, "FAIL: timeout");
    end
endmodule
