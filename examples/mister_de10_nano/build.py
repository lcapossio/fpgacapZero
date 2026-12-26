#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Build a MiSTer DE10-Nano debug RBF from a pinned upstream core."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parent
RTL = EXAMPLE.parents[1] / "rtl"


@dataclass(frozen=True)
class Core:
    project: str
    repository: str
    revision: str
    anchor: bytes


CORES = {
    "template": Core(
        "Template", "Template_MiSTer", "3ea1134cf05d62c2b1db30362277a823d739ced2",
        b"endmodule",
    ),
    "nes": Core(
        "NES", "NES_MiSTer", "9a63821173b6da4d6e95dcbe2e2a322ec8171144",
        b"NES nes (",
    ),
}

PLL_SELECTOR = (
    b"[join [list $::quartus(qip_path) pll_q "
    b"[regexp -inline {[0-9]+} $quartus(version)] .qip] {}]"
)
# These projects provide PLL manifests for 13 and 17. Their 17 project revisions
# use the pll_q17 manifest, including when built with a later Standard or Lite.
PLL_QIP = b"[file join $::quartus(qip_path) pll_q17.qip]"


def replace_once(path: Path, original: bytes, replacement: bytes) -> None:
    content = path.read_bytes()
    if content.count(original) != 1:
        raise RuntimeError(f"Expected one occurrence of {original!r} in {path}")
    path.write_bytes(content.replace(original, replacement, 1))


def stage_core(build_dir: Path, core: Core, source: Path | None) -> None:
    repository = str(source.resolve()) if source else (
        f"https://github.com/MiSTer-devel/{core.repository}.git"
    )
    git = ["git", "-C", str(build_dir)]
    subprocess.run([*git, "init", "--quiet"], check=True)
    subprocess.run(
        [*git, "fetch", "--depth=1", "--no-tags", "--", repository, core.revision],
        check=True,
    )
    subprocess.run([*git, "checkout", "--quiet", "--detach", "FETCH_HEAD"], check=True)
    replace_once(build_dir / "sys" / "sys.qip", PLL_SELECTOR, PLL_QIP)


def add_debug_core(build_dir: Path, core: Core, key: str) -> None:
    debug_rtl = build_dir / "fcapz"
    shutil.copytree(RTL, debug_rtl, ignore=shutil.ignore_patterns("vhdl"))
    shutil.copyfile(EXAMPLE / "mister_fcapz_ela.sv", debug_rtl / "mister_fcapz_ela.sv")

    top = build_dir / f"{core.project}.sv"
    newline = b"\r\n" if b"\r\n" in top.read_bytes() else b"\n"
    shutil.copyfile(EXAMPLE / f"{key}.svh", debug_rtl / f"{key}.svh")
    include = f'`include "fcapz/{key}.svh"'.encode()
    replace_once(top, core.anchor, include + newline + newline + core.anchor)

    with (build_dir / "files.qip").open("ab") as qip:
        qip.write(
            b"\n# fcapz debug build\n"
            b"set_global_assignment -name QIP_FILE fcapz/fcapz_intel.qip\n"
            b"set_global_assignment -name SYSTEMVERILOG_FILE fcapz/mister_fcapz_ela.sv\n"
        )
        if key == "nes":
            reader = "mister_fcapz_burst_read"
            shutil.copyfile(EXAMPLE / f"{reader}.v", debug_rtl / f"{reader}.v")
            # Select the compact reader in the staged copy of fcapz's Intel wrapper.
            replace_once(
                debug_rtl / "fcapz_ela_intel.v", b"    jtag_burst_read #(",
                f"    {reader} #(".encode(),
            )
            qip.write(f"set_global_assignment -name VERILOG_FILE fcapz/{reader}.v\n".encode())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("core", choices=CORES)
    parser.add_argument("--source", type=Path, help="Local Git repository containing the pin")
    parser.add_argument("--quartus-sh", help="Path to the Quartus Standard or Lite shell")
    parser.add_argument("--out", type=Path, default=EXAMPLE / "out", help="Parent build directory")
    parser.add_argument("--baseline", action="store_true", help="Build without the analyzer")
    parser.add_argument("--prepare-only", action="store_true", help="Stage sources without Quartus")
    parser.add_argument(
        "--hdmi-setup-margin", action="store_true",
        help="Add 0.20 ns of HDMI pixel-clock setup margin to the NES debug build",
    )
    parser.add_argument(
        "--no-auto-carry-chains", action="store_true",
        help="Disable automatic carry-chain synthesis for Quartus optimizer troubleshooting",
    )
    args = parser.parse_args()
    quartus_sh = shutil.which(args.quartus_sh or "quartus_sh")
    if not args.prepare_only and not quartus_sh:
        parser.error("quartus_sh was not found. Pass --quartus-sh with a Cyclone V edition.")
    if args.source is not None and not args.source.is_dir():
        parser.error(f"Local source directory does not exist: {args.source}")
    if args.hdmi_setup_margin and (args.core != "nes" or args.baseline):
        parser.error("--hdmi-setup-margin requires an NES debug build")

    core = CORES[args.core]
    variant = "baseline" if args.baseline else "fcapz"
    try:
        out = args.out.resolve()
        out.mkdir(parents=True, exist_ok=True)
        build_dir = Path(tempfile.mkdtemp(prefix=f"{args.core}-{variant}-", dir=out))
        print(f"[mister] {core.repository} {core.revision} in {build_dir}", flush=True)
        stage_core(build_dir, core, args.source)
        if not args.baseline:
            add_debug_core(build_dir, core, args.core)
        settings = build_dir / f"{core.project}.qsf"
        if args.hdmi_setup_margin:
            shutil.copyfile(EXAMPLE / "nes_hdmi_setup.sdc", build_dir / "fcapz/nes_hdmi_setup.sdc")
            with settings.open("ab") as qsf:
                qsf.write(b"\nset_global_assignment -name SDC_FILE fcapz/nes_hdmi_setup.sdc\n")
        if args.no_auto_carry_chains:
            with settings.open("ab") as qsf:
                qsf.write(b"\nset_global_assignment -name AUTO_CARRY_CHAINS OFF\n")
        if args.prepare_only:
            return 0

        log = build_dir / "quartus.log"
        print(f"[mister] Quartus log: {log}", flush=True)
        with log.open("wb") as output:
            subprocess.run(
                [quartus_sh, "--flow", "compile", core.project],
                cwd=build_dir,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=True,
            )
        rbf = build_dir / "output_files" / f"{core.project}.rbf"
        if not rbf.is_file() or rbf.stat().st_size == 0:
            raise RuntimeError(f"Quartus did not produce {rbf}")

        artifact = build_dir / f"{core.project}_{variant}.rbf"
        if not args.baseline:
            probe_map = artifact.with_suffix(".prob")
            shutil.copyfile(EXAMPLE / probe_map.name, probe_map)
            print(f"[mister] Probe map: {probe_map}")
        shutil.copyfile(rbf, artifact)
        print(f"[mister] Bitstream: {artifact}")
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[mister] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
