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
from fcapz.ddr_rec import DeepCapture, DeepCaptureConfig, check_counter
from fcapz.ejtagaxi import EjtagAxiController
from fcapz.transport import XilinxHwServerTransport, hw_server_chain_shape_kwargs

HERE = Path(__file__).resolve().parent
FPGA = "xck26"
REC_CHAIN = 2
MEM_BYTES = 65536 * 4


def check_run(res, label: str) -> None:
    """All the ring holds was read, and it counts up without a gap."""
    assert res.first == res.stored_first and len(res.samples) == res.end_idx - res.first, (
        f"{label}: read {len(res.samples)} samples from {res.first}, ring holds "
        f"{res.stored_first}..{res.end_idx - 1}")
    bad = check_counter(res.samples, res.sample_width)
    if bad is not None:
        raise AssertionError(f"{label}: sample {res.first + bad} is "
                             f"{res.samples[bad]:#06x} after {res.samples[bad - 1]:#06x}")
    print(f"  {label}: samples {res.first}..{res.end_idx - 1} consecutive "
          f"({len(res.samples)} checked)")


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
        bridge = EjtagAxiController(t, chain=4)
        bridge.attach()
        rec = DeepCapture(t, chain=REC_CHAIN, axi=bridge)
        ela = Analyzer(t, chain=1)
        ela.attach()

        # 1. Identity
        info = rec.attach()
        print(f"recorder v{info['version_major']}.{info['version_minor']}: "
              f"SAMPLE_W {info['sample_width']}, {info['axi_data_w']}-bit AXI, "
              f"bursts of {info['burst_len']}, STATUS {rec.status():#x}")
        assert (info["sample_width"], info["axi_data_w"], info["burst_len"],
                info["max_outstanding"]) == (16, 32, 16, 4), info
        assert rec.settings()["align"] == 3

        # 2. ELA-triggered run over the whole 256 KB
        value = 0x1234
        post = 20000
        rec.configure(DeepCaptureConfig(base=0, size=MEM_BYTES, posttrigger=post))
        rec.arm(abort_running=True)
        ela.configure(CaptureConfig(
            pretrigger=8, posttrigger=8, sample_width=16, depth=1024,
            trigger=TriggerConfig(mode="value_match", value=value, mask=0xFFFF)))
        ela.arm()
        assert rec.wait_done(timeout=5.0), f"run never finished, STATUS {rec.status():#x}"
        t0 = time.monotonic()
        res = rec.read_result()
        dt = time.monotonic() - t0
        flags = res.flags
        print(f"ELA run: STATUS {res.status:#x} TRIG_IDX {res.trig_idx} END_IDX {res.end_idx}")
        print(f"  read {MEM_BYTES // 1024} KB in {dt:.2f} s "
              f"({MEM_BYTES / dt / 1024:.1f} KB/s, "
              f"{'stream' if bridge.has_stream else 'burst'} read)")
        assert flags["triggered"] and flags["ring_full"], res.metadata()
        assert not res.problems, res.problems
        assert res.end_idx == res.trig_idx + post + 1, "END_IDX != TRIG_IDX + POSTTRIG + 1"
        check_run(res, "ELA run")
        at = res.samples[res.trig_idx - res.first]
        assert at == value, (f"sample at TRIG_IDX is {at:#06x}, ELA triggered "
                             f"on {value:#06x}")
        print(f"  sample at TRIG_IDX = {at:#06x} = ELA trigger value")
        # A window around the trigger, through the same class
        win = rec.read_result(pre=100, post=50)
        assert win.first == win.trig_idx - 100 and len(win.samples) == 151
        assert win.samples[100] == value and check_counter(win.samples, 16) is None
        print("  window of 100 before and 50 after the trigger matches")

        # 3. Small ring at a nonzero base, forced trigger
        base, size = 0x10000, 0x1000
        guard = 64
        bridge.burst_write_range(base - 4 * guard, [0xDEAD0000 + i for i in range(guard)])
        bridge.burst_write_range(base + size, [0xBEEF0000 + i for i in range(guard)])
        res = rec.capture(
            DeepCaptureConfig(base=base, size=size, posttrigger=777, trigger_in=False),
            force_trigger_after=0.05, timeout=5.0)
        print(f"Forced run: STATUS {res.status:#x} TRIG_IDX {res.trig_idx} "
              f"END_IDX {res.end_idx}")
        assert res.trig_idx is not None and not res.problems, res.metadata()
        assert res.end_idx == res.trig_idx + 778
        below = bridge.burst_read_range(base - 4 * guard, guard)
        above = bridge.burst_read_range(base + size, guard)
        assert below == [0xDEAD0000 + i for i in range(guard)], "below ring written"
        assert above == [0xBEEF0000 + i for i in range(guard)], "above ring written"
        check_run(res, "forced run")

        # 4. ABORT flushes what was recorded
        rec.configure(DeepCaptureConfig(base=0, size=MEM_BYTES, posttrigger=0,
                                        trigger_in=False))
        rec.arm()
        time.sleep(0.02)
        rec.abort()
        assert rec.wait_done(timeout=5.0)
        res = rec.read_result()
        print(f"Aborted run: STATUS {res.status:#x} END_IDX {res.end_idx}")
        assert res.aborted and res.trig_idx is None, res.metadata()
        assert not (res.overflow or res.axi_err), res.metadata()
        check_run(res, "aborted run")
        rec.configure(DeepCaptureConfig(base=0, size=MEM_BYTES, posttrigger=post))

        print(f"RUN_COUNT {res.run_count}, BERR_COUNT {res.berr_count}")
        print("PASS")
        return 0
    finally:
        t.close()


if __name__ == "__main__":
    sys.exit(main())
