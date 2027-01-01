#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Chili.CHIPS

"""Build the GateMateA1-EVB reference design with Yosys, nextpnr-himbaechel and gmpack.

Usage
-----
    python examples/gatemate_evb/build.py
        # NOTE: about 1 min; tools from the OSS CAD Suite on PATH

    python examples/gatemate_evb/build.py --seed 3
        # NOTE: another placer seed

Writes build/gatemate_evb/: the bitstream fcapz_gatemate_evb.bit, the stamped
probe map gatemate_evb.prob, routed.txt, timing.json and the tool logs.

Exit code 0 on success, non-zero otherwise.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parent
ROOT = EXAMPLE.parents[1]
OUTPUT = ROOT / "build" / EXAMPLE.name
DEVICE = "CCGM1A1"
TOP = "gatemate_evb_top"
BITNAME = "fcapz_gatemate_evb.bit"
PROBES = EXAMPLE / "gatemate_evb.prob"


def stamp_build_id() -> int:
    """Return the probe layout ID and write the stamped .prob next to the bitstream."""
    out = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "gen_fcapz_build_id.py"),
         "--probe-file", str(PROBES),
         "--output-probes", str(OUTPUT / PROBES.name)],
        cwd=ROOT, check=True, capture_output=True, text=True,
    )
    return int(out.stdout.strip())


def check_timing(report: Path) -> dict:
    clocks = json.loads(report.read_text(encoding="utf-8"))["fmax"]
    if not clocks:
        raise RuntimeError("nextpnr timed no clock; check gatemate_evb.sdc")
    for clock, timing in clocks.items():
        if timing["achieved"] < timing["constraint"]:
            raise RuntimeError(
                f"{clock}: {timing['achieved']:.2f} MHz misses "
                f"the {timing['constraint']:.2f} MHz constraint"
            )
    return clocks


def summary(report: Path) -> None:
    data = json.loads(report.read_text(encoding="utf-8"))
    for clock, timing in sorted(data["fmax"].items()):
        print(f"[build.py] {clock}: Fmax {timing['achieved']:.2f} MHz "
              f"(constraint {timing['constraint']:.2f} MHz)")
    used = data["utilization"]
    for res in ("CPE_LT", "CPE_FF", "CPE_ADDF", "CPE_ADDF2", "CPE_RAMIO", "RAM_HALF", "GPIO"):
        if res in used:
            avail = used[res]["available"]
            print(f"[build.py] {res}: {used[res]['used']}" + (f" / {avail}" if avail else ""))


def build(seed: int) -> int:
    for tool in ("yosys", "nextpnr-himbaechel", "gmpack"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} is missing from PATH; activate the OSS CAD Suite")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    build_id = stamp_build_id()
    print(f"[build.py] BUILD_ID 0x{build_id:08X} ({OUTPUT / PROBES.name})")

    sources = (EXAMPLE / "sources.txt").read_text(encoding="utf-8").split()
    sources.append((EXAMPLE / f"{TOP}.v").relative_to(ROOT).as_posix())
    synth_json = OUTPUT / "synth.json"
    route = OUTPUT / "routed.txt"
    report = OUTPUT / "timing.json"
    bitfile = OUTPUT / BITNAME

    # FCAPZ_BUILD_ID as a define: rtl/fcapz_build_id.vh only sets it when it
    # is undefined.  A generated header on the include path does not work
    # here: Yosys opens the copy next to the including file (rtl/) first.
    synth_script = (
        f"read_verilog -sv -DFCAPZ_BUILD_ID=32'h{build_id:08X} -Irtl {' '.join(sources)}; "
        f"synth_gatemate -top {TOP} -luttree -nomx8 -json {synth_json.as_posix()}"
    )
    subprocess.run(
        ["yosys", "-q", "-l", str(OUTPUT / "yosys.log"), "-p", synth_script],
        cwd=ROOT, check=True,
    )
    subprocess.run([
        "nextpnr-himbaechel", "--device", DEVICE, "--json", str(synth_json),
        "--vopt", f"ccf={EXAMPLE / 'gatemate_evb.ccf'}",
        "--sdc", str(EXAMPLE / "gatemate_evb.sdc"),
        "--vopt", f"out={route}", "--seed", str(seed),
        "--report", str(report), "-l", str(OUTPUT / "nextpnr.log"), "-q",
    ], cwd=ROOT, check=True)
    check_timing(report)
    subprocess.run(["gmpack", str(route), str(bitfile)], cwd=ROOT, check=True)

    summary(report)
    print(f"[build.py] success: {bitfile}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--seed", type=int, default=1, help="nextpnr placer seed (default 1)")
    args = parser.parse_args()
    try:
        return build(args.seed)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[build.py] error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
