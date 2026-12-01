# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""ADDR_BUILD_ID matches the sidecar from tools/gen_fcapz_build_id.py."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from fcapz.analyzer import (
    ADDR_BUILD_ID,
    Analyzer,
    BuildIdMismatch,
    load_build_id,
)


class _Regs:
    def __init__(self, build_id: int) -> None:
        self.regs = {ADDR_BUILD_ID: build_id}

    def read_reg(self, addr: int) -> int:
        return self.regs[addr]

    @contextmanager
    def slot_scope(self, selection, *, chain=None):
        yield


def test_load_build_id(tmp_path: Path) -> None:
    sidecar = tmp_path / "fcapz_build_id.txt"
    sidecar.write_text("0xA1B2C3D4\n", encoding="utf-8")
    assert load_build_id(sidecar) == 0xA1B2C3D4


def test_check_build_id_match(tmp_path: Path) -> None:
    sidecar = tmp_path / "fcapz_build_id.txt"
    sidecar.write_text("0xA1B2C3D4\n", encoding="utf-8")
    analyzer = Analyzer(_Regs(0xA1B2C3D4))
    assert analyzer.check_build_id(sidecar) == 0xA1B2C3D4


def test_check_build_id_mismatch(tmp_path: Path) -> None:
    sidecar = tmp_path / "fcapz_build_id.txt"
    sidecar.write_text("0xA1B2C3D4\n", encoding="utf-8")
    analyzer = Analyzer(_Regs(0x00000000))
    with pytest.raises(BuildIdMismatch):
        analyzer.check_build_id(sidecar)
