# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Check that stamped maps bind their probe assignments to the live FPGA."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from fcapz.analyzer import (
    ADDR_BUILD_ID,
    Analyzer,
    CaptureConfig,
    ProbeLayoutMismatch,
    ProbeSpec,
    TriggerConfig,
)
from fcapz.probes import load_probe_file, load_probe_text, probe_file_dict


class _Regs:
    def __init__(self, layout_id: int) -> None:
        self.layout_id = layout_id

    def read_reg(self, addr: int) -> int:
        assert addr == ADDR_BUILD_ID == 0x00F0
        return self.layout_id

    @contextmanager
    def slot_scope(self, selection, *, chain=None):
        yield


def _map(probes: list[ProbeSpec], *, stamp: bool = True) -> dict:
    return probe_file_dict(probes, sample_width=8, sample_clock_hz=100, stamp_layout=stamp)


def test_layout_id_tracks_assignments_but_not_entry_order() -> None:
    lower, upper = ProbeSpec("lower", 4, 0), ProbeSpec("upper", 4, 4)
    data = _map([lower, upper])
    assert data["layout_id"] == _map([upper, lower])["layout_id"]
    assert data["layout_id"] != _map([
        ProbeSpec("lower", 4, 4), ProbeSpec("upper", 4, 0),
    ])["layout_id"]

    data["probes"][0]["name"] = "edited"
    with pytest.raises(ValueError, match="layout_id does not match"):
        load_probe_text(json.dumps(data))


def test_generator_stamps_header_and_probe_file(tmp_path: Path) -> None:
    source = tmp_path / "input.prob"
    stamped = tmp_path / "output.prob"
    header = tmp_path / "fcapz_build_id.vh"
    source.write_text(json.dumps(_map([ProbeSpec("bus", 8, 0)], stamp=False)), encoding="utf-8")
    tool = Path(__file__).resolve().parents[1] / "tools" / "gen_fcapz_build_id.py"
    result = subprocess.run(
        [sys.executable, str(tool), "--probe-file", str(source),
         "--header", str(header), "--output-probes", str(stamped)],
        capture_output=True, text=True, check=True,
    )
    expected = int(result.stdout)
    assert 0 < expected <= 0xFFFFFFFF
    assert load_probe_file(stamped).layout_id == expected
    assert load_probe_file(source).layout_id is None
    assert f"32'h{expected:08X}" in header.read_text(encoding="utf-8")


@pytest.mark.parametrize("actual", [0, 0xA1B2C3D5])
def test_configure_rejects_mismatched_or_unstamped_hardware(actual: int) -> None:
    analyzer = Analyzer(_Regs(actual))
    config = CaptureConfig(
        pretrigger=0, posttrigger=2,
        trigger=TriggerConfig(mode="value_match", value=0, mask=0),
        probe_layout_id=0xA1B2C3D4,
    )
    with pytest.raises(ProbeLayoutMismatch, match="probe map expects layout"):
        analyzer.configure(config)


def test_check_probe_layout_match_and_override() -> None:
    analyzer = Analyzer(_Regs(0xA1B2C3D4))
    assert analyzer.check_probe_layout(0xA1B2C3D4) == 0xA1B2C3D4
    assert analyzer.check_probe_layout(0x12345678, allow_mismatch=True) == 0xA1B2C3D4
    with pytest.raises(ValueError, match="nonzero unsigned"):
        analyzer.check_probe_layout(0)
