# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Checks on how the PolarFire VHDL wrappers instantiate optional blocks.

Libero leaves the file of an entity that is only used in a switched-off
generate branch out of synthesis, and Synplify then stops on a direct entity
instantiation (``entity work.x``) of it.  Such blocks need a component
declaration, and the declaration must match the entity.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import ModuleType

import pytest


VHDL = Path(__file__).resolve().parents[1] / "rtl" / "vhdl"
WRAPPERS = sorted(VHDL.glob("*_polarfire.vhd"))


# A string or character literal, or a comment. Literals come first, so that a
# comment mark inside one is left alone.
LITERAL_OR_COMMENT = re.compile(r"""("[^"\n]*"|'.')|--[^\n]*|/\*.*?\*/""", re.DOTALL)
TOKEN = re.compile(r"""[^\W"]+|"[^"\n]*"|:=|=>|<=|>=|/=|\*\*|\S""")


def _code(path: Path) -> str:
    return _normalized(path.read_text(encoding="utf-8"))


def _normalized(text: str) -> str:
    """The tokens of VHDL source in lower case, without comments, one space apart."""
    text = LITERAL_OR_COMMENT.sub(lambda m: m[1] or " ", text)
    return " ".join(TOKEN.findall(text)).lower()


def _components(code: str) -> dict[str, str]:
    """The declared components. "u : component x" is an instance, not a declaration."""
    found = re.findall(r"(?<!end )(?<!: )\bcomponent (\w+) (?:is )?(.*?) ?\bend component\b", code)
    names = [name for name, _ in found]
    assert len(names) == len(set(names)), f"component declared twice: {names}"
    return dict(found)


def _entity(name: str) -> str:
    body = re.search(rf"\bentity {name} is (.*?) ?\bend\b", _code(VHDL / "core" / f"{name}.vhd"))
    assert body, f"no entity {name}"
    return body[1]


def _is_instantiated(code: str, name: str) -> bool:
    return re.search(rf"\w : (component )?{name} (generic|port) map\b", code) is not None


def _direct_instances(code: str) -> tuple[set[str], set[str]]:
    """Entities instantiated directly: (always present, only inside a generate)."""
    # "u : configuration work.x" does not name the entity, so the search would miss it.
    assert not re.search(r": configuration \w", code)
    always: set[str] = set()
    optional: set[str] = set()
    depth = 0
    # Only the head of a generate opens a level, not its elsif, else or when branches.
    events = r"\bend generate\b|: (?:if|for|case)\b[^;]*?\bgenerate\b|: entity (?:\w+ \. )?(\w+)"
    for event in re.finditer(events, code):
        if event[1]:
            (optional if depth else always).add(event[1])
        else:
            depth += -1 if event[0].startswith("end") else 1
    assert depth == 0
    return always, optional - always


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.stem)
def test_component_declarations_match_entities(wrapper: Path) -> None:
    for name, body in _components(_code(wrapper)).items():
        assert body == _entity(name), f"{wrapper.name}: component {name} is out of date"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.stem)
def test_declared_components_are_instantiated(wrapper: Path) -> None:
    code = _code(wrapper)
    for name in _components(code):
        assert _is_instantiated(code, name), (
            f"{wrapper.name}: component {name} is declared but not used"
        )


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.stem)
def test_optional_blocks_are_components(wrapper: Path) -> None:
    _, optional = _direct_instances(_code(wrapper))
    # Every setting builds the ELA: one branch or the other instantiates it.
    optional -= {"fcapz_ela"}
    assert not optional, f"{wrapper.name}: instantiate {sorted(optional)} as components"


@pytest.mark.parametrize("block", ["jtag_pipe_iface", "jtag_burst_read"])
def test_readout_blocks_get_the_auxiliary_width(block: str) -> None:
    """AUX_W also covers the RLE run counts, which the elaboration check cannot build."""
    code = _code(VHDL / "fcapz_ela_polarfire.vhd")
    generics = re.findall(rf": (?:component )?{block} generic map \( ([^;]*?) \) port map", code)
    assert len(generics) == 1
    assert "timestamp_w => aux_w" in generics[0].split(" , ")


def test_wrappers_with_optional_blocks_are_covered() -> None:
    declared = {p.stem: set(_components(_code(p))) for p in WRAPPERS}
    interfaces = {"jtag_pipe_iface", "jtag_reg_iface", "jtag_burst_read"}
    assert declared["fcapz_ela_tiny_polarfire"] == interfaces
    assert declared["fcapz_ela_polarfire"] == interfaces | {"fcapz_regbus_mux", "fcapz_eio"}


def test_spellings_are_recognized() -> None:
    code = _normalized(
        """
        Component blk -- no "is"
            port (a:in bit_vector(W-1 downto 0):="0--1");
        end component;
        g:if x generate
            u : ENTITY work .
                direct port map (a);
            v : entity/* block
                comment */work.hidden port map (a);
            w:blk port map (a);
        elsif y generate
            x : component blk port map (a);
        end generate;
        """
    )
    spaced = _normalized('port ( a : in bit_vector ( w - 1 downto 0 ) := "0--1" ) ;')
    assert _components(code) == {"blk": spaced}
    assert _direct_instances(code) == (set(), {"direct", "hidden"})
    assert _is_instantiated(code, "blk")
    assert _is_instantiated(_normalized("u:blk port map (a);"), "blk")
    assert _is_instantiated(_normalized("u : component blk port map (a);"), "blk")


def test_commented_out_declaration_is_ignored() -> None:
    stale = "component blk is generic (N : natural := 1); end component;"
    good = "component blk is generic (N : natural := 0); end component;"
    expected = {"blk": _normalized("generic (N : natural := 1);")}
    assert _components(_normalized(f"{stale} /* {good} */")) == expected
    assert _components(_normalized(f"{stale}\n-- {good}")) == expected


def test_duplicate_declaration_is_rejected() -> None:
    declaration = "component blk is port (a : in bit); end component;"
    with pytest.raises(AssertionError, match="declared twice"):
        _components(_normalized(declaration * 2))


@pytest.fixture
def elab(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(VHDL.parents[1] / "sim"))
    return importlib.import_module("run_vhdl_elab")


@pytest.mark.parametrize("lost", ["fcapz_eio", "ujtag", "fcapz_ela"])
def test_elaboration_check_needs_every_active_entity(
    elab: ModuleType, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """An entity that the netlist does not show must fail, not drop out of the second run."""
    top = "fcapz_ela_polarfire"
    generics = {"SINGLE_CHAIN_BURST": 1, "BURST_EN": 0, "EIO_EN": 1, "TIMESTAMP_W": 0}
    active = elab.ALWAYS[top] | elab.optional_blocks(generics)
    shown = set(active)
    monkeypatch.setattr(
        elab,
        "synthesize",
        lambda *_: "\n".join(
            f"  module  {name}\n"
            for name in [top, *(f"{name}_8_5ba93c9d" for name in sorted(shown))]
        ),
    )
    source = VHDL / f"{top}.vhd"
    assert elab.check(top, source, generics, list(elab.ENTITIES)) == active
    shown.remove(lost)
    with pytest.raises(elab.ElabError, match=rf"missing \['{lost}'\]"):
        elab.check(top, source, generics, list(elab.ENTITIES))


def test_elaboration_self_test_finds_the_timestamp_width(elab: ModuleType) -> None:
    last = """
        u : blk -- generic map (TIMESTAMP_W => OLD,
            generic map (A => 1, TIMESTAMP_W => AUX_W)
            port map (a);
    """
    faulty = elab.without_timestamp_width(elab.strip_comments(last), "blk")
    assert "A => 1, TIMESTAMP_W => 0)" in faulty


def test_elaboration_self_test_recognizes_spellings(elab: ModuleType) -> None:
    text = "COMPONENT blk IS\nEND COMPONENT;\nu:COMPONENT Blk\n  port map (a);"
    assert "u:entity work.blk\n  port map" in elab.direct_instance(text, "blk")
    with pytest.raises(SystemExit, match="found 0"):
        elab.direct_instance("component blk is end component;", "blk")
