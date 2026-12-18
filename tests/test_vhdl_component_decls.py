# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Checks on how the PolarFire VHDL wrappers instantiate optional blocks.

Libero leaves the file of an entity that is only used in a switched-off
generate branch out of synthesis, and Synplify then stops on a direct entity
instantiation (``entity work.x``) of it.  Such blocks need a component
declaration, and the declaration must match the entity.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


VHDL = Path(__file__).resolve().parents[1] / "rtl" / "vhdl"
WRAPPERS = sorted(VHDL.glob("*_polarfire.vhd"))


def _code(path: Path) -> str:
    """Source without comments, lower case, with single spaces."""
    text = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
    return " ".join(text.lower().split())


def _components(code: str) -> dict[str, str]:
    found = re.findall(r"\bcomponent (\w+) is (.*?) ?end component\b", code)
    return {name: re.sub(r" ?([:;()]) ?", r"\1", body) for name, body in found}


def _entity(name: str) -> str:
    code = _code(VHDL / "core" / f"{name}.vhd")
    body = re.search(rf"\bentity {name} is (.*?) ?end entity\b", code)
    assert body, f"no entity {name}"
    return re.sub(r" ?([:;()]) ?", r"\1", body[1])


def _direct_instances(code: str) -> tuple[set[str], set[str]]:
    """Entities instantiated directly: (always present, only inside a generate)."""
    always: set[str] = set()
    optional: set[str] = set()
    depth = 0
    for token in re.finditer(r"\bend generate\b|\bgenerate\b|\bentity work\.(\w+)", code):
        if token[1]:
            (optional if depth else always).add(token[1])
        else:
            depth += -1 if token[0].startswith("end") else 1
    assert depth == 0
    return always, optional - always


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.stem)
def test_component_declarations_match_entities(wrapper: Path) -> None:
    for name, body in _components(_code(wrapper)).items():
        assert body == _entity(name), f"{wrapper.name}: component {name} is out of date"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.stem)
def test_optional_blocks_are_components(wrapper: Path) -> None:
    _, optional = _direct_instances(_code(wrapper))
    # Every setting builds the ELA: one branch or the other instantiates it.
    optional -= {"fcapz_ela"}
    assert not optional, f"{wrapper.name}: instantiate {sorted(optional)} as components"


def test_wrappers_with_optional_blocks_are_covered() -> None:
    declared = {p.stem: set(_components(_code(p))) for p in WRAPPERS}
    interfaces = {"jtag_pipe_iface", "jtag_reg_iface", "jtag_burst_read"}
    assert declared["fcapz_ela_tiny_polarfire"] == interfaces
    assert declared["fcapz_ela_polarfire"] == interfaces | {"fcapz_regbus_mux", "fcapz_eio"}
