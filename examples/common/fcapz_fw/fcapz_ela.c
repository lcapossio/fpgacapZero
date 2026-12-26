// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Bare-metal fpgacapZero ELA driver implementation. See fcapz_ela.h.
// Freestanding: only <stdint.h>, no libc.

#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"

// The host-compiled test replaces this to change the core during a read.
#ifndef FCAPZ_REG_RD
#define FCAPZ_REG_RD(addr) (*(volatile uint32_t *)(addr))
#endif

static inline void reg_wr(uintptr_t base, uint32_t off, uint32_t val)
{
    *(volatile uint32_t *)(base + off) = val;
}

static inline uint32_t reg_rd(uintptr_t base, uint32_t off)
{
    return FCAPZ_REG_RD(base + off);
}

uint32_t fcapz_ela_version(uintptr_t base)
{
    return reg_rd(base, FCAPZ_ADDR_VERSION);
}

int fcapz_ela_present(uintptr_t base)
{
    return (fcapz_ela_version(base) & 0xFFFFu) == FCAPZ_ELA_CORE_ID;
}

uint32_t fcapz_ela_status(uintptr_t base)
{
    return reg_rd(base, FCAPZ_ADDR_STATUS);
}

void fcapz_ela_configure(uintptr_t base, const fcapz_ela_config *cfg)
{
    // The subset of Analyzer.configure() this driver needs. SAMPLE_W/DEPTH/etc. are read-only
    // hardware parameters and are not written here.
    reg_wr(base, FCAPZ_ADDR_PRETRIG,      cfg->pretrigger);
    reg_wr(base, FCAPZ_ADDR_POSTTRIG,     cfg->posttrigger);
    reg_wr(base, FCAPZ_ADDR_TRIG_MODE,    cfg->trig_mode);
    reg_wr(base, FCAPZ_ADDR_TRIG_VALUE,   cfg->trig_value);
    reg_wr(base, FCAPZ_ADDR_TRIG_MASK,    cfg->trig_mask);
    reg_wr(base, FCAPZ_ADDR_CHAN_SEL,     cfg->channel);
    reg_wr(base, FCAPZ_ADDR_DECIM,        cfg->decimation);
    reg_wr(base, FCAPZ_ADDR_TRIG_EXT,     cfg->ext_trigger_mode);
    reg_wr(base, FCAPZ_ADDR_PROBE_SEL,    cfg->probe_sel);
    // Clear the compile-time auto-arm so the following soft reset settles idle
    // (defeats the STARTUP_ARM CDC re-arm race, as Analyzer.configure() does).
    reg_wr(base, FCAPZ_ADDR_STARTUP_ARM,  0u);
    reg_wr(base, FCAPZ_ADDR_TRIG_HOLDOFF, cfg->trigger_holdoff);
    reg_wr(base, FCAPZ_ADDR_TRIG_DELAY,   cfg->trigger_delay);
    // Undo what another client of a shared core, such as the JTAG host, may
    // have left set: a sample page, which a DMA would read from, the segment
    // it read last (ignored by a core with one), continuous capture, storage
    // qualification and run-length capture, which this driver's one word
    // per sample cannot read.
    uint32_t caps = reg_rd(base, FCAPZ_ADDR_COMPARE_CAPS);
    if ((caps & FCAPZ_COMPARE_CAPS_DATA_OFFSET) != 0u) {
        reg_wr(base, FCAPZ_ADDR_DATA_OFFSET, 0u);
    }
    if ((caps & FCAPZ_COMPARE_CAPS_STREAM) != 0u) {
        reg_wr(base, FCAPZ_ADDR_STREAM_CTRL, 0u);
    }
    reg_wr(base, FCAPZ_ADDR_SEG_SEL, 0u);
    reg_wr(base, FCAPZ_ADDR_SQ_MODE, 0u);
    if (reg_rd(base, FCAPZ_ADDR_RLE_W) != 0u) {
        reg_wr(base, FCAPZ_ADDR_RLE_CTRL, 0u);
        reg_wr(base, FCAPZ_ADDR_RLE_POST_CLKS, 0u);
    }
}

int fcapz_ela_force_idle(uintptr_t base, uint32_t lock_token, uint32_t attempts,
                         uint32_t spins)
{
    // As analyzer.py's force_idle: a RESET is sent only once STATUS_CMD_BUSY is
    // clear, since one sent while the previous command is still crossing would
    // cancel it, and idle means CMD_BUSY clear too, so the ARM that follows
    // never lands on a RESET (or its startup arm) still in flight. Bounded:
    // at most attempts * 2 * spins STATUS reads.
    for (uint32_t a = 0; a < attempts; ++a) {
        uint32_t i;
        for (i = 0; i < spins; ++i) {
            if ((reg_rd(base, FCAPZ_ADDR_STATUS) & FCAPZ_STATUS_CMD_BUSY) == 0u) {
                break;
            }
        }
        if (i == spins) {
            continue;               // still crossing: this attempt only waited
        }
        // Each time: the owner can change while the core is polled below.
        if (lock_token != 0u && !fcapz_lock_held(base, lock_token)) {
            return FCAPZ_ELA_LOCK_LOST;
        }
        reg_wr(base, FCAPZ_ADDR_CTRL, FCAPZ_CTRL_RESET);
        for (i = 0; i < spins; ++i) {
            uint32_t status = reg_rd(base, FCAPZ_ADDR_STATUS);
            if ((status & (FCAPZ_STATUS_BUSY | FCAPZ_STATUS_CMD_BUSY)) == 0u) {
                return 0;
            }
        }
    }
    return -1;
}


// ---- Advisory ownership lock ------------------------------------------
// Advisory only: the seam carries no master identity, so a client that ignores
// this protocol is not excluded. See rtl/fcapz_seam_lock.v.

int fcapz_lock_supported(uintptr_t base)
{
    return (reg_rd(base, FCAPZ_ADDR_COMPARE_CAPS) & FCAPZ_COMPARE_CAPS_SEAM_LOCK) != 0u
        && reg_rd(base, FCAPZ_ADDR_LOCK_CAPS) == FCAPZ_LOCK_CAPS_MAGIC;
}

uint32_t fcapz_lock_owner(uintptr_t base)
{
    return reg_rd(base, FCAPZ_ADDR_LOCK);
}

int fcapz_lock_claim(uintptr_t base, uint32_t token, uint32_t spins)
{
    if (token == 0u || token == FCAPZ_LOCK_FORCE_KEY || spins == 0u) {
        return -1;                      // nothing claimed, nothing to release
    }
    if (!fcapz_lock_supported(base)) {
        return -1;                      // LOCK_EN=0: LOCK reads 0 through the
    }                                   // core mux, which is not a win
    for (uint32_t i = 0; i < spins; ++i) {
        reg_wr(base, FCAPZ_ADDR_LOCK, token);
        uint32_t owner = reg_rd(base, FCAPZ_ADDR_LOCK);
        if (owner == token) {
            return 0;
        }
        if (owner != 0u) {
            return -1;                  // a different live owner: we lost
        }
        // owner == 0 means the claim has not landed yet, not that we lost.
        // Returning here would leak the lock, so retry.
    }
    // The last claim may still land. Ignored if another client owns the lock.
    reg_wr(base, FCAPZ_ADDR_LOCK_REL, token);
    return -1;
}

int fcapz_lock_held(uintptr_t base, uint32_t token)
{
    return token != 0u && reg_rd(base, FCAPZ_ADDR_LOCK) == token;
}

void fcapz_lock_release(uintptr_t base, uint32_t token)
{
    if (token != FCAPZ_LOCK_FORCE_KEY) {
        reg_wr(base, FCAPZ_ADDR_LOCK_REL, token);
    }
}

void fcapz_lock_force_release(uintptr_t base)
{
    reg_wr(base, FCAPZ_ADDR_LOCK_REL, FCAPZ_LOCK_FORCE_KEY);
}

uint32_t fcapz_ela_capture_gen(uintptr_t base)
{
    if ((reg_rd(base, FCAPZ_ADDR_COMPARE_CAPS) & FCAPZ_COMPARE_CAPS_CAPTURE_GEN) == 0u) {
        return FCAPZ_ELA_NO_GEN;
    }
    return reg_rd(base, FCAPZ_ADDR_CAPTURE_GEN) & 0xFFFFu;
}

int fcapz_ela_arm(uintptr_t base, uint32_t *gen)
{
    uint32_t before = fcapz_ela_capture_gen(base);
    // An ARM still crossing would be cancelled by a second one, and that one
    // would count in CAPTURE_GEN all the same. Read after the generation, so
    // that a command sent in between shows there.
    if ((reg_rd(base, FCAPZ_ADDR_STATUS) & FCAPZ_STATUS_CMD_BUSY) != 0u) {
        *gen = FCAPZ_ELA_NO_GEN;
        return -1;
    }
    reg_wr(base, FCAPZ_ADDR_CTRL, FCAPZ_CTRL_ARM);
    *gen = fcapz_ela_capture_gen(base);
    if (before == FCAPZ_ELA_NO_GEN) {
        return *gen == FCAPZ_ELA_NO_GEN ? 0 : -1;
    }
    return *gen == ((before + 1u) & 0xFFFFu) ? 0 : -1;
}

int fcapz_ela_wait_done(uintptr_t base, uint32_t spins)
{
    for (uint32_t i = 0; i < spins; ++i) {
        if (reg_rd(base, FCAPZ_ADDR_STATUS) & FCAPZ_STATUS_DONE) {
            return 0;
        }
    }
    return -1;
}

// On a core with several segments CAPTURE_LEN is the selected one's; the
// readout is of segment 0. SEG_SEL reads 0 on a core with one.
static void select_segment_0(uintptr_t base)
{
    if (reg_rd(base, FCAPZ_ADDR_SEG_SEL) != 0u) {
        reg_wr(base, FCAPZ_ADDR_SEG_SEL, 0u);
    }
}

uint32_t fcapz_ela_raw_capture_len(uintptr_t base)
{
    select_segment_0(base);
    return reg_rd(base, FCAPZ_ADDR_CAPTURE_LEN);
}

uint32_t fcapz_ela_capture_len(uintptr_t base, uint32_t depth, uint32_t fallback)
{
    uint32_t n = fcapz_ela_raw_capture_len(base);
    if (n == 0u || n > depth) {
        n = fallback;
    }
    return n;
}

int fcapz_ela_read_samples(uintptr_t base, uint32_t gen, uint32_t *dst,
                           uint32_t n, uint32_t sample_mask)
{
    return fcapz_ela_read_samples_from(base, base, gen, dst, n, sample_mask);
}

int fcapz_ela_read_samples_from(uintptr_t control_base, uintptr_t sample_base,
                               uint32_t gen, uint32_t *dst, uint32_t n,
                               uint32_t sample_mask)
{
    if (n == 0u) {
        return 0;
    }
    uint32_t caps = reg_rd(control_base, FCAPZ_ADDR_COMPARE_CAPS);
    uint32_t depth = reg_rd(control_base, FCAPZ_ADDR_DEPTH);
    int can_page = (caps & FCAPZ_COMPARE_CAPS_DATA_OFFSET) != 0u;
    uint32_t end = control_base == sample_base && (caps & FCAPZ_COMPARE_CAPS_SEAM_LOCK) != 0u
        ? FCAPZ_ADDR_LOCK_CAPS : FCAPZ_REG_APERTURE_END;
    uint32_t page_words = (end - FCAPZ_ADDR_DATA_BASE) / 4u;
    if ((!can_page && ((caps & FCAPZ_COMPARE_CAPS_CAPTURE_GEN) != 0u
                       || n > page_words))
        || reg_rd(control_base, FCAPZ_ADDR_SAMPLE_W) > 32u) {
        return -1;
    }
    int has_gen = (caps & FCAPZ_COMPARE_CAPS_CAPTURE_GEN) != 0u;
    if (has_gen && reg_rd(control_base, FCAPZ_ADDR_CAPTURE_GEN) != gen) {
        return -1;                      // not the capture the caller means
    }
    // After the generation: an arm or reset after it shows at the end. A
    // reset of the sample side alone, which CAPTURE_GEN does not count,
    // clears DONE and CAPTURE_LEN, so both are read again at the end too.
    if ((reg_rd(control_base, FCAPZ_ADDR_STATUS)
         & (FCAPZ_STATUS_DONE | FCAPZ_STATUS_CMD_BUSY)) != FCAPZ_STATUS_DONE) {
        return -1;
    }
    uint32_t raw_len = fcapz_ela_raw_capture_len(control_base);  // of segment 0
    uint32_t seg_start = reg_rd(control_base, FCAPZ_ADDR_SEG_START);
    uint32_t len = raw_len;
    if (len == 0u || len > depth) {
        if (has_gen) {
            return -1;                  // a finished capture has a length
        }
        len = depth;                    // v0.4.x cores may report none
    }
    if (n > len) {
        return -1;
    }
    // Not 0: left behind by another client, or its page. Not put back at the
    // end: a client still reading must find that it moved.
    int moved = can_page && reg_rd(control_base, FCAPZ_ADDR_DATA_OFFSET) != 0u;
    for (uint32_t start = 0; start < n;) {
        uint32_t count = n - start;
        if (count > page_words) {
            count = page_words;
        }
        if (can_page && (start != 0u || moved)) {
            if (has_gen && reg_rd(control_base, FCAPZ_ADDR_CAPTURE_GEN) != gen) {
                return -1;              // the offset is the new capture's now
            }
            reg_wr(control_base, FCAPZ_ADDR_DATA_OFFSET, start);
        }
        for (uint32_t i = 0; i < count; ++i) {
            dst[start + i] = reg_rd(sample_base, FCAPZ_ADDR_DATA_BASE + i * 4u) & sample_mask;
        }
        // Another client can move the page without moving CAPTURE_GEN. It is
        // that client's now, so it is not written back.
        if (can_page && reg_rd(control_base, FCAPZ_ADDR_DATA_OFFSET) != start) {
            return -1;
        }
        start += count;
    }
    if (has_gen && reg_rd(control_base, FCAPZ_ADDR_CAPTURE_GEN) != gen) {
        return -1;                      // which also cleared DATA_OFFSET
    }
    if (can_page && n > page_words) {
        reg_wr(control_base, FCAPZ_ADDR_DATA_OFFSET, 0u);
    }
    if (reg_rd(control_base, FCAPZ_ADDR_SEG_SEL) != 0u) {
        return -1;                      // another client selected a segment
    }
    // Still finished, with the same length and start: without CAPTURE_GEN
    // that is all that shows an arm (one that finished again during the
    // read), and with it, a reset of the sample side.
    if ((reg_rd(control_base, FCAPZ_ADDR_STATUS)
         & (FCAPZ_STATUS_DONE | FCAPZ_STATUS_CMD_BUSY)) != FCAPZ_STATUS_DONE
        || reg_rd(control_base, FCAPZ_ADDR_CAPTURE_LEN) != raw_len
        || reg_rd(control_base, FCAPZ_ADDR_SEG_START) != seg_start) {
        return -1;
    }
    return 0;
}
