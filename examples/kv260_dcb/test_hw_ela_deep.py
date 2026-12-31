#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""Hardware check of fcapz_ela_deep on the KV260 (ring in the PS DDR).

Programs examples/kv260_dcb/kv260_ela_deep_ps_top.bit through hw_server
(unless --no-program), then, with the ELA and its recorder on USER1 and
the probe a free-running 16-bit counter:

  1. reads both identities: the ELA reports COMPARE_CAPS bit 24 (deep),
     the recorder at 0x7F00 its geometry and the wait-for-full feature;
  2. records the whole ring with a value-match trigger, taken only once
     the ring is full: the sample at TRIG_IDX must be the trigger value,
     after a whole ring of history, and the ring must count up without a
     gap (with --board-cmd, Linux checks every sample through /dev/mem);
  3. a trigger delay: the sample at TRIG_IDX must be the trigger value
     plus the delay (the sample the delayed trigger fired on);
  4. an edge trigger on one counter bit: the sample at TRIG_IDX must be
     one where that bit changed;
  5. back-to-back runs, each with its own trigger value, each marking its
     own value;
  6. the recorder's guards: an ELA register write after a controller read
     SEQ refuses its ARM_IF, and the wrapper drops writes to the ELA's
     CTRL (a RESET leaves the ELA's done flag alone).

There is no ELA sample window to compare with: the ELA keeps none.

    PYTHONPATH=host python examples/kv260_dcb/test_hw_ela_deep.py \\
        --mem-base 0x... --mem-size 4M

--mem-base, --mem-size and --board-cmd are those of test_hw_dcb.py --ddr:
after ps_init_jtag.tcl (no Linux) any free DDR below 2 GB, for example
--mem-base 0x10000000; with Linux, board/dcb_buffer.py holds the memory
and board/dcb_check.py checks it.
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz import dcb as dcbmod
from fcapz.dcb import DEEP_ELA_REG_BASE, DeepCapture, DeepCaptureConfig, check_counter
from fcapz.ejtagaxi import EjtagAxiController
from fcapz.transport import XilinxHwServerTransport, hw_server_chain_shape_kwargs

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_hw_dcb import board, check_markers, check_run, parse_size  # noqa: E402

FPGA = "xck26"
CHAIN = 1
ELA_CTRL, ELA_STATUS = 0x0004, 0x0008
ELA_CTRL_RESET = 1 << 1
ELA_DONE = 1 << 2


def ela_cfg(value: int, mask: int = 0xFFFF, mode: str = "value_match",
            delay: int = 0) -> CaptureConfig:
    return CaptureConfig(pretrigger=0, posttrigger=0, sample_width=16, depth=16,
                         trigger=TriggerConfig(mode=mode, value=value, mask=mask),
                         trigger_delay=delay)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=3121)
    ap.add_argument("--bitfile", default=str(HERE / "kv260_ela_deep_ps_top.bit"))
    ap.add_argument("--no-program", action="store_true")
    ap.add_argument("--mem-base", type=lambda v: int(v, 0),
                    help="physical base of the ring (aligned to --mem-size)")
    ap.add_argument("--mem-size", type=parse_size,
                    help="ring size in bytes, a power of two (K/M suffix ok)")
    ap.add_argument("--board-cmd", help="command that runs board/dcb_check.py on the board")
    ap.add_argument("--runs", type=int, default=8, help="back-to-back runs (default 8)")
    args = ap.parse_args()
    board_info = None
    if args.board_cmd:
        board_info = board(args.board_cmd, "info")
        for name, key in (("mem_base", "base"), ("mem_size", "size")):
            if getattr(args, name) is None:
                setattr(args, name, board_info[key])
            elif getattr(args, name) != board_info[key]:
                ap.error(f"--{name.replace('_', '-')} {getattr(args, name):#x} is not "
                         f"the helper's {key} {board_info[key]:#x}")
    if args.mem_base is None or args.mem_size is None:
        ap.error("needs --mem-base and --mem-size (any free DDR after "
                 "ps_init_jtag.tcl, or what board/dcb_buffer.py prints)")
    mem_base, mem_bytes = args.mem_base, args.mem_size
    if mem_bytes < 0x40000 or mem_bytes & (mem_bytes - 1) or mem_base % mem_bytes:
        ap.error("--mem-size must be a power of two of at least 256K, "
                 "and --mem-base a multiple of it")
    if mem_base + 2 * mem_bytes > 0x8000_0000:
        ap.error("the design maps only the low 2 GB of DDR")

    t = XilinxHwServerTransport(
        port=args.port, fpga_name=FPGA,
        bitfile=None if args.no_program else args.bitfile,
        **hw_server_chain_shape_kwargs(FPGA),
    )
    t.connect()
    rec = None
    try:
        bridge = EjtagAxiController(t, chain=4)
        bridge.attach()
        rec = DeepCapture(t, chain=CHAIN, axi=bridge, reg_base=DEEP_ELA_REG_BASE)
        ela = Analyzer(t, chain=CHAIN)
        ela.attach()

        def ela_reg(addr: int, value: int | None = None) -> int:
            with t.slot_scope(None, chain=CHAIN):
                if value is not None:
                    t.write_reg(addr, value)
                    return value
                return int(t.read_reg(addr))

        # 1. Identity
        info = rec.attach()
        einfo = ela.probe()
        print(f"recorder v{info['version_major']}.{info['version_minor']} at 0x7F00: "
              f"SAMPLE_W {info['sample_width']}, {info['axi_data_w']}-bit AXI, "
              f"bursts of {info['burst_len']}, wait-full {info['has_wait_full']}")
        print(f"ELA: SAMPLE_W {einfo['sample_width']}, DEPTH {einfo['depth']}")
        assert rec.is_deep_ela(), "COMPARE_CAPS bit 24 (deep) is not set"
        assert (info["sample_width"], info["axi_data_w"], info["burst_len"],
                info["max_outstanding"], info["has_wait_full"]) == (16, 128, 16, 8, 1), info
        assert (einfo["sample_width"], einfo["depth"]) == (16, 16), einfo
        assert rec.settings()["align"] == 0 and info["align_max"] == 0, info
        cap = mem_bytes // 2

        if board_info is not None:
            n = check_markers(bridge, board_info, mem_base, mem_bytes)
            print(f"  PL reads Linux's page markers at {n} addresses "
                  f"of {board_info['alloc_base']:#x}+{board_info['alloc_size']:#x}")

        # 2. Value match over the whole ring, after a whole ring of history
        value = 0x1234
        post = cap // 4
        t0 = time.monotonic()
        res = rec.capture_embedded(
            DeepCaptureConfig(base=mem_base, size=mem_bytes, posttrigger=post,
                              wait_full=True),
            ela, ela_cfg(value), timeout=10.0)
        dt = time.monotonic() - t0
        print(f"value-match run: STATUS {res.status:#x} TRIG_IDX {res.trig_idx} "
              f"END_IDX {res.end_idx} ({dt:.1f} s with the readback)")
        assert res.flags["triggered"] and res.flags["ring_full"], res.metadata()
        assert not res.problems and res.berr_count == 0, res.metadata()
        assert res.run["wait_full"] == 1, res.run
        assert res.trig_idx >= cap - 1, (
            f"trigger at sample {res.trig_idx}, before the ring ({cap}) was full")
        assert res.end_idx == res.trig_idx + post + 1
        check_run(res, "value-match run")
        at = res.samples[res.trig_idx - res.first]
        assert at == value, f"sample at TRIG_IDX is {at:#06x}, trigger value {value:#06x}"
        print(f"  sample at TRIG_IDX = {at:#06x} = trigger value, "
              f"after {res.trig_idx} samples of history")
        if board_info is not None:
            out = board(args.board_cmd, "ring", "--end", str(res.end_idx),
                        "--trig", str(res.trig_idx), "--value", hex(value))
            assert out.get("ok") and out["base"] == mem_base, f"Linux side: {out}"
            print(f"  Linux reads all {out['checked']} samples at {mem_base:#x} "
                  "through /dev/mem, as expected")

        small = DeepCaptureConfig(base=mem_base + 0x20000, size=0x20000, posttrigger=500)

        # 3. Trigger delay
        for delay in (1, 7, 100):
            value = 0x4000 + 17 * delay
            res = rec.capture_embedded(small, ela, ela_cfg(value, delay=delay),
                                       timeout=5.0, pre=50, post=50)
            assert res.flags["triggered"] and not res.problems, res.metadata()
            at = res.samples[res.trig_idx - res.first]
            want = (value + delay) & 0xFFFF
            assert at == want, (f"delay {delay}: sample at TRIG_IDX is {at:#06x}, "
                                f"want {want:#06x}")
            assert check_counter(res.samples, 16) is None
            print(f"  trigger delay {delay:3}: TRIG_IDX holds {at:#06x} = value + delay")

        # 4. Edge trigger on counter bit 9.  Taken once the ring is full, so the
        # sample before TRIG_IDX is always in the window.
        small_full = DeepCaptureConfig(base=small.base, size=small.size,
                                       posttrigger=small.posttrigger, wait_full=True)
        res = rec.capture_embedded(small_full, ela,
                                   ela_cfg(0, mask=1 << 9, mode="edge_detect"),
                                   timeout=5.0, pre=50, post=50)
        assert res.flags["triggered"] and not res.problems, res.metadata()
        assert res.trig_idx - res.first >= 1, (res.trig_idx, res.first)
        at = res.samples[res.trig_idx - res.first]
        prev = res.samples[res.trig_idx - res.first - 1]
        assert (at ^ prev) >> 9 & 1, (f"edge trigger at {at:#06x} after {prev:#06x}: "
                                      "bit 9 did not change")
        print(f"  edge trigger: TRIG_IDX holds {at:#06x} after {prev:#06x} (bit 9 changed)")

        # 5. Back-to-back runs, each with its own trigger value
        rng = random.Random(0xDEE9)
        runs0 = res.run_count
        for i in range(args.runs):
            value = rng.randrange(1 << 16)
            res = rec.capture_embedded(small, ela, ela_cfg(value), timeout=5.0,
                                       pre=20, post=20)
            at = res.samples[res.trig_idx - res.first]
            assert at == value, f"run {i}: TRIG_IDX holds {at:#06x}, want {value:#06x}"
            assert res.run_count == runs0 + i + 1 and not res.problems, res.metadata()
        print(f"  {args.runs} back-to-back runs: each TRIG_IDX holds its own value")

        # 6. Guards.  An ELA write after the controller read SEQ refuses its
        # ARM_IF and starts nothing.
        rec.configure(small)
        gen0 = rec.run_settings()["gen"]
        seq = rec._rd(dcbmod._ADDR_SEQ)
        ela.configure(ela_cfg(0x5555))                  # another session's ELA write
        rec._wr(dcbmod._ADDR_ARM_IF, seq)
        st = rec._answer("ARM", 1.0)
        assert st & 0x400 and not st & 0x1, f"stale ARM_IF: STATUS {st:#x}"
        assert rec.run_settings()["gen"] == gen0, "a stale ARM_IF named a run"
        print("  an ELA write after the SEQ read refused the ARM_IF")
        # The wrapper drops ELA CTRL writes: a RESET does not clear done.
        est = ela_reg(ELA_STATUS)
        assert est & ELA_DONE, f"ELA STATUS {est:#x} after a run: not done"
        seq = rec._rd(dcbmod._ADDR_SEQ)
        ela_reg(ELA_CTRL, ELA_CTRL_RESET)
        time.sleep(0.01)
        est2 = ela_reg(ELA_STATUS)
        assert est2 & ELA_DONE, f"ELA CTRL RESET went through (STATUS {est2:#x})"
        assert rec._rd(dcbmod._ADDR_SEQ) != seq, "an ELA write did not step SEQ"
        print(f"  ELA CTRL RESET dropped (STATUS {est:#x} -> {est2:#x}); it stepped SEQ")

        print("PASS")
        return 0
    finally:
        # Never leave the recorder writing memory after a failed check.
        if rec is not None:
            try:
                if rec.status() & 0x3:          # busy or armed
                    rec.abort(any_run=True)
                    rec.wait_done(timeout=2.0)
                    print(f"recorder aborted, STATUS {rec.status():#x}", file=sys.stderr)
            except Exception as exc:            # noqa: BLE001 - report, keep closing
                print(f"WARNING: could not abort the recorder: {exc}", file=sys.stderr)
        t.close()


if __name__ == "__main__":
    sys.exit(main())
