# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The AXI wrappers pass their build parameters to the cores inside them.

A dropped connection still elaborates: the core then keeps its default, and a
design that asked for more gets less without an error.
"""

import re
from pathlib import Path

import pytest

RTL = Path(__file__).resolve().parents[1] / "rtl"

# Core parameters that fcapz_ela_axi keeps at their default (listed in
# docs/specs/axi_slave_attach.md) or sets itself.
# EXT_ARM_EN: the deep capture hook, for fcapz_ela_deep only.
ELA_NOT_EXPOSED = {"RLE_W", "WIDE_TRIG", "READBACK_RAM", "BUILD_ID", "EXT_ARM_EN"}
ELA_FIXED = {"SEAM_RD_PIPE": "1", "SPLIT_DATA_PORT": "1"}


def _read(path: str) -> str:
    text = (RTL / path).read_text(encoding="utf-8")
    return re.sub(r"(//|--)[^\n]*", "", text)


def _declared(path: str, unit: str) -> set[str]:
    text = _read(path)
    if path.endswith(".v"):
        header = re.search(rf"\bmodule {unit} #\((.*?)\n\)", text, re.S)
        pattern = r"\bparameter\s+(?:\[[^\]]*\]\s*)?(\w+)"
    else:
        header = re.search(rf"\bentity {unit} is\s+generic \((.*?)\n\s*\);", text, re.S)
        pattern = r"(\w+)\s*:(?!=)"
    assert header is not None, f"no parameters of {unit} in {path}"
    names = set(re.findall(pattern, header[1]))
    assert names
    return names


def _connected(path: str, unit: str) -> dict[str, str]:
    text = _read(path)
    if path.endswith(".v"):
        block = re.search(rf"\b{unit} #\((.*?)\n?\s*\)\s*u_\w+ \(", text, re.S)
        pattern = r"\.(\w+)\((\w+)\)"
    else:
        block = re.search(rf"entity work\.{unit}\s+generic map \((.*?)\)\s*port map", text, re.S)
        pattern = r"(\w+) => (\w+)"
    assert block is not None, f"no instance of {unit} in {path}"
    return dict(re.findall(pattern, block[1]))


@pytest.mark.parametrize(("wrapper", "core"), [
    ("fcapz_ela_axi.v", "fcapz_ela.v"),
    ("vhdl/fcapz_ela_axi.vhd", "vhdl/core/fcapz_ela.vhd"),
])
def test_ela_axi_passes_every_parameter_to_the_core(wrapper: str, core: str) -> None:
    core_names = _declared(core, "fcapz_ela")
    connected = _connected(wrapper, "fcapz_ela")
    passed = {name: name for name in core_names - ELA_NOT_EXPOSED - set(ELA_FIXED)}
    assert connected == passed | ELA_FIXED
    exposed = _declared(wrapper, "fcapz_ela_axi")
    assert exposed == set(passed) | {"AXI_ADDR_W", "LOCK_EN", "AXI_ID_W"}
    assert _connected(wrapper, "fcapz_seam_lock") == {"LOCK_EN": "LOCK_EN"}


@pytest.mark.parametrize(("wrapper", "core"), [
    ("fcapz_eio_axil.v", "fcapz_eio.v"),
    ("vhdl/fcapz_eio_axil.vhd", "vhdl/core/fcapz_eio.vhd"),
])
def test_eio_axil_passes_every_parameter_to_the_core(wrapper: str, core: str) -> None:
    core_names = _declared(core, "fcapz_eio")
    assert _connected(wrapper, "fcapz_eio") == {name: name for name in core_names}
    assert core_names <= _declared(wrapper, "fcapz_eio_axil")
