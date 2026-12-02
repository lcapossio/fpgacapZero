// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Advisory ownership lock on the register seam.  P4.
//
// Sits between a front-end adapter (fcapz_axil_regbus, jtag_reg_iface, ...) and
// a core, and adds three registers that let cooperating clients serialize a
// WHOLE capture operation -- claim, configure, force_idle, arm, wait, read back
// the samples, release -- instead of racing each other mid-sequence.
//
// WHY THIS IS ADVISORY, AND WHAT THAT DOES AND DOES NOT BUY YOU
// -------------------------------------------------------------
// Once a CPU access and a JTAG access have both become {wr_en, addr, wdata} on
// this seam they are indistinguishable: the seam carries no master identity.
// Nor can one be recovered upstream -- AMD PG247 states that SmartConnect IDs
// cannot identify the originating master (AWUSER/ARUSER would be needed), and
// fcapz_axil_regbus has no ID inputs at all.  So this block CANNOT enforce
// exclusion: gating ordinary writes on "lock occupied" would either admit
// everyone or block everyone, including the owner.
//
// What it therefore provides is exactly:
//     cooperating clients with distinct tokens serialize complete capture
//     operations; a conflicting claim leaves ownership unchanged and the
//     claimant detects the failure before touching protected state.
// It does NOT provide: exclusion of an unmodified or malicious driver, fairness,
// or recovery from a wedged bus.  A client that ignores the protocol is not
// stopped by it.  Real enforcement needs trusted ingress tags carried to the
// seam, which is an architectural change, not a shim.
//
// REGISTERS (defaults are the last three words of the ELA's 16-bit aperture,
// 0xFFF4-0xFFFC: every ELA address below the 0x0100 data window is taken, and
// a lock build shadows these three window words, so a host ends the DATA
// window at 0xFFF4 there and pages past it with DATA_OFFSET; parameterized
// for a core whose map differs)
//   ANNOUNCE   A read of ANNOUNCE_ADDR (the ELA's COMPARE_CAPS) passes through
//              with ANNOUNCE_MASK (bit 31) set when LOCK_EN=1.  This is how a
//              driver tells "lock not implemented" apart from "lock free"
//              (ADDR_LOCK reads 0) -- without it the two are indistinguishable
//              and a driver would assume it had won.  It must not rest on
//              ADDR_CAPS alone: without the lock that address is a DATA-window
//              word and can read back any sample value.
//   ADDR_CAPS  (RO)  CAPS_MAGIC when LOCK_EN=1 (the lock's version).
//   ADDR_LOCK  (RW)  read: current owner token, 0 = free.
//                    write: test-and-set claim.  Takes the lock only if it is
//                    free, or already held by this same token (idempotent
//                    re-claim -- NOT nested: one release frees it).  A claim
//                    against a different live owner is ignored, so the claimant
//                    must read this register back and proceed only on an exact
//                    match. Token 0 (free) and FORCE_KEY are reserved.
//   ADDR_REL   (WO)  write the token you hold to release it.  A non-owner token
//                    is ignored.  Writing FORCE_KEY breaks the lock regardless
//                    of owner -- that is REVOCATION, not safe takeover: the
//                    previous owner may still have writes in flight and will not
//                    know it was evicted.  Any client can write the key, so it
//                    is not a privilege; quiesce the old owner first.
//
// SEQUENCING NOTE FOR DRIVERS: the claim write must be complete before the
// readback is issued (wait for the AXI B response), or the read can overtake the
// write.  A readback of 0 means "my claim has not landed yet", NOT "I lost" --
// re-read rather than giving up, or the lock leaks.  Only a different non-zero
// token means you lost.
//
// IMPLEMENTATION CONSTRAINTS THAT MATTER
//   * EVERY write to a lock address is consumed here and never reaches the core,
//     including rejected claims and malformed releases, so the core never sees
//     an access it did not ask for.
//   * Ordinary accesses pass through untouched.  Suppressing arbitrary core
//     writes while still returning AXI OKAY would silently change what the
//     interface means.
//   * The read mux is COMBINATIONAL on the held address and adds no pipeline
//     stage, so the front end's N+2 read-capture contract is preserved.  (The
//     adapter holds reg_addr stable from S_RD through S_RCAP, so this is stable
//     at the capture instant.)
//   * `rst` must be the wrapper's coherent seam reset, so ownership clears
//     exactly when the core does.  A CTRL soft reset does NOT clear ownership --
//     it never reaches this block -- which is deliberate: force_idle issues a
//     soft reset mid-sequence and must not drop the caller's claim.

module fcapz_seam_lock #(
    parameter        LOCK_EN    = 0,
    parameter [15:0] ADDR_CAPS  = 16'hFFF4,
    parameter [15:0] ADDR_LOCK  = 16'hFFF8,
    parameter [15:0] ADDR_REL   = 16'hFFFC,
    parameter [31:0] CAPS_MAGIC = 32'h4C4B_0001,   // 'LK' v1
    parameter [31:0] FORCE_KEY  = 32'h464F_5243,   // 'FORC'
    parameter [15:0] ANNOUNCE_ADDR = 16'h00E0,     // ELA COMPARE_CAPS
    parameter [31:0] ANNOUNCE_MASK = 32'h8000_0000 // bit 31: seam lock present
) (
    input  wire        clk,
    input  wire        rst,            // active-high; use the coherent seam reset

    // Upstream: from the front-end adapter
    input  wire        u_wr_en,
    input  wire        u_rd_en,
    input  wire [15:0] u_addr,
    input  wire [31:0] u_wdata,
    output wire [31:0] u_rdata,

    // Downstream: to the core
    output wire        d_wr_en,
    output wire        d_rd_en,
    output wire [15:0] d_addr,
    output wire [31:0] d_wdata,
    input  wire [31:0] d_rdata,

    // Observability (tie off if unused)
    output wire [31:0] lock_owner
);

    generate
    if (LOCK_EN != 0) begin : g_lock

        reg [31:0] owner;

        wire sel_caps = (u_addr == ADDR_CAPS);
        wire sel_lock = (u_addr == ADDR_LOCK);
        wire sel_rel  = (u_addr == ADDR_REL);
        wire sel_any  = sel_caps | sel_lock | sel_rel;
        wire sel_ann  = (u_addr == ANNOUNCE_ADDR);

        always @(posedge clk or posedge rst) begin
            if (rst) begin
                owner <= 32'h0;
            end else if (u_wr_en && sel_lock) begin
                // Test-and-set. Token 0 is not a valid claim (0 means free).
                if (u_wdata != 32'h0 && u_wdata != FORCE_KEY &&
                    (owner == 32'h0 || owner == u_wdata))
                    owner <= u_wdata;
                // else: claim rejected, ownership unchanged. The claimant finds
                // out by reading ADDR_LOCK back and not seeing its own token.
            end else if (u_wr_en && sel_rel) begin
                if (u_wdata == FORCE_KEY)
                    owner <= 32'h0;                       // revocation
                else if (owner != 32'h0 && u_wdata == owner)
                    owner <= 32'h0;                       // owner releases
                // else: ignored; a non-owner cannot release.
            end
        end

        // Consume every lock write; pass everything else through untouched.
        assign d_wr_en = u_wr_en & ~sel_any;
        assign d_rd_en = u_rd_en;
        assign d_addr  = u_addr;
        assign d_wdata = u_wdata;

        // Combinational return mux -- no extra pipeline stage, so N+2 holds.
        assign u_rdata = sel_caps ? CAPS_MAGIC
                       : sel_lock ? owner
                       : sel_rel  ? 32'h0
                       : sel_ann  ? (d_rdata | ANNOUNCE_MASK)
                                  : d_rdata;

        assign lock_owner = owner;

    end else begin : g_bypass

        // LOCK_EN=0: fully transparent. COMPARE_CAPS bit 31 stays clear, which
        // is the "not implemented" answer drivers look for.
        assign d_wr_en    = u_wr_en;
        assign d_rd_en    = u_rd_en;
        assign d_addr     = u_addr;
        assign d_wdata    = u_wdata;
        assign u_rdata    = d_rdata;
        assign lock_owner = 32'h0;

    end
    endgenerate

endmodule
