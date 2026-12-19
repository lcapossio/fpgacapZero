#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that each clock of the vendor wrappers reaches its loads through one buffer.

Without `-flatten`, the yosys flows that insert clock buffers do it module by
module. A module that passes its clock back out makes them chain two, and the
registers behind the second buffer are then clocked late: register reads fail
on hold, at any TCK rate (issue 108). Simulation and setup timing cannot show
this, so this gate synthesizes the wrapper targets of sim/run_verilator_lint.py
without flattening and inspects the mapped netlist.

Not covered: ECP5 and Gowin, whose flows insert no clock buffers, and PolarFire,
whose flow rejects the initialized flip-flops these wrappers use.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from run_verilator_lint import RTL, ROOT, SIM, STUBS
from run_yosys_check import LIBDIRS, CheckRun, errors, lint_runs, quoted, repo_relative

TAPS = RTL / "jtag_tap"


@dataclass(frozen=True)
class Flow:
    """A yosys flow that inserts clock buffers, and the wrappers it is run on."""

    name: str
    taps: tuple[Path, ...]
    synth: str
    # Clock buffers with one input. A clock mux is none: its output has no one source.
    buffers: tuple[str, ...]
    input_buffers: tuple[str, ...]
    # "Cell type.pin" of the outputs that carry the JTAG clock: one clock for all cells.
    tck_pin: str | None = None
    # Input ports that carry the JTAG clock, for a TAP outside the RTL: one clock each.
    tck_port: str | None = None
    # Vendor primitives from sim/ that the flow's own library lacks.
    stubs: tuple[Path, ...] = ()
    # The flow cannot map some initial values; they do not affect the clocks.
    drop_init: bool = False
    # A capture depth for a flow that builds the sample memory from registers.
    depth: int | None = None


XILINX = Flow(
    "xilinx",
    # The UltraScale wrappers use the 7-series TAP underneath.
    (TAPS / "jtag_tap_xilinx7.v", TAPS / "jtag_tap_xilinxus.v"),
    "synth_xilinx -arch xc7",
    ("BUFG", "BUFGCE", "BUFH", "BUFHCE", "BUFR"),
    ("IBUF",),
    tck_pin=r"BSCANE2\.TCK",
    stubs=(SIM / "xpm_fifo_async_stub.v",),
)
EFINIX = Flow(
    "efinix",
    (TAPS / "jtag_tap_efinix.v",),
    "synth_efinix -noflatten",
    ("EFX_GBUFCE",),
    ("EFX_IBUF",),
    tck_port=r"jtag\d_tck",
)
FLOWS = (
    XILINX,
    EFINIX,
    Flow(
        "intel",
        (TAPS / "jtag_tap_intel.v",),
        "synth_intel_alm -noflatten -family cyclonev",
        ("MISTRAL_CLKBUF",),
        ("MISTRAL_IB",),
        tck_pin=r"sld_virtual_jtag\.tck",
        stubs=(SIM / "sld_virtual_jtag_stub.v",),
        drop_init=True,
        depth=64,
    ),
)
# These make TCK in a register instead of a vendor TAP; any flow that inserts buffers will do.
# Nowhere else may a clock come from a register.
UART = replace(XILINX, name="uart", taps=(), tck_pin=r"FD[RCPS]E\.Q")
UART_TOPS = ("fcapz_ela_uart", "fcapz_ela_tiny_uart")
# "Cell type.pin" of the clock inputs that the cell library does not mark: those of
# the vendor stubs, and latch gates.
CLOCK_PIN = re.compile(r"clk\d?$|^LD\w*\.G$", re.IGNORECASE)
# Yosys constant bits in a JSON netlist.
CONSTANTS = ("0", "1", "x", "z")


def clock_runs() -> list[tuple[Flow, CheckRun]]:
    lint = lint_runs()
    # No lint target covers the full Xilinx ELA with its burst engine on a second chain.
    ela = next(run for run in lint if run.name == "fcapz_ela_xilinx7")
    params = {**ela.params, "SINGLE_CHAIN_BURST": 0}
    lint.append(CheckRun("fcapz_ela_xilinx7_two_chain", ela.top, ela.sources, params))
    uart = [(UART, run) for run in lint if run.top in UART_TOPS]
    return uart + [
        (flow, run)
        for flow in FLOWS
        for run in lint
        if set(flow.taps) & set(run.sources) and run.top not in {tap.stem for tap in flow.taps}
    ]


def yosys_script(flow: Flow, run: CheckRun, netlist: Path) -> str:
    stubs = [s for s in run.sources if s in flow.stubs]
    rtl = [s for s in run.sources if s not in STUBS]
    lines = []
    if stubs:
        lines.append("read_verilog -lib " + " ".join(quoted(s) for s in stubs))
    lines.append(
        f"read_verilog -sv -I{repo_relative(RTL)} " + " ".join(quoted(s) for s in rtl)
    )
    params = dict(run.params)
    if flow.depth and re.search(r"parameter\s+DEPTH\b", run.sources[-1].read_text("utf-8")):
        params["DEPTH"] = flow.depth
    if params:
        sets = "".join(f" -set {k} {v}" for k, v in params.items())
        lines.append(f"chparam{sets} {run.top}")
    libdirs = "".join(f" -libdir {repo_relative(d)}" for d in LIBDIRS)
    lines += [
        # Finds modules the target does not list.
        f"hierarchy -top {run.top}{libdirs}",
        *(("proc", "setattr -unset init w:*") if flow.drop_init else ()),
        f"{flow.synth} -top {run.top}",
        # Only now, after the buffers are in: one module is easier to trace.
        # flatten would skip a kept module and hide the clocks inside it.
        "setattr -unset keep_hierarchy",
        "setattr -mod -unset keep_hierarchy",
        "flatten",
        "clean",
        f"write_json {quoted(netlist)}",
    ]
    return "\n".join(lines) + "\n"


def clock_pins(netlist: dict) -> set[tuple[str, str]]:
    """(Cell type, pin) of the clock inputs, as marked in the flow's cell library."""
    return {
        (cell, pin)
        for cell, module in netlist["modules"].items()
        for pin, net in module["netnames"].items()
        if "clkbuf_sink" in net["attributes"]
    }


def clock_tree_problems(flow: Flow, netlist: dict, top: str) -> list[str]:
    """Clocks of a flat netlist with a wrong source or more than one buffer to a load."""
    module = netlist["modules"][top]
    marked = clock_pins(netlist)
    names: dict[object, str] = {}
    # Names from the RTL first, those that yosys made up ("$...") last.
    for name, net in sorted(module["netnames"].items(), key=lambda n: n[0].startswith("$")):
        for bit in net["bits"]:
            names.setdefault(bit, name)

    # A clock may start at an input port or where the flow says TCK does.
    sources = set()
    tck_ports = set()
    for name, port in module["ports"].items():
        if port["direction"] == "input":
            sources.update(port["bits"])
            if flow.tck_port and re.fullmatch(flow.tck_port, name):
                tck_ports.update(port["bits"])

    driver: dict[object, tuple[object, int]] = {}  # buffer output -> input, clock buffers
    tck_pins = set()
    loads: dict[object, int] = {}
    for cell in module["cells"].values():
        kind, pins = cell["type"], cell["connections"]
        if kind in flow.buffers or kind in flow.input_buffers:
            source = next(pins[p] for p in ("I", "A", "PAD") if p in pins)
            output = next(pins[p] for p in ("O", "Q") if p in pins)
            driver[output[0]] = source[0], int(kind in flow.buffers)
            continue
        for pin, bits in pins.items():
            if flow.tck_pin and re.fullmatch(flow.tck_pin, f"{kind}.{pin}"):
                tck_pins.update(bits)
            if (kind, pin) in marked or CLOCK_PIN.search(f"{kind}.{pin}"):
                for bit in bits:
                    if bit not in CONSTANTS:
                        loads[bit] = loads.get(bit, 0) + 1

    if not loads:
        return ["no clocked cell found: the check saw nothing"]
    trees: dict[object, list[tuple[object, int, int]]] = {}
    for net, count in loads.items():
        root, depth = net, 0
        while root in driver:
            root, buffers = driver[root]
            depth += buffers
        # Every TAP cell outputs the same TCK.
        trees.setdefault("TCK" if root in tck_pins else root, []).append((net, depth, count))

    problems = []
    if "TCK" not in trees and not tck_ports & trees.keys():
        problems.append("no register is clocked from TCK: the check saw nothing")
    for root, branches in trees.items():
        # The net before a buffer may have only a made-up name: use the one behind it.
        aliases = [names[net] for net in (root, *(b[0] for b in branches)) if net in names]
        name = next((n for n in aliases if not n.startswith("$")), aliases[0])
        if root == "TCK":
            name = root
        if root != "TCK" and root not in sources:
            problems.append(f"clock {name} comes from logic or a clock mux")
        detail = ", ".join(
            f"{count} loads on {names.get(net, net)} behind {depth} buffer(s)"
            for net, depth, count in sorted(branches, key=lambda b: b[1])
        )
        if len(branches) > 1:
            problems.append(f"clock {name} is split: {detail}")
        elif branches[0][1] > 1:
            problems.append(f"clock {name} has buffers in series: {detail}")
    return problems


def check_run(yosys: str, flow: Flow, run: CheckRun, workdir: Path) -> tuple[bool, list[str]]:
    """Return (synthesized, problems or yosys error lines)."""
    netlist = workdir / f"{run.name}.json"
    script = workdir / f"{run.name}.ys"
    script.write_text(yosys_script(flow, run, netlist), encoding="utf-8")
    result = subprocess.run(
        [yosys, "-q", "-s", str(script)], cwd=ROOT, text=True, capture_output=True
    )
    if result.returncode != 0 or not netlist.exists():
        return False, errors(result.stdout + result.stderr)
    mapped = json.loads(netlist.read_text(encoding="utf-8"))
    return True, clock_tree_problems(flow, mapped, run.top)


def run_self_test(yosys: str, workdir: Path) -> bool:
    source = SIM / "yosys_forwarded_clock_bad.v"
    ok = True
    no_tck = "no register is clocked from TCK"
    for flow, top, expected in (
        (XILINX, "yosys_forwarded_clock_bad", "clock TCK is split"),
        (XILINX, "yosys_forwarded_ddr_clock_bad", "clock TCK is split"),
        (XILINX, "yosys_series_buffers_bad", "clock TCK has buffers in series"),
        (XILINX, "yosys_derived_clock_bad", "clock .+ comes from logic"),
        (XILINX, "yosys_divided_clock_bad", "clock .+ comes from logic"),
        (XILINX, "yosys_lutram_clock_bad", "clock .+ comes from logic"),
        (XILINX, "yosys_muxed_clock_bad", "clock .+ comes from logic"),
        (XILINX, "yosys_no_tap_bad", no_tck),
        (EFINIX, "yosys_no_tap_bad", no_tck),
        (UART, "yosys_no_tap_bad", no_tck),
    ):
        synthesized, lines = check_run(yosys, flow, CheckRun(top, top, (source,)), workdir)
        if synthesized and any(re.match(expected, line) for line in lines):
            print(f"[clock-tree] self-test ok ({flow.name}): {lines[0]}")
            continue
        print(f"[clock-tree] FAILED: self-test did not reject {top} ({flow.name})")
        print("\n".join(lines))
        ok = False
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="also prove the gate rejects known bad clock trees",
    )
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="parallel yosys runs")
    parser.add_argument("names", nargs="*", help="targets to check (default: all)")
    args = parser.parse_args()

    yosys = shutil.which("yosys")
    if yosys is None:
        print("yosys not found on PATH", file=sys.stderr)
        sys.exit(127)
    version = subprocess.run([yosys, "-V"], text=True, capture_output=True).stdout
    print(f"[clock-tree] {version.strip()}")

    runs = clock_runs()
    unknown = set(args.names) - {run.name for _, run in runs}
    if unknown:
        parser.error(f"unknown target(s): {', '.join(sorted(unknown))}")
    if args.names:
        runs = [(flow, run) for flow, run in runs if run.name in args.names]

    ok = True
    with tempfile.TemporaryDirectory(prefix="fcapz_clock_tree_") as tmp:
        workdir = Path(tmp)
        with ThreadPoolExecutor(args.jobs) as pool:
            results = pool.map(lambda job: check_run(yosys, *job, workdir), runs)
            for (flow, run), (synthesized, lines) in zip(runs, results):
                if synthesized and not lines:
                    print(f"[clock-tree] ok {run.name} ({flow.name})", flush=True)
                    continue
                reason = "bad clocks" if synthesized else f"yosys could not synthesize {run.top}"
                print(f"[clock-tree] FAILED {run.name} ({flow.name}): {reason}")
                print("\n".join(f"  {line}" for line in lines), flush=True)
                ok = False
        if args.self_test:
            ok = run_self_test(yosys, workdir) and ok

    if not ok:
        sys.exit(1)
    suffix = " and the self-test" if args.self_test else ""
    print(f"clock tree check passed for {len(runs)} target(s){suffix}.")


if __name__ == "__main__":
    main()
