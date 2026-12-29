#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""Hold a physically contiguous DDR buffer for fcapz_ddr_rec (runs on a ZynqMP board).

The recorder writes the PS DDR through an HP port, behind Linux's back.  This
script asks a DMA-BUF heap (a CMA heap: /dev/dma_heap/<name>) for a buffer,
finds where it sits in physical memory, and keeps it allocated until it is
stopped, so the kernel never hands those pages to anyone else while the
recorder uses them.  It needs root (for /dev/mem).

The recorder wants a ring whose base is aligned to its size, so the script
allocates twice the size and reports the aligned window inside.  The rest of
the allocation is slack the host may use for guard words.

    sudo setsid python3 ddr_rec_buffer.py --size 4M --json /tmp/ddr_rec.json &

prints one JSON line, then holds the buffer until SIGINT or SIGTERM (SIGHUP
is ignored, so a dropped SSH session does not free memory the recorder may
still be writing).  Stop it only once the recorder is idle.

    {"base": ..., "size": ..., "alloc_base": ..., "alloc_size": ..., ...}

"cookie" and "page" describe the page markers left in the buffer: the first
16 bytes of every page hold the cookie and the page's offset in the
allocation (two little-endian 64-bit words), the rest is zero.  The host
test reads them through the PL before recording, to show the PL and Linux
see the same physical memory (board/ddr_rec_check.py reads the ring back
from the Linux side).

Caches: an HP port is not coherent with the CPU caches, and the heap does no
cache maintenance for a buffer no device has attached.  A dirty line of the
buffer left in a cache when the recorder runs would, once evicted, land on
recorded data.  The heap's mappings are PFN maps, which /proc/self/pagemap
does not show, so the script finds the buffer the other way round: pinned to
one CPU, it writes a random marker at the start of every page, evicts the
caches by reading a scratch buffer many times their size, then looks for the
markers in DRAM through /dev/mem (uncached) inside the CMA area.  Finding
every marker in place, with zeros (the heap's fill) around them, both
locates the buffer and shows the caches were flushed.  It refuses to hand
the buffer over otherwise.

Before that it reads the HP port's AFI width registers: the PS keeps the
width the last PL loader set, and a JTAG-loaded bitstream does not change
it.  The fcapz KV260 design wants 128 bits (--hp-width).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import mmap
import os
import secrets
import signal
import struct
import sys
from pathlib import Path

DMA_HEAP_IOCTL_ALLOC = 0xC0184800   # _IOWR('H', 0, struct dma_heap_allocation_data)
# The design maps only HP0_DDR_LOW, the low 2 GB of DDR.
DDR_LOW_END = 0x8000_0000
# AFI FM register blocks of the FPD HP ports, from the ZynqMP TRM: RDCTRL at
# +0x00 and WRCTRL at +0x14, FABRIC_WIDTH in bits [1:0]: 0=128, 1=64, 2=32.
AFI_FM = {"hp0": 0xFD38_0000, "hp1": 0xFD39_0000, "hp2": 0xFD3A_0000, "hp3": 0xFD3B_0000}
AFI_WIDTHS = {0: 128, 1: 64, 2: 32}
FLOOD_BYTES = 64 << 20               # many times the APU's 1 MB L2


def parse_size(text: str) -> int:
    units = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
    text = text.strip().upper()
    if text and text[-1] in units:
        return int(text[:-1], 0) * units[text[-1]]
    return int(text, 0)


def pick_heap(name: str | None) -> Path:
    root = Path("/dev/dma_heap")
    if name:
        path = root / name
        if not path.exists():
            raise SystemExit(f"no DMA heap {path}")
        return path
    heaps = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
    # A CMA heap gives contiguous memory; the system heap does not.
    for candidate in ("reserved", "linux,cma", "default_cma_region"):
        if candidate in heaps:
            return root / candidate
    cma = [h for h in heaps if h != "system"]
    if len(cma) == 1:
        return root / cma[0]
    raise SystemExit(f"pick a CMA heap with --heap (found: {', '.join(heaps) or 'none'})")


def read_phys_u32(addr: int) -> int:
    fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
    try:
        page = mmap.PAGESIZE
        view = mmap.mmap(fd, page, mmap.MAP_SHARED, mmap.PROT_READ,
                         offset=addr & ~(page - 1))
        try:
            return struct.unpack_from("<I", view, addr & (page - 1))[0]
        finally:
            view.close()
    finally:
        os.close(fd)


def hp_width(port: str) -> tuple[int | None, int | None]:
    base = AFI_FM[port]
    rd, wr = read_phys_u32(base) & 3, read_phys_u32(base + 0x14) & 3
    return AFI_WIDTHS.get(rd), AFI_WIDTHS.get(wr)


def cma_free_kb() -> int | None:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("CmaFree:"):
            return int(line.split()[1])
    return None


def allocate(heap: Path, nbytes: int) -> int:
    req = bytearray(struct.pack("<QIIQ", nbytes, 0, os.O_RDWR | os.O_CLOEXEC, 0))
    heap_fd = os.open(heap, os.O_RDWR | os.O_CLOEXEC)
    try:
        fcntl.ioctl(heap_fd, DMA_HEAP_IOCTL_ALLOC, req, True)
    finally:
        os.close(heap_fd)
    _, fd, _, _ = struct.unpack("<QIIQ", req)
    return fd


def write_markers(fd: int, nbytes: int, page: int, cookie: int) -> None:
    view = mmap.mmap(fd, nbytes, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
    try:
        for off in range(0, nbytes, page):
            view[off:off + 16] = struct.pack("<QQ", cookie, off)
    finally:
        view.close()


def cma_ranges() -> list[tuple[int, int]]:
    """(start, size) of the iomem "reserved" ranges, the CMA area first."""
    total = None
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("CmaTotal:"):
            total = int(line.split()[1]) * 1024
    ranges = []
    for line in Path("/proc/iomem").read_text().splitlines():
        span, _, name = line.strip().partition(" : ")
        if name.strip() != "reserved":
            continue
        lo, hi = (int(x, 16) for x in span.split("-"))
        ranges.append((lo, hi + 1 - lo))
    ranges.sort(key=lambda r: r[1] != total)
    return ranges


def find_in_dram(nbytes: int, page: int, cookie: int) -> tuple[int | None, str]:
    """Physical base of the buffer if DRAM shows it whole, and what was seen."""
    try:
        fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)   # O_SYNC: uncached
    except OSError as exc:
        return None, f"/dev/mem: {exc.strerror}"
    first = struct.pack("<QQ", cookie, 0)
    try:
        for lo, size in cma_ranges():
            try:
                view = mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ, offset=lo)
            except OSError:
                continue
            try:
                for off in range(0, size - nbytes + 1, page):
                    if view[off:off + 16] != first:
                        continue
                    for p in range(0, nbytes, page):
                        blk = view[off + p:off + p + page]
                        if (blk[:16] != struct.pack("<QQ", cookie, p)
                                or blk[16:].count(0) != page - 16):
                            return None, f"found at {lo + off:#x}, but not clean at +{p:#x}"
                    return lo + off, "ok"
            finally:
                view.close()
    finally:
        os.close(fd)
    return None, "markers not found in DRAM"


def evict_caches() -> None:
    """Push any dirty line out of the caches of this CPU and the shared L2.

    Writes fill the scratch pages (a fresh anonymous page reads as the shared
    zero page), then reads, which allocate in L1 and L2, sweep them twice.
    """
    scratch = bytearray(b"\x01") * FLOOD_BYTES
    for _ in range(2):
        scratch.count(b"\x02")
    del scratch


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--size", type=parse_size, default=parse_size("4M"),
                    help="ring size: a power of two (default 4M)")
    ap.add_argument("--heap", help="DMA heap name under /dev/dma_heap (default: a CMA heap)")
    ap.add_argument("--json", help="also write the JSON line to this file")
    ap.add_argument("--hp-port", choices=sorted(AFI_FM), default="hp0")
    ap.add_argument("--hp-width", type=int, default=128,
                    help="AFI width the design expects; 0 skips the check")
    args = ap.parse_args()

    size = args.size
    page = mmap.PAGESIZE
    if size < page or size & (size - 1):
        raise SystemExit("--size must be a power of two, at least one page")
    alloc = 2 * size

    if args.hp_width:
        rd, wr = hp_width(args.hp_port)
        if (rd, wr) != (args.hp_width, args.hp_width):
            raise SystemExit(f"{args.hp_port} AFI width is read {rd}, write {wr} bits; "
                             f"the design wants {args.hp_width} (--hp-width 0 to skip)")

    heap = pick_heap(args.heap)
    free_kb = cma_free_kb()
    if free_kb is not None and free_kb * 1024 < alloc:
        raise SystemExit(f"CmaFree is {free_kb} kB, less than the {alloc >> 10} kB asked")

    # Write and flush from one CPU, so evicting its caches and the shared L2
    # pushes every line the markers dirtied out to DRAM.
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    fd = allocate(heap, alloc)
    cookie = secrets.randbits(64)
    write_markers(fd, alloc, page, cookie)
    for _ in range(3):
        evict_caches()
        base0, seen = find_in_dram(alloc, page, cookie)
        if base0 is not None:
            break
    if base0 is None:
        os.close(fd)
        raise SystemExit(f"cannot confirm where the buffer is, clean, in DRAM: {seen}")
    if base0 + alloc > DDR_LOW_END:
        os.close(fd)
        raise SystemExit(f"buffer at {base0:#x} reaches past the low 2 GB of DDR, "
                         "which is all the design's HP0 mapping covers")

    base = (base0 + size - 1) // size * size
    info = {"base": base, "size": size, "alloc_base": base0, "alloc_size": alloc,
            "heap": heap.name, "cookie": cookie, "page": page,
            "cma_free_kb": free_kb, "pid": os.getpid()}
    line = json.dumps(info)
    if args.json:
        Path(args.json).write_text(line + "\n")
    print(line, flush=True)
    print(f"holding {alloc >> 10} kB at {base0:#x}; ring {base:#x}..{base + size - 1:#x}. "
          "Stop with SIGTERM once the recorder is idle.", file=sys.stderr, flush=True)

    stop = False

    def on_signal(_sig, _frm):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    while not stop:
        signal.pause()
    os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
