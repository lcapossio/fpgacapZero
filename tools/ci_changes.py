#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2027 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Pick the CI jobs a change needs, from the files it touches.

The ``changes`` job in ``.github/workflows/ci.yml`` runs this on pull
requests and gates every other job on its outputs.  Pushes to main and
manual runs pass ``--all`` and run everything, so a gap in the map below
is caught on main even when a pull request skipped the job.

Every rule fails open.  A job lists the files known *not* to affect it
(``safe``); any other file runs it, so a new directory, config file or
file type runs the job until someone marks it safe.  ``needs`` overrides
``safe`` for the files a job must always see.  A change to the CI itself or
to shared build and test configuration, a deletion or file-type change that
is not plainly a deletion, or a diff that cannot be read runs every job;
deletions and type changes also run ``docs_build``, whose strict build fails
on a link to a missing file.  The workflow itself skips a job only on an
explicit ``false``, so a selector that writes nothing runs everything.

Patterns use :func:`fnmatch.fnmatchcase`, where ``*`` also matches ``/``:
``rtl/*`` is everything under ``rtl/`` and ``*.md`` is every Markdown file.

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
from typing import NamedTuple

# Any of these selects every job: the CI, and configuration that changes how
# Python packages install, pytest collects, or git checks files out.
RUN_ALL = (
    ".github/workflows/*",
    "tools/ci_changes.py",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "MANIFEST.in",
    "conftest.py",
    "*/conftest.py",
    "pytest.ini",
    "*/pytest.ini",
    "tox.ini",
    ".gitattributes",
    "*/.gitattributes",
    ".gitignore",
)

# Read only by the manual build (or by nothing).
DOCS_ONLY = (
    "docs/*",
    "mkdocs.yml",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    ".github/FUNDING.yml",
)
FRONTEND_SRC = ("web/frontend/*",)
# Test modules and their helpers; tests/conftest.py is in RUN_ALL.
HOST_TESTS = (
    "tests/test_*.py",
    "tests/fixtures/*",
    "tests/broker_fake.py",
    "tests/burst_primes.py",
)
DOCS_TESTS = (
    "tests/test_docs_sync.py",
    "tests/test_gen_docs.py",
    "tests/test_mkdocs_hooks.py",
)
# Example files that no RTL lint, synthesis or simulation script reads.  HDL
# sources and examples/brs_100_gw1nr9/sources.txt are read, so not listed.
EXAMPLE_NON_HDL = tuple(
    f"examples/*.{ext}"
    for ext in (
        "md", "py", "tcl", "xdc", "sdc", "pdc", "qsf", "qpf", "cfg", "xml",
        "svg", "png", "c", "h", "S", "ld", "patch", "isf",
    )
)  # fmt: skip
# Files Ruff never reads (it reads *.py, *.pyi, *.ipynb, Ruff configuration
# and ignore files).
NON_PYTHON = (
    *(
        f"*.{ext}"
        for ext in (
            "md", "v", "sv", "vh", "svh", "vhd", "tcl", "xdc", "sdc", "pdc",
            "qsf", "qpf", "cst", "lpf", "cfg", "xml", "svg", "png", "css",
            "html", "ts", "tsx", "js", "mjs", "json", "yml", "c", "h", "S",
            "ld", "patch", "isf", "txt",
        )
    ),
    "LICENSE",
    "*/LICENSE",
    "VERSION",
)  # fmt: skip


class Rule(NamedTuple):
    safe: tuple[str, ...]
    needs: tuple[str, ...] = ()


# Job output name -> rule.  Keep in step with ci.yml.
# Only host/fcapz/ is safe, never all of host/: pip install -e puts host/ on
# sys.path, so a new top-level package there (say host/cocotbext/) would
# shadow an installed one in every job that installs the project.
JOBS: dict[str, Rule] = {
    # tools/sync_version.py --check: VERSION, rtl/ constants, core.json.
    "version_sync": Rule(
        safe=DOCS_ONLY
        + FRONTEND_SRC
        + HOST_TESTS
        + ("host/fcapz/*", "sim/*", "tb/*", "examples/*", "third_party/*", "scripts/*")
        + ("README.md",),
    ),
    "lint_python": Rule(safe=NON_PYTHON),
    # pip install -e . reads pyproject.toml, VERSION, README.md and host/.
    "install_smoke": Rule(
        safe=DOCS_ONLY
        + FRONTEND_SRC
        + HOST_TESTS
        + ("rtl/*", "sim/*", "tb/*", "examples/*", "third_party/*", "scripts/*", "tools/*")
        + ("core.json",),
    ),
    # The whole suite but the docs tests, which docs-build runs (ci.yml
    # passes --ignore for each).
    "test_host": Rule(safe=DOCS_ONLY + FRONTEND_SRC + DOCS_TESTS),
    # npm test and build in web/frontend/, which writes host/fcapz/web/static/.
    "frontend_build": Rule(
        needs=FRONTEND_SRC + ("host/fcapz/web/static/*",),
        safe=DOCS_ONLY
        + ("host/fcapz/*", "rtl/*", "sim/*", "tb/*", "tests/*", "examples/*", "third_party/*")
        + ("scripts/*", "tools/*", "VERSION", "README.md", "core.json"),
    ),
    # gen_docs.py (host/), mkdocs + tools/mkdocs_hooks.py, and the docs tests,
    # which check snippets against rtl/ and the CLI.  Links into sim/, tb/,
    # examples/ only need the target to exist: deletions are handled apart.
    "docs_build": Rule(
        needs=DOCS_TESTS,
        safe=FRONTEND_SRC
        + HOST_TESTS
        + ("sim/*", "tb/*", "examples/*", "third_party/*", "scripts/*", "core.json"),
    ),
    # Verilator/yosys lint, yosys synthesis (reads examples/brs_100_gw1nr9/),
    # Icarus testbenches (read examples/arty_a7/ sources).
    "lint_rtl": Rule(
        safe=DOCS_ONLY
        + FRONTEND_SRC
        + HOST_TESTS
        + EXAMPLE_NON_HDL
        + ("host/fcapz/*", "third_party/*", "scripts/*", "tools/*.py", "README.md"),
    ),
    # run_hdl_parity.py and the formal manifests: rtl/ and sim/.
    "hdl_parity": Rule(
        safe=DOCS_ONLY
        + FRONTEND_SRC
        + HOST_TESTS
        + ("host/fcapz/*", "tb/*", "examples/*", "third_party/*", "scripts/*", "tools/*.py")
        + ("README.md",),
    ),
    # cocotb over rtl/, sim/, tb/ with the host-driven targets left out
    # (--no-host); tb/cocotb/core_test.py reads VERSION, and
    # pip install -e .[hdl] reads README.md.
    "sim": Rule(
        safe=DOCS_ONLY
        + FRONTEND_SRC
        + HOST_TESTS
        + ("host/fcapz/*", "examples/*", "third_party/*", "scripts/*", "tools/*.py", "core.json"),
    ),
    # The cocotb targets that drive host/fcapz (--suite host): sim's inputs
    # plus host/.
    "sim_host": Rule(
        safe=DOCS_ONLY
        + FRONTEND_SRC
        + HOST_TESTS
        + ("examples/*", "third_party/*", "scripts/*", "tools/*.py", "core.json"),
    ),
}

# git --name-status letters handled per file; any other runs everything.
_KNOWN_STATUS = ("A", "M", "D", "T")


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(path, p) for p in patterns)


def select_jobs(changes: list[tuple[str, str]]) -> tuple[dict[str, bool], str]:
    """Return ``({job: run}, reason)`` for ``(status, path)`` pairs."""
    if not changes:
        return dict.fromkeys(JOBS, False), "no files changed"
    selected = dict.fromkeys(JOBS, False)
    for status, path in changes:
        if _matches(path, RUN_ALL):
            return dict.fromkeys(JOBS, True), f"{path} changes CI or shared config"
        if status[:1] not in _KNOWN_STATUS:
            return dict.fromkeys(JOBS, True), f"{path} has git status {status!r}"
        for job, rule in JOBS.items():
            if _matches(path, rule.needs) or not _matches(path, rule.safe):
                selected[job] = True
        if status[:1] in ("D", "T"):
            selected["docs_build"] = True
    return selected, f"{len(changes)} file(s) changed"


def parse_name_status(text: str) -> list[tuple[str, str]]:
    """Parse ``git diff --name-status`` output, newline- or NUL-separated."""
    if "\0" in text:
        fields = [f for f in text.split("\0") if f]
        records = []
        i = 0
        while i < len(fields):
            status = fields[i]
            width = 2 if status[:1] in "RC" else 1
            records.append([status, *fields[i + 1 : i + 1 + width]])
            i += 1 + width
    else:
        records = [line.split("\t") for line in text.splitlines() if line.strip()]
    changes = []
    for status, *paths in records:
        # Renames and copies carry two paths; count the old one as deleted.
        if status[:1] in "RC" and len(paths) == 2:
            if status[:1] == "R":
                changes.append(("D", paths[0]))
            changes.append(("A", paths[1]))
        else:
            # A quoted (unusual) path matches no safe pattern: it fails open.
            changes.append((status, paths[-1] if paths else ""))
    return changes


def _git_diff(base: str, head: str) -> str:
    return subprocess.run(
        ["git", "diff", "-z", "--name-status", "--no-renames", base, head],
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
