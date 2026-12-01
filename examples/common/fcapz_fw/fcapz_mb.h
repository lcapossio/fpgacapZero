// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// CPU <-> host mailbox layout for the P2a/P2b MicroBlaze ELA demo.
//
// The mailbox is a small scratch slave on the shared AXI bus, reachable by BOTH
// the CPU (M_AXI_DP) and the host (EJTAG-AXI bridge). The CPU proves it drove a
// capture by depositing the samples it read here; the host reads them back over
// JTAG and checks them against the known probe stimulus. Byte offsets from the
// mailbox base.
//
// TWO cores are exercised:
//   core 0 @ ELA_BASE   - STARTUP_ARM=0, the ordinary case
//   core 1 @ ELA2_BASE  - STARTUP_ARM=1, i.e. it comes up ALREADY ARMED out of
//                         reset. This is what makes P2 acceptance criterion 2
//                         ("the driver establishes idle before arming") a
//                         demonstrated property instead of an asserted one:
//                         BOOT_STATUS1 records core 1's STATUS sampled before
//                         the CPU configures anything, so the host can confirm
//                         the hazardous precondition actually existed.
//
// Handshake: the host writes a NEW id to REQ; the CPU runs one capture per core
// and echoes that id to ACK when every result is valid. So the host does:
// write REQ=k -> spin until ACK==k -> read results. TRIGVAL lets the host walk
// the trigger value per iteration for CDC stress (as hw_axil_smoke does).
//
// Two rules make that handshake a real proof rather than a coincidence:
//
//   1. READY. The CPU samples REQ once at boot to establish its baseline, and
//      only then publishes READY=READY_MAGIC. A host that waits for READY cannot
//      race the baseline -- without it, a request issued during boot becomes the
//      baseline and is silently never processed.
//   2. The id must differ from the CURRENT REQ, not merely from zero. The mailbox
//      keeps its contents across a board reset, so a host that always restarts at
//      REQ=1 can re-send an id the CPU already consumed; it would then read the
//      PREVIOUS run's ACK and samples and accept them as fresh. The host derives
//      its ids from the REQ it reads back and invalidates the result fields
//      before each request, so a stale result is detected rather than believed.

#ifndef FCAPZ_MB_H
#define FCAPZ_MB_H

#define FCAPZ_MB_REQ       0x00u // host -> cpu : request id (capture when changed)
#define FCAPZ_MB_ACK       0x04u // cpu -> host : completed request id
#define FCAPZ_MB_TRIGVAL   0x08u // host -> cpu : trigger value for this capture
#define FCAPZ_MB_VERSION0  0x0Cu // cpu -> host : core 0 VERSION register
#define FCAPZ_MB_READY     0x10u // cpu -> host : READY_MAGIC once the CPU is live
#define FCAPZ_MB_VERSION1  0x14u // cpu -> host : core 1 VERSION register
// Number of times the ISR has run. The captures are interrupt-driven, so this
// must advance with every capture -- it is the host's evidence that P2b is
// genuinely IRQ-driven and not silently falling back to polling.
#define FCAPZ_MB_IRQ_COUNT 0x18u // cpu -> host : ISR entry count
// Core 1's STATUS sampled at boot, BEFORE any configure/force_idle. Non-zero
// (busy) is the proof that STARTUP_ARM=1 really did leave it armed.
#define FCAPZ_MB_BOOT_STATUS1 0x1Cu

// Host -> CPU: non-zero asks the firmware to leave its completion interrupt
// lines MASKED for the next request -- the negative control, for a CPU whose
// interrupt enable the host cannot reach over the bus. The VexRiscv firmware
// honours it and clears it at boot; the MicroBlaze firmware ignores it, since
// its host cuts the interrupt in hardware by clearing the INTC's MER.ME.
#define FCAPZ_MB_IRQ_CUT   0x40u

// Per-core result blocks (16 bytes each).
#define FCAPZ_MB_CORE0     0x20u
#define FCAPZ_MB_CORE1     0x30u
#define FCAPZ_MB_OFF_CAPLEN     0x00u
#define FCAPZ_MB_OFF_CAPLEN_RAW 0x04u
#define FCAPZ_MB_OFF_STATUS     0x08u
#define FCAPZ_MB_OFF_RESULT     0x0Cu

// Sample windows: one 32-bit word per sample, 16 words reserved per core.
#define FCAPZ_MB_SAMPLES0  0x80u
#define FCAPZ_MB_SAMPLES1  0xC0u

// Published to READY after the CPU has sampled its REQ baseline.
#define FCAPZ_MB_READY_MAGIC  0xFCA20A01u

// Driver error bits reported in a core's RESULT word.
#define FCAPZ_MB_ERR_FORCE_IDLE  (1u << 0)
#define FCAPZ_MB_ERR_WAIT_DONE   (1u << 1)
#define FCAPZ_MB_ERR_NO_CORE     (1u << 2)
// CAPTURE_LEN read back as 0 or > DEPTH. The driver falls back to the expected
// length so the readout stays bounded, but that fallback would otherwise make a
// dead length register indistinguishable from a good one -- so it is reported,
// and CAPLEN_RAW carries the unfiltered value for the host to check.
#define FCAPZ_MB_ERR_CAPLEN      (1u << 3)
// The capture completed but no interrupt arrived within the spin budget, so the
// driver fell back to reading STATUS. Reported rather than hidden: a silent
// fallback would let a broken interrupt path pass as if P2b worked.
#define FCAPZ_MB_ERR_IRQ_TIMEOUT (1u << 4)

// P4: the CPU could not take the advisory lock, so another client owns the
// core. The capture is ABORTED -- nothing is configured and nothing is armed.
#define FCAPZ_MB_ERR_LOCK_LOST   (1u << 5)
// The register window could not serve the captured samples.
#define FCAPZ_MB_ERR_READOUT     (1u << 6)

#endif // FCAPZ_MB_H
