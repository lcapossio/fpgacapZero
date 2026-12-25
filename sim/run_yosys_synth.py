#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that yosys can map the project RTL to FPGA flip-flops.

sim/run_yosys_check.py stops after `proc`, so it cannot see a register the
target has no flip-flop for.  Two steps find those:

1. Power-up against reset.  For the same runs, and the ELA builds of step 2,
   fail on a register whose initial value differs from its asynchronous reset
   value.  ECP5, Gowin, Nexus and Cyclone V flip-flops have no such mode, and
   yosys stops there with "unsupported initial value and async reset value
   combination".  In the ELA cores a register with an asynchronous reset must
   also have an initial value, except the tables in NO_INITIAL_VALUE.
   Synchronous resets are not compared: yosys folds them into the data path,
   and any flip-flop can do them.
2. Synthesis.  Run the real flow for those families, and iCE40, on the
   wrappers and example tops that use them, and on both ELA cores.

The ELA cores are checked in Verilog and in VHDL, which yosys reads through
its GHDL plugin (part of OSS CAD Suite); everything else in Verilog.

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

VHDL = ROOT / "rtl" / "vhdl"
VHDL_ELA = {
    top: (
        VHDL / "pkg" / "fcapz_pkg.vhd",
        VHDL / "pkg" / "fcapz_util_pkg.vhd",
        VHDL / "core" / "fcapz_dpram.vhd",
        VHDL / "core" / f"{top}.vhd",
    )
    for top in ("fcapz_ela", "fcapz_ela_tiny")
}

# Flip-flop cells with an asynchronous reset, and the side that has its value:
# a parameter, or an input that GHDL leaves as a constant expression.
ASYNC_RESET_CELLS = {
    "$adff": "ARST_VALUE", "$adffe": "ARST_VALUE", "$aldff": "AD", "$aldffe": "AD",
}

# Registers that power up 0, reset to 1 and are not held to the rule, per
# module.  yosys cannot map them to the families above; no ECP5 or Gowin
# wrapper has one.
KNOWN_CONFLICTS = {
    # Only an INIT=0 synchronizer, which asks for it: the hub's
    # Test-Logic-Reset input.  It goes unused unless TLR_RESET_EN=1.
    "reset_sync": {"sync_ff"},
    # Only the Xilinx and Intel bridge wrappers have it.
    "fcapz_ejtaguart": {"rx_fifo_rst_sync1", "rx_fifo_rst_sync2"},
}

# ELA tables written over JTAG.  Libero maps them to RAM and rejects initial
# values (MF682), so they must have none.
NO_INITIAL_VALUE = ("jtag_seq_value_a", "jtag_seq_mask_a", "jtag_seq_value_b", "jtag_seq_mask_b")
ELA_CORES = ("fcapz_ela", "fcapz_ela_tiny")

# Integers of the ELA cores' reset loops, which yosys keeps as registers no
# one reads.  The same goes for the variables of a function ("$func$").
LOOP_INDICES = {"s", "seg_i", "hi", "rb_jtag_i", "latch_cfg.si"}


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
        vhdl = " (VHDL)" if is_vhdl(self.sources) else ""
        return f"{self.flow} {self.top}{vhdl}{params}"


def is_vhdl(sources: tuple[Path, ...]) -> bool:
    return sources[-1].suffix == ".vhd"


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
        SynthRun("synth_ecp5", "fcapz_ela_axi", (rtl / "fcapz_ela_axi.v",), (), {"LOCK_EN": 1}),
        SynthRun("synth_ecp5", "fcapz_eio_axil", (rtl / "fcapz_eio_axil.v",)),
    ]
    runs += [
        SynthRun("synth_gowin", top, example_sources(BRS100, top), ("FCAPZ_GOWIN_OSS",))
        for top in ("brs_100_gw1nr9_top", "brs_100_gw1nr9_manager_top")
    ]
    ela = (rtl / "fcapz_ela.v",)
    tiny = (rtl / "fcapz_ela_tiny.v",)
    # Options that add registers with a nonzero reset value.
    features = {
        "SAMPLE_W": 40, "DEPTH": 64, "TRIG_STAGES": 2, "WIDE_TRIG": 1, "INPUT_PIPE": 1,
        "STARTUP_ARM": 1, "STOR_QUAL": 1, "NUM_SEGMENTS": 2, "EXT_TRIG_EN": 1,
        "DEFAULT_TRIG_EXT": 2,
    }
    tiny_features = {"SAMPLE_W": 32, "DEPTH": 64, "STARTUP_ARM": 1}
    for flow in (
        "synth_ecp5", "synth_gowin", "synth_nexus", "synth_intel_alm -family cyclonev",
    ):
        runs.append(SynthRun(flow, "fcapz_ela", ela, (), features))
        runs.append(SynthRun(flow, "fcapz_ela_tiny", tiny, (), tiny_features))
    # iCE40 flip-flops only power up 0: yosys inverts the others.
    runs.append(SynthRun("synth_ice40", "fcapz_ela", ela, (), {**features, "READBACK_RAM": 0}))
    runs.append(SynthRun("synth_ice40", "fcapz_ela_tiny", tiny, (), tiny_features))
    for flow in ("synth_ecp5", "synth_gowin"):
        runs.append(SynthRun(flow, "fcapz_ela", VHDL_ELA["fcapz_ela"], (), features))
        runs.append(SynthRun(flow, "fcapz_ela_tiny", VHDL_ELA["fcapz_ela_tiny"], (), tiny_features))
    return runs


def ela_init_runs(synths: list[SynthRun]) -> list[CheckRun]:
    """Step 1 runs for the ELA builds step 2 maps, and for parameter sets with
    other reset values: each external trigger default, also as a one-bit
    override (its bit 1 must not read X), and masks of other widths."""
    sets = [
        {"EXT_TRIG_EN": 1, "DEFAULT_TRIG_EXT": 3, "TRIG_STAGES": 3, "DUAL_COMPARE": 0},
        {"EXT_TRIG_EN": 1, "DEFAULT_TRIG_EXT": "1'b1", "SAMPLE_W": 1, "DECIM_EN": 1},
        {"SAMPLE_W": 64, "WIDE_TRIG": 1, "TRIG_STAGES": 4, "STOR_QUAL": 1, "RLE_W": 8},
        {"SAMPLE_W": 64, "TRIG_STAGES": 2, "DUAL_COMPARE": 0, "PROBE_MUX_W": 128},
        {"SAMPLE_W": 64, "WIDE_TRIG": 1, "INPUT_PIPE": 2, "STOR_QUAL": 1, "DECIM_EN": 1},
        {},
    ]
    runs = {run.name.split(" ", 1)[1]: CheckRun(run.name, run.top, run.sources, run.params)
            for run in synths if run.top in ELA_CORES}
    for params in sets:
        for source in ((ROOT / "rtl" / "fcapz_ela.v",), VHDL_ELA["fcapz_ela"]):
            if is_vhdl(source):
                # GHDL's synthesis crashes on any RLE_W but 0 (internal error).
                # DEFAULT_TRIG_EXT is an integer there.
                params = {k: 1 if v == "1'b1" else v for k, v in params.items() if k != "RLE_W"}
            run = SynthRun("init", "fcapz_ela", source, (), params)
            runs[run.name] = CheckRun(run.name, run.top, source, params)
    for source in ((ROOT / "rtl" / "fcapz_ela_tiny.v",), VHDL_ELA["fcapz_ela_tiny"]):
        for params in ({}, {"STARTUP_ARM": 1}, {"SAMPLE_W": 32}):
            run = SynthRun("init", "fcapz_ela_tiny", source, (), params)
            runs[run.name] = CheckRun(run.name, run.top, source, params)
    return list(runs.values())


def run_yosys(yosys: str, script_text: str, workdir: Path) -> tuple[bool, str]:
    script = workdir / "run.ys"
    script.write_text(script_text, encoding="utf-8")
    result = subprocess.run(
        [yosys, "-q", "-s", str(script)], cwd=ROOT, text=True, capture_output=True
    )
    return result.returncode == 0, result.stdout + result.stderr


def read_vhdl(run: CheckRun | SynthRun, workdir: Path) -> list[str]:
    """Elaborate a VHDL run.  --latches: the RLE outputs of a build without
    RLE hold their value.  opt_expr works out the constants GHDL leaves."""
    generics = "".join(f" -g{k}={v}" for k, v in run.params.items())
    sources = " ".join(repo_relative(s) for s in run.sources)
    return [
        "plugin -i ghdl",
        f"ghdl --std=08 --latches --workdir={workdir.as_posix()}{generics} {sources} -e {run.top}",
        "opt_expr",
    ]


def init_script(run: CheckRun, netlist: Path) -> str:
    if is_vhdl(run.sources):
        lines = [*read_vhdl(run, netlist.parent), f"write_json {quoted(netlist)}"]
        return "\n".join(lines) + "\n"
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


def base_name(name: str) -> str:
    """A signal without scope or array index.  yosys names an array register
    "table[0]", one in a generate block "block.table[0]"."""
    return name.split(".")[-1].split("[")[0].lstrip("\\")


def init_parameter_is_zero(contents: dict) -> bool:
    """Whether a module was elaborated with INIT=0."""
    value = contents.get("parameter_default_values", {}).get("INIT", "1")
    return set(value) == {"0"}


def reset_conflicts(netlist: dict, strict: tuple[str, ...] = ELA_CORES) -> list[str]:
    """Registers of a `proc` netlist that power up to one value and reset
    asynchronously to another, one line per signal, without KNOWN_CONFLICTS.
    An undefined initial value (x) conflicts with nothing, except in the
    modules of ``strict``, where every register needs one unless it is listed
    in NO_INITIAL_VALUE, and where an undefined reset value is an error too.
    LOOP_INDICES and function variables do not count there."""
    conflicts = []
    for module, contents in netlist["modules"].items():
        initial: dict[int, str] = {}
        names: dict[int, list[str]] = {}
        source = source_module(module)
        known = KNOWN_CONFLICTS.get(source, set())
        if source == "reset_sync" and not init_parameter_is_zero(contents):
            known = set()
        for name, net in contents["netnames"].items():
            for bit in net["bits"]:
                names.setdefault(bit, []).append(name)
            # JSON strings are most significant bit first, bit lists last.
            for bit, value in zip(net["bits"], reversed(net["attributes"].get("init", ""))):
                if value in "01":
                    initial[bit] = value
        tables = {bit for bit, found in names.items()
                  if source in strict and any(base_name(n) in NO_INITIAL_VALUE for n in found)}
        if tables & initial.keys():
            conflicts.append(f"{module}: a table of NO_INITIAL_VALUE has an initial value")
        for cell in contents["cells"].values():
            parameters = cell.get("parameters", {})
            memory = base_name(parameters.get("MEMID", ""))
            if source not in strict or memory not in NO_INITIAL_VALUE:
                continue
            # A memory's contents: cells of their own, or a parameter of "$mem".
            if cell["type"].startswith("$meminit") or set(parameters.get("INIT", "x")) & {"0", "1"}:
                conflicts.append(f"{module}: {memory} has an initial value")
        counts: dict[tuple[str, str, str], int] = {}
        for cell in contents["cells"].values():
            if cell["type"] not in ASYNC_RESET_CELLS:
                continue
            side = ASYNC_RESET_CELLS[cell["type"]]
            if side == "AD":  # constant bits are "0" and "1", others numbers
                reset = [b if b in ("0", "1") else "x" for b in cell["connections"]["AD"]]
            else:
                reset = reversed(cell["parameters"][side])
            for bit, value in zip(cell["connections"]["Q"], reset):
                # A name from the source, not one yosys made up ("$...").
                name = min(names[bit], key=lambda n: ("$" in n, len(n)))
                power_up = initial.get(bit, "x")
                if value != "x" and (power_up == value or bit in tables):
                    continue
                # yosys' own temporaries ("$...") have neither value.
                if "x" in (power_up, value) and (
                    source not in strict or "$func$" in name or name in LOOP_INDICES
                    or ("$" in name and power_up == value)
                ):
                    continue
                if (power_up, value) == ("0", "1") and not known.isdisjoint(names[bit]):
                    continue
                key = (name, power_up, value)
                counts[key] = counts.get(key, 0) + 1
        conflicts += [
            f"{module}: {name} powers up {init}, resets to {reset} ({bits} bit(s))"
            for (name, init, reset), bits in counts.items()
        ]
    return conflicts


def check_init(
    yosys: str, run: CheckRun, workdir: Path, strict: tuple[str, ...] = ELA_CORES
) -> tuple[bool, list[str]]:
    """Return (elaborated, conflicts or yosys errors)."""
    netlist = workdir / "netlist.json"
    netlist.unlink(missing_ok=True)
    ok, output = run_yosys(yosys, init_script(run, netlist), workdir)
    if not ok or not netlist.exists():
        return False, errors(output)
    contents = json.loads(netlist.read_text(encoding="utf-8"))
    missing = missing_registers(contents, run.top, strict)
    if run.top == "fcapz_ela" and int(run.params.get("TRIG_STAGES", 1)) > 1:
        missing += missing_tables(contents, bool(run.params.get("DUAL_COMPARE", 1)))
    return True, missing + reset_conflicts(contents, strict)


def missing_registers(netlist: dict, top: str, strict: tuple[str, ...]) -> list[str]:
    """An error if a ``strict`` top has no register to compare: it is missing
    from the netlist, or yosys uses a cell type this script does not know."""
    if top not in strict or any(
        cell["type"] in ASYNC_RESET_CELLS
        for module, contents in netlist["modules"].items() if source_module(module) == top
        for cell in contents["cells"].values()
    ):
        return []
    return [f"{top}: no register with an asynchronous reset found"]


def missing_tables(netlist: dict, dual_compare: bool) -> list[str]:
    """The tables of NO_INITIAL_VALUE that fcapz_ela in a sequencer build does
    not show under their names: reset_conflicts() would not check them."""
    modules = [contents for module, contents in netlist["modules"].items()
               if source_module(module) == "fcapz_ela"]
    found = {base_name(name) for contents in modules for name in contents["netnames"]}
    found |= {base_name(cell.get("parameters", {}).get("MEMID", ""))
              for contents in modules for cell in contents["cells"].values()}
    return [f"fcapz_ela: table {name} not found" for name in NO_INITIAL_VALUE
            if name not in found and (dual_compare or not name.endswith("_b"))]


def synth_script(run: SynthRun, workdir: Path) -> str:
    if is_vhdl(run.sources):
        return "\n".join([*read_vhdl(run, workdir), f"{run.flow} -top {run.top}"]) + "\n"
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


def check_rules() -> list[str]:
    """Hand-made netlists of one register, or one memory, in an ELA core:
    return those reset_conflicts() and missing_registers() judge wrongly."""
    core = ELA_CORES[0]

    def module(name="reg_q", init="", reset="1", kind="$adff", memory=None) -> dict:
        cells = {}
        if kind:
            cells["ff"] = {"type": kind, "parameters": {"ARST_VALUE": reset},
                           "connections": {"Q": [2], "AD": [reset]}}
        if memory:
            cells["mem"] = {"type": memory[0],
                            "parameters": {"MEMID": f"\\{memory[1]}", "INIT": memory[2]}}
        net = {"bits": [2], "signed": 1, "attributes": {"init": init} if init else {}}
        return {"modules": {core: {"cells": cells, "netnames": {name: net}}}}

    table = NO_INITIAL_VALUE[0]
    cases = {  # description: (netlist, accepted)
        "equal values": (module(init="1"), True),
        "other value": (module(init="0"), False),
        "no initial value, signed": (module(), False),
        "no initial value, generated name": (module("$auto$1"), False),
        "neither value, generated name": (module("$auto$1", reset="x"), True),
        "neither value": (module(reset="x"), False),
        "no initial value, loop index": (module("seg_i"), True),
        "no initial value, $aldff": (module(kind="$aldff"), False),
        "undefined reset value": (module(init="1", reset="x"), False),
        "table": (module(f"{table}[0]"), True),
        "table, undefined reset value": (module(f"{table}[0]", reset="x"), False),
        "table, initial value": (module(f"{table}[0]", init="1"), False),
        "scoped table, initial value": (module(f"g_seq.{table}[0]", init="1"), False),
        "table in an indexed scope, initial value": (
            module(f"g_stage[1].{table}[0]", init="1"), False),
        "scoped table in RAM, initial value": (
            module(init="1", memory=("$mem_v2", f"g_seq.{table}", "x0")), False),
        "table in RAM": (module(init="1", memory=("$mem_v2", table, "xx")), True),
        "table in RAM, initial value": (module(init="1", memory=("$mem_v2", table, "x0")), False),
        "table, $meminit": (module(init="1", memory=("$meminit_v2", table, "x")), False),
        "other RAM, initial value": (module(init="1", memory=("$mem_v2", "mem", "00")), True),
        "no register": (module(kind=None), False),
        "no module": ({"modules": {}}, False),
    }
    wrong = [what for what, (netlist, accepted) in cases.items()
             if (not reset_conflicts(netlist) + missing_registers(netlist, core, ELA_CORES))
             != accepted]
    if len(missing_tables(module(f"{table}[0]"), True)) != len(NO_INITIAL_VALUE) - 1:
        wrong.append("missing table")
    helper = {"modules": {"helper": module(f"{table}[0]")["modules"][core]}}
    if len(missing_tables(helper, True)) != len(NO_INITIAL_VALUE):
        wrong.append("table in another module")
    return wrong


def run_self_test(yosys: str, workdir: Path) -> bool:
    """Prove that step 1 names exactly the bad registers of the fixture, in
    both directions and with the number of bits, that step 2 rejects it for that reason,
    and that both accept the same module with the registers corrected."""
    top = "yosys_init_reset_bad"
    source = (SIM / f"{top}.v",)
    fixed = {"FIXED": 1}
    expected = {
        "low powers up 0, resets to 1 (1 bit(s))",
        "high powers up 1, resets to 0 (1 bit(s))",
        "none powers up x, resets to 1 (1 bit(s))",
    }
    ok, found = check_init(yosys, CheckRun(top, top, source), workdir, (top,))
    ok = ok and {line.split(": ", 1)[1] for line in found} == expected
    elaborated, found = check_init(yosys, CheckRun(top, top, source, fixed), workdir, (top,))
    ok = ok and elaborated and not found
    run = SynthRun("synth_ecp5", top, source)
    mapped, output = run_yosys(yosys, synth_script(run, workdir), workdir)
    ok = ok and not mapped and "initial value and async reset value combination" in output
    run = SynthRun("synth_ecp5", top, source, (), fixed)
    ok = ok and run_yosys(yosys, synth_script(run, workdir), workdir)[0]
    wrong = check_rules()
    if wrong:
        print(f"[yosys] misjudged: {', '.join(wrong)}")
        ok = False
    print("[yosys] self-test ok: both steps reject registers that power up unlike their reset, "
          "and accept them corrected" if ok else "[yosys] FAILED: self-test")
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
    synths = synth_runs()
    inits = lint_runs() + manifest_runs() + ela_init_runs(synths)
    if args.init_only:
        synths = []
    with tempfile.TemporaryDirectory(prefix="fcapz_yosys_synth_") as tmp:
        workdir = Path(tmp)
        for run in inits:
            elaborated, found = check_init(yosys, run, workdir)
            if found or not elaborated:
                print(f"[yosys] FAILED {run.name}:\n  " + "\n  ".join(found), flush=True)
                ok = False
        print(f"[yosys] power-up values compared with resets in {len(inits)} run(s)", flush=True)
        for run in synths:
            mapped, output = run_yosys(yosys, synth_script(run, workdir), workdir)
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
