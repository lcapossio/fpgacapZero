#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run manifest-driven formal parity checks for translated HDL cores.

This is the repo-local Layer 0/Layer 2 slice of the translateHDL parity ladder:

* Layer 0 checks that the public Verilog/VHDL interfaces agree by name and
  direction before spending time in formal.
* Layer 2 uses GHDL to synthesize the VHDL side to Verilog, then Yosys
  ``equiv_make`` + ``equiv_induct`` to prove sequential equivalence for each
  manifest parameter set. If induction does not close, the optional bounded
  miter distinguishes a shallow counterexample from a proof-depth limitation.
  ``equiv_induct`` proves only the induction step: two sides whose paired
  signals agree for N cycles keep agreeing.  A PASS therefore also needs the
  base case, a bounded check that every paired signal agrees for those N
  cycles after the manifest's reset, from both sides' real power-up state
  (see ``check_base_case``).  Both read one prepared netlist per side, in
  which a flip-flop without a power-up value powers up at 0 (see
  ``prep_side``).  The state of same-named registers after the reset is also
  compared directly, a cheaper check that names the registers that differ.
  The proof's result is taken from ``equiv_status -assert``, not from log
  text a source could print.  Once ``equiv_make`` reroutes readers through
  the paired nets, a combinational loop fails the proof (as does one already
  on either prepared side), and nothing optimises the result: ``opt`` could
  fold or merge registers using values the induction only assumes equal,
  which the base case never compares during the reset.  Every equivalence
  point is kept through the cleanup, and the proof fails if any is lost.
  A GHDL or yosys run that exceeds ``--timeout``
  reports its parameter set as TIMEOUT, which fails like any other non-PASS.
  The proofs model every clock as one: each flip-flop updates once per step,
  whichever clock and edge it uses, so a design whose clocks are unrelated,
  or that relies on the time between a rising and a falling edge, is outside
  what they prove.  What a structural check can cover is checked instead:
  every register that can change and reaches an output must have a namesake
  on the other side with the same clock, edge and asynchronous controls (see
  ``check_registers``).  That leaves logic that is equal only because all
  clocks step together, which still passes.  Two known forms: a register
  held by an equivalence point to a namesake that never changes (``a ^ b``
  with ``a`` and ``b`` on different clocks, against a constant), and an
  output that reads another register than on the other side (``q1`` and
  ``q2`` load the same data on different clocks, and one side reads ``q1``
  where the other reads ``q2``).  A register on one side only that never
  changes or reaches no output is not reported.  Other limits:
  a derived clock, latch enable or asynchronous control must come from a net
  that both sides name alike, or identical registers fail;
  a manifest can set integer and bit-vector generics only (no ``std_logic``,
  ``boolean``, ``string`` or enumeration);
  the loop checks work per cell, so logic that is loop-free only bit by bit
  fails; and ``equiv_induct -undef`` models undefined values (such as an
  out-of-range dynamic bit select) while the base case is two-valued, so
  a difference that only shows through an undefined value may pass.

Manifest files are JSON documents with a ``.yml`` suffix so they stay compatible
with the translateHDL parity-manifest convention without adding PyYAML as a CI
dependency.  A manifest without a ``formal`` section is checked at Layer 0
only.  A parameter value given as a string is a vector's bits, MSB first.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
DEFAULT_MANIFESTS = (
    ROOT / "sim" / "parity" / "dff_sync.yml",
    ROOT / "sim" / "parity" / "dff_reg_sync.yml",
    ROOT / "sim" / "parity" / "reset_sync.yml",
    ROOT / "sim" / "parity" / "trig_compare.yml",
    ROOT / "sim" / "parity" / "fcapz_regbus_mux.yml",
    ROOT / "sim" / "parity" / "fcapz_axil_regbus.yml",
    ROOT / "sim" / "parity" / "fcapz_eio_axil.yml",
    ROOT / "sim" / "parity" / "fcapz_seam_lock.yml",
    ROOT / "sim" / "parity" / "jtag_reg_iface.yml",
    ROOT / "sim" / "parity" / "fcapz_spi_reg_iface.yml",
    ROOT / "sim" / "parity" / "fcapz_udp_reg_iface.yml",
    ROOT / "sim" / "parity" / "fcapz_udp_tx_frame.yml",
    ROOT / "sim" / "parity" / "jtag_reg_iface_gowin.yml",
    ROOT / "sim" / "parity" / "jtag_burst_read.yml",
    ROOT / "sim" / "parity" / "jtag_pipe_iface.yml",
    ROOT / "sim" / "parity" / "fcapz_async_fifo.yml",
    ROOT / "sim" / "parity" / "fcapz_hub_reset.yml",
    ROOT / "sim" / "parity" / "fcapz_core_manager.yml",
    ROOT / "sim" / "parity" / "fcapz_debug_multi_core.yml",
    ROOT / "sim" / "parity" / "fcapz_debug_multi.yml",
    ROOT / "sim" / "parity" / "fcapz_debug_multi_ecp5.yml",
    ROOT / "sim" / "parity" / "fcapz_debug_multi_polarfire.yml",
    ROOT / "sim" / "parity" / "fcapz_debug_multi_efinix.yml",
    ROOT / "sim" / "parity" / "fcapz_debug_multi_gowin.yml",
    ROOT / "sim" / "parity" / "fcapz_eio.yml",
    ROOT / "sim" / "parity" / "fcapz_ela.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_xilinx7.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_xilinxus.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_intel.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_ecp5.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_gowin.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_polarfire.yml",
    ROOT / "sim" / "parity" / "fcapz_ela_tiny_efinix.yml",
    ROOT / "sim" / "parity" / "fcapz_axi_mon.yml",
    ROOT / "sim" / "parity" / "fcapz_axi_mon_ecp5.yml",
    ROOT / "sim" / "parity" / "fcapz_axi_mon_polarfire.yml",
    ROOT / "sim" / "parity" / "fcapz_axi_mon_efinix.yml",
    ROOT / "sim" / "parity" / "fcapz_axi_mon_gowin.yml",
)


@dataclass(frozen=True)
class Port:
    name: str
    direction: str


class StepTimeout(Exception):
    """A tool ran longer than --timeout allows."""


# Seconds one tool invocation may run; None waits forever (--timeout 0).
STEP_TIMEOUT: float | None = None


def run(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    input_text: str | None = None,
    output: Path | None = None,
) -> tuple[int, str]:
    """Run a tool, echoing its log as it arrives (stderr only with ``output``)."""

    def echo(line: str) -> None:
        try:
            print(line, end="", flush=True)
        except UnicodeEncodeError:
            enc = sys.stdout.encoding or "ascii"
            print(line.encode(enc, "backslashreplace").decode(enc), end="", flush=True)

    echo(f"[formal-parity] {' '.join(cmd)}\n")
    handle = output.open("w", encoding="utf-8") if output is not None else None
    lines: list[str] = []
    errors: list[BaseException] = []

    def pump(log: Any) -> None:
        try:
            for line in log:
                echo(line)
                lines.append(line)
        except BaseException as exc:  # handed back to run()
            errors.append(exc)

    def feed(stdin: Any) -> None:
        try:
            stdin.write(input_text)
        except (BrokenPipeError, OSError):
            pass  # the tool exited without reading all of it
        except BaseException as exc:
            errors.append(exc)
        finally:
            try:
                stdin.close()
            except OSError:
                pass

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=handle if handle is not None else subprocess.PIPE,
            stderr=subprocess.PIPE if handle is not None else subprocess.STDOUT,
            # Own process group, so a timeout can stop the tool's children too.
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
    except BaseException:
        if handle is not None:
            handle.close()
        raise
    threads = [threading.Thread(
        target=pump, args=(proc.stderr if handle is not None else proc.stdout,), daemon=True
    )]
    if input_text is not None:
        threads.append(threading.Thread(target=feed, args=(proc.stdin,), daemon=True))
    tool = Path(cmd[0]).name
    deadline = None if STEP_TIMEOUT is None else time.monotonic() + STEP_TIMEOUT

    def remaining() -> float | None:
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    def alive() -> bool:
        return any(thread.is_alive() for thread in threads)

    try:
        for thread in threads:
            thread.start()
        # Poll, so a failed reader or feeder ends the wait at once.
        while not errors:
            left = remaining()
            if left == 0.0:
                raise StepTimeout(f"{tool} ran over {STEP_TIMEOUT:g} s")
            try:
                proc.wait(timeout=0.2 if left is None else min(0.2, left))
                break
            except subprocess.TimeoutExpired:
                pass
        # A descendant can keep the pipe open after the tool exits; the log
        # isn't complete until every reader has finished.
        for thread in threads:
            if not errors:
                thread.join(timeout=remaining())
        if not errors and alive():
            raise StepTimeout(f"{tool} output still open after {STEP_TIMEOUT:g} s")
    finally:
        if errors or proc.poll() is None or alive():
            kill_tree(proc)
        for thread in threads:
            thread.join(timeout=10)
        if handle is not None:
            handle.close()
    if errors:
        raise RuntimeError(f"reading {tool} output failed") from errors[0]
    if alive():
        raise RuntimeError(f"{tool} output still open after its tree was killed")
    text = "".join(lines)
    if text and not text.endswith("\n"):
        print()
    return proc.returncode, text


def kill_tree(proc: subprocess.Popen[str]) -> None:
    """Stop a tool and everything it started, then reap it."""

    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    proc.wait()


def require_tools(*names: str) -> bool:
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        print(f"[formal-parity] missing required tool(s): {', '.join(missing)}", file=sys.stderr)
        return False
    return True


def find_tool(*names: str) -> str | None:
    for name in names:
        path = shutil.which(name)
        if path is not None:
            return path
    return None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads keeps the last of two equal keys, so the schema checks would
    # see only one of them.
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise json.JSONDecodeError(f"repeated key(s) {', '.join(repeated)}", "", 0)
    return dict(pairs)


def load_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)


def resolve_sources(manifest: Path, sources: list[str]) -> list[Path]:
    base = manifest.parent
    resolved = [(base / source).resolve() for source in sources]
    missing = [source for source in resolved if not source.exists()]
    if missing:
        raise FileNotFoundError(", ".join(str(source) for source in missing))
    return resolved


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return re.sub(r"--[^\n]*", "", text)


def parse_verilog_ports(text: str, top: str) -> dict[str, Port]:
    text = strip_comments(text)
    module_match = re.search(rf"\bmodule\s+{re.escape(top)}\b", text)
    if module_match is None:
        raise ValueError(f"Verilog module {top!r} not found")

    i = module_match.end()
    while i < len(text) and text[i].isspace():
        i += 1
    if i < len(text) and text[i] == "#":
        i += 1
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text) or text[i] != "(":
            raise ValueError(f"malformed parameter list for Verilog module {top!r}")
        depth = 1
        i += 1
        while i < len(text) and depth:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
            i += 1
    while i < len(text) and text[i].isspace():
        i += 1
    if i >= len(text) or text[i] != "(":
        raise ValueError(f"port list for Verilog module {top!r} not found")

    start = i + 1
    depth = 1
    i += 1
    while i < len(text) and depth:
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
        i += 1
    body = text[start : i - 1]

    ports: dict[str, Port] = {}
    current_direction: str | None = None
    for item in body.split(","):
        item = re.sub(r"\s+", " ", item).strip()
        if not item:
            continue
        direction_match = re.match(r"^(input|output|inout)\b(.*)$", item)
        if direction_match:
            current_direction = direction_match.group(1)
            item = direction_match.group(2).strip()
        if current_direction is None:
            continue
        item = re.sub(r"\[[^\]]+\]", " ", item)
        item = re.sub(r"\b(?:wire|reg|logic|signed)\b", " ", item)
        item = re.sub(r"=.*$", "", item)
        names = re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", item)
        if names:
            ports[names[-1]] = Port(names[-1], current_direction)
    return ports


def parse_vhdl_ports(text: str, top: str) -> dict[str, Port]:
    body_match = re.search(
        rf"\bentity\s+{re.escape(top)}\s+is\b(.*?)\bend\b",
        strip_comments(text),
        re.S | re.I,
    )
    if body_match is None:
        raise ValueError(f"VHDL entity {top!r} not found")
    port_match = re.search(r"\bport\s*\((.*)\)\s*;", body_match.group(1), re.S | re.I)
    if port_match is None:
        return {}
    ports: dict[str, Port] = {}
    for decl in port_match.group(1).split(";"):
        match = re.match(r"\s*([\w\s,]+?)\s*:\s*(in|out|inout)\b", decl, re.I)
        if not match:
            continue
        direction = {"in": "input", "out": "output", "inout": "inout"}[match.group(2).lower()]
        for name in re.split(r"\s*,\s*", match.group(1).strip()):
            ports[name] = Port(name, direction)
    return ports


_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
# Side fields and their checks.  The runner synthesizes the candidate with
# GHDL and reads the golden side as Verilog, so the languages are fixed.
_SIDE_KEYS = {
    "language": lambda v, side: v == ("verilog" if side == "golden" else "vhdl"),
    "sources": lambda v, side: isinstance(v, list) and bool(v)
    and all(isinstance(s, str) and s for s in v),
    "top": lambda v, side: isinstance(v, str) and re.fullmatch(_IDENT, v) is not None,
    "std": lambda v, side: isinstance(v, str) and re.fullmatch(r"[0-9]{2}", v) is not None,
    "synth_options": lambda v, side: isinstance(v, list)
    and all(isinstance(o, str) and o.startswith("-") for o in v),
    "state_renames": lambda v, side: isinstance(v, dict)
    and all(isinstance(k, str) and isinstance(n, str) for k, n in v.items()),
    "split_arrays": lambda v, side: side == "candidate" and v in ("ascending", "descending"),
}


def check_sides(manifest: Any) -> bool:
    """The manifest's ``golden`` and ``candidate`` fields have the right
    types: a string where a list belongs would be read letter by letter, and
    a field the runner does not know would be ignored."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("name"), str):
        print("  FAIL manifest: must be a mapping with a name")
        return False
    ok = True
    for side in ("golden", "candidate"):
        spec = manifest.get(side)
        if not isinstance(spec, dict):
            print(f"  FAIL {side}: must be a mapping")
            ok = False
            continue
        for key in ("language", "sources", "top"):
            if key not in spec:
                print(f"  FAIL {side}.{key}: missing")
                ok = False
        for key, value in spec.items():
            check = _SIDE_KEYS.get(key)
            if check is None:
                print(f"  FAIL {side}.{key}: unknown field")
                ok = False
            elif not check(value, side):
                print(f"  FAIL {side}.{key} {value!r}: wrong type or value")
                ok = False
    return ok


def check_interface(manifest_path: Path, manifest: dict[str, Any]) -> bool:
    if not check_sides(manifest):
        print("[formal-parity] Layer 0 interface: manifest fields wrong, nothing checked")
        return False
    print(f"[formal-parity] Layer 0 interface: {manifest['name']}")
    parsers = {"verilog": parse_verilog_ports, "vhdl": parse_vhdl_ports}
    parsed: dict[str, dict[str, Port]] = {}
    texts: dict[str, str] = {}
    for side in ("golden", "candidate"):
        spec = manifest[side]
        text = "\n".join(
            source.read_text(encoding="utf-8", errors="ignore")
            for source in resolve_sources(manifest_path, spec["sources"])
        )
        texts[side] = text
        parsed[side] = parsers[spec["language"].lower()](text, spec["top"])

    ok = True
    golden_ports = parsed["golden"]
    candidate_ports = parsed["candidate"]
    for name in sorted(set(golden_ports) | set(candidate_ports)):
        if name not in golden_ports:
            print(f"  FAIL {name}: missing from golden")
            ok = False
        elif name not in candidate_ports:
            print(f"  FAIL {name}: missing from candidate")
            ok = False
        elif golden_ports[name].direction != candidate_ports[name].direction:
            print(
                f"  FAIL {name}: direction {golden_ports[name].direction} "
                f"!= {candidate_ports[name].direction}"
            )
            ok = False
    if ok:
        print(f"  PASS {len(golden_ports)} port(s) match by name and direction")
    if not check_formal_inputs(manifest, golden_ports):
        return False
    generics = parse_vhdl_generics(texts["candidate"], manifest["candidate"]["top"])
    return check_param_kinds(manifest, generics) and ok


# Manifest fields the proofs read, with their types.  A string where a list
# belongs would be read letter by letter, and "false" is a true value.
_PORT_LISTS = ("clock_inputs", "reset_inputs", "zero_inputs")
# Each count's range.  The upper bounds keep a typo from asking for a proof
# that would never finish.
_COUNTS = {"reset_cycles": (0, 64), "induct_depth": (1, 100), "bounded_depth": (0, 200)}
_FLAGS = ("init_after_reset", "raw_init_check", "require_explicit_init")
_FORMAL_KEYS = {*_PORT_LISTS, *_COUNTS, *_FLAGS, "modules"}
_MODULE_KEYS = {"name", "param_sets"}


def check_formal_inputs(manifest: dict[str, Any], ports: dict[str, Port]) -> bool:
    """The manifest's ``formal`` fields have the right types, its clock, reset
    and zero inputs are golden input ports, and no port is in two of those
    lists: a reset also held at 0 would never be asserted, since the later
    constraint wins."""
    if "formal" not in manifest:
        return True
    formal = manifest["formal"]
    if not isinstance(formal, dict):
        print(f"  FAIL formal {formal!r}: must be a mapping")
        return False
    ok = True
    for key in sorted(set(formal) - _FORMAL_KEYS):
        print(f"  FAIL formal.{key}: unknown field")
        ok = False
    listed: dict[str, str] = {}
    for key in _PORT_LISTS:
        names = formal.get(key, [])
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            print(f"  FAIL {key}: must be a list of port names")
            ok = False
            continue
        for name in names:
            if name in listed:
                where = f"twice in {key}" if listed[name] == key else (
                    f"in both {listed[name]} and {key}"
                )
                print(f"  FAIL {name}: listed {where}")
                ok = False
            listed.setdefault(name, key)
            if name not in ports or ports[name].direction != "input":
                print(f"  FAIL {key} {name}: not an input port")
                ok = False
    for key, (least, most) in _COUNTS.items():
        value = formal.get(key, least)
        if type(value) is not int or not least <= value <= most:
            print(f"  FAIL {key} {value!r}: must be a whole number from {least} to {most}")
            ok = False
    for key in _FLAGS:
        if type(formal.get(key, False)) is not bool:
            print(f"  FAIL {key} {formal[key]!r}: must be true or false")
            ok = False
    modules = formal.get("modules")
    if not isinstance(modules, list) or not modules:
        # An empty list would prove nothing and still pass.
        print("  FAIL modules: must be a non-empty list (leave out formal for interface only)")
        return False
    for module in modules:
        ok = check_module_entry(module) and ok
    return ok


def check_module_entry(module: Any) -> bool:
    """One ``formal.modules`` entry: a ``name`` and, optionally, a non-empty
    list of parameter sets, each mapping a parameter name to an integer or a
    bit string.  A formal field put here instead of under ``formal`` would
    be ignored, so it is refused."""
    if not isinstance(module, dict):
        print(f"  FAIL modules entry {module!r}: must be a mapping")
        return False
    ok = True
    label = module.get("name")
    if not isinstance(label, str) or not label:
        print(f"  FAIL modules entry {module!r}: needs a name")
        ok = False
    for key in sorted(set(module) - _MODULE_KEYS):
        print(f"  FAIL modules[{label}].{key}: unknown field")
        ok = False
    sets = module.get("param_sets", [{}])
    if not isinstance(sets, list) or not sets:
        print(f"  FAIL modules[{label}].param_sets: must be a non-empty list")
        return False
    for params in sets:
        if not isinstance(params, dict):
            print(f"  FAIL modules[{label}] parameter set {params!r}: must be a mapping")
            ok = False
            continue
        folded: dict[str, str] = {}
        for name, value in params.items():
            # VHDL names ignore case, so W and w would be one generic.
            if name.lower() in folded:
                print(
                    f"  FAIL modules[{label}] parameters {folded[name.lower()]} and "
                    f"{name}: VHDL reads them as one name"
                )
                ok = False
            folded.setdefault(name.lower(), name)
            # A leading underscore is not a VHDL name.
            if (
                not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name)
                or "__" in name
                or name.endswith("_")
            ):
                print(f"  FAIL modules[{label}] parameter {name!r}: not a parameter name")
                ok = False
            if not (
                (type(value) is int and value >= 0)
                or (isinstance(value, str) and re.fullmatch(r"[01]+", value))
            ):
                # chparam drops the sign of a negative value given to an
                # untyped Verilog parameter, so the sides could differ.
                print(
                    f"  FAIL modules[{label}] {name}={value!r}: "
                    "must be a whole number (not negative) or a bit string"
                )
                ok = False
    return ok


def parse_vhdl_generics(text: str, top: str) -> dict[str, str]:
    """The top entity's generics, lower-cased, each with its type's kind:
    ``"integer"``, ``"vector"`` or the type's own name for any other."""
    entity = re.search(
        rf"\bentity\s+{re.escape(top)}\s+is\b(.*?)\bend\b",
        strip_comments(text),
        re.S | re.I,
    )
    clause = entity and re.search(r"\bgeneric\s*\(", entity.group(1), re.I)
    if not clause:
        return {}
    body = entity.group(1)
    depth, start = 1, clause.end()
    i = start
    while i < len(body) and depth:
        depth += {"(": 1, ")": -1}.get(body[i], 0)
        i += 1
    kinds: dict[str, str] = {}
    for decl in body[start : i - 1].split(";"):
        match = re.match(
            r"\s*(?:constant\s+)?([\w\s,]+?)\s*:\s*(?:in\s+)?(\w+(?:\.\w+)*)", decl, re.I
        )
        if not match:
            continue
        type_name = match.group(2).lower().rsplit(".", 1)[-1]
        kind = (
            "integer" if type_name in ("integer", "natural", "positive")
            else "vector" if type_name in (
                "std_logic_vector", "std_ulogic_vector", "unsigned", "signed", "bit_vector"
            )
            else type_name
        )
        for name in re.split(r"\s*,\s*", match.group(1).strip()):
            kinds[name.lower()] = kind
    return kinds


def check_param_kinds(manifest: dict[str, Any], generics: dict[str, str]) -> bool:
    """Each parameter fits the candidate's generic of that name: an integer
    for an integer generic, a bit string for a vector one.  GHDL reads
    ``-gW=10`` as ten for an integer generic and as two bits for a vector,
    while yosys gets the value itself, so a mismatch would elaborate the two
    sides with different values."""
    ok = True
    for module in (manifest.get("formal") or {}).get("modules", []):
        for params in module.get("param_sets", [{}]):
            for name, value in params.items():
                kind = generics.get(name.lower())
                want = "integer" if type(value) is int else "vector"
                if kind != want:
                    found = f"a VHDL {kind} generic" if kind else "no VHDL generic"
                    print(
                        f"  FAIL modules[{module['name']}] {name}={value!r}: "
                        f"{found} by that name, but the value suits "
                        f"{'an integer' if want == 'integer' else 'a vector'} one"
                    )
                    ok = False
    return ok


def param_int(value: int | str) -> int:
    """A manifest parameter as an integer; a string is a vector's bits, MSB first."""
    return int(value, 2) if isinstance(value, str) else int(value)


def ghdl_generic(value: int | str) -> str:
    # GHDL takes a vector generic override only as a bit string.
    return value if isinstance(value, str) else str(int(value))


def ghdl_synth(
    manifest_path: Path,
    side: dict[str, Any],
    params: dict[str, int],
    work: Path,
    out: Path,
) -> bool:
    sources = resolve_sources(manifest_path, side["sources"])
    std = str(side.get("std", "08"))
    work.mkdir(parents=True, exist_ok=True)
    for source in sources:
        code, _ = run(
            ["ghdl", "-a", f"--std={std}", f"--workdir={work}", str(source)],
        )
        if code != 0:
            return False
    generics = [f"-g{name}={ghdl_generic(value)}" for name, value in params.items()]
    synth_options = [str(opt) for opt in side.get("synth_options", [])]
    code, output_text = run(
        [
            "ghdl",
            "--synth",
            f"--std={std}",
            f"--workdir={work}",
            "--out=verilog",
            *synth_options,
            *generics,
            side["top"],
        ],
        output=out,
    )
    return code == 0 and "error:" not in output_text.lower()


def normalize_ghdl_isignal_aliases(netlist: Path) -> None:
    """Rename GHDL's hidden ``nNNN`` state registers back to signal names.

    GHDL emits many VHDL signals as a public combinational alias driven by an
    anonymous state register, e.g. ``foo = n1234; // (isignal)`` (newer GHDL
    names it ``n1234_q``). Yosys then
    sees the real flop as ``n1234`` and cannot line it up with the Verilog
    state named ``foo`` during induction. This pass keeps the synthesized logic
    identical while restoring those state names for SEC.  Each module of the
    netlist is renamed on its own: GHDL reuses ``nNNN`` names across modules.
    """

    text = netlist.read_text(encoding="utf-8")
    renamed = re.sub(
        r"^module\b.*?^endmodule\b",
        lambda match: _rename_isignal_aliases(match.group(0)),
        text,
        flags=re.M | re.S,
    )
    if renamed != text:
        netlist.write_text(renamed, encoding="utf-8")


def _rename_isignal_aliases(text: str) -> str:
    """``normalize_ghdl_isignal_aliases`` for one module's text."""
    reg_decl_re = re.compile(
        r"^\s*reg(?P<width>\s+\[[^\]]+\])?\s+(?P<name>[A-Za-z_][A-Za-z0-9_$]*)\s*;",
        re.M,
    )
    reg_widths = {
        match.group("name"): (match.group("width") or "")
        for match in reg_decl_re.finditer(text)
    }
    alias_re = re.compile(
        r"^\s*always @\*\n"
        r"\s*(?P<public>[A-Za-z_][A-Za-z0-9_$]*)\s*=\s*"
        r"(?P<hidden>n\d+(?:_q)?)\s*;\s*// \(isignal\)\n",
        re.M,
    )

    rename: dict[str, str] = {}
    for match in alias_re.finditer(text):
        public = match.group("public")
        hidden = match.group("hidden")
        if (
            public in reg_widths
            and hidden in reg_widths
            and public != hidden
            and reg_widths[public] == reg_widths[hidden]
        ):
            rename.setdefault(hidden, public)

    if not rename:
        return text

    for hidden, public in rename.items():
        text = re.sub(
            rf"(?<![A-Za-z0-9_$]){re.escape(hidden)}(?![A-Za-z0-9_$])",
            public,
            text,
        )

    text = re.sub(
        r"^\s*always @\*\n"
        r"\s*(?P<name>[A-Za-z_][A-Za-z0-9_$]*)\s*=\s*(?P=name)\s*;\s*"
        r"// \(isignal\)\n",
        "",
        text,
        flags=re.M,
    )

    seen_regs: set[str] = set()
    lines: list[str] = []
    for line in text.splitlines():
        match = reg_decl_re.match(line)
        if match:
            name = match.group("name")
            if name in seen_regs:
                continue
            seen_regs.add(name)
        lines.append(line)
    return "\n".join(lines)


def yosys_read_verilog(
    side: dict[str, Any],
    sources: list[Path],
    params: dict[str, int],
) -> list[str]:
    joined = " ".join(source.as_posix() for source in sources)
    # -noautowire: an undeclared name is an error, not an implicit 1-bit
    # wire that would silently cut a vector down.
    cmds = [f"read_verilog -sv -defer -noautowire -I{RTL.as_posix()} {joined}"]
    if params:
        sets = " ".join(f"-set {name} {param_int(value)}" for name, value in params.items())
        cmds.append(f"chparam {sets} {side['top']}")
    cmds.append(f"hierarchy -check -top {side['top']}")
    return cmds


# Wire attribute that makes a paired name canonical; see state_maps.
_PAIR_ATTR = "fcapz_pair"


def yosys_json(script: str, out: Path, yosys: str, what: str) -> str:
    """Run a yosys script that writes ``out``; return its log.  A failed run
    raises ValueError, so a stale ``out`` from an earlier run is never read."""
    out.unlink(missing_ok=True)
    code, output = run([yosys, "-"], input_text=script)
    if code != 0 or not out.exists():
        raise ValueError(
            f"{what}: "
            + next((line for line in output.splitlines() if "ERROR:" in line), "yosys failed")
        )
    return output


def check_name(name: str, what: str) -> str:
    """``name``, refused if it cannot go into a yosys command as one word."""
    if not name or re.search(r"[\s;#,\\]", name):
        raise ValueError(
            f"{what} {name!r}: names with spaces, ';', '#', ',' or '\\' are not supported"
        )
    return name


def netlist_widths(
    read_cmds: list[str], top: str, out: Path, yosys: str
) -> tuple[dict[str, int], set[str]]:
    """Width of every named wire of one side, as the proofs see it after
    ``flatten`` and ``memory_map``, and the side's port names.  Elaboration
    only: no proof runs."""
    script = "\n".join(
        [
            "design -reset",
            *read_cmds,
            f"hierarchy -top {top}",
            "proc",
            "flatten",
            "memory_map",
            f"write_json {out.as_posix()}",
        ]
    ) + "\n"
    yosys_json(script, out, yosys, "could not list the netlist's wires")
    module = json.loads(out.read_text(encoding="utf-8"))["modules"][top]
    widths = {
        name: len(net["bits"])
        for name, net in module["netnames"].items()
        if not net.get("hide_name")
    }
    return widths, set(module["ports"])


def state_renames(
    side: dict[str, Any],
    own: dict[str, int],
    ports: set[str],
) -> tuple[list[str], dict[str, int], int]:
    """Commands for a side's ``state_renames`` (see ``state_maps``), its wire
    widths after them, and how many wires they rename.  A port is never
    renamed: the interface check has already paired the ports by name."""
    names = dict(own)
    cmds: list[str] = []
    renamed = 0
    for old, new in (side.get("state_renames") or {}).items():
        old, new = old.lstrip("\\"), new.lstrip("\\")
        if old.endswith("*") != new.endswith("*"):
            raise ValueError(f"state rename {old} -> {new}: use * on both sides or neither")
        if old.endswith("*"):
            pairs = [
                (name, new[:-1] + name[len(old) - 1 :])
                for name in sorted(names)
                if name.startswith(old[:-1])
            ]
        else:
            pairs = [(old, new)] if old in names else []
        for src, dst in pairs:
            check_name(src, "state rename")
            check_name(dst, "state rename")
            if src in ports or dst in ports:
                raise ValueError(f"state rename {src} -> {dst}: ports cannot be renamed")
            if dst in names:
                raise ValueError(f"state rename {src} -> {dst}: {dst} already exists")
            cmds.append(f"rename \\{src} \\{dst}")
            names[dst] = names.pop(src)
            renamed += 1
    return cmds, names, renamed


def array_aliases(
    order: str | None,
    gold: dict[str, int],
    gate: dict[str, int],
) -> tuple[list[str], list[str]]:
    """Golden-side commands for the candidate's ``split_arrays`` (see
    ``state_maps``), and the vectors they alias."""
    if order not in (None, "ascending", "descending"):
        raise ValueError(f"split_arrays must be ascending or descending, not {order!r}")
    cmds: list[str] = []
    joined: list[str] = []
    if not order:
        return cmds, joined
    for base, width in sorted(gate.items()):
        if "[" in base or base in gold or f"{base}[0]" in gate:
            continue
        elems: list[int] = []
        while f"{base}[{len(elems)}]" in gold:
            elems.append(gold[f"{base}[{len(elems)}]"])
        count = len(elems)
        if not count or len(set(elems)) != 1 or elems[0] * count != width:
            continue
        elem_w = elems[0]
        check_name(base, "split array")
        cmds.append(f"add -wire \\{base} {width}")
        for index in range(count):
            slot = count - 1 - index if order == "ascending" else index
            part = f"{base}[{(slot + 1) * elem_w - 1}:{slot * elem_w}]"
            # yosys reads \x[7:0] as a wire of that name if one exists.
            if part in gold:
                raise ValueError(f"split array {base}: a wire is named {part}")
            cmds.append(f"connect -set \\{part} \\{base}[{index}]")
        joined.append(base)
    return cmds, joined


def _select_name(name: str) -> str:
    """``name`` as a yosys wire pattern that matches only itself."""
    return "w:" + "".join("\\" + ch if ch in "\\*?[]" else ch for ch in name)


def paired_canonical(names: list[str], chunk: int = 64) -> list[str]:
    """Commands that make each of ``names`` the canonical name of its signal
    (see ``state_maps``)."""
    return [
        f"setattr -set {_PAIR_ATTR} 1 "
        + " ".join(
            _select_name(check_name(name, "paired wire"))
            for name in names[start : start + chunk]
        )
        for start in range(0, len(names), chunk)
    ]


def state_maps(
    gold_read: list[str],
    gate_read: list[str],
    golden: dict[str, Any],
    candidate: dict[str, Any],
    work: Path,
    yosys: str,
) -> tuple[list[str], list[str]]:
    """Commands (run inside each side's top module) that line the two sides'
    state names up.

    ``equiv_induct`` pairs the two sides' state by wire name, and state that
    pairs with nothing is free in every induction step.  Two manifest keys
    map the names:

    * ``state_renames`` (either side): ``{old: new}`` renames that side's
      wires.  A rename whose wire this parameter set lacks is skipped, so one
      manifest can serve sets that drop features.  ``old*``/``new*`` renames
      every wire that starts with ``old``.
    * ``split_arrays`` (candidate): ``"ascending"`` or ``"descending"``.  GHDL
      emits a VHDL array signal as one flat vector ``X``, while Yosys gives
      each element of a Verilog array its own ``X[i]`` register.  For each
      such vector the golden side gets an ``X`` wire that joins its ``X[0]``
      .. ``X[n-1]``.  GHDL puts the leftmost element at the MSB: element 0
      for a ``0 to n-1`` array (ascending), element ``n-1`` for a ``downto``
      array (descending).

    The alias goes on the golden side because ``equiv_make`` routes a side's
    readers through an equivalence point only when the paired wire is the
    name those readers use.  An alias on the candidate would leave its
    readers on the raw vector, which is free once ``equiv_simple`` proves the
    point.  A golden reader left on its raw register reads the same value.

    For the same reason every candidate wire with a golden namesake is made
    the canonical name of its signal.  GHDL often leaves a register's readers
    on an ``nNNN`` copy of it (``n1922 = {x[15:8], x[7:0]}``), and ``opt``
    then keeps that copy's name for the signal, so the readers would never
    see the equivalence point on ``x``.  A wire attribute breaks the tie in
    favour of the paired name; it changes no logic.

    Each pairing is also an assumption: the induction step assumes paired
    signals agree.  ``check_base_case`` checks every paired signal from
    reset, so a wrong pairing fails one of the two checks.
    """
    keys = ("state_renames", "split_arrays")
    if not any(side.get(key) for side in (golden, candidate) for key in keys):
        return [], []
    gold_own, gold_ports = netlist_widths(
        gold_read, golden["top"], work / "names_gold.json", yosys
    )
    gate_own, gate_ports = netlist_widths(
        gate_read, candidate["top"], work / "names_gate.json", yosys
    )
    gold_cmds, gold_names, gold_renamed = state_renames(golden, gold_own, gold_ports)
    gate_cmds, gate_names, gate_renamed = state_renames(candidate, gate_own, gate_ports)
    alias_cmds, joined = array_aliases(candidate.get("split_arrays"), gold_names, gate_names)
    paired = sorted(name for name in gate_names if name in gold_names or name in joined)
    print(
        f"[formal-parity] state map: golden {gold_renamed} rename(s), "
        f"{len(joined)} array alias(es); candidate {gate_renamed} rename(s), "
        f"{len(paired)} paired name(s)"
    )
    return gold_cmds + alias_cmds, gate_cmds + paired_canonical(paired)


# Init attribute name while proc runs; see check_init_parity.  A source that
# already uses it is refused: renaming it back would make it a power-up value.
_INIT_ATTR = "fcapz_init"
_HIDE_INIT = [f"select -assert-none a:{_INIT_ATTR}", f"attrmap -rename init {_INIT_ATTR}"]


def in_module(top: str, cmds: list[str]) -> list[str]:
    return [f"cd {top}", *cmds, "cd"] if cmds else []


# Type of the cells that drive constants in ``ties_<side>.json``.
_TIE_CELL = "fcapz_tie"


def prep_side(
    read_cmds: list[str],
    top: str,
    name: str,
    map_cmds: list[str] | None = None,
    work: Path | None = None,
) -> list[str]:
    """Commands that prepare one side for the proofs and stash it as ``name``.

    Every power-up value survives ``proc`` (see ``check_init_parity``), and a
    flip-flop without one gets 0 (see ``ff_init_bits``) before ``opt`` runs:
    ``opt`` may replace a flip-flop whose power-up value is undefined with a
    constant, which a flip-flop that powers up at 0 need not be.

    With *work*, the side is also written there before ``async2sync`` and
    ``opt`` change its registers: as ``regs_<name>.json`` (see
    ``side_registers``), and with one cell driving every constant 0 and one
    every constant 1 as ``ties_<name>.json`` (see ``driver_conflicts``)."""
    dumps = [
        f"write_json {(work / f'regs_{name}.json').as_posix()}",
        "design -push-copy",
        f"hilomap -singleton -hicell {_TIE_CELL} Y -locell {_TIE_CELL} Y",
        f"write_json {(work / f'ties_{name}.json').as_posix()}",
        "design -pop",
    ] if work else []
    return [
        "design -reset",
        *read_cmds,
        f"hierarchy -top {top}",
        "proc_clean", "proc_rmdead", "proc_prune", "proc_init",
        *_HIDE_INIT,
        "proc",
        "flatten",
        "memory_map",
        *in_module(top, map_cmds or []),
        # No opt_clean here: on a register still driven straight by its
        # async-reset flip-flop, it would pick the flip-flop's own net (a
        # GHDL nNNN copy) over the paired name, so the readers skip the
        # equivalence point (see state_maps).
        f"attrmap -rename {_INIT_ATTR} init",
        *dumps,
        "async2sync",
        "setundef -zero -init",
        "opt -full",
        f"rename {top} {name}",
        f"design -stash {name}",
    ]


_FF_TYPES = {
    "$dff", "$dffe", "$adff", "$adffe", "$sdff", "$sdffe", "$sdffce",
    "$aldff", "$aldffe", "$dffsr", "$dffsre",
}


def ff_init_bits(
    json_path: Path, top: str, *, require_explicit: bool = False
) -> dict[tuple[str, int], str]:
    """``(register, bit) -> init value`` for one design: ``"0"``, ``"1"`` or
    ``"x"``.

    A flip-flop without an init powers up at 0 on the FPGAs fcapz targets, so
    a missing init reads as ``"0"`` unless the manifest requires explicit init.
    """
    module = json.loads(json_path.read_text(encoding="utf-8"))["modules"][top]
    q_bits: set[int] = set()
    for cell in module["cells"].values():
        if cell["type"] in _FF_TYPES:
            q_bits.update(bit for bit in cell["connections"]["Q"] if isinstance(bit, int))
    # The init can sit on any net of the bit: GHDL puts it either on its own
    # state register (``n123_q``) or on the signal that aliases it.
    bit_init: dict[int, str] = {}
    for net in module["netnames"].values():
        init = net.get("attributes", {}).get("init")
        if isinstance(init, str) and len(init) == len(net["bits"]):
            for bit, value in zip(net["bits"], reversed(init)):
                if isinstance(bit, int) and value in ("0", "1", "x"):
                    bit_init.setdefault(bit, value)
    if require_explicit:
        undefined_count = sum(bit_init.get(bit, "x") == "x" for bit in q_bits)
        if undefined_count:
            raise ValueError(f"{undefined_count} register bit(s) lack a defined power-up value")
    bits: dict[tuple[str, int], str] = {}
    for name, net in module["netnames"].items():
        if net.get("hide_name"):
            continue
        for index, bit in enumerate(net["bits"]):
            if bit in q_bits:
                bits[(name, index)] = bit_init.get(bit, "0")
    return bits


def check_init_parity(
    gold_read: list[str],
    gate_read: list[str],
    golden: dict[str, Any],
    candidate: dict[str, Any],
    manifest: dict[str, Any],
    work: Path,
    yosys: str,
    after_reset: bool = True,
    map_cmds: tuple[list[str], list[str]] = ([], []),
    compare: bool = True,
) -> str | None:
    """Compare the state the two sides start the proofs from.

    ``equiv_induct`` matches registers by name and assumes their states
    equal; the base case (see ``check_base_case``) runs each side from its
    own power-up values.  This cheaper check names the registers that differ:
    it compares every register the two sides share by name after the
    manifest's reset, with every other input held at 0.  A register the
    reset clears is equal either way; one it does not clear (a counter, a
    synchroniser fed by a non-reset input) keeps its power-up value, which
    the two sides must agree on.  That a reset is
    asserted at power-up is the wrappers' contract: their ``reset_sync``
    powers up asserted.  ``reset_sync`` itself is checked raw, with
    ``"init_after_reset": false`` in its manifest, since its power-up value is
    that contract.  A register left undefined after the reset is reported:
    the check cannot compare it.  Returns a failure message, or ``None``.

    The reset can also hide a difference: a register that follows an input
    held at 0 (an edge detector's last-seen copy) is flushed to 0 on both
    sides.  ``"raw_init_check": true`` in a manifest runs the check a second
    time with *after_reset* False, on the raw power-up values.
    ``"require_explicit_init": true`` requires a defined init on every flip-flop
    bit in the raw netlists; without ``raw_init_check`` (*compare* False) the
    raw values are then only checked for being defined, not compared.
    """
    formal = manifest.get("formal", {})
    reset_inputs = formal.get("reset_inputs", [])
    reset_cycles = int(formal.get("reset_cycles", 0))
    clock_inputs = formal.get("clock_inputs", [])
    reset_sim: list[str] = []
    if (
        after_reset
        and reset_inputs
        and reset_cycles
        and formal.get("init_after_reset", True)
    ):
        reset_sim.append(
            "sim -zinit -w"
            + "".join(f" -clock {clock}" for clock in clock_inputs)
            + "".join(f" -reset {reset}" for reset in reset_inputs)
            + f" -rstlen {reset_cycles} -n {reset_cycles}"
        )
    sides = {}
    for name, read_cmds, side, side_map in (
        ("gold", gold_read, golden, map_cmds[0]),
        ("gate", gate_read, candidate, map_cmds[1]),
    ):
        out = work / f"init_{name}{'' if after_reset else '_raw'}.json"
        script = "\n".join(
            [
                "design -reset",
                *read_cmds,
                f"hierarchy -top {side['top']}",
                # proc drops an init it finds on a combinationally driven
                # signal, which is where GHDL puts the init of an async-reset
                # flop.  Move each init to its own attribute first.
                "proc_clean",
                "proc_rmdead",
                "proc_prune",
                "proc_init",
                *_HIDE_INIT,
                "proc",
                "flatten",
                # As in the proofs; sim cannot run unmapped memories.
                "memory_map",
                *in_module(side["top"], side_map),
                "opt_clean",
                f"attrmap -rename {_INIT_ATTR} init",
                *(
                    [
                        # Hold every input but the clocks and resets at 0.
                        "delete -port "
                        + " ".join(
                            [f"{side['top']}/i:*"]
                            + [
                                f"{side['top']}/w:{port} %d"
                                for port in (*clock_inputs, *reset_inputs)
                            ]
                        ),
                        "setundef -zero -undriven",
                        *reset_sim,
                    ]
                    if reset_sim
                    else []
                ),
                f"write_json {out.as_posix()}",
            ]
        ) + "\n"
        try:
            yosys_json(script, out, yosys, "init check could not write the netlist")
        except ValueError as exc:
            return str(exc)
        try:
            sides[name] = ff_init_bits(
                out, side["top"],
                require_explicit=not after_reset and formal.get("require_explicit_init", False),
            )
        except ValueError as exc:
            return f"{name} init check failed: {exc}"

    if not compare:
        return None
    gold, gate = sides["gold"], sides["gate"]
    undefined = sorted(
        f"{name}[{index}]"
        for name, index in gold.keys() & gate.keys()
        if "x" in (gold[(name, index)], gate[(name, index)])
    )
    when = "after the reset" if reset_sim else "at power-up"
    if undefined:
        shown = ", ".join(undefined[:8])
        more = f" (+{len(undefined) - 8} more)" if len(undefined) > 8 else ""
        return f"registers undefined {when}: {shown}{more}"
    mismatches = [
        f"{name}[{index}] {gold[(name, index)]}/{gate[(name, index)]}"
        for name, index in sorted(gold.keys() & gate.keys())
        if gold[(name, index)] != gate[(name, index)]
    ]
    if mismatches:
        shown = ", ".join(mismatches[:8])
        more = f" (+{len(mismatches) - 8} more)" if len(mismatches) > 8 else ""
        return f"values {when} differ (Verilog/VHDL): {shown}{more}"
    return None

# Cells whose Q output holds state in a prepared netlist.
_STATE_TYPES = _FF_TYPES | {"$ff", "$dlatch", "$adlatch", "$dlatchsr", "$sr"}


def pass_log(output: str, name: str) -> str:
    """The log of the last ``name`` pass in ``output``.  Text an HDL source
    prints while it is read (``$display`` in an initial block) comes before
    any pass of the proof, so it cannot pose as that pass's result."""
    start = output.rfind(f"Executing {name} pass")
    if start < 0:
        return ""
    end = re.search(r"\n\d+(\.\d+)*\. Executing ", output[start:])
    return output[start : start + end.start()] if end else output[start:]


def induction_window(output: str, induct_depth: int) -> tuple[int, int]:
    """``(k, window)``: the induction step at which ``equiv_induct`` closed,
    and the cycles the base case checks, one more than ``k``.

    Step k assumes the paired signals agree for k cycles.  ``equiv_simple``
    and ``equiv_struct``, which prove most points first, look at most one
    cycle back, so a proof they finish gets k = 1.  Any other log, such as a
    proof that closed only by proving cells one at a time, gets the full
    ``induct_depth``.
    """
    log = pass_log(output, "EQUIV_INDUCT")
    steps = [int(step) for step in re.findall(r"Proving induction step (\d+)\.", log)]
    if not steps and "No selected unproven $equiv cells found" in log:
        k = 1
    elif steps and "Entire workset of" in log:
        k = steps[-1]
    else:
        k = induct_depth
    return k, k + 1


def stray_inits(module: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Nets of a prepared side whose power-up value sits off the registers:
    ``(stray, mixed)``.

    A ``stray`` net drives no register bit, so its power-up value means
    nothing in hardware: a VHDL default on a combinational signal, or the
    copy ``async2sync`` leaves on the mux after an async-reset register
    (whose own output gets the value too).  ``mixed`` nets put power-up
    values on register and non-register bits alike, which the proofs
    cannot model.
    """
    q_bits: set[int] = set()
    for cell in module["cells"].values():
        if cell["type"] in _STATE_TYPES:
            q_bits.update(bit for bit in cell["connections"]["Q"] if isinstance(bit, int))
    stray: list[str] = []
    mixed: list[str] = []
    for name, net in module["netnames"].items():
        init = net.get("attributes", {}).get("init")
        if init is None:
            continue
        if not isinstance(init, str) or len(init) != len(net["bits"]):
            mixed.append(name)
            continue
        on_q = off_q = False
        for bit, value in zip(net["bits"], reversed(init)):
            if value not in "01" or not isinstance(bit, int):
                continue
            if bit in q_bits:
                on_q = True
            else:
                off_q = True
        if off_q:
            (mixed if on_q else stray).append(name)
    return sorted(stray), sorted(mixed)


# The inputs of each register cell that decide when it changes, each with the
# parameter that gives its active level or edge.  An enable or a synchronous
# reset is logic the proofs see; these are not: SAT steps every register once
# per step, whichever clock edge it uses, and ``async2sync`` samples an async
# reset only at that step.
_CONTROLS = {
    **{t: (("CLK", "CLK_POLARITY"),) for t in ("$dff", "$dffe", "$sdff", "$sdffe", "$sdffce")},
    **{t: (("CLK", "CLK_POLARITY"), ("ARST", "ARST_POLARITY")) for t in ("$adff", "$adffe")},
    **{t: (("CLK", "CLK_POLARITY"), ("ALOAD", "ALOAD_POLARITY")) for t in ("$aldff", "$aldffe")},
    **{
        t: (("CLK", "CLK_POLARITY"), ("SET", "SET_POLARITY"), ("CLR", "CLR_POLARITY"))
        for t in ("$dffsr", "$dffsre")
    },
    "$dlatch": (("EN", "EN_POLARITY"),),
    "$adlatch": (("EN", "EN_POLARITY"), ("ARST", "ARST_POLARITY")),
    "$dlatchsr": (("EN", "EN_POLARITY"), ("SET", "SET_POLARITY"), ("CLR", "CLR_POLARITY")),
    "$sr": (("SET", "SET_POLARITY"), ("CLR", "CLR_POLARITY")),
    "$ff": (),
}
_INVERTERS = {
    "$not": True, "$_NOT_": True, "$logic_not": True,
    "$buf": False, "$_BUF_": False, "$pos": False,
}


def _bit_param(value: Any, index: int = 0) -> str:
    """Bit *index* of a cell parameter as ``write_json`` gives it."""
    if isinstance(value, int):
        return str((value >> index) & 1)
    bits = str(value)
    return bits[-1 - index] if index < len(bits) else "0"


# Cell inputs that load a value into a register, and the parameters that
# give a reset's value.
_LOADS = ("D", "AD")
_RESET_VALUES = ("ARST_VALUE", "SRST_VALUE")
# How deep ``_Values`` follows logic before it calls a bit unknown.
_VALUE_DEPTH = 200


class _Values:
    """Three-valued ("0", "1", "x") values of a netlist's bits with the bits
    in *held* at given levels and every other register and input unknown.

    Anything it does not model is "x", so a "0" or "1" holds for every value
    of the unknown bits."""

    def __init__(self, driven_by: dict[int, tuple[dict[str, Any], int]], held: dict[int, str]):
        self.driven_by = driven_by
        self.known: dict[int, str] = dict(held)

    def bit(self, bit: Any, depth: int = 0) -> str:
        if not isinstance(bit, int):
            return bit if bit in ("0", "1") else "x"
        if bit not in self.known:
            self.known[bit] = "x"  # what a loop back to this bit reads
            if bit in self.driven_by and depth < _VALUE_DEPTH:
                self.known[bit] = self._output(*self.driven_by[bit], depth + 1)
        return self.known[bit]

    def _output(self, cell: dict[str, Any], index: int, depth: int) -> str:
        pins, kind = cell["connections"], cell["type"]
        params = cell.get("parameters", {})
        # Yosys sign-extends only if every operand is signed.
        signed = all(
            _bit_param(params.get(f"{port}_SIGNED", 0)) == "1"
            for port in ("A", "B") if port in pins
        )

        def pin(port: str, at: int) -> str:
            # An operand shorter than the result is extended.
            bits = pins[port]
            if at < len(bits):
                return self.bit(bits[at], depth)
            return self.bit(bits[-1], depth) if signed and bits else "0"

        def word(port: str, width: int = 0) -> list[str]:
            return [pin(port, at) for at in range(max(width, len(pins[port])))]

        def any_of(values: list[str]) -> str:
            return "1" if "1" in values else "x" if "x" in values else "0"

        def all_of(values: list[str]) -> str:
            return "0" if "0" in values else "x" if "x" in values else "1"

        def invert(value: str) -> str:
            return {"0": "1", "1": "0"}.get(value, "x")

        if kind in ("$mux", "$pmux"):
            # Every branch the select may pick must agree.
            width, select = len(pins["A"]), word("S")
            picks = [
                self.bit(pins["B"][slot * width + index], depth)
                for slot, level in enumerate(select)
                if level != "0"
            ]
            if "1" not in select:
                picks.append(pin("A", index))
            return picks[0] if len(set(picks)) == 1 else "x"
        if kind in ("$not", "$_NOT_"):
            return invert(pin("A", index))
        if kind in ("$pos", "$buf", "$_BUF_"):
            return pin("A", index)
        if kind == "$and":
            return all_of([pin("A", index), pin("B", index)])
        if kind == "$or":
            return any_of([pin("A", index), pin("B", index)])
        if kind not in (
            "$logic_not", "$logic_and", "$logic_or", "$reduce_or", "$reduce_bool",
            "$reduce_and", "$eq", "$ne",
        ):
            return "x"
        if index:
            return "0"
        if kind in ("$reduce_or", "$reduce_bool"):
            return any_of(word("A"))
        if kind == "$logic_not":
            return invert(any_of(word("A")))
        if kind == "$reduce_and":
            return all_of(word("A"))
        if kind == "$logic_and":
            return all_of([any_of(word("A")), any_of(word("B"))])
        if kind == "$logic_or":
            return any_of([any_of(word("A")), any_of(word("B"))])
        width = max(len(pins["A"]), len(pins["B"]))
        same = [
            "x" if "x" in pair else "1" if pair[0] == pair[1] else "0"
            for pair in zip(word("A", width), word("B", width))
        ]
        return all_of(same) if kind == "$eq" else invert(all_of(same))


@dataclass(frozen=True)
class RegisterBit:
    """One bit of a register cell of one side.

    ``names`` are the ``(net, index)`` names on it, ``controls`` its clock
    and asynchronous controls (see ``side_registers``), ``value`` the level
    it always keeps (None if it can change), and ``live`` whether it can
    change and reaches an output."""

    names: tuple[tuple[str, int], ...]
    controls: tuple
    value: str | None
    live: bool


def _kept_name(name: str, net: dict[str, Any]) -> bool:
    """Whether ``opt_clean`` keeps a net of this name while its signal is
    used, as its ``check_public_name`` decides."""
    return not (
        net.get("hide_name") or name.startswith("$") or ".$" in name
        or (name.startswith("_") and name.endswith("_"))
    )


def driver_conflicts(module: dict[str, Any]) -> list[str]:
    """A netlist's nets with more than one driver.

    They would leave the SAT model only the inputs on which the drivers
    agree, hiding any difference on the rest.  Yosys keeps one constant per
    net and drops a second, so *module* must have its constants as tie cells
    (see ``prep_side``) for ``assign w = 0; assign w = 1;`` to show."""
    names: dict[Any, str] = {}
    for net_name, net in module["netnames"].items():
        for index, bit in enumerate(net["bits"]):
            if not net.get("hide_name"):
                names.setdefault(bit, _bit_name((net_name, index)))
    drivers: dict[Any, int] = {}
    driven = [
        port["bits"] for port in module["ports"].values()
        if port["direction"] in ("input", "inout")
    ] + [
        cell["connections"].get(port_name, [])
        for cell in module["cells"].values()
        for port_name, direction in (
            {"Y": "output"} if cell["type"] == _TIE_CELL else cell.get("port_directions", {})
        ).items()
        if direction == "output"
    ]
    for bits in driven:
        for bit in bits:
            drivers[bit] = drivers.get(bit, 0) + 1
    return sorted(
        names.get(bit, f"bit {bit}")
        for bit, count in drivers.items()
        if count > 1 or not isinstance(bit, int)
    )


def side_registers(module: dict[str, Any], prepped: dict[str, Any]) -> list[RegisterBit]:
    """One side's register bits.

    *module* is the side before ``async2sync`` (which drops the asynchronous
    controls) and *prepped* the same side as the proofs read it.

    A register bit's controls are its cell's control inputs (see
    ``_CONTROLS``) with their levels, each traced back through inverters and
    buffers to an input port bit: ``(role, source, active level)``.  A
    control that no inverter chain leads to a port from is named by the nets
    on its own bit instead.

    A bit never changes if every load gives back its power-up value (0
    unless an init says 1) while the rest of the design may have any value
    (see ``_Values``), or if the side's own ``opt`` made it a constant.
    Neither depends on which clock steps when.  It is dead if no output
    depends on it, or if ``opt`` removed it.  Any other bit is live."""
    names: dict[Any, list[tuple[str, int]]] = {}
    hidden: dict[Any, list[tuple[str, int]]] = {}
    for net_name, net in module["netnames"].items():
        for index, bit in enumerate(net["bits"]):
            (hidden if net.get("hide_name") else names).setdefault(bit, []).append(
                (net_name, index)
            )
    driven_by = {
        bit: (cell, index)
        for cell in module["cells"].values()
        for port_name, direction in cell.get("port_directions", {}).items()
        if direction == "output"
        for index, bit in enumerate(cell["connections"].get(port_name, []))
        if isinstance(bit, int)
    }
    init: dict[int, str] = {}
    for net in module["netnames"].values():
        value = net.get("attributes", {}).get("init")
        if isinstance(value, str) and len(value) == len(net["bits"]):
            for bit, level in zip(net["bits"], reversed(value)):
                if isinstance(bit, int) and level in "01":
                    init.setdefault(bit, level)

    def unchanging(cell: dict[str, Any]) -> dict[int, str]:
        """The bits of a register that never change, with their value."""
        if cell["type"] in ("$dffsr", "$dffsre", "$dlatchsr", "$sr"):
            return {}
        params = cell.get("parameters", {})
        held = {
            bit: (index, init.get(bit, "0"))
            for index, bit in enumerate(cell["connections"]["Q"])
            if isinstance(bit, int)
        }
        held = {
            bit: (index, level)
            for bit, (index, level) in held.items()
            if all(
                _bit_param(params[name], index) == level
                for name in _RESET_VALUES
                if name in params
            )
        }
        loads = [cell["connections"][port] for port in _LOADS if port in cell["connections"]]
        # Drop the bits that can change until the rest keep each other.
        while held:
            values = _Values(driven_by, {bit: level for bit, (_, level) in held.items()})
            stays = {
                bit: (index, level)
                for bit, (index, level) in held.items()
                if all(values.bit(load[index]) == level for load in loads)
            }
            if len(stays) == len(held):
                break
            held = stays
        return {bit: level for bit, (_, level) in held.items()}

    port_bits = {
        bit: f"{port_name}[{index}]" if len(port["bits"]) > 1 else port_name
        for port_name, port in module["ports"].items()
        if port["direction"] in ("input", "inout")
        for index, bit in enumerate(port["bits"])
    }

    def source(bit: Any, level: int) -> tuple[Any, int]:
        seen: set[Any] = set()
        while isinstance(bit, int) and bit not in port_bits and bit not in seen:
            seen.add(bit)
            cell, index = driven_by.get(bit, (None, 0))
            if cell is None or cell["type"] not in _INVERTERS:
                break
            inputs = cell["connections"]["A"]
            if cell["type"] == "$logic_not" and len(inputs) != 1:
                break
            bit = inputs[min(index, len(inputs) - 1)]
            level ^= _INVERTERS[cell["type"]]
        if not isinstance(bit, int):
            return f"constant {bit}", level
        if bit in port_bits:
            return port_bits[bit], level
        return frozenset(names.get(bit, [])), level

    # What the outputs depend on.
    reached: set[Any] = set()
    visited: set[int] = set()
    queue = [
        bit
        for port in module["ports"].values()
        if port["direction"] != "input"
        for bit in port["bits"]
    ]
    while queue:
        bit = queue.pop()
        if bit in reached:
            continue
        reached.add(bit)
        if bit in driven_by and id(driven_by[bit][0]) not in visited:
            cell = driven_by[bit][0]
            visited.add(id(cell))
            for port_name, direction in cell["port_directions"].items():
                if direction != "output":
                    queue.extend(cell["connections"][port_name])
    driven_after = {
        bit
        for cell in prepped["cells"].values()
        for port_name, direction in cell.get("port_directions", {}).items()
        if direction != "input"
        for bit in cell["connections"][port_name]
    }

    regs: list[RegisterBit] = []
    for cell in module["cells"].values():
        roles = _CONTROLS.get(cell["type"])
        if roles is None:
            continue
        params = cell.get("parameters", {})
        fixed = unchanging(cell)
        for index, bit in enumerate(cell["connections"]["Q"]):
            controls = []
            for role, polarity in roles:
                pins = cell["connections"][role]
                pin = pins[index] if len(pins) > 1 else pins[0]
                # Every polarity parameter is a single bit.
                level = int(_bit_param(params.get(polarity, 1)))
                controls.append((role, *source(pin, level)))
            # The same bit after opt, under each name opt would have kept.
            kept = [
                (name, at)
                for name, at in names.get(bit, [])
                if _kept_name(name, module["netnames"][name])
            ]
            after = [
                prepped["netnames"][name]["bits"][at]
                for name, at in kept
                if name in prepped["netnames"]
            ]
            value = fixed.get(bit) or next((b for b in after if b in ("0", "1")), None)
            removed = bool(kept) and all(
                isinstance(b, int) and b not in driven_after for b in after
            )
            regs.append(RegisterBit(
                names=tuple(names.get(bit) or hidden.get(bit, [])),
                controls=tuple(controls),
                value=value,
                live=value is None and bit in reached and not removed,
            ))
    return regs


def _bit_name(key: tuple[str, int]) -> str:
    return f"{key[0]}[{key[1]}]"


def _show_controls(controls: tuple) -> str:
    def where(src: Any) -> str:
        if isinstance(src, frozenset):
            return "net " + (_bit_name(min(src)) if src else "(unnamed)")
        return src
    edges = {"CLK": ("falling", "rising"), "EN": ("low", "high")}
    return ", ".join(
        f"{role} {where(src)} {edges.get(role, ('active-low', 'active-high'))[level]}"
        for role, src, level in controls
    ) or "no clock"


def _same_controls(gold: tuple, gate: tuple, points: set[tuple[str, int]]) -> bool:
    if len(gold) != len(gate):
        return False
    for (role_a, src_a, level_a), (role_b, src_b, level_b) in zip(gold, gate):
        if role_a != role_b or level_a != level_b:
            return False
        if isinstance(src_a, frozenset) and isinstance(src_b, frozenset):
            # Internal nets match by a name the two sides share, if the proof
            # compares what they carry.  A name alone says nothing: nets of
            # unequal width get no equivalence point.
            if not src_a & src_b & points:
                return False
        elif src_a != src_b:
            return False
    return True


def _unproven_nets(gold: tuple, gate: tuple, points: set[tuple[str, int]]) -> str:
    """The control nets two registers share by name only, for a message."""
    nets = sorted(
        min(src_a & src_b)
        for (_, src_a, _), (_, src_b, _) in zip(gold, gate)
        if isinstance(src_a, frozenset) and isinstance(src_b, frozenset)
        and src_a & src_b and not src_a & src_b & points
    )
    return "".join(f"; net {_bit_name(net)} has no equivalence point" for net in nets)


def _first(items: list[str]) -> str:
    return items[0] + (f" (+{len(items) - 1} more)" if len(items) > 1 else "")


def check_registers(
    gold: list[RegisterBit], gate: list[RegisterBit], points: set[tuple[str, int]]
) -> str:
    """Refuse registers whose clock the two sides do not share, or whose
    clock has nothing to be compared with.

    The proofs cannot see a clock: they step every register once per step
    (see the module docstring), so a register moved to another clock, or to
    the other edge, would still pass.  Two registers with a name in common
    must have the same clock, edge, latch enable and asynchronous controls.
    Every live register, on either side, must have such a namesake.

    Two controls are the same if they come from the same input port, or from
    internal nets with a name in common that is one of the proof's
    equivalence ``points``.  (``equiv_make`` makes no point for nets of
    unequal width.)  So identical registers fail if the two sides have no
    common name for the net of a derived clock, latch enable or reset.

    One case has no second clock to compare: the namesake never changes.  It
    is accepted only if the pair is an equivalence point, which then holds
    the live side to that constant, as far as the one-clock model goes.  Two
    namesakes that never change must have the same value.

    This compares registers, not their readers.  With ``q1 <= d`` on one
    clock and ``q2 <= d`` on another on both sides, an output that reads
    ``q1`` on one side and ``q2`` on the other passes: the proof sees two
    equal registers.  Returns a summary; raises ValueError on a mismatch."""
    by_name = [{name: reg for reg in side for name in reg.names} for side in (gold, gate)]
    shared = sorted(by_name[0].keys() & by_name[1].keys())
    compared: set[tuple[str, int]] = set()
    fixed = 0
    unlike: list[str] = []
    differ: list[str] = []
    for key in shared:
        a, b = by_name[0][key], by_name[1][key]
        if a.value is not None and b.value is not None:
            fixed += 1
            if a.value != b.value:
                differ.append(f"{_bit_name(key)} is always {a.value} (Verilog) vs {b.value} (VHDL)")
        elif a.value is None and b.value is None:
            compared.add(key)
            if not _same_controls(a.controls, b.controls, points):
                unlike.append(
                    f"{_bit_name(key)} is clocked differently: "
                    f"{_show_controls(a.controls)} (Verilog) vs "
                    f"{_show_controls(b.controls)} (VHDL)"
                    + _unproven_nets(a.controls, b.controls, points)
                )
    if unlike:
        raise ValueError("register " + _first(unlike))
    if differ:
        raise ValueError("register " + _first(differ))
    held = 0
    alone: list[str] = []
    for side, other, label in ((gold, by_name[1], "Verilog"), (gate, by_name[0], "VHDL")):
        for reg in side:
            if not reg.live or any(name in compared for name in reg.names):
                continue
            if any(name in other and name in points for name in reg.names):
                held += 1
                continue
            paired = [name for name in reg.names if name in other]
            name = min(paired or reg.names, default=("(unnamed)", 0))
            constant = other[paired[0]].value if paired else None
            alone.append(
                f"{_bit_name(name)} ({label}, {_show_controls(reg.controls)}) "
                + ("has no namesake on the other side" if constant is None else
                   f"is always {constant} on the other side, with no equivalence point")
            )
    if alone:
        raise ValueError("register " + _first(alone) + ": nothing to check its clock against")
    live = [sum(reg.live for reg in side) for side in (gold, gate)]
    return (
        f"{live[0]} live bit(s) in Verilog, {live[1]} in VHDL, none without a namesake; "
        f"{len(compared)} name(s) share clocks and edges, {held} live bit(s) held to a "
        f"constant namesake by an equivalence point, {fixed} name(s) never change"
    )


def prep_design(
    gold_read: list[str],
    gate_read: list[str],
    golden: dict[str, Any],
    candidate: dict[str, Any],
    map_cmds: tuple[list[str], list[str]],
    work: Path,
    yosys: str,
) -> tuple[Path, list[str], list[list[RegisterBit]]]:
    """Prepare both sides once for every proof of a parameter set.

    Returns the prepared design (modules ``gold`` and ``gate``), the
    commands that drop the power-up values found off the registers (see
    ``stray_inits``) and each side's registers for ``check_registers``.  The
    induction, the base case and the bounded check all read this design, so
    the base case checks the very signals the induction paired.  Raises
    ValueError if the design cannot be prepared, a net has two drivers, or a
    net mixes register and non-register power-up values.
    """
    prepped = work / "prepped.il"
    prepped_json = work / "prepped.json"
    script = "\n".join(
        [
            *prep_side(gold_read, golden["top"], "gold", map_cmds[0], work),
            *prep_side(gate_read, candidate["top"], "gate", map_cmds[1], work),
            "design -reset",
            "design -copy-from gold -as gold gold",
            "design -copy-from gate -as gate gate",
            # A loop already on one side is checked here, before pairing can
            # break it: the base case reads these sides, and SAT finds no
            # counterexample on steps where a loop has no consistent value.
            "scc -expect 0",
            f"write_rtlil {prepped.as_posix()}",
            f"write_json {prepped_json.as_posix()}",
        ]
    ) + "\n"
    prepped.unlink(missing_ok=True)
    try:
        yosys_json(script, prepped_json, yosys, "could not prepare the sides")
    except ValueError as exc:
        if "SCCs but expected 0" in str(exc):
            raise ValueError("a side has a combinational loop before pairing") from exc
        raise
    if not prepped.exists():
        raise ValueError("could not prepare the sides: no RTLIL written")
    modules = json.loads(prepped_json.read_text(encoding="utf-8"))["modules"]
    registers: list[list[RegisterBit]] = []
    for side, top in (("gold", golden["top"]), ("gate", candidate["top"])):
        regs_json = json.loads((work / f"regs_{side}.json").read_text(encoding="utf-8"))
        ties_json = json.loads((work / f"ties_{side}.json").read_text(encoding="utf-8"))
        conflicts = driver_conflicts(ties_json["modules"][top])
        if conflicts:
            shown = ", ".join(conflicts[:8])
            more = f" (+{len(conflicts) - 8} more)" if len(conflicts) > 8 else ""
            raise ValueError(f"{side} has nets with more than one driver: {shown}{more}")
        registers.append(side_registers(regs_json["modules"][top], modules[side]))
    unset: list[str] = []
    for side in ("gold", "gate"):
        stray, mixed = stray_inits(modules[side])
        if mixed:
            shown = ", ".join(mixed[:8])
            more = f" (+{len(mixed) - 8} more)" if len(mixed) > 8 else ""
            raise ValueError(f"{side} power-up values span registers and logic: {shown}{more}")
        patterns = [f"{side}/{_select_name(check_name(name, 'net'))}" for name in stray]
        unset += [
            "setattr -unset init " + " ".join(patterns[i : i + 64])
            for i in range(0, len(patterns), 64)
        ]
    return prepped, unset, registers


def equiv_cells(equiv_json: Path) -> int:
    """How many ``$equiv`` cells ``equiv_make`` created."""
    module = json.loads(equiv_json.read_text(encoding="utf-8"))["modules"]["equiv"]
    return sum(cell["type"] == "$equiv" for cell in module["cells"].values())


def equiv_points(equiv_json: Path) -> set[tuple[str, int]]:
    """``(signal, bit)`` of every equivalence point ``equiv_make`` created:
    the named signal each ``$equiv`` cell drives."""
    module = json.loads(equiv_json.read_text(encoding="utf-8"))["modules"]["equiv"]
    names: dict[int, list[tuple[str, int]]] = {}
    for name, net in module["netnames"].items():
        if net.get("hide_name"):
            continue
        for index, bit in enumerate(net["bits"]):
            if isinstance(bit, int):
                names.setdefault(bit, []).append((name, index))
    points: set[tuple[str, int]] = set()
    for cell in module["cells"].values():
        if cell["type"] != "$equiv":
            continue
        for bit in cell["connections"]["Y"]:
            named = [
                (name, index)
                for name, index in names.get(bit, [])
                if not name.endswith(("_gold", "_gate"))
            ]
            if not named:
                raise ValueError("an equivalence point drives no named signal")
            points.update(named)
    return points


def check_base_case(
    prepped: Path,
    unset: list[str],
    manifest: dict[str, Any],
    work: Path,
    yosys: str,
    window: int,
    points: set[tuple[str, int]],
    after_reset: bool = True,
) -> str | None:
    """Check the base case of ``equiv_induct``'s proof.

    Induction showed that two sides whose paired signals agree for ``window``
    cycles keep agreeing.  This checks that they do agree for the first
    ``window`` cycles after the reset: a miter of the two sides, each
    starting from its own power-up values and running its own logic, with
    every signal the two share by name exposed and compared.  Every one of
    the induction's equivalence ``points`` must be among them.  The
    manifest's resets are held for ``reset_cycles`` cycles (no comparison
    there); after that every input but the ``zero_inputs`` is free, resets
    included, as in the induction.  With *after_reset* False no reset is
    held: the comparison starts at power-up, for a manifest whose power-up
    state is itself the contract (``"init_after_reset": false``).  Returns a
    failure message, or ``None``.
    """
    formal = manifest.get("formal", {})
    reset_inputs = formal.get("reset_inputs", [])
    reset_cycles = int(formal.get("reset_cycles", 0)) if reset_inputs and after_reset else 0
    zero_inputs = formal.get("zero_inputs", [])
    steps = reset_cycles + window
    sat_args: list[str] = []
    for cycle in range(1, reset_cycles + 1):
        for reset in reset_inputs:
            sat_args += ["-set-at", str(cycle), f"in_{reset}", "1"]
    for cycle in range(1, steps + 1):
        for zero in zero_inputs:
            sat_args += ["-set-at", str(cycle), f"in_{zero}", "0"]
    if reset_cycles:
        sat_args += ["-prove-skip", str(reset_cycles)]
    dump_vcd = os.environ.get("FORMAL_PARITY_DUMP_VCD")
    if dump_vcd:
        sat_args += ["-dump_vcd", Path(dump_vcd).as_posix()]
    tag = "" if after_reset else "_raw"
    exposed = work / f"base{tag}.il"
    exposed_json = work / f"base{tag}.json"
    script = "\n".join(
        [
            f"read_rtlil {prepped.as_posix()}",
            *unset,
            # Every named signal both sides have, as outputs.  Ports are
            # compared anyway.
            "expose -shared gold/w:* gate/w:*",
            f"write_rtlil {exposed.as_posix()}",
            f"write_json {exposed_json.as_posix()}",
        ]
    ) + "\n"
    exposed.unlink(missing_ok=True)
    try:
        yosys_json(script, exposed_json, yosys, "base case could not expose the signals")
    except ValueError as exc:
        return str(exc)
    gold = json.loads(exposed_json.read_text(encoding="utf-8"))["modules"]["gold"]
    width = {
        name: len(gold["netnames"][name]["bits"])
        for name, port in gold["ports"].items()
        if port["direction"] == "output"
    }
    inputs = {name for name, port in gold["ports"].items() if port["direction"] == "input"}
    missing = sorted(
        f"{name}[{index}]"
        for name, index in points
        if name not in inputs and index >= width.get(name, 0)
    )
    compared = sum(width.values())
    when = f"after {reset_cycles} of reset" if after_reset else "from power-up, no reset held"
    print(
        f"[formal-parity] base case: {compared} compared bit(s) cover the proof's "
        f"{len(points)} equivalence point(s), {window} cycle(s) {when}"
        if not missing
        else f"[formal-parity] base case: {len(missing)} of {len(points)} "
        "equivalence point(s) not compared"
    )
    if missing:
        shown = ", ".join(missing[:8])
        more = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
        return f"base case does not compare equivalence point(s) {shown}{more}"
    script = "\n".join(
        [
            f"read_rtlil {exposed.as_posix()}",
            "miter -equiv -make_assert -flatten gold gate base",
            "hierarchy -top base",
            # A flip-flop without a power-up value powers up at 0; see
            # ff_init_bits.  The prep gave each one already.
            "setundef -zero -init",
            f"sat -seq {steps} " + " ".join(sat_args) + " -prove-asserts -show-inputs",
        ]
    ) + "\n"
    code, output = run([yosys, "-"], input_text=script)
    if "ERROR:" in output:
        return "base case could not run: " + next(
            line for line in output.splitlines() if "ERROR:" in line
        )
    result = pass_log(output, "SAT")
    if "model found: FAIL!" in result:
        return f"a paired signal diverges within {window} cycle(s) {when}"
    if code != 0 or "no model found: SUCCESS!" not in result:
        return "base case did not finish"
    return None


def prove_config(
    manifest_path: Path,
    manifest: dict[str, Any],
    params: dict[str, int],
    work: Path,
    induct_depth: int,
    bounded_depth: int,
    yosys: str,
) -> tuple[str, str]:
    golden = manifest["golden"]
    candidate = manifest["candidate"]
    vhdl_netlist = work / f"{manifest['name']}_{len(params)}_candidate.v"
    vhdl_work = work / "ghdl"
    if not ghdl_synth(manifest_path, candidate, params, vhdl_work, vhdl_netlist):
        return "FAIL", "GHDL synthesis failed"
    normalize_ghdl_isignal_aliases(vhdl_netlist)

    gold_read = yosys_read_verilog(
        golden,
        resolve_sources(manifest_path, golden["sources"]),
        params,
    )
    gate_read = yosys_read_verilog(candidate, [vhdl_netlist], {})
    try:
        gold_map, gate_map = state_maps(
            gold_read, gate_read, golden, candidate, work, yosys
        )
    except ValueError as exc:
        return "FAIL", str(exc)
    init_error = check_init_parity(
        gold_read, gate_read, golden, candidate, manifest, work, yosys,
        map_cmds=(gold_map, gate_map),
    )
    formal = manifest.get("formal", {})
    if init_error is None and (
        formal.get("raw_init_check") or formal.get("require_explicit_init")
    ):
        init_error = check_init_parity(
            gold_read, gate_read, golden, candidate, manifest, work, yosys,
            after_reset=False,
            map_cmds=(gold_map, gate_map),
            compare=bool(formal.get("raw_init_check")),
        )
    if init_error is not None:
        return "FAIL", init_error
    try:
        prepped, unset, registers = prep_design(
            gold_read, gate_read, golden, candidate, (gold_map, gate_map), work, yosys
        )
    except ValueError as exc:
        return "FAIL", str(exc)
    points_json = work / "equiv_points.json"
    points_json.unlink(missing_ok=True)
    kept_txt = work / "equiv_kept.txt"
    kept_txt.unlink(missing_ok=True)
    script = "\n".join(
        [
            f"read_rtlil {prepped.as_posix()}",
            *unset,
            "equiv_make gold gate equiv",
            "hierarchy -top equiv",
            f"write_json {points_json.as_posix()}",
            # equiv_make reroutes readers through the paired nets.  Two pairs
            # on one net can close a loop with no consistent value, and SAT
            # then finds no counterexample on those steps.
            "scc -expect 0",
            # A point whose readers all moved to another point or a constant
            # drives nothing any more, and the cleanup would delete it
            # unproven.  Keep every point, and count them after the cleanup.
            "setattr -set keep 1 t:$equiv",
            # No opt here: with readers rerouted, it could fold or merge
            # registers using values assumed equal during the reset, which
            # the base case does not compare.
            "clean -purge",
            f"tee -q -o {kept_txt.as_posix()} select -count t:$equiv",
            "equiv_struct",
            "equiv_simple",
            f"equiv_induct -undef -seq {induct_depth}",
            # Fails the run if any point is unproven.
            "equiv_status -assert",
        ]
    ) + "\n"
    code, output = run([yosys, "-"], input_text=script)
    status = pass_log(output, "EQUIV_STATUS")
    errors = [line for line in output.splitlines() if "ERROR:" in line]
    unproven = re.search(r"(\d+) are unproven", status)
    count = unproven.group(1) if unproven else "?"
    if any("SCCs but expected 0" in line for line in errors):
        return "FAIL", (
            "pairing made a combinational loop (two paired names on one "
            "net?)"
        )
    if errors and not (unproven and int(count) and len(errors) == 1 and errors[0] in status):
        return "FAIL", errors[0]
    made = equiv_cells(points_json) if points_json.exists() else 0
    kept = re.search(
        r"(\d+) objects", kept_txt.read_text(encoding="utf-8") if kept_txt.exists() else ""
    )
    if not kept or int(kept.group(1)) != made:
        return "FAIL", (
            f"the cleanup left {kept.group(1) if kept else '?'} of the {made} "
            "equivalence point(s) equiv_make made"
        )
    try:
        points = equiv_points(points_json) if made else set()
        print("[formal-parity] registers: " + check_registers(*registers, points))
    except ValueError as exc:
        return "FAIL", str(exc)
    if code == 0 and not errors and unproven and int(count) == 0:
        cells = re.search(r"Found (\d+) \$equiv cells", status)
        if not cells or not int(cells.group(1)) or not points_json.exists():
            return "FAIL", "the proof has no equivalence points"
        k, window = induction_window(output, induct_depth)
        try:
            base_error = check_base_case(
                prepped, unset, manifest, work, yosys, window, points,
            )
            if base_error is None and not manifest.get("formal", {}).get(
                "init_after_reset", True
            ):
                base_error = check_base_case(
                    prepped, unset, manifest, work, yosys, window, points,
                    after_reset=False,
                )
        except ValueError as exc:
            base_error = f"base case: {exc}"
        if base_error is not None:
            return "FAIL", f"equiv_induct closed at step {k}, but {base_error}"
        return "PASS", (
            f"equiv_induct closed at step {k}; base case holds for {window} "
            "cycle(s) after the reset"
            + ("" if manifest.get("formal", {}).get("init_after_reset", True)
               else " and from power-up")
        )
    if not unproven or not int(count):
        return "FAIL", "equiv_status gave no result"
    if bounded_depth <= 0:
        return "FAIL", f"{count} unproven equivalence point(s)"

    reset_inputs = manifest.get("formal", {}).get("reset_inputs", [])
    reset_cycles = int(manifest.get("formal", {}).get("reset_cycles", 0))
    clock_inputs = manifest.get("formal", {}).get("clock_inputs", [])
    zero_inputs = manifest.get("formal", {}).get("zero_inputs", [])
    reset_args: list[str] = []
    for cycle in range(1, bounded_depth + 1):
        for clock in clock_inputs:
            reset_args.extend(["-set-at", str(cycle), f"in_{clock}", "1"])
        for zero in zero_inputs:
            reset_args.extend(["-set-at", str(cycle), f"in_{zero}", "0"])
    for cycle in range(1, reset_cycles + 1):
        for reset in reset_inputs:
            reset_args.extend(["-set-at", str(cycle), f"in_{reset}", "1"])
    if reset_cycles:
        for cycle in range(reset_cycles + 1, bounded_depth + 1):
            for reset in reset_inputs:
                reset_args.extend(["-set-at", str(cycle), f"in_{reset}", "0"])
        reset_args.extend(["-prove-skip", str(reset_cycles)])
    dump_vcd = os.environ.get("FORMAL_PARITY_DUMP_VCD")
    dump_args = f" -dump_vcd {Path(dump_vcd).as_posix()}" if dump_vcd else ""
    show_extra = os.environ.get("FORMAL_PARITY_SHOW", "")
    show_args = "".join(
        f" -show {signal.strip()}"
        for signal in show_extra.split(",")
        if signal.strip()
    )

    bounded = "\n".join(
        [
            f"read_rtlil {prepped.as_posix()}",
            *unset,
            "miter -equiv -make_assert -make_outputs -make_outcmp -flatten gold gate miter",
            "hierarchy -top miter",
            "opt -full",
            "sat "
            f"-seq {bounded_depth} "
            "-set-init-zero "
            + " ".join(reset_args)
            + f" -prove-asserts -show-ports{show_args}{dump_args}",
        ]
    ) + "\n"
    bounded_code, bounded_output = run([yosys, "-"], input_text=bounded)
    if bounded_code != 0:
        return "FAIL", f"{count} unproven point(s), bounded check exited with code {bounded_code}"
    if "no model found" in pass_log(bounded_output, "SAT"):
        return (
            "BOUNDED",
            f"{count} unproven point(s), no counterexample within {bounded_depth} cycles",
        )
    return (
        "FAIL",
        f"{count} unproven point(s), bounded check did not prove equivalence",
    )


def run_manifest(manifest_path: Path) -> bool:
    manifest = load_manifest(manifest_path)
    ok = check_interface(manifest_path, manifest)
    formal = manifest.get("formal")
    if formal is None:
        # A composition of cores that each have their own proof; its
        # behavior is covered by the shared cocotb regression.
        print(f"[formal-parity] {manifest['name']}: interface only, no proof configured")
        return ok
    if not ok:
        # A proof on mismatched ports or misdeclared inputs proves nothing.
        print(f"[formal-parity] {manifest['name']}: Layer 0 failed, proof skipped")
        return False
    induct_depth = int(formal.get("induct_depth", 20))
    bounded_depth = int(formal.get("bounded_depth", 0))
    yosys = find_tool("yosys", "yowasp-yosys")
    if yosys is None:
        print("[formal-parity] missing required tool(s): yosys or yowasp-yosys", file=sys.stderr)
        return False

    with tempfile.TemporaryDirectory(prefix=".formal_hdl_", dir=ROOT) as tmp:
        sets = 0
        for module in formal["modules"]:
            for params in module.get("param_sets", [{}]):
                tag = ", ".join(f"{name}={value}" for name, value in params.items()) or "default"
                # Each parameter set gets its own files.
                sets += 1
                work = Path(tmp) / f"set{sets}"
                work.mkdir()
                try:
                    status, detail = prove_config(
                        manifest_path,
                        manifest,
                        params,
                        work,
                        induct_depth,
                        bounded_depth,
                        yosys,
                    )
                except StepTimeout as exc:
                    status, detail = "TIMEOUT", str(exc)
                except RuntimeError as exc:
                    status, detail = "FAIL", f"{exc}: {exc.__cause__!r}"
                print(
                    f"[formal-parity] {manifest['name']} {module['name']}[{tag}]: "
                    f"{status} - {detail}"
                )
                if status != "PASS":
                    ok = False
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", nargs="*", type=Path, help="manifest(s) to run")
    parser.add_argument(
        "--interface-only",
        action="store_true",
        help="only run Layer 0 manifest/interface checks",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=7200,
        help="seconds one GHDL/yosys run may take before its parameter set is "
        "reported as TIMEOUT; 0 waits forever (default: 7200)",
    )
    args = parser.parse_args()
    global STEP_TIMEOUT
    STEP_TIMEOUT = args.timeout if args.timeout > 0 else None

    manifests = tuple(args.manifest) if args.manifest else DEFAULT_MANIFESTS
    try:
        loaded = [(path, load_manifest(path)) for path in manifests]
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"[formal-parity] manifest error: {exc}", file=sys.stderr)
        sys.exit(1)

    ok = True
    for path, manifest in loaded:
        ok &= check_interface(path, manifest)

    if args.interface_only:
        if not ok:
            sys.exit(1)
        print(f"[formal-parity] interface checks passed for {len(loaded)} manifest(s).")
        return

    if not require_tools("ghdl") or find_tool("yosys", "yowasp-yosys") is None:
        if find_tool("yosys", "yowasp-yosys") is None:
            print(
                "[formal-parity] missing required tool(s): yosys or yowasp-yosys",
                file=sys.stderr,
            )
        sys.exit(1)

    ok = True
    for path, _manifest in loaded:
        ok &= run_manifest(path)

    if not ok:
        sys.exit(1)
    print(f"[formal-parity] formal parity passed for {len(loaded)} manifest(s).")


if __name__ == "__main__":
    main()
