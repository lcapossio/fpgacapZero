#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2027 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Pick the CI jobs a change needs, from the files it touches.

The ``changes`` job in ``.github/workflows/ci.yml`` runs this on pull
requests and gates every other job on its outputs.  Pushes to main and
manual runs pass ``--all`` and run everything, so a gap in the map below
is caught on main even when a pull request skipped the job.

It fails open: a change to the CI itself, to ``pyproject.toml`` or to a
``conftest.py``, a file that no rule knows, or a diff that cannot be read
runs every job.

Patterns use :func:`fnmatch.fnmatchcase`, where ``*`` also matches ``/``:
``rtl/*`` is everything under ``rtl/`` and ``*.py`` is every Python file.

Usage
-----
    python tools/ci_changes.py --all                    # select every job
    python tools/ci_changes.py --base HEAD^1 --head HEAD
    git diff --name-status --no-renames A B | python tools/ci_changes.py --stdin

Writes ``<job>=true|false`` lines to ``$GITHUB_OUTPUT`` when it is set,
and a table to stdout (and ``$GITHUB_STEP_SUMMARY``).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from fnmatch import fnmatchcase

# Any of these selects every job.
RUN_ALL = (
    ".github/workflows/*",
    "tools/ci_changes.py",
    "pyproject.toml",
    "conftest.py",
    "tests/conftest.py",
)

# Job output name -> the files it reads.  Keep in step with ci.yml.
JOBS: dict[str, tuple[str, ...]] = {
    "version_sync": ("VERSION", "rtl/*", "tools/sync_version.py"),
    "lint_python": ("*.py",),
    "install_smoke": ("host/*", "VERSION"),
    "test_host": (
        "host/*",
        "tests/*",
        "rtl/*",
        "tb/*",
        "sim/*",
        "examples/*",
        "tools/*",
        "third_party/*",
        "scripts/*",
        "VERSION",
        "README.md",  # tests/test_docs_sync.py
        "core.json",  # tests/test_core_manifest_rtl.py
    ),
    "frontend_build": ("web/frontend/*", "host/fcapz/web/static/*"),
    "docs_build": (
        "docs/*",
        "mkdocs.yml",
        "README.md",
        "CHANGELOG.md",
        "host/*",  # gen_docs.py CLI tables and API reference
        "rtl/*",  # tests/test_docs_sync.py checks snippets against rtl/
        "VERSION",
        "tools/gen_docs.py",
        "tools/mkdocs_hooks.py",
        "tests/test_docs_sync.py",
        "tests/test_gen_docs.py",
        "tests/test_mkdocs_hooks.py",
    ),
    "lint_rtl": (
        "rtl/*",
        "sim/*",
        "tb/*",
        # run_sim.py and run_yosys_synth.py build some example sources.
        "examples/*.v",
        "examples/*.sv",
        "examples/*.vh",
        "examples/*.svh",
        "examples/*.vhd",
    ),
    "hdl_parity": ("rtl/*", "sim/*"),
    "sim": ("rtl/*", "sim/*", "tb/*"),
}

# Files no job reads.  Listed so they do not count as unknown.
NO_JOB = (
    "LICENSE",
    "CONTRIBUTING.md",
    ".gitignore",
    ".gitattributes",
    ".github/FUNDING.yml",
)


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(path, p) for p in patterns)


def select_jobs(changes: list[tuple[str, str]]) -> tuple[dict[str, bool], str]:
    """Return ``({job: run}, reason)`` for ``(status, path)`` pairs.

    ``status`` is git's ``--name-status`` letter; ``D`` (deleted) also runs
    ``docs_build``, whose strict build fails on a link to a missing file.
    """
    if not changes:
        return dict.fromkeys(JOBS, False), "no files changed"
    selected = dict.fromkeys(JOBS, False)
    for status, path in changes:
        if _matches(path, RUN_ALL):
            return dict.fromkeys(JOBS, True), f"{path} changes CI or shared config"
        known = _matches(path, NO_JOB)
        for job, patterns in JOBS.items():
            if _matches(path, patterns):
                selected[job] = True
                known = True
        if status.startswith("D"):
            selected["docs_build"] = True
        if not known:
            return dict.fromkeys(JOBS, True), f"{path} matches no rule"
    return selected, f"{len(changes)} file(s) changed"


def parse_name_status(text: str) -> list[tuple[str, str]]:
    changes = []
    for line in text.splitlines():
        if not line.strip():
            continue
        status, _, rest = line.partition("\t")
        # Renames and copies carry two paths; count the old one as deleted.
        paths = rest.split("\t")
        if status[:1] in "RC" and len(paths) == 2:
            if status[:1] == "R":
                changes.append(("D", paths[0]))
            changes.append(("A", paths[1]))
        else:
            changes.append((status, paths[-1]))
    return changes


def _git_diff(base: str, head: str) -> str:
    return subprocess.run(
        ["git", "diff", "--name-status", "--no-renames", base, head],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _emit(selected: dict[str, bool], reason: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            for job, run in selected.items():
                fh.write(f"{job}={'true' if run else 'false'}\n")
    lines = [f"CI job selection: {reason}", "", "| job | runs |", "|---|---|"]
    lines += [f"| {job} | {'yes' if run else 'skipped'} |" for job, run in selected.items()]
    table = "\n".join(lines) + "\n"
    print(table, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(table)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true", help="select every job")
    mode.add_argument("--base", help="diff from this revision (needs --head)")
    mode.add_argument("--stdin", action="store_true", help="read git --name-status from stdin")
    parser.add_argument("--head", default="HEAD", help="diff to this revision (default HEAD)")
    args = parser.parse_args(argv)

    if args.all:
        selected, reason = dict.fromkeys(JOBS, True), "full run requested"
    else:
        try:
            text = sys.stdin.read() if args.stdin else _git_diff(args.base, args.head)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = getattr(exc, "stderr", "") or exc
            print(f"warning: cannot read the diff, running every job: {detail}", file=sys.stderr)
            selected, reason = dict.fromkeys(JOBS, True), "diff unavailable"
        else:
            selected, reason = select_jobs(parse_name_status(text))
    _emit(selected, reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
