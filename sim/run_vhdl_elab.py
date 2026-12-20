#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that the VHDL PolarFire ELA wrappers elaborate with every optional block on and off.

The wrappers take their optional blocks from component declarations, and VHDL
tools build an unbound component as an empty box with at most a warning. For
every setting of the options this gate

1. synthesizes the wrapper with GHDL from all files, with unbound components
   as errors, and checks that the netlist holds exactly the entities that the
   setting needs;
2. synthesizes it again from the files of only those entities. Libero
   leaves the other files out, so a direct `entity work.x` of an unused block
   stops the build there.

The full wrapper is also built with timestamps, so a block that does not get
the timestamp width fails on a port width.
"""

from __future__ import annotations

import argparse
import itertools
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VHDL = ROOT / "rtl" / "vhdl"
CORE = VHDL / "core"

PACKAGES = (VHDL / "pkg" / "fcapz_pkg.vhd", VHDL / "pkg" / "fcapz_util_pkg.vhd")
# One entity per file, named after it, in compile order.
ENTITIES = (
    ROOT / "sim" / "ujtag_stub.vhd",
    CORE / "reset_sync.vhd",
    CORE / "fcapz_dpram.vhd",
    CORE / "fcapz_ela.vhd",
    CORE / "fcapz_ela_tiny.vhd",
    CORE / "fcapz_regbus_mux.vhd",
    CORE / "fcapz_eio.vhd",
    CORE / "jtag_reg_iface.vhd",
    CORE / "jtag_burst_read.vhd",
    CORE / "jtag_pipe_iface.vhd",
    VHDL / "jtag_tap" / "jtag_tap_polarfire.vhd",
)
# Wrapper -> the generics to vary and their values.
WRAPPERS = {
    "fcapz_ela_polarfire": {
        "SINGLE_CHAIN_BURST": (0, 1),
        "BURST_EN": (0, 1),
        "EIO_EN": (0, 1),
        "TIMESTAMP_W": (0, 32),
    },
    "fcapz_ela_tiny_polarfire": {"SINGLE_CHAIN_BURST": (0, 1), "BURST_EN": (0, 1)},
}
# Entities that every setting of a wrapper needs.
ALWAYS = {
    "fcapz_ela_polarfire": {"fcapz_ela"},
    "fcapz_ela_tiny_polarfire": {"fcapz_ela_tiny"},
}
for _entities in ALWAYS.values():
    _entities |= {"ujtag", "jtag_tap_polarfire", "reset_sync", "fcapz_dpram"}


def entity(path: Path) -> str:
    return path.stem.removesuffix("_stub")


def configurations(wrapper: str) -> list[dict[str, int]]:
    options = WRAPPERS[wrapper]
    return [dict(zip(options, values)) for values in itertools.product(*options.values())]


def optional_blocks(generics: dict[str, int]) -> set[str]:
    """The blocks that a setting switches on, worked out from the options alone."""
    if generics["SINGLE_CHAIN_BURST"]:
        blocks = {"jtag_pipe_iface"}
    else:
        blocks = {"jtag_reg_iface"} | ({"jtag_burst_read"} if generics["BURST_EN"] else set())
    if generics.get("EIO_EN"):
        blocks |= {"fcapz_regbus_mux", "fcapz_eio"}
    return blocks


class ElabError(Exception):
    """GHDL's error lines, or a netlist without the expected entities."""


def synthesize(top: str, files: list[Path], generics: dict[str, int], *flags: str) -> str:
    """Return the wrapper's netlist."""
    command = [
        "ghdl",
        "--synth",
        "--std=08",
        # The cores' variables look like latches to GHDL.
        "--latches",
        "--out=verilog",
        *flags,
        "-gDEPTH=16",
        *(f"-g{name}={value}" for name, value in generics.items()),
        *map(str, files),
        "-e",
        top,
    ]
    # An empty working directory: no library left by another run.
    with tempfile.TemporaryDirectory(prefix="fcapz_vhdl_elab_") as work:
        result = subprocess.run(command, cwd=work, text=True, capture_output=True)
    if result.returncode:
        lines = result.stderr.splitlines()
        raise ElabError("\n".join([s for s in lines if "error:" in s] or lines[-10:]))
    return result.stdout


def used_entities(netlist: str, top: str, files: list[Path]) -> set[str]:
    """Entities in a netlist whose module names are the entity name plus a suffix."""
    # The wrapper's own name starts with the name of its core, so it must match first.
    candidates = [top, *map(entity, files)]
    used = set()
    for module in re.findall(r"^\s*module\s+(\w+)", netlist, re.MULTILINE):
        names = [name for name in candidates if f"{module}_".lower().startswith(f"{name}_")]
        if names:
            used.add(max(names, key=len))
    return used - {top}


def check(top: str, source: Path, generics: dict[str, int], files: list[Path]) -> set[str]:
    """Check one configuration and return the entities it uses."""
    netlist = synthesize(top, [*PACKAGES, *files, source], generics, "-Werror=binding")
    used = used_entities(netlist, top, files)
    expected = ALWAYS[top] | optional_blocks(generics)
    # The second run cannot treat unbound components as errors, because GHDL
    # also reports those in branches that are off. So the file list must be right.
    if used != expected:
        raise ElabError(
            f"wrong entities in the netlist: missing {sorted(expected - used)}, "
            f"unexpected {sorted(used - expected)}"
        )
    synthesize(top, [*PACKAGES, *(f for f in files if entity(f) in used), source], generics)
    return used


def strip_comments(text: str) -> str:
    return re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.DOTALL)


def edit(pattern: str, replacement: str, text: str, what: str) -> str:
    """Replace the only match, in any letter case, or stop: a fault must really be put in."""
    text, count = re.subn(pattern, replacement, text, flags=re.IGNORECASE)
    if count != 1:
        raise SystemExit(f"self-test expected one match for {what}, found {count}")
    return text


def direct_instance(text: str, block: str) -> str:
    """The wrapper with one component instance turned into `entity work.<block>`."""
    return edit(
        rf"(\w+\s*:\s*)(?:component\s+)?{block}\b",
        rf"\1entity work.{block}",
        text,
        f"an instance of {block}",
    )


def without_timestamp_width(text: str, block: str) -> str:
    """The wrapper with TIMESTAMP_W at its default of 0 on one instance."""
    return edit(
        rf"(:\s*(?:component\s+)?{block}\s+generic\s+map\s*\([^;]*?\bTIMESTAMP_W\s*=>\s*)\w+",
        r"\g<1>0",
        text,
        f"TIMESTAMP_W on {block}",
    )


def run_self_test(workdir: Path) -> bool:
    """Prove that the gate rejects known bad wrappers.

    The faults are an unbound block, a direct instance of a block that can be
    off, and a block that does not get the timestamp width.
    """
    ok = True
    for top in WRAPPERS:
        source = VHDL / f"{top}.vhd"
        text = strip_comments(source.read_text(encoding="utf-8"))
        for block in sorted(set().union(*map(optional_blocks, configurations(top)))):
            unbound = [f for f in ENTITIES if entity(f) != block]
            faults = [
                ("without its file", text, unbound, "is not bound"),
                (
                    "as a direct instance",
                    direct_instance(text, block),
                    list(ENTITIES),
                    f'"{block}" not found',
                ),
            ]
            if "TIMESTAMP_W" in WRAPPERS[top] and block in ("jtag_pipe_iface", "jtag_burst_read"):
                narrow = without_timestamp_width(text, block)
                message = "mismatching vector length"
                faults.append(("without the timestamp width", narrow, list(ENTITIES), message))
            for label, faulty, files, expected in faults:
                path = workdir / source.name
                path.write_text(faulty, encoding="utf-8")
                errors = []
                for generics in configurations(top):
                    try:
                        check(top, path, generics, files)
                    except ElabError as error:
                        errors.append(str(error))
                if any(expected in error for error in errors):
                    print(f"[vhdl-elab] self-test ok: {top} rejected with {block} {label}")
                    continue
                print(f"[vhdl-elab] FAILED: self-test did not reject {top} with {block} {label}")
                print("\n".join(dict.fromkeys(errors)))
                ok = False
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test", action="store_true", help="also prove the gate rejects known bad wrappers"
    )
    args = parser.parse_args()
    if shutil.which("ghdl") is None:
        print("ghdl not found on PATH", file=sys.stderr)
        sys.exit(127)

    ok = True
    count = 0
    for top in WRAPPERS:
        for generics in configurations(top):
            count += 1
            label = " ".join([top, *(f"{name}={value}" for name, value in generics.items())])
            try:
                used = check(top, VHDL / f"{top}.vhd", generics, list(ENTITIES))
            except ElabError as error:
                print(f"[vhdl-elab] FAILED {label}\n{error}")
                ok = False
                continue
            unused = sorted({entity(f) for f in ENTITIES} - used)
            print(f"[vhdl-elab] ok {label} (without {', '.join(unused)})")
    if args.self_test:
        with tempfile.TemporaryDirectory(prefix="fcapz_vhdl_elab_") as tmp:
            ok = run_self_test(Path(tmp)) and ok
    if not ok:
        sys.exit(1)
    print(f"VHDL elaboration check passed for {count} configuration(s).")


if __name__ == "__main__":
    main()
