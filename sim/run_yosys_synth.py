#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that yosys can map the project Verilog RTL to FPGA flip-flops.

sim/run_yosys_check.py stops after `proc`, so it cannot see a register the
target has no flip-flop for.  Two steps find those:

1. Power-up against reset.  For the same runs, fail on a register whose
   initial value differs from its asynchronous reset value.  ECP5, Gowin,
   Nexus and Cyclone V flip-flops have no such mode, and yosys stops there
   with "unsupported initial value and async reset value combination".
2. Synthesis.  Run the real flow for those families on the wrappers and
   example tops that use them, and on both ELA cores.

It maps only: nothing is placed, and timing is not checked.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from run_verilator_lint import ROOT, SIM, STUBS
from run_yosys_check import (
    LIBDIRS,
    CheckRun,
    errors,
    lint_runs,
    manifest_runs,
    quoted,
    repo_relative,
)

LIBDIR_FLAGS = "".join(f" -libdir {repo_relative(d)}" for d in LIBDIRS)
INCDIR_FLAGS = "".join(f" -I{repo_relative(d)}" for d in LIBDIRS)
BRS100 = ROOT / "examples" / "brs_100_gw1nr9"

# Flip-flop cells with an asynchronous reset to a constant.
ASYNC_RESET_CELLS = ("$adff", "$adffe")

# Registers that differ and are not held to the rule, per module.  yosys
# cannot map them to the families above; no ECP5 or Gowin wrapper has one.
KNOWN_CONFLICTS = {
    # INIT=0 asks for it: the hub's Test-Logic-Reset input, with TLR_RESET_EN=1.
    "reset_sync": {"sync_ff"},
    # Only the Xilinx and Intel bridge wrappers have it.
    "fcapz_ejtaguart": {"rx_fifo_rst_sync1", "rx_fifo_rst_sync2"},
}


@dataclass(frozen=True)
class SynthRun:
    flow: str
    top: str
    sources: tuple[Path, ...]
    defines: tuple[str, ...] = ()
    params: dict[str, object] = field(default_factory=dict)

    @property
    def name(self) -> str:
        params = "".join(f" {k}={v}" for k, v in self.params.items())
        return f"{self.flow} {self.top}{params}"


def example_sources(example: Path, top: str) -> tuple[Path, ...]:
    """An example's sources.txt (paths from the repository root) and its top."""
    names = (example / "sources.txt").read_text(encoding="utf-8").split()
    return (*(ROOT / name for name in names), example / f"{top}.v")


def synth_runs() -> list[SynthRun]:
    rtl = ROOT / "rtl"
    runs = [
        SynthRun("synth_ecp5", top, (rtl / f"{top}.v",))
        for top in (
            "fcapz_ela_ecp5",
            "fcapz_ela_tiny_ecp5",
            "fcapz_eio_ecp5",
            "fcapz_axi_mon_ecp5",
            "fcapz_debug_multi_ecp5",
        )
    ]
    runs += [
        SynthRun("synth_gowin", top, example_sources(BRS100, top), ("FCAPZ_GOWIN_OSS",))
        for top in ("brs_100_gw1nr9_top", "brs_100_gw1nr9_manager_top")
    ]
    # Options that add registers with a nonzero reset value.
    features = {
        "SAMPLE_W": 40, "DEPTH": 64, "TRIG_STAGES": 2, "WIDE_TRIG": 1, "INPUT_PIPE": 1,
        "STARTUP_ARM": 1, "STOR_QUAL": 1, "NUM_SEGMENTS": 2,
    }
    for flow in ("synth_gowin", "synth_nexus", "synth_intel_alm -family cyclonev"):
        runs.append(SynthRun(flow, "fcapz_ela", (rtl / "fcapz_ela.v",), (), features))
        runs.append(SynthRun(flow, "fcapz_ela_tiny", (rtl / "fcapz_ela_tiny.v",)))
    return runs


def run_yosys(yosys: str, script_text: str, workdir: Path) -> tuple[bool, str]:
    script = workdir / "run.ys"
    script.write_text(script_text, encoding="utf-8")
    result = subprocess.run(
        [yosys, "-q", "-s", str(script)], cwd=ROOT, text=True, capture_output=True
    )
    return result.returncode == 0, result.stdout + result.stderr


def init_script(run: CheckRun, netlist: Path) -> str:
    stubs = [s for s in run.sources if s in STUBS]
    rtl = [s for s in run.sources if s not in STUBS]
    lines = []
    if stubs:
        lines.append("read_verilog -lib " + " ".join(quoted(s) for s in stubs))
    lines.append(f"read_verilog -sv{INCDIR_FLAGS} " + " ".join(quoted(s) for s in rtl))
    if run.params:
        sets = "".join(f" -set {k} {v}" for k, v in run.params.items())
        lines.append(f"chparam{sets} {run.top}")
    lines += [
        f"hierarchy -check -top {run.top}{LIBDIR_FLAGS}",
        "proc",
        f"write_json {quoted(netlist)}",
    ]
    return "\n".join(lines) + "\n"


def source_module(module: str) -> str:
    """The name in the source of a module yosys renamed for its parameters
    (``$paramod\\name\\P=...`` or ``$paramod$hash\\name``)."""
    return module.split("\\")[1] if module.startswith("$paramod") else module


def reset_conflicts(netlist: dict) -> list[str]:
    """Registers of a `proc` netlist that power up to one value and reset
    asynchronously to another, one line per signal, without KNOWN_CONFLICTS.
    An undefined initial value (x) conflicts with nothing."""
    conflicts = []
    for module, contents in netlist["modules"].items():
        initial: dict[int, str] = {}
        names: dict[int, list[str]] = {}
        known = KNOWN_CONFLICTS.get(source_module(module), set())
        for name, net in contents["netnames"].items():
            for bit in net["bits"]:
                names.setdefault(bit, []).append(name)
            # JSON strings are most significant bit first, bit lists last.
            for bit, value in zip(net["bits"], reversed(net["attributes"].get("init", ""))):
                if value in "01":
                    initial[bit] = value
        counts: dict[tuple[str, str, str], int] = {}
        for cell in contents["cells"].values():
            if cell["type"] not in ASYNC_RESET_CELLS:
                continue
            reset = reversed(cell["parameters"]["ARST_VALUE"])
            for bit, value in zip(cell["connections"]["Q"], reset):
                if initial.get(bit, value) == value or not known.isdisjoint(names[bit]):
                    continue
                # A name from the source, not one yosys made up ("$...").
                name = min(names[bit], key=lambda n: (n.startswith("$"), len(n)))
                key = (name, initial[bit], value)
                counts[key] = counts.get(key, 0) + 1
        conflicts += [
            f"{module}: {name} powers up {init}, resets to {reset} ({bits} bit(s))"
            for (name, init, reset), bits in counts.items()
        ]
    return conflicts


def check_init(yosys: str, run: CheckRun, workdir: Path) -> tuple[bool, list[str]]:
    """Return (elaborated, conflicts or yosys errors)."""
    netlist = workdir / "netlist.json"
    netlist.unlink(missing_ok=True)
    ok, output = run_yosys(yosys, init_script(run, netlist), workdir)
    if not ok or not netlist.exists():
        return False, errors(output)
    return True, reset_conflicts(json.loads(netlist.read_text(encoding="utf-8")))


def synth_script(run: SynthRun) -> str:
    defines = "".join(f" -D{d}" for d in run.defines)
    lines = [
        f"read_verilog -sv{INCDIR_FLAGS}{defines} " + " ".join(quoted(s) for s in run.sources)
    ]
    if run.params:
        sets = "".join(f" -set {k} {v}" for k, v in run.params.items())
        lines.append(f"chparam{sets} {run.top}")
    # hierarchy renames a top whose parameters were set; synth_* looks it up.
    lines += [
        f"hierarchy -top {run.top}{LIBDIR_FLAGS}",
        f"rename -top {run.top}",
        f"{run.flow} -top {run.top}",
    ]
    return "\n".join(lines) + "\n"


def run_self_test(yosys: str, workdir: Path) -> bool:
    top = "yosys_init_reset_bad"
    source = (SIM / f"{top}.v",)
    elaborated, found = check_init(yosys, CheckRun(top, top, source), workdir)
    ok = elaborated and len(found) == 1 and "bad powers up 0, resets to 1 (2 bit(s))" in found[0]
    mapped, output = run_yosys(yosys, synth_script(SynthRun("synth_ecp5", top, source)), workdir)
    ok = ok and not mapped and "cannot be legalized" in output
    print("[yosys] self-test ok: both steps reject a register that powers up unlike its reset"
          if ok else "[yosys] FAILED: self-test register was accepted")
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--self-test", action="store_true",
                        help="also prove both steps reject a conflicting register")
    parser.add_argument("--init-only", action="store_true", help="skip the synthesis step")
    args = parser.parse_args()

    yosys = shutil.which("yosys")
    if yosys is None:
        print("yosys not found on PATH", file=sys.stderr)
        sys.exit(127)

    ok = True
    inits = lint_runs() + manifest_runs()
    synths = [] if args.init_only else synth_runs()
    with tempfile.TemporaryDirectory(prefix="fcapz_yosys_synth_") as tmp:
        workdir = Path(tmp)
        for run in inits:
            elaborated, found = check_init(yosys, run, workdir)
            if found or not elaborated:
                print(f"[yosys] FAILED {run.name}:\n  " + "\n  ".join(found), flush=True)
                ok = False
        print(f"[yosys] power-up values compared with resets in {len(inits)} run(s)", flush=True)
        for run in synths:
            mapped, output = run_yosys(yosys, synth_script(run), workdir)
            print(f"[yosys] {'ok' if mapped else 'FAILED'} {run.name}", flush=True)
            if not mapped:
                print("\n".join(errors(output)))
                ok = False
        if args.self_test:
            ok = run_self_test(yosys, workdir) and ok
    if not ok:
        sys.exit(1)
    print(f"yosys synthesis check passed: {len(inits)} elaborations, {len(synths)} flow run(s).")


if __name__ == "__main__":
    main()
