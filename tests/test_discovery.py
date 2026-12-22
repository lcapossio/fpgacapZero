# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Core discovery: chain sweep, manager slots, and bridge safety."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from fcapz import _version_tuple
from fcapz.analyzer import CORE_MANAGER_CORE_ID, ELA_CORE_ID, Analyzer, CoreManager
from fcapz.axi_monitor import AXI_MON_MAGIC
from fcapz.discovery import discover_cores
from fcapz.eio import EIO_CORE_ID, EioController, discover_eio
from fcapz.rpc import RpcServer
from fcapz.transport import SlotSelection, Transport

_MAJOR, _MINOR, _ = _version_tuple()


def _version(core_id: int) -> int:
    return ((_MAJOR & 0xFF) << 24) | ((_MINOR & 0xFF) << 16) | core_id


def _ela_regs() -> dict[int, int]:
    return {
        0x0000: _version(ELA_CORE_ID),
        0x000C: 8,            # SAMPLE_W
        0x0010: 1024,         # DEPTH
        0x00A4: 1,            # NUM_CHAN
        0x003C: 0x0001_0164,  # FEATURES
        0x00C4: 0,            # TIMESTAMP_W
        0x00B8: 1,            # NUM_SEGMENTS
        0x00E0: 0x3_01FF,     # COMPARE_CAPS
    }


def _axi_mon_regs() -> dict[int, int]:
    return {**_ela_regs(), 0x000C: 160, 0x00E8: 0x414D0101, 0x00EC: 0x00502020}


def _eio_regs(in_w: int = 8, out_w: int = 4) -> dict[int, int]:
    return {0x0000: _version(EIO_CORE_ID), 0x0004: in_w, 0x0008: out_w}


class _Plain:
    """A standalone register core (ELA, EIO, or ELA + EIO behind a mux)."""

    def __init__(self, regs: dict[int, int]):
        self.regs = regs

    def read(self, addr: int) -> int:
        return self.regs.get(addr, 0)

    def write(self, addr: int, value: int) -> None:
        self.regs[addr] = value


class _Hub:
    """A core manager over per-slot register banks."""

    def __init__(self, slots: list[dict[int, int]], *, active: int = 0,
                 descriptors: bool = True, core_ids: list[int] | None = None):
        self.slots = slots
        self.core_ids = core_ids or [slot[0x0000] & 0xFFFF for slot in slots]
        self.mgr = {
            0xF000: _version(CORE_MANAGER_CORE_ID),
            0xF004: len(slots),
            0xF008: active,
            0xF00C: 0,
            0xF010: 0x3 if descriptors else 0x1,
            0xF014: 0,
        }

    def read(self, addr: int) -> int:
        if addr == 0xF018:
            return self.core_ids[self.mgr[0xF014]]
        if addr == 0xF01C:
            return 0
        if addr in self.mgr:
            return self.mgr[addr]
        return self.slots[self.mgr[0xF008]].get(addr, 0)

    def write(self, addr: int, value: int) -> None:
        if addr in (0xF008, 0xF014):
            if int(value) < len(self.slots):
                self.mgr[addr] = int(value)
            return
        self.slots[self.mgr[0xF008]][addr] = value


class _Bridge:
    """An EJTAG bridge as the register protocol sees it: TDO reads 0."""

    def read(self, addr: int) -> int:
        return 0

    def write(self, addr: int, value: int) -> None:
        pass


class MultiChainTransport(Transport):
    """One device per chain; a missing chain fails its first access, as a
    missing ``sld_virtual_jtag`` instance does."""

    def __init__(self, devices: dict[int, object]):
        self.devices = devices
        self._active_chain = 1
        self.log: list[tuple[int, str, int]] = []

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def select_chain(self, chain: int) -> None:
        self._active_chain = int(chain)

    def discovery_chains(self) -> tuple[int, ...]:
        return (1, 2, 3, 4, 5)

    def _device(self):
        dev = self.devices.get(self._active_chain)
        if dev is None:
            raise RuntimeError("virtual JTAG instance cannot be found")
        return dev

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        return 0

    def read_reg(self, addr: int) -> int:
        dev = self._device()
        self.log.append((self._active_chain, "r", addr))
        return int(dev.read(addr))

    def write_reg(self, addr: int, value: int) -> None:
        dev = self._device()
        self.log.append((self._active_chain, "w", addr))
        dev.write(addr, value)

    def read_block(self, addr: int, words: int) -> list[int]:
        return [self.read_reg(addr + 4 * i) for i in range(words)]

    def accesses(self, chain: int) -> list[tuple[str, int]]:
        return [(op, addr) for c, op, addr in self.log if c == chain]


class _FakeBridge:
    """Stands in for a bridge controller: answers on its own chains only."""

    chains: dict[int, dict] = {}
    probed: list[int] = []

    def __init__(self, transport, chain: int):
        self.chain = chain

    def attach(self) -> dict:
        type(self).probed.append(self.chain)
        info = type(self).chains.get(self.chain)
        if info is None:
            raise RuntimeError("not this bridge")
        return info


class _FakeUart(_FakeBridge):
    chains = {3: {"core_id": 0x4A55, "version_major": _MAJOR, "version_minor": _MINOR}}
    probed: list[int] = []


class _FakeAxi(_FakeBridge):
    chains = {4: {"core_id": 0x4A58, "version_major": _MAJOR, "version_minor": _MINOR,
                  "addr_w": 32, "data_w": 32, "fifo_depth": 16}}
    probed: list[int] = []


def _board(*, hub_descriptors: bool = True) -> MultiChainTransport:
    """USER1 hub (EIO left active, then an ELA), USER2 ELA + mux EIO,
    USER3 UART, USER4 AXI bridge, no instance 5."""
    mux = _ela_regs()
    mux.update({0x8000 | a: v for a, v in _eio_regs(2, 6).items()})
    return MultiChainTransport({
        1: _Hub([_eio_regs(), _ela_regs()], active=0, descriptors=hub_descriptors),
        2: _Plain(mux),
        3: _Bridge(),
        4: _Bridge(),
    })


def _bridges_patched():
    _FakeUart.probed = []
    _FakeAxi.probed = []
    return (
        patch("fcapz.discovery.EjtagUartController", _FakeUart),
        patch("fcapz.discovery.EjtagAxiController", _FakeAxi),
    )


def _only_safe_reads(test: unittest.TestCase, t: MultiChainTransport, chain: int) -> None:
    """A chain nobody identified sees reads below 0x2000 only: in the bridges'
    command field those are NOPs."""
    for op, addr in t.accesses(chain):
        test.assertEqual(op, "r", f"chain {chain}: write to 0x{addr:04X}")
        test.assertLess(addr, 0x2000, f"chain {chain}: read of 0x{addr:04X}")


class DiscoverCoresTests(unittest.TestCase):
    def _discover(self, t: MultiChainTransport, **kw):
        uart, axi = _bridges_patched()
        with uart, axi:
            return discover_cores(t, **kw)

    def test_finds_every_core_on_every_chain(self):
        t = _board()
        found = self._discover(t)
        got = [(e["type"], e["chain"], e["instance"], e["base_addr"]) for e in found]
        self.assertEqual(got, [
            ("manager", 1, None, 0),
            ("eio", 1, 0, 0),
            ("ela", 1, 1, 0),
            ("ela", 2, None, 0),
            ("eio", 2, None, 0x8000),
            ("ejtag_uart", 3, None, 0),
            ("ejtag_axi", 4, None, 0),
        ])
        self.assertEqual(found[0]["info"]["num_slots"], 2)
        self.assertEqual(found[1]["info"], {"in_w": 8, "out_w": 4})
        self.assertEqual(found[2]["info"]["sample_width"], 8)
        self.assertEqual(found[4]["info"], {"in_w": 2, "out_w": 6})
        self.assertEqual(found[6]["info"]["fifo_depth"], 16)

    def test_bridge_chains_see_only_reads_below_0x2000(self):
        t = _board()
        self._discover(t)
        for chain in (3, 4):
            self.assertTrue(t.accesses(chain))
            _only_safe_reads(self, t, chain)

    def test_register_chains_never_get_bridge_probes(self):
        t = _board()
        self._discover(t)
        self.assertEqual(_FakeUart.probed, [3, 4])
        self.assertEqual(_FakeAxi.probed, [4])

    def test_active_slot_is_put_back(self):
        t = _board()
        self._discover(t)
        self.assertEqual(t.devices[1].mgr[0xF008], 0)

    def test_hub_without_descriptors_is_walked_and_put_back(self):
        t = _board(hub_descriptors=False)
        found = self._discover(t, chains=(1,))
        self.assertEqual([(e["type"], e["instance"]) for e in found],
                         [("manager", None), ("eio", 0), ("ela", 1)])
        self.assertEqual(t.devices[1].mgr[0xF008], 0)

    def test_bridges_can_be_skipped(self):
        t = _board()
        found = self._discover(t, bridges=False)
        self.assertNotIn("ejtag_uart", [e["type"] for e in found])
        self.assertEqual(_FakeUart.probed, [])
        self.assertEqual(_FakeAxi.probed, [])

    def test_missing_instance_is_skipped(self):
        t = _board()
        found = self._discover(t, chains=(5, 2))
        self.assertEqual([e["chain"] for e in found], [2, 2])

    def test_chain_1_is_selected_on_return(self):
        t = _board()
        self._discover(t)
        self.assertEqual(t._active_chain, 1)


class ProbeOptionalManagerTests(unittest.TestCase):
    def test_eio_left_active_selects_the_first_ela_slot(self):
        t = _board()
        analyzer = Analyzer(t, chain=1)
        info = analyzer.probe_optional()
        self.assertIsNotNone(info)
        self.assertEqual(info["core_id"], ELA_CORE_ID)
        self.assertEqual(analyzer.instance, 1)
        self.assertEqual(t.devices[1].mgr[0xF008], 1)

    def test_probe_stays_strict(self):
        t = _board()
        with self.assertRaisesRegex(RuntimeError, "identity check failed"):
            Analyzer(t, chain=1).probe()
        self.assertEqual(t.devices[1].mgr[0xF008], 0)

    def test_an_explicit_slot_is_not_moved(self):
        t = _board()
        analyzer = Analyzer(t, chain=1, instance=0)
        self.assertIsNone(analyzer.probe_optional())
        self.assertEqual(analyzer.instance, 0)
        self.assertEqual(t.devices[1].mgr[0xF008], 0)

    def test_bridge_chain_is_only_read_below_0x2000(self):
        t = _board()
        self.assertIsNone(Analyzer(t, chain=4).probe_optional())
        _only_safe_reads(self, t, 4)

    def test_manager_without_an_ela_returns_none(self):
        t = MultiChainTransport({1: _Hub([_eio_regs(), _eio_regs()])})
        analyzer = Analyzer(t, chain=1)
        self.assertIsNone(analyzer.probe_optional())
        self.assertIsNone(analyzer.instance)


class SlotCoreIdsTests(unittest.TestCase):
    def test_descriptors(self):
        t = _board()
        self.assertEqual(CoreManager(t).slot_core_ids(), [EIO_CORE_ID, ELA_CORE_ID])
        self.assertFalse([a for _c, op, a in t.log if op == "w" and a == 0xF008])

    def test_without_descriptors_restores_the_active_slot(self):
        t = _board(hub_descriptors=False)
        t.devices[1].mgr[0xF008] = 1
        self.assertEqual(CoreManager(t).slot_core_ids(), [EIO_CORE_ID, ELA_CORE_ID])
        self.assertEqual(t.devices[1].mgr[0xF008], 1)


class DiscoverEioSafetyTests(unittest.TestCase):
    def test_high_base_is_read_only_on_register_chains(self):
        t = MultiChainTransport({1: _Plain(_ela_regs()), 4: _Bridge()})
        self.assertIsNone(discover_eio(t, chains=(4, 1)))
        _only_safe_reads(self, t, 4)
        self.assertIn(("r", 0x8000), t.accesses(1))

    def test_finds_the_mux_eio(self):
        t = _board()
        eio = discover_eio(t, chains=(2,))
        self.assertIsNotNone(eio)
        self.assertEqual((eio.bscan_chain, eio._base_addr), (2, 0x8000))  # noqa: SLF001


class _LockedTransport(MultiChainTransport):
    """Records every access and chain switch made without the lock."""

    def __init__(self, devices):
        self.unlocked: list[str] = []
        super().__init__(devices)

    def _check(self, what: str) -> None:
        if not self.transaction_lock()._is_owned():
            self.unlocked.append(what)

    def select_chain(self, chain: int) -> None:
        self._check(f"select_chain({chain})")
        super().select_chain(chain)

    def read_reg(self, addr: int) -> int:
        self._check(f"read 0x{addr:04X}")
        return super().read_reg(addr)

    def write_reg(self, addr: int, value: int) -> None:
        self._check(f"write 0x{addr:04X}")
        super().write_reg(addr, value)


class DiscoverEioRestoresTests(unittest.TestCase):
    """discover_eio() leaves the board as it found it (BUG-349)."""

    def _hub(self, active: int, **kw) -> _Hub:
        return _Hub([_ela_regs(), _eio_regs(), _ela_regs()], active=active, **kw)

    def test_manager_slot_is_put_back(self):
        for active in (0, 1, 2):
            for descriptors in (True, False):
                for kw in ({"chains": (1,)}, {"chains": (), "instances": (0, 1)}):
                    with self.subTest(active=active, descriptors=descriptors, **kw):
                        hub = self._hub(active, descriptors=descriptors)
                        t = MultiChainTransport({1: hub})
                        eio = discover_eio(t, **kw)
                        self.assertEqual(eio.instance, 1)
                        self.assertEqual(hub.mgr[0xF008], active)
                        # The controller still reaches its own slot.
                        hub.slots[1][0x0010] = 0xA5
                        self.assertEqual(eio.read_inputs(), 0xA5)

    def test_slots_of_every_chain_are_put_back(self):
        first = _Hub([_ela_regs(), _ela_regs()], active=1)
        second = self._hub(2)
        t = MultiChainTransport({1: first, 2: second})
        eio = discover_eio(t, chains=(1, 2), instances=(0,))
        self.assertEqual((eio.bscan_chain, eio.instance), (2, 1))
        self.assertEqual((first.mgr[0xF008], second.mgr[0xF008]), (1, 2))
        self.assertEqual(t._active_chain, 1)

    def test_an_untouched_slot_is_not_written(self):
        hub = _Hub([_ela_regs(), _ela_regs()], active=1)
        t = MultiChainTransport({1: hub})
        self.assertIsNone(discover_eio(t, chains=(1,)))
        self.assertNotIn(("w", 0xF008), t.accesses(1))

    def test_the_whole_search_holds_the_lock(self):
        t = _LockedTransport({1: self._hub(2), 2: _Plain(_ela_regs()), 4: _Bridge()})
        self.assertIsNotNone(discover_eio(t, chains=(5, 4, 2, 1)))
        self.assertEqual(t.unlocked, [])
        self.assertEqual(t._active_chain, 1)

    def test_a_refused_restore_keeps_the_eio_and_the_other_chains(self):
        class _Refusing(_Hub):
            def write(self, addr, value):
                if (addr, int(value)) != (0xF008, 2):
                    super().write(addr, value)

        slots = [_ela_regs(), _ela_regs(), _ela_regs()]
        refusing = _Refusing(slots, active=2, descriptors=False)
        second = self._hub(2)
        t = MultiChainTransport({1: refusing, 2: second})
        with self.assertLogs("fcapz.eio", "WARNING"):
            eio = discover_eio(t, chains=(1, 2), instances=(0,))
        self.assertEqual((eio.bscan_chain, eio.instance), (2, 1))
        self.assertNotEqual(refusing.mgr[0xF008], 2)
        self.assertEqual(second.mgr[0xF008], 2)
        self.assertEqual(t._active_chain, 1)

    def test_a_chain_without_a_manager_is_not_written(self):
        t = _board()
        self.assertIsNotNone(discover_eio(t, chains=(2,)))
        self.assertEqual([a for op, a in t.accesses(2) if op == "w"], [])

    def test_an_enclosing_slot_is_given_back(self):
        hub = self._hub(0)
        t = MultiChainTransport({1: hub})
        with t.slot_scope(SlotSelection(1, 0xF008, 2), chain=1):
            self.assertIsNotNone(discover_eio(t, chains=(1,)))
            self.assertEqual(hub.mgr[0xF008], 2)


class _FaultyTransport(MultiChainTransport):
    """Spoils the *nth* read of *addr* on *chain*: returns 0, or raises *error*."""

    def __init__(self, devices, *, addr: int, nth: int, chain: int = 1, error=None):
        self._fault = (chain, addr, nth, error)
        self._reads = 0
        super().__init__(devices)

    def read_reg(self, addr: int) -> int:
        value = super().read_reg(addr)
        chain, bad_addr, nth, error = self._fault
        if (self._active_chain, addr) == (chain, bad_addr):
            self._reads += 1
            if self._reads == nth:
                if error is not None:
                    raise error
                return 0
        return value


def _mux_board() -> _Plain:
    regs = _ela_regs()
    regs.update({0x8000 | a: v for a, v in _eio_regs(2, 6).items()})
    return _Plain(regs)


class DiscoverEioFaultTests(unittest.TestCase):
    """A bad access, refused select or interrupt leaves no slot moved or unbound."""

    def test_an_error_on_the_first_read_does_not_drop_the_chain(self):
        t = _FaultyTransport({1: _mux_board()}, addr=0, nth=1, error=TimeoutError("x"))
        eio = discover_eio(t, chains=(1,))
        self.assertEqual((eio.bscan_chain, eio._base_addr), (1, 0x8000))  # noqa: SLF001

        hub = _Hub([_ela_regs(), _eio_regs()])
        t = _FaultyTransport({1: hub}, addr=0, nth=1, error=TimeoutError("x"))
        self.assertEqual(discover_eio(t, chains=(), instances=(0, 1)).instance, 1)
        self.assertEqual(hub.mgr[0xF008], 0)

    def test_a_misread_first_version_does_not_drop_the_chain(self):
        for board in (_Plain(_eio_regs()), _mux_board()):
            t = _FaultyTransport({1: board}, addr=0, nth=1)
            self.assertIsNotNone(discover_eio(t, chains=(1,)))

    def test_a_managed_eio_always_carries_its_slot(self):
        for addr in (0x0000, 0xF000):
            for nth in range(1, 9):
                for kw in ({"chains": (1,)}, {"chains": (), "instances": (1,)}):
                    with self.subTest(addr=hex(addr), nth=nth, **kw):
                        hub = _Hub([_eio_regs(), _eio_regs()])
                        t = _FaultyTransport({1: hub}, addr=addr, nth=nth)
                        eio = discover_eio(t, **kw)
                        self.assertEqual(hub.mgr[0xF008], 0)
                        if eio is None:
                            continue
                        self.assertIsNotNone(eio.instance)
                        hub.mgr[0xF008] = 1 - eio.instance  # another controller
                        eio.write_outputs(0x5)
                        self.assertEqual(hub.slots[eio.instance].get(0x0100), 0x5)
                        self.assertNotIn(0x0100, hub.slots[1 - eio.instance])

    def test_a_misread_manager_does_not_stick(self):
        # Every read of the manager ID in turn is bad once; what follows is clean.
        for nth in range(1, 9):
            with self.subTest(nth=nth):
                hub = _Hub([_eio_regs(), _eio_regs()], active=1)
                t = _FaultyTransport({1: hub}, addr=0xF000, nth=nth)
                while t._reads < nth:
                    discover_eio(t, chains=(1,))
                eio = discover_eio(t, chains=(1,))
                self.assertEqual(eio.instance, 0)
                explicit = EioController(t, chain=1, instance=0)
                explicit.attach()
                hub.mgr[0xF008] = 1
                explicit.write_outputs(0x5)
                self.assertEqual(hub.slots[0].get(0x0100), 0x5)
                self.assertNotIn(0x0100, hub.slots[1])

    def test_a_manager_found_late_still_binds_the_slot(self):
        class _Twice(_FaultyTransport):
            def read_reg(self, addr):
                value = super().read_reg(addr)
                return 0 if addr == 0xF000 and self._reads in (1, 3) else value

        hub = _Hub([_eio_regs(), _eio_regs()])
        t = _Twice({1: hub}, addr=0xF000, nth=1)
        eio = discover_eio(t, chains=(1,), instances=(2,))
        self.assertTrue(eio is None or eio.instance == 0)
        self.assertEqual(discover_eio(t, chains=(1,)).instance, 0)

    def test_one_bad_read_of_the_active_slot_does_not_skip_the_restore(self):
        # Every read in turn, those that save the slot included.  A bad read
        # gives 0: from slot 0 it looks restored, from another it looks moved.
        for active in (0, 1, 2):
            for error in (None, TimeoutError("x")):
                fired = 0
                for nth in range(1, 20):
                    with self.subTest(active=active, nth=nth, error=error):
                        hub = _Hub([_ela_regs(), _eio_regs(), _ela_regs()], active=active)
                        t = _FaultyTransport({1: hub}, addr=0xF008, nth=nth, error=error)
                        discover_eio(t, chains=(1,))
                        self.assertEqual(hub.mgr[0xF008], active)
                        if t._reads < nth:
                            break  # past the last read of a search
                        fired += 1
                self.assertGreaterEqual(fired, 4)

    def test_a_slot_that_never_reads_steady_is_not_moved(self):
        class _Noisy(MultiChainTransport):
            count = 100

            def read_reg(self, addr):
                value = super().read_reg(addr)
                self.count += addr == 0xF008
                return self.count if addr == 0xF008 else value

        hub = _Hub([_ela_regs(), _eio_regs()])
        t = _Noisy({1: hub})
        self.assertIsNone(discover_eio(t, chains=(1,)))
        self.assertNotIn(("w", 0xF008), t.accesses(1))

        # A standalone core has no such register: whatever it answers is fine.
        t = _Noisy({1: _mux_board()})
        self.assertEqual(discover_eio(t, chains=(1,))._base_addr, 0x8000)  # noqa: SLF001

    def test_a_manager_found_late_gets_its_slot_back(self):
        class _Late(_FaultyTransport):
            def read_reg(self, addr):
                value = super().read_reg(addr)
                return 0 if addr == 0xF000 and self._reads in (1, 2) else value

        for slots in ([_ela_regs(), _ela_regs()], [_eio_regs(), _ela_regs()]):
            for descriptors in (True, False):
                with self.subTest(slots=slots, descriptors=descriptors):
                    hub = _Hub(slots, active=1, descriptors=descriptors)
                    t = _Late({1: hub}, addr=0xF000, nth=1)
                    discover_eio(t, instances=(0,))
                    self.assertIn(("w", 0xF008), t.accesses(1))
                    self.assertEqual(hub.mgr[0xF008], 1)

    def test_another_sessions_select_is_not_undone(self):
        hub = _Hub([_ela_regs(), _ela_regs()])

        class _Shared(MultiChainTransport):
            def read_reg(self, addr):
                if self._active_chain == 2:
                    hub.mgr[0xF008] = 1
                return super().read_reg(addr)

        t = _Shared({1: hub, 2: _Plain(_ela_regs())})
        t.select_manager_instance_cached(1, 0xF008, 0)
        self.assertTrue(t.manager_chain_known(1))
        self.assertIsNone(discover_eio(t, chains=(1, 2)))
        self.assertEqual(hub.mgr[0xF008], 1)

        # Nor when the search selected slots there, before it moved on.
        for descriptors, kw in ((False, {}), (True, {"instances": (0, 1)})):
            for regs, found in ((_ela_regs(), False), (_eio_regs(), True)):
                with self.subTest(descriptors=descriptors, found=found):
                    hub = _Hub([_ela_regs(), _ela_regs()], descriptors=descriptors)
                    t = _Shared({1: hub, 2: _Plain(regs)})
                    eio = discover_eio(t, chains=(1, 2), **kw)
                    self.assertEqual(eio is not None, found)
                    self.assertIn(("w", 0xF008), t.accesses(1))
                    self.assertEqual(hub.mgr[0xF008], 1)

    def test_a_chain_searched_twice_keeps_the_select_made_in_between(self):
        # instances search chain 1 first, then chains=(2, 1) comes back to it.
        hub = _Hub([_ela_regs(), _ela_regs()], descriptors=False)

        class _Shared(MultiChainTransport):
            def read_reg(self, addr):
                if self._active_chain == 2:
                    hub.mgr[0xF008] = 1
                return super().read_reg(addr)

        t = _Shared({1: hub, 2: _Plain(_ela_regs())})
        self.assertIsNone(discover_eio(t, chains=(2, 1), instances=(0,)))
        self.assertEqual(hub.mgr[0xF008], 1)

    def test_one_false_identity_sends_a_bridge_nothing_else(self):
        class _False(MultiChainTransport):
            reads = 0

            def read_reg(self, addr):
                value = super().read_reg(addr)
                self.reads += 1
                return ELA_CORE_ID if self.reads == self.nth else value

        for nth in range(1, 5):
            with self.subTest(nth=nth):
                t = _False({4: _Bridge()})
                t.nth = nth
                self.assertIsNone(discover_eio(t, chains=(4,)))
                self.assertEqual(set(t.accesses(4)), {("r", 0x0000)})

    def test_a_refused_enclosing_slot_raises(self):
        class _Refusing(_Hub):
            refuse = False

            def write(self, addr, value):
                if not (self.refuse and (addr, int(value)) == (0xF008, 2)):
                    super().write(addr, value)

        hub = _Refusing([_ela_regs(), _eio_regs(), _ela_regs()])
        t = MultiChainTransport({1: hub})
        with t.slot_scope(SlotSelection(1, 0xF008, 2), chain=1):
            hub.refuse = True
            with self.assertLogs("fcapz.eio", "WARNING"):
                with self.assertRaisesRegex(RuntimeError, "did not select slot 2"):
                    discover_eio(t, chains=(1,))

    def test_an_enclosing_chain_that_does_not_come_back_raises(self):
        class _Stuck(MultiChainTransport):
            stuck = False

            def select_chain(self, chain):
                if self.stuck and chain == 2:
                    raise ConnectionError("chain 2 lost")
                super().select_chain(chain)

        t = _Stuck({1: _Plain(_eio_regs()), 2: _Plain(_ela_regs())})
        with self.assertRaisesRegex(ConnectionError, "chain 2 lost"):
            with t.slot_scope(None, chain=2):
                real = EioController.attach

                def attach(eio):
                    real(eio)
                    t.stuck = True

                with patch.object(EioController, "attach", attach):
                    discover_eio(t, chains=(1,))

    def test_an_interrupt_wins_over_a_failed_chain_1_select(self):
        class _Lost(_FaultyTransport):
            def select_chain(self, chain):
                if chain == 1 and self._reads:
                    raise ConnectionError("lost")
                super().select_chain(chain)

        t = _Lost({2: _Plain(_eio_regs())}, chain=2, addr=0x0004, nth=1,
                  error=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            discover_eio(t, chains=(2,))

    def test_an_interrupt_still_puts_the_other_managers_back(self):
        for stop_on in (1, 2):
            with self.subTest(stop_on=stop_on):
                first = _Hub([_ela_regs(), _ela_regs()], active=0)
                second = _Hub([_ela_regs(), _eio_regs()], active=0)
                hubs = {1: first, 2: second}

                class _Interrupted(MultiChainTransport):
                    hit = False

                    def write_reg(self, addr, value):
                        restoring = second.mgr[0xF008] == 1 or first.mgr[0xF008] == 1
                        if (
                            not self.hit
                            and restoring
                            and (self._active_chain, addr, value) == (stop_on, 0xF008, 0)
                        ):
                            self.hit = True
                            raise KeyboardInterrupt
                        super().write_reg(addr, value)

                t = _Interrupted(hubs)
                with self.assertRaises(KeyboardInterrupt):
                    discover_eio(t, chains=(1, 2), instances=(1,))
                self.assertEqual(hubs[3 - stop_on].mgr[0xF008], 0)
                self.assertEqual(t._active_chain, 1)

    def test_an_interrupted_search_puts_the_slot_back(self):
        hub = _Hub([_ela_regs(), _eio_regs()])
        t = _FaultyTransport({1: hub}, addr=0x0004, nth=1, error=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            discover_eio(t, chains=(1,))
        self.assertEqual(hub.mgr[0xF008], 0)

    def test_unprobeable_chains_are_not_touched(self):
        t = MultiChainTransport({1: _Plain(_ela_regs()), 2: _Plain(_eio_regs())})
        t.unprobeable_chains = (2,)
        self.assertIsNone(discover_eio(t, chains=(1, 2)))
        self.assertEqual(t.accesses(2), [])

    def test_bases_may_be_an_iterator(self):
        t = MultiChainTransport({1: _Plain(_ela_regs()), 2: _Plain(_eio_regs())})
        eio = discover_eio(t, chains=iter((1, 2)), bases=iter((0, 0x8000)))
        self.assertEqual(eio.bscan_chain, 2)

    def test_an_unidentified_chain_is_read_only_at_0(self):
        t = MultiChainTransport({4: _Bridge()})
        self.assertIsNone(discover_eio(t, chains=(4,)))
        self.assertEqual(set(t.accesses(4)), {("r", 0x0000)})


_CAPS_FULL = 0x007A_01FF        # fcapz_ela with the DATA window: bits 20-22
_CAPS_WINDOWLESS = 0x006A_01FF  # USER1_DATA_EN=0: bit 21 without bit 20
_CAPS_TINY = 0x004A_01C3        # fcapz_ela_tiny: bit 22 without bits 20, 21
_CAPS_OLD = 0x0003_01FF         # older than DATA_OFFSET and CAPTURE_GEN


class _DeepEla(_Plain):
    """An ELA whose buffer holds an EIO identity at window address 0x8000.

    The DATA window decodes ``(addr - 0x0100) / 4`` from ``0x0100`` up, as
    the RTL does, so ``0x8001`` reads the same word as ``0x8000``.  With
    *eio*, a register mux routes ``0x8000`` up to that EIO instead, as a
    wrapper built with ``EIO_EN=1`` does; an EIO decodes whole addresses.
    """

    def __init__(self, caps: int, *, depth: int = 8192, sample_w: int = 32,
                 eio: dict[int, int] | None = None):
        super().__init__({**_ela_regs(), 0x000C: sample_w, 0x0010: depth, 0x00E0: caps})
        self.words = depth * ((sample_w + 31) // 32)
        self.eio = eio
        self.has_window = bool(caps & 1 << 20) or not caps & 1 << 21 or caps == _CAPS_TINY
        first = (0x8000 - 0x0100) // 4
        self.samples = {first + a // 4: v for a, v in _eio_regs(8, 8).items()}

    def read(self, addr: int) -> int:
        if addr >= 0x8000 and self.eio is not None:
            return self.eio.get(addr & 0x7FFF, 0)
        if addr >= 0x0100:
            word = (addr - 0x0100) // 4
            if not self.has_window or word >= self.words:
                return 0
            return self.samples.get(word, 0)
        return super().read(addr)


class _LaggingEla(_DeepEla):
    """A v0.3.0 ELA with a sample clock much slower than JTAG: a window read
    returns the word of the window read before it."""

    def __init__(self, samples: dict[int, int], last: int):
        super().__init__(0, depth=16384)
        self.samples = {(a - 0x0100) // 4: v for a, v in samples.items()}
        self.last = last

    def read(self, addr: int) -> int:
        word = super().read(addr)
        if addr < 0x0100:
            return word
        word, self.last = self.last, word
        return word


class PhantomManagerTests(unittest.TestCase):
    """Samples in a deep ELA's DATA window that read as a manager's ID."""

    def _check_untouched(self, t: MultiChainTransport) -> None:
        self.assertFalse(t.manager_chain_known(1))
        self.assertEqual([a for op, a in t.accesses(1) if op == "w"], [])
        t.select_manager_instance_cached(1, 0xF008, 0)  # a standalone core: no-op
        self.assertEqual([a for op, a in t.accesses(1) if op == "w"], [])

    def test_a_lagging_window_is_not_a_manager(self):
        for addr in (0xF000, 0xF008):
            for last in (0, CORE_MANAGER_CORE_ID):
                for kw in ({"chains": (), "instances": (0,)}, {"chains": (1,)}):
                    with self.subTest(addr=hex(addr), last=last, **kw):
                        t = MultiChainTransport(
                            {1: _LaggingEla({addr: CORE_MANAGER_CORE_ID}, last)})
                        self.assertIsNone(discover_eio(t, **kw))
                        self._check_untouched(t)

    def test_one_bad_alias_read_is_not_a_manager(self):
        for nth in (1, 2, 3):
            with self.subTest(nth=nth):
                dev = _DeepEla(_CAPS_FULL, depth=16384)
                dev.samples = {(0xF000 - 0x0100) // 4: CORE_MANAGER_CORE_ID}
                t = _FaultyTransport({1: dev}, addr=0xF001, nth=nth)
                t.select_manager_instance_cached(1, 0xF008, 1)
                self._check_untouched(t)


class PhantomEioTests(unittest.TestCase):
    """Samples in a deep ELA's DATA window that read as an EIO at 0x8000."""

    def _found(self, dev: _DeepEla) -> tuple[bool, bool]:
        """Whether (discover_eio, discover_cores) report an EIO; neither may
        write to the chain."""
        t = MultiChainTransport({2: dev, 1: _Plain(_ela_regs())})
        eio = discover_eio(t, chains=(2,))
        self.assertEqual(t._active_chain, 1)
        cores = discover_cores(t, chains=(2,), bridges=False)
        self.assertEqual(t._active_chain, 1)
        self.assertEqual(cores[0]["type"], "ela")
        self.assertEqual([a for op, a in t.accesses(2) if op == "w"], [])
        return eio is not None, "eio" in [c["type"] for c in cores]

    def test_samples_are_not_an_eio(self):
        for name, dev in {
            "full": _DeepEla(_CAPS_FULL, depth=16384),
            "full, two words per sample": _DeepEla(_CAPS_FULL, depth=4096, sample_w=64),
            "tiny, 32-bit samples": _DeepEla(_CAPS_TINY),
            "older core": _DeepEla(_CAPS_OLD, depth=16384),
        }.items():
            with self.subTest(name):
                self.assertEqual(self._found(dev), (False, False))

    def test_a_late_window_word_is_not_an_eio(self):
        identity = _eio_regs(8, 8)[0x0000]
        for name, samples in {
            "in the word read before": {0xF000: identity},
            "at 0x8000": {0x8000: identity},
        }.items():
            with self.subTest(name):
                self.assertEqual(self._found(_LaggingEla(samples, identity)), (False, False))
                t = MultiChainTransport({1: _LaggingEla(samples, identity)})
                with self.assertRaises(RuntimeError):
                    EioController(t, chain=1, base_addr=0x8000).attach()

    def test_explicit_base_addr_refuses_samples(self):
        t = MultiChainTransport({1: _DeepEla(_CAPS_FULL, depth=16384)})
        with self.assertRaisesRegex(RuntimeError, "no EIO at base_addr 0x8000"):
            EioController(t, chain=1, base_addr=0x8000).attach()
        self.assertEqual(t._active_chain, 1)

    def test_a_real_eio_is_still_found(self):
        eio = _eio_regs(2, 6)
        for name, dev in {
            "full, deep": _DeepEla(_CAPS_FULL, depth=16384, eio=eio),
            "full, shallow": _DeepEla(_CAPS_FULL, depth=1024, eio=eio),
            "no DATA window": _DeepEla(_CAPS_WINDOWLESS, depth=16384, eio=eio),
            "older core, deep": _DeepEla(_CAPS_OLD, depth=16384, eio=eio),
            # A custom integration: no shipped tiny wrapper has an EIO.
            "tiny, 8-bit, deep": _DeepEla(_CAPS_TINY, sample_w=8, eio=eio),
        }.items():
            with self.subTest(name):
                self.assertEqual(self._found(dev), (True, True))


class RpcDiscoverTests(unittest.TestCase):
    def _server(self, t: MultiChainTransport) -> RpcServer:
        srv = RpcServer()
        srv._analyzer = Analyzer(t, chain=1)  # noqa: SLF001
        return srv

    def test_discover_lists_every_chain_and_restores_the_session_chain(self):
        t = _board()
        srv = self._server(t)
        uart, axi = _bridges_patched()
        with uart, axi:
            r = srv.handle({"cmd": "discover"})
        self.assertTrue(r["ok"])
        self.assertEqual([c["type"] for c in r["cores"]],
                         ["manager", "eio", "ela", "ela", "eio", "ejtag_uart", "ejtag_axi"])
        self.assertEqual(t._active_chain, 1)

    def test_discover_honours_chains(self):
        t = _board()
        srv = self._server(t)
        uart, axi = _bridges_patched()
        with uart, axi:
            r = srv.handle({"cmd": "discover", "chains": [2]})
        self.assertEqual([c["chain"] for c in r["cores"]], [2, 2])

    def test_list_cores_reports_the_manager_slots(self):
        t = _board()
        srv = self._server(t)
        srv._analyzer.probe_optional()  # noqa: SLF001 - selects ELA slot 1
        r = srv.handle({"cmd": "list_cores"})
        got = [(c["type"], c["chain"], c.get("instance")) for c in r["cores"]]
        # The connected ELA, then the manager and its other slot; the EIO
        # sweep is skipped since the manager's EIO slot is listed.
        self.assertEqual(got, [
            ("ela", 1, 1), ("manager", 1, None), ("eio", 1, 0), ("ela", 2, None),
        ])
        self.assertEqual(t.devices[1].mgr[0xF008], 1)

    def test_list_cores_gives_a_core_on_another_chain_its_slot(self):
        # Connected to USER2: the manager on USER1 is listed by the ELA slot a
        # rebind to chain 1 binds, and every entry carries ``instance``.
        t = _board()
        srv = RpcServer()
        srv._analyzer = Analyzer(t, chain=2)  # noqa: SLF001
        r = srv.handle({"cmd": "list_cores"})
        self.assertTrue(r["ok"], r)
        for core in r["cores"]:
            self.assertIn("instance", core)
        others = [(c["type"], c["instance"]) for c in r["cores"] if c["chain"] == 1]
        self.assertIn(("ela", 1), others)
        r = srv.handle({"cmd": "rebind", "chain": 1})
        self.assertEqual((r["chain"], r["instance"]), (1, 1))

    def test_list_cores_on_a_bridge_chain_reads_only_below_0x2000(self):
        # A session connected to the bridge chain: list_cores must not read
        # the manager block there.
        t = _board()
        srv = RpcServer()
        srv._analyzer = Analyzer(t, chain=4)  # noqa: SLF001
        srv.handle({"cmd": "list_cores"})
        _only_safe_reads(self, t, 4)


class ManagedAxiMonitorTests(unittest.TestCase):
    def test_discovery_and_capture_binding(self):
        hub = _Hub(
            [_ela_regs(), _eio_regs(), _axi_mon_regs()], active=1,
            core_ids=[ELA_CORE_ID, EIO_CORE_ID, AXI_MON_MAGIC],
        )
        t = MultiChainTransport({1: hub})
        cores = discover_cores(t, chains=(1,), bridges=False)
        self.assertEqual([(c["type"], c["instance"]) for c in cores],
                         [("manager", None), ("ela", 0), ("eio", 1), ("axi_mon", 2)])
        self.assertEqual(cores[-1]["info"]["sample_width"], 160)
        self.assertEqual(hub.mgr[0xF008], 1)

        analyzer = Analyzer(t)
        analyzer.bind_manager_slot()
        self.assertEqual(analyzer.instance, 0)
        probes = CoreManager(t).probe_all()
        self.assertEqual([(p["instance"], p["sample_width"]) for p in probes],
                         [(0, 8), (2, 160)])

    def test_monitor_only_capture_core_with_eio_active(self):
        hub = _Hub([_eio_regs(), _axi_mon_regs()], core_ids=[EIO_CORE_ID, AXI_MON_MAGIC])
        t = MultiChainTransport({1: hub})
        analyzer = Analyzer(t)
        self.assertEqual(analyzer.probe_optional()["sample_width"], 160)
        self.assertEqual(analyzer.instance, 1)
        hub.mgr[0xF008] = 0
        analyzer = Analyzer(t)
        analyzer.bind_manager_slot()
        self.assertEqual(analyzer.instance, 1)

    def test_rpc_same_chain_probe_and_switch(self):
        hub = _Hub(
            [_ela_regs(), _eio_regs(), _axi_mon_regs()],
            core_ids=[ELA_CORE_ID, EIO_CORE_ID, AXI_MON_MAGIC],
        )
        t = MultiChainTransport({1: hub, 2: _Bridge()})
        srv = RpcServer()
        srv._analyzer = Analyzer(t, instance=0)
        hub.mgr[0xF008] = 1  # another controller selected the EIO
        r = srv.handle({"cmd": "axi_mon_probe"})
        self.assertEqual((r["chain"], r["instance"], r["sample_width"]), (1, 2, 160))
        self.assertEqual(hub.mgr[0xF008], 1)

        r = srv.handle({"cmd": "rebind", "chain": 1, "instance": 2})
        self.assertEqual((r["instance"], r["probe"]["sample_width"]), (2, 160))
        r = srv.handle({"cmd": "list_cores"})
        self.assertEqual(
            [(c["type"], c["instance"]) for c in r["cores"] if c["type"] in ("ela", "axi_mon")],
            [("axi_mon", 2), ("ela", 0)],
        )
        self.assertEqual(hub.mgr[0xF008], 2)
        _only_safe_reads(self, t, 2)

    def test_discovery_reaches_monitor_while_active_ela_is_held_in_reset(self):
        hub = _Hub([_ela_regs(), _axi_mon_regs()], core_ids=[ELA_CORE_ID, AXI_MON_MAGIC])
        transport = MultiChainTransport({1: hub, 2: _Bridge()})
        analyzer = Analyzer(transport, chain=1)
        analyzer.bind_manager_slot()
        hub.slots[0][0x0000] = 0
        server = RpcServer()
        server._analyzer = analyzer

        monitor = server.handle({"cmd": "axi_mon_probe"})
        self.assertEqual((monitor["present"], monitor["chain"], monitor["instance"]),
                         (True, 1, 1))
        for command in ("list_cores", "discover"):
            response = server.handle({"cmd": command, "bridges": False})
            self.assertIn(("axi_mon", 1, 1),
                          [(c["type"], c["chain"], c["instance"]) for c in response["cores"]])
            self.assertEqual(hub.mgr[0xF008], 0)
        _only_safe_reads(self, transport, 2)

    def test_rpc_finds_monitor_in_a_manager_on_another_chain(self):
        hub = _Hub(
            [_ela_regs(), _eio_regs(), _axi_mon_regs()], active=1,
            core_ids=[ELA_CORE_ID, EIO_CORE_ID, AXI_MON_MAGIC],
        )
        t = MultiChainTransport({1: _Plain(_ela_regs()), 2: hub})
        srv = RpcServer()
        srv._analyzer = Analyzer(t)
        r = srv.handle({"cmd": "axi_mon_probe"})
        self.assertEqual((r["chain"], r["instance"]), (2, 2))
        r = srv.handle({"cmd": "list_cores"})
        self.assertIn(("axi_mon", 2, 2),
                      [(c["type"], c["chain"], c["instance"]) for c in r["cores"]])
        self.assertEqual((t._active_chain, hub.mgr[0xF008]), (1, 1))


class CliDiscoverTests(unittest.TestCase):
    def test_prints_the_core_list(self):
        from fcapz import cli

        t = _board()
        uart, axi = _bridges_patched()
        out = io.StringIO()
        argv = ["fcapz", "--backend", "hw_server", "discover", "--chains", "1", "2"]
        with uart, axi, patch.object(sys, "argv", argv), \
                patch("fcapz.cli._make_transport", return_value=t), redirect_stdout(out):
            self.assertEqual(cli.main(), 0)
        cores = json.loads(out.getvalue())
        self.assertEqual([(c["type"], c["chain"]) for c in cores],
                         [("manager", 1), ("eio", 1), ("ela", 1), ("ela", 2), ("eio", 2)])


if __name__ == "__main__":
    unittest.main()
