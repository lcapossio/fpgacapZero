// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// MicroBlaze firmware for the Arty A7 fpgacapZero P2a/P2b demo: the CPU is a
// first-class ELA master. On each host request it runs a full capture on each of
// two ELAs over its AXI data bus -- configure -> force_idle -> arm -> wait for
// the completion INTERRUPT -> read samples -- then deposits the results into a
// shared mailbox the host reads back over JTAG.
//
// P2b (interrupt-driven): completion is signalled by the core's level irq_out
// through an axi_intc into the MicroBlaze Interrupt pin. The foreground waits on
// a volatile flag set by the ISR; it never polls the ELA's STATUS register. If
// the interrupt fails to arrive within a bounded spin the driver falls back to
// reading STATUS and REPORTS that (ERR_IRQ_TIMEOUT) rather than hiding it -- a
// silent fallback would let a broken interrupt path masquerade as a working one.
//
// Startup-arm (P2 acceptance criterion 2): core 1 is built with STARTUP_ARM=1,
// so it comes up already armed out of reset -- the hazardous precondition the
// force_idle-before-arm sequence exists to survive. Its STATUS is sampled at
// boot, before anything is configured, and published as BOOT_STATUS1 so the host
// can confirm the precondition genuinely existed rather than assume it.
//
// The ELAs are built with a free-running counter on probe_in (see the
// top-level), so a value-match trigger captures a contiguous counter run: with
// pretrig=2 / posttrig=3 the six samples are {V-2 .. V+3} mod 256, which the
// host verifies is contiguous and centred on the requested trigger value.

#include <stdint.h>

#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"
#include "fcapz_intc.h"
#include "fcapz_mb.h"

#define ELA_BASE   0x40000000u   // STARTUP_ARM=0
#define MB_BASE    0x40010000u
#define INTC_BASE  0x40020000u
#define ELA2_BASE  0x40030000u   // STARTUP_ARM=1 (boots already armed)

// INTC input bits, matching irq_concat In0/In1 in create_mb_bd.tcl.
#define IRQ_ELA0   (1u << 0)
#define IRQ_ELA1   (1u << 1)

// Must match the top-level ELA instance parameters.
#define ELA_DEPTH    16u
#define ELA_PRETRIG   2u
#define ELA_POSTTRIG  3u
#define SAMPLE_MASK   0xFFu   // SAMPLE_W = 8

// Bounded spin budgets (memory-mapped polls; generous, just anti-hang).
#define FORCE_IDLE_ATTEMPTS  3u

// P4: this CPU’s advisory-lock token, and how many claim attempts to spend.
// A claim readback of 0 means "not landed yet", so the retry budget must be
// more than 1 even though the CPU’s AXI writes complete in a few cycles.
#define MB_LOCK_TOKEN        0x43505530u   // "CPU0"
#define LOCK_CLAIM_SPINS     8u
#define FORCE_IDLE_SPINS     10000u
#define IRQ_WAIT_SPINS       2000000u

// ---- ISR state -------------------------------------------------------------
// Written by the ISR, read by the foreground: must be volatile or the compiler
// is entitled to hoist the wait loop's load out of the loop.
static volatile uint32_t g_irq_flags;   // per-core completion flags
static volatile uint32_t g_irq_count;   // ISR entries, published for the host

void fcapz_isr(void)
{
    uint32_t pending = fcapz_intc_pending(INTC_BASE);

    if (pending) {
        // Record which sources fired, then MASK them. irq_out is a level, so it
        // stays asserted until the capture state is cleared -- acknowledging
        // alone would re-enter this handler immediately and spin forever. The
        // foreground re-enables each source once it has cleared that core.
        g_irq_flags |= pending;
        fcapz_intc_disable(INTC_BASE, pending);
        fcapz_intc_ack(INTC_BASE, pending);
    }
    g_irq_count++;
}

// ---- per-core capture ------------------------------------------------------
typedef struct {
    uint32_t caplen;
    uint32_t caplen_raw;
    uint32_t status;
    uint32_t result;
} capture_result;

static void mb_wr(uint32_t off, uint32_t val)
{
    *(volatile uint32_t *)(MB_BASE + off) = val;
}

static uint32_t mb_rd(uint32_t off)
{
    return *(volatile uint32_t *)(MB_BASE + off);
}

// Wait for this core's completion interrupt. Returns 0 if the IRQ arrived,
// -1 on spin exhaustion (caller reports ERR_IRQ_TIMEOUT).
static int wait_for_irq(uint32_t irq_bit)
{
    for (uint32_t i = 0; i < IRQ_WAIT_SPINS; ++i) {
        if (g_irq_flags & irq_bit) {
            return 0;
        }
    }
    return -1;
}

static void run_capture(uintptr_t base, uint32_t irq_bit, uint32_t irq_cut,
                        uint32_t trig_value, uint32_t *samples, capture_result *out)
{
    out->result = 0u;
    out->status = 0u;
    out->caplen = 0u;
    out->caplen_raw = 0u;

    // P4: on a LOCK_EN=1 build, take the advisory lock for the WHOLE operation
    // before touching a single configuration register. A failed claim means
    // another client owns this core, so we abort -- configuring or arming
    // anyway is exactly the race the lock exists to prevent. On a LOCK_EN=0
    // build there is no lock and nothing changes.
    const int have_lock = fcapz_lock_supported(base);
    if (have_lock && fcapz_lock_claim(base, MB_LOCK_TOKEN, LOCK_CLAIM_SPINS) != 0) {
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }

    fcapz_ela_config cfg;

    cfg.pretrigger      = ELA_PRETRIG;
    cfg.posttrigger     = ELA_POSTTRIG;
    cfg.trig_mode       = FCAPZ_TRIG_VALUE_MATCH;
    cfg.trig_value      = trig_value & SAMPLE_MASK;
    cfg.trig_mask       = SAMPLE_MASK;
    cfg.channel         = 0u;
    cfg.decimation      = 0u;
    cfg.ext_trigger_mode = 0u;
    cfg.probe_sel       = 0u;
    cfg.trigger_holdoff = 0u;
    cfg.trigger_delay   = 0u;

    fcapz_ela_configure(base, &cfg);

    if (have_lock && !fcapz_lock_held(base, MB_LOCK_TOKEN)) {
        // A hardware reset cleared the owner: the core can be another client's
        // now. Nothing to release.
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }

    // Establish idle BEFORE arming. For core 1 this is the step that recovers a
    // core which powered up already armed (STARTUP_ARM=1).
    const int idle = fcapz_ela_force_idle(base, have_lock ? MB_LOCK_TOKEN : 0u,
                                          FORCE_IDLE_ATTEMPTS, FORCE_IDLE_SPINS);
    if (idle == FCAPZ_ELA_LOCK_LOST) {
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }
    if (idle != 0) {
        // ABORT. Arming a core that never reached idle captures a window we
        // cannot reason about, and the force_idle erratum means a "still busy"
        // answer here is the honest one -- previously this recorded the failure
        // and armed anyway, which published a result that looked like a capture.
        out->result |= FCAPZ_MB_ERR_FORCE_IDLE;
        out->status = fcapz_ela_status(base);
        if (have_lock) {
            fcapz_lock_release(base, MB_LOCK_TOKEN);
        }
        return;
    }

    if (have_lock && !fcapz_lock_held(base, MB_LOCK_TOKEN)) {
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }

    // force_idle has cleared irq_out. Clear any old pending bit and only
    // unmask the source when the host is running the normal IRQ test.
    g_irq_flags &= ~irq_bit;
    fcapz_intc_ack(INTC_BASE, irq_bit);
    if (!irq_cut) {
        fcapz_intc_enable(INTC_BASE, irq_bit);
    }

    // The generation the arm returns ties the readout to this capture.
    uint32_t gen;
    const int arm_failed = fcapz_ela_arm(base, &gen);

    if (wait_for_irq(irq_bit) != 0) {
        out->result |= FCAPZ_MB_ERR_IRQ_TIMEOUT;
        // Fall back to the STATUS register so the host still gets a diagnosis.
        if (fcapz_ela_wait_done(base, FORCE_IDLE_SPINS) != 0) {
            out->result |= FCAPZ_MB_ERR_WAIT_DONE;
        }
    }
    fcapz_intc_disable(INTC_BASE, irq_bit);

    out->status = fcapz_ela_status(base);

    // Publish CAPTURE_LEN exactly as it reads, before any fallback.
    // fcapz_ela_capture_len() substitutes the expected length when the register
    // is implausible, which keeps the readout bounded but would also let a dead
    // length register pass a test that only checks the filtered value.
    out->caplen_raw = fcapz_ela_raw_capture_len(base);
    if (out->caplen_raw == 0u || out->caplen_raw > ELA_DEPTH) {
        out->result |= FCAPZ_MB_ERR_CAPLEN;
    }

    out->caplen = fcapz_ela_capture_len(base, ELA_DEPTH,
                                        ELA_PRETRIG + ELA_POSTTRIG + 1u);
    if (out->caplen > ELA_DEPTH) {
        out->caplen = ELA_DEPTH;
    }
    if (arm_failed
        || fcapz_ela_read_samples(base, gen, samples, out->caplen, SAMPLE_MASK) != 0) {
        out->result |= FCAPZ_MB_ERR_READOUT;
        out->caplen = 0u;
    }

    // Release only now: the samples are ours until they are read out.
    if (have_lock) {
        fcapz_lock_release(base, MB_LOCK_TOKEN);
    }
}

static void publish(uint32_t core_off, uint32_t samples_off,
                    const capture_result *r, const uint32_t *samples)
{
    for (uint32_t i = 0; i < r->caplen; ++i) {
        mb_wr(samples_off + i * 4u, samples[i]);
    }
    mb_wr(core_off + FCAPZ_MB_OFF_CAPLEN_RAW, r->caplen_raw);
    mb_wr(core_off + FCAPZ_MB_OFF_CAPLEN,     r->caplen);
    mb_wr(core_off + FCAPZ_MB_OFF_STATUS,     r->status);
    mb_wr(core_off + FCAPZ_MB_OFF_RESULT,     r->result);
}

int main(void)
{
    uint32_t samples0[ELA_DEPTH];
    uint32_t samples1[ELA_DEPTH];

    // Sample core 1's STATUS FIRST, before anything is configured or cleared:
    // this is the only moment the STARTUP_ARM=1 power-up state is observable,
    // and it is what turns criterion 2 from an assertion into a measurement.
    uint32_t boot_status1 = fcapz_ela_status(ELA2_BASE);

    // Clear anything a previous run left behind, so a result the host reads can
    // only have come from this boot.
    mb_wr(FCAPZ_MB_READY, 0u);
    mb_wr(FCAPZ_MB_ACK, 0u);
    mb_wr(FCAPZ_MB_IRQ_COUNT, 0u);
    mb_wr(FCAPZ_MB_IRQ_CUT, 0u);
    for (uint32_t off = FCAPZ_MB_CORE0; off < FCAPZ_MB_CORE1 + 0x10u; off += 4u) {
        mb_wr(off, 0u);
    }
    for (uint32_t i = 0; i < ELA_DEPTH; ++i) {
        mb_wr(FCAPZ_MB_SAMPLES0 + i * 4u, 0u);
        mb_wr(FCAPZ_MB_SAMPLES1 + i * 4u, 0u);
    }

    mb_wr(FCAPZ_MB_BOOT_STATUS1, boot_status1);
    mb_wr(FCAPZ_MB_VERSION0, fcapz_ela_version(ELA_BASE));
    mb_wr(FCAPZ_MB_VERSION1, fcapz_ela_version(ELA2_BASE));

    g_irq_flags = 0u;
    g_irq_count = 0u;
    fcapz_intc_init(INTC_BASE);
    fcapz_mb_enable_interrupts();

    // Establish the request baseline BEFORE announcing readiness: a host that
    // waits for READY can then never have its first request swallowed as the
    // baseline.
    uint32_t last_req = mb_rd(FCAPZ_MB_REQ);
    mb_wr(FCAPZ_MB_READY, FCAPZ_MB_READY_MAGIC);

    for (;;) {
        uint32_t req = mb_rd(FCAPZ_MB_REQ);
        if (req == last_req) {
            continue;
        }

        uint32_t trig = mb_rd(FCAPZ_MB_TRIGVAL);
        uint32_t cut = mb_rd(FCAPZ_MB_IRQ_CUT);
        capture_result r0, r1;

        if (!fcapz_ela_present(ELA_BASE)) {
            r0.caplen = 0u; r0.caplen_raw = 0u; r0.status = 0u;
            r0.result = FCAPZ_MB_ERR_NO_CORE;
        } else {
            run_capture(ELA_BASE, IRQ_ELA0, cut, trig, samples0, &r0);
        }

        if (!fcapz_ela_present(ELA2_BASE)) {
            r1.caplen = 0u; r1.caplen_raw = 0u; r1.status = 0u;
            r1.result = FCAPZ_MB_ERR_NO_CORE;
        } else {
            run_capture(ELA2_BASE, IRQ_ELA1, cut, trig, samples1, &r1);
        }

        publish(FCAPZ_MB_CORE0, FCAPZ_MB_SAMPLES0, &r0, samples0);
        publish(FCAPZ_MB_CORE1, FCAPZ_MB_SAMPLES1, &r1, samples1);
        mb_wr(FCAPZ_MB_IRQ_COUNT, g_irq_count);
        mb_wr(FCAPZ_MB_ACK, req);   // publish last: signals results are valid
        last_req = req;
    }

    return 0;
}
