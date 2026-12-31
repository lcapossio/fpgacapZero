# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2027 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""tools/ci_changes.py: which CI jobs a pull request's files select."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ci_changes", ROOT / "tools" / "ci_changes.py")
ci_changes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_changes)

ALL = set(ci_changes.JOBS)


def _run(*paths: str, status: str = "M") -> set[str]:
    selected, _ = ci_changes.select_jobs([(status, p) for p in paths])
    return {job for job, run in selected.items() if run}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (("docs/specs/register_map.md",), {"docs_build"}),
        (("CHANGELOG.md",), {"docs_build"}),
        (("mkdocs.yml",), {"docs_build"}),
        (("web/frontend/src/App.tsx",), {"frontend_build"}),
        (("LICENSE", "CONTRIBUTING.md"), set()),
        (("examples/arty_a7/build.tcl",), {"test_host"}),
        (("examples/arty_a7/hw_test.py",), {"test_host", "lint_python"}),
        (("examples/arty_a7/fcapz_axi_guard.v",), {"test_host", "lint_rtl"}),
        (("examples/brs_100_gw1nr9/top.vhd",), {"test_host", "lint_rtl"}),
        (("tb/cocotb/core_test.py",), {"test_host", "lint_python", "lint_rtl", "sim"}),
        (
            ("rtl/fcapz_ela.v",),
            {"version_sync", "test_host", "docs_build", "lint_rtl", "hdl_parity", "sim"},
        ),
        (
            ("host/fcapz/cli.py",),
            {"lint_python", "install_smoke", "test_host", "docs_build"},
        ),
        (
            ("host/fcapz/web/static/index.html",),
            {"install_smoke", "test_host", "docs_build", "frontend_build"},
        ),
        (("tests/test_docs_sync.py",), {"lint_python", "test_host", "docs_build"}),
        (("core.json",), {"test_host"}),
    ],
)
def test_paths_select_jobs(paths, expected):
    assert _run(*paths) == expected


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        "tools/ci_changes.py",
        "pyproject.toml",
        "conftest.py",
        "tests/conftest.py",
        "some_new_top_level_file.txt",  # unknown files fail open
    ],
)
def test_run_everything(path):
    assert _run("docs/index.md", path) == ALL


def test_deleting_any_file_runs_the_docs_build():
    # mkdocs --strict fails on a link to a file that no longer exists.
    assert _run("examples/arty_a7/old_notes.txt", status="D") == {"test_host", "docs_build"}


def test_rename_counts_old_path_as_deleted():
    changes = ci_changes.parse_name_status("R100\tLICENSE\tLICENSE.txt\n")
    assert ("D", "LICENSE") in changes
    assert ("A", "LICENSE.txt") in changes


def test_no_changes_runs_nothing():
    assert _run() == set()


def test_workflow_gates_match_the_script():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    gated = set(re.findall(r"needs\.changes\.outputs\.(\w+) == 'true'", text))
    declared = set(re.findall(r"^      (\w+): \$\{\{ steps\.select\.outputs\.\1 \}\}$", text, re.M))
    assert gated == ALL
    assert declared == ALL


def test_github_output(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert ci_changes.main(["--all"]) == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    assert sorted(lines) == sorted(f"{job}=true" for job in ALL)


def test_unreadable_diff_runs_everything(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert ci_changes.main(["--base", "no-such-revision-xyz", "--head", "HEAD"]) == 0
    assert all(line.endswith("=true") for line in out.read_text(encoding="utf-8").splitlines())
