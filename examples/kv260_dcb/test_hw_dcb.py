#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
"""Hardware check of fcapz_dcb on the KV260 designs.

Programs examples/kv260_dcb/kv260_dcb_top.bit (block-RAM ring), or
with --ddr kv260_dcb_ps_top.bit (ring in the PS DDR), through hw_server
(unless --no-program), then:

  1. reads the recorder's identity and geometry;
  2. records with the ELA as trigger source: the sample stored at TRIG_IDX
     must be the value the ELA triggered on, every stored sample must
     follow the one before it (the probe is a free-running counter), and
     the ELA's own capture must match the recorder's samples around it;
  3. records again and again into a small ring at a nonzero base, ended by
     a forced TRIGGER or by ABORT.  Before each run the ring is filled
     with a poison pattern, so stale data cannot pass; the words around
     the ring must stay untouched, RUN_COUNT must step by one, the run's
     RUN_GEN, RUN_OWNER and RUN_* registers must name this ARM and ring,
     and some runs of each kind must end on a partly filled bus beat;
  4. checks that an ARM_IF at a SEQ value a setting write has passed is
     refused and starts nothing, then aborts a run over the whole ring and
     checks the flushed samples, after an ABORT_IF naming another RUN_GEN
     was refused.

The ring is read back with the EJTAG-AXI bridge's streaming read (burst
reads on a bridge built without it).

    PYTHONPATH=host python examples/kv260_dcb/test_hw_dcb.py

With --ddr, --mem-base and --mem-size name the DDR the ring may use.
After ps_init_jtag.tcl has started the PS without Linux, any free DDR
below 2 GB will do (for example --mem-base 0x10000000).  With Linux
running, use the "base" and "size" board/dcb_buffer.py prints while it
holds that memory.
Run 1 reads the whole ring back, so keep it to a few MB (about 1 s per MB).

    PYTHONPATH=host python examples/kv260_dcb/test_hw_dcb.py \
        --ddr --mem-base 0x... --mem-size 4M

--board-cmd adds checks from the Linux side, with board/dcb_check.py
copied to the board: it is the command that runs that script there, for
example "ssh root@<board> python3 /tmp/dcb_check.py --json
/tmp/dcb.json".  The test then takes the ring from the helper's JSON
(--mem-base and --mem-size may be left out), reads the helper's page
markers through the PL before recording (run it on a freshly started
helper: run 1 overwrites them), and after run 1 has Linux read the whole
ring through /dev/mem and compare every sample.  Together they show the
recorder wrote where Linux holds the memory, not just somewhere the bridge
reads back the same.
"""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz import dcb as dcbmod
from fcapz.dcb import DeepCapture, DeepCaptureConfig, check_counter
from fcapz.ejtagaxi import EjtagAxiController
from fcapz.transport import XilinxHwServerTransport, hw_server_chain_shape_kwargs

HERE = Path(__file__).resolve().parent
FPGA = "xck26"
REC_CHAIN = 2
BRAM_BYTES = 65536 * 4


def parse_size(text: str) -> int:
    units = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
    text = text.strip().upper()
    if text and text[-1] in units:
        return int(text[:-1], 0) * units[text[-1]]
    return int(text, 0)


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


def board(cmd: str, *extra: str) -> dict:
    """Run board/dcb_check.py on the board; its JSON line."""
    argv = shlex.split(cmd) + list(extra)
    out = subprocess.run(argv, capture_output=True, text=True, timeout=300)
    lines = out.stdout.strip().splitlines()
    if not lines:
        raise RuntimeError(f"{' '.join(argv)} printed nothing (exit {out.returncode}): "
                           f"{out.stderr.strip()}")
    return json.loads(lines[-1])


def check_markers(bridge, info: dict, ring_base: int, ring_size: int) -> int:
    """Read the helper's page markers through the PL: the PL must find, at
    each physical address, what Linux wrote there.  Returns pages checked."""
    alloc, alloc_size, page = info["alloc_base"], info["alloc_size"], info["page"]
    cookie = info["cookie"]
    offs = set(range(0, alloc_size, 0x20000))           # one per counter period
    offs |= {1 << b for b in range(page.bit_length() - 1, alloc_size.bit_length())
             if 1 << b < alloc_size}                     # every address bit
    offs |= {ring_base - alloc + n * 0x20000 for n in range(ring_size // 0x20000)}
    offs |= {alloc_size - page}
    for off in sorted(offs):
        want = [cookie & 0xFFFFFFFF, cookie >> 32, off & 0xFFFFFFFF, off >> 32, 0, 0, 0, 0]
        got = bridge.burst_read_range(alloc + off, 8)
        assert got == want, (
            f"page marker at {alloc + off:#x}: PL reads "
            f"{' '.join(f'{w:08x}' for w in got)}, Linux wrote "
            f"{' '.join(f'{w:08x}' for w in want)} (restart the helper if "
            "the test already ran against this buffer)")
    return len(offs)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=3121)
    ap.add_argument("--bitfile", help="default: the bitstream of the chosen design")
    ap.add_argument("--no-program", action="store_true")
    ap.add_argument("--ddr", action="store_true",
                    help="the PS-DDR design (kv260_dcb_ps_top.bit)")
    ap.add_argument("--mem-base", type=lambda v: int(v, 0),
                    help="--ddr: physical base of the ring (aligned to --mem-size)")
    ap.add_argument("--mem-size", type=parse_size,
                    help="--ddr: ring size in bytes, a power of two (K/M suffix ok)")
    ap.add_argument("--board-cmd",
                    help="--ddr: command that runs board/dcb_check.py on the board")
    ap.add_argument("--small-runs", type=int, default=10,
                    help="runs into the small ring (at least; default 10)")
    args = ap.parse_args()
    board_info = None
    if args.board_cmd:
        if not args.ddr:
            ap.error("--board-cmd goes with --ddr")
        board_info = board(args.board_cmd, "info")
        for name, key in (("mem_base", "base"), ("mem_size", "size")):
            if getattr(args, name) is None:
                setattr(args, name, board_info[key])
            elif getattr(args, name) != board_info[key]:
                ap.error(f"--{name.replace('_', '-')} {getattr(args, name):#x} is not "
                         f"the helper's {key} {board_info[key]:#x}")
    if args.ddr:
        if args.mem_base is None or args.mem_size is None:
            ap.error("--ddr needs --mem-base and --mem-size (any free DDR after "
                     "ps_init_jtag.tcl, or what board/dcb_buffer.py prints)")
        mem_base, mem_bytes = args.mem_base, args.mem_size
        geometry = (16, 128, 16, 8)
        bitfile = args.bitfile or str(HERE / "kv260_dcb_ps_top.bit")
        if mem_bytes < 0x20000 or mem_bytes & (mem_bytes - 1) or mem_base % mem_bytes:
            ap.error("--mem-size must be a power of two of at least 128K, "
                     "and --mem-base a multiple of it")
    else:
        mem_base, mem_bytes = 0, BRAM_BYTES
        geometry = (16, 32, 16, 4)
        bitfile = args.bitfile or str(HERE / "kv260_dcb_top.bit")

    t = XilinxHwServerTransport(
        port=args.port, fpga_name=FPGA,
        bitfile=None if args.no_program else bitfile,
        **hw_server_chain_shape_kwargs(FPGA),
    )
    if args.ddr and mem_base + 2 * mem_bytes > 0x8000_0000:
        ap.error("the design maps only the low 2 GB of DDR")
    t.connect()
    rec = None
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
                info["max_outstanding"]) == geometry, info
        assert rec.settings()["align"] == 3
        beat = info["axi_data_w"] // info["sample_width"]   # samples per bus beat

        if board_info is not None:
            n = check_markers(bridge, board_info, mem_base, mem_bytes)
            print(f"  PL reads Linux's page markers at {n} addresses "
                  f"of {board_info['alloc_base']:#x}+{board_info['alloc_size']:#x}")

        # 2. ELA-triggered run over the whole ring.  Arm the ELA only once
        # the ring has wrapped, so the trigger lands in a full ring.
        value = 0x1234
        post = 20000 if not args.ddr else mem_bytes // 8   # a quarter of the ring
        rec.configure(DeepCaptureConfig(base=mem_base, size=mem_bytes, posttrigger=post))
        rec.arm(abort_running=True)
        deadline = time.monotonic() + 5.0
        while not rec.status() & 0x20:          # ring_full
            assert time.monotonic() < deadline, f"ring never filled, STATUS {rec.status():#x}"
            time.sleep(0.01)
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
        print(f"  read {mem_bytes // 1024} KB in {dt:.2f} s "
              f"({mem_bytes / dt / 1024:.1f} KB/s, "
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
        print("  window of 100 before and 50 after the trigger reads back the same")
        assert res.berr_count == 0 and not (res.overflow or res.axi_err), res.metadata()
        # The ELA saw the same counter: its capture must match the recorder's
        # samples around TRIG_IDX.
        ecap = ela.capture(timeout=2.0)
        at = res.trig_idx - 8 - res.first                   # ELA pretrigger is 8
        mine = res.samples[at:at + len(ecap.samples)]
        assert ecap.samples == mine, (
            f"ELA captured {[hex(v) for v in ecap.samples]}, recorder holds "
            f"{[hex(v) for v in mine]}")
        print(f"  ELA's own capture ({len(ecap.samples)} samples) matches the recorder's")
        if board_info is not None:
            out = board(args.board_cmd, "ring", "--end", str(res.end_idx),
                        "--trig", str(res.trig_idx), "--value", hex(value))
            assert out.get("ok") and out["base"] == mem_base, f"Linux side: {out}"
            print(f"  Linux reads all {out['checked']} samples at {mem_base:#x} "
                  "through /dev/mem, as expected")
        runs = res.run_count

        # 3. Small ring at a nonzero base, poisoned before each run, ended by
        # a forced TRIGGER or by ABORT.
        base, size = mem_base + 0x10000, 0x1000
        cap = size * 8 // info["sample_width"]
        guard = 64
        below_w = [0xDEAD0000 + i for i in range(guard)]
        above_w = [0xBEEF0000 + i for i in range(guard)]
        bridge.burst_write_range(base - 4 * guard, below_w)
        bridge.burst_write_range(base + size, above_w)
        poison = [0xA5A5A5A5] * (size // 4)
        partial = {"forced": 0, "aborted": 0}
        done = 0
        for i in range(4 * args.small_runs):
            if done >= args.small_runs and all(partial.values()):
                break
            kind = "forced" if i % 2 == 0 else "aborted"
            bridge.burst_write_range(base, poison)
            assert bridge.burst_read_range(base, len(poison)) == poison, "poison did not stick"
            if kind == "forced":
                post = 777 + 37 * i
                res = rec.capture(
                    DeepCaptureConfig(base=base, size=size, posttrigger=post,
                                      trigger_in=False),
                    force_trigger_after=0.02, timeout=5.0)
                assert res.trig_idx is not None and not res.problems, res.metadata()
                assert res.end_idx == res.trig_idx + post + 1, res.metadata()
            else:
                rec.configure(DeepCaptureConfig(base=base, size=size, posttrigger=0,
                                                trigger_in=False))
                run = rec.arm()
                time.sleep(0.01 + 0.003 * i)
                rec.abort(run=run)
                assert rec.wait_done(timeout=5.0)
                res = rec.read_result(run=run)
                assert res.aborted and res.trig_idx is None, res.metadata()
            assert res.flags["ring_full"] and res.end_idx > 2 * cap, res.metadata()
            assert len(res.samples) == cap, res.metadata()
            assert res.berr_count == 0 and not (res.overflow or res.axi_err), res.metadata()
            assert res.run_count == runs + 1, f"RUN_COUNT {res.run_count} after {runs}"
            runs = res.run_count
            assert (res.run["gen"], res.run["owner"], res.run["base"], res.run["size"]) == (
                rec.run.gen, rec.run.owner, base, size), f"RUN_* {res.run}, run {rec.run}"
            assert bridge.burst_read_range(base - 4 * guard, guard) == below_w, \
                "below ring written"
            assert bridge.burst_read_range(base + size, guard) == above_w, \
                "above ring written"
            bad = check_counter(res.samples, res.sample_width)
            assert bad is None, (f"small {kind} run {i}: sample {res.first + bad} is "
                                 f"{res.samples[bad]:#06x} after {res.samples[bad - 1]:#06x}")
            tail = res.end_idx % beat
            partial[kind] += tail != 0
            done += 1
            print(f"  small {kind:7} run {i:2}: STATUS {res.status:#x} END_IDX "
                  f"{res.end_idx}, last beat {tail or beat}/{beat} samples, ok")
        assert all(partial.values()), (
            f"no run of some kind ended on a partial beat: {partial}")
        print(f"Small ring: {done} runs, all fresh and consecutive; partial last beat in "
              f"{partial['forced']} forced and {partial['aborted']} aborted runs")

        # 4. A stale ARM_IF starts nothing; ABORT flushes what was recorded
        rec.configure(DeepCaptureConfig(base=mem_base, size=mem_bytes, posttrigger=0,
                                        trigger_in=False))
        gen0 = rec.run_settings()["gen"]
        seq = rec._rd(dcbmod._ADDR_SEQ)
        rec._wr(dcbmod._ADDR_POSTTRIG, 0)            # another session's write
        rec._wr(dcbmod._ADDR_ARM_IF, seq)
        st = rec._answer("ARM", 1.0)
        assert st & 0x400 and not st & 0x201, f"stale ARM_IF: STATUS {st:#x}"
        assert rec.run_settings()["gen"] == gen0, "a stale ARM_IF named a run"
        assert rec.status() & 0x8, "a stale ARM_IF ended the last run's results"
        run = rec.arm()
        time.sleep(0.02)
        rec._wr(dcbmod._ADDR_ABORT_IF, run.gen ^ 0x8000_0000)   # another run's
        st = rec._answer("ABORT", 1.0)
        assert st & 0x400 and st & 0x1 and not st & 0x100, \
            f"an ABORT_IF naming another run was carried out: STATUS {st:#x}"
        rec.abort(run=run)
        assert rec.wait_done(timeout=5.0)
        res = rec.read_result(run=run)
        print(f"Aborted run: STATUS {res.status:#x} END_IDX {res.end_idx}; "
              "a stale ARM_IF and an ABORT_IF naming another run were refused")
        assert res.aborted and res.trig_idx is None, res.metadata()
        assert not (res.overflow or res.axi_err), res.metadata()
        assert res.berr_count == 0 and res.run_count == runs + 1, res.metadata()
        check_run(res, "aborted run")
        rec.configure(DeepCaptureConfig(base=mem_base, size=mem_bytes, posttrigger=post))

        print(f"RUN_COUNT {res.run_count}, BERR_COUNT {res.berr_count}")
        print("PASS")
        return 0
    finally:
        # Never leave the recorder writing memory after a failed check.
        if rec is not None:
            try:
                if rec.status() & 0x3:          # busy or armed
                    rec.abort(any_run=True)     # whoever's: stop the DDR writes
                    rec.wait_done(timeout=2.0)
                    print(f"recorder aborted, STATUS {rec.status():#x}", file=sys.stderr)
            except Exception as exc:            # noqa: BLE001 - report, keep closing
                print(f"WARNING: could not abort the recorder: {exc}", file=sys.stderr)
        t.close()


if __name__ == "__main__":
    sys.exit(main())
