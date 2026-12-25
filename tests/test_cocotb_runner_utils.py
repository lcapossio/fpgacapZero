# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The cocotb runners fail unless every requested test case ran and passed."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sim"))

from _runner_utils import check_results  # noqa: E402


def _results(tmp_path: Path, **cases: str) -> Path:
    body = "".join(
        f'<testcase name="{name}">{f"<{outcome} />" if outcome else ""}</testcase>'
        for name, outcome in cases.items()
    )
    path = tmp_path / "results.xml"
    path.write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>", encoding="utf-8")
    return path


def test_accepts_the_requested_cases_and_ignores_the_filtered_ones(tmp_path: Path) -> None:
    results = _results(tmp_path, a="", b="", other="skipped")
    check_results(results, ("a", "b"))
    check_results(results, "a")


@pytest.mark.parametrize("requested", [("a", "nosuch"), ("a", "other"), "nosuch", ()])
def test_refuses_a_case_that_did_not_run(tmp_path: Path, requested) -> None:
    with pytest.raises(SystemExit, match="did not run"):
        check_results(_results(tmp_path, a="", other="skipped"), requested)


@pytest.mark.parametrize("outcome", ["failure", "error"])
def test_refuses_a_failed_case(tmp_path: Path, outcome: str) -> None:
    with pytest.raises(SystemExit, match="cocotb reported"):
        check_results(_results(tmp_path, a="", b=outcome), ("a", "b"))
