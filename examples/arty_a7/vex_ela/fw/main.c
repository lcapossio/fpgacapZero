// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// VexRiscv firmware for the Arty A7 fpgacapZero ELA example: a second, fully
// vendor-neutral CPU running the SAME capture contract the MicroBlaze build
// runs. On each host request it drives a full capture on each of two ELAs over
// its AXI data bus -- claim the lock -> configure -> force_idle -> arm -> wait
// for the completion interrupt -> read samples -> release -- then deposits the
// results in a shared mailbox the host reads back over JTAG.
//
// The mailbox layout, the register map (ELA0 @0x4000_0000, mailbox @0x4001_0000,
// ELA1 @0x4003_0000), the error bits and the advisory-lock token are
// BYTE-FOR-BYTE those of the MicroBlaze build, so the same host tests run
// against either bitstream. That is the point: it shows the ELA's CPU contract
// is a property of the core, not of one vendor's soft CPU.
//
// INTERRUPT-DRIVEN, as the MicroBlaze build is. Each core's level irq_out
// drives one VexRiscv machine external interrupt line (ELA0 = line 0, ELA1 =
// line 1, the MicroBlaze INTC's In0/In1). The axi_intc's per-line enable and
// pending registers are the core's own CSRs here -- 0xBC0 (mask) and 0xFC0
// (masked pending) -- so the handler below is the MicroBlaze ISR with INTC
// accesses replaced by CSR accesses:
//
//   * FCAPZ_MB_IRQ_COUNT counts INTERRUPT ENTRIES to the handler, and must
//     advance once per core per request: the host's evidence that completion
//     really arrives by interrupt.
//   * A completion that does not interrupt within the spin budget falls back to
//     STATUS and is REPORTED as FCAPZ_MB_ERR_IRQ_TIMEOUT, never hidden -- a
//     silent fallback would let a broken interrupt path pass for a working one.
//
// The negative control uses the same IRQ_CUT mailbox word as MicroBlaze.
// When it is set, the firmware leaves both completion sources masked.
// Both captures should complete via the STATUS fallback and report
// ERR_IRQ_TIMEOUT without advancing IRQ_COUNT.
//
// Everything else is the MicroBlaze contract unchanged, including the two
// properties the example exists to measure:
//
//   * Startup-arm: core 1 is built with STARTUP_ARM=1 and DEFAULT_TRIG_EXT=2,
//     so it comes up ARMED and unable to ever trigger -- the hazardous
//     precondition the force_idle-before-arm sequence exists to survive. Its
//     STATUS is sampled at boot, before anything is configured, and published
//     as BOOT_STATUS1 so the host can confirm the precondition really existed.
//   * Advisory lock: core 0 is LOCK_EN=1, so this CPU and the JTAG host
//     contend for one core. A failed claim ABORTS the capture (ERR_LOCK_LOST)
//     rather than configuring anyway, which is the race the lock prevents.
//
// The ELAs are fed a free-running 8-bit counter on probe_in, so a value-match
// trigger captures a contiguous counter run: with pretrig=2 / posttrig=3 the
// six samples are {V-2 .. V+3} mod 256, which the host verifies.

#include <stdint.h>

#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"
#include "fcapz_mb.h"

#define ELA_BASE   0x40000000u   // STARTUP_ARM=0, LOCK_EN=1
#define MB_BASE    0x40010000u
#define ELA2_BASE  0x40030000u   // STARTUP_ARM=1 (boots armed), LOCK_EN=0
// 0x4002_0000 is the MicroBlaze build's axi_intc slot. This design needs no
// interrupt controller on the bus (the CSRs below do its job), so the demux
// decodes that select to DECERR -- the hole is kept rather than re-used, so the
// two address maps stay comparable.

// Interrupt lines, matching the top's {30'b0, ela2_irq, ela_irq}.
#define IRQ_ELA0   (1u << 0)
#define IRQ_ELA1   (1u << 1)

// Must match the top-level ELA instance parameters.
#define ELA_DEPTH    16u
#define ELA_PRETRIG   2u
#define ELA_POSTTRIG  3u
#define SAMPLE_MASK   0xFFu   // SAMPLE_W = 8

// Bounded spin budgets (memory-mapped polls; generous, just anti-hang).
#define FORCE_IDLE_ATTEMPTS  3u
#define FORCE_IDLE_SPINS     10000u
// The interrupt wait spins on a flag in on-chip RAM, so each spin costs a few
// cycles, not an AXI round trip. Same budget as the MicroBlaze build.
// Fallback STATUS poll after an interrupt timeout: every spin there IS an AXI
// read, so that one is pure anti-hang margin, not a tuned timeout. Both can be
// overridden at build time, which the RTL simulation does so its negative
// control does not spend millions of simulated spins timing out.
#ifndef IRQ_WAIT_SPINS
#define IRQ_WAIT_SPINS       2000000u
#endif
#ifndef WAIT_DONE_SPINS
#define WAIT_DONE_SPINS      200000u
#endif

// This CPU's advisory-lock token. Kept identical to the MicroBlaze build's so
// hw_lock_contention.py's expectations hold against either bitstream. A claim
// readback of 0 means "not landed yet", so the retry budget must exceed 1.
#define CPU_LOCK_TOKEN       0x43505530u   // "CPU0"
#define LOCK_CLAIM_SPINS     8u

// ---- interrupt CSRs ----------------------------------------------------------
// VexRiscv (LiteX build): 0xBC0 is the per-line mask, 0xFC0 reads the lines
// that are both asserted and unmasked. csrs/csrc are single atomic
// read-modify-writes, so the handler and the foreground can both change the
// mask without losing each other's update.
#define MSTATUS_MIE  (1u << 3)
#define MIE_MEIE     (1u << 11)
#define MCAUSE_IRQ   (1u << 31)

static inline uint32_t irq_pending(void)
{
    uint32_t v;
    __asm__ volatile ("csrr %0, 0xFC0" : "=r"(v));
    return v;
}

static inline void irq_unmask(uint32_t bits)
{
    __asm__ volatile ("csrs 0xBC0, %0" :: "r"(bits));
}

static inline void irq_mask(uint32_t bits)
{
    __asm__ volatile ("csrc 0xBC0, %0" :: "r"(bits));
}

// ---- ISR state ---------------------------------------------------------------
// Written by the handler, read by the foreground: must be volatile or the
// compiler is entitled to hoist the wait loop's load out of the loop.
static volatile uint32_t g_irq_flags;   // per-core completion flags
static volatile uint32_t g_irq_count;   // interrupt entries, published for the host

// Machine trap entry (mtvec, direct mode). The interrupt attribute makes GCC
// save every register it uses and return with mret. Only external interrupts
// are ever enabled, so any other cause is an exception -- a firmware fault --
// and it parks here: returning would re-execute the faulting instruction, and
// the host sees the missing ACK as an honest failure rather than a wrong answer.
__attribute__((interrupt("machine"), aligned(4)))
static void trap_handler(void)
{
    uint32_t mcause;
    __asm__ volatile ("csrr %0, mcause" : "=r"(mcause));
    if (!(mcause & MCAUSE_IRQ)) {
        for (;;) {
        }
    }

    uint32_t pending = irq_pending();
    if (pending) {
        // Record which sources fired, then MASK them. irq_out is a level, so it
        // stays asserted until the capture state is cleared -- returning with
        // the line unmasked would re-enter this handler immediately and spin
        // forever. The foreground unmasks each line once it has cleared that
        // core.
        g_irq_flags |= pending;
        irq_mask(pending);
    }
    g_irq_count++;
}

static void irq_init(void)
{
    __asm__ volatile ("csrw mtvec, %0" :: "r"((uint32_t)(uintptr_t)&trap_handler));
    __asm__ volatile ("csrw 0xBC0, zero");        // every line masked
    __asm__ volatile ("csrs mie, %0" :: "r"(MIE_MEIE));
    __asm__ volatile ("csrs mstatus, %0" :: "r"(MSTATUS_MIE));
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

// Wait for this core's completion interrupt. Returns 0 if it arrived, -1 on
// spin exhaustion (caller reports ERR_IRQ_TIMEOUT). Reads only the ISR's flag,
// never the core: that is what makes the negative control meaningful.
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
                        uint32_t trig_value, uint32_t *samples,
                        capture_result *out)
{
    out->result = 0u;
    out->status = 0u;
    out->caplen = 0u;
    out->caplen_raw = 0u;

    // On a LOCK_EN=1 build, take the advisory lock for the WHOLE operation
    // before touching a single configuration register. A failed claim means
    // another client owns this core, so we abort -- configuring or arming
    // anyway is exactly the race the lock exists to prevent. On a LOCK_EN=0
    // build there is no lock and nothing changes.
    const int have_lock = fcapz_lock_supported(base);
    if (have_lock && fcapz_lock_claim(base, CPU_LOCK_TOKEN, LOCK_CLAIM_SPINS) != 0) {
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

    if (have_lock && !fcapz_lock_held(base, CPU_LOCK_TOKEN)) {
        // A hardware reset cleared the owner: the core can be another client's
        // now. Nothing to release.
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }

    // Establish idle BEFORE arming. For core 1 this is the step that recovers
    // a core which powered up already armed (STARTUP_ARM=1).
    const int idle = fcapz_ela_force_idle(base, have_lock ? CPU_LOCK_TOKEN : 0u,
                                          FORCE_IDLE_ATTEMPTS, FORCE_IDLE_SPINS);
    if (idle == FCAPZ_ELA_LOCK_LOST) {
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }
    if (idle != 0) {
        // ABORT. Arming a core that never reached idle captures a window we
        // cannot reason about, and a "still busy" answer here is the honest
        // one -- recording the failure and arming anyway would publish a
        // result that merely looked like a capture.
        out->result |= FCAPZ_MB_ERR_FORCE_IDLE;
        out->status = fcapz_ela_status(base);
        if (have_lock) {
            fcapz_lock_release(base, CPU_LOCK_TOKEN);
        }
        return;
    }

    if (have_lock && !fcapz_lock_held(base, CPU_LOCK_TOKEN)) {
        out->result |= FCAPZ_MB_ERR_LOCK_LOST;
        return;
    }

    // Arm with the completion interrupt unmasked. force_idle has cleared the
    // capture state, so irq_out is low and the line cannot fire spuriously
    // before the new capture completes. The line is still masked here (the
    // handler masked it last time), so clearing the flag cannot race the ISR.
    g_irq_flags &= ~irq_bit;
    if (!irq_cut) {
        irq_unmask(irq_bit);
    }

    // The generation the arm returns ties the readout to this capture.
    uint32_t gen;
    const int arm_failed = fcapz_ela_arm(base, &gen);

    if (wait_for_irq(irq_bit) != 0) {
        out->result |= FCAPZ_MB_ERR_IRQ_TIMEOUT;
        // Fall back to the STATUS register so the host still gets a diagnosis.
        if (fcapz_ela_wait_done(base, WAIT_DONE_SPINS) != 0) {
            out->result |= FCAPZ_MB_ERR_WAIT_DONE;
        }
    }
    irq_mask(irq_bit);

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
        fcapz_lock_release(base, CPU_LOCK_TOKEN);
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
    // and it is what turns the startup-arm criterion from an assertion into a
    // measurement.
    uint32_t boot_status1 = fcapz_ela_status(ELA2_BASE);

    // Clear anything a previous run left behind, so a result the host reads can
    // only have come from this boot. That includes IRQ_CUT: the mailbox keeps
    // its contents across a board reset, and a negative control left set by a
    // previous session must not silently turn this one's interrupts off.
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
    irq_init();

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
