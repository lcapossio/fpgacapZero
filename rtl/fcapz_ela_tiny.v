// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

`timescale 1ns/1ps

`include "fcapz_version.vh"

// Tiny ELA core: the smallest capture core the fcapz host drives.
//
// fcapz_ela_tiny has the same ports and the same register map as fcapz_ela,
// and behaves like fcapz_ela built with every option off:
//   TRIG_STAGES=1, STOR_QUAL=0, NUM_CHANNELS=1, INPUT_PIPE=0, DECIM_EN=0,
//   EXT_TRIG_EN=0, TIMESTAMP_W=0, NUM_SEGMENTS=1, PROBE_MUX_W=0,
//   REL_COMPARE=0, DUAL_COMPARE=0, RLE_W=0, USER1_DATA_EN=1
// and no trigger delay or holdoff (the registers read 0, and
// Analyzer.configure refuses a nonzero setting).  It keeps:
//   - one comparator: TRIG_MODE 1 value match, 2 any change under the mask,
//     3 either (0 behaves as 1, as in fcapz_ela)
//   - pre/post-trigger windows with rolling pre-arm history
//   - STARTUP_ARM, both the build-time parameter and the runtime register
//   - the full ARM / RESET protocol: settings snapshot on the CTRL write,
//     STATUS[4] while a command is in flight, DONE tagged with the command
//     generation, and a handshaked snapshot of the finished capture
//   - DATA register-window readout, and the burst-read ports, so it can sit
//     behind either jtag_burst_read or the register window alone
//
// What it does not keep, and how a host sees that:
//   - FEATURES reports one trigger stage and nothing else.
//   - COMPARE_CAPS is what fcapz_ela reports for the same build (no
//     comparator B, no wide trigger, no segment ring) less DATA_OFFSET and
//     CAPTURE_GEN.  The host then skips the CAPTURE_GEN checks and pages no
//     window.
//   - Registers of features that are not built ignore writes and read 0.
//   - burst_timestamp is 0.  (fcapz_ela echoes BURST_PTR[31] on it even
//     without timestamps; jtag_burst_read ignores it in such a build.)
//   - Configuration registers read back only the bits the core uses: the
//     low SAMPLE_W bits of TRIG_VALUE / TRIG_MASK, the low LEN_W bits of
//     PRETRIG / POSTTRIG and TRIG_MODE[1:0].  CTRL reads 0.  (fcapz_ela keeps
//     all 32 written bits; no host reads them back.)
//
// Limits: SAMPLE_W 1..32 (one window word per sample) and DEPTH a power of
// two from 4 to 8192, so the whole DATA window fits the 16-bit register
// address space without DATA_OFFSET paging.

module fcapz_ela_tiny #(
    parameter SAMPLE_W    = 8,
    parameter DEPTH       = 1024,
    parameter STARTUP_ARM = 0   // 1 = arm automatically after reset/programming
) (
    input  wire                     sample_clk,
    input  wire                     sample_rst,
    input  wire [SAMPLE_W-1:0]      probe_in,

    // Kept for port compatibility with fcapz_ela: no external trigger.
    input  wire                     trigger_in,
    output wire                     trigger_out,
    output wire                     armed_out,

    input  wire                     jtag_clk,
    input  wire                     jtag_rst,
    input  wire                     jtag_wr_en,
    input  wire                     jtag_rd_en,
    input  wire [15:0]              jtag_addr,
    input  wire [31:0]              jtag_wdata,
    output reg  [31:0]              jtag_rdata,

    // Burst read port (jtag_clk domain), as on fcapz_ela.
    input  wire                     burst_rd_active,
    input  wire [$clog2(DEPTH)-1:0] burst_rd_addr,
    output wire [SAMPLE_W-1:0]      burst_rd_data,
    output wire [0:0]               burst_rd_ts_data,
    output reg                      burst_start,
    output wire                     burst_timestamp,
    output reg  [$clog2(DEPTH)-1:0] burst_start_ptr
);

    localparam PTR_W = $clog2(DEPTH);
    localparam LEN_W = $clog2(DEPTH + 1);
    localparam [LEN_W-1:0] LEN_ONE = 1;
    localparam [LEN_W-1:0] LEN_TWO = 2;
    localparam [LEN_W:0]   DEPTH_L = DEPTH;
    localparam [LEN_W-1:0] DEPTH_LEN = DEPTH;

    // ---- Parameter checks ----------------------------------------------------
    initial begin
        if (SAMPLE_W < 1 || SAMPLE_W > 32)
            $error("fcapz_ela_tiny: SAMPLE_W must be 1..32 (got %0d)", SAMPLE_W);
        if (DEPTH < 4 || DEPTH > 8192 || (DEPTH & (DEPTH - 1)) != 0)
            $error("fcapz_ela_tiny: DEPTH must be a power of two, 4..8192 (got %0d)",
                   DEPTH);
    end
    generate
        if (SAMPLE_W < 1 || SAMPLE_W > 32)
            SAMPLE_W_must_be_1_to_32 _sample_w_check_FAILED();
        if (DEPTH < 4 || DEPTH > 8192 || (DEPTH & (DEPTH - 1)) != 0)
            DEPTH_must_be_power_of_two_4_to_8192 _depth_check_FAILED();
    endgenerate

    // ---- Register map (shared with fcapz_ela) ------------------------------
    localparam ADDR_VERSION      = 16'h0000;
    localparam ADDR_CTRL         = 16'h0004;
    localparam ADDR_STATUS       = 16'h0008;
    localparam ADDR_SAMPLE_W     = 16'h000C;
    localparam ADDR_DEPTH        = 16'h0010;
    localparam ADDR_PRETRIG      = 16'h0014;
    localparam ADDR_POSTTRIG     = 16'h0018;
    localparam ADDR_CAPTURE_LEN  = 16'h001C;
    localparam ADDR_TRIG_MODE    = 16'h0020;
    localparam ADDR_TRIG_VALUE   = 16'h0024;
    localparam ADDR_TRIG_MASK    = 16'h0028;
    localparam ADDR_BURST_PTR    = 16'h002C;
    localparam ADDR_FEATURES     = 16'h003C;
    localparam ADDR_NUM_CHAN     = 16'h00A4;
    localparam ADDR_NUM_SEGMENTS = 16'h00B8;
    localparam ADDR_SEG_STATUS   = 16'h00BC;
    localparam ADDR_SEG_START    = 16'h00C8;
    localparam ADDR_STARTUP_ARM  = 16'h00D8;
    localparam ADDR_COMPARE_CAPS = 16'h00E0;
    localparam ADDR_DATA_BASE    = 16'h0100;

    // FEATURES: TRIG_STAGES=1, NUM_CHANNELS=1, NUM_SEGMENTS=1, nothing else.
    localparam [31:0] FEATURES = 32'h0001_0101;
    // COMPARE_CAPS, as fcapz_ela with REL_COMPARE=0 and every option off:
    // [8:0] the sequencer compare modes EQ/NEQ/RISING/FALLING/CHANGED (with
    // one trigger stage no sequence is ever built, here or there), [17] the
    // register uses the capability schema (so the missing [16] means no
    // comparator B), [19] window bases decoded at full width, [22] SQ_MODE
    // encoding.  [20] DATA_OFFSET and [21] CAPTURE_GEN are not built.
    localparam [31:0] COMPARE_CAPS = 32'h004A_01C3;

    // ---- JTAG-domain registers ---------------------------------------------
    reg [LEN_W-1:0]    jtag_pretrig_len;
    reg [LEN_W-1:0]    jtag_posttrig_len;
    reg [1:0]          jtag_trig_mode;   // [0] value_match, [1] edge_detect
    reg [SAMPLE_W-1:0] jtag_trig_value;
    reg [SAMPLE_W-1:0] jtag_trig_mask;
    reg                jtag_startup_arm;
    reg                arm_toggle_jtag;
    reg                reset_toggle_jtag;

    // Snapshot taken by every CTRL write that arms or resets.  The sample side
    // reads it only on the arm / reset pulses that write produces, and a host
    // does not write the next ARM or RESET while STATUS[4] is set, so it is
    // stable whenever it is read.
    reg [LEN_W-1:0]    pretrig_len_hold;
    reg [LEN_W-1:0]    posttrig_len_hold;
    reg [1:0]          trig_mode_hold;
    reg [SAMPLE_W-1:0] trig_value_hold;
    reg [SAMPLE_W-1:0] trig_mask_hold;
    reg                startup_arm_hold;
    reg                hold_valid;       // *_hold come from a CTRL write

    wire ctrl_cmd_write = jtag_wr_en && !jtag_rst && (jtag_addr == ADDR_CTRL) &&
                          (jtag_wdata[0] || jtag_wdata[1]);

    // ---- Handshake state ---------------------------------------------------
    // As in fcapz_ela: the toggles and their synchronizers have no reset, so
    // a reset of either domain neither makes nor replays an event in the
    // other, and *_hold resets only while both resets are asserted, so a
    // command crossing through a reset of one domain reads its own settings.
    // hold_rst also clears the valid bits of what is still crossing
    // (hold_valid, rb_valid_sample), which is then ignored on arrival.
    // The AND can glitch on unrelated resets; see fcapz_ela.
    wire hold_rst = jtag_rst & sample_rst;

    // CTRL=3 is RESET then ARM, sent as one RESET whose startup arm the
    // snapshot forces (startup_arm_hold): two toggles would cross in either
    // order.
    always @(posedge jtag_clk) begin
        if (ctrl_cmd_write) begin
            if (jtag_wdata[0] && !jtag_wdata[1]) arm_toggle_jtag <= ~arm_toggle_jtag;
            if (jtag_wdata[1]) reset_toggle_jtag <= ~reset_toggle_jtag;
        end
    end

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            jtag_pretrig_len  <= {LEN_W{1'b0}};
            jtag_posttrig_len <= {LEN_W{1'b0}};
            jtag_trig_mode    <= 2'b01;
            jtag_trig_value   <= {SAMPLE_W{1'b0}};
            jtag_trig_mask    <= {SAMPLE_W{1'b1}};
            jtag_startup_arm  <= (STARTUP_ARM != 0);
        end else if (jtag_wr_en) begin
            case (jtag_addr)
                ADDR_PRETRIG:     jtag_pretrig_len  <= jtag_wdata[LEN_W-1:0];
                ADDR_POSTTRIG:    jtag_posttrig_len <= jtag_wdata[LEN_W-1:0];
                ADDR_TRIG_MODE:   jtag_trig_mode    <= jtag_wdata[1:0];
                ADDR_TRIG_VALUE:  jtag_trig_value   <= jtag_wdata[SAMPLE_W-1:0];
                ADDR_TRIG_MASK:   jtag_trig_mask    <= jtag_wdata[SAMPLE_W-1:0];
                ADDR_STARTUP_ARM: jtag_startup_arm  <= jtag_wdata[0];
                default: ;
            endcase
        end
    end

    // Reset values are those a startup arm after a full reset reads, as in
    // fcapz_ela: the snapshot has not been taken yet.
    always @(posedge jtag_clk or posedge hold_rst) begin
        if (hold_rst) begin
            hold_valid        <= 1'b0;
            pretrig_len_hold  <= {LEN_W{1'b0}};
            posttrig_len_hold <= {LEN_W{1'b0}};
            trig_mode_hold    <= 2'b00;
            trig_value_hold   <= {SAMPLE_W{1'b0}};
            trig_mask_hold    <= {SAMPLE_W{1'b0}};
            startup_arm_hold  <= (STARTUP_ARM != 0);
        end else if (ctrl_cmd_write) begin
            hold_valid        <= 1'b1;
            pretrig_len_hold  <= jtag_pretrig_len;
            posttrig_len_hold <= jtag_posttrig_len;
            trig_mode_hold    <= jtag_trig_mode;
            trig_value_hold   <= jtag_trig_value;
            trig_mask_hold    <= jtag_trig_mask;
            startup_arm_hold  <= jtag_startup_arm || (jtag_wdata[0] && jtag_wdata[1]);
        end
    end

    // ---- CDC: ARM / RESET toggles into sample_clk ---------------------------
    (* ASYNC_REG = "TRUE" *) reg arm_toggle_sync1, arm_toggle_sync2;
    reg arm_toggle_sync3, arm_toggle_sync4;
    (* ASYNC_REG = "TRUE" *) reg reset_toggle_sync1, reset_toggle_sync2;
    reg reset_toggle_sync3, reset_toggle_sync4, reset_toggle_sync5;
    reg startup_arm_pending;

    // A command inside its synchronizer when sample_rst is released is
    // dropped, as in fcapz_ela: the first three sample clocks after it.  So
    // is one that arrives later with its settings gone (cfg_staged clear):
    // it was sent before a reset of both domains.
    reg [2:0] sample_rst_guard;
    reg       cfg_staged;  // the last command brought settings (see below)
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst)
            sample_rst_guard <= 3'b111;
        else
            sample_rst_guard <= {sample_rst_guard[1:0], 1'b0};
    end
    wire cmd_drop = sample_rst_guard[2] | !cfg_staged;

    wire cmd_taken         = (arm_toggle_sync3 ^ arm_toggle_sync4) |
                             (reset_toggle_sync3 ^ reset_toggle_sync4);
    wire arm_pulse         = (arm_toggle_sync3 ^ arm_toggle_sync4) & !cmd_drop;
    wire startup_arm_pulse = startup_arm_pending;
    wire any_arm_pulse     = arm_pulse | startup_arm_pulse;
    wire reset_pulse       = (reset_toggle_sync3 ^ reset_toggle_sync4) & !cmd_drop;
    // An arm or soft reset restarts the capture on this edge and takes
    // priority over every decision of the capture already running.
    wire capture_restart   = any_arm_pulse | reset_pulse;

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
            // A soft reset re-arms on the next clock if STARTUP_ARM is set.
            if (reset_pulse)
                startup_arm_pending <= startup_arm_hold;
            else if (startup_arm_pulse)
                startup_arm_pending <= 1'b0;
        end
    end

    // ---- CDC: ARM / RESET in flight (STATUS[4]) ---------------------------
    // Set from a CTRL write with ARM or RESET until the sample side has taken
    // the command and that has come back to jtag_clk: sync4 for ARM (its
    // latch reads *_hold on that edge) and sync5 for RESET (its startup arm
    // reads *_hold one edge later).  startup_arm_pending is included because
    // a startup arm also reads *_hold.  It stays set while sample_clk is
    // stopped.
    (* ASYNC_REG = "TRUE" *) reg arm_ack_sync1, arm_ack_sync2;
    (* ASYNC_REG = "TRUE" *) reg reset_ack_sync1, reset_ack_sync2;
    (* ASYNC_REG = "TRUE" *) reg startup_pend_sync1, startup_pend_sync2;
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

    // ---- Settings taken by an arm (sample_clk) ------------------------------
    // fcapz_ela copies the lengths and the trigger mode from *_hold into
    // *_stage when a command crosses, and sample_rst clears *_stage.  Under
    // the STATUS[4] rule *_stage equals *_hold wherever it is read, except
    // after a reset of sample_rst alone, when a startup arm reads the reset
    // values instead of the last snapshot.  cfg_staged stands for that case,
    // and is fcapz_ela's stage_valid.
    wire cfg_stage_en = (arm_toggle_sync2 ^ arm_toggle_sync3) |
                        (reset_toggle_sync2 ^ reset_toggle_sync3);
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst)        cfg_staged <= 1'b0;
        else if (cfg_stage_en) cfg_staged <= hold_valid;
    end
    wire [LEN_W-1:0] arm_pretrig_len  = cfg_staged ? pretrig_len_hold  : {LEN_W{1'b0}};
    wire [LEN_W-1:0] arm_posttrig_len = cfg_staged ? posttrig_len_hold : {LEN_W{1'b0}};
    wire [1:0]       arm_trig_mode    = cfg_staged ? trig_mode_hold    : 2'b00;

    // ---- Settings latched on arm (sample_clk) -------------------------------
    reg [LEN_W-1:0]    pretrig_len;
    reg [LEN_W-1:0]    posttrig_len;
    reg [1:0]          trig_mode;
    reg [SAMPLE_W-1:0] trig_value;
    reg [SAMPLE_W-1:0] trig_mask;

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            pretrig_len  <= {LEN_W{1'b0}};
            posttrig_len <= {LEN_W{1'b0}};
            trig_mode    <= 2'b00;
            trig_value   <= {SAMPLE_W{1'b0}};
            trig_mask    <= {SAMPLE_W{1'b1}};
        end else if (any_arm_pulse) begin
            pretrig_len  <= arm_pretrig_len;
            posttrig_len <= arm_posttrig_len;
            trig_mode    <= arm_trig_mode;
            trig_value   <= trig_value_hold;
            trig_mask    <= trig_mask_hold;
        end
    end

    // ---- Trigger compare -----------------------------------------------------
    reg [SAMPLE_W-1:0] probe_prev;
    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) probe_prev <= {SAMPLE_W{1'b0}};
        else            probe_prev <= probe_in;
    end

    wire cmp_eq      = ((probe_in ^ trig_value) & trig_mask) == {SAMPLE_W{1'b0}};
    wire cmp_changed = ((probe_in ^ probe_prev) & trig_mask) != {SAMPLE_W{1'b0}};
    // TRIG_MODE 0/1 value match, 2 change, 3 either (fcapz_ela modes 0/8/9).
    wire trigger_hit = trig_mode[1] ? (cmp_changed | (trig_mode[0] & cmp_eq))
                                    : cmp_eq;

    // ---- Capture state machine ---------------------------------------------
    reg              armed;
    reg              triggered;
    reg              done;
    reg              overflow;
    reg [PTR_W-1:0]  wr_ptr;
    reg [PTR_W-1:0]  trig_ptr;
    reg [PTR_W-1:0]  start_ptr;
    reg [LEN_W-1:0]  post_left;
    reg              post_left_zero;
    reg              post_left_one;
    reg [LEN_W-1:0]  pre_count;
    reg [LEN_W-1:0]  capture_len;

    // Configuration-time values, as fcapz_ela sets them, so a bitstream can
    // come up armed without a reset pulse after programming.
    initial begin
        jtag_startup_arm    = (STARTUP_ARM != 0);
        startup_arm_pending = (STARTUP_ARM != 0);
        armed               = 1'b0;
        triggered           = 1'b0;
        done                = 1'b0;
    end

    // ---- CDC: polled status bits (armed/triggered/overflow) ----------------
    // Synchronized as in fcapz_ela, so STATUS reads the same on both cores.
    (* ASYNC_REG = "TRUE" *) reg armed_sync1, armed_sync2;
    (* ASYNC_REG = "TRUE" *) reg triggered_sync1, triggered_sync2;
    (* ASYNC_REG = "TRUE" *) reg overflow_sync1, overflow_sync2;
    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            armed_sync1     <= 1'b0; armed_sync2     <= 1'b0;
            triggered_sync1 <= 1'b0; triggered_sync2 <= 1'b0;
            overflow_sync1  <= 1'b0; overflow_sync2  <= 1'b0;
        end else begin
            armed_sync1     <= armed;     armed_sync2     <= armed_sync1;
            triggered_sync1 <= triggered; triggered_sync2 <= triggered_sync1;
            overflow_sync1  <= overflow;  overflow_sync2  <= overflow_sync1;
        end
    end

    wire pretrigger_ready = pre_count >= pretrig_len;
    // Sized one bit wider than a length so DEPTH + DEPTH - 1 + 1 cannot wrap.
    wire [LEN_W:0] config_capture_len =
        {1'b0, arm_pretrig_len} + {1'b0, arm_posttrig_len} + {{LEN_W{1'b0}}, 1'b1};
    wire [LEN_W:0] capture_len_next =
        {1'b0, pretrig_len} + {1'b0, posttrig_len} + {{LEN_W{1'b0}}, 1'b1};
    wire trigger_commit_now = armed && !done && !triggered && !capture_restart &&
                              pretrigger_ready && trigger_hit;
    wire post_store_now = armed && !done && triggered && !post_left_zero;
    wire post_done_now  = post_left_zero || post_left_one;
    // Every clock stores a sample until the capture is done: before the
    // trigger into the rolling history, after it until post_left runs out.
    wire mem_we_a = (!done && !triggered) || post_store_now;
    wire [PTR_W-1:0] capture_start_ptr = trig_ptr - pretrig_len[PTR_W-1:0];

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            armed          <= 1'b0;
            triggered      <= 1'b0;
            done           <= 1'b0;
            overflow       <= 1'b0;
            wr_ptr         <= {PTR_W{1'b0}};
            trig_ptr       <= {PTR_W{1'b0}};
            start_ptr      <= {PTR_W{1'b0}};
            post_left      <= {LEN_W{1'b0}};
            post_left_zero <= 1'b1;
            post_left_one  <= 1'b0;
            pre_count      <= {LEN_W{1'b0}};
            capture_len    <= {LEN_W{1'b0}};
        end else begin
            if (reset_pulse) begin
                armed          <= 1'b0;
                triggered      <= 1'b0;
                done           <= 1'b0;
                overflow       <= 1'b0;
                wr_ptr         <= {PTR_W{1'b0}};
                post_left      <= {LEN_W{1'b0}};
                post_left_zero <= 1'b1;
                post_left_one  <= 1'b0;
                pre_count      <= {LEN_W{1'b0}};
                capture_len    <= {LEN_W{1'b0}};
            end

            if (done) begin
                armed          <= 1'b0;
                post_left      <= {LEN_W{1'b0}};
                post_left_zero <= 1'b1;
                post_left_one  <= 1'b0;
                // Writes are frozen while done is held, so the rolling
                // pre-arm history has a hole: the next arm must refill it.
                pre_count      <= {LEN_W{1'b0}};
            end

            if (any_arm_pulse) begin
                armed          <= 1'b1;
                triggered      <= 1'b0;
                done           <= 1'b0;
                post_left      <= {LEN_W{1'b0}};
                post_left_zero <= 1'b1;
                post_left_one  <= 1'b0;
                // A restart of a capture that had triggered leaves a hole
                // once its post-trigger samples are in.
                if (triggered)
                    pre_count  <= {LEN_W{1'b0}};
                overflow       <= (config_capture_len > DEPTH_L);
            end

            // Idle: keep the buffer rolling so a fast trigger after the arm
            // has real pre-arm history.  A soft reset restarts the ring.
            // pre_count counts the whole ring, so the next arm finds the
            // history whatever its pre-trigger length.
            if (!armed && !done && !reset_pulse) begin
                if (mem_we_a)
                    wr_ptr <= wr_ptr + 1'b1;
                if (pre_count != DEPTH_LEN)
                    pre_count <= pre_count + 1'b1;
            end

            if (armed && !done && mem_we_a && !reset_pulse)
                wr_ptr <= wr_ptr + 1'b1;

            if (armed && !done && !capture_restart) begin
                if (!triggered && !trigger_commit_now && !pretrigger_ready)
                    pre_count <= pre_count + 1'b1;

                if (!triggered) begin
                    if (pretrigger_ready && trigger_hit) begin
                        triggered      <= 1'b1;
                        trig_ptr       <= wr_ptr;
                        post_left      <= posttrig_len;
                        post_left_zero <= (posttrig_len == {LEN_W{1'b0}});
                        post_left_one  <= (posttrig_len == LEN_ONE);
                        capture_len    <= capture_len_next[LEN_W-1:0];
                    end
                end else if (post_done_now) begin
                    done      <= 1'b1;
                    armed     <= 1'b0;
                    start_ptr <= capture_start_ptr;
                end else begin
                    post_left      <= post_left - 1'b1;
                    post_left_zero <= 1'b0;
                    post_left_one  <= (post_left == LEN_TWO);
                end
            end
        end
    end

    assign armed_out       = armed;
    assign trigger_out     = 1'b0;
    assign burst_timestamp = 1'b0;
    assign burst_rd_ts_data = 1'b0;

    // ---- Sample buffer -------------------------------------------------------
    wire [PTR_W-1:0]    mem_addr_b;
    wire [SAMPLE_W-1:0] mem_dout_b;

    dpram #(.WIDTH(SAMPLE_W), .DEPTH(DEPTH)) u_samplebuf (
        .clk_a  (sample_clk),
        .we_a   (mem_we_a),
        .addr_a (wr_ptr),
        .din_a  (probe_in),
        .dout_a (),
        .clk_b  (jtag_clk),
        .addr_b (mem_addr_b),
        .dout_b (mem_dout_b)
    );

    assign burst_rd_data = mem_dout_b;

    // ---- CDC: finished-capture snapshot -------------------------------------
    // When done rises, the sample side copies {done, the command generation it
    // belongs to, capture_len, start_ptr} into rb_*_sample and toggles;
    // jtag_clk copies the snapshot on the toggle and acknowledges.  The copy is
    // held until the acknowledgement returns, and a new done while one is in
    // flight waits for it.  A sample-side reset sends one of the reset state,
    // unless jtag_clk holds it already (rb_meta_used, see fcapz_ela), and a
    // snapshot that arrives while jtag_rst is asserted is copied after
    // it; nothing is sent while a startup arm is pending, or during and right
    // after sample_rst.  A reset of both domains drops the one in flight
    // (rb_valid_sample, see fcapz_ela): it is acknowledged, not copied.
    reg                 rb_done_d;
    reg                 cmd_dropped_q;  // see fcapz_ela
    reg                 rb_meta_pending;
    reg                 rb_meta_used;   // an event since the last full reset
    reg                 rb_meta_toggle_sample;
    (* ASYNC_REG = "TRUE" *) reg rb_meta_ack_sync1, rb_meta_ack_sync2;
    reg                 rb_done_sample;
    reg [1:0]           rb_gen_sample;
    reg                 rb_valid_sample;
    reg [LEN_W-1:0]     rb_capture_len_sample;
    reg [PTR_W-1:0]     rb_start_ptr_sample;

    (* ASYNC_REG = "TRUE" *) reg rb_meta_toggle_sync1, rb_meta_toggle_sync2;
    reg                 rb_meta_ack_toggle_jtag;
    reg                 rb_done_jtag;
    reg [LEN_W-1:0]     rb_capture_len_jtag;
    reg [PTR_W-1:0]     rb_start_ptr_jtag;

    wire rb_meta_busy  = rb_meta_toggle_sample ^ rb_meta_ack_sync2;
    wire rb_meta_event = (done && !rb_done_d) || (cmd_dropped_q && done);
    wire rb_meta_send  = !rb_meta_busy && !startup_arm_pending &&
                         !sample_rst_guard[2] &&
                         ((rb_meta_pending && (rb_meta_used || rb_valid_sample)) || rb_meta_event);

    always @(posedge sample_clk) begin
        rb_meta_ack_sync1 <= rb_meta_ack_toggle_jtag;
        rb_meta_ack_sync2 <= rb_meta_ack_sync1;
        if (rb_meta_send)
            rb_meta_toggle_sample <= ~rb_meta_toggle_sample;
    end

    always @(posedge sample_clk or posedge sample_rst) begin
        if (sample_rst) begin
            rb_meta_pending <= 1'b1;
            rb_done_d       <= 1'b0;
            cmd_dropped_q   <= 1'b0;
        end else begin
            rb_done_d     <= done;
            cmd_dropped_q <= cmd_taken && cmd_drop;
            if (rb_meta_send)
                rb_meta_pending <= 1'b0;
            else if (rb_meta_event)
                rb_meta_pending <= 1'b1;
        end
    end

    always @(posedge sample_clk or posedge hold_rst) begin
        if (hold_rst)           rb_meta_used <= 1'b0;
        else if (rb_meta_event) rb_meta_used <= 1'b1;
    end

    // No reset: the snapshot must not change while it crosses.
    always @(posedge sample_clk) begin
        if (rb_meta_send) begin
            rb_done_sample        <= done;
            rb_gen_sample         <= {arm_toggle_sync4, reset_toggle_sync4};
            rb_capture_len_sample <= capture_len;
            rb_start_ptr_sample   <= start_ptr;
        end
    end

    always @(posedge sample_clk or posedge hold_rst) begin
        if (hold_rst)          rb_valid_sample <= 1'b0;
        else if (rb_meta_send) rb_valid_sample <= 1'b1;
    end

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
            rb_done_jtag            <= 1'b0;
            rb_capture_len_jtag     <= {LEN_W{1'b0}};
            rb_start_ptr_jtag       <= {PTR_W{1'b0}};
        end else begin
            if (rb_meta_copy) begin
                rb_capture_len_jtag     <= rb_capture_len_sample;
                rb_start_ptr_jtag       <= rb_start_ptr_sample;
                // Done counts only for the latest ARM / RESET: a capture that
                // completed while a command was still crossing is the
                // previous one.
                rb_done_jtag <= rb_done_sample &&
                                (rb_gen_sample == {arm_toggle_jtag, reset_toggle_jtag});
            end
            if (ctrl_cmd_write)
                rb_done_jtag <= 1'b0;
        end
    end

    // ---- Burst start (jtag_clk) ---------------------------------------------
    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            burst_start     <= 1'b0;
            burst_start_ptr <= {PTR_W{1'b0}};
        end else if (jtag_wr_en && jtag_addr == ADDR_BURST_PTR) begin
            burst_start_ptr <= rb_start_ptr_jtag;
            burst_start     <= ~burst_start;
        end
    end

    // ---- DATA window readout (jtag_clk) -------------------------------------
    // Word i of the window is sample i of the capture, oldest first; words at
    // or past CAPTURE_LEN read 0.  The RAM read takes a clock, so the reply
    // lands in jtag_rdata two clocks after the read strobe.
    wire        datawin_hit   = (jtag_addr >= ADDR_DATA_BASE);
    wire [13:0] datawin_index = jtag_addr[15:2] - (ADDR_DATA_BASE >> 2);
    // Words past the buffer read 0 too: an oversize capture (overflow) has a
    // CAPTURE_LEN above DEPTH, and its extra words would alias the first ones.
    wire        datawin_oob   = (datawin_index >= DEPTH) ||
                                (datawin_index >= rb_capture_len_jtag);
    assign mem_addr_b = burst_rd_active ? burst_rd_addr
                                        : rb_start_ptr_jtag + datawin_index[PTR_W-1:0];

    reg        datawin_reply_q;
    reg        datawin_zero_q;
    reg [31:0] jtag_rdata_mux;

    // Zero-extended register views (no zero-width replications at
    // SAMPLE_W = 32 or LEN_W = 14).
    wire [31:0] rd_pretrig     = jtag_pretrig_len;
    wire [31:0] rd_posttrig    = jtag_posttrig_len;
    wire [31:0] rd_capture_len = rb_capture_len_jtag;
    wire [31:0] rd_trig_value  = jtag_trig_value;
    wire [31:0] rd_trig_mask   = jtag_trig_mask;
    wire [31:0] rd_start_ptr   = rb_start_ptr_jtag;
    wire [31:0] rd_sample      = mem_dout_b;

    always @(*) begin
        case (jtag_addr)
            ADDR_VERSION:      jtag_rdata_mux = `FCAPZ_ELA_VERSION_REG;
            ADDR_STATUS:       jtag_rdata_mux = {27'h0, ctrl_cmd_busy, overflow_sync2,
                                                 rb_done_jtag, triggered_sync2,
                                                 armed_sync2};
            ADDR_SAMPLE_W:     jtag_rdata_mux = SAMPLE_W;
            ADDR_DEPTH:        jtag_rdata_mux = DEPTH;
            ADDR_PRETRIG:      jtag_rdata_mux = rd_pretrig;
            ADDR_POSTTRIG:     jtag_rdata_mux = rd_posttrig;
            ADDR_CAPTURE_LEN:  jtag_rdata_mux = rd_capture_len;
            ADDR_TRIG_MODE:    jtag_rdata_mux = {30'h0, jtag_trig_mode};
            ADDR_TRIG_VALUE:   jtag_rdata_mux = rd_trig_value;
            ADDR_TRIG_MASK:    jtag_rdata_mux = rd_trig_mask;
            ADDR_FEATURES:     jtag_rdata_mux = FEATURES;
            ADDR_NUM_CHAN:     jtag_rdata_mux = 32'd1;
            ADDR_NUM_SEGMENTS: jtag_rdata_mux = 32'd1;
            ADDR_SEG_STATUS:   jtag_rdata_mux = 32'h8000_0000;
            ADDR_SEG_START:    jtag_rdata_mux = rd_start_ptr;
            ADDR_STARTUP_ARM:  jtag_rdata_mux = {31'h0, jtag_startup_arm};
            ADDR_COMPARE_CAPS: jtag_rdata_mux = COMPARE_CAPS;
            default:           jtag_rdata_mux = 32'h0;
        endcase
    end

    always @(posedge jtag_clk or posedge jtag_rst) begin
        if (jtag_rst) begin
            jtag_rdata      <= 32'h0;
            datawin_reply_q <= 1'b0;
            datawin_zero_q  <= 1'b0;
        end else begin
            datawin_reply_q <= jtag_rd_en && datawin_hit;
            // A burst owns the RAM read port: the window reads 0 meanwhile.
            datawin_zero_q  <= datawin_oob || burst_rd_active;
            if (jtag_rd_en && !datawin_hit)
                jtag_rdata <= jtag_rdata_mux;
            if (datawin_reply_q)
                jtag_rdata <= datawin_zero_q ? 32'h0
                                             : rd_sample;
        end
    end

    // ---- Power-up values ---------------------------------------------------
    // The reset values, and 0 for the registers without a reset, as in
    // fcapz_ela and the VHDL core: they must stay equal there.  A flow that
    // drops initial values (Libero) needs a reset.
    initial begin
        arm_toggle_jtag   = 1'b0;
        reset_toggle_jtag = 1'b0;
        jtag_pretrig_len  = {LEN_W{1'b0}};
        jtag_posttrig_len = {LEN_W{1'b0}};
        jtag_trig_mode    = 2'b01;
        jtag_trig_value   = {SAMPLE_W{1'b0}};
        jtag_trig_mask    = {SAMPLE_W{1'b1}};
        hold_valid        = 1'b0;
        pretrig_len_hold  = {LEN_W{1'b0}};
        posttrig_len_hold = {LEN_W{1'b0}};
        trig_mode_hold    = 2'b00;
        trig_value_hold   = {SAMPLE_W{1'b0}};
        trig_mask_hold    = {SAMPLE_W{1'b0}};
        startup_arm_hold  = (STARTUP_ARM != 0);
        arm_toggle_sync1   = 1'b0; arm_toggle_sync2   = 1'b0;
        arm_toggle_sync3   = 1'b0; arm_toggle_sync4   = 1'b0;
        reset_toggle_sync1 = 1'b0; reset_toggle_sync2 = 1'b0;
        reset_toggle_sync3 = 1'b0; reset_toggle_sync4 = 1'b0;
        reset_toggle_sync5 = 1'b0;
        arm_ack_sync1      = 1'b0; arm_ack_sync2   = 1'b0;
        reset_ack_sync1    = 1'b0; reset_ack_sync2 = 1'b0;
        sample_rst_guard   = 3'b111;
    cfg_staged = 1'b0;
        pretrig_len  = {LEN_W{1'b0}};
        posttrig_len = {LEN_W{1'b0}};
        trig_mode    = 2'b00;
        trig_value   = {SAMPLE_W{1'b0}};
        trig_mask    = {SAMPLE_W{1'b1}};
    probe_prev = {SAMPLE_W{1'b0}};
        armed_sync1     = 1'b0; armed_sync2     = 1'b0;
        triggered_sync1 = 1'b0; triggered_sync2 = 1'b0;
        overflow_sync1  = 1'b0; overflow_sync2  = 1'b0;
        overflow       = 1'b0;
        wr_ptr         = {PTR_W{1'b0}};
        trig_ptr       = {PTR_W{1'b0}};
        start_ptr      = {PTR_W{1'b0}};
        post_left      = {LEN_W{1'b0}};
        post_left_zero = 1'b1;
        post_left_one  = 1'b0;
        pre_count      = {LEN_W{1'b0}};
        capture_len    = {LEN_W{1'b0}};
        rb_meta_pending       = 1'b1;
        rb_meta_used          = 1'b0;
        rb_meta_toggle_sample = 1'b0;
        rb_meta_ack_sync1     = 1'b0;
        rb_meta_ack_sync2     = 1'b0;
        rb_done_d             = 1'b0;
        cmd_dropped_q         = 1'b0;
        rb_done_sample        = 1'b0;
        rb_gen_sample         = 2'b00;
        rb_valid_sample       = 1'b0;
        rb_capture_len_sample = {LEN_W{1'b0}};
        rb_start_ptr_sample   = {PTR_W{1'b0}};
        rb_meta_toggle_sync1    = 1'b0;
        rb_meta_toggle_sync2    = 1'b0;
        rb_meta_ack_toggle_jtag = 1'b0;
        rb_done_jtag            = 1'b0;
        rb_capture_len_jtag     = {LEN_W{1'b0}};
        rb_start_ptr_jtag       = {PTR_W{1'b0}};
        burst_start     = 1'b0;
        burst_start_ptr = {PTR_W{1'b0}};
        jtag_rdata      = 32'h0;
        datawin_reply_q = 1'b0;
        datawin_zero_q  = 1'b0;
    end

endmodule
