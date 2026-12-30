// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

// Project-wide version + per-core identity defines.  AUTO-generated from
// the canonical VERSION file at the repo root by tools/sync_version.py.
// CI verifies this header is in sync (`python tools/sync_version.py --check`).
`include "fcapz_version.vh"

// Per-bitstream id. The included header defines FCAPZ_BUILD_ID.
// rtl/fcapz_build_id.vh is 0. tools/gen_fcapz_build_id.py writes a
// per-bitstream copy; put that directory ahead of rtl/ on the include path.
`include "fcapz_build_id.vh"
`ifndef FCAPZ_BUILD_ID
  `define FCAPZ_BUILD_ID 32'h0000_0000
`endif

// ELA-style capture core with optional advanced features.
//
// Parameters:
//   SAMPLE_W     - probe width (1 to 256+ bits) per channel
//   DEPTH        - sample buffer depth
//   TRIG_STAGES  - trigger sequencer stages (1 = simple, 2-4 = sequencer)
//   STOR_QUAL    - storage qualification (0 = off, 1 = on)
//   NUM_CHANNELS - number of mutually-exclusive probe buses (default 1)
//   INPUT_PIPE   - number of pipeline register stages on probe_in (0 = none;
//                  built as 1 when EXT_TRIG_EN, to match the trigger_in sync)
//   TIMESTAMP_W  - timestamp counter width (0 = disabled, 32 or 48 = enabled)
//   NUM_SEGMENTS - number of capture segments (1 = single capture, >1 = segmented)
//   REL_COMPARE  - 1 enables relational trigger modes (<, >, <=, >=)
//   RLE_W        - run-length capture count width (0 = off, 1..16)
//   SEAM_RD_PIPE - 1 registers the DATA window address decode, so a window
//                  read answers on jtag_rdata three seam cycles after
//                  jtag_rd_en instead of two (register reads are unchanged).
//                  For front ends that clock the seam fast and can wait the
//                  extra cycle (fcapz_ela_axi); a JTAG front end cannot.

module fcapz_ela #(
    parameter SAMPLE_W    = 32,
    parameter DEPTH       = 1024,
    parameter TRIG_STAGES = 1,      // 1 = simple, 2-4 = sequencer
    parameter STOR_QUAL   = 0,      // 0 = off, 1 = storage qualification
    parameter NUM_CHANNELS = 1,     // probe mux channels (1 = single bus)
    parameter INPUT_PIPE  = 0,      // input pipeline stages (0 = none)
    parameter DECIM_EN    = 0,      // 0 = no decimation, 1 = enable
    parameter EXT_TRIG_EN = 0,      // 0 = no ext trigger ports, 1 = enable
    parameter TIMESTAMP_W = 0,      // timestamp width (0=off, 32 or 48)
    parameter NUM_SEGMENTS = 1,     // capture segments (1 = normal)
    parameter PROBE_MUX_W = 0,      // 0=disabled, >0=total probe width for runtime mux
    parameter STARTUP_ARM = 0,      // 1 = arm automatically after reset/programming
    parameter DEFAULT_TRIG_EXT = 0, // reset/default external trigger mode
    parameter REL_COMPARE = 0,      // 0=small/faster trigger, 1=enable < > <= >=
    parameter DUAL_COMPARE = 1,     // 0=A-only trigger compare, 1=enable comparator B
    parameter USER1_DATA_EN = 1,    // 0=disable slow USER1 DATA window readback
    parameter RLE_W = 0,            // 0=no run-length capture, 1..16=run-count width
    parameter WIDE_TRIG = 0,        // 0=trigger A value/mask are the low 32 bits only
                                    // (upper bits masked to 0); 1=make comparator A
                                    // programmable across the full SAMPLE_W via the
                                    // WIDE_SEL/WIDE_DATA indexed-word window.
    parameter READBACK_RAM = 1,     // 1=keep the readback-only upper bits of the
                                    // value/mask registers (SAMPLE_W < 32) in a small
                                    // inferred RAM (with the sequencer); 0=in flops.
                                    // Use 0 on families without async-read LUT RAM
                                    // (iCE40, Efinix).
    // Readable at ADDR_BUILD_ID. Comes from the included fcapz_build_id.vh
    // unless the instantiation overrides it.
    parameter BUILD_ID = `FCAPZ_BUILD_ID,
    // New parameters and ports go last, so that positional instantiations of
    // earlier releases keep their meaning.
    parameter SEAM_RD_PIPE = 0,     // 1=DATA window reads answer one seam cycle later
    parameter SPLIT_DATA_PORT = 0,  // 1=route DATA window reads to the separate seam
    parameter EXT_ARM_EN = 0        // 1=ext_snapshot/ext_stage/ext_arm arm the core
                                    // (fcapz_ela_deep); 0=they are ignored
) (
    input  wire                              sample_clk,
    input  wire                              sample_rst,
    input  wire [(PROBE_MUX_W > 0 ? PROBE_MUX_W : NUM_CHANNELS*SAMPLE_W)-1:0] probe_in,

    // External trigger I/O
    input  wire                 trigger_in,
    output wire                 trigger_out,
    output wire                 armed_out,

    input  wire                 jtag_clk,
    input  wire                 jtag_rst,
    input  wire                 jtag_wr_en,
    input  wire                 jtag_rd_en,
    input  wire [15:0]          jtag_addr,
    input  wire [31:0]          jtag_wdata,
    output reg  [31:0]          jtag_rdata,

    // Burst read port (jtag_clk domain, active when done=1)
    input  wire                      burst_rd_active,
    input  wire [$clog2(DEPTH)-1:0] burst_rd_addr,
    output wire [SAMPLE_W-1:0]      burst_rd_data,
    // Timestamps, or run counts when the burst asks for them (BURST_PTR[30]).
    output wire [((TIMESTAMP_W > 0) ? TIMESTAMP_W : (RLE_W > 0) ? RLE_W : 1)-1:0] burst_rd_ts_data,
    output reg                       burst_start,
    output reg                       burst_timestamp,
    output reg  [$clog2(DEPTH)-1:0]  burst_start_ptr,

    // Optional DATA window read port, in the same clock domain as jtag_*.
    input  wire                 data_rd_en,
    input  wire [15:0]          data_addr,
    output wire [31:0]          data_rdata,

    // Level capture-complete / interrupt source, in the jtag_clk (seam) domain.
    // Mirrors the STATUS `done` bit: set when a capture completes, cleared when
    // the host writes CTRL arm/reset. Already synchronized to the seam clock, so
    // in the AXI wrapper (jtag_clk = axi_clk) it is a ready-made level IRQ. Left
    // open by the JTAG wrapper (no interface change for existing users).
    output wire                 done_out,

    // Deep capture hooks, for fcapz_ela_deep.  The inputs are ignored unless
    // EXT_ARM_EN; other instantiations tie them to 0.  They arm the core as a
    // CTRL ARM does, in three steps owned by the embedding wrapper:
    // ext_snapshot takes the settings into *_hold (as the CTRL write would),
    // ext_stage copies them into *_stage, and ext_arm, one sample clock after
    // ext_stage, arms with them.  *_hold must not change from ext_snapshot to
    // ext_arm (the wrapper drops CTRL writes, the only other snapshot).
    input  wire                 ext_snapshot,  // jtag_clk
    input  wire                 ext_stage,     // sample_clk
    input  wire                 ext_arm,       // sample_clk
    // The sample the trigger decision of this clock describes (the one the
    // RAM would store), and the clock that commits the trigger on it.
    output wire [SAMPLE_W-1:0]  tap_sample,
    output wire                 tap_trigger
);

    // ---- Address map -------------------------------------------------------
    localparam ADDR_VERSION     = 16'h0000;
    localparam ADDR_CTRL        = 16'h0004;
    localparam ADDR_STATUS      = 16'h0008;
    localparam ADDR_SAMPLE_W    = 16'h000C;
    localparam ADDR_DEPTH       = 16'h0010;
    localparam ADDR_PRETRIG     = 16'h0014;
    localparam ADDR_POSTTRIG    = 16'h0018;
    localparam ADDR_CAPTURE_LEN = 16'h001C;
    localparam ADDR_TRIG_MODE   = 16'h0020;
    localparam ADDR_TRIG_VALUE  = 16'h0024;
    localparam ADDR_TRIG_MASK   = 16'h0028;
    localparam ADDR_BURST_PTR   = 16'h002C;
    // Storage qualification registers (only used when STOR_QUAL=1)
    localparam ADDR_SQ_MODE     = 16'h0030;
    localparam ADDR_SQ_VALUE    = 16'h0034;
    localparam ADDR_SQ_MASK     = 16'h0038;
    localparam ADDR_FEATURES    = 16'h003C;
    // Sequencer stage registers (only used when TRIG_STAGES > 1)
    // Stage N: CFG       = 0x0040 + N*20
    //          VALUE_A   = 0x0044 + N*20
    //          MASK_A    = 0x0048 + N*20
    //          VALUE_B   = 0x004C + N*20
    //          MASK_B    = 0x0050 + N*20
    localparam ADDR_SEQ_BASE    = 16'h0040;
    localparam SEQ_STRIDE       = 20;  // 5 registers x 4 bytes
    // Channel mux registers
    localparam ADDR_CHAN_SEL    = 16'h00A0;  // RW: active channel (0..NUM_CHANNELS-1)
    localparam ADDR_NUM_CHAN    = 16'h00A4;  // RO: NUM_CHANNELS parameter value
    // Phase 1: decimation
    localparam ADDR_DECIM       = 16'h00B0;  // RW: 24-bit decimation ratio
    // Phase 2: external trigger
    localparam ADDR_TRIG_EXT    = 16'h00B4;  // RW: [1:0] ext trigger mode
    // Phase 4: segmented memory
    localparam ADDR_NUM_SEGMENTS = 16'h00B8; // RO
    localparam ADDR_SEG_STATUS  = 16'h00BC;  // RO
    localparam ADDR_SEG_SEL     = 16'h00C0;  // RW
    localparam ADDR_SEG_START   = 16'h00C8;  // RO: seg_start_ptr[seg_sel] (CDC readback)
    // Phase 3: timestamp
    localparam ADDR_TIMESTAMP_W = 16'h00C4;  // RO
    // Probe mux registers (only used when PROBE_MUX_W > 0)
    localparam ADDR_PROBE_SEL   = 16'h00AC;  // RW: [7:0] slice index
    localparam ADDR_PROBE_MUX_W = 16'h00D0;  // RO: PROBE_MUX_W parameter
    localparam ADDR_TRIG_DELAY  = 16'h00D4;  // RW: [15:0] post-trigger delay
                                             // (sample-clock cycles between
                                             // trigger event and committed
                                             // trigger sample; default 0)
    localparam ADDR_STARTUP_ARM = 16'h00D8;  // RW: [0] auto-arm after reset
    localparam ADDR_TRIG_HOLDOFF = 16'h00DC; // RW: [15:0] ignore triggers for
                                             // sample-clock cycles after arm/re-arm
    localparam ADDR_COMPARE_CAPS = 16'h00E0; // RO: compare modes implemented
    // Wide-trigger indexed-word window (only used when WIDE_TRIG=1).  Program
    // comparator A's value/mask beyond the low 32 bits: write WIDE_SEL to pick
    // {word index, value-or-mask}, then WIDE_DATA to load that 32-bit word.
    localparam ADDR_WIDE_SEL    = 16'h00E4;  // RW: [0]=mask(1)/value(0), [7:4]=word
    // Reads report the probe layout ID. Writes program the selected wide word.
    localparam ADDR_BUILD_ID    = 16'h00F0;
    localparam ADDR_WIDE_DATA   = 16'h00F0;
    // RW (USER1_DATA_EN): word offset added to every DATA / timestamp window
    // read, so a host can page through windows the 16-bit address cannot reach.
    localparam ADDR_DATA_OFFSET = 16'h00F4;
    // RO: [15:0] capture generation (COMPARE_CAPS bit 21); see capture_gen.
    localparam ADDR_CAPTURE_GEN = 16'h00F8;
    // Run-length capture (RLE_W > 0).  RLE_CTRL[0] enables it (taken on
    // arm); RLE_CTRL[1] makes the timestamp DATA window return run counts.
    localparam ADDR_RLE_CTRL    = 16'h00A8;  // RW
    localparam ADDR_RLE_W       = 16'h00CC;  // RO: RLE_W (0 = no RLE)
    // RLE only: also end the post-trigger window this many sample clocks
    // after the trigger commit (0 = entries only).  Taken on arm.
    localparam ADDR_RLE_POST_CLKS = 16'h0090;  // RW

    // Continuous (segment ring) capture, segmented builds only.
    localparam ADDR_STREAM_CTRL    = 16'h0094;  // RW: [0] ring, [1] raw blocks, [5:4] STREAM_DATA index
    localparam ADDR_STREAM_RELEASE = 16'h0098;  // RW: {session[7:0], release-through seq[23:0]}
    localparam ADDR_STREAM_DATA    = 16'h009C;  // RO: field STREAM_CTRL[5:4] selects
    localparam ADDR_STREAM_STATUS  = 16'h00FC;  // RO: stream flags
    localparam ADDR_DATA_BASE   = 16'h0100;
    // Widened first: bit 1 of a one-bit override such as 1'b1 would be X.
    localparam [31:0] DEFAULT_TRIG_EXT_W = DEFAULT_TRIG_EXT;
    localparam [1:0] DEFAULT_TRIG_EXT_MODE = DEFAULT_TRIG_EXT_W[1:0];

    // ---- Parameter assertions (simulation) ------------------------------------
    initial begin
        if (DEPTH & (DEPTH - 1))
            $error("fcapz_ela: DEPTH must be a power of 2 (got %0d)", DEPTH);
        if (NUM_SEGMENTS > 1 && (DEPTH % NUM_SEGMENTS != 0))
            $error("fcapz_ela: DEPTH must be divisible by NUM_SEGMENTS (%0d)", NUM_SEGMENTS);
        if (TRIG_STAGES < 1 || TRIG_STAGES > 4)
            $error("fcapz_ela: TRIG_STAGES must be 1-4 (got %0d)", TRIG_STAGES);
        if (SAMPLE_W < 1)
            $error("fcapz_ela: SAMPLE_W must be >= 1");
        if (SAMPLE_W > 256)
            $error("fcapz_ela: SAMPLE_W must be <= 256 (got %0d)", SAMPLE_W);
        if (DEFAULT_TRIG_EXT < 0 || DEFAULT_TRIG_EXT > 3)
            $error("fcapz_ela: DEFAULT_TRIG_EXT must be 0-3 (got %0d)", DEFAULT_TRIG_EXT);
        if (RLE_W < 0 || RLE_W > 16)
            $error("fcapz_ela: RLE_W must be 0-16 (got %0d)", RLE_W);
        if (TIMESTAMP_W > 0 && RLE_W > TIMESTAMP_W)
            $error("fcapz_ela: RLE_W (%0d) must not exceed TIMESTAMP_W (%0d)",
                   RLE_W, TIMESTAMP_W);
    end

    // Synthesis-safe upper-bound trap for SAMPLE_W
    generate
        if (SAMPLE_W > 256)
            SAMPLE_W_must_be_at_most_256 _sample_w_check_FAILED();
        // Counts share the timestamp lane of a core that has one, so they
        // must fit it.
        if (RLE_W > 16)
            RLE_W_must_be_at_most_16 _rle_w_check_FAILED();
        if (TIMESTAMP_W > 0 && RLE_W > TIMESTAMP_W)
            RLE_W_must_not_exceed_TIMESTAMP_W _rle_ts_w_check_FAILED();
    endgenerate

    localparam PTR_W = $clog2(DEPTH);
    localparam LEN_W = $clog2(DEPTH+1);
    localparam [LEN_W-1:0] LEN_ONE = 1;
    localparam [LEN_W-1:0] LEN_TWO = 2;
    // Used by the single-segment pre-arm rolling buffer. Keep this explicit
    // instead of slicing DEPTH, because power-of-two DEPTH would truncate to 0.
    localparam [PTR_W-1:0] DEPTH_LAST = DEPTH - 1;
    localparam [LEN_W-1:0] DEPTH_LEN = DEPTH;
    localparam WORDS_PER_SAMPLE = (SAMPLE_W + 31) / 32;
    localparam SEQ_STATE_W = (TRIG_STAGES > 1) ? $clog2(TRIG_STAGES) : 1;
    // Probe pipeline stages actually built.  The external trigger needs a
    // 2-FF synchronizer, so it reaches the capture decision 2 samples after
    // its edge; a probe path of PROBE_PIPE input stages plus the registered
    // compare must be at least that long for the trigger to mark the sample
    // driven with it.  A core with EXT_TRIG_EN and INPUT_PIPE = 0 is
    // therefore built with one input stage.
    localparam PROBE_PIPE = (EXT_TRIG_EN != 0 && INPUT_PIPE == 0) ? 1 : INPUT_PIPE;
    // PROBE_PIPE also registers compare hits so REL_COMPARE comparators stay
    // off the capture-control critical path. This adds one trigger-decision
    // cycle whenever probe input pipelining is enabled.
    localparam COMPARE_PIPE = (PROBE_PIPE >= 1) ? 1 : 0;
    // Extra trigger_in stages beyond the 2-FF synchronizer so an external
    // trigger reaches the capture decision with the same latency as the probe
    // sample it marks (PROBE_PIPE + COMPARE_PIPE, at least 2 with EXT_TRIG_EN).
    localparam EXT_ALIGN = (PROBE_PIPE + COMPARE_PIPE > 2) ? (PROBE_PIPE + COMPARE_PIPE - 2) : 0;
    // Sample clocks after an arm that switches channel or probe slice before
    // the stored sample and both compare operands come from the new one.
    localparam SEL_FLUSH_LEN = PROBE_PIPE + COMPARE_PIPE + 1;
    localparam SEL_FLUSH_W = $clog2(SEL_FLUSH_LEN + 1);
    localparam HAS_DUAL_COMPARE = (DUAL_COMPARE != 0);
    localparam HAS_USER1_DATA = (USER1_DATA_EN != 0);
    localparam HAS_SEQUENCER = (TRIG_STAGES > 1);
    localparam HAS_STOR_QUAL = (STOR_QUAL != 0);
    // Wide programmable comparator A only makes sense above 32 bits.
    localparam HAS_WIDE_TRIG = (WIDE_TRIG != 0) && (SAMPLE_W > 32);
    // Reset value of an active comparator mask: ones on the bits the host
    // can program (the low 32, or every bit of comparator A with WIDE_TRIG),
    // zero above, as every ARM loads them.  The bits above 32 are then
    // constant, so synthesis trims those comparators to 32 bits.
    localparam [SAMPLE_W-1:0] NARROW_MASK_ONES =
        {SAMPLE_W{1'b1}} >> ((SAMPLE_W > 32) ? (SAMPLE_W - 32) : 0);
    localparam [SAMPLE_W-1:0] TRIG_MASK_ONES =
        HAS_WIDE_TRIG ? {SAMPLE_W{1'b1}} : NARROW_MASK_ONES;
    localparam HAS_DECIM = (DECIM_EN != 0);
    localparam HAS_EXT_TRIG = (EXT_TRIG_EN != 0);
    localparam HAS_SEGMENTS = (NUM_SEGMENTS > 1);
    localparam HAS_CHANNEL_MUX = (NUM_CHANNELS > 1);
    localparam HAS_PROBE_MUX = (PROBE_MUX_W > 0);
    localparam TS_MUX_W = (TIMESTAMP_W > 0) ? TIMESTAMP_W : 1;
    localparam HAS_RLE = (RLE_W > 0);
    localparam RLE_DATA_W = HAS_RLE ? RLE_W : 1;
    // Aux lane (timestamp burst lane and DATA window): timestamps, or run
    // counts on a core without timestamps.
    localparam AUX_W = (TIMESTAMP_W > 0) ? TIMESTAMP_W : RLE_W;
    // RLE_POST_CLKS width: the most clocks a post-trigger window of entries
    // can span ((DEPTH - 1) * 2^RLE_W < 2^(LEN_W + RLE_W)), capped at 32.
    localparam POST_CLK_W = !HAS_RLE ? 1 : (LEN_W + RLE_W > 32) ? 32 : LEN_W + RLE_W;
    localparam [POST_CLK_W:0] POST_CLK_TWO = 2;
    // A clock limit can end a segment short, so segmented RLE builds keep
    // each segment's entry count for CAPTURE_LEN.
    localparam HAS_RLE_SEG_LEN = HAS_RLE && HAS_SEGMENTS;
    localparam HAS_AUX = (AUX_W > 0);
    localparam AUX_DATA_W = HAS_AUX ? AUX_W : 1;

    // Phase 4: segment derived params
    localparam SEG_DEPTH = DEPTH / NUM_SEGMENTS;
    localparam SEG_PTR_W = $clog2(SEG_DEPTH);
    localparam SEG_IDX_W = (NUM_SEGMENTS > 1) ? $clog2(NUM_SEGMENTS) : 1;
    localparam [PTR_W-1:0] SEG_DEPTH_LAST = SEG_DEPTH - 1;
    localparam [PTR_W-1:0] SEG_DEPTH_MASK = SEG_DEPTH - 1;

    // Static assert: SEG_DEPTH must be a power-of-two (bitmask wrap arithmetic)
    generate
        if (SEG_DEPTH != 0 && (SEG_DEPTH & (SEG_DEPTH - 1)) != 0) begin : g_bad_seg_depth
            SEG_DEPTH_must_be_power_of_two invalid();
        end
    endgenerate

    // Timestamp words per entry
    localparam TS_WORDS = (TIMESTAMP_W > 0) ? ((TIMESTAMP_W + 31) / 32) : 0;
    localparam TS_WORDS_SAFE = (TIMESTAMP_W > 0) ? ((TIMESTAMP_W + 31) / 32) : 1;
    localparam AUX_WORDS_SAFE = HAS_AUX ? ((AUX_W + 31) / 32) : 1;
    // Words in the DATA window and the auxiliary (timestamp / run count)
    // window after it.
    localparam DATA_WINDOW_WORDS = DEPTH * WORDS_PER_SAMPLE
                                 + (HAS_AUX ? DEPTH * AUX_WORDS_SAFE : 0);
    localparam DATA_OFFSET_W = $clog2(DATA_WINDOW_WORDS + 1);

    // DATA-window division by a constant word count d. A divider for a d that
    // is not a power of two (96-bit samples: d = 3) is a long carry chain that
    // does not fit a fast seam clock. For a word index w < n,
    // q = (w * M) >> K with M = ceil(2^K / d) is exact when
    // (n - 1) * (d*M - 2^K) < 2^K; dw_div_k returns the smallest such K
    // (at most 30). A power of two gives M = 1, a plain shift.
    function integer dw_div_k;
        input integer d;
        input integer n;
        integer k, p, m;
        begin
            dw_div_k = 30;
            for (k = 30; k >= 0; k = k - 1) begin
                p = 1 << k;
                m = p / d + ((p % d) != 0);
                if ((n - 1) * (d * m - p) < p)
                    dw_div_k = k;
            end
        end
    endfunction

    // Words in each sub-window; a word index at or past one is out of bounds.
    localparam integer DW_S_WORDS = DEPTH * WORDS_PER_SAMPLE;
    localparam integer DW_T_WORDS = DEPTH * AUX_WORDS_SAFE;
    localparam integer DW_MAX_WORDS = (DW_S_WORDS > DW_T_WORDS) ? DW_S_WORDS : DW_T_WORDS;
    localparam integer DW_IDX_W = $clog2(DW_MAX_WORDS);
    localparam integer DW_S_K = dw_div_k(WORDS_PER_SAMPLE, DW_S_WORDS);
    localparam [28:0]  DW_S_M = (1 << DW_S_K) / WORDS_PER_SAMPLE
                              + (((1 << DW_S_K) % WORDS_PER_SAMPLE) != 0);
    localparam integer DW_T_K = dw_div_k(AUX_WORDS_SAFE, DW_T_WORDS);
    localparam [28:0]  DW_T_M = (1 << DW_T_K) / AUX_WORDS_SAFE
                              + (((1 << DW_T_K) % AUX_WORDS_SAFE) != 0);

    // Probe mux derived params
    localparam PROBE_MUX_SLICES = (PROBE_MUX_W > 0) ? (PROBE_MUX_W / SAMPLE_W) : 0;

    // Feature flags: [3:0]=TRIG_STAGES, [4]=STOR_QUAL, [5]=HAS_DECIM,
    //                [6]=HAS_EXT_TRIG, [7]=HAS_TIMESTAMP,
    //                [15:8]=NUM_CHANNELS, [23:16]=NUM_SEGMENTS, [31:24]=TIMESTAMP_W
    localparam [31:0] FEATURES = {TIMESTAMP_W[7:0], NUM_SEGMENTS[7:0], NUM_CHANNELS[7:0],
                                  (TIMESTAMP_W > 0) ? 1'b1 : 1'b0,
                                  HAS_EXT_TRIG ? 1'b1 : 1'b0,
                                  HAS_DECIM ? 1'b1 : 1'b0,
                                  STOR_QUAL[0], TRIG_STAGES[3:0]};
    localparam [31:0] COMPARE_MODE_CAPS =
        (REL_COMPARE != 0) ? 32'h0000_01FF : 32'h0000_01C3;
    localparam [31:0] COMPARE_CAPS =
        COMPARE_MODE_CAPS | 32'h0002_0000 |
        (HAS_DUAL_COMPARE ? 32'h0001_0000 : 32'h0000_0000) |
        (HAS_WIDE_TRIG ? 32'h0004_0000 : 32'h0000_0000) |  // bit18: wide comparator A
        32'h0008_0000 |  // bit19: timestamp window base decoded at full width
        (HAS_USER1_DATA ? 32'h0010_0000 : 32'h0000_0000) |  // bit20: DATA_OFFSET
        32'h0020_0000 |  // bit21: CAPTURE_GEN
        32'h0040_0000 |  // bit22: SQ_MODE is compare mode + 1
        (HAS_SEGMENTS ? 32'h0080_0000 : 32'h0000_0000);  // bit23: segment ring (STREAM_*)

    // ---- Compare mode encoding -----------------------------------------------
    // CMP_MODE[3:0]: 0=EQ 1=NEQ 2=LT 3=GT 4=LEQ 5=GEQ 6=RISING 7=FALLING 8=CHANGED
    // COMBINE[1:0]:  0=A_only 1=B_only 2=A_AND_B 3=A_OR_B

    // ---- JTAG-domain registers ---------------------------------------------
    reg [31:0] jtag_ctrl;
    reg [31:0] jtag_pretrig_len;
    reg [31:0] jtag_posttrig_len;
    reg [31:0] jtag_trig_mode;   // legacy: [0]=value_match [1]=edge_detect
    reg [31:0] jtag_trig_value;  // legacy: comparator A value (stage 0)
    reg [31:0] jtag_trig_mask;   // legacy: comparator A mask (stage 0)
    reg        jtag_startup_arm;
    reg [15:0] jtag_trig_holdoff;
    reg [15:0] jtag_trig_delay;  // post-trigger delay (sample clocks)
    // Zero-extended to SAMPLE_W for sync pipeline.
    // SAMPLE_W <= 32: direct truncation (Verilog replication count cannot be 0,
    //   so the ternary trick is avoided — assign from a wider intermediate).
    // SAMPLE_W > 32:  zero-pad upper bits.
    // Wide comparator-A words (only meaningful when HAS_WIDE_TRIG).  Word 0
    // mirrors the legacy 32-bit ADDR_TRIG_VALUE/MASK registers; higher words
    // are loaded through the WIDE_SEL/WIDE_DATA window.  Unused when WIDE_TRIG=0
    // (no readers/writers -> optimized away).
    reg [7:0]  jtag_wide_sel;                       // [0]=mask/value, [7:4]=word
    reg [31:0] wide_va [0:WORDS_PER_SAMPLE-1];      // comparator A value words
    reg [31:0] wide_ma [0:WORDS_PER_SAMPLE-1];      // comparator A mask words

    wire [SAMPLE_W-1:0] jtag_trig_value_w;
    wire [SAMPLE_W-1:0] jtag_trig_mask_w;
    generate
        if (SAMPLE_W <= 32) begin : g_trig_narrow
            assign jtag_trig_value_w = jtag_trig_value[SAMPLE_W-1:0];
            assign jtag_trig_mask_w  = jtag_trig_mask[SAMPLE_W-1:0];
        end else if (HAS_WIDE_TRIG) begin : g_trig_wideprog
            // Assemble the full-width value/mask from the per-word registers.
            wire [WORDS_PER_SAMPLE*32-1:0] va_flat, ma_flat;
            genvar wk;
            for (wk = 0; wk < WORDS_PER_SAMPLE; wk = wk + 1) begin : g_wide_words
                assign va_flat[wk*32 +: 32] = wide_va[wk];
                assign ma_flat[wk*32 +: 32] = wide_ma[wk];
            end
            assign jtag_trig_value_w = va_flat[SAMPLE_W-1:0];
            assign jtag_trig_mask_w  = ma_flat[SAMPLE_W-1:0];
        end else begin : g_trig_wide
            // Legacy: only the low 32 bits are programmable; upper bits masked 0.
            assign jtag_trig_value_w = {{(SAMPLE_W-32){1'b0}}, jtag_trig_value};
            assign jtag_trig_mask_w  = {{(SAMPLE_W-32){1'b0}}, jtag_trig_mask};
        end
    endgenerate

    reg [7:0] jtag_chan_sel;   // active channel (jtag_clk domain)

    reg arm_toggle_jtag;
    reg reset_toggle_jtag;

    // Storage qualification JTAG registers
    reg [31:0] jtag_sq_mode;   // [3:0]=compare mode + 1, 0=off
    reg [31:0] jtag_sq_value;
    reg [31:0] jtag_sq_mask;
    wire [SAMPLE_W-1:0] jtag_sq_value_w;
    wire [SAMPLE_W-1:0] jtag_sq_mask_w;
    generate
        if (SAMPLE_W <= 32) begin : g_sq_narrow
            assign jtag_sq_value_w = jtag_sq_value[SAMPLE_W-1:0];
            assign jtag_sq_mask_w  = jtag_sq_mask[SAMPLE_W-1:0];
        end else begin : g_sq_wide
            assign jtag_sq_value_w = {{(SAMPLE_W-32){1'b0}}, jtag_sq_value};
            assign jtag_sq_mask_w  = {{(SAMPLE_W-32){1'b0}}, jtag_sq_mask};
        end
    endgenerate

    // Per-stage sequencer JTAG registers
    // Stage 0's FINAL bit (12) is stored inverted, here and in
    // seq_cfg_hold: its reset value 1 is then a stored 0, the one
    // seq_cfg_hold resets to.
    localparam [31:0] SEQ0_CFG_FLIP = 32'h0000_1000;
    reg [31:0] jtag_seq_cfg     [0:TRIG_STAGES-1];
    reg [31:0] jtag_seq_value_a [0:TRIG_STAGES-1];
    reg [31:0] jtag_seq_mask_a  [0:TRIG_STAGES-1];
    reg [31:0] jtag_seq_value_b [0:TRIG_STAGES-1];
    reg [31:0] jtag_seq_mask_b  [0:TRIG_STAGES-1];
    // Zero-extended per-stage wires (same generate pattern as trig/sq above)
    wire [SAMPLE_W-1:0] jtag_seq_value_a_w [0:TRIG_STAGES-1];
    wire [SAMPLE_W-1:0] jtag_seq_mask_a_w  [0:TRIG_STAGES-1];
    wire [SAMPLE_W-1:0] jtag_seq_value_b_w [0:TRIG_STAGES-1];
    wire [SAMPLE_W-1:0] jtag_seq_mask_b_w  [0:TRIG_STAGES-1];
    genvar gi;
    generate
        for (gi = 0; gi < TRIG_STAGES; gi = gi + 1) begin : g_seq_w
            if (SAMPLE_W <= 32) begin : g_narrow
                assign jtag_seq_value_a_w[gi] = jtag_seq_value_a[gi][SAMPLE_W-1:0];
                assign jtag_seq_mask_a_w[gi]  = jtag_seq_mask_a[gi][SAMPLE_W-1:0];
                assign jtag_seq_value_b_w[gi] = jtag_seq_value_b[gi][SAMPLE_W-1:0];
                assign jtag_seq_mask_b_w[gi]  = jtag_seq_mask_b[gi][SAMPLE_W-1:0];
            end else begin : g_wide
                assign jtag_seq_value_a_w[gi] = {{(SAMPLE_W-32){1'b0}}, jtag_seq_value_a[gi]};
                assign jtag_seq_mask_a_w[gi]  = {{(SAMPLE_W-32){1'b0}}, jtag_seq_mask_a[gi]};
                assign jtag_seq_value_b_w[gi] = {{(SAMPLE_W-32){1'b0}}, jtag_seq_value_b[gi]};
                assign jtag_seq_mask_b_w[gi]  = {{(SAMPLE_W-32){1'b0}}, jtag_seq_mask_b[gi]};
            end
        end
    endgenerate

    // Phase 1: decimation register
    reg [23:0] jtag_decim;

    // Phase 2: external trigger mode register
    reg [1:0] jtag_trig_ext;

    // Phase 4: segment select register
    reg [SEG_IDX_W-1:0] jtag_seg_sel;

    // Probe mux: slice select register (jtag_clk domain)
    reg [7:0] jtag_probe_sel;

    // Run-length capture: [0]=enable, [1]=DATA window reads counts
    reg [1:0] jtag_rle_ctrl;
    reg       burst_rle;      // this burst reads run counts
    reg [POST_CLK_W-1:0] jtag_rle_post_clks;  // 0 = no clock limit

    // ---- CDC sync registers ------------------------------------------------
    // sync1 -> sync2 synchronize the toggles.  A toggle reaching sync2 stages
    // the settings (cfg_stage_en); sync3 ^ sync4 then pulses with them in place.
    (* ASYNC_REG = "TRUE" *) reg arm_toggle_sync1;
    (* ASYNC_REG = "TRUE" *) reg arm_toggle_sync2;
    reg arm_toggle_sync3, arm_toggle_sync4;
    (* ASYNC_REG = "TRUE" *) reg reset_toggle_sync1;
    (* ASYNC_REG = "TRUE" *) reg reset_toggle_sync2;
    reg reset_toggle_sync3, reset_toggle_sync4;
    reg reset_toggle_sync5;  // reset taken, incl. its startup arm (STATUS[4])

    // ---- Handshake state ---------------------------------------------------
    // The handshakes between the clock domains (ARM / RESET and their
    // acknowledgements, the readback snapshot, the stream release) are
    // toggles: a level change is an event.  The toggles and their
    // synchronizers have no reset, so a reset of either domain changes no
    // level and neither makes nor replays an event in the other.  Only what
    // consumes an event resets: a command that reaches a domain held in reset
    // is dropped there, and the readback snapshot is copied once jtag_rst is
    // released.  They start at 0 where the flow keeps initial values;
    // elsewhere a reset of both domains, with the clocks running, brings each
    // synchronizer to its toggle's level within a few clocks.
    //
    // *_hold, the settings a command takes, resets only while both resets
    // are asserted, so a command crossing through a reset of one domain still
    // reads the settings its CTRL write took.  What a reset of both domains
    // clears on the JTAG side while it is still crossing carries a valid bit
    // that hold_rst clears with it (hold_valid, jtag_rel_valid,
    // rb_valid_sample): the toggle still arrives, and the side that takes it
    // ignores it.
    // hold_rst ANDs two asynchronous resets: if they overlap only briefly
    // (one released as the other is asserted) the AND can glitch.  The
    // supplied wrappers derive jtag_rst from sample_rst through reset_sync:
    // it asserts with sample_rst and releases after it, so the AND follows
    // sample_rst cleanly.  A custom wrapper with unrelated resets should
    // do the same.
    wire hold_rst = jtag_rst & sample_rst;
    reg  hold_valid, stage_valid;  // *_hold / *_stage come from a CTRL write

    // Settings snapshot on ARM / RESET (*_hold, jtag_clk) and its sample_clk
    // copy (*_stage), narrowed to the bits used on the sample side.  The
    // wide trigger, qualification and sequencer settings have no *_stage:
    // only the arm latch reads them, straight from *_hold (see cdc_cfg).
    reg [LEN_W-1:0]    pretrig_len_hold,  pretrig_len_stage;
    reg [LEN_W-1:0]    posttrig_len_hold, posttrig_len_stage;
    reg [1:0]          trig_mode_hold,    trig_mode_stage;
    reg [SAMPLE_W-1:0] trig_value_hold;
    reg [SAMPLE_W-1:0] trig_mask_hold;
    reg [7:0]          chan_sel_hold,     chan_sel_stage;
    reg [7:0]          probe_sel_hold,   probe_sel_stage;
    reg [23:0]         decim_hold,       decim_stage;
    reg [1:0]          trig_ext_hold,    trig_ext_stage;
    reg                startup_arm_hold, startup_arm_stage;
    reg [15:0]         trig_holdoff_hold, trig_holdoff_stage;
    reg [15:0]         trig_delay_hold,   trig_delay_stage;
    reg                rle_en_hold,       rle_en_stage;
    reg [POST_CLK_W-1:0] rle_post_clks_hold, rle_post_clks_stage;
    reg [3:0]          sq_mode_hold, sq_mode_stage;
    // SQ_MODE 0 turns qualification off; 1..9 select compare mode 0..8
    // (EQ..CHANGED).  Other values turn it off too.
    wire sq_mode_on = HAS_STOR_QUAL && (sq_mode_stage != 4'd0) && (sq_mode_stage <= 4'd9);
    reg [SAMPLE_W-1:0] sq_value_hold;
    reg [SAMPLE_W-1:0] sq_mask_hold;
    reg [31:0]         seq_cfg_hold     [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0] seq_value_a_hold [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0] seq_mask_a_hold  [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0] seq_value_b_hold [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0] seq_mask_b_hold  [0:TRIG_STAGES-1];

    // ---- Channel mux (sample_clk domain) -----------------------------------
    reg [7:0] chan_sel;   // active channel, latched on arm
    reg [7:0] probe_sel;  // runtime probe mux slice, latched on arm

    // Mux probe_in to the active channel slice or runtime probe mux slice.
    wire [SAMPLE_W-1:0] probe_muxed;
    generate
        if (HAS_PROBE_MUX) begin : g_probe_mux
            assign probe_muxed = probe_in[probe_sel * SAMPLE_W +: SAMPLE_W];
        end else if (HAS_CHANNEL_MUX) begin : g_chan_mux
            assign probe_muxed = probe_in[chan_sel * SAMPLE_W +: SAMPLE_W];
        end else begin : g_no_probe_mux
            assign probe_muxed = probe_in[SAMPLE_W-1:0];
        end
    endgenerate

    // Optional input pipeline
    wire [SAMPLE_W-1:0] active_probe;
    generate
        if (PROBE_PIPE == 0) begin : g_nopipe
            assign active_probe = probe_muxed;
        end else begin : g_pipe
            reg [SAMPLE_W-1:0] pipe [0:PROBE_PIPE-1];
            genvar pi;
            integer pipe_init_i;
            initial
                for (pipe_init_i = 0; pipe_init_i < PROBE_PIPE; pipe_init_i = pipe_init_i + 1)
                    pipe[pipe_init_i] = {SAMPLE_W{1'b0}};
            for (pi = 0; pi < PROBE_PIPE; pi = pi + 1) begin : g_stage
                always @(posedge sample_clk or posedge sample_rst) begin
                    if (sample_rst)
                        pipe[pi] <= {SAMPLE_W{1'b0}};
                    else if (pi == 0)
                        pipe[pi] <= probe_muxed;
                    else
                        pipe[pi] <= pipe[pi-1];
                end
            end
            assign active_probe = pipe[PROBE_PIPE-1];
        end
    endgenerate

    // ---- Sample-domain state -----------------------------------------------
    reg armed, triggered, done, overflow;
    // 2-flop CDC of the polled status bits into the seam domain. `done`
    // already crosses coherently via the rb_meta snapshot (rb_done_jtag);
    // armed/triggered/overflow would otherwise be read raw in the readback
    // mux, and a host on an unrelated seam clock (AXI) could sample a value
    // mid-transition. Synchronize them and read the *_sync2 copies.
    (* ASYNC_REG = "TRUE" *) reg armed_sync1;
    reg armed_sync2;
    (* ASYNC_REG = "TRUE" *) reg triggered_sync1;
    reg triggered_sync2;
    (* ASYNC_REG = "TRUE" *) reg overflow_sync1;
    reg overflow_sync2;
    reg [LEN_W-1:0]  pretrig_len, posttrig_len;
    reg [3:0] trig_cmp_mode_a, trig_cmp_mode_b;
    reg [1:0] trig_combine;
    reg [SAMPLE_W-1:0] trig_value, trig_mask;
    reg [SAMPLE_W-1:0] trig_value_b, trig_mask_b;
    reg [PTR_W-1:0] wr_ptr, trig_ptr, start_ptr;
    // Post-trigger samples still to store, loaded with posttrig_len at the
    // trigger commit and counted down.  post_left_zero / post_left_one are
    // registered (post_left == 0) / (post_left == 1), so the
    // segment-complete decision starts at a flop, not a counter compare.
    reg [LEN_W-1:0] post_left;
    reg post_left_zero, post_left_one;
    reg [LEN_W-1:0] pre_count;
    reg [LEN_W-1:0] capture_len;  // can equal DEPTH
    // RLE clock limit on the post-trigger window, latched on arm.  The
    // trigger commit is clock 0; post_clk_left counts the clocks still
    // allowed after it, and post_clk_last is registered
    // (post_clk_left == 1), so the stop starts at a flop.
    reg [POST_CLK_W-1:0] rle_post_clks;
    reg                  post_clk_en;   // RLE on and a limit set
    reg                  post_clk_one;  // the limit is 1
    reg [POST_CLK_W-1:0] post_clk_left;
    reg                  post_clk_last;
    // Entries in each completed segment (HAS_RLE_SEG_LEN only); cleared on
    // arm.  Read back only for captures with a clock limit.
    reg [LEN_W-1:0] seg_len [0:NUM_SEGMENTS-1];
    reg [SAMPLE_W-1:0] probe_prev;
    // Trigger delay: when the comparator fires, count down trig_delay
    // sample-clock cycles before committing trig_ptr.  During the
    // countdown the FSM stays in the "armed, not yet triggered" branch,
    // so the circular buffer keeps recording.  trig_delay = 0 reproduces
    // the legacy zero-delay behavior exactly.
    reg [15:0] trig_delay;
    reg [15:0] trig_delay_count;
    reg        trig_delay_pending;
    reg [15:0] trig_holdoff;
    reg [15:0] trig_holdoff_count;
    reg        trig_holdoff_active;
    reg        startup_arm_pending;

    // Xilinx GSR loads flip-flop INIT values at configuration time.  Keep the
    // startup-arm path explicit so a bitstream can come up armed without first
    // relying on a user reset pulse.
    initial begin
        jtag_startup_arm   = (STARTUP_ARM != 0);
        jtag_trig_ext      = DEFAULT_TRIG_EXT_MODE;
        startup_arm_pending = (STARTUP_ARM != 0);
        armed              = 1'b0;
        triggered          = 1'b0;
        done               = 1'b0;
    end

    // Phase 1: decimation state (sample domain)
    // When DECIM_EN=0, decim_tick is tied high and all counter logic optimizes away.
    reg [23:0] decim_ratio;
    reg [23:0] decim_count;
    wire       decim_tick = !HAS_DECIM ? 1'b1 : (decim_count == 0);

    // Phase 2: external trigger sync + state
    // When EXT_TRIG_EN=0, all ext trigger state ties to constant 0
    // and optimizes away in synthesis.
    reg trig_in_sync1, trig_in_sync2;
    wire trig_in_aligned;
    reg [1:0] ext_trig_mode;
    reg trigger_out_r;
    assign trigger_out = HAS_EXT_TRIG ? trigger_out_r : 1'b0;
    assign armed_out = armed;

    // Phase 4: segmented memory state
    reg [SEG_IDX_W-1:0] cur_segment;
    reg [SEG_IDX_W-1:0] seg_count;            // number of completed segments
    reg                  all_seg_done;
    reg                  segment_wrapped;
    // Per-segment start_ptr storage
    reg [PTR_W-1:0] seg_start_ptr [0:NUM_SEGMENTS-1];

    // Readback metadata snapshot. The sample clock domain captures these once
    // the capture is complete, then toggles a settled-before-toggle handshake
    // so DATA-window decode in jtag_clk never depends on live sample state.
    reg                rb_done_d;
    reg [SEG_IDX_W-1:0] rb_seg_count_d;
    reg                rb_meta_toggle_sample;
    reg [LEN_W-1:0]    rb_capture_len_sample;
    reg [PTR_W-1:0]    rb_start_ptr_sample;
    reg [PTR_W-1:0]    rb_seg_start_ptr_sample [0:NUM_SEGMENTS-1];
    reg [LEN_W-1:0]    rb_seg_len_sample [0:NUM_SEGMENTS-1];
    reg                rb_meta_toggle_sync1;
    reg                rb_meta_toggle_sync2;
    reg                rb_meta_ack_toggle_jtag;
    reg                rb_meta_ack_sync1;
    reg                rb_meta_ack_sync2;
    reg                rb_meta_pending_sample;
    reg                rb_meta_used;     // an event since the last full reset
    reg                rb_done_sample;
    // {arm, reset} toggles the sample domain had processed when the snapshot
    // was taken; see the jtag-side copy.
    reg [1:0]          rb_gen_sample;
    reg                rb_valid_sample;  // sent since the last full reset
    reg [LEN_W-1:0]    rb_capture_len_jtag;
    reg [PTR_W-1:0]    rb_start_ptr_jtag;
    reg [PTR_W-1:0]    rb_seg_start_ptr_jtag [0:NUM_SEGMENTS-1];
    reg [LEN_W-1:0]    rb_seg_len_jtag [0:NUM_SEGMENTS-1];
    reg                rb_done_jtag;
    assign done_out = rb_done_jtag;   // level, seam-clock domain (see port decl)

    // ---- Continuous capture: segment ring ----------------------------------
    // With STREAM_CTRL[0] set at ARM, a segmented capture does not stop after
    // its last segment: it wraps to segment 0 and keeps going, one window per
    // segment, as long as the host has released the segment it would reuse.
    // stream_w counts completed segments and stream_r the segments the host
    // has released, both modulo 2^24; segment stream_w mod NUM_SEGMENTS is
    // the one being captured.  With stream_w - stream_r == NUM_SEGMENTS every
    // segment holds an unread window, and the ELA waits (stream_hold) with
    // all RAM writes stopped, counting what it loses in stream_lost.
    //
    // STREAM_CTRL[1] (raw blocks) makes every eligible stored sample a
    // trigger, so with PRETRIG = 0 and POSTTRIG = segment depth - 1 the
    // segments hold consecutive samples.
    reg [5:0]  jtag_stream_ctrl;
    reg [1:0]  stream_cfg_hold, stream_cfg_stage;
    reg        stream_on, stream_raw;        // latched on arm
    reg [23:0] stream_w, stream_r;
    reg [23:0] stream_w_d1, stream_w_pub;    // stream_w once its writes have landed
    reg [7:0]  stream_session;               // advances on every arm / soft reset
    reg [31:0] stream_lost;                  // raw: samples, ring: cycles (saturating)
    reg        stream_bank_gap;              // the current segment starts after a wait
    reg [NUM_SEGMENTS-1:0] stream_seg_gap;
    // Release mailbox, jtag_clk -> sample_clk: the payload is held until the
    // sample side has taken it and its acknowledgement is back.
    reg [31:0] jtag_rel_payload;
    reg        jtag_rel_valid;  // written since the last full reset
    reg        jtag_rel_req, jtag_rel_ack_sync1, jtag_rel_ack_sync2;
    reg        rel_req_sync1, rel_req_sync2, rel_req_sync3;
    reg        stream_rel_err;               // a release was refused since arm
    // stream_w - stream_r stays in 0..NUM_SEGMENTS: both clear together,
    // stream_w advances only while stream_hold is clear, and a release
    // takes back at most stream_owned.  Its low SEG_IDX_W + 1 bits are
    // therefore exact, and keep a 24-bit subtract out of the capture
    // enables (stream_hold).
    localparam STREAM_OWNED_W = SEG_IDX_W + 1;
    wire [STREAM_OWNED_W-1:0] stream_owned =
        stream_w[STREAM_OWNED_W-1:0] - stream_r[STREAM_OWNED_W-1:0];
    wire stream_hold = HAS_SEGMENTS && stream_on && armed && !done &&
                       (stream_owned >= NUM_SEGMENTS);
    // Published copies (completed-capture snapshot, then jtag_clk).
    reg [23:0] rb_stream_w_sample, rb_stream_r_sample, rb_stream_w_jtag, rb_stream_r_jtag;
    reg [7:0]  rb_stream_session_sample, rb_stream_session_jtag;
    reg [31:0] rb_stream_lost_sample, rb_stream_lost_jtag;
    reg [3:0]  rb_stream_flags_sample, rb_stream_flags_jtag;  // {rel_err, hold, raw, on}
    reg [NUM_SEGMENTS-1:0] rb_stream_gap_sample, rb_stream_gap_jtag;
    // The published stream state was taken after the latest ARM / reset
    // reached sample_clk (STREAM_STATUS[6]), so its session is that arm's.
    reg        rb_stream_cur_jtag;
    // Set on the clock edge that changes stream_w_pub, stream_r,
    // stream_session or stream_lost, so it is high exactly while one of them
    // differs from its value a clock earlier (no 88-bit copy to compare).
    reg        stream_ev_q;
    reg [3:0]  stream_flags_d;
    reg        cmd_dropped_q;

    // ---- Sample buffer (dual-port RAM) -------------------------------------
    localparam TS_DATA_W = (TIMESTAMP_W > 0) ? TIMESTAMP_W : 1;
    reg                  mem_we_a_q;
    reg  [PTR_W-1:0]     mem_wr_addr_q;
    reg  [SAMPLE_W-1:0]  mem_wr_data_q;
    reg  [TS_DATA_W-1:0] mem_wr_ts_q;
    wire [PTR_W-1:0]     mem_addr_a;
    wire [PTR_W-1:0]     mem_addr_b;
    wire [SAMPLE_W-1:0]  mem_dout_b;
    wire                 mem_we_a;
    wire                 mem_we_a_ram;
    wire [SAMPLE_W-1:0]  mem_din_a_ram;
    wire [TS_DATA_W-1:0] mem_ts_din_a_ram;
    wire [TS_DATA_W-1:0] ts_counter_cur;

    assign mem_we_a_ram   = (PROBE_PIPE >= 1) ? mem_we_a_q : mem_we_a;
    assign mem_din_a_ram  = (PROBE_PIPE >= 1) ? mem_wr_data_q : active_probe;
    assign mem_ts_din_a_ram = (PROBE_PIPE >= 1) ? mem_wr_ts_q : ts_counter_cur;

    dpram #(.WIDTH(SAMPLE_W), .DEPTH(DEPTH)) u_samplebuf (
        .clk_a  (sample_clk),
        .we_a   (mem_we_a_ram),
        .addr_a (mem_addr_a),
        .din_a  (mem_din_a_ram),
        .dout_a (),
        .clk_b  (jtag_clk),
        .addr_b (mem_addr_b),
        .dout_b (mem_dout_b)
    );

    // ---- Phase 3: Timestamp DPRAM ------------------------------------------
    wire [TS_DATA_W-1:0] ts_dout_b;
    generate
        if (TIMESTAMP_W > 0) begin : g_ts
            reg [TS_DATA_W-1:0] ts_counter;
            initial ts_counter = {TS_DATA_W{1'b0}};

            assign ts_counter_cur = ts_counter;

            // Free-running counter in sample_clk when timestamping is enabled.
            always @(posedge sample_clk or posedge sample_rst) begin
                if (sample_rst)
                    ts_counter <= {TS_DATA_W{1'b0}};
                else
                    ts_counter <= ts_counter + 1'b1;
            end

            dpram #(.WIDTH(TS_DATA_W), .DEPTH(DEPTH)) u_tsbuf (
                .clk_a  (sample_clk),
                .we_a   (mem_we_a_ram),
                .addr_a (mem_addr_a),
                .din_a  (mem_ts_din_a_ram[TS_DATA_W-1:0]),
                .dout_a (),
                .clk_b  (jtag_clk),
                .addr_b (mem_addr_b),
                .dout_b (ts_dout_b)
            );
        end else begin : g_no_ts
            assign ts_counter_cur = {TS_DATA_W{1'b0}};
            assign ts_dout_b = {TS_DATA_W{1'b0}};
        end
    endgenerate

    // ---- Sequencer state (sample domain) -----------------------------------
    reg [SEQ_STATE_W-1:0] seq_state;
    reg [15:0] seq_counter;
    reg [3:0]            seq_mode_a   [0:TRIG_STAGES-1];
    reg [3:0]            seq_mode_b   [0:TRIG_STAGES-1];
    reg [1:0]            seq_combine  [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0]  seq_value_a  [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0]  seq_mask_a   [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0]  seq_value_b  [0:TRIG_STAGES-1];
    reg [SAMPLE_W-1:0]  seq_mask_b   [0:TRIG_STAGES-1];
    reg [15:0]           seq_count_target [0:TRIG_STAGES-1];
    reg [SEQ_STATE_W-1:0] seq_next_state [0:TRIG_STAGES-1];
    reg                  seq_is_final [0:TRIG_STAGES-1];

    // ---- Storage qualification state (sample domain) -----------------------
    reg sq_enable;
    // ---- Run-length capture state (sample domain) ---------------------------
    reg                  rle_active;  // latched on arm
    reg                  rle_open;    // the newest entry can still be extended
    reg [SAMPLE_W-1:0]   rle_value;   // the newest entry's sample
    reg [RLE_DATA_W-1:0] rle_count;   // its run length - 1
    reg [PTR_W-1:0]      rle_addr;    // its address
    reg [3:0] sq_cmp_mode;
    reg [SAMPLE_W-1:0] sq_value, sq_mask;

    // ---- Burst read port (via dpram port B) --------------------------------
    assign burst_rd_data = mem_dout_b;

    // DATA-window Port-B readback (jtag_clk domain)
    wire datawin_req_now;
    wire                datawin_is_ts;
    wire                datawin_oob;
    wire [PTR_W-1:0]    datawin_mem_addr;
    wire [31:0]         datawin_chunk;
    wire [31:0]         datawin_word_index;
    wire [31:0]         datawin_sample_index;
    reg                 datawin_reply_q;
    reg                 datawin_oob_q;
    reg                 datawin_is_ts_q;
    reg [31:0]          datawin_chunk_q;
    reg [31:0]          jtag_data_offset;
    reg [DATA_OFFSET_W-1:0] jtag_data_offset_clamped;

    // ---- Capture generation -------------------------------------------------
    // Counts every CTRL write that arms or resets the core and every release
    // of the register-side reset: each one can start a capture that
    // overwrites the buffer.  A host reads it before and after a readout, and
    // after its own arm, to tell that the samples it read are the capture it
    // armed.  Never reset; power-up value only.  STARTUP_ARM arms and segment
    // re-arms are not counted: the second fill the segments of one capture,
    // and the first follow power-up or a reset, which shows here only if it
    // is a register-side one.  A release and a write in the same cycle count
    // two.  capture_gen_run is cleared asynchronously, so that a reset with
    // jtag_clk stopped, as it is between UART scans, counts too.
    reg [15:0] capture_gen;
    reg        capture_gen_run;
    initial begin
        capture_gen = 16'h0;
        capture_gen_run = 1'b0;
    end
    wire capture_gen_release = !capture_gen_run && !jtag_rst;
    wire capture_gen_write   = jtag_wr_en && !jtag_rst && jtag_addr == ADDR_CTRL
                               && (jtag_wdata[0] || jtag_wdata[1]);
    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst)
            capture_gen_run <= 1'b0;
        else
            capture_gen_run <= 1'b1;
    end
    always @(posedge jtag_clk) begin
        if (capture_gen_release || capture_gen_write)
            capture_gen <= capture_gen
                + ((capture_gen_release && capture_gen_write) ? 16'd2 : 16'd1);
    end

    // A command (or release) already inside its synchronizer when
    // sample_rst is released was sent before or during the reset, and the
    // settings it was staged with may have been cleared: it is dropped.  A
    // toggle reaches its pulse at most three sample clocks after entering
    // sync1, so the guard covers the first three clocks after the reset.  A
    // toggle can also enter sync1 after that: if it brings no settings
    // (stage_valid clear), a reset of both domains cleared them on the way,
    // and the command is dropped too.  The acknowledgements follow the
    // toggles regardless, so STATUS[4] clears.
    reg [2:0] sample_rst_guard;
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst)
            sample_rst_guard <= 3'b111;
        else
            sample_rst_guard <= {sample_rst_guard[1:0], 1'b0};
    end
    wire cmd_drop = sample_rst_guard[2] | !stage_valid;

    // ---- Trigger logic (combinational) -------------------------------------
    wire cmd_taken   = (arm_toggle_sync3 ^ arm_toggle_sync4) |
                       (reset_toggle_sync3 ^ reset_toggle_sync4);
    // An embedding wrapper's arm (EXT_ARM_EN) is dropped like a toggled one.
    wire ext_arm_i   = (EXT_ARM_EN != 0) && ext_arm;
    wire arm_pulse   = ((arm_toggle_sync3 ^ arm_toggle_sync4) | ext_arm_i) & !cmd_drop;
    wire startup_arm_pulse = startup_arm_pending;
    wire any_arm_pulse = arm_pulse | startup_arm_pulse;
    wire reset_pulse = (reset_toggle_sync3 ^ reset_toggle_sync4) & !cmd_drop;
    // An arm or soft reset restarts the capture on this edge and takes
    // priority over every decision of the capture already running.
    wire capture_restart = any_arm_pulse | reset_pulse;

    // ---- Selection flush ---------------------------------------------------
    // chan_sel / probe_sel change only on arm, and the probe pipe, probe_prev
    // and the registered hits still hold the old selection's samples for
    // SEL_FLUSH_LEN sample clocks after it.  While sel_flush_active the
    // capture neither stores nor evaluates the trigger, so no old-selection
    // sample is captured, counted as pre-trigger history, compared, or used
    // as the previous sample of an edge.  Arms that keep the selection pay
    // nothing.  A sample-side reset starts one too: the probe pipe holds its
    // reset value, not a sample, for the same clocks.
    wire [7:0] chan_sel_next = (HAS_CHANNEL_MUX && chan_sel_stage < NUM_CHANNELS)
                               ? chan_sel_stage : 8'h0;
    wire [7:0] probe_sel_next = (HAS_PROBE_MUX && probe_sel_stage < PROBE_MUX_SLICES)
                                ? probe_sel_stage : 8'h0;
    wire arm_sel_change = HAS_PROBE_MUX   ? (probe_sel_next != probe_sel) :
                          HAS_CHANNEL_MUX ? (chan_sel_next != chan_sel) : 1'b0;
    wire sel_flush_start = any_arm_pulse && arm_sel_change;
    // Arming clears the registered storage-qualification hit, so with
    // COMPARE_PIPE and qualification on, the sample right after the arm is
    // not stored and the rolling history gets a hole.
    wire arm_sq_bubble = (COMPARE_PIPE != 0) && sq_mode_on;
    // Run-length capture is on only without decimation and qualification,
    // so a count always means consecutive sample clocks.  Turning it on or
    // off on an arm changes what the history entries mean.
    wire rle_active_next = HAS_RLE && rle_en_stage && (decim_stage == 24'h0) && !sq_mode_on;
    wire arm_rle_change = HAS_RLE && (rle_active_next != rle_active);
    // The history holds samples stored at the running cadence: every clock
    // while idle (decim_count holds at 0), the latched ratio while armed, and
    // under the latched storage qualifier.  Rather than compare the old and
    // new settings, an arm that sets decimation or qualification, or follows
    // an armed capture that used one, drops the history.
    wire arm_decim_change = HAS_DECIM &&
        ((decim_stage != 24'h0) || (armed && decim_ratio != 24'h0));
    wire arm_sq_change = HAS_STOR_QUAL && (sq_mode_on || sq_enable);
    // Arms after which the rolling pre-arm history cannot be trusted.
    wire arm_voids_history = arm_sel_change || arm_sq_bubble || arm_rle_change ||
                             arm_decim_change || arm_sq_change;
    reg                   sel_flush_active;
    reg [SEL_FLUSH_W-1:0] sel_flush_count;
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            sel_flush_active <= (PROBE_PIPE >= 1);
            sel_flush_count  <= (PROBE_PIPE >= 1) ? SEL_FLUSH_LEN - 1 : 0;
        end else if (sel_flush_start) begin
            sel_flush_active <= 1'b1;
            sel_flush_count  <= SEL_FLUSH_LEN - 1;
        end else if (sel_flush_active) begin
            if (sel_flush_count == {SEL_FLUSH_W{1'b0}})
                sel_flush_active <= 1'b0;
            else
                sel_flush_count <= sel_flush_count - 1'b1;
        end
    end

    // Simple trigger: uses stage-0 comparators (backward compatible)
    wire simple_hit_a_raw, simple_hit_b_raw;
    // BOTH_MODE: TRIG_MODE 3 maps comparator A to mode 9 (EQ or CHANGED).
    // Only this comparator has it; a sequencer stage written with mode 9
    // never fires.  Without the sequencer, TRIG_MODE sets only modes 0, 8
    // and 9; saying so here drops the other modes from the comparator, which
    // synthesis cannot work out once the mode register has a power-up value.
    wire [3:0] simple_mode_a = HAS_SEQUENCER ? trig_cmp_mode_a
        : {trig_cmp_mode_a[3], 2'b00, trig_cmp_mode_a[3] & trig_cmp_mode_a[0]};
    trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE), .BOTH_MODE(1)) u_simple_a (
        .probe(active_probe), .probe_prev(probe_prev),
        .value(trig_value), .mask(trig_mask),
        .mode(simple_mode_a), .hit(simple_hit_a_raw)
    );
    generate
        if (HAS_DUAL_COMPARE) begin : g_simple_b_cmp
            trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE)) u_simple_b (
                .probe(active_probe), .probe_prev(probe_prev),
                .value(trig_value_b), .mask(trig_mask_b),
                .mode(trig_cmp_mode_b), .hit(simple_hit_b_raw)
            );
        end else begin : g_no_simple_b_cmp
            assign simple_hit_b_raw = 1'b0;
        end
    endgenerate
    reg simple_hit_a_q, simple_hit_b_q;
    wire simple_hit_a = (COMPARE_PIPE != 0) ? simple_hit_a_q : simple_hit_a_raw;
    wire simple_hit_b = (COMPARE_PIPE != 0) ? simple_hit_b_q : simple_hit_b_raw;
    reg simple_trigger_hit;
    always @(*) begin
        if (!HAS_DUAL_COMPARE) begin
            simple_trigger_hit = simple_hit_a;
        end else begin
            case (trig_combine)
                2'd0: simple_trigger_hit = simple_hit_a;
                2'd1: simple_trigger_hit = simple_hit_b;
                2'd2: simple_trigger_hit = simple_hit_a & simple_hit_b;
                2'd3: simple_trigger_hit = simple_hit_a | simple_hit_b;
            endcase
        end
    end

    // Sequencer trigger: stage comparators A and B.
    //
    // With COMPARE_PIPE every stage's A/B compare runs on each sample and is
    // registered; the decision selects the registered hits of the stage that
    // is active when they are consumed.  All entries of the hit vectors
    // describe the same sample, so a stage change never applies the old
    // stage's operands to the next sample, and adjacent-stage matches are
    // exact.  Without COMPARE_PIPE the active stage's operands are selected
    // and compared in the decision cycle.
    wire seq_hit_a, seq_hit_b;
    reg  [TRIG_STAGES-1:0] seq_hit_a_q, seq_hit_b_q;
    wire [TRIG_STAGES-1:0] seq_hit_a_raw, seq_hit_b_raw;
    generate
        if (COMPARE_PIPE != 0 && TRIG_STAGES > 1) begin : g_seq_cmp_bank
            for (gi = 0; gi < TRIG_STAGES; gi = gi + 1) begin : g_stage
                trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE)) u_seq_a (
                    .probe(active_probe), .probe_prev(probe_prev),
                    .value(seq_value_a[gi]), .mask(seq_mask_a[gi]),
                    .mode(seq_mode_a[gi]), .hit(seq_hit_a_raw[gi])
                );
                if (HAS_DUAL_COMPARE) begin : g_seq_b_cmp
                    trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE)) u_seq_b (
                        .probe(active_probe), .probe_prev(probe_prev),
                        .value(seq_value_b[gi]), .mask(seq_mask_b[gi]),
                        .mode(seq_mode_b[gi]), .hit(seq_hit_b_raw[gi])
                    );
                end else begin : g_no_seq_b_cmp
                    assign seq_hit_b_raw[gi] = 1'b0;
                end
            end
            assign seq_hit_a = seq_hit_a_q[seq_state];
            assign seq_hit_b = seq_hit_b_q[seq_state];
        end else begin : g_seq_cmp_active
            trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE)) u_seq_a (
                .probe(active_probe), .probe_prev(probe_prev),
                .value(seq_value_a[seq_state]), .mask(seq_mask_a[seq_state]),
                .mode(seq_mode_a[seq_state]), .hit(seq_hit_a)
            );
            if (HAS_DUAL_COMPARE) begin : g_seq_b_cmp
                trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE)) u_seq_b (
                    .probe(active_probe), .probe_prev(probe_prev),
                    .value(seq_value_b[seq_state]), .mask(seq_mask_b[seq_state]),
                    .mode(seq_mode_b[seq_state]), .hit(seq_hit_b)
                );
            end else begin : g_no_seq_b_cmp
                assign seq_hit_b = 1'b0;
            end
            assign seq_hit_a_raw = {TRIG_STAGES{1'b0}};
            assign seq_hit_b_raw = {TRIG_STAGES{1'b0}};
        end
    endgenerate
    wire [1:0] seq_combine_cur = seq_combine[seq_state];
    reg seq_stage_hit;
    always @(*) begin
        if (!HAS_DUAL_COMPARE) begin
            seq_stage_hit = seq_hit_a;
        end else begin
            case (seq_combine_cur)
                2'd0: seq_stage_hit = seq_hit_a;
                2'd1: seq_stage_hit = seq_hit_b;
                2'd2: seq_stage_hit = seq_hit_a & seq_hit_b;
                2'd3: seq_stage_hit = seq_hit_a | seq_hit_b;
            endcase
        end
    end

    // 17-bit compare: seq_counter saturates at 16'hFFFF (see its update), and
    // 16-bit 16'hFFFF + 1 would wrap to 0 and miss the hit (BUG-255).
    wire seq_count_reached = (seq_count_target[seq_state] == 16'h0) ||
                             (({1'b0, seq_counter} + 17'h1) >=
                              {1'b0, seq_count_target[seq_state]});
    wire pretrigger_ready = pre_count >= pretrig_len;
    wire trigger_holdoff_done = !trig_holdoff_active;

    // Internal trigger signal (before ext trigger combination)
    wire internal_trigger_hit = (TRIG_STAGES == 1) ? simple_trigger_hit :
                       (seq_stage_hit && seq_is_final[seq_state] && seq_count_reached);

    wire seq_advance = (TRIG_STAGES > 1) && seq_stage_hit &&
                       !seq_is_final[seq_state] && seq_count_reached;

    // Phase 2: combine with external trigger
    reg trigger_hit_cfg;
    always @(*) begin
        case (ext_trig_mode)
            2'd0: trigger_hit_cfg = internal_trigger_hit;                          // disabled
            2'd1: trigger_hit_cfg = internal_trigger_hit | trig_in_aligned;        // OR
            2'd2: trigger_hit_cfg = internal_trigger_hit & trig_in_aligned;        // AND
            default: trigger_hit_cfg = internal_trigger_hit;
        endcase
    end

    // Storage qualification comparator (only instantiated when STOR_QUAL=1)
    wire sq_hit_raw;
    generate
        if (STOR_QUAL != 0) begin : g_sq_cmp
            trig_compare #(.W(SAMPLE_W), .REL_COMPARE(REL_COMPARE)) u_sq_cmp (
                .probe(active_probe), .probe_prev(probe_prev),
                .value(sq_value), .mask(sq_mask),
                .mode(sq_cmp_mode), .hit(sq_hit_raw)
            );
        end else begin : g_no_sq_cmp
            assign sq_hit_raw = 1'b1;  // STOR_QUAL=0: always store
        end
    endgenerate
    reg sq_hit_q;
    wire sq_hit_w = (COMPARE_PIPE != 0) ? sq_hit_q : sq_hit_raw;
    wire store_sample = (STOR_QUAL == 0) || !sq_enable || sq_hit_w;

    // Register compare hits when the input path is already pipelined.  This
    // keeps wide relational comparators off the capture-control critical path.
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            simple_hit_a_q <= 1'b0;
            simple_hit_b_q <= 1'b0;
            seq_hit_a_q    <= {TRIG_STAGES{1'b0}};
            seq_hit_b_q    <= {TRIG_STAGES{1'b0}};
            sq_hit_q       <= 1'b0;
        end else if (reset_pulse || any_arm_pulse) begin
            simple_hit_a_q <= 1'b0;
            simple_hit_b_q <= 1'b0;
            seq_hit_a_q    <= {TRIG_STAGES{1'b0}};
            seq_hit_b_q    <= {TRIG_STAGES{1'b0}};
            sq_hit_q       <= 1'b0;
        end else begin
            simple_hit_a_q <= simple_hit_a_raw;
            simple_hit_b_q <= simple_hit_b_raw;
            seq_hit_a_q    <= seq_hit_a_raw;
            seq_hit_b_q    <= seq_hit_b_raw;
            sq_hit_q       <= sq_hit_raw;
        end
    end

    // Phase 1: combined store enable (storage qualification AND decimation)
    wire store_eligible = store_sample & decim_tick & !sel_flush_active;
    wire store_enable_base = store_eligible & !stream_hold;
    // Run-length capture: the sample the RAM would store, and whether it
    // only extends the newest entry instead of opening a new one.
    wire [SAMPLE_W-1:0] rle_sample = (PROBE_PIPE >= 1) ? probe_prev : active_probe;
    wire rle_repeat = rle_active && rle_open && (rle_sample == rle_value) &&
                      (rle_count != {RLE_DATA_W{1'b1}});
    wire store_enable = store_enable_base & !rle_repeat;
    // Raw blocks: every eligible stored sample is a trigger, so a window
    // starts on a sample the decimator keeps.
    wire trigger_hit = (HAS_SEGMENTS && stream_on && stream_raw) ? store_enable : trigger_hit_cfg;

    // ---- JTAG-domain register writes ---------------------------------------
    wire [15:0] datawin_addr = SPLIT_DATA_PORT ? data_addr : jtag_addr;
    wire datawin_select = HAS_USER1_DATA && (datawin_addr >= ADDR_DATA_BASE);
    wire jtag_rd_data_window = !SPLIT_DATA_PORT && datawin_select;
    // Work in words relative to DATA_BASE. The offset was saturated when
    // written, so the read path needs only this sum and the window bounds.
    wire [31:0] datawin_pos = (({16'h0, datawin_addr} - ADDR_DATA_BASE) >> 2)
        + {{(32-DATA_OFFSET_W){1'b0}}, jtag_data_offset_clamped};
    assign datawin_req_now = datawin_select && (SPLIT_DATA_PORT ? data_rd_en : jtag_rd_en);

    wire [SEG_IDX_W-1:0] jtag_seg_sel_clamped =
        (HAS_SEGMENTS && jtag_seg_sel < NUM_SEGMENTS) ? jtag_seg_sel : {SEG_IDX_W{1'b0}};
    wire [PTR_W-1:0] jtag_seg_start_ptr = rb_seg_start_ptr_jtag[jtag_seg_sel_clamped];
    // Entries the DATA window and CAPTURE_LEN cover: on segmented RLE builds
    // the selected segment's, since a clock limit can end segments short
    // (the capture length for every segment without a limit).
    wire [LEN_W-1:0] rb_window_len_jtag = HAS_RLE_SEG_LEN
        ? rb_seg_len_jtag[jtag_seg_sel_clamped] : rb_capture_len_jtag;
    wire [PTR_W-1:0] datawin_start_ptr_w = HAS_SEGMENTS ? jtag_seg_start_ptr : rb_start_ptr_jtag;
    wire [PTR_W-1:0] datawin_seg_base_w;
    generate
        if (NUM_SEGMENTS > 1) begin : g_datawin_seg_base
            assign datawin_seg_base_w = {datawin_start_ptr_w[PTR_W-1:SEG_PTR_W], {SEG_PTR_W{1'b0}}};
        end else begin : g_datawin_no_seg_base
            assign datawin_seg_base_w = {PTR_W{1'b0}};
        end
    endgenerate

    // Linear word index within the DATA window (or the aux sub-window after
    // it), the entry it falls in, and the chunk within a wide (>32b) entry.
    //
    // The division by the constant word count uses a multiply (see
    // dw_div_k): a divider for a count that is not a power of two (96-bit
    // samples: 3 words) is a long carry chain that does not fit a fast seam
    // clock. The multiply is exact for every word index inside the
    // sub-window; an index past it (DATA_OFFSET or a high address can reach
    // there in the aux window) is out of bounds by itself, so an inexact
    // quotient there is never used.
    assign datawin_is_ts = HAS_AUX && (datawin_pos >= DW_S_WORDS);
    assign datawin_word_index = datawin_is_ts ? datawin_pos - DW_S_WORDS : datawin_pos;
    wire datawin_past = datawin_pos >= DATA_WINDOW_WORDS;

    // Stage A (above: address + DATA_OFFSET -> word index) to stage B (below:
    // divide, bounds, buffer address). SEAM_RD_PIPE=1 puts a register between
    // them so neither half has to fit one fast seam cycle on its own; the
    // window read then answers one cycle later.
    wire                dw_req;
    wire                dw_is_ts;
    wire                dw_past;
    wire [DW_IDX_W-1:0] datawin_wi;
    generate
        if (SEAM_RD_PIPE != 0) begin : g_datawin_pipe
            reg                dw_req_r;
            reg                dw_is_ts_r;
            reg                dw_past_r;
            reg [DW_IDX_W-1:0] dw_wi_r;
            initial begin
                dw_req_r   = 1'b0;
                dw_is_ts_r = 1'b0;
                dw_past_r  = 1'b1;
                dw_wi_r    = {DW_IDX_W{1'b0}};
            end
            always @(posedge jtag_clk or posedge jtag_rst) begin
                if (jtag_rst) begin
                    dw_req_r   <= 1'b0;
                    dw_is_ts_r <= 1'b0;
                    dw_past_r  <= 1'b1;
                    dw_wi_r    <= {DW_IDX_W{1'b0}};
                end else begin
                    dw_req_r   <= datawin_req_now;
                    dw_is_ts_r <= datawin_is_ts;
                    dw_past_r  <= datawin_past;
                    dw_wi_r    <= datawin_word_index[DW_IDX_W-1:0];
                end
            end
            assign dw_req     = dw_req_r;
            assign dw_is_ts   = dw_is_ts_r;
            assign dw_past    = dw_past_r;
            assign datawin_wi = dw_wi_r;
        end else begin : g_datawin_no_pipe
            assign dw_req     = datawin_req_now;
            assign dw_is_ts   = datawin_is_ts;
            assign dw_past    = datawin_past;
            assign datawin_wi = datawin_word_index[DW_IDX_W-1:0];
        end
    endgenerate
    wire [DW_IDX_W+29-1:0] datawin_s_prod = {29'd0, datawin_wi} * {{DW_IDX_W{1'b0}}, DW_S_M};
    wire [DW_IDX_W+29-1:0] datawin_t_prod = {29'd0, datawin_wi} * {{DW_IDX_W{1'b0}}, DW_T_M};
    wire [DW_IDX_W-1:0] datawin_s_q = datawin_s_prod >> DW_S_K;
    wire [DW_IDX_W-1:0] datawin_t_q = datawin_t_prod >> DW_T_K;
    wire [DW_IDX_W-1:0] datawin_s_r = datawin_wi - datawin_s_q * WORDS_PER_SAMPLE;
    wire [DW_IDX_W-1:0] datawin_t_r = datawin_wi - datawin_t_q * AUX_WORDS_SAFE;
    assign datawin_sample_index = {{(32-DW_IDX_W){1'b0}}, dw_is_ts ? datawin_t_q : datawin_s_q};
    assign datawin_chunk        = {{(32-DW_IDX_W){1'b0}}, dw_is_ts ? datawin_t_r : datawin_s_r};
    assign datawin_oob = dw_past || (datawin_sample_index >= rb_window_len_jtag);

    // Map the ordered window onto the capture buffer's segment ring.
    assign datawin_mem_addr = datawin_seg_base_w
        + ((datawin_start_ptr_w - datawin_seg_base_w
            + datawin_sample_index[PTR_W-1:0]) & SEG_DEPTH_MASK);

    assign mem_addr_b = burst_rd_active ? burst_rd_addr :
                        (dw_req && !datawin_oob) ? datawin_mem_addr :
                        {PTR_W{1'b0}};

    integer s;
    integer rb_sample_i;
    integer rb_jtag_i;
    reg [31:0] jtag_rdata_mux;

    // CTRL=3 is RESET then ARM, sent as one RESET whose startup arm the
    // snapshot forces (startup_arm_hold): two toggles would cross in either
    // order.
    // No reset (see Handshake state); a write during jtag_rst is ignored.
    always @(posedge jtag_clk) begin
        if (jtag_wr_en && !jtag_rst && jtag_addr == ADDR_CTRL) begin
            if (jtag_wdata[0] && !jtag_wdata[1]) arm_toggle_jtag <= ~arm_toggle_jtag;
            if (jtag_wdata[1]) reset_toggle_jtag <= ~reset_toggle_jtag;
        end
    end

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            jtag_ctrl          <= 32'h0;
            jtag_pretrig_len   <= 32'h0;
            jtag_posttrig_len  <= 32'h0;
            jtag_trig_mode     <= 32'h1;
            jtag_trig_value    <= 32'h0;
            jtag_trig_mask     <= 32'hFFFF_FFFF;
            jtag_sq_mode       <= 32'h0;
            jtag_sq_value      <= 32'h0;
            jtag_sq_mask       <= 32'h0;
            jtag_chan_sel      <= 8'h0;
            jtag_decim         <= 24'h0;
            jtag_trig_ext      <= DEFAULT_TRIG_EXT_MODE;
            jtag_seg_sel       <= {SEG_IDX_W{1'b0}};
            jtag_probe_sel     <= 8'h0;
            jtag_rle_ctrl      <= 2'b00;
            jtag_rle_post_clks <= {POST_CLK_W{1'b0}};
            burst_rle          <= 1'b0;
            jtag_startup_arm   <= (STARTUP_ARM != 0);
            jtag_trig_holdoff  <= 16'h0;
            jtag_trig_delay    <= 16'h0;
            burst_start        <= 1'b0;
            burst_timestamp    <= 1'b0;
            burst_start_ptr    <= {PTR_W{1'b0}};
            for (s = 0; s < TRIG_STAGES; s = s + 1) begin
                jtag_seq_cfg[s]     <= 32'h0;  // stage 0: FINAL, stored inverted
                jtag_seq_value_a[s] <= 32'h0;
                jtag_seq_mask_a[s]  <= 32'hFFFF_FFFF;
                jtag_seq_value_b[s] <= 32'h0;
                jtag_seq_mask_b[s]  <= 32'hFFFF_FFFF;
            end
            // Wide comparator-A words: default matches the legacy zero-extend
            // (word 0 = the 32-bit value/mask defaults, upper words = 0 so the
            // upper sample bits are don't-care until the host programs them).
            jtag_wide_sel <= 8'h0;
            jtag_data_offset <= 32'h0;
            jtag_data_offset_clamped <= {DATA_OFFSET_W{1'b0}};
            for (s = 0; s < WORDS_PER_SAMPLE; s = s + 1) begin
                wide_va[s] <= 32'h0;
                wide_ma[s] <= (s == 0) ? 32'hFFFF_FFFF : 32'h0;
            end
        end else begin
            if (jtag_wr_en) begin
                case (jtag_addr)
                    ADDR_CTRL: begin
                        jtag_ctrl <= jtag_wdata;
                        // Every host arms or resets before a capture, so a
                        // DATA_OFFSET left by a session that died while
                        // paging cannot shift the next one's reads.
                        if (jtag_wdata[0] || jtag_wdata[1]) begin
                            jtag_data_offset <= 32'h0;
                            jtag_data_offset_clamped <= {DATA_OFFSET_W{1'b0}};
                        end
                        // Arm and reset return the DATA window to timestamps.
                        if (jtag_wdata[0] || jtag_wdata[1]) jtag_rle_ctrl[1] <= 1'b0;
                    end
                    ADDR_PRETRIG:    jtag_pretrig_len  <= jtag_wdata;
                    ADDR_POSTTRIG:   jtag_posttrig_len <= jtag_wdata;
                    ADDR_TRIG_MODE:  jtag_trig_mode    <= jtag_wdata;
                    ADDR_TRIG_VALUE: begin
                        jtag_trig_value <= jtag_wdata;
                        if (HAS_WIDE_TRIG) wide_va[0] <= jtag_wdata;  // mirror word 0
                    end
                    ADDR_TRIG_MASK: begin
                        jtag_trig_mask <= jtag_wdata;
                        if (HAS_WIDE_TRIG) wide_ma[0] <= jtag_wdata;
                    end
                    ADDR_WIDE_SEL: if (HAS_WIDE_TRIG) jtag_wide_sel <= jtag_wdata[7:0];
                    ADDR_WIDE_DATA: if (HAS_WIDE_TRIG &&
                                        jtag_wide_sel[7:4] < WORDS_PER_SAMPLE) begin
                        if (jtag_wide_sel[0]) wide_ma[jtag_wide_sel[7:4]] <= jtag_wdata;
                        else                  wide_va[jtag_wide_sel[7:4]] <= jtag_wdata;
                    end
                    ADDR_SQ_MODE:    if (HAS_STOR_QUAL) jtag_sq_mode <= jtag_wdata;
                    ADDR_SQ_VALUE:   if (HAS_STOR_QUAL) jtag_sq_value <= jtag_wdata;
                    ADDR_SQ_MASK:    if (HAS_STOR_QUAL) jtag_sq_mask <= jtag_wdata;
                    ADDR_CHAN_SEL:   if (HAS_CHANNEL_MUX) jtag_chan_sel <= jtag_wdata[7:0];
                    ADDR_DECIM:      if (HAS_DECIM) jtag_decim <= jtag_wdata[23:0];
                    ADDR_TRIG_EXT:   if (HAS_EXT_TRIG) jtag_trig_ext <= jtag_wdata[1:0];
                    ADDR_PROBE_SEL:  if (HAS_PROBE_MUX) jtag_probe_sel <= jtag_wdata[7:0];
                    ADDR_RLE_CTRL:   if (HAS_RLE) jtag_rle_ctrl <= jtag_wdata[1:0];
                    ADDR_RLE_POST_CLKS: if (HAS_RLE) jtag_rle_post_clks <= jtag_wdata[POST_CLK_W-1:0];
                    ADDR_STARTUP_ARM: jtag_startup_arm <= jtag_wdata[0];
                    ADDR_TRIG_HOLDOFF: jtag_trig_holdoff <= jtag_wdata[15:0];
                    ADDR_TRIG_DELAY: jtag_trig_delay   <= jtag_wdata[15:0];
                    ADDR_SEG_SEL:    if (HAS_SEGMENTS) jtag_seg_sel <= jtag_wdata[SEG_IDX_W-1:0];
                    ADDR_DATA_OFFSET: if (HAS_USER1_DATA) begin
                        jtag_data_offset <= jtag_wdata;
                        jtag_data_offset_clamped <= (jtag_wdata >= DATA_WINDOW_WORDS)
                            ? DATA_WINDOW_WORDS[DATA_OFFSET_W-1:0]
                            : jtag_wdata[DATA_OFFSET_W-1:0];
                    end
                    ADDR_BURST_PTR: begin
                        // Use the completed-capture snapshot; start pointers
                        // are written in sample_clk and must not feed USER2
                        // directly.
                        burst_start_ptr <= HAS_SEGMENTS
                            ? jtag_seg_start_ptr
                            : rb_start_ptr_jtag;
                        burst_timestamp <= jtag_wdata[31];
                        burst_rle       <= HAS_RLE && jtag_wdata[31] && jtag_wdata[30];
                        burst_start     <= ~burst_start;
                    end
                    default: begin
                        // Sequencer stage registers (5 regs x 4 bytes per
                        // stage), decoded against constant addresses: a
                        // runtime / and % by the 20-byte stride synthesizes
                        // to a divider and costs about a thousand LUTs.
                        if (HAS_SEQUENCER) begin
                            for (s = 0; s < TRIG_STAGES; s = s + 1) begin
                                if (jtag_addr == ADDR_SEQ_BASE + s * SEQ_STRIDE)
                                    jtag_seq_cfg[s] <= (HAS_DUAL_COMPARE
                                                        ? jtag_wdata
                                                        : (jtag_wdata & ~32'h0000_03F0))
                                                       ^ ((s == 0) ? SEQ0_CFG_FLIP : 32'h0);
                                if (jtag_addr == ADDR_SEQ_BASE + s * SEQ_STRIDE + 4)
                                    jtag_seq_value_a[s] <= jtag_wdata;
                                if (jtag_addr == ADDR_SEQ_BASE + s * SEQ_STRIDE + 8)
                                    jtag_seq_mask_a[s] <= jtag_wdata;
                                if (HAS_DUAL_COMPARE &&
                                    jtag_addr == ADDR_SEQ_BASE + s * SEQ_STRIDE + 12)
                                    jtag_seq_value_b[s] <= jtag_wdata;
                                if (HAS_DUAL_COMPARE &&
                                    jtag_addr == ADDR_SEQ_BASE + s * SEQ_STRIDE + 16)
                                    jtag_seq_mask_b[s] <= jtag_wdata;
                            end
                        end
                    end
                endcase
            end

        end
    end

    // ---- CDC: completed-capture metadata snapshot -------------------------
    wire rb_meta_sample_busy = rb_meta_toggle_sample ^ rb_meta_ack_sync2;
    // seg_count wraps to 0 on the last segment, so an arm or soft reset after
    // a finished segmented capture doesn't change it; done falling does.
    wire [3:0] stream_flags = {stream_rel_err, stream_hold, stream_raw, stream_on};
    // The ring publishes its counters with the segment descriptors, so a
    // window the host sees counted always has its descriptor in place.
    wire stream_event_sample = HAS_SEGMENTS &&
        (stream_ev_q || (stream_flags != stream_flags_d));
    wire rb_meta_event_sample = (done && !rb_done_d) ||
                                (HAS_SEGMENTS && (seg_count != rb_seg_count_d)) ||
                                (HAS_SEGMENTS && !done && rb_done_d) ||
                                (cmd_dropped_q && (done || HAS_SEGMENTS)) ||
                                stream_event_sample;
    // Hold the multi-bit snapshot stable until jtag_clk has copied it.
    // Fast segment updates can otherwise overwrite the source while the
    // toggle synchronizer is still in flight.  Nothing is sent while a
    // startup arm is pending: a reset that re-arms (STARTUP_ARM, CTRL=3)
    // publishes the armed state, not the idle one between.  Nor is anything
    // sent during sample_rst or right after it, so no snapshot is taken as
    // rb_valid_sample leaves its reset.
    wire rb_meta_send = !rb_meta_sample_busy && !startup_arm_pending &&
                        !sample_rst_guard[2] &&
                        ((rb_meta_pending_sample &&
                          (rb_meta_used || rb_valid_sample || HAS_SEGMENTS)) ||
                         rb_meta_event_sample);

    always @(posedge sample_clk) begin
        rb_meta_ack_sync1 <= rb_meta_ack_toggle_jtag;
        rb_meta_ack_sync2 <= rb_meta_ack_sync1;
        if (rb_meta_send)
            rb_meta_toggle_sample <= ~rb_meta_toggle_sample;
    end

    // A reset of the sample side sends a snapshot of the reset state (DONE
    // clear) after the one in flight, if any, has been copied.  After power-up
    // or a reset of both domains jtag_clk holds that state already, so nothing
    // is sent before the first event: a snapshot no one needs would keep the
    // handshake busy, and the DONE of a boot capture would be lost if
    // sample_clk stopped before jtag_clk started.  A segmented core always
    // sends it: STREAM_STATUS[6] must come back when a full reset swallowed
    // an ARM, and its startup arm takes the handshake anyway.
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst)
            rb_meta_pending_sample <= 1'b1;
        else if (rb_meta_send)
            rb_meta_pending_sample <= 1'b0;
        else if (rb_meta_event_sample)
            rb_meta_pending_sample <= 1'b1;
    end

    // Set by an event that has to wait too, so that it is sent later.
    // rb_valid_sample says the same of one already sent: should a marginal
    // hold_rst pulse clear only one of the two, the snapshot still goes.
    always @(posedge sample_clk or posedge hold_rst) begin
        if (hold_rst)
            rb_meta_used <= 1'b0;
        else if (rb_meta_event_sample)
            rb_meta_used <= 1'b1;
    end

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            rb_done_d <= 1'b0;
            rb_seg_count_d <= {SEG_IDX_W{1'b0}};
            stream_flags_d   <= 4'd0;
            cmd_dropped_q    <= 1'b0;
        end else begin
            rb_done_d <= done;
            rb_seg_count_d <= seg_count;
            stream_flags_d   <= stream_flags;
            // A dropped command changes no state, but a snapshot has to carry
            // its toggle level (rb_gen_sample): without it STREAM_STATUS[6]
            // stays clear, and so does the DONE of a boot capture whose
            // snapshot left before the toggle arrived.  Without segments only
            // DONE needs it, and one still to come brings the level along.
            cmd_dropped_q    <= cmd_taken && cmd_drop;
        end
    end

    // The snapshot has no reset: it must not change while it crosses.
    always @(posedge sample_clk) begin
        if (rb_meta_send) begin
            rb_done_sample <= done;
            rb_gen_sample <= {arm_toggle_sync4, reset_toggle_sync4};
            rb_capture_len_sample <= capture_len;
            rb_start_ptr_sample <= start_ptr;
            rb_stream_w_sample       <= stream_w_pub;
            rb_stream_r_sample       <= stream_r;
            rb_stream_session_sample <= stream_session;
            rb_stream_lost_sample    <= stream_lost;
            rb_stream_flags_sample   <= stream_flags;
            rb_stream_gap_sample     <= stream_seg_gap;
            for (rb_sample_i = 0; rb_sample_i < NUM_SEGMENTS; rb_sample_i = rb_sample_i + 1) begin
                rb_seg_start_ptr_sample[rb_sample_i] <= seg_start_ptr[rb_sample_i];
                // Without a clock limit every segment reads the
                // capture length, as on a core without seg_len.
                rb_seg_len_sample[rb_sample_i] <= !HAS_RLE_SEG_LEN ? {LEN_W{1'b0}}
                                                : post_clk_en ? seg_len[rb_sample_i]
                                                : capture_len;
            end
        end
    end

    // A reset of both domains drops the snapshot it finds in flight: it
    // describes a capture from before the reset.  jtag_clk copies nothing
    // while jtag_rst is asserted, so clearing the bit then is safe.
    always @(posedge sample_clk or posedge hold_rst) begin
        if (hold_rst)
            rb_valid_sample <= 1'b0;
        else if (rb_meta_send)
            rb_valid_sample <= 1'b1;
    end

    // A snapshot is taken while its toggle differs from the acknowledgement,
    // so one that arrives while jtag_rst is asserted is copied after it.  One
    // that is no longer valid is acknowledged without being copied: the
    // reset has left rb_*_jtag at 0.
    wire rb_meta_take = (rb_meta_toggle_sync2 != rb_meta_ack_toggle_jtag) && !jtag_rst;
    wire rb_meta_copy = rb_meta_take && rb_valid_sample;
    always @(posedge jtag_clk) begin
        rb_meta_toggle_sync1 <= rb_meta_toggle_sample;
        rb_meta_toggle_sync2 <= rb_meta_toggle_sync1;
        if (rb_meta_take)
            rb_meta_ack_toggle_jtag <= rb_meta_toggle_sync2;
    end

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            rb_capture_len_jtag <= {LEN_W{1'b0}};
            rb_start_ptr_jtag <= {PTR_W{1'b0}};
            rb_done_jtag <= 1'b0;
            rb_stream_w_jtag       <= 24'd0;
            rb_stream_r_jtag       <= 24'd0;
            rb_stream_session_jtag <= 8'd0;
            rb_stream_lost_jtag    <= 32'd0;
            rb_stream_flags_jtag   <= 4'd0;
            rb_stream_gap_jtag     <= {NUM_SEGMENTS{1'b0}};
            rb_stream_cur_jtag     <= 1'b0;
            for (rb_jtag_i = 0; rb_jtag_i < NUM_SEGMENTS; rb_jtag_i = rb_jtag_i + 1) begin
                rb_seg_start_ptr_jtag[rb_jtag_i] <= {PTR_W{1'b0}};
                rb_seg_len_jtag[rb_jtag_i]       <= {LEN_W{1'b0}};
            end
        end else begin
            // Every snapshot is acknowledged (rb_meta_take); a dropped ack would
            // leave the sample side busy and stop all later snapshots.
            if (rb_meta_copy) begin
                rb_capture_len_jtag <= rb_capture_len_sample;
                rb_start_ptr_jtag <= rb_start_ptr_sample;
                rb_stream_w_jtag       <= rb_stream_w_sample;
                rb_stream_r_jtag       <= rb_stream_r_sample;
                rb_stream_session_jtag <= rb_stream_session_sample;
                rb_stream_lost_jtag    <= rb_stream_lost_sample;
                rb_stream_flags_jtag   <= rb_stream_flags_sample;
                rb_stream_gap_jtag     <= rb_stream_gap_sample;
                for (rb_jtag_i = 0; rb_jtag_i < NUM_SEGMENTS; rb_jtag_i = rb_jtag_i + 1) begin
                    rb_seg_start_ptr_jtag[rb_jtag_i] <= rb_seg_start_ptr_sample[rb_jtag_i];
                    rb_seg_len_jtag[rb_jtag_i]       <= rb_seg_len_sample[rb_jtag_i];
                end
                // Done counts only for the latest ARM / reset: a capture that
                // completed while an ARM was still crossing is the previous
                // one.  One bit per toggle suffices, since a JTAG write takes
                // far longer than the toggle synchronizer.
                rb_done_jtag <= rb_done_sample &&
                                (rb_gen_sample == {arm_toggle_jtag, reset_toggle_jtag});
                rb_stream_cur_jtag <= (rb_gen_sample == {arm_toggle_jtag, reset_toggle_jtag});
            end
            if (jtag_wr_en && jtag_addr == ADDR_CTRL && (jtag_wdata[0] || jtag_wdata[1])) begin
                rb_done_jtag <= 1'b0;
                rb_stream_cur_jtag <= 1'b0;
            end
        end
    end

    // ---- CDC: arm/reset toggles --------------------------------------------
    always @(posedge sample_clk) begin
        arm_toggle_sync1   <= arm_toggle_jtag;
        arm_toggle_sync2   <= arm_toggle_sync1;
        arm_toggle_sync3   <= arm_toggle_sync2;
        arm_toggle_sync4   <= arm_toggle_sync3;
        reset_toggle_sync1 <= reset_toggle_jtag;
        reset_toggle_sync2 <= reset_toggle_sync1;
        reset_toggle_sync3 <= reset_toggle_sync2;
        reset_toggle_sync4 <= reset_toggle_sync3;
        reset_toggle_sync5 <= reset_toggle_sync4;
    end

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            startup_arm_pending <= (STARTUP_ARM != 0);
        end else begin
            if (reset_pulse)
                startup_arm_pending <= startup_arm_stage;
            else if (startup_arm_pulse)
                startup_arm_pending <= 1'b0;
        end
    end

    // ---- CDC: ARM / RESET in flight (STATUS[4]) ---------------------------
    // Set from a CTRL write with ARM or RESET until the sample side has taken
    // the toggle and that has come back to jtag_clk: sync4 for ARM, whose
    // latch takes *_hold on that edge, and sync5 for RESET, whose startup arm
    // (startup_arm_pending) takes it one edge later.  The *_hold
    // snapshot must not change before then, since the arm latch reads it
    // (see cdc_cfg), so a host waits for this bit to clear before writing
    // the next ARM or RESET.  It stays set while sample_clk is stopped.
    // startup_arm_pending is added because a startup arm also reads *_hold:
    // after a reset of the sample side (with or without JTAG), STATUS[4]
    // stays set until that arm has happened.
    reg arm_ack_sync1, arm_ack_sync2, reset_ack_sync1, reset_ack_sync2;
    // The startup_pend pair starts where startup_arm_pending starts, so the
    // bit is set from the first jtag_clk after reset, not two edges later.
    reg startup_pend_sync1, startup_pend_sync2;
    initial begin
        startup_pend_sync1 = (STARTUP_ARM != 0);
        startup_pend_sync2 = (STARTUP_ARM != 0);
    end
    always @(posedge jtag_clk) begin
        arm_ack_sync1   <= arm_toggle_sync4;
        arm_ack_sync2   <= arm_ack_sync1;
        reset_ack_sync1 <= reset_toggle_sync5;
        reset_ack_sync2 <= reset_ack_sync1;
    end
    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            startup_pend_sync1 <= (STARTUP_ARM != 0);
            startup_pend_sync2 <= (STARTUP_ARM != 0);
        end else begin
            startup_pend_sync1 <= startup_arm_pending;
            startup_pend_sync2 <= startup_pend_sync1;
        end
    end
    wire ctrl_cmd_busy = (arm_toggle_jtag ^ arm_ack_sync2) |
                         (reset_toggle_jtag ^ reset_ack_sync2) |
                         startup_pend_sync2;

    // ---- CDC: polled status bits (armed/triggered/overflow) into seam domain --
    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            armed_sync1 <= 1'b0;     armed_sync2 <= 1'b0;
            triggered_sync1 <= 1'b0; triggered_sync2 <= 1'b0;
            overflow_sync1 <= 1'b0;  overflow_sync2 <= 1'b0;
        end else begin
            armed_sync1 <= armed;         armed_sync2 <= armed_sync1;
            triggered_sync1 <= triggered; triggered_sync2 <= triggered_sync1;
            overflow_sync1 <= overflow;   overflow_sync2 <= overflow_sync1;
        end
    end

    // ---- CDC: config registers ---------------------------------------------
    // A CTRL write that arms or soft-resets snapshots the settings into
    // *_hold (jtag_clk), so a setting written after it does not reach that
    // capture.  The toggle reaching sync2 copies the snapshot, unchanged
    // since that write, into *_stage (sample_clk) one clock before the arm /
    // reset pulse latches it: an ARM or RESET uses exactly the settings
    // written before it, however slow sample_clk is.
    wire ext_snapshot_i = (EXT_ARM_EN != 0) && ext_snapshot && !jtag_rst;
    wire cfg_snapshot = (jtag_wr_en && !jtag_rst && jtag_addr == ADDR_CTRL &&
                         (jtag_wdata[0] || jtag_wdata[1])) || ext_snapshot_i;
    wire cfg_stage_en = (arm_toggle_sync2 ^ arm_toggle_sync3) |
                        (reset_toggle_sync2 ^ reset_toggle_sync3) |
                        ((EXT_ARM_EN != 0) && ext_stage);
    integer hi;
    always @(posedge jtag_clk or posedge hold_rst) begin
        if (hold_rst) begin
            hold_valid        <= 1'b0;
            pretrig_len_hold  <= 0;
            posttrig_len_hold <= 0;
            trig_mode_hold    <= 0;
            trig_value_hold   <= 0;
            trig_mask_hold    <= 0;
            chan_sel_hold     <= 0;
            probe_sel_hold   <= 0;
            decim_hold       <= 0;
            trig_ext_hold    <= DEFAULT_TRIG_EXT_MODE;
            startup_arm_hold <= (STARTUP_ARM != 0);
            trig_holdoff_hold <= 0;
            trig_delay_hold  <= 0;
            rle_en_hold      <= 0;
            rle_post_clks_hold <= 0;
            sq_mode_hold     <= 0;
            sq_value_hold    <= 0;
            sq_mask_hold     <= 0;
            for (hi = 0; hi < TRIG_STAGES; hi = hi + 1) begin
                seq_cfg_hold[hi]     <= 32'h0;
                seq_value_a_hold[hi] <= {SAMPLE_W{1'b0}};
                seq_mask_a_hold[hi]  <= {SAMPLE_W{1'b0}};
                seq_value_b_hold[hi] <= {SAMPLE_W{1'b0}};
                seq_mask_b_hold[hi]  <= {SAMPLE_W{1'b0}};
            end
        end else if (cfg_snapshot) begin
            hold_valid        <= 1'b1;
            pretrig_len_hold  <= jtag_pretrig_len[LEN_W-1:0];
            posttrig_len_hold <= jtag_posttrig_len[LEN_W-1:0];
            trig_mode_hold    <= jtag_trig_mode[1:0];
            trig_value_hold   <= jtag_trig_value_w;
            trig_mask_hold    <= jtag_trig_mask_w;
            chan_sel_hold     <= HAS_CHANNEL_MUX ? jtag_chan_sel : 8'h0;
            probe_sel_hold   <= HAS_PROBE_MUX ? jtag_probe_sel : 8'h0;
            decim_hold       <= HAS_DECIM ? jtag_decim : 24'h0;
            trig_ext_hold    <= HAS_EXT_TRIG ? jtag_trig_ext : 2'd0;
            startup_arm_hold <= jtag_startup_arm ||
                                (!ext_snapshot_i && jtag_wdata[0] && jtag_wdata[1]);
            trig_holdoff_hold <= jtag_trig_holdoff;
            trig_delay_hold  <= jtag_trig_delay;
            rle_en_hold      <= HAS_RLE && jtag_rle_ctrl[0];
            rle_post_clks_hold <= HAS_RLE ? jtag_rle_post_clks : {POST_CLK_W{1'b0}};
            sq_mode_hold     <= HAS_STOR_QUAL ? jtag_sq_mode[3:0] : 4'h0;
            sq_value_hold    <= HAS_STOR_QUAL ? jtag_sq_value_w : {SAMPLE_W{1'b0}};
            sq_mask_hold     <= HAS_STOR_QUAL ? jtag_sq_mask_w : {SAMPLE_W{1'b0}};
            for (hi = 0; hi < TRIG_STAGES; hi = hi + 1) begin
                if (HAS_SEQUENCER) begin
                    seq_cfg_hold[hi]     <= jtag_seq_cfg[hi];
                    seq_value_a_hold[hi] <= jtag_seq_value_a_w[hi];
                    seq_mask_a_hold[hi]  <= jtag_seq_mask_a_w[hi];
                end else begin
                    seq_cfg_hold[hi]     <= 32'h0;
                    seq_value_a_hold[hi] <= {SAMPLE_W{1'b0}};
                    seq_mask_a_hold[hi]  <= NARROW_MASK_ONES;
                end
                if (HAS_SEQUENCER && HAS_DUAL_COMPARE) begin
                    seq_value_b_hold[hi] <= jtag_seq_value_b_w[hi];
                    seq_mask_b_hold[hi]  <= jtag_seq_mask_b_w[hi];
                end else begin
                    seq_value_b_hold[hi] <= {SAMPLE_W{1'b0}};
                    seq_mask_b_hold[hi]  <= NARROW_MASK_ONES;
                end
            end
        end
    end

    // The wide settings (trigger, qualification and sequencer values, masks
    // and stage configs) skip *_stage: only the arm latch reads them, on the
    // arm pulse one clock after cfg_stage_en, and *_hold has not changed
    // since the CTRL write that sent the arm toggle (a host does not write
    // the next ARM or RESET while STATUS[4] is set), so the latch takes them
    // straight from *_hold.  A startup arm after a full reset reads the
    // reset values, like *_stage held; after a reset of sample_rst alone it
    // reads the last snapshot, where *_stage held its reset values.
    // A reset of jtag_rst alone keeps *_hold (hold_rst), so an arm still on
    // its way reads the settings its CTRL write took.
    always @(posedge sample_clk or posedge sample_rst) begin : cdc_cfg
        if (sample_rst) begin
            stage_valid        <= 1'b0;
            pretrig_len_stage  <= 0;
            posttrig_len_stage <= 0;
            trig_mode_stage    <= 0;
            chan_sel_stage     <= 0;
            probe_sel_stage   <= 0;
            decim_stage       <= 0;
            trig_ext_stage <= DEFAULT_TRIG_EXT_MODE;
            startup_arm_stage <= (STARTUP_ARM != 0);
            trig_holdoff_stage <= 0;
            trig_delay_stage  <= 0;
            rle_en_stage      <= 0;
            rle_post_clks_stage <= 0;
            sq_mode_stage     <= 0;
        end else if (cfg_stage_en) begin
            stage_valid <= hold_valid;
            pretrig_len_stage <= pretrig_len_hold;
            posttrig_len_stage <= posttrig_len_hold;
            trig_mode_stage <= trig_mode_hold;
            chan_sel_stage <= chan_sel_hold;
            probe_sel_stage <= probe_sel_hold;
            decim_stage <= decim_hold;
            trig_ext_stage <= trig_ext_hold;
            startup_arm_stage <= startup_arm_hold;
            trig_holdoff_stage <= trig_holdoff_hold;
            trig_delay_stage <= trig_delay_hold;
            rle_en_stage <= rle_en_hold;
            rle_post_clks_stage <= rle_post_clks_hold;
            sq_mode_stage <= sq_mode_hold;
        end
    end

    // ---- Continuous capture: settings and release mailbox -----------------
    // STREAM_CTRL is staged with the other settings on ARM.
    // A release written while the previous one is in flight is dropped: the
    // host waits for STREAM_STATUS[0] to clear.
    wire rel_take = HAS_SEGMENTS && jtag_wr_en && jtag_addr == ADDR_STREAM_RELEASE &&
                    (jtag_rel_req == jtag_rel_ack_sync2) && !jtag_rst;
    always @(posedge jtag_clk) begin
        jtag_rel_ack_sync1 <= rel_req_sync3;
        jtag_rel_ack_sync2 <= jtag_rel_ack_sync1;
        if (rel_take)
            jtag_rel_req <= ~jtag_rel_req;
    end

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            jtag_stream_ctrl   <= 6'h0;
        end else begin
            if (HAS_SEGMENTS && jtag_wr_en && jtag_addr == ADDR_STREAM_CTRL)
                jtag_stream_ctrl <= jtag_wdata[5:0];
        end
    end

    // Like *_hold, the payload outlives a reset of jtag_rst alone: a release
    // still crossing reads the session and sequence number it was sent with.
    always @(posedge jtag_clk or posedge hold_rst) begin
        if (hold_rst) begin
            stream_cfg_hold  <= 2'b00;
            jtag_rel_payload <= 32'h0;
            jtag_rel_valid   <= 1'b0;
        end else begin
            if (cfg_snapshot)
                stream_cfg_hold <= HAS_SEGMENTS ? jtag_stream_ctrl[1:0] : 2'b00;
            if (rel_take) begin
                jtag_rel_payload <= jtag_wdata;
                jtag_rel_valid   <= 1'b1;
            end
        end
    end

    // A release names the session it belongs to and the sequence number of
    // the last window the host has read.  It is taken only for the running
    // session and only up to the windows completed so far; a repeat is
    // harmless.
    wire [23:0] rel_seq      = jtag_rel_payload[23:0];
    wire [23:0] rel_advance  = rel_seq - stream_r;
    // The release is taken on the edge sync2 ^ sync3 and acknowledged by
    // sync3, which follows the request level, so the two sides agree again
    // within three clocks of any reset or power-up value.  A release inside
    // the synchronizer when sample_rst is released is dropped, as a command
    // is (sample_rst_guard), and so is one whose payload a reset of both
    // domains cleared before it got here (jtag_rel_valid).
    wire        rel_strobe   = (rel_req_sync2 ^ rel_req_sync3) & !sample_rst_guard[1] &
                               jtag_rel_valid;
    always @(posedge sample_clk) begin
        rel_req_sync1 <= jtag_rel_req;
        rel_req_sync2 <= rel_req_sync1;
        rel_req_sync3 <= rel_req_sync2;
    end
    wire        rel_ok       = stream_on && (jtag_rel_payload[31:24] == stream_session) &&
                               (rel_advance <= stream_owned);
    wire        stream_lost_inc = stream_hold && stream_lost != 32'hFFFF_FFFF &&
                                  (!stream_raw || store_eligible);

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            stream_cfg_stage <= 2'b00;
            stream_r         <= 24'd0;
            stream_w_d1      <= 24'd0;
            stream_w_pub     <= 24'd0;
            stream_session   <= 8'd0;
            stream_lost      <= 32'd0;
            stream_rel_err   <= 1'b0;
            stream_ev_q      <= 1'b0;
        end else begin
            if (cfg_stage_en)
                stream_cfg_stage <= stream_cfg_hold;
            // An ARM / reset always moves stream_session; otherwise each
            // term is exactly the condition under which its register below
            // takes a new value.
            stream_ev_q <= any_arm_pulse || reset_pulse ||
                           (stream_w_d1 != stream_w_pub) || stream_lost_inc ||
                           (rel_strobe && rel_ok && rel_advance != 24'd0);
            // Published two clocks late: the last write of a completed
            // window (queued with INPUT_PIPE) has landed by then.
            stream_w_d1  <= stream_w;
            stream_w_pub <= stream_w_d1;
            if (stream_lost_inc)
                stream_lost <= stream_lost + 32'd1;
            if (rel_strobe) begin
                // The payload is stable: jtag_clk holds it until this
                // acknowledgement returns.
                if (rel_ok)
                    stream_r <= rel_seq;
                else
                    stream_rel_err <= 1'b1;
            end
            if (any_arm_pulse || reset_pulse) begin
                stream_r       <= 24'd0;
                stream_w_d1    <= 24'd0;
                stream_w_pub   <= 24'd0;
                stream_lost    <= 32'd0;
                stream_rel_err <= 1'b0;
                stream_session <= stream_session + 8'd1;
            end
        end
    end

    // Phase 2: external trigger_in synchronizer
    generate
        if (HAS_EXT_TRIG) begin : g_ext_trig_sync
            always @(posedge sample_clk or posedge sample_rst) begin
                if (sample_rst) begin
                    trig_in_sync1 <= 1'b0;
                    trig_in_sync2 <= 1'b0;
                end else begin
                    trig_in_sync1 <= trigger_in;
                    trig_in_sync2 <= trig_in_sync1;
                end
            end
        end else begin : g_no_ext_trig_sync
            always @(posedge sample_clk) begin
                trig_in_sync1 = 1'b0;
                trig_in_sync2 = 1'b0;
            end
        end

        if (HAS_EXT_TRIG && EXT_ALIGN > 0) begin : g_ext_trig_align
            reg  [EXT_ALIGN-1:0] trig_in_dly;
            initial trig_in_dly = {EXT_ALIGN{1'b0}};
            wire [EXT_ALIGN:0]   trig_in_chain = {trig_in_dly, trig_in_sync2};
            always @(posedge sample_clk or posedge sample_rst) begin
                if (sample_rst)
                    trig_in_dly <= {EXT_ALIGN{1'b0}};
                else
                    trig_in_dly <= trig_in_chain[EXT_ALIGN-1:0];
            end
            assign trig_in_aligned = trig_in_dly[EXT_ALIGN-1];
        end else begin : g_no_ext_trig_align
            assign trig_in_aligned = trig_in_sync2;
        end
    endgenerate

    // ---- Latch config on arm -----------------------------------------------
    always @(posedge sample_clk or posedge sample_rst) begin : latch_cfg
        integer si;
        if (sample_rst) begin
            pretrig_len      <= 0;
            posttrig_len     <= 0;
            trig_cmp_mode_a  <= 4'd0;  // EQ
            trig_cmp_mode_b  <= 4'd0;
            trig_combine     <= 2'd0;  // A only
            trig_value       <= {SAMPLE_W{1'b0}};
            trig_mask        <= TRIG_MASK_ONES;
            trig_value_b     <= {SAMPLE_W{1'b0}};
            trig_mask_b      <= NARROW_MASK_ONES;
            sq_enable        <= 1'b0;
            sq_cmp_mode      <= 4'd0;
            sq_value         <= {SAMPLE_W{1'b0}};
            sq_mask          <= {SAMPLE_W{1'b0}};
            rle_active       <= 1'b0;
            rle_post_clks    <= {POST_CLK_W{1'b0}};
            post_clk_en      <= 1'b0;
            post_clk_one     <= 1'b0;
            chan_sel         <= 8'h0;
            probe_sel        <= 8'h0;
            decim_ratio      <= 24'h0;
            ext_trig_mode    <= DEFAULT_TRIG_EXT_MODE;
            trig_delay       <= 16'h0;
            for (si = 0; si < TRIG_STAGES; si = si + 1) begin
                seq_mode_a[si]       <= 4'd0;
                seq_mode_b[si]       <= 4'd0;
                seq_combine[si]      <= 2'd0;
                seq_value_a[si]      <= {SAMPLE_W{1'b0}};
                seq_mask_a[si]       <= NARROW_MASK_ONES;
                seq_value_b[si]      <= {SAMPLE_W{1'b0}};
                seq_mask_b[si]       <= NARROW_MASK_ONES;
                seq_count_target[si] <= 16'h0;
                seq_next_state[si]   <= {SEQ_STATE_W{1'b0}};
                seq_is_final[si]     <= 1'b0;
            end
        end else if (any_arm_pulse) begin
            pretrig_len      <= pretrig_len_stage;
            posttrig_len     <= posttrig_len_stage;
            trig_value       <= trig_value_hold;
            trig_mask        <= trig_mask_hold;
            // Stage-0 compare modes
            if (HAS_SEQUENCER && seq_cfg_hold[0][9:0] != 10'd0) begin
                trig_cmp_mode_a <= seq_cfg_hold[0][3:0];
                trig_cmp_mode_b <= HAS_DUAL_COMPARE ? seq_cfg_hold[0][7:4] : 4'd0;
                trig_combine    <= HAS_DUAL_COMPARE ? seq_cfg_hold[0][9:8] : 2'd0;
            end else begin
                // TRIG_MODE: 1 value_match (EQ), 2 edge_detect (CHANGED),
                // 3 both (EQ or CHANGED, one comparator, same value/mask).
                trig_cmp_mode_a <= (trig_mode_stage == 2'b11) ? 4'd9 :
                                   trig_mode_stage[1] ? 4'd8 : 4'd0;
                trig_cmp_mode_b <= 4'd0;
                trig_combine    <= 2'd0;
            end
            trig_value_b     <= (HAS_SEQUENCER && HAS_DUAL_COMPARE)
                                 ? seq_value_b_hold[0] : {SAMPLE_W{1'b0}};
            trig_mask_b      <= (HAS_SEQUENCER && HAS_DUAL_COMPARE)
                                 ? seq_mask_b_hold[0] : NARROW_MASK_ONES;
            // Channel select (clamped to valid range)
            chan_sel         <= chan_sel_next;
            // Probe mux select (clamped when enabled)
            probe_sel        <= probe_sel_next;
            // Storage qualification
            sq_enable        <= sq_mode_on;
            sq_cmp_mode      <= sq_mode_on ? sq_mode_stage - 4'd1 : 4'h0;
            sq_value         <= HAS_STOR_QUAL ? sq_value_hold : {SAMPLE_W{1'b0}};
            sq_mask          <= HAS_STOR_QUAL ? sq_mask_hold : {SAMPLE_W{1'b0}};
            rle_active       <= rle_active_next;
            rle_post_clks    <= rle_post_clks_stage;
            post_clk_en      <= rle_active_next && (rle_post_clks_stage != {POST_CLK_W{1'b0}});
            post_clk_one     <= (rle_post_clks_stage == {{(POST_CLK_W-1){1'b0}}, 1'b1});
            // Phase 1: decimation
            decim_ratio      <= HAS_DECIM ? decim_stage : 24'h0;
            // Phase 2: external trigger
            ext_trig_mode    <= HAS_EXT_TRIG ? trig_ext_stage : 2'd0;
            // Trigger delay (sample clocks) — latched on arm
            trig_delay       <= trig_delay_stage;
            // Sequencer stages
            for (si = 0; si < TRIG_STAGES; si = si + 1) begin
                seq_mode_a[si]       <= HAS_SEQUENCER ? seq_cfg_hold[si][3:0] : 4'd0;
                seq_mode_b[si]       <= (HAS_SEQUENCER && HAS_DUAL_COMPARE)
                                         ? seq_cfg_hold[si][7:4] : 4'd0;
                seq_combine[si]      <= (HAS_SEQUENCER && HAS_DUAL_COMPARE)
                                         ? seq_cfg_hold[si][9:8] : 2'd0;
                seq_next_state[si]   <= HAS_SEQUENCER
                                         ? seq_cfg_hold[si][10 +: SEQ_STATE_W]
                                         : {SEQ_STATE_W{1'b0}};
                seq_is_final[si]     <= HAS_SEQUENCER ? (seq_cfg_hold[si][12] ^ (si == 0))
                                                      : 1'b0;
                seq_count_target[si] <= HAS_SEQUENCER ? seq_cfg_hold[si][31:16] : 16'h0;
                seq_value_a[si]      <= HAS_SEQUENCER ? seq_value_a_hold[si] : {SAMPLE_W{1'b0}};
                seq_mask_a[si]       <= HAS_SEQUENCER ? seq_mask_a_hold[si] : NARROW_MASK_ONES;
                seq_value_b[si]      <= (HAS_SEQUENCER && HAS_DUAL_COMPARE)
                                         ? seq_value_b_hold[si] : {SAMPLE_W{1'b0}};
                seq_mask_b[si]       <= (HAS_SEQUENCER && HAS_DUAL_COMPARE)
                                         ? seq_mask_b_hold[si] : NARROW_MASK_ONES;
            end
        end
    end

    // ---- Previous sample register ------------------------------------------
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) probe_prev <= {SAMPLE_W{1'b0}};
        else            probe_prev <= active_probe;
    end

    // ---- Phase 1: Decimation counter (sample_clk domain) -------------------
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            decim_count <= 24'h0;
        end else begin
            if (!HAS_DECIM) begin
                decim_count <= 24'h0;
            end else if (any_arm_pulse || reset_pulse) begin
                // A soft reset must not leave the count mid-ratio: idle
                // prefill stores only on decim_tick, and idle holds the count.
                decim_count <= 24'h0;
            end else if (armed && !done) begin
                if (decim_count >= decim_ratio)
                    decim_count <= 24'h0;
                else
                    decim_count <= decim_count + 1'b1;
            end
        end
    end

    // ---- Capture state machine ---------------------------------------------
    wire [LEN_W-1:0] post_store_limit = posttrig_len;
    wire [LEN_W:0] config_capture_len =
        {1'b0, pretrig_len_stage} + {1'b0, posttrig_len_stage} + {{LEN_W{1'b0}}, 1'b1};
    wire [LEN_W:0] capture_len_next =
        {1'b0, pretrig_len} + {1'b0, posttrig_len} + {{LEN_W{1'b0}}, 1'b1};
    wire trigger_commit_now = armed && !done && !triggered && !capture_restart && !stream_hold &&
        pretrigger_ready && trigger_holdoff_done && !sel_flush_active &&
        ((trig_delay_pending && (trig_delay_count == 16'h0)) ||
         (!trig_delay_pending && trigger_hit && (trig_delay == 16'h0)));
    assign tap_sample  = rle_sample;
    assign tap_trigger = trigger_commit_now;
    wire post_store_now = armed && !done && triggered && store_enable &&
                          !post_left_zero;
    // RLE clock limit: this clock is the last the post-trigger window covers.
    wire clk_stop_now = HAS_RLE && post_clk_en && post_clk_last;
    // The post-trigger window (segment or capture) completes on this clock.
    wire post_done_now = post_left_zero || (store_enable && post_left_one) || clk_stop_now;
    // Entries in the window when it completes.  A clock stop ends it short:
    // post_left entries are still missing, less this clock's if it opens one.
    wire [LEN_W-1:0] capture_len_done = !clk_stop_now ? capture_len :
        capture_len - post_left + {{(LEN_W-1){1'b0}}, (store_enable && !post_left_zero)};
    wire pre_store_now = !done && !triggered &&
                         (store_enable || trigger_commit_now);
    assign mem_we_a = pre_store_now || post_store_now;
    assign mem_addr_a = ((PROBE_PIPE >= 1) && mem_we_a_q) ? mem_wr_addr_q : wr_ptr;

    // Register the RAM write command so address, data, and enable stay
    // aligned and the trigger/WEA path does not have to reach the BRAM in
    // the same cycle as trigger evaluation.
    //
    // A queued write always lands, arm and soft reset included.  It carries
    // its own address, and the pointer that produced it has already advanced;
    // cancelling it left that address holding a sample one buffer-length old,
    // inside any pre-trigger window reaching back across the arm.  With
    // PROBE_PIPE = 0 the same sample is written on the arm edge itself.
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            mem_we_a_q     <= 1'b0;
            mem_wr_addr_q  <= {PTR_W{1'b0}};
            mem_wr_data_q  <= {SAMPLE_W{1'b0}};
            mem_wr_ts_q    <= {TS_DATA_W{1'b0}};
        end else begin
            mem_we_a_q <= mem_we_a;
            if (mem_we_a) begin
                mem_wr_addr_q <= wr_ptr;
                // The registered compare and storage-qualification hits
                // describe the previous sample, so that is the one stored.
                mem_wr_data_q <= probe_prev;
                mem_wr_ts_q   <= ts_counter_cur;
            end
        end
    end

    // ---- Run-length capture: count RAM ------------------------------------
    // A store opens an entry with count 0.  A repeat of the newest entry's
    // sample in a cycle that would have stored extends it instead: the
    // count goes up and is rewritten at the entry's address.  The count
    // write is registered so a new entry and the next cycle's extend of it
    // reach the RAM in order whatever PROBE_PIPE is.
    wire rle_extend = rle_repeat && store_enable_base && !trigger_commit_now &&
                      ((!done && !triggered) ||
                       (armed && !done && triggered && !post_left_zero));
    // This cycle completes the segment (or the capture); the next segment's
    // first sample must open its own entry.
    wire rle_seg_end = armed && !done && !capture_restart && triggered && post_done_now;
    reg                  rle_we_q;
    reg [PTR_W-1:0]      rle_wr_addr_q;
    reg [RLE_DATA_W-1:0] rle_wr_count_q;
    wire [RLE_DATA_W-1:0] rle_dout_b;

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            rle_open       <= 1'b0;
            rle_value      <= {SAMPLE_W{1'b0}};
            rle_count      <= {RLE_DATA_W{1'b0}};
            rle_addr       <= {PTR_W{1'b0}};
            rle_we_q       <= 1'b0;
            rle_wr_addr_q  <= {PTR_W{1'b0}};
            rle_wr_count_q <= {RLE_DATA_W{1'b0}};
        end else begin
            rle_we_q       <= HAS_RLE && (mem_we_a || rle_extend);
            rle_wr_addr_q  <= mem_we_a ? wr_ptr : rle_addr;
            rle_wr_count_q <= mem_we_a ? {RLE_DATA_W{1'b0}} : rle_count + 1'b1;
            if (!HAS_RLE || capture_restart || sel_flush_active || rle_seg_end) begin
                rle_open <= 1'b0;
            end else if (mem_we_a) begin
                rle_open  <= rle_active;
                rle_value <= rle_sample;
                rle_count <= {RLE_DATA_W{1'b0}};
                rle_addr  <= wr_ptr;
            end else if (rle_extend) begin
                rle_count <= rle_count + 1'b1;
            end
        end
    end

    generate
        if (HAS_RLE) begin : g_rle
            dpram #(.WIDTH(RLE_DATA_W), .DEPTH(DEPTH)) u_rlebuf (
                .clk_a  (sample_clk),
                .we_a   (rle_we_q),
                .addr_a (rle_wr_addr_q),
                .din_a  (rle_wr_count_q),
                .dout_a (),
                .clk_b  (jtag_clk),
                .addr_b (mem_addr_b),
                .dout_b (rle_dout_b)
            );
        end else begin : g_no_rle
            assign rle_dout_b = {RLE_DATA_W{1'b0}};
        end
    endgenerate

    // Aux lane: timestamps, or run counts.
    wire [AUX_DATA_W-1:0] aux_ts_b;
    wire [AUX_DATA_W-1:0] aux_rle_b;
    generate
        if (TIMESTAMP_W > 0) begin : g_aux_ts
            assign aux_ts_b = ts_dout_b;  // AUX_W == TIMESTAMP_W
        end else begin : g_aux_no_ts
            assign aux_ts_b = {AUX_DATA_W{1'b0}};
        end
        if (HAS_RLE && AUX_DATA_W > RLE_DATA_W) begin : g_aux_rle_pad
            assign aux_rle_b = {{(AUX_DATA_W - RLE_DATA_W){1'b0}}, rle_dout_b};
        end else if (HAS_RLE) begin : g_aux_rle
            assign aux_rle_b = rle_dout_b;
        end else begin : g_aux_no_rle
            assign aux_rle_b = {AUX_DATA_W{1'b0}};
        end
    endgenerate
    assign burst_rd_ts_data = burst_rle ? aux_rle_b : aux_ts_b;

    // Phase 2: trigger_out pulse
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst)
            trigger_out_r <= 1'b0;
        else
            // One pulse per trigger: hits during the trigger-delay countdown
            // are not evaluated, so they must not extend or repeat it.
            trigger_out_r <= (armed && !triggered && !capture_restart &&
                              !trig_delay_pending &&
                              pretrigger_ready && trigger_holdoff_done &&
                              !sel_flush_active && trigger_hit && !stream_hold &&
                              !(stream_on && stream_raw)) ? 1'b1 : 1'b0;
    end

    // Phase 4: segment base address
    wire [PTR_W-1:0] seg_base =
        HAS_SEGMENTS ? (cur_segment * SEG_DEPTH[PTR_W-1:0]) : {PTR_W{1'b0}};
    wire [PTR_W-1:0] wr_seg_off = wr_ptr - seg_base;
    wire [PTR_W-1:0] trig_seg_off = trig_ptr - seg_base;
    wire [PTR_W-1:0] capture_start_ptr =
        (HAS_SEGMENTS && !segment_wrapped && {1'b0, trig_seg_off} < pretrig_len)
            ? seg_base
            : seg_base + ((trig_ptr - seg_base + SEG_DEPTH - pretrig_len[PTR_W-1:0]) & (SEG_DEPTH - 1));

    integer seg_i;
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            armed       <= 1'b0;
            triggered   <= 1'b0;
            done        <= 1'b0;
            overflow    <= 1'b0;
            wr_ptr      <= {PTR_W{1'b0}};
            trig_ptr    <= {PTR_W{1'b0}};
            start_ptr   <= {PTR_W{1'b0}};
            post_left   <= {LEN_W{1'b0}};
            post_left_zero <= 1'b1;
            post_left_one  <= 1'b0;
            pre_count   <= {LEN_W{1'b0}};
            capture_len <= {LEN_W{1'b0}};
            seq_state   <= {SEQ_STATE_W{1'b0}};
            seq_counter <= 16'h0;
            trig_holdoff       <= 16'h0;
            trig_holdoff_active <= 1'b0;
            trig_holdoff_count  <= 16'h0;
            trig_delay_pending <= 1'b0;
            trig_delay_count   <= 16'h0;
            cur_segment <= {SEG_IDX_W{1'b0}};
            seg_count   <= {SEG_IDX_W{1'b0}};
            all_seg_done <= 1'b0;
            segment_wrapped <= 1'b0;
            stream_on       <= 1'b0;
            stream_raw      <= 1'b0;
            stream_w        <= 24'd0;
            stream_bank_gap <= 1'b0;
            stream_seg_gap  <= {NUM_SEGMENTS{1'b0}};
            post_clk_left <= {POST_CLK_W{1'b0}};
            post_clk_last <= 1'b0;
            for (seg_i = 0; seg_i < NUM_SEGMENTS; seg_i = seg_i + 1) begin
                seg_start_ptr[seg_i] <= {PTR_W{1'b0}};
                seg_len[seg_i]       <= {LEN_W{1'b0}};
            end
        end else begin
            if (reset_pulse) begin
                armed       <= 1'b0;
                triggered   <= 1'b0;
                done        <= 1'b0;
                overflow    <= 1'b0;
                wr_ptr      <= {PTR_W{1'b0}};
                post_left   <= {LEN_W{1'b0}};
                post_left_zero <= 1'b1;
                post_left_one  <= 1'b0;
                pre_count   <= {LEN_W{1'b0}};
                capture_len <= {LEN_W{1'b0}};
                trig_holdoff_active <= 1'b0;
                trig_holdoff_count  <= 16'h0;
                trig_delay_pending <= 1'b0;
                trig_delay_count   <= 16'h0;
                cur_segment <= {SEG_IDX_W{1'b0}};
                seg_count   <= {SEG_IDX_W{1'b0}};
                all_seg_done <= 1'b0;
                segment_wrapped <= 1'b0;
                stream_on       <= 1'b0;
                stream_raw      <= 1'b0;
                stream_w        <= 24'd0;
                stream_bank_gap <= 1'b0;
                stream_seg_gap  <= {NUM_SEGMENTS{1'b0}};
                for (seg_i = 0; seg_i < NUM_SEGMENTS; seg_i = seg_i + 1) begin
                    seg_start_ptr[seg_i] <= {PTR_W{1'b0}};
                    seg_len[seg_i]       <= {LEN_W{1'b0}};
                end
            end

            if (done) begin
                armed              <= 1'b0;
                post_left   <= {LEN_W{1'b0}};
                post_left_zero <= 1'b1;
                post_left_one  <= 1'b0;
                trig_delay_pending <= 1'b0;
                trig_delay_count   <= 16'h0;
                // Sample writes are frozen while done is held (the host is
                // reading the buffer out), so the rolling pre-arm history now
                // has a hole in it.  pre_count must stop vouching for it, or
                // the next arm lets a trigger commit immediately and
                // start_ptr reaches back across the freeze into the previous
                // capture -- a window spliced from two moments with nothing
                // marking the join.  Segmented builds already clear pre_count
                // on arm and on segment auto-rearm, so this is single-segment
                // only.
                if (!HAS_SEGMENTS)
                    pre_count <= {LEN_W{1'b0}};
            end

            if (any_arm_pulse) begin
                armed       <= 1'b1;
                triggered   <= 1'b0;
                done        <= 1'b0;
                if (HAS_RLE_SEG_LEN)
                    for (seg_i = 0; seg_i < NUM_SEGMENTS; seg_i = seg_i + 1)
                        seg_len[seg_i] <= {LEN_W{1'b0}};
                if (HAS_SEGMENTS)
                    wr_ptr  <= {PTR_W{1'b0}};
                post_left   <= {LEN_W{1'b0}};
                post_left_zero <= 1'b1;
                post_left_one  <= 1'b0;
                // A switched selection voids the rolling pre-arm history (it
                // holds the old selection's samples), as does the
                // qualification bubble above.  So does a restart of a
                // capture that had triggered: once its post-trigger samples
                // are in, it stops writing, leaving a hole.
                if (HAS_SEGMENTS || arm_voids_history || triggered)
                    pre_count <= {LEN_W{1'b0}};
                seq_state   <= {SEQ_STATE_W{1'b0}};
                seq_counter <= 16'h0;
                trig_holdoff <= trig_holdoff_stage;
                trig_holdoff_active <= (trig_holdoff_stage != 16'h0);
                trig_holdoff_count  <= (trig_holdoff_stage != 16'h0)
                    ? (trig_holdoff_stage - 16'h1) : 16'h0;
                trig_delay_pending <= 1'b0;
                trig_delay_count   <= 16'h0;
                cur_segment <= {SEG_IDX_W{1'b0}};
                seg_count   <= {SEG_IDX_W{1'b0}};
                all_seg_done <= 1'b0;
                segment_wrapped <= 1'b0;
                stream_on       <= HAS_SEGMENTS && stream_cfg_stage[0] && !rle_active_next;
                stream_raw      <= HAS_SEGMENTS && stream_cfg_stage[0] && stream_cfg_stage[1];
                stream_w        <= 24'd0;
                stream_bank_gap <= 1'b0;
                stream_seg_gap  <= {NUM_SEGMENTS{1'b0}};
                // Overflow check: use SEG_DEPTH for segmented mode
                if (NUM_SEGMENTS > 1)
                    overflow <= (config_capture_len > SEG_DEPTH);
                else
                    overflow <= (config_capture_len > DEPTH);
            end

            // Issue #10: in single-segment mode, keep BRAM populated before
            // arm so a fast trigger can use real pre-arm history instead of
            // waiting for a post-arm prefill window.  Segmented captures reset
            // the write pointer on each arm, so pre-arm writes there would only
            // leak stale samples into segment 0 — gate the prefill on
            // !HAS_SEGMENTS while still clearing trig-delay state every idle
            // cycle.
            // A soft reset restarts the ring; prefill must not override it.
            if (!armed && !done && !reset_pulse) begin
                trig_delay_pending <= 1'b0;
                trig_delay_count   <= 16'h0;
                if (!HAS_SEGMENTS) begin
                    if (mem_we_a) begin
                        wr_ptr <= wr_ptr + 1'b1;
                        if (wr_ptr >= DEPTH_LAST)
                            wr_ptr <= {PTR_W{1'b0}};
                    end
                    // Count the whole ring, not just the last arm's
                    // pre-trigger length, so the next arm finds the history
                    // whatever its own length.
                    if (store_enable && pre_count != DEPTH_LEN &&
                        !(any_arm_pulse && arm_voids_history))
                        pre_count <= pre_count + 1'b1;
                end
            end

            // An arm or soft reset on this edge restarts the capture, so the
            // running capture's decisions below must not override it.  Only
            // the single-segment ring still advances past the sample stored
            // on this edge, which keeps the rolling history contiguous.
            //
            // Store sample (qualified + decimated).  A trigger commit
            // force-stores the anchor sample so samples[pretrig] remains
            // the committed trigger sample even when decimation or storage
            // qualification would otherwise skip that cycle.
            if (armed && !done && mem_we_a && !reset_pulse &&
                !(HAS_SEGMENTS && any_arm_pulse)) begin
                wr_ptr <= wr_ptr + 1'b1;
                // Phase 4: segment-aware wrap
                if (NUM_SEGMENTS > 1) begin
                    if (wr_seg_off >= SEG_DEPTH_LAST) begin
                        wr_ptr <= seg_base;
                        segment_wrapped <= 1'b1;
                    end else begin
                        wr_ptr <= wr_ptr + 1'b1;
                    end
                end
            end

            if (stream_hold && !capture_restart)
                stream_bank_gap <= 1'b1;

            if (armed && !done && !capture_restart && !stream_hold) begin
                if (trig_holdoff_active) begin
                    if (trig_holdoff_count == 16'h0)
                        trig_holdoff_active <= 1'b0;
                    else
                        trig_holdoff_count <= trig_holdoff_count - 16'h1;
                end
                if (!triggered && !trigger_commit_now && store_enable && !pretrigger_ready)
                    pre_count <= pre_count + 1'b1;

                // Trigger / sequencer evaluation (runs every cycle, NOT gated by decimation)
                if (!triggered) begin
                    if (trig_holdoff_active || sel_flush_active) begin
                        // Ignore trigger / sequencer activity until the
                        // post-arm holdoff window and any selection flush
                        // expire.
                        if (!trig_delay_pending)
                            trig_delay_count <= 16'h0;
                    end else if (trig_delay_pending) begin
                        // Counting down sample-clock cycles between the
                        // trigger event and the committed trigger sample.
                        // Buffer continues to record (gated by store_enable
                        // above).  At terminal count, commit trig_ptr from
                        // the *current* wr_ptr — this is now `trig_delay`
                        // store events later than the original cause.
                        if (trig_delay_count == 16'h0) begin
                            triggered          <= 1'b1;
                            trig_ptr           <= wr_ptr;
                            post_left          <= post_store_limit;
                            post_left_zero     <= (post_store_limit == {LEN_W{1'b0}});
                            post_left_one      <= (post_store_limit == LEN_ONE);
                            capture_len        <= capture_len_next[LEN_W-1:0];
                            post_clk_left      <= rle_post_clks;
                            post_clk_last      <= post_clk_one;
                            trig_delay_pending <= 1'b0;
                        end else begin
                            trig_delay_count <= trig_delay_count - 1'b1;
                        end
                    end else if (pretrigger_ready && trigger_hit) begin
                        if (trig_delay == 16'h0) begin
                            // Zero delay: legacy behavior, commit immediately.
                            triggered   <= 1'b1;
                            trig_ptr    <= wr_ptr;
                            post_left          <= post_store_limit;
                            post_left_zero     <= (post_store_limit == {LEN_W{1'b0}});
                            post_left_one      <= (post_store_limit == LEN_ONE);
                            capture_len <= capture_len_next[LEN_W-1:0];
                            post_clk_left      <= rle_post_clks;
                            post_clk_last      <= post_clk_one;
                        end else begin
                            // Enter delay countdown.  trig_delay_count is
                            // the number of *additional* cycles after this
                            // one before commit, so subtract 1.
                            trig_delay_pending <= 1'b1;
                            trig_delay_count   <= trig_delay - 16'h1;
                        end
                    end else if (pretrigger_ready && seq_advance) begin
                        trig_delay_count <= 16'h0;
                        seq_state   <= seq_next_state[seq_state];
                        seq_counter <= 16'h0;
                    end else if (pretrigger_ready && TRIG_STAGES > 1 && seq_stage_hit) begin
                        trig_delay_count <= 16'h0;
                        // Saturate: hits held back by the external-trigger
                        // combine keep counting and must not wrap to 0.
                        if (seq_counter != 16'hFFFF)
                            seq_counter <= seq_counter + 1'b1;
                    end else begin
                        trig_delay_count <= 16'h0;
                    end
                end else begin
                    trig_delay_pending <= 1'b0;
                    trig_delay_count   <= 16'h0;
                    // Post-trigger countdown (counts stored samples only).
                    // With RLE a clock limit can end the window first.
                    if (post_done_now) begin
                        // Segment complete
                        capture_len <= capture_len_done;
                        if (NUM_SEGMENTS > 1) begin
                            // Ring start within this segment. Before the
                            // segment has wrapped, don't point pretrigger
                            // history into unwritten tail addresses.
                            seg_start_ptr[cur_segment] <= capture_start_ptr;
                            if (HAS_RLE_SEG_LEN)
                                seg_len[cur_segment] <= capture_len_done;
                            if (stream_on) begin
                                stream_w        <= stream_w + 24'd1;
                                stream_seg_gap[cur_segment] <= stream_bank_gap;
                            end
                            stream_bank_gap <= 1'b0;
                            if (cur_segment == NUM_SEGMENTS - 1 && !stream_on) begin
                                // All segments done
                                done      <= 1'b1;
                                armed     <= 1'b0;
                                start_ptr <= seg_start_ptr[0];
                                all_seg_done <= 1'b1;
                                seg_count    <= seg_count + 1'b1;
                            end else begin
                                // Auto-rearm for next segment (the ring
                                // wraps from the last to segment 0)
                                cur_segment <= (cur_segment == NUM_SEGMENTS - 1)
                                    ? {SEG_IDX_W{1'b0}} : cur_segment + 1'b1;
                                seg_count   <= seg_count + 1'b1;
                                triggered   <= 1'b0;
                                post_left   <= {LEN_W{1'b0}};
                                post_left_zero <= 1'b1;
                                post_left_one  <= 1'b0;
                                pre_count   <= {LEN_W{1'b0}};
                                seq_state   <= {SEQ_STATE_W{1'b0}};
                                seq_counter <= 16'h0;
                                trig_holdoff_active <= (trig_holdoff != 16'h0);
                                trig_holdoff_count  <= (trig_holdoff != 16'h0)
                                    ? (trig_holdoff - 16'h1) : 16'h0;
                                trig_delay_pending <= 1'b0;
                                trig_delay_count   <= 16'h0;
                                // Set wr_ptr to next segment base
                                wr_ptr      <= (cur_segment == NUM_SEGMENTS - 1)
                                    ? {PTR_W{1'b0}} : (cur_segment + 1) * SEG_DEPTH[PTR_W-1:0];
                                segment_wrapped <= 1'b0;
                            end
                        end else begin
                            done      <= 1'b1;
                            armed     <= 1'b0;
                            start_ptr <= capture_start_ptr;
                        end
                    end else begin
                        if (store_enable) begin
                            post_left      <= post_left - 1'b1;
                            post_left_zero <= 1'b0;
                            post_left_one  <= (post_left == LEN_TWO);
                        end
                        if (HAS_RLE) begin
                            post_clk_left <= post_clk_left - 1'b1;
                            post_clk_last <= ({1'b0, post_clk_left} == POST_CLK_TWO);
                        end
                    end
                end
            end
        end
    end

    wire [31:0] datawin_rdata = datawin_oob_q ? 32'h0 :
        datawin_is_ts_q ? aux_chunk_word(jtag_rle_ctrl[1] ? aux_rle_b : aux_ts_b,
                                       datawin_chunk_q) :
                          sample_chunk_word(mem_dout_b, datawin_chunk_q);

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            jtag_rdata       <= 32'h0;
            datawin_reply_q  <= 1'b0;
            datawin_oob_q    <= 1'b0;
            datawin_is_ts_q  <= 1'b0;
            datawin_chunk_q  <= 32'h0;
        end else begin
            datawin_reply_q <= dw_req;
            datawin_oob_q   <= datawin_oob | burst_rd_active;
            datawin_is_ts_q <= dw_is_ts;
            datawin_chunk_q <= datawin_chunk;

            if (jtag_rd_en && !jtag_rd_data_window)
                jtag_rdata <= jtag_rdata_mux;
            if (!SPLIT_DATA_PORT && datawin_reply_q)
                jtag_rdata <= datawin_rdata;
        end
    end

    // There is one capture RAM read path. Only its address source and response
    // register change in split mode, so control reads can proceed concurrently.
    generate
        if (SPLIT_DATA_PORT) begin : g_datawin_response
            reg [31:0] data_rdata_q;
            // The front end may already be offering this beat while the
            // capture seam resets. Hold it until the next completed read.
            always @(posedge jtag_clk) begin
                if (!jtag_rst && datawin_reply_q)
                    data_rdata_q <= datawin_rdata;
            end
            assign data_rdata = data_rdata_q;
        end else begin : g_no_datawin_response
            assign data_rdata = 32'h0;
        end
    endgenerate

    // ---- Readback-only upper bits of the value / mask registers -----------
    // Below 32 sample bits, a comparator value or mask register only uses
    // its low SAMPLE_W bits; the rest are kept only so a read returns what
    // was written.  They live in one small inferred memory (distributed RAM
    // where the family has it) instead of flops, with a written-since-reset
    // bit per entry so a read before any write returns the reset value.
    // READBACK_RAM=0 keeps them in the register flops, for families without
    // async-read LUT RAM, where the memory would turn back into flops plus a
    // read mux and cost more than it saves.  Without the sequencer there are
    // only two to four registers, too few for the memory to pay off, so they
    // stay in flops there too.
    // Entries: 0 TRIG_VALUE, 1 TRIG_MASK, 2 SQ_VALUE, 3 SQ_MASK, then per
    // sequencer stage s: 4+4s VALUE_A, +1 MASK_A, +2 VALUE_B, +3 MASK_B.
    localparam HAS_CFG_HI = (SAMPLE_W < 32) && (READBACK_RAM != 0) && HAS_SEQUENCER;
    localparam CFG_HI_W   = HAS_CFG_HI ? (32 - SAMPLE_W) : 1;
    localparam CFG_HI_N   = 4 + 4 * TRIG_STAGES;
    localparam CFG_HI_IW  = $clog2(CFG_HI_N);
    reg                 cfg_hi_hit;
    reg [CFG_HI_IW-1:0] cfg_hi_idx;
    integer             cfg_hi_s;
    always @(*) begin
        cfg_hi_hit = 1'b0;
        cfg_hi_idx = {CFG_HI_IW{1'b0}};
        if (jtag_addr == ADDR_TRIG_VALUE) begin
            cfg_hi_hit = 1'b1; cfg_hi_idx = 0;
        end
        if (jtag_addr == ADDR_TRIG_MASK) begin
            cfg_hi_hit = 1'b1; cfg_hi_idx = 1;
        end
        if (HAS_STOR_QUAL && jtag_addr == ADDR_SQ_VALUE) begin
            cfg_hi_hit = 1'b1; cfg_hi_idx = 2;
        end
        if (HAS_STOR_QUAL && jtag_addr == ADDR_SQ_MASK) begin
            cfg_hi_hit = 1'b1; cfg_hi_idx = 3;
        end
        if (HAS_SEQUENCER) begin
            for (cfg_hi_s = 0; cfg_hi_s < TRIG_STAGES; cfg_hi_s = cfg_hi_s + 1) begin
                if (jtag_addr == ADDR_SEQ_BASE + cfg_hi_s * SEQ_STRIDE + 4) begin
                    cfg_hi_hit = 1'b1; cfg_hi_idx = 4 + 4 * cfg_hi_s;
                end
                if (jtag_addr == ADDR_SEQ_BASE + cfg_hi_s * SEQ_STRIDE + 8) begin
                    cfg_hi_hit = 1'b1; cfg_hi_idx = 5 + 4 * cfg_hi_s;
                end
                if (HAS_DUAL_COMPARE &&
                    jtag_addr == ADDR_SEQ_BASE + cfg_hi_s * SEQ_STRIDE + 12) begin
                    cfg_hi_hit = 1'b1; cfg_hi_idx = 6 + 4 * cfg_hi_s;
                end
                if (HAS_DUAL_COMPARE &&
                    jtag_addr == ADDR_SEQ_BASE + cfg_hi_s * SEQ_STRIDE + 16) begin
                    cfg_hi_hit = 1'b1; cfg_hi_idx = 7 + 4 * cfg_hi_s;
                end
            end
        end
    end
    wire [31:0] cfg_hi_word;  // upper bits of the addressed entry, low bits 0
    generate
        if (HAS_CFG_HI) begin : g_cfg_hi
            reg [CFG_HI_W-1:0] cfg_hi_mem [0:CFG_HI_N-1];
            reg [CFG_HI_N-1:0] cfg_hi_set;
            initial cfg_hi_set = {CFG_HI_N{1'b0}};
            always @(posedge jtag_clk)
                if (jtag_wr_en && cfg_hi_hit)
                    cfg_hi_mem[cfg_hi_idx] <= jtag_wdata[31:SAMPLE_W];
            always @(posedge jtag_clk or posedge jtag_rst) begin
                if (jtag_rst)
                    cfg_hi_set <= {CFG_HI_N{1'b0}};
                else if (jtag_wr_en && cfg_hi_hit)
                    cfg_hi_set[cfg_hi_idx] <= 1'b1;
            end
            // Reset values: masks all ones, except SQ_MASK (0); values 0.
            wire cfg_hi_rst_ones = cfg_hi_idx[0] && (cfg_hi_idx != 3);
            wire [CFG_HI_W-1:0] cfg_hi_rd =
                cfg_hi_set[cfg_hi_idx] ? cfg_hi_mem[cfg_hi_idx]
                                       : {CFG_HI_W{cfg_hi_rst_ones}};
            assign cfg_hi_word = cfg_hi_hit ? {cfg_hi_rd, {SAMPLE_W{1'b0}}} : 32'h0;
        end else begin : g_no_cfg_hi
            assign cfg_hi_word = 32'h0;
        end
    endgenerate
    // The flops keep only the low bits once the upper ones read from memory.
    localparam [31:0] CFG_LO_MASK = HAS_CFG_HI ? ((32'h1 << SAMPLE_W) - 32'h1)
                                               : 32'hFFFF_FFFF;

    // ---- Register read mux -------------------------------------------------
    // Sequencer stage readback: constant address decode, one-hot OR of the
    // selected word (0 for an address that hits no stage register).  The
    // generate keeps the always block out of builds without a sequencer,
    // where it would read no signal and some simulators never run it.
    wire [31:0] seq_rd_word;
    generate
        if (HAS_SEQUENCER) begin : g_seq_rd
            integer seq_rd_i;
            reg [31:0] seq_rd_r;
            always @(*) begin
                seq_rd_r = 32'h0;
                for (seq_rd_i = 0; seq_rd_i < TRIG_STAGES; seq_rd_i = seq_rd_i + 1) begin
                    if (jtag_addr == ADDR_SEQ_BASE + seq_rd_i * SEQ_STRIDE)
                        seq_rd_r = seq_rd_r | (jtag_seq_cfg[seq_rd_i] ^
                                               ((seq_rd_i == 0) ? SEQ0_CFG_FLIP : 32'h0));
                    if (jtag_addr == ADDR_SEQ_BASE + seq_rd_i * SEQ_STRIDE + 4)
                        seq_rd_r = seq_rd_r | (jtag_seq_value_a[seq_rd_i] & CFG_LO_MASK);
                    if (jtag_addr == ADDR_SEQ_BASE + seq_rd_i * SEQ_STRIDE + 8)
                        seq_rd_r = seq_rd_r | (jtag_seq_mask_a[seq_rd_i] & CFG_LO_MASK);
                    if (jtag_addr == ADDR_SEQ_BASE + seq_rd_i * SEQ_STRIDE + 12)
                        seq_rd_r = seq_rd_r
                                   | (HAS_DUAL_COMPARE
                                      ? (jtag_seq_value_b[seq_rd_i] & CFG_LO_MASK) : 32'h0);
                    if (jtag_addr == ADDR_SEQ_BASE + seq_rd_i * SEQ_STRIDE + 16)
                        seq_rd_r = seq_rd_r
                                   | (HAS_DUAL_COMPARE
                                      ? (jtag_seq_mask_b[seq_rd_i] & CFG_LO_MASK)
                                      : 32'hFFFF_FFFF);
                end
            end
            assign seq_rd_word = seq_rd_r | cfg_hi_word;
        end else begin : g_no_seq_rd
            assign seq_rd_word = 32'h0;
        end
    endgenerate

    function [31:0] sample_chunk_word;
        input [SAMPLE_W-1:0] sample;
        input integer chunk;
        integer bit_i;
        integer bit_base;
        begin
            sample_chunk_word = 32'h0;
            bit_base = chunk * 32;
            for (bit_i = 0; bit_i < 32; bit_i = bit_i + 1) begin
                if (bit_base + bit_i < SAMPLE_W)
                    sample_chunk_word[bit_i] = sample[bit_base + bit_i];
            end
        end
    endfunction

    function [31:0] aux_chunk_word;
        input [AUX_DATA_W-1:0] sample;
        input integer chunk;
        integer bit_i;
        integer bit_base;
        begin
            aux_chunk_word = 32'h0;
            bit_base = chunk * 32;
            for (bit_i = 0; bit_i < 32; bit_i = bit_i + 1) begin
                if (bit_base + bit_i < AUX_DATA_W)
                    aux_chunk_word[bit_i] = sample[bit_base + bit_i];
            end
        end
    endfunction

    always @(*) begin
        // defaults
        jtag_rdata_mux = 0;

        case (jtag_addr)
            // VERSION layout (defined in rtl/fcapz_version.vh, generated
            // from the repo-root VERSION file by tools/sync_version.py):
            //   [31:24] = `FCAPZ_VERSION_MAJOR (8-bit)
            //   [23:16] = `FCAPZ_VERSION_MINOR (8-bit)
            //   [15:0]  = `FCAPZ_ELA_CORE_ID  = ASCII "LA" = 0x4C41
            // Hosts must verify VERSION[15:0] equals the LA magic before
            // trusting any other ELA register on this chain.
            ADDR_VERSION:     jtag_rdata_mux = `FCAPZ_ELA_VERSION_REG;
            ADDR_CTRL:        jtag_rdata_mux = jtag_ctrl;
            ADDR_STATUS:      jtag_rdata_mux = {27'h0, ctrl_cmd_busy, overflow_sync2, rb_done_jtag,
                                                triggered_sync2, armed_sync2};
            ADDR_SAMPLE_W:    jtag_rdata_mux = SAMPLE_W;
            ADDR_DEPTH:       jtag_rdata_mux = DEPTH;
            ADDR_PRETRIG:     jtag_rdata_mux = jtag_pretrig_len;
            ADDR_POSTTRIG:    jtag_rdata_mux = jtag_posttrig_len;
            ADDR_CAPTURE_LEN: jtag_rdata_mux = rb_window_len_jtag;
            ADDR_TRIG_MODE:   jtag_rdata_mux = jtag_trig_mode;
            ADDR_TRIG_VALUE:  jtag_rdata_mux = (jtag_trig_value & CFG_LO_MASK) | cfg_hi_word;
            ADDR_TRIG_MASK:   jtag_rdata_mux = (jtag_trig_mask & CFG_LO_MASK) | cfg_hi_word;
            ADDR_SQ_MODE:     jtag_rdata_mux = HAS_STOR_QUAL ? jtag_sq_mode : 32'h0;
            ADDR_SQ_VALUE:    jtag_rdata_mux = HAS_STOR_QUAL
                                  ? ((jtag_sq_value & CFG_LO_MASK) | cfg_hi_word) : 32'h0;
            ADDR_SQ_MASK:     jtag_rdata_mux = HAS_STOR_QUAL
                                  ? ((jtag_sq_mask & CFG_LO_MASK) | cfg_hi_word) : 32'h0;
            ADDR_FEATURES:    jtag_rdata_mux = FEATURES;
            ADDR_CHAN_SEL:    jtag_rdata_mux = HAS_CHANNEL_MUX ? {24'h0, jtag_chan_sel} : 32'h0;
            ADDR_NUM_CHAN:    jtag_rdata_mux = NUM_CHANNELS;
            ADDR_DECIM:       jtag_rdata_mux = HAS_DECIM ? {8'h0, jtag_decim} : 32'h0;
            ADDR_TRIG_EXT:    jtag_rdata_mux = HAS_EXT_TRIG ? {30'h0, jtag_trig_ext} : 32'h0;
            ADDR_NUM_SEGMENTS: jtag_rdata_mux = NUM_SEGMENTS;
            ADDR_SEG_STATUS:  jtag_rdata_mux = HAS_SEGMENTS
                                               ? {all_seg_done, {(31-SEG_IDX_W){1'b0}}, seg_count}
                                               : 32'h8000_0000;
            ADDR_SEG_SEL:     jtag_rdata_mux = HAS_SEGMENTS
                                               ? {{(32-SEG_IDX_W){1'b0}}, jtag_seg_sel}
                                               : 32'h0;
            // seg_start_ptr is stable after all_seg_done (same CDC pattern
            // as all_seg_done/seg_count on ADDR_SEG_STATUS above)
            ADDR_SEG_START:   jtag_rdata_mux = HAS_SEGMENTS
                                ? {{(32-PTR_W){1'b0}}, jtag_seg_start_ptr}
                                : {{(32-PTR_W){1'b0}}, rb_start_ptr_jtag};
            ADDR_PROBE_SEL:   jtag_rdata_mux = HAS_PROBE_MUX ? {24'h0, jtag_probe_sel} : 32'h0;
            ADDR_PROBE_MUX_W: jtag_rdata_mux = PROBE_MUX_W;
            ADDR_STARTUP_ARM: jtag_rdata_mux = {31'h0, jtag_startup_arm};
            ADDR_TRIG_HOLDOFF: jtag_rdata_mux = {16'h0, jtag_trig_holdoff};
            ADDR_TRIG_DELAY:  jtag_rdata_mux = {16'h0, jtag_trig_delay};
            ADDR_TIMESTAMP_W: jtag_rdata_mux = TIMESTAMP_W;
            ADDR_COMPARE_CAPS: jtag_rdata_mux = COMPARE_CAPS;
            ADDR_WIDE_SEL:    jtag_rdata_mux = HAS_WIDE_TRIG ? {24'h0, jtag_wide_sel} : 32'h0;
            ADDR_BUILD_ID:    jtag_rdata_mux = BUILD_ID;
            ADDR_DATA_OFFSET: jtag_rdata_mux = jtag_data_offset;
            ADDR_CAPTURE_GEN: jtag_rdata_mux = {16'h0, capture_gen};
            ADDR_RLE_CTRL:    jtag_rdata_mux = HAS_RLE ? {30'h0, jtag_rle_ctrl} : 32'h0;
            ADDR_RLE_W:       jtag_rdata_mux = RLE_W;
            ADDR_RLE_POST_CLKS: jtag_rdata_mux = HAS_RLE ? jtag_rle_post_clks : {POST_CLK_W{1'b0}};
            ADDR_STREAM_CTRL:   jtag_rdata_mux = HAS_SEGMENTS ? {26'h0, jtag_stream_ctrl} : 32'h0;
            ADDR_STREAM_RELEASE: jtag_rdata_mux = HAS_SEGMENTS ? jtag_rel_payload : 32'h0;
            // 0: {session, completed}, 1: released, 2: lost (saturating).
            ADDR_STREAM_DATA:   jtag_rdata_mux = !HAS_SEGMENTS ? 32'h0
                : (jtag_stream_ctrl[5:4] == 2'd0) ? {rb_stream_session_jtag, rb_stream_w_jtag}
                : (jtag_stream_ctrl[5:4] == 2'd1) ? {8'h0, rb_stream_r_jtag}
                : (jtag_stream_ctrl[5:4] == 2'd2) ? rb_stream_lost_jtag
                : 32'h0;
            // [0] release in flight, [1] ring on, [2] raw blocks, [3] waiting
            // for a free segment, [4] a release was refused, [5] the selected
            // segment starts after a wait, [6] the state shown is from after
            // the latest ARM / reset, [15:8] session.
            ADDR_STREAM_STATUS: jtag_rdata_mux = !HAS_SEGMENTS ? 32'h0
                : {16'h0, rb_stream_session_jtag, 1'b0, rb_stream_cur_jtag,
                   rb_stream_gap_jtag[jtag_seg_sel_clamped],
                   rb_stream_flags_jtag[3], rb_stream_flags_jtag[2],
                   rb_stream_flags_jtag[1], rb_stream_flags_jtag[0],
                   (jtag_rel_req != jtag_rel_ack_sync2)};

            default: jtag_rdata_mux = seq_rd_word;
        endcase
    end

    // ---- Power-up values ---------------------------------------------------
    // The reset values, and 0 for the registers without a reset, so a build
    // that is never reset (STARTUP_ARM=1, armed from configuration) starts as
    // after one.  They must stay equal: an ECP5, Gowin, Nexus or Cyclone V
    // flop cannot power up to one value and reset asynchronously to the
    // other, and yosys stops there (sim/run_yosys_synth.py checks it).
    // Sequencer stage 0's FINAL bit is stored inverted (SEQ0_CFG_FLIP).  The
    // comparator arrays written over JTAG have no power-up value: Libero maps
    // them to RAM and rejects one (MF682).  A flow that drops initial values
    // (Libero) needs a reset.
    integer init_i;
    initial begin
        trig_in_sync1 = 1'b0;
        trig_in_sync2 = 1'b0;
        trigger_out_r = 1'b0;
        // As after sample_rst: the probe pipe holds no sample yet.
        sel_flush_active = (PROBE_PIPE >= 1);
        sel_flush_count  = (PROBE_PIPE >= 1) ? SEL_FLUSH_LEN - 1 : 0;
        sample_rst_guard = 3'b111;
        simple_hit_a_q = 1'b0;
        simple_hit_b_q = 1'b0;
        seq_hit_a_q    = {TRIG_STAGES{1'b0}};
        seq_hit_b_q    = {TRIG_STAGES{1'b0}};
        sq_hit_q       = 1'b0;
        arm_toggle_jtag   = 1'b0;
        reset_toggle_jtag = 1'b0;
        jtag_ctrl          = 32'h0;
        jtag_pretrig_len   = 32'h0;
        jtag_posttrig_len  = 32'h0;
        jtag_trig_value    = 32'h0;
        jtag_sq_mode       = 32'h0;
        jtag_sq_value      = 32'h0;
        jtag_sq_mask       = 32'h0;
        jtag_chan_sel      = 8'h0;
        jtag_decim         = 24'h0;
        jtag_seg_sel       = {SEG_IDX_W{1'b0}};
        jtag_probe_sel     = 8'h0;
        jtag_rle_ctrl      = 2'b00;
        jtag_rle_post_clks = {POST_CLK_W{1'b0}};
        burst_rle          = 1'b0;
        jtag_trig_holdoff  = 16'h0;
        jtag_trig_delay    = 16'h0;
        burst_start        = 1'b0;
        burst_timestamp    = 1'b0;
        burst_start_ptr    = {PTR_W{1'b0}};
        jtag_trig_mode     = 32'h1;
        jtag_trig_mask     = 32'hFFFF_FFFF;
        for (init_i = 0; init_i < TRIG_STAGES; init_i = init_i + 1)
            jtag_seq_cfg[init_i] = 32'h0;
        jtag_wide_sel = 8'h0;
        jtag_data_offset = 32'h0;
        jtag_data_offset_clamped = {DATA_OFFSET_W{1'b0}};
        for (init_i = 0; init_i < WORDS_PER_SAMPLE; init_i = init_i + 1) begin
            wide_va[init_i] = 32'h0;
            wide_ma[init_i] = (init_i == 0) ? 32'hFFFF_FFFF : 32'h0;
        end
        rb_meta_toggle_sample  = 1'b0;
        rb_meta_ack_sync1      = 1'b0;
        rb_meta_ack_sync2      = 1'b0;
        rb_meta_pending_sample = 1'b1;
        rb_meta_used           = 1'b0;
        rb_done_d = 1'b0;
        rb_seg_count_d = {SEG_IDX_W{1'b0}};
        rb_done_sample = 1'b0;
        rb_gen_sample = 2'b00;
        rb_valid_sample = 1'b0;
        rb_capture_len_sample = {LEN_W{1'b0}};
        rb_start_ptr_sample = {PTR_W{1'b0}};
        stream_flags_d   = 4'd0;
        cmd_dropped_q    = 1'b0;
        rb_stream_w_sample       = 24'd0;
        rb_stream_r_sample       = 24'd0;
        rb_stream_session_sample = 8'd0;
        rb_stream_lost_sample    = 32'd0;
        rb_stream_flags_sample   = 4'd0;
        rb_stream_gap_sample     = {NUM_SEGMENTS{1'b0}};
        for (init_i = 0; init_i < NUM_SEGMENTS; init_i = init_i + 1) begin
            rb_seg_start_ptr_sample[init_i] = {PTR_W{1'b0}};
            rb_seg_len_sample[init_i]       = {LEN_W{1'b0}};
        end
        rb_meta_toggle_sync1 = 1'b0;
        rb_meta_toggle_sync2 = 1'b0;
        rb_meta_ack_toggle_jtag = 1'b0;
        rb_capture_len_jtag = {LEN_W{1'b0}};
        rb_start_ptr_jtag = {PTR_W{1'b0}};
        rb_done_jtag = 1'b0;
        rb_stream_w_jtag       = 24'd0;
        rb_stream_r_jtag       = 24'd0;
        rb_stream_session_jtag = 8'd0;
        rb_stream_lost_jtag    = 32'd0;
        rb_stream_flags_jtag   = 4'd0;
        rb_stream_gap_jtag     = {NUM_SEGMENTS{1'b0}};
        rb_stream_cur_jtag     = 1'b0;
        for (init_i = 0; init_i < NUM_SEGMENTS; init_i = init_i + 1) begin
            rb_seg_start_ptr_jtag[init_i] = {PTR_W{1'b0}};
            rb_seg_len_jtag[init_i]       = {LEN_W{1'b0}};
        end
        arm_toggle_sync1   = 1'b0; arm_toggle_sync2   = 1'b0;
        arm_toggle_sync3   = 1'b0; arm_toggle_sync4   = 1'b0;
        reset_toggle_sync1 = 1'b0; reset_toggle_sync2 = 1'b0;
        reset_toggle_sync3 = 1'b0; reset_toggle_sync4 = 1'b0;
        reset_toggle_sync5 = 1'b0;
        armed_sync1     = 1'b0; armed_sync2     = 1'b0;
        triggered_sync1 = 1'b0; triggered_sync2 = 1'b0;
        overflow_sync1  = 1'b0; overflow_sync2  = 1'b0;
        arm_ack_sync1   = 1'b0; arm_ack_sync2   = 1'b0;
        reset_ack_sync1 = 1'b0; reset_ack_sync2 = 1'b0;
        hold_valid        = 1'b0;
        stage_valid       = 1'b0;
        pretrig_len_hold  = 0;
        posttrig_len_hold = 0;
        trig_mode_hold    = 0;
        trig_value_hold   = 0;
        trig_mask_hold    = 0;
        chan_sel_hold     = 0;
        probe_sel_hold   = 0;
        decim_hold       = 0;
        trig_ext_hold    = DEFAULT_TRIG_EXT_MODE;
        startup_arm_hold = (STARTUP_ARM != 0);
        trig_holdoff_hold = 0;
        trig_delay_hold  = 0;
        rle_en_hold      = 0;
        rle_post_clks_hold = 0;
        sq_mode_hold     = 0;
        sq_value_hold    = 0;
        sq_mask_hold     = 0;
        for (init_i = 0; init_i < TRIG_STAGES; init_i = init_i + 1) begin
            seq_cfg_hold[init_i]     = 32'h0;
            seq_value_a_hold[init_i] = {SAMPLE_W{1'b0}};
            seq_mask_a_hold[init_i]  = {SAMPLE_W{1'b0}};
            seq_value_b_hold[init_i] = {SAMPLE_W{1'b0}};
            seq_mask_b_hold[init_i]  = {SAMPLE_W{1'b0}};
        end
        pretrig_len_stage  = 0;
        posttrig_len_stage = 0;
        trig_mode_stage    = 0;
        chan_sel_stage     = 0;
        probe_sel_stage   = 0;
        decim_stage       = 0;
        trig_ext_stage = DEFAULT_TRIG_EXT_MODE;
        startup_arm_stage = (STARTUP_ARM != 0);
        trig_holdoff_stage = 0;
        trig_delay_stage  = 0;
        rle_en_stage      = 0;
        rle_post_clks_stage = 0;
        sq_mode_stage     = 0;
        jtag_rel_req       = 1'b0;
        jtag_rel_ack_sync1 = 1'b0;
        jtag_rel_ack_sync2 = 1'b0;
        jtag_stream_ctrl   = 6'h0;
        stream_cfg_hold    = 2'b00;
        jtag_rel_payload   = 32'h0;
        jtag_rel_valid     = 1'b0;
        rel_req_sync1  = 1'b0;
        rel_req_sync2  = 1'b0;
        rel_req_sync3  = 1'b0;
        stream_cfg_stage = 2'b00;
        stream_r         = 24'd0;
        stream_w_d1      = 24'd0;
        stream_w_pub     = 24'd0;
        stream_session   = 8'd0;
        stream_lost      = 32'd0;
        stream_rel_err   = 1'b0;
        stream_ev_q      = 1'b0;
        pretrig_len      = 0;
        posttrig_len     = 0;
        trig_cmp_mode_a  = 4'd0;  // EQ
        trig_cmp_mode_b  = 4'd0;
        trig_combine     = 2'd0;  // A only
        trig_value       = {SAMPLE_W{1'b0}};
        trig_mask        = TRIG_MASK_ONES;
        trig_value_b     = {SAMPLE_W{1'b0}};
        trig_mask_b      = NARROW_MASK_ONES;
        sq_enable        = 1'b0;
        sq_cmp_mode      = 4'd0;
        sq_value         = {SAMPLE_W{1'b0}};
        sq_mask          = {SAMPLE_W{1'b0}};
        rle_active       = 1'b0;
        rle_post_clks    = {POST_CLK_W{1'b0}};
        post_clk_en      = 1'b0;
        post_clk_one     = 1'b0;
        chan_sel         = 8'h0;
        probe_sel        = 8'h0;
        decim_ratio      = 24'h0;
        ext_trig_mode    = DEFAULT_TRIG_EXT_MODE;
        trig_delay       = 16'h0;
        for (init_i = 0; init_i < TRIG_STAGES; init_i = init_i + 1) begin
            seq_mode_a[init_i]       = 4'd0;
            seq_mode_b[init_i]       = 4'd0;
            seq_combine[init_i]      = 2'd0;
            seq_value_a[init_i]      = {SAMPLE_W{1'b0}};
            seq_mask_a[init_i]       = NARROW_MASK_ONES;
            seq_value_b[init_i]      = {SAMPLE_W{1'b0}};
            seq_mask_b[init_i]       = NARROW_MASK_ONES;
            seq_count_target[init_i] = 16'h0;
            seq_next_state[init_i]   = {SEQ_STATE_W{1'b0}};
            seq_is_final[init_i]     = 1'b0;
        end
    probe_prev = {SAMPLE_W{1'b0}};
        decim_count = 24'h0;
        mem_we_a_q     = 1'b0;
        mem_wr_addr_q  = {PTR_W{1'b0}};
        mem_wr_data_q  = {SAMPLE_W{1'b0}};
        mem_wr_ts_q    = {TS_DATA_W{1'b0}};
        rle_open       = 1'b0;
        rle_value      = {SAMPLE_W{1'b0}};
        rle_count      = {RLE_DATA_W{1'b0}};
        rle_addr       = {PTR_W{1'b0}};
        rle_we_q       = 1'b0;
        rle_wr_addr_q  = {PTR_W{1'b0}};
        rle_wr_count_q = {RLE_DATA_W{1'b0}};
        overflow    = 1'b0;
        wr_ptr      = {PTR_W{1'b0}};
        trig_ptr    = {PTR_W{1'b0}};
        start_ptr   = {PTR_W{1'b0}};
        post_left   = {LEN_W{1'b0}};
        post_left_zero = 1'b1;
        post_left_one  = 1'b0;
        pre_count   = {LEN_W{1'b0}};
        capture_len = {LEN_W{1'b0}};
        seq_state   = {SEQ_STATE_W{1'b0}};
        seq_counter = 16'h0;
        trig_holdoff       = 16'h0;
        trig_holdoff_active = 1'b0;
        trig_holdoff_count  = 16'h0;
        trig_delay_pending = 1'b0;
        trig_delay_count   = 16'h0;
        cur_segment = {SEG_IDX_W{1'b0}};
        seg_count   = {SEG_IDX_W{1'b0}};
        all_seg_done = 1'b0;
        segment_wrapped = 1'b0;
        stream_on       = 1'b0;
        stream_raw      = 1'b0;
        stream_w        = 24'd0;
        stream_bank_gap = 1'b0;
        stream_seg_gap  = {NUM_SEGMENTS{1'b0}};
        post_clk_left = {POST_CLK_W{1'b0}};
        post_clk_last = 1'b0;
        for (init_i = 0; init_i < NUM_SEGMENTS; init_i = init_i + 1) begin
            seg_start_ptr[init_i] = {PTR_W{1'b0}};
            seg_len[init_i]       = {LEN_W{1'b0}};
        end
        jtag_rdata       = 32'h0;
        datawin_reply_q  = 1'b0;
        datawin_oob_q    = 1'b0;
        datawin_is_ts_q  = 1'b0;
        datawin_chunk_q  = 32'h0;
    end

endmodule
