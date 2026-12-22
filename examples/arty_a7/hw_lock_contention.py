#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""P4 delivery 3: the JTAG host and the MicroBlaze contend for one ELA, on silicon.

Everything else about the seam lock has only ever run in simulation. This is the
hardware test, and it needs two live masters on one core -- which this design
already has: create_mb_bd.tcl gives the interconnect NUM_SI=2 and maps every
slave into both microblaze_0/Data and M_EJTAG, so the host reaches ELA0's
register file over the EJTAG bridge at exactly the same addresses the CPU uses.

ELA0 (0x4000_0000) is built with LOCK_EN=1; ELA1 (0x4003_0000) with LOCK_EN=0.
One bitstream therefore shows both the contended core and an unaffected
neighbour, which is what distinguishes "the lock blocked the CPU" from "the CPU
wedged".

Sequence:

  1. Read CAPS on both cores. ELA0 must announce the lock, ELA1 must not --
     otherwise the firmware's fcapz_lock_supported() check is not being
     exercised and the whole test is vacuous.
  2. The host claims ELA0 and writes a sentinel into its TRIG_VALUE.
  3. The host asks the CPU for a capture.
  4. Expect: CORE0 RESULT has ERR_LOCK_LOST, CORE1 RESULT is 0, and -- the check
     that actually matters -- ELA0's TRIG_VALUE is STILL the sentinel. A CPU that
     merely *reported* a loss while writing configuration anyway would pass a
     result-code check and fail this one.
  5. The host releases; the next request must succeed on both cores, and the
     lock must end up free because the CPU released it.

The lock is advisory, so this proves cooperation, not exclusion: the CPU is
stopped because its firmware honours the protocol. Nothing in the hardware would
stop a driver that ignored it.

Usage (board connected, bitstream already programmed by hw_mb_capture.py or
passed here with --bitfile):

    python examples/arty_a7/hw_lock_contention.py
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "host"))

from fcapz.ejtagaxi import EjtagAxiController          # noqa: E402
from fcapz.transport import XilinxHwServerTransport    # noqa: E402

ELA0 = 0x4000_0000
ELA1 = 0x4003_0000
MB = 0x4001_0000

REQ, ACK, TRIGVAL, READY = 0x00, 0x04, 0x08, 0x10
CORE0, CORE1 = 0x20, 0x30
OFF_STATUS, OFF_RESULT = 0x08, 0x0C
READY_MAGIC = 0xFCA2_0A01

ADDR_TRIG_VALUE = 0x24
# The lock's registers are the last three words of the ELA aperture; a
# LOCK_EN=1 build announces itself with COMPARE_CAPS bit 31.
ADDR_COMPARE_CAPS = 0xE0
COMPARE_CAPS_SEAM_LOCK = 1 << 31
ADDR_LOCK_CAPS = 0xFFF4
ADDR_LOCK = 0xFFF8
ADDR_LOCK_REL = 0xFFFC
CAPS_MAGIC = 0x4C4B_0001

ERR_LOCK_LOST = 0x20

HOST_TOKEN = 0x4A54_4147   # "JTAG"
SENTINEL = 0x0000_00B7     # not the value the CPU would write (mailbox TRIGVAL)
CPU_TRIGVAL = 0x40


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bitfile", default=None, help="program this bitstream first")
    args = ap.parse_args()

    t = XilinxHwServerTransport(port=3121, fpga_name="xc7a100t", bitfile=args.bitfile)
    c = EjtagAxiController(t, chain=4)
    c.connect()
    failures: list[str] = []
    have_lock = False
    try:
        deadline = time.time() + 20.0
        while c.axi_read(MB + READY) != READY_MAGIC:
            if time.time() > deadline:
                print("[lock] CPU never published READY; is this the mb_ela bitstream?")
                return 2

        ann0 = c.axi_read(ELA0 + ADDR_COMPARE_CAPS) & COMPARE_CAPS_SEAM_LOCK
        ann1 = c.axi_read(ELA1 + ADDR_COMPARE_CAPS) & COMPARE_CAPS_SEAM_LOCK
        caps0 = c.axi_read(ELA0 + ADDR_LOCK_CAPS)
        print(f"[lock] COMPARE_CAPS[31]: ELA0={int(bool(ann0))} (expect 1), "
              f"ELA1={int(bool(ann1))} (expect 0); "
              f"ELA0 CAPS=0x{caps0:08X} (expect 0x{CAPS_MAGIC:08X})")
        if not ann0 or caps0 != CAPS_MAGIC:
            print("RESULT: FAIL  (ELA0 does not announce the lock; build it with LOCK_EN=1)")
            return 1
        if ann1:
            failures.append("ELA1 announces a lock; it should be the LOCK_EN=0 control")

        def request(label: str, timeout: float = 30.0):
            req = (c.axi_read(MB + REQ) + 1) & 0xFFFFFFFF
            c.axi_write(MB + ACK, ~req & 0xFFFFFFFF)
            for off in (CORE0, CORE1):
                c.axi_write(MB + off + OFF_RESULT, 0xFFFFFFFF)
            c.axi_write(MB + TRIGVAL, CPU_TRIGVAL)
            c.axi_write(MB + REQ, req)
            end = time.time() + timeout
            while c.axi_read(MB + ACK) != req:
                if time.time() > end:
                    print(f"  {label}: CPU never ACKed (timeout)")
                    return None
            r = [c.axi_read(MB + off + OFF_RESULT) for off in (CORE0, CORE1)]
            print(f"  {label}: RESULT core0=0x{r[0]:08X} core1=0x{r[1]:08X}")
            return r

        # ---- host takes the lock and stakes a claim on ELA0's configuration ---
        # Set first: a readback that raises must still release the claim. The
        # RTL ignores the release if the claim did not land.
        have_lock = True
        c.axi_write(ELA0 + ADDR_LOCK, HOST_TOKEN)
        owner = c.axi_read(ELA0 + ADDR_LOCK)
        print(f"[lock] host claim: owner=0x{owner:08X} (expect 0x{HOST_TOKEN:08X})")
        if owner != HOST_TOKEN:
            print(f"RESULT: FAIL  (host could not claim ELA0, owner=0x{owner:08X})")
            return 1
        c.axi_write(ELA0 + ADDR_TRIG_VALUE, SENTINEL)

        print("[lock] asking the CPU for a capture while the host holds ELA0:")
        contended = request("contended")
        trig_after = c.axi_read(ELA0 + ADDR_TRIG_VALUE)
        owner_after = c.axi_read(ELA0 + ADDR_LOCK)
        print(f"  ELA0 TRIG_VALUE after = 0x{trig_after:08X} "
              f"(sentinel 0x{SENTINEL:08X}), lock owner = 0x{owner_after:08X}")

        if contended is None:
            failures.append("CPU did not respond while the lock was held")
        else:
            # The exact value: the poison written by request() has every bit set.
            if contended[0] != ERR_LOCK_LOST:
                failures.append(
                    f"core0 RESULT=0x{contended[0]:08X}, expected "
                    f"0x{ERR_LOCK_LOST:08X} (ERR_LOCK_LOST alone); the CPU did not "
                    "detect that it lost the claim")
            if contended[1] != 0:
                failures.append(
                    f"core1 RESULT=0x{contended[1]:08X}; the LOCK_EN=0 neighbour "
                    "should have been unaffected")
        if trig_after != SENTINEL:
            failures.append(
                f"ELA0 TRIG_VALUE=0x{trig_after:08X}, not the sentinel -- the CPU "
                "wrote configuration despite losing the claim")
        if owner_after != HOST_TOKEN:
            failures.append(f"host lost ownership (owner=0x{owner_after:08X})")

        # ---- host releases; the CPU must now get through ----------------------
        print("[lock] host releases ELA0:")
        c.axi_write(ELA0 + ADDR_LOCK_REL, HOST_TOKEN)
        have_lock = False
        freed = c.axi_read(ELA0 + ADDR_LOCK)
        print(f"  lock owner after release = 0x{freed:08X} (expect 0x00000000)")
        if freed != 0:
            failures.append(f"release did not free the lock (owner=0x{freed:08X})")

        released = request("released")
        if released is None:
            failures.append("CPU did not respond after the lock was released")
        elif released != [0, 0]:
            failures.append(
                f"after release RESULT core0=0x{released[0]:08X} "
                f"core1=0x{released[1]:08X}; expected both 0")

        final_owner = c.axi_read(ELA0 + ADDR_LOCK)
        final_trig = c.axi_read(ELA0 + ADDR_TRIG_VALUE)
        print(f"[lock] after the CPU's own capture: owner=0x{final_owner:08X} "
              f"(expect 0), TRIG_VALUE=0x{final_trig:08X} (expect 0x{CPU_TRIGVAL:08X})")
        if final_owner != 0:
            failures.append("the CPU held on to the lock after its capture")
        if final_trig != CPU_TRIGVAL:
            failures.append(
                f"ELA0 TRIG_VALUE=0x{final_trig:08X}; the CPU's own capture should "
                f"have written 0x{CPU_TRIGVAL:08X}")
    finally:
        try:
            if have_lock:
                c.axi_write(ELA0 + ADDR_LOCK_REL, HOST_TOKEN)
        finally:
            c.close()

    print()
    if failures:
        print("RESULT: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("RESULT: PASS  (the CPU stood down while the host held the lock, "
          "touched nothing, and proceeded once it was released)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
