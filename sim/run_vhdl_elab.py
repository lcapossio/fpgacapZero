#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that the VHDL PolarFire ELA wrappers elaborate in every configuration.

The wrappers take their optional blocks from component declarations, and VHDL
tools build an unbound component as an empty box with at most a warning. For
every setting of the options this gate

1. synthesizes the wrapper with GHDL from all files, with unbound components
   as errors, and reads from the netlist which entities the setting uses;
2. synthesizes it again from the files of only those entities. Libero
   leaves the other files out, so a direct `entity work.x` of an unused block
   stops the build there.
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
# Wrapper -> the options that switch blocks on and off.
WRAPPERS = {
    "fcapz_ela_polarfire": ("SINGLE_CHAIN_BURST", "BURST_EN", "EIO_EN"),
    "fcapz_ela_tiny_polarfire": ("SINGLE_CHAIN_BURST", "BURST_EN"),
}


def entity(path: Path) -> str:
    return path.stem.removesuffix("_stub")


def configurations(wrapper: str) -> list[dict[str, int]]:
    options = WRAPPERS[wrapper]
    return [dict(zip(options, values)) for values in itertools.product((0, 1), repeat=len(options))]


class ElabError(Exception):
    """GHDL's error lines."""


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


def used_entities(netlist: str, files: list[Path]) -> set[str]:
    """Entities in a netlist whose module names are the entity name plus a suffix."""
    used = set()
    for module in re.findall(r"^module (\w+)", netlist, re.MULTILINE):
        names = [entity(f) for f in files if f"{module}_".lower().startswith(f"{entity(f)}_")]
        if names:
            used.add(max(names, key=len))
    return used


def check(top: str, source: Path, generics: dict[str, int], files: list[Path]) -> set[str]:
    """Check one configuration and return the entities it uses."""
    netlist = synthesize(top, [*PACKAGES, *files, source], generics, "-Werror=binding")
    used = used_entities(netlist, files)
    synthesize(top, [*PACKAGES, *(f for f in files if entity(f) in used), source], generics)
    return used


def run_self_test(workdir: Path) -> bool:
    """Prove that the gate rejects an unbound block and a direct instance of an unused one."""
    ok = True
    for top in WRAPPERS:
        source = VHDL / f"{top}.vhd"
        text = source.read_text(encoding="utf-8")
        for block in sorted(set(re.findall(r"^\s*component\s+(\w+)", text, re.MULTILINE))):
            direct = workdir / source.name
            direct.write_text(
                re.sub(rf"(\w+\s*:\s*){block}\b", rf"\1entity work.{block}", text),
                encoding="utf-8",
            )
            unbound = [f for f in ENTITIES if entity(f) != block]
            for label, path, files, expected in (
                ("without its file", source, unbound, "is not bound"),
                ("as a direct instance", direct, list(ENTITIES), f'"{block}" not found'),
            ):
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
