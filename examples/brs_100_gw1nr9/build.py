#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Craig Haywood - BrisbaneSilicon - <support@brisbanesilicon.com.au>

"""Build the BRS-100-GW1NR9 reference design with Gowin EDA or the open-source tools.

Usage
-----
    python examples/brs_100_gw1nr9/build.py
        # NOTE: default, ~1-2 min

    python examples/brs_100_gw1nr9/build.py --gowin PATH/TO/GoWIN/INSTALL
        # NOTE: if GoWIN installation isn't on PATH

    python examples/brs_100_gw1nr9/build.py --gowin PATH/TO/gw_sh
        # NOTE: explicit gw_sh executable path also works

    python examples/brs_100_gw1nr9/build.py --variant manager
        # NOTE: core-manager variant (brs_100_gw1nr9_manager_top.v), built
        # under out_manager/; its tests are test_hw_manager.py

Exit code 0 on success, non-zero otherwise.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
BUILD_SCRIPT = ROOT / "examples" / "brs_100_gw1nr9" / "build_brs_100_gw1nr9.tcl"
PROJECT_PARENT = ROOT / "examples" / "brs_100_gw1nr9"
# Project folder and bitstream per variant (build_brs_100_gw1nr9.tcl).
VARIANTS = {
    "default": ("out", "fcapz_brs_100_gw1nr9.fs"),
    "manager": ("out_manager", "fcapz_brs_100_gw1nr9_manager.fs"),
}

GW_SH_PROC = "gw_sh.exe" if sys.platform == "win32" else "gw_sh"

# GoWIN helper processes that hold file handles into the project's runs
# directory.  If a previous build was killed mid-synthesis, these can be
# left behind as orphans and cause "permission denied" on re-create.
HELPER_NAMES_WIN = {
    GW_SH_PROC,
}

# NOTE: common helper script for all examples ?
def _runs_dir_is_deletable(project_dir: Path) -> bool:
    """Probe whether the project's runs dir can be removed.

    Attempts to open *every* regular file in the runs tree for append
    (which requires the same share mode as delete).  If any file is
    locked by another process (Windows Defender, Search indexer,
    orphaned helper), returns False.  Does not modify anything.
    """
    if not project_dir.exists():
        return True
    try:
        for path in project_dir.rglob("*"):
            if path.is_file():
                try:
                    # Open exclusive for write (DELETE access implied on Windows)
                    with open(path, "r+b"):
                        pass
                except PermissionError:
                    return False
                except OSError:
                    return False
    except OSError:
        return False
    return True


def cleanup_orphans() -> int:
    """Kill GoWIN helper processes left over from a killed build.

    Windows only.  Only orphans are terminated: processes named in the helper
    list whose parent process is gone.  A helper with a live parent belongs to
    a running build or session and is left alone.

    Returns the number of processes terminated.
    """

    killed = 0

    # Only Windows needs this: an open handle there blocks deleting the
    # project directory.  On Linux open files don't block unlink, and an
    # orphan can't be told apart reliably (subreapers adopt it, not init),
    # so nothing is killed.
    if sys.platform == "win32":
        # Locate powershell.exe explicitly — it is not always on the
        # subprocess PATH under some shells (e.g. Git Bash) even though
        # it exists at the standard Windows location.
        ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
        if not ps_exe:
            windir = os.environ.get("SystemRoot", r"C:\Windows")
            candidate = Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            if candidate.is_file():
                ps_exe = str(candidate)
        if not ps_exe:
            print("[build.py] warning: powershell.exe not found, skipping orphan cleanup")
            return 0

        names_arg = ",".join(f"'{n}'" for n in sorted(HELPER_NAMES_WIN))
        ps = (
            f"$names = @({names_arg}); "
            "Get-CimInstance Win32_Process | "
            "Where-Object { $names -contains $_.Name -and "
            "($_.ExecutablePath -like '*GoWIN*' -or $_.ExecutablePath -like '*Xilinx*') } | "
            "ForEach-Object { "
            "$parent = Get-CimInstance Win32_Process "
            "-Filter \"ProcessId=$($_.ParentProcessId)\" -ErrorAction SilentlyContinue; "
            "if (-not $parent -or $parent.CreationDate -gt $_.CreationDate) "
            "{ \"$($_.ProcessId)`t$($_.ExecutablePath)\" } }"
        )
        try:
            result = subprocess.run(
                [ps_exe, "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return 0
        # PowerShell may exit with code 1 even when the pipeline produced the
        # expected output (e.g. a warning on an unrelated Get-Process lookup).
        # Parse stdout regardless — if it has no digit lines, killed stays 0.

        for line in result.stdout.splitlines():
            parts = line.strip().split("\t", 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid_str, path = parts
            try:
                tk = subprocess.run(
                    ["taskkill", "/F", "/PID", pid_str],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue
            if tk.returncode == 0:
                killed += 1
                print(f"[build.py] terminated orphan GoWIN helper pid={pid_str} ({path})")
            else:
                reason = (tk.stderr or tk.stdout).strip().splitlines()
                print(f"[build.py] warning: could not terminate orphan pid={pid_str} "
                      f"({path}): {reason[-1] if reason else tk.returncode}")

    return killed


def find_gowin(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path.resolve()

        gw_sh = path / "IDE" / "bin" / GW_SH_PROC
        if gw_sh.is_file():
            return gw_sh.resolve()

        raise RuntimeError(
            f"--gowin must be a GoWIN install root or {GW_SH_PROC} executable: {path}"
        )

    found = shutil.which(GW_SH_PROC)
    if not found:
        raise RuntimeError(
            f"{GW_SH_PROC} not on PATH; pass --gowin or source GoWIN's settings script"
        )
    return Path(found).resolve()

def load_linux_dependencies(gw_sh: Path):
    ide_path = gw_sh.parent.parent
    lib_path = ide_path / "lib"
    if not lib_path.exists():
        raise RuntimeError(f"{str(lib_path)} doesn't exist - check GoWIN IDE install")

    libfreetype_path = Path("/lib/x86_64-linux-gnu/libfreetype.so")
    if not libfreetype_path.exists():
        s = str(libfreetype_path)
        raise RuntimeError(f"Unable to find '{s}', is 'libfreetype6-dev' installed?")

    libz_path = Path("/lib/x86_64-linux-gnu/libz.so.1")
    if not libz_path.exists():
        s = str(libz_path)
        raise RuntimeError(f"Unable to find '{s}', is 'zlib1g' / 'zlib1g-dev' installed?")

    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = lib_path
    env["LD_PRELOAD"] = f"{str(libfreetype_path)}:{str(libz_path)}"

    return env

def load_windows_dependencies(gw_sh: Path):
    env = os.environ.copy()

    # TODO: anything to do here ?
    _ = gw_sh

    return env

def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--gowin",
        default=None,
        help="Path to GoWIN installation root or gw_sh executable",
    )
    parser.add_argument(
        "--variant", choices=sorted(VARIANTS), default="default",
        help="default: ELA + EIO wrapper; manager: core-manager hub",
    )
    parser.add_argument(
        "--toolchain", choices=("gowin", "oss"), default="gowin",
        help="build with Gowin EDA (default) or Yosys, nextpnr and Apicula",
    )
    oss_db = parser.add_mutually_exclusive_group()
    oss_db.add_argument(
        "--nextpnr-source", type=Path,
        help="matching nextpnr source tree used to generate the OSS JTAG chip database",
    )
    oss_db.add_argument(
        "--chipdb", type=Path,
        help="use an existing nextpnr GW1N-9C chip database with native GW_JTAG support",
    )
    args = parser.parse_args()

    project_name, bitname = VARIANTS[args.variant]
    if args.toolchain == "oss":
        if args.gowin:
            parser.error("--gowin requires --toolchain gowin")

        from build_oss import build

        try:
            return build(args.variant, bitname, args.nextpnr_source, args.chipdb)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"[build.py] error: {exc}", file=sys.stderr)
            return 1
    if args.nextpnr_source or args.chipdb:
        parser.error("--nextpnr-source and --chipdb require --toolchain oss")

    project_dir = PROJECT_PARENT / project_name
    bitfile = project_dir / bitname

    gw_sh = find_gowin(args.gowin)

    # Clean up orphaned GoWIN helper processes from a prior killed build
    # before launching — otherwise they hold file handles into the runs
    # directory and cause "Project 1-161: Failed to remove the directory".
    killed = cleanup_orphans()
    if killed:
        # Give the OS a moment to release the file handles
        import time
        time.sleep(2)

    # Even after orphan cleanup, the OS may still hold a file handle in
    # the old runs dir (Defender scan, delayed close).  Detect that state
    # and sidestep it by building under a timestamped project directory.
    # The bitstream always lands at the same final path, so downstream
    # tools don't care which project dir produced it.
    if project_dir.exists() and not _runs_dir_is_deletable(project_dir):
        import time
        stale_name = f"{project_name}_stale_{int(time.time())}"
        stale_dir = PROJECT_PARENT / stale_name
        try:
            project_dir.rename(stale_dir)
            print(
                f"[build.py] old project dir was locked; renamed to "
                f"{stale_dir.name} and starting fresh"
            )
        except OSError:
            # Rename failed too — fall back to a fresh-named sibling dir.
            # Caller's build will use the sibling; bitstream still ends
            # up at the canonical example path via the tcl copy step.
            sibling = PROJECT_PARENT / f"{project_name}_{int(time.time())}"
            print(
                f"[build.py] old project dir locked and cannot be renamed; "
                f"building under sibling path {sibling}"
            )
            # Tell the tcl script to use this dir by setting an env var
            os.environ["FPGACAP_PROJECT_DIR"] = str(sibling)

    if not BUILD_SCRIPT.is_file():
        print(f"error: tcl script not found: {BUILD_SCRIPT}", file=sys.stderr)
        return 2

    variant_args = ["manager"] if args.variant == "manager" else []
    if sys.platform == "linux":
        env = load_linux_dependencies(gw_sh)
        cmd = [str(gw_sh), str(BUILD_SCRIPT), str(ROOT), *variant_args]
    elif sys.platform == "win32":
        env = load_windows_dependencies(gw_sh)
        cmd = [str(gw_sh), str(BUILD_SCRIPT), str(ROOT), *variant_args]
    else:
        print(f"error: unsupported platform: {sys.platform}", file=sys.stderr)
        return 2

    try:
        result = subprocess.run(cmd, cwd=PROJECT_PARENT, env=env, check=False)
    except FileNotFoundError as exc:
        print(f"error: failed to launch gw_sh: {exc}", file=sys.stderr)
        return 3

    if result.returncode != 0:
        print(
            f"[build.py] {GW_SH_PROC} exited with code {result.returncode}; ",
            file=sys.stderr,
        )
        return result.returncode

    if not bitfile.is_file():
        print(
            f"[build.py] build reported success but bitfile missing: {bitfile}",
            file=sys.stderr,
        )
        return 4

    print(f"[build.py] success: {bitfile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
