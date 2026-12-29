#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""Board-side checks for the fcapz_ddr_rec PS-DDR test (runs on the ZynqMP).

The host test reads the ring back through the EJTAG-AXI bridge, which goes
through the same SmartConnect and HP port as the recorder's writes.  This
script looks at the same memory from the other side, through Linux's
/dev/mem (uncached), so a write that went to the wrong physical address
cannot read back as a pass.  It needs root.

    ddr_rec_check.py --json /tmp/ddr_rec.json info
        prints the JSON board/ddr_rec_buffer.py wrote (base, size,
        alloc_base, cookie, ...), for the host to locate its page markers.

    ddr_rec_check.py --json /tmp/ddr_rec.json ring --end E --trig T --value V
        checks every sample slot of the ring at "base" holds what a 16-bit
        free-running counter, equal to V at sample T, recorded in the last
        run, which ended before sample E.  The ring must have been full.

Prints one JSON line; exits 1 if a check fails.
"""
from __future__ import annotations

import argparse
import json
import mmap
import os
import struct
import sys
from array import array
from pathlib import Path


def read_phys(base: int, size: int) -> bytes:
    fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)   # O_SYNC: uncached
    try:
        page = mmap.PAGESIZE
        lo = base & ~(page - 1)
        span = (base + size - lo + page - 1) // page * page
        view = mmap.mmap(fd, span, mmap.MAP_SHARED, mmap.PROT_READ, offset=lo)
        try:
            return bytes(view[base - lo:base - lo + size])
        finally:
            view.close()
    finally:
        os.close(fd)


def expected_ring(size: int, width: int, end: int, trig: int, value: int) -> bytes:
    """The bytes a full ring of a counter probe holds after a run ending at *end*."""
    if width != 16:
        raise SystemExit("only 16-bit counter probes are supported")
    cap = size // 2
    oldest = end - cap                  # sample index of the oldest stored sample
    slot0 = oldest % cap                # where it sits
    # Slot j holds sample k = oldest + (j - slot0) mod cap, worth
    # value + k - trig.  Lay it out from slot0, then rotate into place.
    start = (value + oldest - trig) & 0xFFFF
    period = array("H", range(0x10000)).tobytes() * 2
    one = period[2 * start:2 * (start + 0x10000)]
    seq = (one * (cap // 0x10000 + 1))[:2 * cap]
    if sys.byteorder != "little":
        a = array("H", seq)
        a.byteswap()
        seq = a.tobytes()
    return seq[2 * (cap - slot0):] + seq[:2 * (cap - slot0)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", default="/tmp/ddr_rec.json",
                    help="file board/ddr_rec_buffer.py wrote with --json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    ring = sub.add_parser("ring")
    ring.add_argument("--end", type=int, required=True, help="END_IDX of the run")
    ring.add_argument("--trig", type=int, required=True, help="TRIG_IDX of the run")
    ring.add_argument("--value", type=lambda v: int(v, 0), required=True,
                      help="counter value at TRIG_IDX")
    ring.add_argument("--width", type=int, default=16)
    args = ap.parse_args()

    info = json.loads(Path(args.json).read_text())
    if args.cmd == "info":
        print(json.dumps(info))
        return 0

    base, size = info["base"], info["size"]
    if args.end < size // (args.width // 8):
        raise SystemExit("the ring is not full: only full rings are checked")
    got = read_phys(base, size)
    want = expected_ring(size, args.width, args.end, args.trig, args.value)
    out = {"base": base, "size": size, "checked": size // 2, "ok": got == want}
    if got != want:
        bad = [i for i in range(0, size, 2) if got[i:i + 2] != want[i:i + 2]]
        first = bad[0]
        out.update(mismatches=len(bad), first_bad=base + first,
                   got=struct.unpack_from("<H", got, first)[0],
                   want=struct.unpack_from("<H", want, first)[0])
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
