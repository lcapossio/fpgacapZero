// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

`include "fcapz_version.vh"

// Deep capture buffer (DCB).
//
// The buffer itself is a region of external memory; this core fills it.
// Records every sample of probe_in into a ring buffer in external memory
// through its own AXI4 write master, so a capture can be as deep as the
// memory region (MBs to GBs) instead of the BRAM an ELA holds.  It has no
// trigger logic of its own: an fcapz_ela built with EXT_TRIG_EN=1 drives
// trigger_in from its trigger_out pulse, so every ELA trigger mode applies.
// The host reads the result straight from memory (EJTAG-AXI streaming read,
// or a CPU), a window at a time.
//
//   probe_in -> align delay -> packer -> async FIFO -> AXI4 write master
//               (sample_clk)               (BRAM)        (axi_clk)
//
// Capture: ARM starts a run.  Sample k of the run (k = 0, 1, ...) is stored
// at byte offset (k * SAMPLE_W/8) mod BUF_SIZE from BUF_BASE, so before the
// trigger the ring keeps the most recent BUF_SIZE bytes.  The first sample
// that sees trigger_in high, or the sample taken when a TRIGGER command
// executes, is the trigger sample; its index is TRIG_IDX.  POSTTRIG more
// samples follow it, the last partial beat is written with a partial WSTRB,
// and once the last write response is in the run is DONE.  END_IDX is then
// the number of samples stored; the ring holds samples
// max(0, END_IDX - capacity) .. END_IDX-1, where capacity =
// BUF_SIZE / (SAMPLE_W/8).
//
// Nothing is ever silently wrong:
//   * the FIFO filling up (memory slower than the samples) ends the run at
//     once: STATUS.overflow.  The sample that found the FIFO full is the
//     first one lost; END_IDX is its index, and every sample before it is
//     written.  A trigger on the lost sample does not count.
//   * a non-OKAY write response sets STATUS.axi_err and counts in BERR_COUNT;
//   * ABORT ends the run early (STATUS.aborted), flushing what it has;
//   * a run that reaches 2^48 - 1 samples ends with STATUS.limit;
//   * a command that cannot be carried out (wrong state, capture side in
//     reset, ALIGN history not yet filled, FIFO still resetting) sets
//     STATUS.cmd_rejected instead of being dropped quietly.
//
// Bandwidth: SAMPLE_W * f_sample must stay below what the memory port
// sustains (AXI_DATA_W * f_axi minus arbitration and refresh), and
// FIFO_DEPTH beats must cover the longest stall.
//
// Trigger alignment: trigger_in reaches the recorder some clocks after the
// sample that caused it (for fcapz_ela with internal compares,
// max(INPUT_PIPE,1)+2).  The probes go through an ALIGN-clock delay
// (runtime, 0..ALIGN_MAX, reset value ALIGN_DEFAULT) so that the sample
// stored together with the trigger pulse is the triggering one.
//
// Clock domains:
//   jtag_clk   register seam (jtag_reg_iface, fcapz_axil_regbus, manager)
//   sample_clk probes, trigger, capture control
//   axi_clk    AXI4 write master
// The seam talks to the capture side through a four-phase command
// handshake (STATUS.cmd_pending is high until it completes; the capture
// side answers each command with accepted or rejected).  The capture side
// tells the AXI side where a run ends through a second handshake, and counts
// the beats it writes into the FIFO with a Gray-coded counter, so the AXI
// side never promises a burst for data that is not there, whatever the FIFO
// implementation.  When a run is done the capture side writes its results
// into a snapshot and toggles a flag; the seam copies the snapshot when it
// sees the toggle, so STATUS.done and the result registers always agree.
// Every multi-bit value that crosses domains is held still from well before
// the handshake that announces it until well after (constrain them with
// set_max_delay -datapath_only, as for the other fcapz CDC paths).
//
// Resets:
//   * jtag_rst clears only the sticky error flags; settings, a command in
//     flight and the last results survive it (the register file keeps its
//     power-up values, so the device needs initialised flops, as every FPGA
//     has).
//   * sample_rst stops the capture within three sample clocks (what it
//     takes meanwhile is discarded with the FIFO).  The AXI side then stops
//     starting bursts, finishes those it has started (never leaving the bus
//     mid-transaction), and resets the FIFO and itself; the capture side is
//     held in reset until that is over (STATUS.resetting).  A pulse of any
//     length does all of this, provided sample_clk and axi_clk run.  A
//     command written meanwhile, or before the seam has seen the reset,
//     completes as rejected.
//   * axi_rst resets the AXI master at once, abandoning any AXI
//     transaction; the capture side stops within three sample clocks, and
//     the FIFO is reset once it has.  The register seam keeps its settings.
//   * armed_out falls the moment either reset starts.  A command that the
//     capture side answers in the few clocks it takes to see a reset may be
//     reported accepted; the reset then ends that run (STATUS.resetting,
//     and no done).
//
// v1 restrictions: SAMPLE_W is a power of two from 8 to AXI_DATA_W (pad a
// narrower probe bus); BUF_SIZE is a power of two of at least one burst
// (BURST_LEN * AXI_DATA_W/8 bytes) and BUF_BASE is aligned to BUF_SIZE, so no
// burst ever crosses a 4 KB boundary or the end of the ring.
// ASYNC_FIFO_IMPL=1 (XPM) is not simulated by the cocotb bench.
//
// Register map (32-bit, byte addresses):
//   0x00 VERSION     RO {major, minor, "DC"}
//   0x04 CTRL        WO [0] ARM  [1] ABORT  [2] TRIGGER (force)
//                       One command per write; ABORT wins over ARM, ARM over
//                       TRIGGER.  Refused (STATUS.cmd_rejected) while
//                       STATUS.cmd_pending or STATUS.resetting; ARM is also
//                       refused while an accepted run has not yet delivered
//                       its results (ABORT it first).  ARM copies the
//                       settings below (OWNER included) when it is written
//                       and clears STATUS.done; the settings stay writable
//                       at any time and take effect at the next ARM.  These
//                       act on whatever run there is; ARM_IF, ABORT_IF and
//                       TRIGGER_IF (0x88-0x90) are the same commands with a
//                       condition, for controllers that share the core.
//   0x08 STATUS      RO [0] busy       a run is in progress
//                       [1] armed      running, waiting for the trigger
//                       [2] triggered
//                       [3] done       last run finished, results valid
//                       [4] cmd_pending
//                       [5] ring_full  at least capacity samples stored
//                       [6] overflow   [7] axi_err   [8] aborted
//                       [9] cfg_err    last ARM refused: bad settings
//                            (an ARM with good settings clears it)
//                       [10] cmd_rejected  a CTRL write since the last
//                            accepted one was refused or not carried out
//                       [11] resetting the capture side is in reset, or
//                            the seam has not yet seen it come out
//                       [12] limit     run ended at the sample-count limit
//                       Bits 2, 5-8, 12 are those of the last run while
//                       done, live once the capture side has taken the
//                       launched ARM, and 0 from the ARM's launch until then
//                       (and after an ARM it refused), so they never show
//                       an earlier run's flags as the launched run's.  Any
//                       capture reset clears
//                       done, even one that comes and goes while jtag_clk is
//                       stopped.
//   0x0C SAMPLE_W    RO
//   0x10 GEOMETRY    RO [15:0] AXI_DATA_W  [24:16] BURST_LEN
//                       [31:28] MAX_OUTSTANDING
//   0x14 FIFO_DEPTH  RO beats
//   0x18 BUF_BASE_LO RW   0x1C BUF_BASE_HI RW
//   0x20 BUF_SIZE_LO RW   0x24 BUF_SIZE_HI RW   (bytes)
//   0x28 POSTTRIG    RW samples after the trigger sample
//   0x2C ALIGN       RW [7:0] probe delay; RO [23:16] ALIGN_MAX
//   0x30 TRIG_CFG    RW [0] trigger_in enable (power-up 1)
//                       [1] wait for a full ring: trigger_in is ignored
//                           until STATUS.ring_full (power-up 0)
//   0x34 AXI_ADDR_W  RO
//   Results of the last completed run (valid while STATUS.done):
//   0x40 TRIG_IDX_LO RO   0x44 TRIG_IDX_HI RO   (if triggered)
//   0x48 END_IDX_LO  RO   0x4C END_IDX_HI  RO
//   0x50 BERR_COUNT  RO non-OKAY write responses (saturates)
//   0x54 BERR_FIRST  RO [1:0] first non-OKAY BRESP
//   0x58 RUN_COUNT   RO [15:0] runs completed since the last core reset
//   0x5C FEATURES    RO [1] SEQ, OWNER and the conditional commands
//                       [2] TRIG_CFG[1] (wait for a full ring)
//   The last ARM the seam launched (the run in progress, or the one the
//   results describe while STATUS.done; an ARM the capture side then
//   refuses also sets these, and leaves done clear).  All read 0 before the
//   first ARM:
//   0x60 RUN_GEN     RO the SEQ value its launch made: unique to that ARM
//                       until SEQ wraps; never 0 (an ARM at SEQ
//                       0xFFFFFFFF is refused)
//   0x64 RUN_BASE_LO RO   0x68 RUN_BASE_HI RO
//   0x6C RUN_SIZE_LO RO   0x70 RUN_SIZE_HI RO   (bytes)
//   0x74 RUN_POST    RO
//   0x78 RUN_CFG     RO [7:0] probe delay  [8] trigger_in enable
//                       [9] wait for a full ring
//   0x84 RUN_OWNER   RO the OWNER setting it launched with
//   Sharing the core between controllers:
//   0x7C SEQ         RO steps by one in every seam clock with an event: a
//                       write to a setting (0x18-0x30, 0x80; equal value or
//                       not), a launched command, a command's answer, a
//                       run's results arriving, the capture side entering or
//                       leaving reset.  Never reset, so it never repeats
//                       before 2^32 events.  Equal SEQ before and after a
//                       set of reads means none of these changed between.
//   0x80 OWNER       RW any value; a controller writes its own, so a run it
//                       launched carries it in RUN_OWNER
//   0x88 ARM_IF      WO ARM, carried out only if the value written equals
//                       SEQ (and nothing else happens in that clock): the
//                       settings launched are exactly the ones read back
//                       at that SEQ, and RUN_GEN is then SEQ + 1
//   0x8C ABORT_IF    WO ABORT, only if the value written equals RUN_GEN
//   0x90 TRIGGER_IF  WO TRIGGER, only if the value written equals RUN_GEN
//                       A condition that fails refuses the command as above
//                       (cmd_rejected), and changes nothing else.

module fcapz_dcb #(
    parameter SAMPLE_W        = 32,
    parameter AXI_DATA_W      = 128,
    parameter AXI_ADDR_W      = 32,
    parameter AXI_ID_W        = 4,
    parameter BURST_LEN       = 16,   // beats per full burst, power of two
    parameter MAX_OUTSTANDING = 4,    // write bursts in flight, 1..15
    parameter FIFO_DEPTH      = 512,  // beats, power of two
    parameter ALIGN_MAX       = 15,
    parameter ALIGN_DEFAULT   = 3,
    parameter ASYNC_FIFO_IMPL = 0,    // 0 = behavioral, 1 = AMD XPM
    parameter XPM_FIFO_MEMORY_TYPE = "auto"
) (
    // ---- Capture side ----
    input  wire                      sample_clk,
    input  wire                      sample_rst,    // active-high, async
    input  wire [SAMPLE_W-1:0]       probe_in,
    input  wire                      trigger_in,
    output wire                      armed_out,

    // ---- Register seam ----
    input  wire                      jtag_clk,
    input  wire                      jtag_rst,
    input  wire                      jtag_wr_en,
    input  wire                      jtag_rd_en,
    input  wire [15:0]               jtag_addr,
    input  wire [31:0]               jtag_wdata,
    output reg  [31:0]               jtag_rdata,

    // ---- AXI4 write master ----
    input  wire                      axi_clk,
    input  wire                      axi_rst,       // active-high, async
    output wire [AXI_ID_W-1:0]       m_axi_awid,
    output wire [AXI_ADDR_W-1:0]     m_axi_awaddr,
    output wire [7:0]                m_axi_awlen,
    output wire [2:0]                m_axi_awsize,
    output wire [1:0]                m_axi_awburst,
    output wire                      m_axi_awlock,
    output wire [3:0]                m_axi_awcache,
    output wire [2:0]                m_axi_awprot,
    output wire [3:0]                m_axi_awqos,
    output wire                      m_axi_awvalid,
    input  wire                      m_axi_awready,
    output wire [AXI_DATA_W-1:0]     m_axi_wdata,
    output wire [AXI_DATA_W/8-1:0]   m_axi_wstrb,
    output wire                      m_axi_wlast,
    output wire                      m_axi_wvalid,
    input  wire                      m_axi_wready,
    input  wire [AXI_ID_W-1:0]       m_axi_bid,
    input  wire [1:0]                m_axi_bresp,
    input  wire                      m_axi_bvalid,
    output wire                      m_axi_bready,

    // ---- Embedding (fcapz_ela_deep); a standalone core ties seq_bump to 0
    input  wire                      seq_bump,       // jtag_clk: step SEQ as a settings write does
    output wire                      arm_launch_out, // jtag_clk: the seam launched an ARM
    output wire                      arm_take_out,   // sample_clk: the capture side started a run
    output wire                      trig_ready_out  // sample_clk: trigger_in would be taken now
);

    // ---- Derived constants ----------------------------------------------
    localparam SB          = SAMPLE_W / 8;              // bytes per sample
    localparam SPB         = AXI_DATA_W / SAMPLE_W;     // samples per beat
    localparam BEAT_BYTES  = AXI_DATA_W / 8;
    localparam BURST_BYTES = BURST_LEN * BEAT_BYTES;
    localparam SLOT_W      = (SPB > 1) ? $clog2(SPB) : 1;
    localparam SB_LOG2     = $clog2(SB);
    localparam BEAT_LOG2   = $clog2(BEAT_BYTES);
    localparam FIFO_W      = AXI_DATA_W + SLOT_W;       // data + valid-sample count
    localparam PC_W        = $clog2(FIFO_DEPTH) + 2;    // beat counters (FIFO and run)
    localparam CNT_W       = 48;                        // sample counters
    localparam ALIGN_SEL_W = 8;
    // Sized copies for register fields
    localparam [8:0]       BURST_LEN_9 = BURST_LEN;
    localparam [3:0]       MAX_OUTS_4  = MAX_OUTSTANDING;
    localparam [15:0]      DATA_W_16   = AXI_DATA_W;
    localparam [7:0]       ALIGN_MAX_8 = ALIGN_MAX;
    localparam [2:0]       AWSIZE      = BEAT_LOG2;
    localparam [SLOT_W-1:0] LAST_SLOT  = SPB - 1;

    // ---- Parameter checks (synthesis-safe) -------------------------------
    generate
        if (SAMPLE_W < 8 || (SAMPLE_W & (SAMPLE_W - 1)) != 0)
            SAMPLE_W_must_be_a_power_of_two_of_at_least_8 _sw_check_FAILED();
        if (AXI_DATA_W < 32 || AXI_DATA_W > 1024 || (AXI_DATA_W & (AXI_DATA_W - 1)) != 0)
            AXI_DATA_W_must_be_a_power_of_two_from_32_to_1024 _dw_check_FAILED();
        if (SAMPLE_W > AXI_DATA_W)
            SAMPLE_W_must_not_exceed_AXI_DATA_W _swdw_check_FAILED();
        if (BURST_LEN < 2 || BURST_LEN > 256 || (BURST_LEN & (BURST_LEN - 1)) != 0)
            BURST_LEN_must_be_a_power_of_two_from_2_to_256 _bl_check_FAILED();
        if (BURST_BYTES > 4096)
            BURST_must_not_exceed_4KB _b4k_check_FAILED();
        if (FIFO_DEPTH < 2 * BURST_LEN || (FIFO_DEPTH & (FIFO_DEPTH - 1)) != 0)
            FIFO_DEPTH_must_be_a_power_of_two_of_at_least_2_bursts _fd_check_FAILED();
        if (MAX_OUTSTANDING < 1 || MAX_OUTSTANDING > 15)
            MAX_OUTSTANDING_must_be_1_to_15 _mo_check_FAILED();
        if (AXI_ADDR_W < 12 || AXI_ADDR_W > 40)
            AXI_ADDR_W_must_be_12_to_40 _aw_check_FAILED();
        if (ALIGN_MAX < 0 || ALIGN_MAX > 255 || ALIGN_DEFAULT < 0 || ALIGN_DEFAULT > ALIGN_MAX)
            ALIGN_DEFAULT_must_be_0_to_ALIGN_MAX_at_most_255 _al_check_FAILED();
    endgenerate

    // Command codes (seam -> capture side)
    localparam [1:0] CMD_NOP   = 2'd0;
    localparam [1:0] CMD_ARM   = 2'd1;
    localparam [1:0] CMD_ABORT = 2'd2;
    localparam [1:0] CMD_TRIG  = 2'd3;

    function [PC_W-1:0] bin2gray(input [PC_W-1:0] b);
        bin2gray = b ^ (b >> 1);
    endfunction

    function [PC_W-1:0] gray2bin(input [PC_W-1:0] g);
        integer i;
        begin
            gray2bin[PC_W-1] = g[PC_W-1];
            for (i = PC_W - 2; i >= 0; i = i - 1)
                gray2bin[i] = gray2bin[i+1] ^ g[i];
        end
    endfunction

    // =====================================================================
    //  Resets
    // =====================================================================
    // Rule kept throughout: a net that a reset asserts asynchronously is used
    // only as a reset, or as the input of a synchronizer.  Every decision is
    // taken from clocked state, so all the logic that must agree (the FIFO
    // write pointer and the push counter, a command's answer and the run it
    // starts) sees the same values on the same edge.
    //
    // Everything that resets the FIFO starts from core_rst_q, a flop on
    // axi_clk.  sample_rst only requests it: the request is caught by an
    // asynchronous-set synchronizer (so a pulse of any length counts), and
    // drain_q holds it until the AXI side is quiet and the capture side is
    // seen stopped (halt_a).  core_rst_q stays up until the capture side is
    // seen stopped too, so no beat can reach the FIFO after it.  rst_busy_q is
    // set by the catch itself and keeps the capture side in reset; it falls
    // only after it has seen this request, then a core reset under way after
    // it, then the end of that core reset.  It feeds only the capture reset
    // synchronizer.  axi_rst resets the AXI master at once (a_rst) and
    // requests a core reset the same way (a_rst_q), so the FIFO and the state
    // shared with the capture side are, here too, reset only once the
    // capture side has stopped.
    wire a_rst;                     // axi_rst, released on axi_clk
    reset_sync u_rst_axi (.clk(axi_clk), .arst(axi_rst), .srst(a_rst));
    (* ASYNC_REG = "TRUE" *) reg [1:0] a_rst_sync;
    initial a_rst_sync = 2'b11;
    always @(posedge axi_clk) a_rst_sync <= {a_rst_sync[0], a_rst};
    wire a_rst_q = a_rst_sync[1];   // plain synchronous level

    // Either reset input is caught here, so a pulse of either that spans no
    // axi_clk edge still holds the capture side through rst_busy_q.
    wire srst_caught;               // sample_rst or axi_rst, caught on axi_clk
    reset_sync u_rst_req (.clk(axi_clk), .arst(sample_rst | axi_rst), .srst(srst_caught));
    (* ASYNC_REG = "TRUE" *) reg [1:0] srst_sync;
    initial srst_sync = 2'b11;
    always @(posedge axi_clk) srst_sync <= {srst_sync[0], srst_caught};
    wire srst_req = srst_sync[1];   // plain synchronous level from here on

    // The capture side's own view of its reset (s_rst_q, below) seen on
    // axi_clk: once it is high the capture side writes nothing more.
    wire s_halt_w;
    (* ASYNC_REG = "TRUE" *) reg [1:0] halt_sync;
    initial halt_sync = 2'b11;
    always @(posedge axi_clk) halt_sync <= {halt_sync[0], s_halt_w};
    wire halt_a = halt_sync[1];

    reg  core_rst_q;
    reg  drain_q;
    reg  rst_busy_q, busy_req_seen, busy_core_seen;
    initial begin
        core_rst_q     = 1'b1;
        drain_q        = 1'b0;
        rst_busy_q     = 1'b1;
        busy_req_seen  = 1'b0;
        busy_core_seen = 1'b0;
    end
    wire a_quiet;                   // no burst in flight (AXI side, below)

    always @(posedge axi_clk) begin
        if (core_rst_q) begin
            // Held while a reset request lasts and until the capture side
            // is seen stopped.
            core_rst_q <= srst_req | a_rst_q | !halt_a;
            drain_q    <= 1'b0;
        end else begin
            drain_q    <= drain_q | srst_req | a_rst_q;
            core_rst_q <= (drain_q | srst_req | a_rst_q) & a_quiet & halt_a;
        end
    end

    always @(posedge axi_clk or posedge srst_caught) begin
        if (srst_caught) begin
            rst_busy_q     <= 1'b1;
            busy_req_seen  <= 1'b0;
            busy_core_seen <= 1'b0;
        end else begin
            if (srst_req)
                busy_req_seen <= 1'b1;
            if (busy_req_seen && core_rst_q)
                busy_core_seen <= 1'b1;
            if (busy_core_seen && !core_rst_q && !drain_q && !srst_req)
                rst_busy_q <= 1'b0;
        end
    end

    // Capture control: in reset from sample_rst until the core reset is over.
    // s_rst is asserted asynchronously, so the capture logic uses only its
    // synchronized copy s_rst_q, as a synchronous reset; s_rst itself drives
    // only s_ready, a status flop read through a synchronizer.
    wire s_rst;
    reset_sync u_rst_samp (.clk(sample_clk),
                           .arst(sample_rst | a_rst | rst_busy_q | drain_q | core_rst_q),
                           .srst(s_rst));
    (* ASYNC_REG = "TRUE" *) reg [1:0] s_rst_sync;
    initial s_rst_sync = 2'b11;
    always @(posedge sample_clk) s_rst_sync <= {s_rst_sync[0], s_rst};
    wire s_rst_q = s_rst_sync[1];
    assign s_halt_w = s_rst_q;
    // Capture side state shared with the AXI side (end count, ring settings,
    // FIFO beat counter) and the FIFO write side: only with a core reset.
    // The FIFO write pointer and the push counter share this reset; after a
    // sample_rst or an axi_rst it fires only once the capture side has
    // stopped writing, and the capture side stays stopped until it is over.
    wire s_core_rst;
    reset_sync u_rst_score (.clk(sample_clk), .arst(core_rst_q), .srst(s_core_rst));
    wire a_fifo_rst = core_rst_q;

    // =====================================================================
    //  Register seam (jtag_clk)
    // =====================================================================
    localparam ADDR_VERSION     = 16'h0000;
    localparam ADDR_CTRL        = 16'h0004;
    localparam ADDR_STATUS      = 16'h0008;
    localparam ADDR_SAMPLE_W    = 16'h000C;
    localparam ADDR_GEOMETRY    = 16'h0010;
    localparam ADDR_FIFO_DEPTH  = 16'h0014;
    localparam ADDR_BASE_LO     = 16'h0018;
    localparam ADDR_BASE_HI     = 16'h001C;
    localparam ADDR_SIZE_LO     = 16'h0020;
    localparam ADDR_SIZE_HI     = 16'h0024;
    localparam ADDR_POSTTRIG    = 16'h0028;
    localparam ADDR_ALIGN       = 16'h002C;
    localparam ADDR_TRIG_CFG    = 16'h0030;
    localparam ADDR_AXI_ADDR_W  = 16'h0034;
    localparam ADDR_TRIG_IDX_LO = 16'h0040;
    localparam ADDR_TRIG_IDX_HI = 16'h0044;
    localparam ADDR_END_IDX_LO  = 16'h0048;
    localparam ADDR_END_IDX_HI  = 16'h004C;
    localparam ADDR_BERR_COUNT  = 16'h0050;
    localparam ADDR_BERR_FIRST  = 16'h0054;
    localparam ADDR_RUN_COUNT   = 16'h0058;
    localparam ADDR_FEATURES    = 16'h005C;
    localparam ADDR_RUN_GEN     = 16'h0060;
    localparam ADDR_RUN_BASE_LO = 16'h0064;
    localparam ADDR_RUN_BASE_HI = 16'h0068;
    localparam ADDR_RUN_SIZE_LO = 16'h006C;
    localparam ADDR_RUN_SIZE_HI = 16'h0070;
    localparam ADDR_RUN_POST    = 16'h0074;
    localparam ADDR_RUN_CFG     = 16'h0078;
    localparam ADDR_SEQ         = 16'h007C;
    localparam ADDR_OWNER       = 16'h0080;
    localparam ADDR_RUN_OWNER   = 16'h0084;
    localparam ADDR_ARM_IF      = 16'h0088;
    localparam ADDR_ABORT_IF    = 16'h008C;
    localparam ADDR_TRIGGER_IF  = 16'h0090;
    localparam [31:0] FEATURES  = 32'h0000_0006;   // [1] SEQ/OWNER/_IF [2] wait-full

    // Settings and the command handshake keep their power-up values: no
    // reset can tear them while the capture side is copying them.
    reg  [31:0] r_base_lo, r_base_hi, r_size_lo, r_size_hi, r_post, r_owner;
    reg  [ALIGN_SEL_W-1:0] r_align;
    reg         r_trig_en;
    reg         r_wait_full;
    reg  [1:0]  cmd_code;      // settles one clock before cmd_req rises
    reg         cmd_launch;
    reg         cmd_req;
    reg         cmd_ack_d;
    // Settings for the ARM in flight, copied when it is launched; the
    // registers above stay writable for the next run.
    reg  [AXI_ADDR_W-1:0]  k_base, k_mask;
    reg  [31:0]            k_post;
    reg  [ALIGN_SEL_W-1:0] k_align;
    reg                    k_trig_en;
    reg                    k_wait_full;
    reg  [31:0]            k_gen;      // RUN_GEN, RUN_OWNER: read by the
    reg  [31:0]            k_owner;    // seam only
    reg  [31:0]            seq;        // SEQ: never reset
    reg                    rst_seen_d; // last clock's !ready_j | rst_new_j
    initial begin
        k_gen      = 32'd0;
        k_owner    = 32'd0;
        seq        = 32'd0;
        rst_seen_d = 1'b0;
        k_base    = {AXI_ADDR_W{1'b0}};
        k_mask    = {AXI_ADDR_W{1'b0}};
        k_post    = 32'd0;
        k_align   = ALIGN_DEFAULT;
        k_trig_en = 1'b1;
        k_wait_full = 1'b0;
    end
    initial begin
        r_base_lo  = 32'd0;
        r_base_hi  = 32'd0;
        r_size_lo  = 32'd0;
        r_size_hi  = 32'd0;
        r_post     = 32'd0;
        r_owner    = 32'd0;
        r_align    = ALIGN_DEFAULT;
        r_trig_en  = 1'b1;
        r_wait_full = 1'b0;
        cmd_code   = CMD_NOP;
        cmd_launch = 1'b0;
        cmd_req    = 1'b0;
        cmd_ack_d  = 1'b0;
    end
    reg         cfg_err, cmd_rejected;

    // Synchronizers into jtag_clk (no reset)
    wire        cmd_ack, cmd_nack, s_ready_w, res_tog_w, rst_flag_w;
    wire [7:0]  live_w;
    (* ASYNC_REG = "TRUE" *) reg [1:0] cmd_ack_sync, cmd_nack_sync, ready_sync, res_tog_sync, rst_flag_sync;
    (* ASYNC_REG = "TRUE" *) reg [7:0] live_sync1, live_sync2;
    reg res_tog_seen;
    reg rst_ack;               // seam has seen the capture side's reset flag
    initial begin
        cmd_ack_sync  = 2'b00;
        cmd_nack_sync = 2'b00;
        ready_sync    = 2'b00;
        res_tog_sync  = 2'b00;
        rst_flag_sync = 2'b11;
        live_sync1    = 8'd0;
        live_sync2    = 8'd0;
        res_tog_seen  = 1'b0;
        rst_ack       = 1'b0;
    end
    always @(posedge jtag_clk) begin
        cmd_ack_sync  <= {cmd_ack_sync[0],  cmd_ack};
        cmd_nack_sync <= {cmd_nack_sync[0], cmd_nack};
        ready_sync    <= {ready_sync[0],    s_ready_w};
        res_tog_sync  <= {res_tog_sync[0],  res_tog_w};
        rst_flag_sync <= {rst_flag_sync[0], rst_flag_w};
        rst_ack       <= rst_flag_sync[1];
        live_sync1    <= live_w;
        live_sync2    <= live_sync1;
    end
    wire cmd_ack_j  = cmd_ack_sync[1];
    wire cmd_nack_j = cmd_nack_sync[1];
    wire ready_j    = ready_sync[1];
    wire res_new_j  = res_tog_sync[1] != res_tog_seen;   // a run's results arrived
    // The capture side raises rst_flag whenever it is reset and drops it only
    // once out of reset and the seam has acknowledged it, so no reset can go
    // unseen, even one that starts and ends while jtag_clk is stopped.
    wire rst_new_j  = rst_flag_sync[1] | rst_ack;
    reg  run_out;              // an accepted-or-pending ARM whose results are not in
    initial run_out = 1'b0;
    // The live run flags are an earlier run's: from an ARM's launch until
    // the capture side is seen to have taken it (it clears them as it
    // takes it, a few sample clocks before its answer can reach here).
    reg  flags_stale;
    initial flags_stale = 1'b0;
    // cmd_ack_d keeps it up through the clock that records a rejection, so
    // cmd_rejected is final once cmd_pending reads 0.
    wire cmd_pending = cmd_launch | cmd_req | cmd_ack_j | cmd_ack_d;
    wire cmd_finished = cmd_ack_d && !cmd_ack_j;   // the capture side answered

    // Settings check for ARM
    wire [63:0] base64     = {r_base_hi, r_base_lo};
    wire [63:0] size64     = {r_size_hi, r_size_lo};
    wire [63:0] size_m1_64 = size64 - 64'd1;
    wire [63:0] addr_span  = 64'd1 << AXI_ADDR_W;
    wire cfg_ok = (size64 != 64'd0) && ((size64 & size_m1_64) == 64'd0) &&
                  (size64 >= BURST_BYTES) && (size64 <= addr_span) &&
                  (base64 < addr_span) && ((base64 & size_m1_64) == 64'd0) &&
                  (r_align <= ALIGN_MAX);

    wire cfg_wr  = jtag_wr_en;
    wire ctrl_wr  = jtag_wr_en && (jtag_addr == ADDR_CTRL);
    wire arm_if   = jtag_wr_en && (jtag_addr == ADDR_ARM_IF);
    wire abort_if = jtag_wr_en && (jtag_addr == ADDR_ABORT_IF);
    wire trig_if  = jtag_wr_en && (jtag_addr == ADDR_TRIGGER_IF);
    wire cmd_wr   = ctrl_wr | arm_if | abort_if | trig_if;
    wire [1:0] ctrl_cmd = abort_if ? CMD_ABORT :
                          arm_if   ? CMD_ARM   :
                          trig_if  ? CMD_TRIG  :
                          !ctrl_wr ? CMD_NOP   :
                          jtag_wdata[1] ? CMD_ABORT :
                          jtag_wdata[0] ? CMD_ARM   :
                          jtag_wdata[2] ? CMD_TRIG  : CMD_NOP;
    wire set_wr = jtag_wr_en && ((jtag_addr >= ADDR_BASE_LO && jtag_addr <= ADDR_TRIG_CFG) ||
                                 jtag_addr == ADDR_OWNER);
    // SEQ events other than this clock's own command and settings write
    wire rst_seen   = !ready_j | rst_new_j;
    wire seq_other  = res_new_j | (rst_seen != rst_seen_d) | cmd_finished;
    // The conditions: ARM_IF the SEQ the controller verified, with nothing
    // else happening in this clock; ABORT_IF / TRIGGER_IF a launched run's
    // RUN_GEN.
    wire cond_ok = arm_if ? (jtag_wdata == seq && !seq_other) :
                   (abort_if | trig_if) ? (jtag_wdata == k_gen && k_gen != 32'd0) :
                   1'b1;
    // A command is launched only with none in flight, the capture side out
    // of reset, its condition met, and for ARM good settings and no earlier
    // run whose results the seam has not yet received.
    wire can_launch = !cmd_pending && ready_j && !rst_new_j && cond_ok;
    // RUN_GEN 0 means "no run": an ARM at SEQ 0xFFFFFFFF is refused (any
    // other SEQ event moves SEQ past it).
    wire gen_ok     = ~&seq;
    wire arm_launch = cmd_wr && can_launch && ctrl_cmd == CMD_ARM && cfg_ok && !run_out &&
                      gen_ok;
    wire cmd_launch_now = cmd_wr && can_launch && ctrl_cmd != CMD_NOP &&
                          (ctrl_cmd != CMD_ARM || (cfg_ok && !run_out && gen_ok));
    assign arm_launch_out = arm_launch;

    // Settings and the handshake
    always @(posedge jtag_clk) begin
        if (cfg_wr) begin
            case (jtag_addr)
                ADDR_BASE_LO:  r_base_lo <= jtag_wdata;
                ADDR_BASE_HI:  r_base_hi <= jtag_wdata;
                ADDR_SIZE_LO:  r_size_lo <= jtag_wdata;
                ADDR_SIZE_HI:  r_size_hi <= jtag_wdata;
                ADDR_POSTTRIG: r_post    <= jtag_wdata;
                ADDR_ALIGN:    r_align   <= jtag_wdata[ALIGN_SEL_W-1:0];
                ADDR_TRIG_CFG: begin
                    r_trig_en   <= jtag_wdata[0];
                    r_wait_full <= jtag_wdata[1];
                end
                ADDR_OWNER:    r_owner   <= jtag_wdata;
                default: ;
            endcase
        end
        rst_seen_d <= rst_seen;
        if (set_wr || seq_bump || cmd_launch_now || seq_other)
            seq <= seq + 32'd1;
        if (cmd_launch_now) begin
            cmd_code   <= ctrl_cmd;
            cmd_launch <= 1'b1;
        end
        if (arm_launch) begin
            k_gen     <= seq + 32'd1;
            k_owner   <= r_owner;
            k_base    <= base64[AXI_ADDR_W-1:0];
            k_mask    <= size_m1_64[AXI_ADDR_W-1:0];
            k_post    <= r_post;
            k_align   <= r_align;
            k_trig_en <= r_trig_en;
            k_wait_full <= r_wait_full;
        end
        if (cmd_launch) begin
            cmd_launch <= 1'b0;
            cmd_req    <= 1'b1;
        end else if (cmd_req && cmd_ack_j) begin
            cmd_req    <= 1'b0;
        end
        cmd_ack_d <= cmd_ack_j;
    end

    // Sticky error flags: the only state jtag_rst clears.  cmd_nack is held
    // from the moment the capture side answers until its next command, so it
    // is settled when the seam sees cmd_ack fall.
    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            cfg_err      <= 1'b0;
            cmd_rejected <= 1'b0;
        end else begin
            if (cmd_wr && ctrl_cmd != CMD_NOP) begin
                if (cmd_launch_now) begin
                    cmd_rejected <= 1'b0;
                    if (ctrl_cmd == CMD_ARM)
                        cfg_err <= 1'b0;
                end else begin
                    cmd_rejected <= 1'b1;
                    // cfg_err is the last ARM's: set for one refused for its
                    // settings, cleared for one refused otherwise with good
                    // settings (SEQ moved, results not in, capture side busy).
                    if (ctrl_cmd == CMD_ARM && !cfg_ok && can_launch && !run_out)
                        cfg_err <= 1'b1;
                    else if (ctrl_cmd == CMD_ARM && cfg_ok)
                        cfg_err <= 1'b0;
                end
            end
            if (cmd_finished && cmd_nack_j)
                cmd_rejected <= 1'b1;
        end
    end

    // =====================================================================
    //  Capture side (sample_clk)
    // =====================================================================
    localparam [2:0] S_IDLE  = 3'd0,
                     S_RUN   = 3'd1,
                     S_FLUSH = 3'd2,
                     S_END   = 3'd3,
                     S_DONE  = 3'd4;

    (* ASYNC_REG = "TRUE" *) reg [1:0] cmd_req_sync;
    (* ASYNC_REG = "TRUE" *) reg [1:0] done_ack_sync;
    initial begin
        cmd_req_sync  = 2'b00;
        done_ack_sync = 2'b00;
    end
    wire done_ack;                        // axi_clk
    always @(posedge sample_clk) begin
        cmd_req_sync  <= {cmd_req_sync[0], cmd_req};
        done_ack_sync <= {done_ack_sync[0], done_ack};
    end
    wire cmd_req_s  = cmd_req_sync[1];
    wire done_ack_s = done_ack_sync[1];

    // Run control (synchronous reset by s_rst_q)
    reg  [2:0]            s_state;
    reg                   s_ready;
    reg  [CNT_W-1:0]      idx;            // samples taken this run
    reg  [CNT_W-1:0]      trig_idx;
    reg  [SLOT_W-1:0]     pk_cnt;
    reg  [AXI_DATA_W-1:0] pk;
    reg                   triggered, ovf, aborted, ring_full, limit;
    reg                   res_pub;
    reg  [31:0]           c_post;         // POSTTRIG, counted down once triggered
    reg  [ALIGN_SEL_W-1:0] c_align;
    reg                   c_trig_en;
    reg                   c_wait_full;
    reg  [ALIGN_SEL_W-1:0] dly_fill;      // valid clocks in the delay line
    reg  [7:0]            live;
    // Command handshake: no reset, so a capture reset cannot erase an answer
    // already given; a request met while in reset is answered rejected.
    reg                   s_ack, s_nack;
    // Reset notice for the seam: a full four-phase handshake with rst_ack.
    reg                   rst_flag, rst_again;
    reg  [1:0]            hs_quiet;
    (* ASYNC_REG = "TRUE" *) reg [1:0] rst_ack_sync, aerr_sync_s;
    initial begin
        s_ack        = 1'b0;
        s_nack       = 1'b0;
        rst_flag     = 1'b1;
        rst_again    = 1'b0;
        hs_quiet     = 2'b00;
        rst_ack_sync = 2'b00;
        aerr_sync_s  = 2'b00;
    end
    wire a_err_live_w;                    // axi_clk, below
    // Shared with the AXI side (reset by s_core_rst only)
    reg  [PC_W-1:0]       beats;          // beats pushed this run, modulo
    reg                   end_req;
    reg  [AXI_ADDR_W-1:0] c_base, c_mask;
    reg  [PC_W-1:0]       push_bin, push_gray;
    reg  [15:0]           run_count;
    // Result snapshot: no reset, written only when a run completes
    reg  [CNT_W-1:0]      res_trig_idx, res_end_idx;
    reg  [31:0]           res_berr_count;
    reg  [1:0]            res_berr_first;
    reg  [15:0]           res_run_count;
    reg                   res_trig, res_full, res_ovf, res_abort, res_limit;
    reg                   res_tog;
    initial res_tog = 1'b0;

    assign cmd_ack   = s_ack;
    assign cmd_nack  = s_nack;
    assign s_ready_w = s_ready;
    assign res_tog_w = res_tog;
    assign rst_flag_w = rst_flag;
    assign live_w    = live;
    // s_ready falls the moment a reset starts, so armed_out does too.
    assign armed_out = (s_state == S_RUN) && !s_rst_q && !triggered && s_ready;

    // ---- Alignment delay (free running; dly_fill says how much is valid)
    wire [SAMPLE_W-1:0] s_samp;
    generate
        if (ALIGN_MAX > 0) begin : g_align
            // A power-of-two depth with a narrow tap index lets synthesis
            // build the line from shift-register LUTs (SRL16E on AMD).
            // c_align never exceeds ALIGN_MAX (ARM checks it), so the extra
            // stages past ALIGN_MAX are never selected.
            localparam DLY_AW = (ALIGN_MAX > 1) ? $clog2(ALIGN_MAX) : 1;
            reg  [SAMPLE_W-1:0] dly [0:(1 << DLY_AW) - 1];
            wire [DLY_AW-1:0]   dly_sel = c_align[DLY_AW-1:0] - 1'b1;
            integer d;
            always @(posedge sample_clk) begin
                dly[0] <= probe_in;
                for (d = 1; d < (1 << DLY_AW); d = d + 1)
                    dly[d] <= dly[d-1];
            end
            assign s_samp = (c_align == 0) ? probe_in : dly[dly_sel];
        end else begin : g_no_align
            assign s_samp = probe_in;
        end
    endgenerate

    // ---- Packer: the beat as it would be with this clock's sample added
    wire [AXI_DATA_W-1:0] beat_now;
    genvar gs;
    generate
        for (gs = 0; gs < SPB; gs = gs + 1) begin : g_slot
            assign beat_now[gs*SAMPLE_W +: SAMPLE_W] =
                (pk_cnt == gs) ? s_samp : pk[gs*SAMPLE_W +: SAMPLE_W];
        end
    endgenerate
    wire beat_full = (pk_cnt == LAST_SLOT);

    // ---- FIFO write side
    wire fifo_full, fifo_wr_busy;

    // ---- Per-clock decisions (clocked inputs only)
    wire aerr_s    = aerr_sync_s[1];
    // The reset handshake is over: out of reset, no notice up or due, the
    // seam's acknowledgement back at zero, and all that for two more clocks.
    wire hs_idle   = !s_rst_q && !rst_flag && !rst_again && !rst_ack_sync[1];
    wire hs_ok     = hs_idle && (hs_quiet == 2'b11);
    // An ARM that finds the AXI side still finishing the last run waits for
    // it (unanswered), so the new run never sees that run's state.
    wire arm_hold  = (cmd_code == CMD_ARM) && hs_ok && (done_ack_s || aerr_s);
    wire cmd_new   = cmd_req_s && !s_ack && !arm_hold;
    wire running   = (s_state == S_RUN) && !s_rst_q;
    wire cmd_abort = cmd_new && running && (cmd_code == CMD_ABORT);
    wire ovf_now   = beat_full && fifo_full;
    wire take      = running && !cmd_abort && !ovf_now;
    // The ring holds a power of two of samples, (c_mask >> SB_LOG2) + 1, and idx
    // steps by one per take from 0, so the first take where idx + 1 reaches
    // the capacity is the one where idx equals capacity - 1.
    // (AXI_ADDR_W is at most 40, so the widening is never zero bits.)
    wire [CNT_W-1:0] cap_m1    = {{(CNT_W-AXI_ADDR_W){1'b0}}, c_mask} >> SB_LOG2;
    wire             ring_last = (idx == cap_m1);
    wire limit_hit = take && (idx == {{(CNT_W-1){1'b1}}, 1'b0});  // last countable sample
    wire cmd_trig  = cmd_new && (cmd_code == CMD_TRIG) && take && !triggered;
    // trigger_in counts from the first take once the ring is full when
    // TRIG_CFG[1] asks for it (ring_full rises the clock after that take).
    wire trig_in_ok = c_trig_en && (!c_wait_full || ring_full);
    wire trig_now  = take && !triggered && ((trig_in_ok && trigger_in) || cmd_trig);
    wire last_now  = (trig_now && c_post == 32'd0) || (take && triggered && c_post == 32'd1) ||
                     limit_hit;
    // ARM is refused from the first clock of a reset until the seam has
    // seen it and the handshake is back at rest, so an ARM the seam sent
    // before it knew of the reset can never start a run.
    wire arm_ok    = hs_ok && (s_state == S_IDLE || s_state == S_DONE) && !fifo_wr_busy &&
                     (dly_fill >= k_align);
    wire arm_exec  = cmd_new && (cmd_code == CMD_ARM) && arm_ok;
    assign arm_take_out   = arm_exec;
    assign trig_ready_out = armed_out && trig_in_ok;
    wire cmd_ok    = (cmd_code == CMD_ARM)   ? arm_ok :
                     (cmd_code == CMD_ABORT) ? cmd_abort :
                     (cmd_code == CMD_TRIG)  ? cmd_trig : 1'b0;

    always @(posedge sample_clk) begin
        if (s_ack) begin
            if (!cmd_req_s)
                s_ack <= 1'b0;
        end else if (cmd_new) begin
            s_ack  <= 1'b1;
            s_nack <= !cmd_ok;
        end
        aerr_sync_s  <= {aerr_sync_s[0], a_err_live_w};
        // Reset notice: raised by every reset, dropped once out of reset and
        // acknowledged.  A reset met while the acknowledgement is still
        // returning to zero is remembered and raised again after it.
        rst_ack_sync <= {rst_ack_sync[0], rst_ack};
        if (s_rst_q) begin
            if (!rst_flag && rst_ack_sync[1]) begin
                rst_again <= 1'b1;
            end else begin
                rst_flag  <= 1'b1;
                rst_again <= 1'b0;
            end
        end else if (rst_flag) begin
            if (rst_ack_sync[1])
                rst_flag <= 1'b0;
        end else if (rst_again && !rst_ack_sync[1]) begin
            rst_flag  <= 1'b1;
            rst_again <= 1'b0;
        end
        hs_quiet <= hs_idle ? {hs_quiet[0], 1'b1} : 2'b00;
    end

    wire                  push_run   = take && beat_full;
    wire                  push_flush = (s_state == S_FLUSH) && !s_rst_q && (pk_cnt != 0) && !fifo_full;
    // The run's results are published (and its end handshake closed) here.
    wire                  publish    = (s_state == S_END) && !s_rst_q && end_req && done_ack_s;
    wire                  fifo_wr_en = push_run || push_flush;
    wire [FIFO_W-1:0]     fifo_wr_data = push_run ? {{SLOT_W{1'b0}}, beat_now} : {pk_cnt, pk};

    // AXI-side results, static while done_ack is high
    reg                   a_err;
    reg  [31:0]           berr_count;
    reg  [1:0]            berr_first;

    // Ready for the seam: cleared at once by a reset (a status flop, read
    // only through the seam's synchronizer), so STATUS.resetting shows even
    // with sample_clk stopped; set again only once this side has finished
    // the reset handshake and would take an ARM, so the seam never launches
    // one it would refuse.
    always @(posedge sample_clk or posedge s_rst) begin
        if (s_rst)
            s_ready <= 1'b0;
        else
            s_ready <= !fifo_wr_busy && hs_ok;
    end

    // Run control: synchronous reset by s_rst_q.
    always @(posedge sample_clk) begin
        if (s_rst_q) begin
            s_state    <= S_IDLE;
            idx        <= {CNT_W{1'b0}};
            trig_idx   <= {CNT_W{1'b0}};
            pk_cnt     <= {SLOT_W{1'b0}};
            pk         <= {AXI_DATA_W{1'b0}};
            triggered  <= 1'b0;
            ovf        <= 1'b0;
            aborted    <= 1'b0;
            ring_full  <= 1'b0;
            limit      <= 1'b0;
            res_pub    <= 1'b0;
            c_post     <= 32'd0;
            c_align    <= ALIGN_DEFAULT;
            c_trig_en  <= 1'b0;
            c_wait_full <= 1'b0;
            dly_fill   <= {ALIGN_SEL_W{1'b0}};
            live       <= 8'd0;
        end else begin
            res_pub <= 1'b0;
            if (dly_fill != ALIGN_MAX)
                dly_fill <= dly_fill + 1'b1;

            if (arm_exec) begin
                    s_state    <= S_RUN;
                    idx        <= {CNT_W{1'b0}};
                    trig_idx   <= {CNT_W{1'b0}};
                    pk_cnt     <= {SLOT_W{1'b0}};
                    triggered  <= 1'b0;
                    ovf        <= 1'b0;
                    aborted    <= 1'b0;
                    ring_full  <= 1'b0;
                    limit      <= 1'b0;
                    c_post     <= k_post;
                    c_align    <= k_align;
                    c_trig_en  <= k_trig_en;
                    c_wait_full <= k_wait_full;
            end

            case (s_state)
                S_RUN: begin
                    if (cmd_abort) begin
                        aborted <= 1'b1;
                        s_state <= S_FLUSH;
                    end else if (ovf_now) begin
                        // The memory fell behind.  This sample is the first
                        // lost; the SPB-1 before it are flushed.
                        ovf     <= 1'b1;
                        s_state <= S_FLUSH;
                    end else begin
                        idx <= idx + 1'b1;
                        if (ring_last)
                            ring_full <= 1'b1;
                        // c_post is POSTTRIG at the first take after the
                        // trigger and reaches 1 on the trigger + POSTTRIG th.
                        if (triggered)
                            c_post <= c_post - 32'd1;
                        if (beat_full) begin
                            pk_cnt <= {SLOT_W{1'b0}};
                        end else begin
                            pk     <= beat_now;
                            pk_cnt <= pk_cnt + 1'b1;
                        end
                        if (trig_now) begin
                            triggered <= 1'b1;
                            trig_idx  <= idx;
                        end
                        if (limit_hit)
                            limit <= 1'b1;
                        if (last_now) begin
                            s_state <= S_FLUSH;
                        end
                    end
                end
                S_FLUSH: begin
                    // Write the partial last beat, waiting for room if needed
                    // (no samples are being taken any more).
                    if (pk_cnt == 0 || !fifo_full) begin
                        pk_cnt  <= {SLOT_W{1'b0}};
                        s_state <= S_END;
                    end
                end
                S_END: begin
                    // Snapshot the results once the last write response is
                    // in (end handshake below), then publish them.
                    if (publish) begin
                        res_pub        <= 1'b1;
                        s_state        <= S_DONE;
                    end
                end
                default: ;
            endcase

            // The AXI error is read through this side too, so it can show
            // only during a run that started after the last one's AXI part
            // was over (see arm_hold).
            live <= {aerr_s && (s_state == S_RUN || s_state == S_FLUSH || s_state == S_END),
                     limit, ring_full, aborted, ovf, triggered,
                     (s_state == S_RUN) && !triggered,
                     (s_state == S_RUN || s_state == S_FLUSH || s_state == S_END)};
        end
    end

    // Shared state: survives sample_rst until the AXI side has drained.
    always @(posedge sample_clk or posedge s_core_rst) begin
        if (s_core_rst) begin
            beats     <= {PC_W{1'b0}};
            end_req   <= 1'b0;
            c_base    <= {AXI_ADDR_W{1'b0}};
            c_mask    <= {AXI_ADDR_W{1'b0}};
            push_bin  <= {PC_W{1'b0}};
            push_gray <= {PC_W{1'b0}};
            run_count <= 16'd0;
        end else begin
            if (arm_exec) begin
                beats  <= {PC_W{1'b0}};
                c_base <= k_base;
                c_mask <= k_mask;
            end else if (fifo_wr_en) begin
                beats <= beats + 1'b1;
            end
            if (fifo_wr_en) begin
                push_bin  <= push_bin + 1'b1;
                push_gray <= bin2gray(push_bin + 1'b1);
            end
            // End handshake: beats is final once the run is in S_END.
            if (s_state == S_END && !s_rst_q && !end_req && !done_ack_s)
                end_req <= 1'b1;
            else if (publish) begin
                end_req   <= 1'b0;
                run_count <= run_count + 1'b1;
            end
        end
    end

    // Result snapshot, then the toggle that tells the seam (one clock later,
    // so the snapshot is settled before the toggle can be seen).
    always @(posedge sample_clk) begin
        if (publish) begin
            res_trig_idx   <= trig_idx;
            res_end_idx    <= idx;        // idx stops at the end count
            res_trig       <= triggered;
            res_full       <= ring_full;
            res_ovf        <= ovf;
            res_abort      <= aborted;
            res_limit      <= limit;
            res_berr_count <= berr_count;
            res_berr_first <= berr_first;
            res_run_count  <= run_count + 16'd1;
        end
        if (res_pub)
            res_tog <= ~res_tog;
    end

    // =====================================================================
    //  Sample FIFO
    // =====================================================================
    wire [FIFO_W-1:0] fifo_rd_data;
    wire              fifo_rd_empty;
    wire              fifo_rd_en;

    fcapz_async_fifo #(
        .DATA_W(FIFO_W),
        .DEPTH(FIFO_DEPTH),
        .ASYNC_FIFO_IMPL(ASYNC_FIFO_IMPL),
        .XPM_FIFO_MEMORY_TYPE(XPM_FIFO_MEMORY_TYPE)
    ) u_fifo (
        .wr_clk(sample_clk), .wr_rst(s_core_rst),
        .wr_en(fifo_wr_en), .wr_data(fifo_wr_data), .wr_full(fifo_full),
        .wr_rst_busy(fifo_wr_busy), .wr_count(),
        .rd_clk(axi_clk), .rd_rst(a_fifo_rst),
        .rd_en(fifo_rd_en), .rd_data(fifo_rd_data), .rd_empty(fifo_rd_empty),
        .rd_rst_busy(), .rd_count()
    );

    // =====================================================================
    //  AXI4 write master (axi_clk)
    // =====================================================================
    localparam [1:0] A_IDLE = 2'd0,
                     A_RUN  = 2'd1,
                     A_ACK  = 2'd2;

    // Synchronizers, cleared during a core reset so nothing stale survives it
    (* ASYNC_REG = "TRUE" *) reg [1:0] end_req_sync;
    (* ASYNC_REG = "TRUE" *) reg [PC_W-1:0] push_sync1, push_sync2;
    initial begin
        end_req_sync = 2'b00;
        push_sync1   = {PC_W{1'b0}};
        push_sync2   = {PC_W{1'b0}};
    end
    always @(posedge axi_clk) begin
        if (core_rst_q) begin
            end_req_sync <= 2'b00;
            push_sync1   <= {PC_W{1'b0}};
            push_sync2   <= {PC_W{1'b0}};
        end else begin
            end_req_sync <= {end_req_sync[0], end_req};
            push_sync1   <= push_gray;
            push_sync2   <= push_sync1;
        end
    end
    wire            end_req_a = end_req_sync[1];
    wire [PC_W-1:0] push_a    = gray2bin(push_sync2);   // beats written, lags

    reg  [1:0]            a_state;
    reg                   a_done_ack;
    reg                   end_seen;
    // Beat counts of this run, modulo 2^PC_W.  Within a run, W beats sent <=
    // beats reserved <= beats pushed, and pushed - sent is what the FIFO
    // holds (fifo_rd_en is w_hs), less than 2^PC_W; so every difference and
    // equality between them below is exact.
    reg  [PC_W-1:0]       end_beats;      // beats pushed, final once end_seen
    reg  [PC_W-1:0]       res_beats;      // beats of bursts started this run
    reg  [PC_W-1:0]       res_total;      // the same, since core reset
    reg  [PC_W-1:0]       w_beats;        // W beats sent this run
    reg  [7:0]            w_in_burst;
    reg                   last_short;     // the last burst started is short
    reg  [3:0]            outstanding;    // bursts started, BRESP not yet in
    reg  [AXI_ADDR_W-1:0] a_base, a_mask, aw_off;
    reg                   awvalid_q;
    reg  [AXI_ADDR_W-1:0] awaddr_q;
    reg  [8:0]            awlen_q;        // beats of the pending AW

    assign done_ack = a_done_ack;

    // Live AXI error for STATUS, read through the capture side.  High only
    // while the AXI side works on a run (that start clears a_err); it falls
    // on the same edge as done_ack, and the capture side holds a new ARM
    // until it has seen both low, so an error never shows on the next run.
    reg a_err_live;
    initial a_err_live = 1'b0;
    always @(posedge axi_clk or posedge a_rst) begin
        if (a_rst)
            a_err_live <= 1'b0;
        else
            a_err_live <= a_err && !core_rst_q &&
                          (a_state == A_RUN || (a_state == A_ACK && end_req_a));
    end
    assign a_err_live_w = a_err_live;

    // Beats written to the FIFO and not yet given to a burst.  push_a lags
    // the writer, so this never overstates what is there.
    wire [PC_W-1:0]  avail     = push_a - res_total;
    wire [PC_W-1:0]  remaining = end_beats - res_beats;
    wire [8:0]       rem9      = remaining;   // < BURST_LEN when it is used
    wire full_burst_ready = (avail >= BURST_LEN) &&
                            (!end_seen || remaining >= BURST_LEN);
    wire last_burst_ready = end_seen && (remaining != 0) &&
                            (avail >= remaining);
    wire may_issue = (a_state == A_RUN) && !drain_q && !srst_req && !a_rst_q && !awvalid_q &&
                     (outstanding < MAX_OUTSTANDING) &&
                     (full_burst_ready || last_burst_ready);
    wire [8:0] issue_len = full_burst_ready ? BURST_LEN_9 : rem9;

    // A burst's W beats may go as soon as it is started, before or after
    // its AW is accepted (AXI4 A3.3.1).
    wire aw_hs   = awvalid_q && m_axi_awready;
    wire w_valid = (w_beats != res_beats) && !fifo_rd_empty;
    wire w_last  = (w_in_burst == BURST_LEN - 1) ||
                   (last_short && (w_beats + 1'b1 == res_beats));
    wire w_hs    = w_valid && m_axi_wready;
    wire b_hs    = m_axi_bvalid;          // bready is tied high
    assign a_quiet = (outstanding == 4'd0);
    wire run_complete = end_seen && (res_beats == end_beats) &&
                        (w_beats == end_beats) && a_quiet;

    assign fifo_rd_en = w_hs;

    // Partial-beat strobe from the FIFO's valid-sample count (0 = full)
    wire [SLOT_W-1:0] rd_slots = fifo_rd_data[AXI_DATA_W +: SLOT_W];
    reg  [BEAT_BYTES-1:0] wstrb_c;
    integer bl;
    always @(*) begin
        for (bl = 0; bl < BEAT_BYTES; bl = bl + 1)
            wstrb_c[bl] = (rd_slots == 0) || ((bl >> SB_LOG2) < rd_slots);
    end

    assign m_axi_awid    = {AXI_ID_W{1'b0}};
    assign m_axi_awaddr  = awaddr_q;
    assign m_axi_awlen   = awlen_q[7:0] - 8'd1;
    assign m_axi_awsize  = AWSIZE;
    assign m_axi_awburst = 2'b01;          // INCR
    assign m_axi_awlock  = 1'b0;
    assign m_axi_awcache = 4'b0011;        // normal, non-cacheable, bufferable
    assign m_axi_awprot  = 3'b000;
    assign m_axi_awqos   = 4'd0;
    assign m_axi_awvalid = awvalid_q;
    assign m_axi_wdata   = fifo_rd_data[AXI_DATA_W-1:0];
    assign m_axi_wstrb   = wstrb_c;
    assign m_axi_wlast   = w_last;
    assign m_axi_wvalid  = w_valid;
    assign m_axi_bready  = 1'b1;

    always @(posedge axi_clk or posedge a_rst) begin
        if (a_rst) begin
            a_state     <= A_IDLE;
            a_done_ack  <= 1'b0;
            end_seen    <= 1'b0;
            end_beats   <= {PC_W{1'b0}};
            res_beats   <= {PC_W{1'b0}};
            res_total   <= {PC_W{1'b0}};
            w_beats     <= {PC_W{1'b0}};
            w_in_burst  <= 8'd0;
            last_short  <= 1'b0;
            outstanding <= 4'd0;
            a_base      <= {AXI_ADDR_W{1'b0}};
            a_mask      <= {AXI_ADDR_W{1'b0}};
            aw_off      <= {AXI_ADDR_W{1'b0}};
            awvalid_q   <= 1'b0;
            awaddr_q    <= {AXI_ADDR_W{1'b0}};
            awlen_q     <= 9'd0;
            a_err       <= 1'b0;
            berr_count  <= 32'd0;
            berr_first  <= 2'b00;
        end else if (core_rst_q) begin
            // The bus is quiet (core_rst_q waits for that): back to idle
            // together with the FIFO.
            a_state     <= A_IDLE;
            a_done_ack  <= 1'b0;
            end_seen    <= 1'b0;
            res_beats   <= {PC_W{1'b0}};
            res_total   <= {PC_W{1'b0}};
            w_beats     <= {PC_W{1'b0}};
            w_in_burst  <= 8'd0;
            last_short  <= 1'b0;
            outstanding <= 4'd0;
            aw_off      <= {AXI_ADDR_W{1'b0}};
            awvalid_q   <= 1'b0;
            a_err       <= 1'b0;
            berr_count  <= 32'd0;
            berr_first  <= 2'b00;
        end else begin
            // ---- AW: a burst is started (its beats reserved) when AWVALID
            //      goes up
            if (aw_hs) begin
                awvalid_q <= 1'b0;
            end else if (may_issue) begin
                awvalid_q  <= 1'b1;
                awaddr_q   <= a_base | aw_off;
                awlen_q    <= issue_len;
                res_beats  <= res_beats + issue_len;
                res_total  <= res_total + issue_len;
                last_short <= (issue_len != BURST_LEN_9);
                aw_off     <= (aw_off + ({{(AXI_ADDR_W-9){1'b0}}, issue_len} << BEAT_LOG2)) & a_mask;
            end

            // ---- W
            if (w_hs) begin
                w_beats    <= w_beats + 1'b1;
                w_in_burst <= w_last ? 8'd0 : w_in_burst + 8'd1;
            end

            // ---- B
            case ({may_issue && !aw_hs, b_hs})
                2'b10: outstanding <= outstanding + 4'd1;
                2'b01: outstanding <= outstanding - 4'd1;
                default: ;
            endcase
            if (b_hs && m_axi_bresp != 2'b00) begin
                if (!a_err)
                    berr_first <= m_axi_bresp;
                a_err <= 1'b1;
                if (berr_count != 32'hFFFF_FFFF)
                    berr_count <= berr_count + 32'd1;
            end

            // ---- Run sequencing
            case (a_state)
                A_IDLE: if (!drain_q && !srst_req && !a_rst_q && (avail != 0 || end_req_a)) begin
                    // A new run: its settings are static until it is DONE.
                    a_state    <= A_RUN;
                    a_base     <= c_base;
                    a_mask     <= c_mask;
                    aw_off     <= {AXI_ADDR_W{1'b0}};
                    res_beats  <= {PC_W{1'b0}};
                    w_beats    <= {PC_W{1'b0}};
                    w_in_burst <= 8'd0;
                    last_short <= 1'b0;
                    end_seen   <= 1'b0;
                    a_err      <= 1'b0;
                    berr_count <= 32'd0;
                    berr_first <= 2'b00;
                end
                A_RUN: begin
                    if (end_req_a && !end_seen) begin
                        end_seen  <= 1'b1;
                        end_beats <= beats;
                    end
                    if (run_complete) begin
                        a_done_ack <= 1'b1;
                        a_state    <= A_ACK;
                    end
                end
                A_ACK: if (!end_req_a) begin
                    a_done_ack <= 1'b0;
                    a_state    <= A_IDLE;
                end
                default: a_state <= A_IDLE;
            endcase
        end
    end

    // =====================================================================
    //  Status and results in the seam (jtag_clk)
    // =====================================================================
    // The seam's copy of the last run's results.  done is set when a new
    // snapshot arrives and cleared by ARM or a capture-side reset.
    reg  [CNT_W-1:0] j_trig_idx, j_end_idx;
    reg  [31:0]      j_berr_count;
    reg  [1:0]       j_berr_first;
    reg  [15:0]      j_run_count;
    reg              j_trig, j_full, j_ovf, j_abort, j_limit, j_aerr;
    reg              j_done;
    initial j_done = 1'b0;
    always @(posedge jtag_clk) begin
        if (res_new_j) begin
            res_tog_seen <= res_tog_sync[1];
            j_trig_idx   <= res_trig_idx;
            j_end_idx    <= res_end_idx;
            j_berr_count <= res_berr_count;
            j_berr_first <= res_berr_first;
            j_run_count  <= res_run_count;
            j_trig       <= res_trig;
            j_full       <= res_full;
            j_ovf        <= res_ovf;
            j_abort      <= res_abort;
            j_limit      <= res_limit;
            j_aerr       <= (res_berr_count != 32'd0);
        end
        // A reset wins over results arriving in the same clock: they are
        // from before it.
        if (rst_new_j || !ready_j)
            j_done <= 1'b0;
        else if (res_new_j)
            j_done <= 1'b1;
        else if (arm_launch)
            j_done <= 1'b0;
        if (arm_launch)
            flags_stale <= 1'b1;
        else if (cmd_finished && !cmd_nack_j && cmd_code == CMD_ARM)
            flags_stale <= 1'b0;
        if (arm_launch)
            run_out <= 1'b1;
        else if (res_new_j || rst_new_j || !ready_j ||
                 (cmd_finished && cmd_nack_j && cmd_code == CMD_ARM))
            run_out <= 1'b0;
    end

    // {axi_err, limit, ring_full, aborted, ovf, triggered, armed, busy}; the
    // run flags masked while they are an earlier run's.
    wire [7:0] lv = live_sync2 & (flags_stale ? 8'b0000_0011 : 8'b1111_1111);
    wire [31:0] status_word = {
        19'd0,
        j_done ? j_limit : lv[6],               // 12 limit
        !ready_j | rst_new_j,                   // 11 resetting
        cmd_rejected,                           // 10
        cfg_err,                                // 9
        j_done ? j_abort : lv[4],               // 8 aborted
        j_done ? j_aerr  : lv[7],               // 7 axi_err
        j_done ? j_ovf   : lv[3],               // 6 overflow
        j_done ? j_full  : lv[5],               // 5 ring_full
        cmd_pending,                            // 4
        j_done,                                 // 3 done
        j_done ? j_trig  : lv[2],               // 2 triggered
        lv[1],                                  // 1 armed
        lv[0]                                   // 0 busy
    };

    wire [63:0] trig_idx64 = {{(64-CNT_W){1'b0}}, j_trig_idx};
    wire [63:0] end_idx64  = {{(64-CNT_W){1'b0}}, j_end_idx};
    // The launched run's settings: k_* change only at arm_launch, in this
    // clock domain, and never while a run is outstanding (run_out).
    wire [63:0] run_base64 = {{(64-AXI_ADDR_W){1'b0}}, k_base};
    wire [63:0] run_size64 = (k_gen == 32'd0) ? 64'd0 :
                             {{(64-AXI_ADDR_W){1'b0}}, k_mask} + 64'd1;

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            jtag_rdata <= 32'd0;
        end else begin
            case (jtag_addr)
                ADDR_VERSION:     jtag_rdata <= `FCAPZ_DCB_VERSION_REG;
                ADDR_STATUS:      jtag_rdata <= status_word;
                ADDR_SAMPLE_W:    jtag_rdata <= SAMPLE_W;
                ADDR_GEOMETRY:    jtag_rdata <= {MAX_OUTS_4, 3'd0, BURST_LEN_9, DATA_W_16};
                ADDR_FIFO_DEPTH:  jtag_rdata <= FIFO_DEPTH;
                ADDR_BASE_LO:     jtag_rdata <= r_base_lo;
                ADDR_BASE_HI:     jtag_rdata <= r_base_hi;
                ADDR_SIZE_LO:     jtag_rdata <= r_size_lo;
                ADDR_SIZE_HI:     jtag_rdata <= r_size_hi;
                ADDR_POSTTRIG:    jtag_rdata <= r_post;
                ADDR_ALIGN:       jtag_rdata <= {8'd0, ALIGN_MAX_8, 8'd0, r_align};
                ADDR_TRIG_CFG:    jtag_rdata <= {30'd0, r_wait_full, r_trig_en};
                ADDR_AXI_ADDR_W:  jtag_rdata <= AXI_ADDR_W;
                ADDR_TRIG_IDX_LO: jtag_rdata <= trig_idx64[31:0];
                ADDR_TRIG_IDX_HI: jtag_rdata <= trig_idx64[63:32];
                ADDR_END_IDX_LO:  jtag_rdata <= end_idx64[31:0];
                ADDR_END_IDX_HI:  jtag_rdata <= end_idx64[63:32];
                ADDR_BERR_COUNT:  jtag_rdata <= j_berr_count;
                ADDR_BERR_FIRST:  jtag_rdata <= {30'd0, j_berr_first};
                ADDR_RUN_COUNT:   jtag_rdata <= {16'd0, j_run_count};
                ADDR_FEATURES:    jtag_rdata <= FEATURES;
                ADDR_RUN_GEN:     jtag_rdata <= k_gen;
                ADDR_RUN_BASE_LO: jtag_rdata <= run_base64[31:0];
                ADDR_RUN_BASE_HI: jtag_rdata <= run_base64[63:32];
                ADDR_RUN_SIZE_LO: jtag_rdata <= run_size64[31:0];
                ADDR_RUN_SIZE_HI: jtag_rdata <= run_size64[63:32];
                ADDR_RUN_POST:    jtag_rdata <= k_post;
                ADDR_RUN_CFG:     jtag_rdata <= (k_gen == 32'd0) ? 32'd0 :
                                                {22'd0, k_wait_full, k_trig_en, k_align};
                ADDR_SEQ:         jtag_rdata <= seq;
                ADDR_OWNER:       jtag_rdata <= r_owner;
                ADDR_RUN_OWNER:   jtag_rdata <= k_owner;
                default:          jtag_rdata <= 32'd0;
            endcase
        end
    end

    // jtag_rd_en is not needed: every register reads without side effects.
    wire unused_rd_en = jtag_rd_en;
    wire [AXI_ID_W-1:0] unused_bid = m_axi_bid;

endmodule
