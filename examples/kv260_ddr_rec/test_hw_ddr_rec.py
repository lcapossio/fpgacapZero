#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""Hardware check of fcapz_ddr_rec on the KV260 bring-up design.

Programs examples/kv260_ddr_rec/kv260_ddr_rec_top.bit through hw_server
(unless --no-program), then:

  1. reads the recorder's identity and geometry;
  2. records with the ELA as trigger source: the sample stored at TRIG_IDX
     must be the value the ELA triggered on, and every stored sample must
     follow the one before it (the probe is a free-running counter);
  3. records into a small ring at a nonzero base, ended by a forced
     TRIGGER, and checks the words around the ring were not touched;
  4. aborts a run and checks the flushed samples.

The ring is read back with the EJTAG-AXI bridge's streaming read (burst
reads on a bridge built without it).

    PYTHONPATH=host python examples/kv260_ddr_rec/test_hw_ddr_rec.py
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz.ejtagaxi import EjtagAxiController
from fcapz.transport import XilinxHwServerTransport, hw_server_chain_shape_kwargs

HERE = Path(__file__).resolve().parent
FPGA = "xck26"
REC_CHAIN = 2
MEM_BYTES = 65536 * 4
SAMPLE_BYTES = 2

R_VERSION, R_CTRL, R_STATUS, R_SAMPLE_W, R_GEOMETRY = 0x00, 0x04, 0x08, 0x0C, 0x10
R_BASE_LO, R_BASE_HI, R_SIZE_LO, R_SIZE_HI = 0x18, 0x1C, 0x20, 0x24
R_POSTTRIG, R_ALIGN, R_TRIG_CFG = 0x28, 0x2C, 0x30
R_TRIG_LO, R_TRIG_HI, R_END_LO, R_END_HI = 0x40, 0x44, 0x48, 0x4C
R_BERR, R_RUNS = 0x50, 0x58
CMD_ARM, CMD_ABORT, CMD_TRIGGER = 1, 2, 4
ST_BUSY, ST_ARMED, ST_TRIG, ST_DONE, ST_PEND = 1, 2, 4, 8, 16
ST_FULL, ST_OVF, ST_AXIERR, ST_ABORT, ST_CFGERR = 32, 64, 128, 256, 512
ST_REJECT, ST_RESETTING, ST_LIMIT = 1024, 2048, 4096


class Recorder:
    def __init__(self, t):
        self.t = t

    def rd(self, addr: int) -> int:
        with self.t.slot_scope(None, chain=REC_CHAIN):
            return self.t.read_reg(addr)

    def wr(self, addr: int, value: int) -> None:
        with self.t.slot_scope(None, chain=REC_CHAIN):
            self.t.write_reg(addr, value)

    def rd64(self, lo: int) -> int:
        return self.rd(lo) | (self.rd(lo + 4) << 32)

    def cmd(self, bits: int) -> int:
        self.wr(R_CTRL, bits)
        for _ in range(100):
            st = self.rd(R_STATUS)
            if not st & ST_PEND:
                return st
        raise AssertionError("command never completed")

    def setup(self, base: int, size: int, post: int) -> None:
        self.wr(R_BASE_LO, base)
        self.wr(R_BASE_HI, 0)
        self.wr(R_SIZE_LO, size)
        self.wr(R_SIZE_HI, 0)
        self.wr(R_POSTTRIG, post)

    def wait_done(self, timeout: float = 5.0) -> int:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.rd(R_STATUS)
            if st & ST_DONE:
                return st
        raise AssertionError(f"run never finished, STATUS={st:#x}")

    def results(self) -> tuple[int, int]:
        return self.rd64(R_TRIG_LO), self.rd64(R_END_LO)


def read_words(bridge, base: int, count: int) -> list[int]:
    if bridge.has_stream:
        return bridge.stream_read(base, count)
    return bridge.burst_read_range(base, count)


def samples_of(words: list[int]) -> list[int]:
    out = []
    for w in words:
        out += [w & 0xFFFF, w >> 16]
    return out


def check_run(samples: list[int], end: int, label: str) -> int:
    """Check consecutive counts over the stored range; return the first index."""
    cap = len(samples)
    first = max(0, end - cap)
    prev = None
    for k in range(first, end):
        s = samples[k % cap]
        if prev is not None and s != (prev + 1) & 0xFFFF:
            raise AssertionError(f"{label}: sample {k} is {s:#06x} after {prev:#06x}")
        prev = s
    print(f"  {label}: samples {first}..{end - 1} consecutive "
          f"({end - first} checked)")
    return first


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=3121)
    ap.add_argument("--bitfile", default=str(HERE / "kv260_ddr_rec_top.bit"))
    ap.add_argument("--no-program", action="store_true")
    args = ap.parse_args()

    t = XilinxHwServerTransport(
        port=args.port, fpga_name=FPGA,
        bitfile=None if args.no_program else args.bitfile,
        **hw_server_chain_shape_kwargs(FPGA),
    )
    t.connect()
    try:
        rec = Recorder(t)
        bridge = EjtagAxiController(t, chain=4)
        bridge.attach()
        ela = Analyzer(t, chain=1)
        ela.attach()

        # 1. Identity
        ver = rec.rd(R_VERSION)
        geo = rec.rd(R_GEOMETRY)
        print(f"VERSION {ver:#010x}  SAMPLE_W {rec.rd(R_SAMPLE_W)}  "
              f"GEOMETRY {geo:#010x}  STATUS {rec.rd(R_STATUS):#x}")
        assert ver & 0xFFFF == 0x4452, "no recorder on USER2"
        assert geo == 32 | (16 << 16) | (4 << 28), f"GEOMETRY {geo:#x}"
        assert rec.rd(R_SAMPLE_W) == 16
        assert rec.rd(R_ALIGN) & 0xFF == 3

        # 2. ELA-triggered run over the whole 256 KB
        value = 0x1234
        post = 20000
        rec.setup(0, MEM_BYTES, post)
        st = rec.cmd(CMD_ARM)
        assert st & ST_ARMED and not st & ST_REJECT, f"not armed: {st:#x}"
        ela.configure(CaptureConfig(
            pretrigger=8, posttrigger=8, sample_width=16, depth=1024,
            trigger=TriggerConfig(mode="value_match", value=value, mask=0xFFFF)))
        ela.arm()
        st = rec.wait_done()
        trig, end = rec.results()
        print(f"ELA run: STATUS {st:#x} TRIG_IDX {trig} END_IDX {end}")
        assert st & ST_TRIG and st & ST_FULL, f"STATUS {st:#x}"
        assert not st & (ST_OVF | ST_AXIERR | ST_ABORT | ST_LIMIT), f"STATUS {st:#x}"
        assert end == trig + post + 1, "END_IDX != TRIG_IDX + POSTTRIG + 1"
        t0 = time.monotonic()
        samples = samples_of(read_words(bridge, 0, MEM_BYTES // 4))
        dt = time.monotonic() - t0
        print(f"  read {MEM_BYTES // 1024} KB in {dt:.2f} s "
              f"({MEM_BYTES / dt / 1024:.1f} KB/s, "
              f"{'stream' if bridge.has_stream else 'burst'} read)")
        check_run(samples, end, "ELA run")
        at = samples[trig % len(samples)]
        assert at == value, (f"sample at TRIG_IDX is {at:#06x}, ELA triggered "
                             f"on {value:#06x}")
        print(f"  sample at TRIG_IDX = {at:#06x} = ELA trigger value")

        # 3. Small ring at a nonzero base, forced trigger
        base, size = 0x10000, 0x1000
        guard = 64
        bridge.burst_write_range(base - 4 * guard, [0xDEAD0000 + i for i in range(guard)])
        bridge.burst_write_range(base + size, [0xBEEF0000 + i for i in range(guard)])
        rec.wr(R_TRIG_CFG, 0)  # ignore the ELA
        rec.setup(base, size, 777)
        st = rec.cmd(CMD_ARM)
        assert st & ST_ARMED, f"not armed: {st:#x}"
        time.sleep(0.05)
        st = rec.cmd(CMD_TRIGGER)
        st = rec.wait_done()
        trig, end = rec.results()
        print(f"Forced run: STATUS {st:#x} TRIG_IDX {trig} END_IDX {end}")
        assert st & ST_TRIG and not st & (ST_OVF | ST_AXIERR), f"STATUS {st:#x}"
        assert end == trig + 778
        words = read_words(bridge, base - 4 * guard, size // 4 + 2 * guard)
        assert words[:guard] == [0xDEAD0000 + i for i in range(guard)], "below ring written"
        assert words[-guard:] == [0xBEEF0000 + i for i in range(guard)], "above ring written"
        check_run(samples_of(words[guard:-guard]), end, "forced run")

        # 4. ABORT flushes what was recorded
        rec.setup(0, MEM_BYTES, 0)
        st = rec.cmd(CMD_ARM)
        time.sleep(0.02)
        st = rec.cmd(CMD_ABORT)
        st = rec.wait_done()
        trig, end = rec.results()
        print(f"Aborted run: STATUS {st:#x} END_IDX {end}")
        assert st & ST_ABORT and not st & ST_TRIG and not st & (ST_OVF | ST_AXIERR)
        check_run(samples_of(read_words(bridge, 0, MEM_BYTES // 4)), end, "aborted run")
        rec.wr(R_TRIG_CFG, 1)

        print(f"RUN_COUNT {rec.rd(R_RUNS) & 0xFFFF}, BERR_COUNT {rec.rd(R_BERR)}")
        print("PASS")
        return 0
    finally:
        t.close()


if __name__ == "__main__":
    sys.exit(main())
