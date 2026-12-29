// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Wraps one UDP payload in Ethernet II, IPv4 and UDP headers.
//
// Takes the reply stream of fcapz_udp_reg_iface (s_*: payload bytes plus
// s_len, s_sum and the destination, all valid from the first byte to the last)
// and sends an 8-bit AXI-Stream frame for a MAC: 14 bytes of Ethernet header,
// 20 of IPv4 (version 4, IHL 5, DF, TTL 64, identification counting frames)
// and 8 of UDP with a valid checksum, then the payload.  The MAC adds the
// preamble, padding, FCS and inter-frame gap.
//
// The payload is passed through with its own back-pressure, so the frame has
// no gaps when the source has none.  The headers are computed in two clocks
// after s_valid rises; s_sum is the payload's ones' complement sum, folded to
// 16 bits.
//
// Verilog-2001, vendor-agnostic.

module fcapz_udp_tx_frame (
    input  wire        clk,
    input  wire        rst,

    input  wire [47:0] our_mac,
    input  wire [31:0] our_ip,
    input  wire [15:0] our_port,

    input  wire [7:0]  s_data,
    input  wire        s_valid,
    output wire        s_ready,
    input  wire        s_last,
    input  wire [15:0] s_len,
    input  wire [15:0] s_sum,
    input  wire [47:0] s_dst_mac,
    input  wire [31:0] s_dst_ip,
    input  wire [15:0] s_dst_port,

    output wire [7:0]  m_tdata,
    output wire        m_tvalid,
    input  wire        m_tready,
    output wire        m_tlast
);

    localparam [1:0] F_IDLE = 2'd0, F_SUM = 2'd1, F_HDR = 2'd2, F_PAY = 2'd3;

    function [15:0] fold16;
        input [31:0] x;
        reg [16:0] t;
        reg [16:0] t2;
        begin
            t = {1'b0, x[15:0]} + {1'b0, x[31:16]};
            t2 = {1'b0, t[15:0]} + {16'd0, t[16]};
            fold16 = t2[15:0];
        end
    endfunction

    reg [1:0]  state;
    reg [5:0]  idx;
    reg [15:0] ip_id;
    reg [47:0] dst_mac;
    reg [31:0] dst_ip;
    reg [15:0] dst_port, ip_total, udp_len;
    reg [31:0] ip_acc, udp_acc;
    reg [15:0] ip_csum, udp_csum;

    wire [15:0] udp_fold = fold16(udp_acc);
    wire [15:0] udp_cs_n = ~udp_fold;

    always @(posedge clk) begin
        if (rst) begin
            state <= F_IDLE;
            ip_id <= 16'd0;
            idx   <= 6'd0;
        end else begin
            case (state)
                F_IDLE:
                    if (s_valid) begin
                        dst_mac  <= s_dst_mac;
                        dst_ip   <= s_dst_ip;
                        dst_port <= s_dst_port;
                        ip_total <= s_len + 16'd28;
                        udp_len  <= s_len + 16'd8;
                        // IPv4 header words: 4500, total, id, 4000, 4011, the IPs.
                        ip_acc   <= 32'h0000_4500 + {16'd0, s_len} + 32'd28 + {16'd0, ip_id} +
                                    32'h0000_4000 + 32'h0000_4011 +
                                    {16'd0, our_ip[31:16]} + {16'd0, our_ip[15:0]} +
                                    {16'd0, s_dst_ip[31:16]} + {16'd0, s_dst_ip[15:0]};
                        // Pseudo-header (IPs, protocol 17, UDP length), UDP
                        // header (ports, length, checksum 0) and the payload.
                        udp_acc  <= {16'd0, our_ip[31:16]} + {16'd0, our_ip[15:0]} +
                                    {16'd0, s_dst_ip[31:16]} + {16'd0, s_dst_ip[15:0]} +
                                    32'd17 + {15'd0, s_len, 1'b0} + 32'd16 +
                                    {16'd0, our_port} + {16'd0, s_dst_port} +
                                    {16'd0, s_sum};
                        state    <= F_SUM;
                    end
                F_SUM: begin
                    ip_csum  <= ~fold16(ip_acc);
                    // A computed checksum of zero is sent as all ones.
                    udp_csum <= (udp_cs_n == 16'd0) ? 16'hFFFF : udp_cs_n;
                    idx      <= 6'd0;
                    state    <= F_HDR;
                end
                F_HDR:
                    if (m_tready) begin
                        idx <= idx + 6'd1;
                        if (idx == 6'd41)
                            state <= F_PAY;
                    end
                default:  // F_PAY
                    if (s_valid && m_tready && s_last) begin
                        ip_id <= ip_id + 16'd1;
                        state <= F_IDLE;
                    end
            endcase
        end
    end

    reg [7:0] hdr_byte;
    always @(*) begin
        case (idx)
            6'd0:  hdr_byte = dst_mac[47:40];
            6'd1:  hdr_byte = dst_mac[39:32];
            6'd2:  hdr_byte = dst_mac[31:24];
            6'd3:  hdr_byte = dst_mac[23:16];
            6'd4:  hdr_byte = dst_mac[15:8];
            6'd5:  hdr_byte = dst_mac[7:0];
            6'd6:  hdr_byte = our_mac[47:40];
            6'd7:  hdr_byte = our_mac[39:32];
            6'd8:  hdr_byte = our_mac[31:24];
            6'd9:  hdr_byte = our_mac[23:16];
            6'd10: hdr_byte = our_mac[15:8];
            6'd11: hdr_byte = our_mac[7:0];
            6'd12: hdr_byte = 8'h08;           // EtherType IPv4
            6'd13: hdr_byte = 8'h00;
            6'd14: hdr_byte = 8'h45;           // version 4, IHL 5
            6'd15: hdr_byte = 8'h00;
            6'd16: hdr_byte = ip_total[15:8];
            6'd17: hdr_byte = ip_total[7:0];
            6'd18: hdr_byte = ip_id[15:8];
            6'd19: hdr_byte = ip_id[7:0];
            6'd20: hdr_byte = 8'h40;           // DF
            6'd21: hdr_byte = 8'h00;
            6'd22: hdr_byte = 8'h40;           // TTL 64
            6'd23: hdr_byte = 8'h11;           // UDP
            6'd24: hdr_byte = ip_csum[15:8];
            6'd25: hdr_byte = ip_csum[7:0];
            6'd26: hdr_byte = our_ip[31:24];
            6'd27: hdr_byte = our_ip[23:16];
            6'd28: hdr_byte = our_ip[15:8];
            6'd29: hdr_byte = our_ip[7:0];
            6'd30: hdr_byte = dst_ip[31:24];
            6'd31: hdr_byte = dst_ip[23:16];
            6'd32: hdr_byte = dst_ip[15:8];
            6'd33: hdr_byte = dst_ip[7:0];
            6'd34: hdr_byte = our_port[15:8];
            6'd35: hdr_byte = our_port[7:0];
            6'd36: hdr_byte = dst_port[15:8];
            6'd37: hdr_byte = dst_port[7:0];
            6'd38: hdr_byte = udp_len[15:8];
            6'd39: hdr_byte = udp_len[7:0];
            6'd40: hdr_byte = udp_csum[15:8];
            default: hdr_byte = udp_csum[7:0];
        endcase
    end

    assign m_tdata  = (state == F_PAY) ? s_data : hdr_byte;
    assign m_tvalid = (state == F_HDR) || (state == F_PAY && s_valid);
    assign m_tlast  = (state == F_PAY) && s_last;
    assign s_ready  = (state == F_PAY) && m_tready;

endmodule
