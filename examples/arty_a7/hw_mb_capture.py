# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Hardware test: the MicroBlaze drives two ELAs, the host watches.

Programs arty_a7_mb_ela_top.bit and then talks ONLY to the mailbox scratch slave
at 0x4001_0000.  The host never touches either ELA -- the on-chip CPU runs both
captures over its own AXI data bus:

    host: write TRIGVAL, write REQ=k  ->  spin until ACK==k  ->  read results
    cpu : per core: configure -> force_idle -> arm -> wait for completion IRQ
          -> read data window -> deposit samples in the mailbox -> ACK

What each core proves:

  core 0 @ 0x4000_0000  STARTUP_ARM=0 -- the ordinary path.
  core 1 @ 0x4003_0000  STARTUP_ARM=1 -- it arms ITSELF out of reset, so the
      driver has to recover a core it did not put into that state.  That is
      the "establish idle before arming" case.  BOOT_STATUS1 is core 1's STATUS sampled by the CPU
      before it configured anything, so we can confirm the hazardous precondition
      genuinely existed instead of assuming it.

The build is interrupt-driven: completion arrives as a level irq_out through an
axi_intc into the MicroBlaze Interrupt pin.  IRQ_COUNT (ISR entries) must advance
with every capture, and ERR_IRQ_TIMEOUT must stay clear -- together those stop a
silent fall-back to STATUS polling from passing as a working interrupt path.

This script also runs against the VexRiscv build (arty_a7_vex_ela_top), which
uses the identical address map and mailbox layout and is interrupt-driven the
same way: each ELA's irq_out drives a VexRiscv external interrupt line, and the
firmware's trap handler plays the MicroBlaze ISR.  The default checks apply
unchanged.

--irq-cut is the negative control for either CPU build. The host sets the
mailbox's IRQ_CUT word and the firmware leaves its completion sources masked.
Both captures must complete with correct samples through the STATUS fallback
and report ERR_IRQ_TIMEOUT, with IRQ_COUNT unchanged. The host clears
IRQ_CUT on exit. Use a MicroBlaze bitstream built with this firmware.

--polled is for firmware with no interrupt path at all, where IRQ_COUNT carries
polled completions: the check is unchanged, but the claim it supports is
weaker, and the messages say so.  No current bitstream needs it.

Because the probe is a free-running 8-bit counter in the (asynchronous) sample
domain, a value-match trigger must yield a contiguous run centred on the
requested value.  Walking the trigger value per iteration re-crosses the
config/arm CDC at many sample-clock phases.

Three things stop this passing vacuously, because the mailbox survives a board
reset and a matching-looking result may simply be an old one:

  * we wait for the CPU's READY word before issuing anything, so a request
    cannot be swallowed as the CPU's boot-time REQ baseline;
  * request ids are derived from the REQ actually in the mailbox, so we can
    never re-send an id the CPU has already consumed (which would leave ACK
    already matching and hand us the previous run's samples);
  * every field we later read is poisoned first, so a result the CPU did not
    write this iteration is detected instead of believed.

We also check CAPLEN_RAW -- the CAPTURE_LEN register unfiltered -- because the
driver substitutes the expected length when that register looks implausible,
which would otherwise let a dead length register pass this test.

Usage (Arty connected, Vivado/xsdb on PATH):
    python examples/arty_a7/hw_mb_capture.py
    python examples/arty_a7/hw_mb_capture.py --iterations 50
    python examples/arty_a7/hw_mb_capture.py --irq-cut
    python examples/arty_a7/hw_mb_capture.py \
        --bitfile examples/arty_a7/arty_a7_vex_ela_top.bit --irq-cut
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_EXAMPLE_DIR = Path(__file__).resolve().parent
_ROOT = _EXAMPLE_DIR.parents[1]
# Use the in-repo fcapz, not any stale site-packages install.
sys.path.insert(0, str(_ROOT / "host"))

from fcapz.ejtagaxi import EjtagAxiController  # noqa: E402
from fcapz.transport import XilinxHwServerTransport  # noqa: E402

FPGA = "xc7a100t"
PORT = 3121

MB_BASE = 0x4001_0000

# Mailbox layout -- mirrors examples/common/fcapz_fw/fcapz_mb.h.
MB_REQ, MB_ACK, MB_TRIGVAL = 0x00, 0x04, 0x08
MB_VERSION0, MB_READY, MB_VERSION1 = 0x0C, 0x10, 0x14
MB_IRQ_COUNT, MB_BOOT_STATUS1 = 0x18, 0x1C
MB_IRQ_CUT = 0x40
MB_CORE0, MB_CORE1 = 0x20, 0x30
OFF_CAPLEN, OFF_CAPLEN_RAW, OFF_STATUS, OFF_RESULT = 0x00, 0x04, 0x08, 0x0C
MB_SAMPLES0, MB_SAMPLES1 = 0x80, 0xC0
READY_MAGIC = 0xFCA2_0A01

ERR_NAMES = {0x1: "force_idle", 0x2: "wait_done", 0x4: "no_core",
             0x8: "caplen", 0x10: "irq_timeout", 0x20: "lock_lost",
             0x40: "readout"}

# Must match the firmware's ELA_* defines and the top-level ELA parameters.
SAMPLE_W, DEPTH, PRETRIG, POSTTRIG = 8, 16, 2, 3
CAP_LEN = PRETRIG + POSTTRIG + 1
STATUS_ARMED, STATUS_TRIGGERED, STATUS_DONE = 0x1, 0x2, 0x4
ERR_IRQ_TIMEOUT = 0x10

CORES = (
    ("core0 (STARTUP_ARM=0)", MB_CORE0, MB_SAMPLES0),
    ("core1 (STARTUP_ARM=1)", MB_CORE1, MB_SAMPLES1),
)


def _counter_name(args):
    """What the mailbox's IRQ_COUNT word actually holds on this build."""
    return "COMPLETIONS" if args.polled else "IRQ_COUNT"


def _err_str(result: int) -> str:
    bits = [n for b, n in ERR_NAMES.items() if result & b]
    unnamed = result & ~sum(ERR_NAMES)
    if unnamed or not bits:
        bits.append(f"0x{unnamed:08X}")
    return "|".join(bits)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bitfile", default=str(_EXAMPLE_DIR / "arty_a7_mb_ela_top.bit"))
    ap.add_argument("--no-program", action="store_true",
                    help="assume the board is already configured")
    how = ap.add_mutually_exclusive_group()
    how.add_argument("--polled", action="store_true",
                     help="target firmware polls for completion instead of "
                          "taking an interrupt: IRQ_COUNT carries polled "
                          "completions, so do not report it as evidence of a "
                          "live interrupt path (no current bitstream needs this)")
    how.add_argument("--irq-cut", action="store_true",
                     help="negative control: ask the firmware "
                          "to keep its interrupt lines masked, and require every "
                          "capture to complete but report ERR_IRQ_TIMEOUT with "
                          "IRQ_COUNT not advancing")
    ap.add_argument("--iterations", type=int, default=10,
                    help="capture requests at walking trigger values")
    ap.add_argument("--timeout", type=float, default=10.0,
                    help="seconds to wait for the CPU to ACK one request")
    args = ap.parse_args()

    bitfile = None if args.no_program else str(Path(args.bitfile).resolve())
    if bitfile and not Path(bitfile).exists():
        print(f"FAIL: bitfile not found: {bitfile}")
        return 1

    print(f"[hw] programming + connecting ({FPGA})"
          + (f" with {bitfile}" if bitfile else " (no reprogram)"))
    transport = XilinxHwServerTransport(port=PORT, fpga_name=FPGA, bitfile=bitfile)
    ctrl = EjtagAxiController(transport, chain=4)

    failures: list[str] = []
    try:
        ctrl.connect()

        # Wait for the CPU to announce that it has sampled its REQ baseline.
        # Without this, a request issued while the CPU is still booting becomes
        # the baseline and is silently never processed.
        deadline = time.time() + args.timeout
        while ctrl.axi_read(MB_BASE + MB_READY) != READY_MAGIC:
            if time.time() > deadline:
                failures.append(f"CPU never published READY=0x{READY_MAGIC:08X} "
                                f"within {args.timeout}s -- firmware not running?")
                return _report(failures)

        # Both cores' VERSION, read by the CPU over its own data bus.
        # VERSION layout is {major[7:0], minor[7:0], core_id[15:0]} (analyzer.py).
        for name, off in (("core0", MB_VERSION0), ("core1", MB_VERSION1)):
            version = ctrl.axi_read(MB_BASE + off)
            core_id = version & 0xFFFF
            print(f"[hw] cpu-reported {name} VERSION=0x{version:08X} "
                  f"(core_id=0x{core_id:04X} "
                  f"v{(version >> 24) & 0xFF}.{(version >> 16) & 0xFF})")
            if core_id != 0x4C41:
                failures.append(f"{name}: core_id 0x{core_id:04X} != 0x4C41 ('LA')")
        if failures:
            return _report(failures)

        # --- the startup-arm precondition actually existed ---
        boot_status1 = ctrl.axi_read(MB_BASE + MB_BOOT_STATUS1)
        print(f"[hw] core1 STATUS at boot (before any configure) = "
              f"0x{boot_status1:08X}")
        # The hazard is a core sitting ARMED AND WAITING
        # when the driver arrives -- not merely a core that is non-idle.  A core
        # found in DONE is the same state class every ordinary request already
        # starts from, so accepting DONE here would make this check vacuous.
        # ELA1 is built DEFAULT_TRIG_EXT=2 with trigger_in tied low precisely so
        # its startup capture can never trigger; require exactly that.
        if not (boot_status1 & STATUS_ARMED):
            failures.append(
                f"core1 boot STATUS=0x{boot_status1:08X} has no ARMED bit -- the "
                "startup capture did not stay armed, so this run does NOT "
                "demonstrate recovery of an armed-and-waiting core")
            return _report(failures)
        if boot_status1 & (STATUS_TRIGGERED | STATUS_DONE):
            failures.append(
                f"core1 boot STATUS=0x{boot_status1:08X} shows TRIGGERED/DONE -- "
                "the startup capture ran to completion instead of waiting, which "
                "is the weaker precondition ordinary requests already cover")
            return _report(failures)
        print("[hw] -> core1 came up ARMED AND WAITING (never triggered), so "
              "force_idle-before-arm has the real precondition to recover from")

        if args.irq_cut:
            ctrl.axi_write(MB_BASE + MB_IRQ_CUT, 1)
            if ctrl.axi_read(MB_BASE + MB_IRQ_CUT) != 1:
                failures.append("IRQ_CUT did not read back as 1")
                return _report(failures)
            print("[hw] negative control: IRQ_CUT=1, the firmware will leave its "
                  "interrupt lines masked")
        expected_result = ERR_IRQ_TIMEOUT if args.irq_cut else 0

        mask = (1 << min(SAMPLE_W, 32)) - 1
        iters = max(1, args.iterations)
        passes = 0

        # Derive request ids from the REQ the CPU is actually baselined on, not
        # from a fixed 1. The mailbox survives a board reset, so restarting at a
        # fixed id can re-send one the CPU already consumed -- it would then not
        # capture at all and we would read the PREVIOUS run's ACK and samples and
        # believe them.
        req_base = (ctrl.axi_read(MB_BASE + MB_REQ) + 1) & 0xFFFF_FFFF
        # IRQ_COUNT is cumulative ISR entries since boot, so what proves the
        # interrupt path is live is that it ADVANCES by at least one per core per
        # request -- a merely non-zero count would keep passing forever after a
        # single early interrupt.
        irq_prev = ctrl.axi_read(MB_BASE + MB_IRQ_COUNT)

        for i in range(iters):
            req = (req_base + i) & 0xFFFF_FFFF
            value = (0x40 + i * 7) & mask   # walk the trigger phase

            # Invalidate every field we are about to read back, so a result the
            # CPU did not write this iteration cannot be mistaken for one it did.
            ctrl.axi_write(MB_BASE + MB_ACK, ~req & 0xFFFF_FFFF)
            ctrl.axi_write(MB_BASE + MB_IRQ_COUNT, 0)
            for _, core_off, samples_off in CORES:
                ctrl.axi_write(MB_BASE + core_off + OFF_CAPLEN, 0)
                ctrl.axi_write(MB_BASE + core_off + OFF_CAPLEN_RAW, 0)
                ctrl.axi_write(MB_BASE + core_off + OFF_STATUS, 0)
                ctrl.axi_write(MB_BASE + core_off + OFF_RESULT, 0xFFFF_FFFF)
                for j in range(DEPTH):
                    ctrl.axi_write(MB_BASE + samples_off + 4 * j, 0xDEAD_0000 | j)

            ctrl.axi_write(MB_BASE + MB_TRIGVAL, value)
            ctrl.axi_write(MB_BASE + MB_REQ, req)

            deadline = time.time() + args.timeout
            timed_out = False
            while ctrl.axi_read(MB_BASE + MB_ACK) != req:
                if time.time() > deadline:
                    failures.append(f"iter {i} (value=0x{value:02X}): CPU did not ACK "
                                    f"request {req} within {args.timeout}s")
                    timed_out = True
                    break
            if timed_out:
                break

            expected = [((value - PRETRIG + j) & mask) for j in range(CAP_LEN)]
            bad = False
            for name, core_off, samples_off in CORES:
                result = ctrl.axi_read(MB_BASE + core_off + OFF_RESULT)
                status = ctrl.axi_read(MB_BASE + core_off + OFF_STATUS)
                cap_len = ctrl.axi_read(MB_BASE + core_off + OFF_CAPLEN)
                cap_raw = ctrl.axi_read(MB_BASE + core_off + OFF_CAPLEN_RAW)
                n = min(cap_len, DEPTH) if cap_len else 0
                raw = ctrl.read_block(MB_BASE + samples_off, n) if n else []
                # Not masked: the firmware stores masked samples, and the
                # poison written above must not pass for one.
                samples = list(raw)

                if result != expected_result:
                    want = (f" (expected {_err_str(expected_result)}: the "
                            "interrupt was cut)" if args.irq_cut else "")
                    failures.append(f"iter {i} {name} (value=0x{value:02X}): CPU "
                                    f"driver result {_err_str(result) if result else '0'}"
                                    f"{want} (STATUS=0x{status:08X})")
                    bad = True
                elif not (status & STATUS_DONE):
                    failures.append(f"iter {i} {name} (value=0x{value:02X}): "
                                    f"STATUS=0x{status:08X} has no DONE")
                    bad = True
                elif cap_raw != CAP_LEN:
                    # Check the unfiltered register, not just the driver's value:
                    # the driver substitutes the expected length when CAPTURE_LEN
                    # is implausible, which would otherwise let a dead length
                    # register pass this test.
                    failures.append(f"iter {i} {name} (value=0x{value:02X}): raw "
                                    f"CAPTURE_LEN register = {cap_raw}, "
                                    f"expected {CAP_LEN}")
                    bad = True
                elif cap_len != CAP_LEN or samples != expected:
                    failures.append(
                        f"iter {i} {name} (value=0x{value:02X}): cap_len={cap_len} "
                        f"(expected {CAP_LEN}) samples={[hex(s) for s in samples]} "
                        f"expected={[hex(s) for s in expected]}")
                    bad = True
                if bad:
                    break

            # One completion event per core per request is the minimum. On the
            # interrupt-driven build these are ISR entries, and because the
            # firmware's STATUS fallback would still produce correct samples if
            # the interrupt path were dead, the counter is what actually
            # distinguishes it from polling. On the polled build (--polled) the
            # same counter is observed completions: it still rules out a driver
            # that published stale fields without seeing a capture finish, but
            # it says nothing about interrupts, so the diagnosis is worded for
            # whichever build is in front of us rather than asserting the
            # stronger claim on both.
            irq_now = ctrl.axi_read(MB_BASE + MB_IRQ_COUNT)
            if not bad and args.irq_cut and irq_now != irq_prev:
                failures.append(
                    f"iter {i}: IRQ_COUNT advanced by {irq_now - irq_prev} with "
                    "every interrupt line masked -- something other than the "
                    "completion interrupt is being counted")
                bad = True
            elif not bad and not args.irq_cut and irq_now - irq_prev < len(CORES):
                why = ("completions were not counted -- the driver published "
                       "results without observing a capture finish"
                       if args.polled else
                       "completions were not interrupt-driven")
                failures.append(
                    f"iter {i}: {_counter_name(args)} advanced by "
                    f"{irq_now - irq_prev} (expected >= {len(CORES)}, one per "
                    f"core) -- {why}")
                bad = True
            irq_prev = irq_now

            if bad:
                break
            passes += 1

        print(f"[hw] cpu-driven captures verified: {passes}/{iters} on each of "
              f"{len(CORES)} cores (pre={PRETRIG} post={POSTTRIG}, walking trigger "
              f"value, axi_clk 100MHz vs sample_clk ~76.9MHz)")
        if args.polled:
            print(f"[hw] completions observed: {irq_prev} polled completions "
                  f"total, advancing by >= {len(CORES)} per request "
                  f"(this build has no interrupt path)")
        elif args.irq_cut:
            print(f"[hw] interrupt cut: every capture completed and reported "
                  f"ERR_IRQ_TIMEOUT; IRQ_COUNT held at {irq_prev}")
        else:
            print(f"[hw] completion interrupts serviced: {irq_prev} ISR entries "
                  f"total, advancing by >= {len(CORES)} per request")
    finally:
        if args.irq_cut:
            # Never leave the control armed: the next session would see its
            # interrupts silently off. (The firmware also clears it at boot.)
            try:
                ctrl.axi_write(MB_BASE + MB_IRQ_CUT, 0)
            except Exception as exc:  # noqa: BLE001
                print(f"[hw] warning: could not clear IRQ_CUT: {exc}")
        try:
            ctrl.close()
        except Exception as exc:  # noqa: BLE001
            print(f"[hw] warning: close failed: {exc}")

    return _report(failures, args.polled, args.irq_cut)


def _report(failures: list[str], polled: bool = False, irq_cut: bool = False) -> int:
    if failures:
        print("\nRESULT: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    # Name what was actually demonstrated. The CPU identity is not probed here,
    # so the pass line says "the on-chip CPU" rather than naming MicroBlaze on a
    # run that may have been against the VexRiscv bitstream.
    if irq_cut:
        print("\nRESULT: PASS  (negative control: with the interrupt lines masked "
              "every capture still completed but reported ERR_IRQ_TIMEOUT, so "
              "completion normally arrives by interrupt)")
        return 0
    how = "polling for completion" if polled else "interrupt-driven"
    print(f"\nRESULT: PASS  (the on-chip CPU drove both ELAs end-to-end, "
          f"{how}; host only read the mailbox)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
