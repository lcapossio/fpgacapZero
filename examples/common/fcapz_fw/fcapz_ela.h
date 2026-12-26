// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Bare-metal fpgacapZero ELA driver -- a freestanding C port of the register
// operations in host/fcapz/analyzer.py. Memory-mapped: the CPU reaches the ELA
// over its AXI data bus, so this needs none of the JTAG transport's stale-first
// read / idle-cycle handling -- reads and writes are direct 32-bit accesses.
//
// Canonical capture order (as Analyzer.claim_and_idle(), then arm()):
//   configure() -> force_idle() -> arm() -> wait_done() -> read samples.
// configure() before force_idle() is mandatory: it clears STARTUP_ARM (0xD8) so a
// soft reset actually settles to idle rather than re-arming (the CDC race that
// force_idle() exists to defeat).

#ifndef FCAPZ_ELA_H
#define FCAPZ_ELA_H

#include <stdint.h>

// Capture configuration (the subset this reference firmware drives; wide
// comparators and the trigger sequencer are out of scope here and left as they
// are; storage qualification and continuous capture are turned off -- extend as
// needed, mirroring configure() in host/fcapz/analyzer.py).
typedef struct {
    uint32_t pretrigger;
    uint32_t posttrigger;
    uint32_t trig_mode;        // FCAPZ_TRIG_* bits (must be nonzero)
    uint32_t trig_value;
    uint32_t trig_mask;
    uint32_t channel;          // CHAN_SEL
    uint32_t decimation;       // DECIM (0 = none)
    uint32_t ext_trigger_mode; // 0=off, 1=OR, 2=AND
    uint32_t probe_sel;
    uint32_t trigger_holdoff;
    uint32_t trigger_delay;
} fcapz_ela_config;

// Identity.
uint32_t fcapz_ela_version(uintptr_t base);
int      fcapz_ela_present(uintptr_t base); // 1 if VERSION core-id == ELA_CORE_ID

// Status snapshot (raw STATUS register).
uint32_t fcapz_ela_status(uintptr_t base);

// Program a capture. Writes the configuration registers in analyzer.py order,
// and clears STARTUP_ARM so the following force_idle settles. Clears what
// another client may have left set: DATA_OFFSET, SEG_SEL, continuous capture,
// storage qualification and run-length capture (RLE_CTRL, RLE_POST_CLKS), which
// fcapz_ela_read_samples() cannot read.
void fcapz_ela_configure(uintptr_t base, const fcapz_ela_config *cfg);

// Soft-reset until idle (STATUS_BUSY and STATUS_CMD_BUSY clear). A RESET is
// sent only while no command is crossing (CMD_BUSY clear), at most `attempts`
// times, with `spins` polls after each. With the advisory lock held, pass its
// token as `lock_token`: it is checked before every RESET, so a client that lost
// the lock does not reset the next owner's capture. 0 means no lock is held.
// Returns 0 on success, -1 if still busy, or FCAPZ_ELA_LOCK_LOST: the core can be
// another client's now, so leave it alone.
#define FCAPZ_ELA_LOCK_LOST (-2)
int fcapz_ela_force_idle(uintptr_t base, uint32_t lock_token, uint32_t attempts,
                         uint32_t spins);

// CAPTURE_GEN, which every arm and reset of the core moves, or FCAPZ_ELA_NO_GEN
// on a core without it. Identifies the capture the core holds.
#define FCAPZ_ELA_NO_GEN 0xFFFFFFFFu
uint32_t fcapz_ela_capture_gen(uintptr_t base);

// Start a capture (CTRL = ARM) and store in *gen what identifies it, for
// fcapz_ela_read_samples(). Returns 0, or -1 if another client armed or reset
// the core at the same time: the capture may not be this one, do not use it.
// Also -1, without arming, while the previous ARM or RESET has not reached the
// sample clock (STATUS_CMD_BUSY), as with a stopped one. It does not wait:
// fcapz_ela_force_idle() does, and leaves the core ready to arm.
int fcapz_ela_arm(uintptr_t base, uint32_t *gen);

// Poll STATUS until DONE. Returns 0 on done, -1 on spin exhaustion.
int fcapz_ela_wait_done(uintptr_t base, uint32_t spins);

// Number of captured samples: on a core with several segments, of segment 0,
// which this selects (SEG_SEL), so the caller must hold the advisory lock when
// the core implements it. Reads CAPTURE_LEN; if it is 0 or > depth, returns
// `fallback` (typically pretrigger + posttrigger + 1), matching analyzer.py.
// The fallback keeps a readout bounded when the register is implausible, but it
// also hides the register's real value -- callers that are *testing* the core
// must read fcapz_ela_raw_capture_len() and judge it themselves.
uint32_t fcapz_ela_capture_len(uintptr_t base, uint32_t depth, uint32_t fallback);

// CAPTURE_LEN exactly as the hardware reports it, with no plausibility fallback;
// like fcapz_ela_capture_len() it selects segment 0.
uint32_t fcapz_ela_raw_capture_len(uintptr_t base);

// Read `n` samples from the data window into dst, masking each to sample_mask
// ((1<<SAMPLE_W)-1). Assumes SAMPLE_W <= 32 (one word per sample); wide samples
// would need little-endian chunk reassembly (as Analyzer.capture() does).
// `gen` is what fcapz_ela_arm() stored, or fcapz_ela_capture_gen() for a capture
// this client did not arm.
// Returns 0 on success or -1 if no finished capture is held (STATUS DONE), or
// the window cannot serve the requested capture: `n` above the depth or above
// CAPTURE_LEN. On a core without CAPTURE_GEN a CAPTURE_LEN of 0 or past the
// depth is taken as the depth, as in fcapz_ela_capture_len(); with it, that is
// -1, since a finished capture has a length.
// On a core with CAPTURE_GEN it is also -1 if the core was armed or reset since
// `gen`, or DONE or CAPTURE_LEN changed during the read (a reset of the sample
// side alone); without it, if DONE, CAPTURE_LEN or SEG_START changed (a re-arm
// that finished again with the same values goes unseen). dst may then hold
// another capture: discard it, and also what was read of this capture before,
// such as CAPTURE_LEN.
// It also returns -1 if another client moved DATA_OFFSET or SEG_SEL during the
// read, as a configure or a readout does: discard dst then too. A client that has
// also put the value back by the time it is checked goes unseen.
// On a core with several segments this reads segment 0, and leaves SEG_SEL there.
// On success DATA_OFFSET is left at 0, also when another client had left it
// moved; on -1 it may be left at a page, or at what another client wrote.
// n = 0 returns 0 without checking anything.
// The caller must hold the advisory lock when the core implements it.
int fcapz_ela_read_samples(uintptr_t base, uint32_t gen, uint32_t *dst,
                           uint32_t n, uint32_t sample_mask);

// Read samples with independently mapped control and DATA apertures.
// Both bases are the starts of their respective 64 KiB apertures.
int fcapz_ela_read_samples_from(uintptr_t control_base, uintptr_t sample_base,
                               uint32_t gen, uint32_t *dst, uint32_t n,
                               uint32_t sample_mask);

// ---- Advisory ownership lock -------------------------------------------
// Present only in bitstreams built with LOCK_EN=1. ADVISORY: it serializes
// cooperating clients (this CPU and the JTAG host), and excludes nobody else --
// the seam carries no master identity. See rtl/fcapz_seam_lock.v.
//
// The unit of exclusion is the whole capture operation. Claim before
// configure(), release after the samples are read; releasing earlier lets the
// other client arm on top of our configuration.

// 1 when COMPARE_CAPS advertises the lock and LOCK_CAPS has the expected magic.
int fcapz_lock_supported(uintptr_t base);

// Current owner token, 0 = free.
uint32_t fcapz_lock_owner(uintptr_t base);

// Test-and-set claim with readback. Returns 0 if we own it, -1 if the lock is
// absent, the token is reserved (0 or FCAPZ_LOCK_FORCE_KEY), another client
// holds it, or the claim never landed
// within `spins` attempts. A readback of 0 means "not landed yet", not "lost",
// so it retries -- treating it as a loss would leak the lock.
int fcapz_lock_claim(uintptr_t base, uint32_t token, uint32_t spins);

// 1 while `token` owns the lock. A hardware reset of the core and a force release
// clear the owner without telling it, so check before each step that changes the
// core (configure, arm), and stop if this returns 0. fcapz_ela_force_idle() does
// it itself, given the token.
int fcapz_lock_held(uintptr_t base, uint32_t token);

// Release a lock we hold. Reserved force keys and non-owner tokens are ignored.
void fcapz_lock_release(uintptr_t base, uint32_t token);

// Break the lock regardless of owner. REVOCATION, not safe takeover: the
// evicted owner may still have writes in flight and is never told.
void fcapz_lock_force_release(uintptr_t base);

#endif // FCAPZ_ELA_H
