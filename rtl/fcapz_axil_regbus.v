// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// AXI4 slave -> fpgacapZero register-bus ("jtag_*" seam) bridge.
//
// Replaces the BSCAN/JTAG front end (jtag_reg_iface / jtag_pipe_iface) with an
// AXI slave so the same fcapz_ela / fcapz_eio cores can be attached behind an AXI
// interconnect at their own base address. The register map is unchanged: the AXI
// byte address maps 1:1 to the core register offset (s_axi_*addr[ADDR_W-1:0] ->
// reg_addr).
//
// Reads (control AND bulk sample readback):
//   * Writes stay single-beat (AXI4-Lite style; awlen is not consumed -- the core
//     register file is written one word at a time and the data window is
//     read-only).
//   * Reads honour AR bursts (P1). AWLEN/ARLEN are 8-bit (AXI4, up to 256 beats).
//     A read of ARLEN+1 beats walks consecutive word addresses araddr, araddr+4,
//     ... issuing one reg_rd_en per beat and returning each reg_rdata as an R
//     beat, RLAST on the last. ARLEN=0 is exactly the old single-beat read, so a
//     control-register read and a bulk data-window burst share one FSM. INCR /
//     4-byte beats are assumed (ARSIZE/ARBURST are not decoded); the host's
//     burst_read issues exactly that.
//
// Seam read latency (unchanged): reg_rd_en pulses one cycle; this bridge captures
// reg_rdata two cycles later. Control registers present reg_rdata one cycle after
// reg_rd_en and hold it; the sample data window (addr >= ADDR_DATA_BASE) runs a
// BRAM->datawin_reply_q pipeline that presents reg_rdata two cycles after
// reg_rd_en. Capturing at the later, common instant serves both, so a burst that
// walks control regs and one that walks the data window are both correct. Each
// beat re-pulses reg_rd_en and waits the two cycles (rready-safe, not pipelined).
// EXTRA_RD_WAIT=1 captures one cycle later, for a core built with
// SEAM_RD_PIPE=1 (fcapz_ela), whose data window answers three cycles after
// reg_rd_en; control registers hold their value, so they still read correctly.
//
// A single seam is shared: read and write are serialized here. A cooperating
// single-threaded host (one reg access at a time) never overlaps them; if a
// master does present both, writes are serviced first, then the read.
//
// Burst contract (cooperative, unbounded): the slave walks ARLEN+1 beats by
// araddr+4 per beat with NO check that the burst stays in the data window, in one
// segment, or under the 4 KB AXI boundary -- the host's read_block enforces those
// splits and requests only capture_len samples. Trusted single-master bring-up;
// a hardened aperture (range/4 KB guards, SLVERR) is deferred to the P3 DMA slave.
// Each beat waits the seam's N+2 latency (not pipelined) -- rready-safe; see
// docs/specs/axi_slave_attach.md "Burst contract & limits".
//
// The register seam only supports full 32-bit writes. REQUIRE_FULL_STRB=1
// returns SLVERR for any WSTRB other than 4'b1111 without writing the register.
// With REQUIRE_FULL_STRB=0, the full word is written regardless of WSTRB.
// REQUIRE_ALIGNED=1 returns SLVERR, without accessing a register, for a write or
// for every beat of a read whose address is not word aligned. With
// REQUIRE_ALIGNED=0 the core sees the address as given.
// REJECT_DATA_READS=1 returns SLVERR, without accessing a register, for a read
// that starts in the DATA window (0x0100 up to the lock words at 0xFFF4), for a
// core whose samples are on a separate port. Its control window would read 0,
// which a host cannot tell from samples.

module fcapz_axil_regbus #(
    parameter ADDR_W = 16,      // core register-offset width (byte address, 1:1)
    parameter EXTRA_RD_WAIT = 0, // 1 = capture reg_rdata three cycles after reg_rd_en
    parameter REQUIRE_FULL_STRB = 0, // reject unsupported partial register writes
    parameter REQUIRE_ALIGNED = 0,   // reject addresses that are not word aligned
    parameter REG_RESET_EN = 0,     // complete transactions invalidated by reg_rst with SLVERR
    parameter REJECT_DATA_READS = 0 // reject reads of the DATA window
) (
    input  wire              axi_clk,
    input  wire              axi_rst,      // active-high, synchronous release upstream

    // ---- AXI4 slave (Lite-style writes, burst-capable reads) ----
    input  wire [ADDR_W-1:0] s_axi_awaddr,
    input  wire              s_axi_awvalid,
    output reg               s_axi_awready,
    input  wire [31:0]       s_axi_wdata,
    input  wire [3:0]        s_axi_wstrb,   // word-only regs; optionally require all lanes
    input  wire              s_axi_wvalid,
    output reg               s_axi_wready,
    output reg  [1:0]        s_axi_bresp,
    output reg               s_axi_bvalid,
    input  wire              s_axi_bready,
    input  wire [ADDR_W-1:0] s_axi_araddr,
    input  wire [7:0]        s_axi_arlen,   // read burst length - 1 (INCR, 4-byte beats)
    input  wire              s_axi_arvalid,
    output reg               s_axi_arready,
    output reg  [31:0]       s_axi_rdata,
    output reg  [1:0]        s_axi_rresp,
    output reg               s_axi_rlast,   // last beat of the read burst
    output reg               s_axi_rvalid,
    input  wire              s_axi_rready,

    // ---- Register-bus seam (drives fcapz_ela / fcapz_eio jtag_* ports) ----
    output reg               reg_wr_en,
    output reg               reg_rd_en,
    output reg  [15:0]       reg_addr,
    output reg  [31:0]       reg_wdata,
    input  wire [31:0]       reg_rdata,
    input  wire              reg_rst       // register seam reset independent of axi_rst
);

    localparam RESP_OKAY = 2'b00;
    localparam RESP_SLVERR = 2'b10;

    localparam [3:0] S_IDLE  = 4'd0,
                     S_WR    = 4'd1,   // reg_wr_en pulse cycle
                     S_WRESP = 4'd2,   // hold BVALID until BREADY
                     S_RD    = 4'd3,   // reg_rd_en pulse cycle (per beat)
                     S_RWAIT = 4'd4,   // datawin pipeline cycle (reg_rdata N+2)
                     S_RCAP  = 4'd5,   // reg_rdata valid; capture it into the R beat
                     S_RRESP = 4'd6,   // hold RVALID until RREADY; then next beat or done
                     S_RWAIT2 = 4'd7,  // EXTRA_RD_WAIT only: one more cycle (reg_rdata N+3)
                     S_RESET = 4'd8;

    reg [3:0]  state;
    reg        aw_seen, w_seen, ar_seen;
    reg        write_aborted, read_aborted;
    reg [15:0] awaddr_l, araddr_l;
    reg [31:0] wdata_l;
    reg        wstrb_ok;
    reg [7:0]  arlen_l;      // latched burst length - 1
    reg [8:0]  beat_cnt;     // 0..arlen_l (9-bit so the ==arlen_l terminal fits)
    reg [15:0] rd_addr;      // current beat's byte address (araddr_l + beat_cnt*4)

    wire reg_resetting = REG_RESET_EN && reg_rst;
    wire write_ok = (!REQUIRE_FULL_STRB || wstrb_ok) &&
                    (!REQUIRE_ALIGNED || awaddr_l[1:0] == 2'b00) &&
                    !write_aborted && !reg_resetting;
    wire data_read = (araddr_l >= 16'h0100) && (araddr_l < 16'hFFF4);
    wire read_ok = (!REQUIRE_ALIGNED || araddr_l[1:0] == 2'b00) &&
                   (!REJECT_DATA_READS || !data_read) &&
                   !read_aborted && !reg_resetting;

    wire [15:0] awaddr, araddr;
    generate
        if (ADDR_W < 16) begin : g_extend_addr
            assign awaddr = {{(16-ADDR_W){1'b0}}, s_axi_awaddr};
            assign araddr = {{(16-ADDR_W){1'b0}}, s_axi_araddr};
        end else begin : g_slice_addr
            assign awaddr = s_axi_awaddr[15:0];
            assign araddr = s_axi_araddr[15:0];
        end
    endgenerate

    always @(posedge axi_clk or posedge axi_rst) begin
        if (axi_rst) begin
            state         <= S_RESET;
            s_axi_awready <= 1'b0;
            s_axi_wready  <= 1'b0;
            s_axi_arready <= 1'b0;
            s_axi_bvalid  <= 1'b0;
            s_axi_bresp   <= RESP_OKAY;
            s_axi_rvalid  <= 1'b0;
            s_axi_rresp   <= RESP_OKAY;
            s_axi_rlast   <= 1'b0;
            s_axi_rdata   <= 32'h0;
            reg_wr_en     <= 1'b0;
            reg_rd_en     <= 1'b0;
            reg_addr      <= 16'h0;
            reg_wdata     <= 32'h0;
            aw_seen       <= 1'b0;
            w_seen        <= 1'b0;
            ar_seen       <= 1'b0;
            write_aborted <= 1'b0;
            read_aborted  <= 1'b0;
            awaddr_l      <= 16'h0;
            araddr_l      <= 16'h0;
            wdata_l       <= 32'h0;
            wstrb_ok      <= 1'b0;
            arlen_l       <= 8'h0;
            beat_cnt      <= 9'h0;
            rd_addr       <= 16'h0;
        end else begin
            reg_wr_en <= 1'b0;
            reg_rd_en <= 1'b0;
            // Keep both halves of any accepted write and the pending read
            // across a seam reset. Responses already offered stay stable.
            if (reg_resetting) begin
                if (aw_seen || w_seen || (s_axi_awready && s_axi_awvalid) ||
                    (s_axi_wready && s_axi_wvalid))
                    write_aborted <= 1'b1;
                if (ar_seen || (s_axi_arready && s_axi_arvalid))
                    read_aborted <= 1'b1;
            end
            case (state)
                S_RESET: begin
                    // Advertise empty slots once the local reset has cleared.
                    s_axi_awready <= 1'b1;
                    s_axi_wready  <= 1'b1;
                    s_axi_arready <= 1'b1;
                    state         <= S_IDLE;
                end

                S_IDLE: begin
                    // Accept each channel independently; latch as it handshakes.
                    if (s_axi_awready && s_axi_awvalid) begin
                        awaddr_l      <= awaddr;
                        s_axi_awready <= 1'b0;
                        aw_seen       <= 1'b1;
                    end
                    if (s_axi_wready && s_axi_wvalid) begin
                        wdata_l      <= s_axi_wdata;
                        wstrb_ok     <= s_axi_wstrb == 4'hF;
                        s_axi_wready <= 1'b0;
                        w_seen       <= 1'b1;
                    end
                    if (s_axi_arready && s_axi_arvalid) begin
                        araddr_l      <= araddr;
                        arlen_l       <= s_axi_arlen;
                        s_axi_arready <= 1'b0;
                        ar_seen       <= 1'b1;
                    end
                    // Dispatch from registered flags (addr/data already stable).
                    // Writes take priority over a concurrent read.
                    if (aw_seen && w_seen) begin
                        reg_addr      <= awaddr_l;
                        reg_wdata     <= wdata_l;
                        reg_wr_en     <= write_ok;
                        s_axi_arready <= 1'b0;   // no new reads mid-write
                        state         <= S_WR;
                    end else if (ar_seen) begin
                        reg_addr      <= araddr_l;
                        reg_rd_en     <= read_ok;
                        rd_addr       <= araddr_l;
                        beat_cnt      <= 9'h0;
                        s_axi_awready <= 1'b0;   // no new writes mid-read
                        s_axi_wready  <= 1'b0;
                        state         <= S_RD;
                    end
                end

                S_WR: begin
                    // A qualified reg_wr_en commits on this edge.
                    s_axi_bvalid <= 1'b1;
                    s_axi_bresp  <= write_ok ? RESP_OKAY : RESP_SLVERR;
                    state        <= S_WRESP;
                end

                S_WRESP: begin
                    if (s_axi_bready) begin
                        s_axi_bvalid  <= 1'b0;
                        aw_seen       <= 1'b0;
                        w_seen        <= 1'b0;
                        write_aborted <= 1'b0;
                        s_axi_awready <= 1'b1;   // slot just freed
                        s_axi_wready  <= 1'b1;   // slot just freed
                        // Each READY means "my holding slot is free". The read
                        // slot is NOT freed here: an AR buffered behind this
                        // write is still unserved, and re-raising ARREADY would
                        // let a second AR overwrite araddr_l/arlen_l -- the
                        // dispatch below reads the old araddr_l but the beat
                        // counter compares the new arlen_l, so the first address
                        // would be served for the second burst's length.
                        s_axi_arready <= ~ar_seen;
                        state         <= S_IDLE;
                    end
                end

                S_RD: begin
                    // reg_rd_en was high last edge; control reg_rdata is valid the
                    // next cycle, the data window one cycle after that. Wait for the
                    // later instant so both control and sample reads land correctly.
                    state <= S_RWAIT;
                end

                S_RWAIT: begin
                    state <= (EXTRA_RD_WAIT != 0) ? S_RWAIT2 : S_RCAP;
                end

                S_RWAIT2: begin
                    state <= S_RCAP;
                end

                S_RCAP: begin
                    s_axi_rdata  <= read_ok ? reg_rdata : 32'd0;
                    s_axi_rresp  <= read_ok ? RESP_OKAY : RESP_SLVERR;
                    s_axi_rlast  <= (beat_cnt == {1'b0, arlen_l});
                    s_axi_rvalid <= 1'b1;
                    state        <= S_RRESP;
                end

                S_RRESP: begin
                    if (s_axi_rready) begin
                        s_axi_rvalid <= 1'b0;
                        if (beat_cnt == {1'b0, arlen_l}) begin
                            // Last beat accepted -- read transaction complete.
                            s_axi_rlast   <= 1'b0;
                            ar_seen       <= 1'b0;
                            read_aborted  <= 1'b0;
                            // Same rule as S_WRESP: only re-open a slot that is
                            // actually free. An AW (or W) buffered behind this
                            // read is still pending, and re-raising AWREADY would
                            // let a second AW overwrite awaddr_l, committing the
                            // first master's W data at the second's address.
                            s_axi_awready <= ~aw_seen;
                            s_axi_wready  <= ~w_seen;
                            s_axi_arready <= 1'b1;   // slot just freed
                            state         <= S_IDLE;
                        end else begin
                            // Advance to the next beat: re-pulse reg_rd_en at the
                            // next word address and run the N+2 wait again.
                            beat_cnt  <= beat_cnt + 1'b1;
                            rd_addr   <= rd_addr + 16'd4;
                            reg_addr  <= rd_addr + 16'd4;
                            reg_rd_en <= read_ok;
                            state     <= S_RD;
                        end
                    end
                end

                default: state <= S_IDLE;
            endcase
        end
    end

endmodule
