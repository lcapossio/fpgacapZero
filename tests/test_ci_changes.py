# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2027 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""tools/ci_changes.py: which CI jobs a pull request's files select."""

from __future__ import annotations

import importlib.util
import re
import sys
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
    ("path", "expected"),
    [
        ("docs/specs/register_map.md", {"docs_build"}),
        ("CHANGELOG.md", {"docs_build"}),
        ("mkdocs.yml", {"docs_build"}),
        ("web/frontend/src/App.tsx", {"frontend_build"}),
        ("examples/arty_a7/build.tcl", {"test_host"}),
        ("examples/arty_a7/hw_test.py", {"test_host", "lint_python"}),
        ("tests/test_transport.py", {"test_host", "lint_python"}),
        ("tests/test_docs_sync.py", {"lint_python", "docs_build"}),
        ("tb/cocotb/core_test.py", {"test_host", "lint_python", "lint_rtl", "sim", "sim_host"}),
        (
            "rtl/fcapz_ela.v",
            {
                "version_sync",
                "test_host",
                "docs_build",
                "lint_rtl",
                "hdl_parity",
                "sim",
                "sim_host",
            },
        ),
        (
            "host/fcapz/transport.py",
            {"lint_python", "install_smoke", "test_host", "docs_build", "sim_host"},
        ),
        (
            "host/fcapz/web/static/index.html",
            {"install_smoke", "test_host", "docs_build", "frontend_build", "sim_host"},
        ),
    ],
)
def test_paths_select_jobs(path, expected):
    assert _run(path) == expected


# Inputs a job reads that an allow-list once missed: each must select the job.
@pytest.mark.parametrize(
    ("path", "job"),
    [
        ("host/fcapz/transport.py", "sim_host"),  # tb/cocotb/ela_tiny_uart_host_test.py
        ("tb/cocotb/ela_tiny_uart_host_test.py", "sim_host"),
        ("rtl/fcapz_ela_tiny_uart.v", "sim_host"),
        ("VERSION", "sim"),  # tb/cocotb/core_test.py reads it
        ("README.md", "sim"),  # pip install -e . reads the readme
        ("README.md", "sim_host"),
        ("README.md", "install_smoke"),
        ("core.json", "version_sync"),  # sync_version.py --check renders it
        ("examples/brs_100_gw1nr9/sources.txt", "lint_rtl"),  # run_yosys_synth.py
        ("examples/arty_a7/fcapz_axi_guard.v", "lint_rtl"),  # run_sim.py
        ("tools/inspect.py", "docs_build"),  # would shadow inspect in gen_docs.py
        ("host/fcapz/transport.pyi", "lint_python"),
        ("examples/demo.ipynb", "lint_python"),
        ("host/ruff.toml", "lint_python"),
        ("host/fcapz/cli.py", "docs_build"),  # CLI tables
        ("README.md", "docs_build"),  # test_docs_sync.py checks its CLI examples
        ("VERSION", "docs_build"),  # test_docs_sync.py, mkdocs site name
        ("web/frontend/package-lock.json", "frontend_build"),
        # pip install -e puts host/ on sys.path: a new package there shadows
        # an installed one (cocotbext) in every job that installs the project.
        ("host/cocotbext/__init__.py", "sim"),
        ("host/cocotbext/__init__.py", "lint_rtl"),
        ("host/cocotbext/__init__.py", "hdl_parity"),
        ("host/cocotbext/__init__.py", "version_sync"),
        ("host/cocotbext/__init__.py", "frontend_build"),
    ],
)
def test_job_inputs_select_the_job(path, job):
    assert job in _run(path)


@pytest.mark.parametrize("job", sorted(ALL))
def test_unknown_files_run_every_job(job):
    assert job in _run("some_new_dir/file.xyz")


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        "tools/ci_changes.py",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "conftest.py",
        "tests/conftest.py",
        "examples/conftest.py",
        "tests/pytest.ini",
        ".gitattributes",
        ".gitignore",
    ],
)
def test_run_everything(path):
    assert _run("docs/index.md", path) == ALL


@pytest.mark.parametrize("status", ["D", "T"])
def test_deletion_or_type_change_runs_the_docs_build(status):
    # mkdocs --strict fails on a link to a file that no longer exists, and a
    # file replaced by a dangling symlink shows as a type change.
    assert _run("CONTRIBUTING.md", status=status) == {"docs_build"}


def test_unknown_status_runs_everything():
    assert _run("docs/index.md", status="U") == ALL


def test_rename_counts_old_path_as_deleted():
    changes = ci_changes.parse_name_status("R100\tLICENSE\tLICENSE.txt\n")
    assert ("D", "LICENSE") in changes
    assert ("A", "LICENSE.txt") in changes


def test_nul_separated_output():
    text = "M\0docs/a b.md\0D\0rtl/x\ty.v\0A\0host/\u00e9.py\0"
    assert ci_changes.parse_name_status(text) == [
        ("M", "docs/a b.md"),
        ("D", "rtl/x\ty.v"),
        ("A", "host/\u00e9.py"),
    ]


def test_no_changes_runs_nothing():
    assert _run() == set()


def test_workflow_gates_match_the_script():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    # Skip only on an explicit 'false', so missing outputs run the job.
    gated = set(
        re.findall(
            r"if: \$\{\{ !cancelled\(\) && needs\.changes\.outputs\.(\w+) != 'false' \}\}",
            text,
        )
    )
    declared = set(re.findall(r"^      (\w+): \$\{\{ steps\.select\.outputs\.\1 \}\}$", text, re.M))
    assert gated == ALL
    assert declared == ALL
    assert "== 'true'" not in text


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


def test_host_targets_are_split_from_the_sim_shards(monkeypatch):
    # sim skips host/ changes because its shards pass --no-host and the
    # sim-host job runs the rest; each target that imports host/fcapz must be
    # marked, or --no-host would keep it in a job that ignores host/.
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--no-host ela" in text
    assert "--core tiny --suite host" in text
    monkeypatch.syspath_prepend(str(ROOT / "sim"))
    spec = importlib.util.spec_from_file_location(
        "run_cocotb_ela", ROOT / "sim" / "run_cocotb_ela.py"
    )
    ela = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "run_cocotb_ela", ela)
    spec.loader.exec_module(ela)
    targets = ela.TARGETS + ela.TINY_TARGETS
    assert any(t.drives_host for t in targets)
    for target in targets:
        module = target.test_module or "ela_core_test"
        source = (ROOT / "tb" / "cocotb" / f"{module}.py").read_text(encoding="utf-8")
        imports_host = re.search(r"^\s*(from|import) fcapz\b", source, re.M) is not None
        assert target.drives_host == imports_host, target.name


def _load_ela(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sim"))
    spec = importlib.util.spec_from_file_location(
        "run_cocotb_ela", ROOT / "sim" / "run_cocotb_ela.py"
    )
    ela = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "run_cocotb_ela", ela)
    spec.loader.exec_module(ela)
    return ela


def test_docs_tests_run_in_docs_build_only():
    # test-host ignores the docs tests, so docs-only PRs can skip it; each
    # one must then run in docs-build.
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ignored = set(re.findall(r"--ignore=(tests/\S+\.py)", text))
    assert ignored == set(ci_changes.DOCS_TESTS)
    docs_step = re.search(r"^\s*run: pytest (tests/test_docs\S+.*)$", text, re.M)
    assert docs_step is not None
    assert set(docs_step.group(1).split()) >= set(ci_changes.DOCS_TESTS)
    assert "test_host" not in _run("docs/10_cli_reference.md")


@pytest.mark.parametrize(
    "argv",
    [
        ["--core", "tiny", "--suite", "host", "--no-host"],
        ["--core", "full", "--suite", "host"],
        ["--core", "tiny", "--hdl", "vhdl", "--suite", "host"],
    ],
)
def test_host_suite_rejects_empty_or_unsupported_selections(monkeypatch, argv):
    ela = _load_ela(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["run_cocotb_ela.py", *argv])
    with pytest.raises(SystemExit):
        ela.selected_targets(ela.parse_args())


def test_host_suite_and_no_host_split_the_tiny_targets(monkeypatch):
    ela = _load_ela(monkeypatch)
    picked = {}
    for flag in ("--suite=host", "--no-host"):
        monkeypatch.setattr(sys, "argv", ["run_cocotb_ela.py", "--core", "tiny", flag])
        picked[flag] = {t.name for t in ela.selected_targets(ela.parse_args())}
    assert picked["--suite=host"]
    assert not picked["--suite=host"] & picked["--no-host"]
    assert picked["--suite=host"] | picked["--no-host"] == {t.name for t in ela.TINY_TARGETS}
