// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// fpgacapZero ELA register map -- bare-metal mirror of host/fcapz/analyzer.py.
//
// These offsets/bit definitions are a hand-maintained mirror of the Python
// `_ADDR_*` / `_CTRL_*` / `_STATUS_*` constants in analyzer.py. They are
// byte offsets into the core's 16-bit register aperture; consecutive 32-bit
// words are 4 apart. Keep in sync with analyzer.py until the register map is
// single-sourced (spec open question #11).

#ifndef FCAPZ_ELA_REGS_H
#define FCAPZ_ELA_REGS_H

// ---- Identity ----
#define FCAPZ_ADDR_VERSION      0x0000u  // {major[31:24], minor[23:16], core_id[15:0]}
#define FCAPZ_ELA_CORE_ID       0x4C41u  // ASCII "LA"

// ---- Control / status ----
#define FCAPZ_ADDR_CTRL         0x0004u  // write-only command (full 32-bit write)
#define FCAPZ_ADDR_STATUS       0x0008u

#define FCAPZ_CTRL_ARM          (1u << 0)
#define FCAPZ_CTRL_RESET        (1u << 1)  // soft reset / force-idle

#define FCAPZ_STATUS_ARMED      (1u << 0)
#define FCAPZ_STATUS_TRIGGERED  (1u << 1)
#define FCAPZ_STATUS_DONE       (1u << 2)
#define FCAPZ_STATUS_OVERFLOW   (1u << 3)
// An ARM or RESET (or a RESET's startup arm) is still crossing to the sample
// clock. Never write another ARM or RESET while it is set: a second toggle of
// the same kind cancels the first, and either one replaces the settings
// snapshot the first one's capture has yet to read.
#define FCAPZ_STATUS_CMD_BUSY   (1u << 4)
#define FCAPZ_STATUS_BUSY       (FCAPZ_STATUS_ARMED | FCAPZ_STATUS_TRIGGERED | FCAPZ_STATUS_DONE)

// ---- Read-only hardware parameters ----
#define FCAPZ_ADDR_SAMPLE_W     0x000Cu
#define FCAPZ_ADDR_DEPTH        0x0010u
#define FCAPZ_ADDR_FEATURES     0x003Cu
#define FCAPZ_ADDR_NUM_CHAN     0x00A4u
#define FCAPZ_ADDR_NUM_SEGMENTS 0x00B8u
#define FCAPZ_ADDR_TIMESTAMP_W  0x00C4u
#define FCAPZ_ADDR_COMPARE_CAPS 0x00E0u

// ---- Capture configuration ----
#define FCAPZ_ADDR_PRETRIG      0x0014u
#define FCAPZ_ADDR_POSTTRIG     0x0018u
#define FCAPZ_ADDR_CAPTURE_LEN  0x001Cu  // read-only: samples captured
#define FCAPZ_ADDR_TRIG_MODE    0x0020u
#define FCAPZ_ADDR_TRIG_VALUE   0x0024u
#define FCAPZ_ADDR_TRIG_MASK    0x0028u
#define FCAPZ_ADDR_CHAN_SEL     0x00A0u
#define FCAPZ_ADDR_PROBE_SEL    0x00ACu
#define FCAPZ_ADDR_DECIM        0x00B0u
#define FCAPZ_ADDR_TRIG_EXT     0x00B4u
#define FCAPZ_ADDR_SEG_SEL      0x00C0u
#define FCAPZ_ADDR_SEG_START    0x00C8u  // read-only: where the selected segment starts
#define FCAPZ_ADDR_PROBE_MUX_W  0x00D0u
#define FCAPZ_ADDR_TRIG_DELAY   0x00D4u
#define FCAPZ_ADDR_STARTUP_ARM  0x00D8u
#define FCAPZ_ADDR_TRIG_HOLDOFF 0x00DCu

// Advisory ownership lock (rtl/fcapz_seam_lock.v). Only present when the
// bitstream was built with LOCK_EN=1, which sets COMPARE_CAPS bit 31. The
// registers are the last three words of the aperture; without the lock those
// are DATA-window words, so CAPS is never trusted on its own.
#define FCAPZ_COMPARE_CAPS_SEAM_LOCK (1u << 31)
#define FCAPZ_ADDR_LOCK_CAPS    0xFFF4u
#define FCAPZ_ADDR_LOCK         0xFFF8u
#define FCAPZ_ADDR_LOCK_REL     0xFFFCu
#define FCAPZ_LOCK_CAPS_MAGIC   0x4C4B0001u
#define FCAPZ_LOCK_FORCE_KEY    0x464F5243u

// ---- Storage-qualification (ignored by cores built without it) ----
#define FCAPZ_ADDR_SQ_MODE      0x0030u
#define FCAPZ_ADDR_SQ_VALUE     0x0034u
#define FCAPZ_ADDR_SQ_MASK      0x0038u

// ---- Run-length capture (present when RLE_W reads non-zero) ----
#define FCAPZ_ADDR_RLE_POST_CLKS 0x0090u
#define FCAPZ_ADDR_RLE_CTRL     0x00A8u  // [0] enable, taken on arm; [1] run counts in the window
#define FCAPZ_ADDR_RLE_W        0x00CCu  // read-only: run-count width, 0 without run-length

// ---- Continuous capture (present when COMPARE_CAPS bit 23 is set) ----
#define FCAPZ_COMPARE_CAPS_STREAM (1u << 23)
#define FCAPZ_ADDR_STREAM_CTRL  0x0094u

// ---- Sample data window ----
#define FCAPZ_COMPARE_CAPS_DATA_OFFSET (1u << 20)
#define FCAPZ_COMPARE_CAPS_CAPTURE_GEN (1u << 21)
#define FCAPZ_ADDR_DATA_OFFSET  0x00F4u  // window offset in 32-bit words
#define FCAPZ_ADDR_CAPTURE_GEN  0x00F8u  // [15:0] counts arms and resets (caps bit 21)
#define FCAPZ_ADDR_DATA_BASE    0x0100u  // sample word w at DATA_BASE + w*4
#define FCAPZ_REG_APERTURE_END  0x10000u

// ---- Trigger mode bits (TRIG_MODE) ----
#define FCAPZ_TRIG_VALUE_MATCH  (1u << 0)
#define FCAPZ_TRIG_EDGE_DETECT  (1u << 1)

#endif // FCAPZ_ELA_REGS_H
