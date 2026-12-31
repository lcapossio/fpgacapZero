# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from fcapz import _version_tuple
from fcapz.analyzer import (
    Analyzer,
    CaptureConfig,
    CaptureResult,
    CORE_MANAGER_CORE_ID,
    CoreManager,
    ELA_CORE_ID,
    ElaManager,
    ProbeSpec,
    SequencerStage,
    TriggerConfig,
    entry_start_clocks,
    expand_run_lengths,
    expected_ela_version_reg,
    vcd_simulation_times,
)
from fcapz.eio import EIO_CORE_ID, EioController, default_eio_chains, discover_eio
from fcapz.transport import (
    BurstIntegrityError,
    BurstUnavailableError,
    DataWindowError,
    Transport,
    check_data_window,
)


def _expected_eio_version_reg() -> int:
    """Compute EIO VERSION constant from canonical fcapz.__version__.

    Mirrors the ELA helper but for the EIO core_id ('IO' = 0x494F).
    Tests use this so the FakeVioTransport stays coupled to whatever
    the VERSION file says, just like the RTL is via fcapz_version.vh.
    """
    major, minor, _patch = _version_tuple()
    return (
        ((major & 0xFF) << 24)
        | ((minor & 0xFF) << 16)
        | (EIO_CORE_ID & 0xFFFF)
    )


class FakeTransport(Transport):
    def __init__(self):
        # Per-chain register banks; chain=None is the default (chain 1)
        self._chain_regs: dict[int, dict[int, int]] = {
            1: {
                # VERSION computed from canonical fcapz.__version__ so this
                # fake stays in sync when VERSION is bumped.
                0x0000: expected_ela_version_reg(),
                0x000C: 8,            # SAMPLE_W
                0x0010: 1024,         # DEPTH
                0x0008: 0x4,          # STATUS done
                0x00A4: 1,            # NUM_CHAN
                0x003C: 0x0001_0164,  # FEATURES: TRIG_STAGES=4, HAS_DECIM=1, HAS_EXT=1
                0x00C4: 0,            # TIMESTAMP_W
                0x00B8: 1,            # NUM_SEGMENTS
                0x00E0: 0x3_01FF,     # COMPARE_CAPS: all modes + dual compare
            },
        }
        self._active_chain: int = 1
        self._active_ela: int = 0
        self._manager_regs: dict[int, int] = {
            0xF000: ((_version_tuple()[0] & 0xFF) << 24)
            | ((_version_tuple()[1] & 0xFF) << 16)
            | CORE_MANAGER_CORE_ID,
            0xF004: 1,
            0xF008: 0,
            0xF00C: 0,
            0xF010: 1,
        }
        self.data = [1, 2, 3, 4]

    @property
    def regs(self) -> dict[int, int]:
        """Return the register bank for the active chain."""
        return self._chain_regs.setdefault(self._active_chain, {})

    @regs.setter
    def regs(self, value: dict[int, int]) -> None:
        self._chain_regs[self._active_chain] = value

    def connect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def select_chain(self, chain: int) -> None:
        self._active_chain = chain

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        return bits  # simple echo

    def read_reg(self, addr: int) -> int:
        if addr in self._manager_regs:
            return self._manager_regs[addr]
        return self.regs.get(addr, 0)

    def read_regs_pipelined_user1(self, addrs: list[int]) -> list[int]:
        """Match Xilinx batched probe path (:meth:`Analyzer.probe`)."""
        out = [self.read_reg(a) for a in addrs]
        self.read_reg(0x0000)
        return out

    def write_reg(self, addr: int, value: int) -> None:
        if addr == 0xF008:
            self._active_ela = int(value)
            self._manager_regs[addr] = int(value)
            return
        if addr in self._manager_regs:
            self._manager_regs[addr] = value
            return
        self.regs[addr] = value

    def read_block(self, addr: int, words: int):
        if addr == 0x0100:
            return self.data[:words]
        return [0] * words


class _TrackedTransaction:
    def __init__(self, transport):
        self._transport = transport

    def __enter__(self):
        self._transport._lock_depth += 1
        self._transport._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._transport._lock.release()
        self._transport._lock_depth -= 1
        return False


class LockCheckingTransport(FakeTransport):
    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._lock_depth = 0
        self.unlocked_ops: list[tuple[str, int]] = []
        self.manager_writes: list[int] = []

    def transaction_lock(self):
        return _TrackedTransaction(self)

    def _record_if_unlocked(self, op: str, addr: int) -> None:
        if self._lock_depth == 0:
            self.unlocked_ops.append((op, addr))

    def read_reg(self, addr: int) -> int:
        self._record_if_unlocked("read", addr)
        return super().read_reg(addr)

    def write_reg(self, addr: int, value: int) -> None:
        if addr == 0xF008:
            self._record_if_unlocked("write", addr)
            self.manager_writes.append(int(value))
        else:
            self._record_if_unlocked("write", addr)
        super().write_reg(addr, value)

    def read_block(self, addr: int, words: int):
        self._record_if_unlocked("read_block", addr)
        return super().read_block(addr, words)

    def read_regs_pipelined_user1(self, addrs: list[int]) -> list[int]:
        for addr in addrs:
            self._record_if_unlocked("read_pipelined", addr)
        return super().read_regs_pipelined_user1(addrs)


class ResetIdleTransport(LockCheckingTransport):
    """Models a startup-armed core for :meth:`Analyzer.force_idle`.

    STATUS (0x0008) reports busy until a soft reset (CTRL 0x0004 bit 1) settles
    it. ``resets_to_idle`` emulates the startup-arm CDC race where the first
    reset(s) come back still armed and only a later reset lands idle. Inherits
    :class:`LockCheckingTransport` so tests can also assert lock discipline.
    """

    def __init__(self, resets_to_idle: int = 1, busy_status: int = 0x1):
        super().__init__()
        self.reset_writes = 0
        self._resets_to_idle = resets_to_idle
        self._busy_status = busy_status
        self.regs[0x0008] = busy_status  # STATUS: start busy (e.g. armed/done)

    def write_reg(self, addr: int, value: int) -> None:
        super().write_reg(addr, value)
        if addr == 0x0004 and (value & 0x2):  # CTRL soft reset
            self.reset_writes += 1
            idle = self.reset_writes >= self._resets_to_idle
            self.regs[0x0008] = 0 if idle else self._busy_status


class ContinuousTransport(FakeTransport):
    """Models CTRL ARM -> STATUS done so capture_continuous() completes, and
    records the order of CTRL ops so a test can assert whether force_idle ran
    before the first arm."""

    def __init__(self):
        super().__init__()
        self.reset_writes = 0
        self.events: list[str] = []  # ordered CTRL ops: "reset" / "arm"
        self.regs[0x0008] = 0  # start idle

    def write_reg(self, addr: int, value: int) -> None:
        super().write_reg(addr, value)
        if addr == 0x0004:  # CTRL
            if value & 0x2:  # reset
                self.reset_writes += 1
                self.events.append("reset")
                self.regs[0x0008] = 0  # idle
            elif value & 0x1:  # arm
                self.events.append("arm")
                self.regs[0x0008] = 0x4  # immediately "done" so capture() returns


class ManagerDetectionTests(unittest.TestCase):
    """0xF000 holds the manager ID when there is a manager; on a standalone
    ELA it is DATA/timestamp window, which reads 0 past the capture."""

    def _transport(self, *, depth: int, sample_w: int = 8, timestamp_w: int = 0,
                   manager_block: bool = True, f000: int | None = None):
        t = FakeTransport()
        t.regs[0x000C] = sample_w
        t.regs[0x0010] = depth
        t.regs[0x00C4] = timestamp_w
        if not manager_block:
            t._manager_regs = {}
        if f000 is not None:
            t._manager_regs[0xF000] = f000
        t.reads: list[int] = []
        read_reg = t.read_reg

        def tracked(addr: int) -> int:
            t.reads.append(addr)
            return read_reg(addr)

        t.read_reg = tracked  # type: ignore[method-assign]
        return t

    def test_id_is_conclusive_when_no_window_reaches_0xf000(self):
        t = self._transport(depth=1024, timestamp_w=32)
        self.assertTrue(Analyzer(t)._behind_manager())
        self.assertNotIn(0xF004, t.reads)  # the ID alone decided

    def test_other_value_means_no_manager(self):
        t = self._transport(depth=1024, manager_block=False)
        self.assertFalse(Analyzer(t)._behind_manager())

    def test_deep_standalone_sample_matching_the_id_is_not_a_manager(self):
        # 16K x 32-bit: 0xF000 is sample 15296, which here reads as the ID.
        t = self._transport(depth=16384, sample_w=32, manager_block=False,
                            f000=CORE_MANAGER_CORE_ID)
        self.assertFalse(Analyzer(t)._behind_manager())

    def test_deep_core_behind_a_real_manager_is_detected(self):
        t = self._transport(depth=16384, sample_w=32)
        self.assertTrue(Analyzer(t)._behind_manager())
        self.assertIn(0xF00C, t.reads)  # the manager block was checked

    def test_deep_standalone_mimicking_the_block_is_not_a_manager(self):
        # Captured samples that reproduce the whole two-slot manager block:
        # only the DESC_INDEX write, which a standalone core ignores, tells.
        t = self._transport(depth=16384, sample_w=32, manager_block=False)
        t.regs.update({0xF000: CORE_MANAGER_CORE_ID, 0xF004: 2, 0xF008: 0,
                       0xF00C: 0, 0xF010: 3, 0xF014: 0})
        write_reg = t.write_reg

        def standalone_write(addr: int, value: int) -> None:
            if addr < 0x0100:
                write_reg(addr, value)

        t.write_reg = standalone_write  # type: ignore[method-assign]
        self.assertFalse(Analyzer(t)._behind_manager())

    def _one_slot_block_in_samples(self):
        """16-bit samples that read like a one-slot manager, in a core that
        ignores the low two address bits."""
        t = self._transport(depth=16384, sample_w=16, manager_block=False)
        samples = {0xF000: CORE_MANAGER_CORE_ID, 0xF004: 1, 0xF008: 0,
                   0xF00C: 0, 0xF010: 1}
        read_reg = t.read_reg
        t.read_reg = lambda addr: (  # type: ignore[method-assign]
            samples.get(addr & ~3, 0) if addr >= 0x0100 else read_reg(addr)
        )
        return t

    def test_deep_standalone_mimicking_one_slot_is_not_a_manager(self):
        """One slot leaves no DESC_INDEX to write: only 0xF001 tells."""
        self.assertFalse(Analyzer(self._one_slot_block_in_samples())._behind_manager())

    def test_the_manager_probe_refuses_samples(self):
        """The GUI and list-cores take the answer of probe() as a manager."""
        with self.assertRaisesRegex(RuntimeError, "not a manager"):
            CoreManager(self._one_slot_block_in_samples()).probe()

    def test_the_manager_probe_names_a_nonzero_0xf001(self):
        t = self._transport(depth=16384, sample_w=32)
        t._manager_regs[0xF001] = 1
        with self.assertRaisesRegex(RuntimeError, "0xF001 reads 0x00000001"):
            CoreManager(t).probe()

    def test_the_transport_does_not_select_a_slot_in_samples(self):
        t = self._one_slot_block_in_samples()
        writes: list[int] = []
        t.write_reg = lambda addr, value: writes.append(addr)  # type: ignore[method-assign]
        Transport.select_manager_instance_cached(t, 1, 0xF008, 0)
        self.assertFalse(t.manager_chain_known(1))
        self.assertEqual(writes, [])

    def test_deep_core_behind_a_multi_slot_manager_keeps_desc_index(self):
        t = self._transport(depth=16384, sample_w=32)
        t._manager_regs.update({0xF004: 3, 0xF010: 3, 0xF014: 2})
        writes: list[tuple[int, int]] = []
        write_reg = t.write_reg

        def tracked_write(addr: int, value: int) -> None:
            writes.append((addr, value))
            write_reg(addr, value)

        t.write_reg = tracked_write  # type: ignore[method-assign]
        self.assertTrue(Analyzer(t)._behind_manager())
        self.assertEqual(writes, [(0xF014, 0), (0xF014, 2)])
        self.assertEqual(t._manager_regs[0xF014], 2)

    def _multi_slot_manager(self):
        t = self._transport(depth=16384, sample_w=32)
        t._manager_regs.update({0xF004: 3, 0xF010: 3, 0xF014: 2})
        writes: list[tuple[int, int]] = []
        write_reg = t.write_reg

        def tracked_write(addr: int, value: int) -> None:
            writes.append((addr, value))
            write_reg(addr, value)

        t.write_reg = tracked_write  # type: ignore[method-assign]
        return t, writes

    def test_desc_index_is_restored_when_the_readback_fails(self):
        t, writes = self._multi_slot_manager()
        reads = {"desc": 0}
        read_reg = t.read_reg

        def failing(addr: int) -> int:
            if addr == 0xF014:
                reads["desc"] += 1
                if reads["desc"] == 2:  # the readback after the probe write
                    raise ConnectionError("JTAG read failed")
            return read_reg(addr)

        t.read_reg = failing  # type: ignore[method-assign]
        analyzer = Analyzer(t)
        with self.assertRaises(ConnectionError):
            analyzer._behind_manager()
        self.assertEqual(t._manager_regs[0xF014], 2)  # original index back
        self.assertIsNone(analyzer._manager_found)  # nothing cached
        self.assertTrue(analyzer._behind_manager())  # next call decides afresh

    def test_a_missed_latch_means_no_manager(self):
        t = self._transport(depth=16384, sample_w=32, manager_block=False)
        t.regs.update({0xF000: CORE_MANAGER_CORE_ID, 0xF004: 2, 0xF008: 0,
                       0xF00C: 0, 0xF010: 3, 0xF014: 0})
        writes: list[tuple[int, int]] = []
        write_reg = t.write_reg

        def standalone_write(addr: int, value: int) -> None:
            writes.append((addr, value))
            if addr < 0x0100:
                write_reg(addr, value)

        t.write_reg = standalone_write  # type: ignore[method-assign]
        self.assertFalse(Analyzer(t)._behind_manager())
        self.assertEqual(writes, [(0xF014, 1), (0xF014, 0)])

    def test_deep_core_behind_a_manager_without_descriptors_is_detected(self):
        # MGR_CAPS bit 1 clear: DESC_INDEX is not implemented, so it is not
        # written; the register block alone decides.
        t = self._transport(depth=16384, sample_w=32)
        t._manager_regs.update({0xF004: 2, 0xF010: 1})
        writes: list[int] = []
        t.write_reg = lambda addr, value: writes.append(addr)  # type: ignore[method-assign]
        self.assertTrue(Analyzer(t)._behind_manager())
        self.assertEqual(writes, [])

    def test_explicit_topology_is_authoritative(self):
        t = self._transport(depth=1024)
        self.assertFalse(Analyzer(t, manager=False)._behind_manager())
        t = self._transport(depth=1024, manager_block=False)
        self.assertTrue(Analyzer(t, manager=True)._behind_manager())
        self.assertNotIn(0xF000, t.reads)


class RpcManagerSlotTests(unittest.TestCase):
    """An RPC session on a manager chain is bound to slot 0, not to whichever
    slot an earlier session left selected."""

    class _EioSelectedTransport(FakeTransport):
        # Four slots; slots 2-3 are EIOs, and slot 2 is selected at start.
        def __init__(self):
            super().__init__()
            self._manager_regs[0xF004] = 4
            self._active_ela = 2
            self._manager_regs[0xF008] = 2

        def read_reg(self, addr):
            if addr == 0x0000 and self._active_chain == 1 and self._active_ela >= 2:
                return 0x494F  # EIO core id
            return super().read_reg(addr)

    def _server(self):
        from fcapz.rpc import RpcServer

        transport = self._EioSelectedTransport()
        server = RpcServer()
        server._build_transport = lambda req: transport
        return server, transport

    def test_connect_binds_slot_0_instead_of_the_selected_eio(self):
        server, transport = self._server()
        r = server.handle({"cmd": "connect", "backend": "hw_server"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["chain"], 1)
        self.assertEqual(transport._active_ela, 0)

    def test_a_moved_slot_is_reselected_before_the_next_access(self):
        server, transport = self._server()
        server.handle({"cmd": "connect", "backend": "hw_server"})
        # Another session moves the manager behind this transport's cache.
        transport._manager_regs[0xF008] = 3
        transport._active_ela = 3
        self.assertTrue(server.handle({"cmd": "probe"})["ok"])
        self.assertEqual(transport._active_ela, 0)

    class _Board:
        """One manager, reached through several transports (one per session)."""

        def __init__(self):
            self.manager_regs = dict(
                RpcManagerSlotTests._EioSelectedTransport()._manager_regs)
            self.active = 2
            self.writes: list[tuple[int, int]] = []  # (active slot, addr)

    def _session_transport(self, board):
        outer = self

        class _SessionTransport(outer._EioSelectedTransport):
            def __init__(self):
                super().__init__()
                self._manager_regs = board.manager_regs

            @property
            def _active_ela(self):
                return board.active

            @_active_ela.setter
            def _active_ela(self, value):
                board.active = int(value)

            def write_reg(self, addr, value):
                if addr not in self._manager_regs and self._active_chain == 1:
                    board.writes.append((board.active, addr))
                super().write_reg(addr, value)

        return _SessionTransport()

    def _board_server(self, board):
        from fcapz.rpc import RpcServer

        server = RpcServer()
        server._build_transport = lambda req: self._session_transport(board)
        return server

    def _assert_eio_writes_land_in(self, server, board, slot):
        # The ELA session moves the manager first, as a capture would.
        self.assertTrue(server.handle({"cmd": "probe"})["ok"])
        self.assertEqual(board.active, 0)
        board.writes.clear()
        self.assertTrue(server.handle({"cmd": "eio_write", "value": 0x5A})["ok"])
        self.assertTrue(board.writes)
        self.assertEqual({s for s, _ in board.writes}, {slot},
                         "EIO write landed outside its slot")

    def test_discovered_eio_is_bound_to_its_slot(self):
        # Discovery found the EIO through whichever slot was active, and the
        # controller it returned had no slot: once the ELA session moved the
        # manager back, EIO writes reached the ELA.
        board = self._Board()
        server = self._board_server(board)
        self.assertTrue(server.handle({"cmd": "connect", "backend": "hw_server"})["ok"])
        r = server.handle({"cmd": "eio_connect", "backend": "hw_server",
                           "chain": 1, "instance": 2})
        self.assertTrue(r["ok"], r)
        r = server.handle({"cmd": "eio_discover", "backend": "hw_server", "chains": [1]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["instance"], 2)
        self._assert_eio_writes_land_in(server, board, 2)

    def test_discovery_finds_an_eio_slot_that_is_not_active(self):
        board = self._Board()
        server = self._board_server(board)
        self.assertTrue(server.handle({"cmd": "connect", "backend": "hw_server"})["ok"])
        self.assertEqual(board.active, 0)  # the ELA slot, not an EIO
        r = server.handle({"cmd": "eio_discover", "backend": "hw_server", "chains": [1]})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["chain"], r["instance"]), (1, 2))

    def test_eio_connect_without_instance_binds_the_first_eio_slot(self):
        board = self._Board()
        server = self._board_server(board)
        self.assertTrue(server.handle({"cmd": "connect", "backend": "hw_server"})["ok"])
        r = server.handle({"cmd": "eio_connect", "backend": "hw_server", "chain": 1})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["instance"], 2)
        self._assert_eio_writes_land_in(server, board, 2)

    def test_eio_base_addr_is_refused_behind_a_manager(self):
        transport = self._EioSelectedTransport()
        eio = EioController(transport, chain=1, base_addr=0x8000)
        # Refused, either as a manager chain or because nothing answers there.
        with self.assertRaises(RuntimeError):
            eio.attach()
        self.assertIsNone(eio.instance)
        self.assertIsNone(discover_eio(transport, chains=[1], bases=[0x8000]))

    def test_a_transient_analyzer_binds_the_first_ela_slot(self):
        transport = self._EioSelectedTransport()  # an EIO slot is active
        analyzer = Analyzer(transport, chain=1)
        analyzer.bind_manager_slot()
        self.assertEqual(analyzer._instance, 0)
        self.assertIsNotNone(analyzer.probe_optional())
        self.assertEqual(transport._active_ela, 0)

    def test_connect_binds_the_first_ela_slot(self):
        transport = self._EioSelectedTransport()  # an EIO slot is active
        analyzer = Analyzer(transport, chain=1)
        analyzer.connect()
        self.assertEqual(analyzer.instance, 0)
        self.assertEqual(transport._active_ela, 0)
        # Another controller moves the hub to the EIO: the analyzer stays.
        transport.write_reg(0xF008, 2)
        transport.invalidate_manager_instance_cache()
        self.assertIsNotNone(analyzer.probe_optional())
        self.assertEqual(transport._active_ela, 0)

    def test_connect_keeps_a_given_slot(self):
        transport = self._EioSelectedTransport()
        analyzer = Analyzer(transport, chain=1, instance=1)
        analyzer.connect()
        self.assertEqual(analyzer.instance, 1)
        self.assertEqual(transport._active_ela, 1)

    def test_attach_binds_like_connect_without_reopening_the_transport(self):
        """A second Analyzer on a shared transport: one xsdb, not two."""
        transport = self._EioSelectedTransport()  # an EIO slot is active
        with mock.patch.object(transport, "connect") as connect:
            first = Analyzer(transport, chain=1)
            first.attach()
            second = Analyzer(transport, chain=1, instance=1)
            second.attach()
        connect.assert_not_called()
        self.assertEqual((first.instance, second.instance), (0, 1))
        self.assertIsNotNone(first.probe_optional())
        self.assertEqual(transport._active_ela, 0)

    def test_connect_leaves_a_chain_without_a_manager_unbound(self):
        transport = FakeTransport()
        del transport._manager_regs[0xF000]
        analyzer = Analyzer(transport, chain=1)
        analyzer.connect()
        self.assertIsNone(analyzer.instance)

    def test_pin_active_slot_binds_the_first_ela_not_the_active_slot(self):
        transport = self._EioSelectedTransport()  # an EIO slot is active
        analyzer = Analyzer(transport, chain=1)
        analyzer.pin_active_slot()
        self.assertEqual(analyzer.instance, 0)

    def test_probe_optional_binds_the_first_ela_slot_itself(self):
        transport = self._EioSelectedTransport()  # an EIO slot is active
        analyzer = Analyzer(transport, chain=1)
        self.assertIsNotNone(analyzer.probe_optional())
        self.assertEqual(analyzer._instance, 0)
        analyzer.bind_manager_slot()  # already bound: kept
        self.assertEqual(analyzer._instance, 0)

    def test_no_manager_probe_on_a_chain_without_a_register_core(self):
        # USER4's EJTAG-AXI bridge decodes a 0xF000 read frame as burst write
        # data; only the address-0 VERSION frame (a bridge NOP) may reach it.
        class _BridgeChainTransport(self._EioSelectedTransport):
            def __init__(self):
                super().__init__()
                self.chain4_reads: list[int] = []

            def read_reg(self, addr):
                if self._active_chain == 4:
                    self.chain4_reads.append(addr)
                    return 0
                return super().read_reg(addr)

        transport = _BridgeChainTransport()
        with self.assertRaises(RuntimeError):
            EioController(transport, chain=4).attach()
        analyzer = Analyzer(transport, chain=4)
        analyzer.bind_manager_slot()
        self.assertIsNone(analyzer._instance)
        self.assertTrue(transport.chain4_reads)
        self.assertEqual(set(transport.chain4_reads), {0x0000})

    def test_a_failed_slot_restore_leaves_no_cached_slot(self):
        class _RestoreFails(self._EioSelectedTransport):
            def write_reg(self, addr, value):
                if addr == 0xF008 and getattr(self, "fail_restore", False) \
                        and int(value) == 2 and self._active_ela == 3:
                    raise OSError("JTAG error during restore")
                super().write_reg(addr, value)

        transport = _RestoreFails()
        transport.select_manager_instance_cached(1, 0xF008, 2)
        transport.fail_restore = True
        with self.assertRaises(OSError):
            CoreManager(transport, chain=1).slot_core_ids()
        transport.fail_restore = False
        # The manager is left on slot 3; the next slot-2 access must re-select.
        transport.select_manager_instance_cached(1, 0xF008, 2)
        self.assertEqual(transport._active_ela, 2)

    def test_a_garbage_slot_count_is_refused(self):
        transport = self._EioSelectedTransport()
        transport._manager_regs[0xF004] = 0xFFFFFFFF
        writes: list[int] = []
        orig = transport.write_reg
        transport.write_reg = lambda a, v: (writes.append(a), orig(a, v))
        with self.assertRaisesRegex(RuntimeError, "slots"):
            CoreManager(transport, chain=1).slot_core_ids()
        self.assertNotIn(0xF008, writes)

    def test_cli_eio_probe_reports_the_bound_slot(self):
        import contextlib
        import io
        import json as _json
        from unittest.mock import patch

        from fcapz import cli

        transport = self._EioSelectedTransport()
        transport.write_reg(0xF008, 0)  # the ELA slot is active
        out = io.StringIO()
        with patch.object(cli, "_make_transport", return_value=transport), \
                patch("sys.argv", ["fcapz", "eio-probe", "--chain", "1"]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(_json.loads(out.getvalue())["instance"], 2)

    def test_cli_ela_commands_after_eio_write_reach_the_ela(self):
        # eio-write binds EIO slot 2 and leaves the manager there; the next
        # ELA command without --ela-instance must not follow it into the EIO.
        import contextlib
        import io
        import json as _json
        from unittest.mock import patch

        from fcapz import cli

        transport = self._EioSelectedTransport()
        transport.write_reg(0xF008, 0)

        def run(*argv):
            out = io.StringIO()
            with patch.object(cli, "_make_transport", return_value=transport), \
                    patch("sys.argv", ["fcapz", *argv]), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(), 0)
            return out.getvalue()

        run("eio-write", "--chain", "1", "0x5A")
        self.assertEqual(transport._active_ela, 2)
        ident = _json.loads(run("probe"))
        self.assertEqual(ident["core_id"], ELA_CORE_ID)
        self.assertEqual(transport._active_ela, 0)

    def test_axi_monitor_reads_reselect_the_analyzer_slot(self):
        from fcapz.axi_monitor import AxiMonitor

        transport = self._EioSelectedTransport()
        analyzer = Analyzer(transport, chain=1)
        analyzer.bind_manager_slot()
        transport.write_reg(0xF008, 2)  # another session selects the EIO
        transport.invalidate_manager_instance_cache()
        AxiMonitor(analyzer).identity()
        self.assertEqual(transport._active_ela, 0)

    def test_separate_sessions_never_trust_a_stale_slot(self):
        # The ELA and EIO sessions each hold their own transport, and each
        # caches the slot it last wrote.  Every command must re-select its
        # own slot: a cached one may have been moved by the other session.
        from fcapz.rpc import RpcServer

        board = self._Board()
        server = RpcServer()
        server._build_transport = lambda req: self._session_transport(board)
        self.assertTrue(server.handle({"cmd": "connect", "backend": "hw_server"})["ok"])
        r = server.handle({"cmd": "eio_connect", "backend": "hw_server",
                           "chain": 1, "instance": 2})
        self.assertTrue(r["ok"], r)

        self.assertTrue(server.handle({"cmd": "probe"})["ok"])
        self.assertEqual(board.active, 0, "probe read the EIO slot")

        board.writes.clear()
        self.assertTrue(server.handle({"cmd": "eio_write", "value": 0x5A})["ok"])
        self.assertTrue(board.writes)
        self.assertEqual({slot for slot, _ in board.writes}, {2},
                         "EIO write landed outside its slot")

        self.assertTrue(server.handle({"cmd": "probe"})["ok"])
        self.assertEqual(board.active, 0)


class RpcLifecycleTests(unittest.TestCase):
    """Transports a command is still opening, and failed session swaps."""

    class _BlockingConnect(FakeTransport):
        """connect() blocks until cancel() is called, as a hung handshake."""

        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.released = threading.Event()
            self.cancelled = False

        def connect(self):
            self.entered.set()
            if not self.released.wait(5.0):
                raise AssertionError("cancel never reached the opening transport")
            raise OSError("connection cancelled")

        def cancel(self):
            self.cancelled = True
            self.released.set()

    @staticmethod
    def _connected_server():
        from fcapz.rpc import RpcServer

        server = RpcServer()
        server._build_transport = lambda req: FakeTransport()
        assert server.handle({"cmd": "connect", "backend": "hw_server"})["ok"]
        return server

    def test_cancel_reaches_a_transport_that_is_still_connecting(self):
        for cmd in ("connect", "eio_connect", "eio_discover"):
            with self.subTest(cmd=cmd):
                transport = self._BlockingConnect()
                server = self._connected_server()
                server._build_transport = lambda req, t=transport: t
                result: list = []
                # eio_discover on the session's board uses the session's
                # transport; on another board it opens its own.
                extra = {"host": "10.0.0.2"} if cmd == "eio_discover" else {}

                def run():
                    try:
                        result.append(
                            server.handle({"cmd": cmd, "backend": "hw_server", **extra})
                        )
                    except Exception as exc:  # noqa: BLE001 - the cancelled call fails
                        result.append(exc)

                worker = threading.Thread(target=run)
                worker.start()
                self.assertTrue(transport.entered.wait(5.0))
                server.cancel_active()
                worker.join(5.0)
                self.assertFalse(worker.is_alive())
                self.assertTrue(transport.cancelled)
                self.assertNotIn(transport, server._live_transports())

    def test_a_concurrent_command_keeps_another_commands_opening_transport(self):
        # The web gateway runs openocd_status/scan_targets outside its session
        # lock; one finishing must not unregister a connect still in progress.
        from fcapz.rpc import RpcServer

        transport = self._BlockingConnect()
        server = RpcServer()
        server._build_transport = lambda req: transport
        worker = threading.Thread(
            target=lambda: self._swallow(server.handle, {"cmd": "connect", "backend": "hw_server"})
        )
        worker.start()
        self.assertTrue(transport.entered.wait(5.0))
        self._swallow(server.handle, {"cmd": "openocd_status"})
        self.assertIn(transport, server._live_transports())
        server.cancel_active()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(transport.cancelled)

    def test_cancel_reaches_discovery_probes(self):
        # scan_targets and discover_boards open their own OpenOCD transports
        # inside library helpers; cancel must reach those too.
        from unittest.mock import patch

        from fcapz import transport as tr
        from fcapz.rpc import RpcServer

        for req in ({"cmd": "scan_targets", "backend": "openocd"},
                    {"cmd": "discover_boards", "port": 6666}):
            with self.subTest(cmd=req["cmd"]):
                entered, released = threading.Event(), threading.Event()

                def blocking_connect(_self):
                    entered.set()
                    if not released.wait(5.0):
                        raise AssertionError("cancel never reached the probe")
                    raise OSError("cancelled")

                with patch.object(tr.OpenOcdTransport, "connect", blocking_connect), \
                        patch.object(tr.OpenOcdTransport, "cancel",
                                     lambda _self: released.set()):
                    server = RpcServer()
                    worker = threading.Thread(target=lambda: self._swallow(server.handle, req))
                    worker.start()
                    self.assertTrue(entered.wait(5.0))
                    server.cancel_active()
                    worker.join(5.0)
                self.assertFalse(worker.is_alive())
                self.assertTrue(released.is_set())
                self.assertEqual(server._live_transports(), [])

    def test_cancel_takes_no_lock_a_command_holds(self):
        server = self._connected_server()
        done = threading.Event()
        with server._opening_lock:  # a command registering a transport
            threading.Thread(target=lambda: (server.cancel_active(), done.set())).start()
            self.assertTrue(done.wait(2.0), "cancel_active waited for the command's lock")

    @staticmethod
    def _swallow(fn, *args):
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001 - the outcome is asserted separately
            return None

    def test_eio_discover_closes_a_transport_whose_connect_fails(self):
        class _FailingConnect(FakeTransport):
            closed = False

            def connect(self):
                raise OSError("handshake failed")

            def close(self):
                type(self).closed = True

        server = self._connected_server()
        server._build_transport = lambda req: _FailingConnect()
        with self.assertRaises(OSError):
            # Another board: the session's own transport is not reused.
            server.handle(
                {"cmd": "eio_discover", "backend": "hw_server", "host": "10.0.0.2"}
            )
        self.assertTrue(_FailingConnect.closed)

    def test_a_failed_eio_replacement_leaves_no_eio_session(self):
        server = self._connected_server()
        server._build_transport = lambda req: FakeVioTransport()
        r = server.handle({"cmd": "eio_connect", "backend": "hw_server", "chain": 3})
        self.assertTrue(r["ok"], r)
        self.assertIsNotNone(server._eio)

        class _NoEio(FakeTransport):
            def read_reg(self, addr):
                return 0  # no EIO identity anywhere

        server._build_transport = lambda req: _NoEio()
        with self.assertRaises(RuntimeError):
            server.handle({"cmd": "eio_connect", "backend": "hw_server", "chain": 3})
        self.assertIsNone(server._eio)


class AnalyzerTests(unittest.TestCase):
    def _make_cfg(self) -> CaptureConfig:
        return CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
            sample_width=8,
            depth=1024,
            sample_clock_hz=100_000_000,
        )

    def test_immediate_variant_sequencer_vs_simple(self):
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        base = replace(
            self._make_cfg(),
            ext_trigger_mode=2,
            sequence=[SequencerStage(mask_a=0xFF, is_final=True)],
        )
        imm = analyzer.immediate_variant(base)
        self.assertEqual(imm.trigger.mask, 0)
        self.assertEqual(imm.ext_trigger_mode, 0)
        self.assertIsNotNone(imm.sequence)
        self.assertEqual(len(imm.sequence), 1)
        self.assertTrue(imm.sequence[0].is_final)
        # Immediate fires on sample 0 -> no fresh pre-trigger history; the
        # pretrigger slots must be zeroed so they can't return stale samples
        # (with a backwards timestamp jump at the boundary).
        self.assertEqual(imm.pretrigger, 0)

        t2 = FakeTransport()
        t2.regs[0x003C] = (int(t2.regs[0x003C]) & ~0xF) | 1
        a2 = Analyzer(t2)
        a2.connect()
        imm2 = a2.immediate_variant(self._make_cfg())
        self.assertIsNone(imm2.sequence)
        self.assertEqual(imm2.trigger.mask, 0)
        self.assertEqual(imm2.pretrigger, 0)

    def test_arm_and_reset_wait_for_the_previous_command(self):
        """STATUS[4] (ARM / RESET in flight) holds the next ARM or RESET
        write until it clears."""

        class BusyTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self.busy_reads = 0
                self.events: list[str] = []

            def read_reg(self, addr):
                value = super().read_reg(addr)
                if addr == 0x0008:
                    if self.busy_reads:
                        self.busy_reads -= 1
                        value |= 0x10
                    self.events.append(f"status:{value >> 4 & 1}")
                return value

            def write_reg(self, addr, value):
                if addr == 0x0004:
                    self.events.append(f"ctrl:{value}")
                super().write_reg(addr, value)

        t = BusyTransport()
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.configure(self._make_cfg())
        for action, ctrl in ((analyzer.reset, 2), (analyzer.arm, 1)):
            t.busy_reads = 2
            t.events.clear()
            action()
            ctrl_at = t.events.index(f"ctrl:{ctrl}")
            self.assertEqual(
                t.events[ctrl_at - 3:ctrl_at], ["status:1", "status:1", "status:0"]
            )

    def test_ctrl_command_wait_refuses_on_a_stopped_sample_clock(self):
        t = FakeTransport()
        analyzer = Analyzer(t)
        analyzer.connect()
        t.regs[0x0008] = 0x10
        writes = []
        real_write = t.write_reg

        def record(addr, value):
            writes.append((addr, value))
            real_write(addr, value)

        t.write_reg = record
        from fcapz.analyzer import CommandPendingError

        with mock.patch("fcapz.analyzer._CTRL_CMD_SETTLE_S", 0.0):
            with self.assertRaises(CommandPendingError):
                analyzer.reset()
        # A second toggle would cancel the pending one: nothing is written.
        self.assertNotIn(0x0004, [addr for addr, _ in writes])

    def test_force_idle_waits_for_the_reset_to_arrive(self):
        """force_idle is not idle while STATUS[4] still shows its RESET on
        the way: the core's state can still change."""

        class PendingReset(FakeTransport):
            def __init__(self):
                super().__init__()
                self.pending = 0
                self.seen: list[int] = []

            def write_reg(self, addr, value):
                if addr == 0x0004 and value == 2:
                    self.pending = 3
                super().write_reg(addr, value)

            def read_reg(self, addr):
                value = super().read_reg(addr)
                if addr == 0x0008:
                    value &= ~0x7
                    if self.pending:
                        self.pending -= 1
                        value |= 0x10
                    self.seen.append(value)
                return value

        t = PendingReset()
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.force_idle(poll_interval=0.0)
        self.assertEqual(t.pending, 0)
        self.assertFalse(t.seen[-1] & 0x10)

    def test_force_idle_sends_no_second_reset_while_the_first_is_on_its_way(self):
        """On a slow sample clock the RESET can take longer than one
        attempt's wait: force_idle keeps waiting for it rather than send
        another, which would replace it."""

        class SlowReset(FakeTransport):
            def __init__(self):
                super().__init__()
                self.pending = 0
                self.resets = 0

            def write_reg(self, addr, value):
                if addr == 0x0004 and value == 2:
                    self.resets += 1
                    self.pending = 5
                super().write_reg(addr, value)

            def read_reg(self, addr):
                value = super().read_reg(addr)
                if addr == 0x0008:
                    value &= ~0x7
                    if self.pending:
                        self.pending -= 1
                        value |= 0x10
                return value

        t = SlowReset()
        analyzer = Analyzer(t)
        analyzer.connect()
        with mock.patch("fcapz.analyzer._FORCE_IDLE_SETTLE_S", 0.0):
            analyzer.force_idle(poll_interval=0.0)
        self.assertEqual(t.resets, 1)

    def test_force_idle_keeps_to_its_timeout_while_a_command_is_pending(self):
        """A stuck STATUS[4] stops force_idle at its own timeout, not after the
        longer ARM/RESET wait, and nothing is written."""
        from fcapz.analyzer import CommandPendingError

        t = FakeTransport()
        analyzer = Analyzer(t)
        analyzer.connect()
        t.regs[0x0008] = 0x10
        with (
            mock.patch("fcapz.analyzer._CTRL_CMD_SETTLE_S", 30.0),
            mock.patch.object(t, "write_reg", wraps=t.write_reg) as write,
        ):
            start = time.monotonic()
            with self.assertRaises(CommandPendingError):
                analyzer.force_idle(timeout=0.05)
            self.assertLess(time.monotonic() - start, 5.0)
        self.assertNotIn(0x0004, [c.args[0] for c in write.call_args_list])

    def test_a_refused_command_keeps_the_armed_capture(self):
        from fcapz.analyzer import CommandPendingError

        t = FakeTransport()
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.configure(self._make_cfg())
        t.regs[0x0008] = 0x10
        with mock.patch("fcapz.analyzer._CTRL_CMD_SETTLE_S", 0.0):
            for action in (analyzer.reset, analyzer.arm, analyzer.force_idle):
                analyzer._armed_gen = 7
                with self.assertRaises(CommandPendingError):
                    action()
                self.assertEqual(analyzer._armed_gen, 7, action.__name__)

    def test_status_reports_capture_bits(self):
        # A cheap poll (no sample transfer) so a client can tell "waiting for
        # trigger" from "reading back".
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        st = analyzer.status()
        self.assertEqual(set(st), {"armed", "triggered", "done", "overflow"})
        for v in st.values():
            self.assertIsInstance(v, bool)
        # Default FakeTransport STATUS has the done bit (0x4) set.
        self.assertTrue(st["done"])

    def test_capture_and_export_json(self):
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        cfg = self._make_cfg()
        analyzer.configure(cfg)
        analyzer.arm()
        result = analyzer.capture(timeout=0.01)
        data = analyzer.export_json(result)
        self.assertEqual(len(result.samples), 4)
        self.assertEqual(data["trigger"]["value"], 7)
        self.assertEqual(data["sample_width"], 8)

    def test_analyzer_selects_configured_chain(self):
        transport = FakeTransport()
        transport._chain_regs[2] = dict(transport._chain_regs[1])
        transport._chain_regs[2][0x000C] = 16
        analyzer = Analyzer(transport, chain=2)

        analyzer.connect()
        info = analyzer.probe()

        self.assertEqual(analyzer.bscan_chain, 2)
        self.assertEqual(transport._active_chain, 2)
        self.assertEqual(info["sample_width"], 16)

    def test_ela_manager_selects_instances_on_one_chain(self):
        class ManagedElaTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self._manager_regs[0xF004] = 2
                self._slots = [dict(self.regs), dict(self.regs)]
                self._slots[0][0x000C] = 8
                self._slots[1][0x000C] = 16

            def read_reg(self, addr: int) -> int:
                if addr in self._manager_regs:
                    return self._manager_regs[addr]
                return self._slots[self._active_ela].get(addr, 0)

            def write_reg(self, addr: int, value: int) -> None:
                if addr == 0xF008:
                    self._active_ela = int(value)
                    self._manager_regs[addr] = int(value)
                    return
                if addr in self._manager_regs:
                    self._manager_regs[addr] = value
                    return
                self._slots[self._active_ela][addr] = value

            def read_regs_pipelined_user1(self, addrs: list[int]) -> list[int]:
                return [self.read_reg(a) for a in addrs]

        transport = ManagedElaTransport()
        manager = ElaManager(transport, chain=1)

        minfo = manager.probe()
        all_info = manager.probe_all()

        self.assertEqual(minfo["num_slots"], 2)
        self.assertEqual([info["sample_width"] for info in all_info], [8, 16])
        self.assertEqual([info["instance"] for info in all_info], [0, 1])

        analyzer = Analyzer(transport, instance=1)
        self.assertEqual(analyzer.probe()["sample_width"], 16)
        self.assertEqual(transport._manager_regs[0xF008], 1)

    def test_managed_analyzer_ops_hold_transaction_lock(self):
        transport = LockCheckingTransport()
        analyzer = Analyzer(transport, instance=1)
        analyzer.connect()
        cfg = self._make_cfg()

        analyzer.configure(cfg)
        analyzer.arm()
        analyzer.capture(timeout=0.01)
        analyzer.probe()

        self.assertEqual(transport.unlocked_ops, [])

    def test_managed_analyzer_skips_redundant_active_slot_writes(self):
        transport = LockCheckingTransport()
        analyzer = Analyzer(transport, instance=1)

        analyzer.connect()
        analyzer.reset()
        analyzer.arm()
        analyzer.probe()

        self.assertEqual(transport.manager_writes, [1])

    def test_core_manager_describes_and_skips_non_ela_slots(self):
        class MixedCoreTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self._manager_regs[0xF000] = (
                    ((_version_tuple()[0] & 0xFF) << 24)
                    | ((_version_tuple()[1] & 0xFF) << 16)
                    | CORE_MANAGER_CORE_ID
                )
                self._manager_regs[0xF004] = 3
                self._manager_regs[0xF010] = 0x3
                self._manager_regs[0xF014] = 0
                self._slots = [dict(self.regs), dict(self.regs), {
                    0x0000: _expected_eio_version_reg(),
                    0x0004: 8,
                    0x0008: 8,
                }]
                self._slots[1][0x000C] = 16

            def read_reg(self, addr: int) -> int:
                if addr == 0xF018:
                    return [ELA_CORE_ID, ELA_CORE_ID, EIO_CORE_ID][self._manager_regs[0xF014]]
                if addr == 0xF01C:
                    return [1, 1, 0][self._manager_regs[0xF014]]
                if addr in self._manager_regs:
                    return self._manager_regs[addr]
                return self._slots[self._active_ela].get(addr, 0)

            def write_reg(self, addr: int, value: int) -> None:
                if addr == 0xF008:
                    self._active_ela = int(value)
                    self._manager_regs[addr] = int(value)
                    return
                if addr in self._manager_regs:
                    self._manager_regs[addr] = int(value)
                    return
                self._slots[self._active_ela][addr] = value

            def read_regs_pipelined_user1(self, addrs: list[int]) -> list[int]:
                return [self.read_reg(a) for a in addrs]

        transport = MixedCoreTransport()
        manager = ElaManager(transport, chain=1)

        minfo = manager.probe()
        all_info = manager.probe_all()

        self.assertEqual(minfo["core_id"], CORE_MANAGER_CORE_ID)
        self.assertEqual(minfo["num_slots"], 3)
        self.assertEqual(manager.slot_info(2)["core_id"], EIO_CORE_ID)
        self.assertEqual([info["sample_width"] for info in all_info], [8, 16])
        self.assertEqual([info["instance"] for info in all_info], [0, 1])

    def test_managed_no_burst_slot_uses_slow_data_window(self):
        class NoBurstManagedTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self._manager_regs[0xF004] = 2
                self._manager_regs[0xF010] = 0x3
                self._manager_regs[0xF014] = 0
                self._slots = [dict(self.regs), dict(self.regs)]
                self._slots[1][0x001C] = 3
                self.slow_reads: list[int] = []

            def read_reg(self, addr: int) -> int:
                if addr == 0xF01C:
                    return 0  # selected slot has no fast burst support
                if 0xF000 <= addr < 0xF100:
                    return self._manager_regs.get(addr, 0)
                if addr >= 0x0100:
                    self.slow_reads.append(addr)
                    return 0x40 + ((addr - 0x0100) // 4)
                return self._slots[self._active_ela].get(addr, 0)

            def write_reg(self, addr: int, value: int) -> None:
                if addr == 0xF008:
                    self._active_ela = int(value)
                    self._manager_regs[addr] = int(value)
                    return
                if addr in self._manager_regs:
                    self._manager_regs[addr] = int(value)
                    return
                self._slots[self._active_ela][addr] = value

            def read_block(self, addr: int, words: int):
                raise AssertionError("fast read_block should not be used")

        transport = NoBurstManagedTransport()
        analyzer = Analyzer(transport, instance=1)
        analyzer.connect()
        analyzer.configure(self._make_cfg())

        result = analyzer.capture(timeout=0.01)

        self.assertEqual(result.samples, [0x40, 0x41, 0x42])
        self.assertEqual(transport.slow_reads, [0x0100, 0x0104, 0x0108])

    def _wide_capture(
        self, *, managed: bool, capture_len: int, sample_burst: bool, slot_caps: int = 1,
        instance: int | None = None, timestamp_w: int = 0, compare_caps: int | None = None,
        mgr_count: int = 1, mgr_caps: int = 0x7, bind: bool = True,
    ):
        """Capture from a 256-bit x 2048 core whose DATA window is read as
        32-bit words through a range-checked register window.  ``bind=False``
        builds the analyzer on a connected transport, so connect() does not
        bind a slot."""

        class WideTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self.regs[0x000C] = 256          # SAMPLE_W
                self.regs[0x0010] = 2048         # DEPTH
                self.regs[0x001C] = capture_len  # CAPTURE_LEN
                self.regs[0x00C4] = timestamp_w  # TIMESTAMP_W
                if compare_caps is not None:
                    self.regs[0x00E0] = compare_caps
                if managed:
                    self._manager_regs[0xF004] = mgr_count
                    self._manager_regs[0xF010] = mgr_caps   # descriptors, burst start
                    self._manager_regs[0xF014] = 0          # DESC_INDEX
                    self._manager_regs[0xF01C] = slot_caps  # DESC_CAPS
                else:
                    del self._manager_regs[0xF000]  # no manager identity
                self.window_reads: list[tuple[int, int]] = []
                self.sample_bursts: list[tuple[int, int, int]] = []
                self.ts_bursts: list[tuple[int, int, int]] = []

            def read_block(self, addr: int, words: int):
                check_data_window(addr, words, self.data_window_end)
                self.window_reads.append((addr, words))
                return [(i // 8) & 0xFFFFFFFF if i % 8 == 0 else 0 for i in range(words)]

        if sample_burst:
            def read_sample_block(self, base_addr: int, n_samples: int, sample_width: int):
                self.sample_bursts.append((base_addr, n_samples, sample_width))
                words = []
                for s in range(n_samples):
                    words.extend([s] + [0] * 7)
                return words

            def read_timestamp_block_single_chain(
                self, base_addr: int, n_timestamps: int, timestamp_width: int
            ):
                self.ts_bursts.append((base_addr, n_timestamps, timestamp_width))
                top = (1 << timestamp_width) - 1
                return [(top - 1 + i) & top for i in range(n_timestamps)]  # wraps

            WideTransport.read_sample_block = read_sample_block  # type: ignore[attr-defined]
            WideTransport.read_timestamp_block_single_chain = (  # type: ignore[attr-defined]
                read_timestamp_block_single_chain
            )

        transport = WideTransport()
        analyzer = Analyzer(transport, instance=instance)
        if bind:
            analyzer.connect()
        else:
            transport.connect()
        analyzer.configure(replace(
            self._make_cfg(), sample_width=256, depth=2048,
            pretrigger=64, posttrigger=2048 - 65,
        ))
        return transport, analyzer

    def test_wide_managed_capture_past_manager_block_is_refused(self):
        """256 x 2048 behind a core manager: samples 1912+ would read the
        manager's registers through the window, so the window path refuses."""
        _, analyzer = self._wide_capture(
            managed=True, capture_len=2048, sample_burst=False, instance=0
        )
        with self.assertRaises(DataWindowError):
            analyzer.capture(timeout=0.01)

    def test_wide_managed_capture_uses_sample_burst(self):
        """The burst readout addresses RAM by sample, so it has no window limit."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=2048, sample_burst=True, instance=0
        )
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(transport.sample_bursts, [(0x0100, 2048, 256)])
        self.assertEqual(transport.window_reads, [])
        self.assertEqual(result.samples, list(range(2048)))

    def test_wide_slot_without_burst_skips_sample_burst(self):
        """A manager slot without burst wiring reads zeros from the shared
        burst engine, so its samples come from the register window."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, slot_caps=0, instance=0
        )
        window_only = []
        transport.read_block = lambda addr, words: self.fail("read_block may burst")

        def read_window_block(addr, words):
            window_only.append((addr, words))
            return [(i // 8) if i % 8 == 0 else 0 for i in range(words)]

        transport.read_window_block = read_window_block
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(transport.sample_bursts, [])
        self.assertEqual(window_only, [(0x0100, 16 * 8)])
        self.assertEqual(result.samples, list(range(16)))

    def _window_only(self, transport):
        window_only = []
        transport.read_block = lambda addr, words: self.fail("read_block may burst")

        def read_window_block(addr, words):
            window_only.append((addr, words))
            return [(i // 8) if i % 8 == 0 else 0 for i in range(words)]

        transport.read_window_block = read_window_block
        return window_only

    def _record_burst_sync(self, transport):
        """Wrap read_sample_block to record burst_start_sync at each burst."""
        syncs: list[bool] = []
        burst = transport.read_sample_block

        def read_sample_block(base_addr, n_samples, sample_width):
            syncs.append(transport.burst_start_sync)
            return burst(base_addr, n_samples, sample_width)

        transport.read_sample_block = read_sample_block
        return syncs

    def test_old_multi_slot_manager_bursts_with_start_sync(self):
        """A multi-slot manager without MGR_CAPS bit 2 can hide the burst start
        after a slot switch, so its bursts run with the start sync."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=0,
            mgr_count=2, mgr_caps=0x3,
        )
        syncs = self._record_burst_sync(transport)
        result = analyzer.capture(timeout=0.01)
        analyzer.capture(timeout=0.01)
        self.assertEqual(syncs, [True, True])
        self.assertEqual(transport.window_reads, [])
        self.assertEqual(result.samples, list(range(16)))

    def test_current_and_one_slot_managers_burst_without_start_sync(self):
        for mgr_count, mgr_caps in ((2, 0x7), (1, 0x3)):
            with self.subTest(mgr_count=mgr_count, mgr_caps=mgr_caps):
                transport, analyzer = self._wide_capture(
                    managed=True, capture_len=16, sample_burst=True, instance=0,
                    mgr_count=mgr_count, mgr_caps=mgr_caps,
                )
                transport.burst_start_sync = True  # stale from another session
                syncs = self._record_burst_sync(transport)
                analyzer.capture(timeout=0.01)
                self.assertEqual(syncs, [False])

    def test_active_slot_burst_caps_follow_a_slot_switch(self):
        """With no slot selected, the active slot is re-read on every capture:
        a switch to a burst slot must restore the burst, and a switch back
        must drop it again."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=None,
            mgr_count=2, mgr_caps=0x7, bind=False,
        )
        slot_caps = {0: 0x0, 1: 0x1}
        read_reg = transport.read_reg

        def read_with_slot_caps(addr):
            if addr == 0xF01C:
                return slot_caps[transport._manager_regs[0xF014]]
            return read_reg(addr)

        transport.read_reg = read_with_slot_caps
        window_only = self._window_only(transport)
        transport._manager_regs[0xF008] = 0
        analyzer.capture(timeout=0.01)
        transport._manager_regs[0xF008] = 1  # e.g. CoreManager.select_raw(1)
        analyzer.capture(timeout=0.01)
        transport._manager_regs[0xF008] = 0
        analyzer.capture(timeout=0.01)
        self.assertEqual(transport.sample_bursts, [(0x0100, 16, 256)])
        self.assertEqual(window_only, [(0x0100, 16 * 8)] * 2)

    def test_descriptorless_manager_keeps_burst_for_a_selected_slot(self):
        """Without MGR_CAPS bit 1 there are no descriptor registers to read,
        selected slot or not: the burst stays on."""
        for instance in (None, 0):
            with self.subTest(instance=instance):
                transport, analyzer = self._wide_capture(
                    managed=True, capture_len=2048, sample_burst=True,
                    instance=instance, mgr_count=2, mgr_caps=0x1,
                )
                transport._manager_regs[0xF01C] = 0  # unimplemented: reads 0
                result = analyzer.capture(timeout=0.01)
                self.assertEqual(transport.sample_bursts, [(0x0100, 2048, 256)])
                self.assertEqual(len(result.samples), 2048)

    def test_failed_sample_burst_reaches_the_caller(self):
        """A burst that ran and failed is raised, never read around."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=0,
        )
        window_only = self._window_only(transport)

        def fails(base_addr, n_samples, sample_width):
            raise RuntimeError("JTAG node is not accessible")

        transport.read_sample_block = fails
        with self.assertRaisesRegex(RuntimeError, "not accessible"):
            analyzer.capture(timeout=0.01)
        self.assertEqual(window_only, [])

    def test_unavailable_sample_burst_reads_the_window(self):
        """BurstUnavailableError is raised before any scan: the transport has
        no burst for the request, so the DATA window is read word by word."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=0,
        )

        def unavailable(base_addr, n_samples, sample_width):
            raise BurstUnavailableError("burst readout is off for this transport")

        transport.read_sample_block = unavailable
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(transport.window_reads, [(0x0100, 16 * 8)])
        self.assertEqual(result.samples, list(range(16)))

    def test_burst_integrity_error_reaches_the_caller(self):
        """A burst that ran but came back malformed is a readout defect, not
        a missing capability: capture() raises it instead of re-reading the
        window."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=0,
        )
        window_only = self._window_only(transport)

        def malformed(base_addr, n_samples, sample_width):
            raise BurstIntegrityError("burst returned 15 samples, expected 16")

        transport.read_sample_block = malformed
        with self.assertRaises(BurstIntegrityError):
            analyzer.capture(timeout=0.01)
        self.assertEqual(window_only, [])

    def test_old_one_slot_manager_keeps_sample_burst(self):
        """With one slot there is no slot switch, so no rotation to guard."""
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=0,
            mgr_count=1, mgr_caps=0x3,
        )
        analyzer.capture(timeout=0.01)
        self.assertEqual(transport.sample_bursts, [(0x0100, 16, 256)])

    def test_current_multi_slot_manager_keeps_sample_burst(self):
        transport, analyzer = self._wide_capture(
            managed=True, capture_len=16, sample_burst=True, instance=0,
            mgr_count=2, mgr_caps=0x7,
        )
        analyzer.capture(timeout=0.01)
        self.assertEqual(transport.sample_bursts, [(0x0100, 16, 256)])

    def test_slot_selected_without_a_manager_keeps_sample_burst(self):
        """Selecting slot 0 on a design with no core manager (as some GUI paths
        do) must not read garbage descriptor caps and drop the burst."""
        transport, analyzer = self._wide_capture(
            managed=False, capture_len=2040, sample_burst=True, instance=0
        )
        analyzer.capture(timeout=0.01)
        self.assertEqual(transport.sample_bursts, [(0x0100, 2040, 256)])

    def test_default_slot_behind_manager_stops_at_manager_block(self):
        """``instance=None`` still reads the manager's active slot, so the
        window must stop at 0xF000 there too."""
        _, analyzer = self._wide_capture(
            managed=True, capture_len=2000, sample_burst=False, instance=None
        )
        with self.assertRaises(DataWindowError):
            analyzer.capture(timeout=0.01)

    def test_aliased_timestamp_base_refuses_every_window_read(self):
        """On RTL that compared the timestamp base at 16 bits, a base of
        0x10100 decodes as 0x0100: every DATA read would return timestamps."""
        transport, analyzer = self._wide_capture(
            managed=False, capture_len=4, sample_burst=False, timestamp_w=32
        )
        with self.assertRaises(DataWindowError):
            analyzer.capture(timeout=0.01)
        self.assertEqual(transport.window_reads, [])  # samples refused too

    def test_full_width_ts_base_cap_lifts_the_alias_limit(self):
        """COMPARE_CAPS bit 19 says the timestamp base is decoded at full
        width, so the DATA window runs to the 16-bit address limit; without
        it the window stops at the base's 16-bit alias (0x10100 -> 0x0100)."""
        transport, analyzer = self._wide_capture(
            managed=False, capture_len=4, sample_burst=False, timestamp_w=32,
            compare_caps=0x3_01FF | (1 << 19),
        )
        self.assertEqual(analyzer._core_window_end(), 0x10000)
        transport, analyzer = self._wide_capture(
            managed=False, capture_len=4, sample_burst=False, timestamp_w=32,
            compare_caps=0x3_01FF,
        )
        self.assertEqual(analyzer._core_window_end(), 0x0100)

    def test_wide_48_bit_timestamps_use_burst_across_counter_wrap(self):
        """Multi-word timestamps take the burst too, across a counter wrap."""
        transport, analyzer = self._wide_capture(
            managed=False, capture_len=2048, sample_burst=True, timestamp_w=48
        )
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(transport.ts_bursts, [(0x10100, 2048, 48)])
        self.assertEqual(transport.window_reads, [])
        self.assertEqual(result.timestamps[:3], [(1 << 48) - 2, (1 << 48) - 1, 0])

    def test_wide_standalone_window_stops_only_at_address_wrap(self):
        """Without a manager 0xF000..0xFFFF is still DATA; only the 16-bit wrap
        (sample 2040 at 256 bits) is refused."""
        transport, analyzer = self._wide_capture(
            managed=False, capture_len=2040, sample_burst=False
        )
        self.assertEqual(len(analyzer.capture(timeout=0.01).samples), 2040)
        self.assertEqual(transport.window_reads, [(0x0100, 2040 * 8)])
        _, analyzer = self._wide_capture(managed=False, capture_len=2041, sample_burst=False)
        with self.assertRaises(DataWindowError):
            analyzer.capture(timeout=0.01)

    def test_capture_reads_32_bit_timestamps_via_burst_block(self):
        """32-bit timestamp capture uses the transport-level timestamp burst path."""

        class TimestampBurstTransport(FakeTransport):
            def bursts_data_window(self, *, timestamp=False):
                return True

            def __init__(self):
                super().__init__()
                self.regs[0x001C] = 3       # CAPTURE_LEN
                self.regs[0x00C4] = 32      # TIMESTAMP_W
                self.data = [10, 11, 12]
                self.timestamp_burst_args: tuple[int, int, int] | None = None

            def read_timestamp_block(
                self,
                addr: int,
                words: int,
                timestamp_width: int,
            ) -> list[int]:
                self.timestamp_burst_args = (addr, words, timestamp_width)
                return [100, 101, 102][:words]

        transport = TimestampBurstTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._make_cfg())
        analyzer.arm()

        result = analyzer.capture(timeout=0.01)

        self.assertEqual(result.timestamps, [100, 101, 102])
        self.assertEqual(transport.timestamp_burst_args, (0x1100, 3, 32))

    def test_old_multi_slot_manager_syncs_narrow_and_timestamp_bursts(self):
        """The SAMPLE_W <= 32 burst and the timestamp burst on an old
        multi-slot manager also run with the start sync."""

        class OldManagerTransport(FakeTransport):
            def bursts_data_window(self, *, timestamp=False):
                return True

            def __init__(self):
                super().__init__()
                self.regs[0x001C] = 3       # CAPTURE_LEN
                self.regs[0x00C4] = 32      # TIMESTAMP_W
                self._manager_regs[0xF004] = 2      # MGR_COUNT
                self._manager_regs[0xF010] = 0x3    # MGR_CAPS without bit 2
                self._manager_regs[0xF014] = 0      # DESC_INDEX
                self._manager_regs[0xF01C] = 0x1    # DESC_CAPS: burst slot
                self.data = [10, 11, 12]
                self.bursts: list[tuple[str, bool]] = []

            def read_block(self, addr, words):
                if addr == 0x0100:
                    self.bursts.append(("samples", self.burst_start_sync))
                return super().read_block(addr, words)

            def read_timestamp_block(self, addr, words, timestamp_width):
                self.bursts.append(("timestamps", self.burst_start_sync))
                return [100, 101, 102][:words]

        transport = OldManagerTransport()
        analyzer = Analyzer(transport, instance=0)
        analyzer.connect()
        analyzer.configure(self._make_cfg())
        analyzer.arm()
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(result.timestamps, [100, 101, 102])
        self.assertEqual(transport.bursts, [("samples", True), ("timestamps", True)])

    def test_timestamp_burst_is_returned_as_read(self):
        """Burst timestamps are not second-guessed: a capture spanning a full
        counter period (here back to the same value) is valid and must not be
        replaced by a window re-read."""

        class TimestampBurstTransport(FakeTransport):
            def bursts_data_window(self, *, timestamp=False):
                return True

            def __init__(self):
                super().__init__()
                self.regs[0x001C] = 3       # CAPTURE_LEN
                self.regs[0x00C4] = 32      # TIMESTAMP_W
                self.data = [10, 11, 12]
                self.block_reads: list[tuple[int, int]] = []

            def read_timestamp_block(self, addr, words, timestamp_width):
                return [7, (1 << 31) + 7, 7][:words]

            def read_block(self, addr, words):
                self.block_reads.append((addr, words))
                return super().read_block(addr, words)

        transport = TimestampBurstTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._make_cfg())
        analyzer.arm()

        result = analyzer.capture(timeout=0.01)

        self.assertEqual(result.timestamps, [7, (1 << 31) + 7, 7])
        self.assertNotIn(0x1100, [addr for addr, _ in transport.block_reads])

    def test_wide_timestamps_burst_when_the_transport_packs_them_whole(self):
        """A 48-bit timestamp is one burst element on the TAP bridge.

        Reading it through the register window instead returns zeros on a core
        built with USER1_DATA_EN=0, so a transport that declares
        timestamp_burst_max_width must get the burst.
        """
        stamps = [0x1234_5678_9ABC, 0x1234_5678_9ABD, 0xFFFF_0000_0001]

        class WideTimestampTransport(FakeTransport):
            timestamp_burst_max_width = 64

            def __init__(self):
                super().__init__()
                self.regs[0x001C] = 3       # CAPTURE_LEN
                self.regs[0x00C4] = 48      # TIMESTAMP_W
                self.regs[0x00E0] = 0x13_01FF  # COMPARE_CAPS: has the window
                self.data = [10, 11, 12]
                self.block_reads: list[int] = []
                self.ts_widths: list[int] = []

            def bursts_data_window(self, *, timestamp=False):
                return timestamp

            def read_timestamp_block(self, addr, words, timestamp_width):
                self.ts_widths.append(timestamp_width)
                return stamps[:words]

            def read_block(self, addr, words):
                self.block_reads.append(addr)
                return super().read_block(addr, words)

        transport = WideTimestampTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._make_cfg())
        analyzer.arm()

        result = analyzer.capture(timeout=0.01)

        self.assertEqual(result.timestamps, stamps)
        self.assertEqual(transport.ts_widths, [48])
        self.assertEqual(transport.block_reads, [0x0100])   # samples only

    def test_vcd_shifts_hw_timestamps_to_zero(self) -> None:
        """Continuous / live reload: VCD # times must not use raw counter offsets."""
        from fcapz.analyzer import vcd_simulation_times
        from fcapz.transport import VendorStubTransport

        cfg = self._make_cfg()
        r = CaptureResult(
            config=cfg,
            samples=[1, 2, 3],
            timestamps=[1_000_000, 1_000_001, 1_000_005],
        )
        self.assertEqual(vcd_simulation_times(r), [0, 1, 5])
        text = Analyzer(VendorStubTransport("export")).export_vcd_text(r)
        self.assertRegex(text, r"(?m)^#0$")
        self.assertRegex(text, r"(?m)^#5$")
        self.assertNotRegex(text, r"(?m)^#1000000$")

    def test_vcd_many_probes(self):
        analyzer = Analyzer(FakeTransport())
        # At 30 probes the extra wire is the first ID beyond '~'. At 64
        # probes the probe IDs themselves need more than one character.
        for count in (30, 64):
            probes = [ProbeSpec(f"pin{i}", 1, i) for i in range(count)]
            cfg = replace(self._make_cfg(), sample_width=count, probes=probes)
            samples = [1 << (count - 1), 0x15555555, 1 << 28]
            first = CaptureResult(cfg, samples, timestamps=[10, 11, 12])
            second = CaptureResult(cfg, samples[::-1], segment=1)
            for extra, text, words, values in (
                ("timestamp", analyzer.export_vcd_text(first), samples, first.timestamps),
                ("segment", analyzer.export_vcd_text_segments([first, second]),
                 samples + second.samples, [0, 1]),
            ):
                with self.subTest(count=count, extra=extra):
                    signals = {}
                    changes = {}
                    for line in text.splitlines():
                        if line.startswith("$var "):
                            _, _, _, code, name, _ = line.split()
                            self.assertRegex(code, r"^[!-~]+$")
                            self.assertNotIn(code, signals)
                            signals[code] = name
                            changes[name] = []
                        elif line.startswith("b"):
                            bits, code = line.split()
                            changes[signals[code]].append(int(bits[1:], 2))
                    # Include the initial $dumpvars value for every wire.
                    self.assertEqual(changes[extra], [0, *values])
                    for probe in probes:
                        expected = [(word >> probe.lsb) & 1 for word in words]
                        self.assertEqual(changes[probe.name], [0, *expected])

    def test_export_files(self):
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        cfg = self._make_cfg()
        analyzer.configure(cfg)
        analyzer.arm()
        result = analyzer.capture(timeout=0.01)

        tmp_root = Path("tests/_tmp") / f"run_{uuid.uuid4().hex}"
        tmp_root.mkdir(parents=True, exist_ok=True)
        try:
            out_json = tmp_root / "cap.json"
            out_csv = tmp_root / "cap.csv"
            out_vcd = tmp_root / "cap.vcd"

            analyzer.write_json(result, str(out_json))
            analyzer.write_csv(result, str(out_csv))
            analyzer.write_vcd(result, str(out_vcd))

            self.assertTrue(out_json.exists())
            self.assertTrue(out_csv.exists())
            self.assertTrue(out_vcd.exists())

            obj = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(obj["samples"][0]["value"], 1)
            self.assertIn("index,value", out_csv.read_text(encoding="ascii"))
            self.assertIn("$enddefinitions $end", out_vcd.read_text(encoding="ascii"))
        finally:
            for p in sorted(tmp_root.glob("*"), reverse=True):
                p.unlink(missing_ok=True)
            tmp_root.rmdir()

    def test_probe_reports_storage_qualification_flag(self):
        """FEATURES[4] is exposed as has_storage_qualification."""
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        transport.regs[0x003C] = int(transport.regs[0x003C]) | (1 << 4)
        self.assertTrue(analyzer.probe()["has_storage_qualification"])
        transport.regs[0x003C] = int(transport.regs[0x003C]) & ~(1 << 4)
        self.assertFalse(analyzer.probe()["has_storage_qualification"])

    def test_probe_reports_compare_caps(self):
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        transport.regs[0x00E0] = 0x1C3
        info = analyzer.probe()
        self.assertEqual(info["compare_caps"], 0x1C3)
        self.assertEqual(info["compare_modes"], [0, 1, 6, 7, 8])
        self.assertTrue(info["has_dual_compare"])  # Legacy caps imply dual compare.

        transport.regs[0x00E0] = 0x2_01C3
        info = analyzer.probe()
        self.assertFalse(info["has_dual_compare"])

    def test_probe_reports_wide_trigger_flag(self):
        """COMPARE_CAPS bit 18 (WIDE_TRIG) is surfaced as has_wide_trigger so the
        UI can offer triggering across the full sample width (e.g. the 160-bit
        AXI monitor), not just comparator A's low 32 bits."""
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        transport.regs[0x00E0] = 0x1C3
        self.assertFalse(analyzer.probe()["has_wide_trigger"])
        transport.regs[0x00E0] = 0x1C3 | (1 << 18)
        self.assertTrue(analyzer.probe()["has_wide_trigger"])


class DataChainBurstTransport(FakeTransport):
    """A USB-Blaster-like transport: ``read_block`` and ``read_timestamp_block``
    burst on a separate data chain, ``read_sample_block`` and
    ``read_timestamp_block_single_chain`` on the chain the caller names.  The
    real one defaults to the active chain, so the analyzer must always say."""

    burst_on_data_chain = True

    def bursts_data_window(self, *, timestamp=False):
        return True

    def __init__(self, *, sample_w: int, managed: bool, slot_caps: int = 1,
                 timestamp_w: int = 0, capture_len: int = 3):
        super().__init__()
        self.regs[0x000C] = sample_w
        self.regs[0x001C] = capture_len
        self.regs[0x00C4] = timestamp_w
        if managed:
            self._manager_regs[0xF004] = 3
            self._manager_regs[0xF010] = 0x7
            self._manager_regs[0xF014] = 0
            self._manager_regs[0xF01C] = slot_caps
        else:
            del self._manager_regs[0xF000]
        self.calls: list[tuple] = []
        self.on_control_chain: list[bool] = []
        self.sample_burst_unavailable = False

    def read_block(self, addr, words):
        self.calls.append(("read_block", addr, words))
        return [0x10 + i for i in range(words)]

    def read_window_block(self, addr, words):
        self.calls.append(("window", addr, words))
        return [0x20 + i for i in range(words)]

    def read_timestamp_block(self, addr, words, timestamp_width):
        self.calls.append(("ts_data_chain", addr, words, timestamp_width))
        return [100 + i for i in range(words)]

    def read_sample_block(self, base_addr, n_samples, sample_width, *, on_control_chain):
        if self.sample_burst_unavailable:
            raise BurstUnavailableError("burst readout is off")
        self.calls.append(("sample_burst", base_addr, n_samples, sample_width))
        self.on_control_chain.append(on_control_chain)
        words_per = (sample_width + 31) // 32
        return [s if w == 0 else 0 for s in range(n_samples) for w in range(words_per)]

    def read_timestamp_block_single_chain(self, base_addr, n_timestamps, timestamp_width,
                                          *, on_control_chain):
        self.calls.append(("ts_burst", base_addr, n_timestamps, timestamp_width))
        self.on_control_chain.append(on_control_chain)
        return [200 + i for i in range(n_timestamps)]


class ManagerSelectConfirmTests(unittest.TestCase):
    """A manager drops an ACTIVE write while its burst engine still loads,
    which happens right after a narrow burst; the host reads the slot back."""

    class _DroppingTransport(FakeTransport):
        def __init__(self, drops: int):
            super().__init__()
            self.drops = drops
            self.active_writes: list[int] = []

        def write_reg(self, addr, value):
            if addr == 0xF008:
                self.active_writes.append(int(value))
                if self.drops:
                    self.drops -= 1
                    return
            super().write_reg(addr, value)

    def test_dropped_switch_is_written_again(self):
        t = self._DroppingTransport(drops=2)
        t.select_manager_instance_cached(1, 0xF008, 1)
        self.assertEqual(t.active_writes, [1, 1, 1])
        self.assertEqual(t.read_reg(0xF008), 1)
        t.select_manager_instance_cached(1, 0xF008, 1)  # cached now
        self.assertEqual(len(t.active_writes), 3)

    def test_switch_that_lands_is_written_once(self):
        t = self._DroppingTransport(drops=0)
        t.select_manager_instance_cached(1, 0xF008, 2)
        self.assertEqual(t.active_writes, [2])

    def test_design_without_a_manager_is_cached_and_never_written(self):
        # A slot selected on a standalone core: 0x0000 answers "LA" but
        # 0xF000 is not a manager, so the chain is remembered as standalone
        # before any ACTIVE write.
        t = self._DroppingTransport(drops=99)
        t._manager_regs[0xF000] = 0x1234
        reads: list[int] = []
        orig_read = t.read_reg
        t.read_reg = lambda addr: (reads.append(addr), orig_read(addr))[1]
        t.select_manager_instance_cached(1, 0xF008, 1)
        t.select_manager_instance_cached(1, 0xF008, 1)
        self.assertEqual(t.active_writes, [])
        # 0xF000 is read twice, so one bad read does not hide a manager.
        self.assertEqual(reads, [0x0000, 0xF000, 0xF000])

    def test_chain_without_a_register_core_is_never_written(self):
        # A bridge chain: 0x0000 does not answer "LA" or "IO".  Only that
        # read is sent -- 0xF000 is a burst command on the EJTAG-AXI bridge
        # and an ACTIVE write its reset -- and the chain is checked again on
        # the next call, since a hub held in reset reads 0 too.
        t = self._DroppingTransport(drops=0)
        t.regs[0x0000] = 0
        reads: list[int] = []
        orig_read = t.read_reg
        t.read_reg = lambda addr: (reads.append(addr), orig_read(addr))[1]
        t.select_manager_instance_cached(1, 0xF008, 1)
        t.select_manager_instance_cached(1, 0xF008, 1)
        self.assertEqual(t.active_writes, [])
        self.assertEqual(reads, [0x0000, 0x0000])

    def test_manager_that_never_takes_the_slot_raises(self):
        t = self._DroppingTransport(drops=99)
        t._manager_regs[0xF004] = 4
        with self.assertRaisesRegex(RuntimeError, "did not select slot 1"):
            t.select_manager_instance_cached(1, 0xF008, 1)
        self.assertEqual(t.active_writes, [1, 1, 1])
        # Nothing was cached: the next call tries again.
        t.drops = 0
        t.select_manager_instance_cached(1, 0xF008, 1)
        self.assertEqual(t.read_reg(0xF008), 1)

    def test_slot_past_the_count_raises(self):
        class _RangeChecked(FakeTransport):
            def write_reg(self, addr, value):
                if addr == 0xF008 and int(value) >= self._manager_regs[0xF004]:
                    return  # the manager rejects an out-of-range slot
                super().write_reg(addr, value)

        t = _RangeChecked()
        t._manager_regs[0xF004] = 3
        with self.assertRaisesRegex(RuntimeError, "it has 3 slot"):
            t.select_manager_instance_cached(1, 0xF008, 99)
        self.assertEqual(t.read_reg(0xF008), 0)

    def test_negative_slot_raises(self):
        t = self._DroppingTransport(drops=0)
        with self.assertRaises(ValueError):
            t.select_manager_instance_cached(1, 0xF008, -1)
        self.assertEqual(t.active_writes, [])

    def test_slot_moved_behind_the_cache_is_selected_again(self):
        # An ELA sample reset (or another session) moves ACTIVE after the
        # host selected slot 2: the next select reads it back and rewrites.
        t = self._DroppingTransport(drops=0)
        t.select_manager_instance_cached(1, 0xF008, 2)
        t._manager_regs[0xF008] = 0
        t.select_manager_instance_cached(1, 0xF008, 2)
        self.assertEqual(t.active_writes, [2, 2])
        self.assertEqual(t.read_reg(0xF008), 2)


class _SlottedManagerTransport(FakeTransport):
    """Manager with descriptors over per-slot register banks."""

    def __init__(self, cores: list[int], *, desc_sticks: bool = True):
        super().__init__()
        self._manager_regs.update({0xF004: len(cores), 0xF010: 0x3, 0xF014: 0})
        self._cores = cores
        self._desc_sticks = desc_sticks
        self._slots = [
            dict(self.regs) if c == ELA_CORE_ID else {0x0000: c} for c in cores
        ]

    def read_reg(self, addr: int) -> int:
        idx = self._manager_regs[0xF014]
        if addr == 0xF018:
            return self._cores[idx] if idx < len(self._cores) else 0
        if addr == 0xF01C:
            return 0
        if addr in self._manager_regs:
            return self._manager_regs[addr]
        return self._slots[self._active_ela].get(addr, 0)

    def write_reg(self, addr: int, value: int) -> None:
        if addr == 0xF014 and not self._desc_sticks:
            return
        if addr == 0xF008:
            self._active_ela = int(value)
            self._manager_regs[addr] = int(value)
            return
        if addr in self._manager_regs:
            self._manager_regs[addr] = int(value)
            return
        self._slots[self._active_ela][addr] = value

    def read_regs_pipelined_user1(self, addrs: list[int]) -> list[int]:
        return [self.read_reg(a) for a in addrs]


class ManagerSlotStrictnessTests(unittest.TestCase):
    def test_slot_info_rejects_a_slot_past_the_count(self):
        manager = ElaManager(_SlottedManagerTransport([ELA_CORE_ID, EIO_CORE_ID]))
        with self.assertRaises(ValueError):
            manager.slot_info(2)
        with self.assertRaises(ValueError):
            manager.slot_info(-1)

    def test_slot_info_raises_when_the_descriptor_index_does_not_take(self):
        t = _SlottedManagerTransport([ELA_CORE_ID, EIO_CORE_ID], desc_sticks=False)
        manager = ElaManager(t)
        self.assertEqual(manager.slot_info(0)["core_id"], ELA_CORE_ID)
        with self.assertRaises(RuntimeError):
            manager.slot_info(1)

    def test_slot_info_without_descriptors_reports_zeros(self):
        t = _SlottedManagerTransport([ELA_CORE_ID, ELA_CORE_ID])
        t._manager_regs[0xF010] = 0x1
        info = ElaManager(t).slot_info(1)
        self.assertEqual((info["core_id"], info["capabilities"]), (0, 0))
        self.assertEqual(t._manager_regs[0xF014], 0)  # index untouched

    def test_probe_all_raises_when_a_described_ela_does_not_answer(self):
        t = _SlottedManagerTransport([ELA_CORE_ID, ELA_CORE_ID, EIO_CORE_ID])
        t._slots[1] = {}  # slot 1 claims to be an ELA but reads as zeros
        with self.assertRaises(RuntimeError):
            ElaManager(t).probe_all()

    def test_probe_all_skips_slots_described_as_other_cores(self):
        t = _SlottedManagerTransport([EIO_CORE_ID, ELA_CORE_ID])
        infos = ElaManager(t).probe_all()
        self.assertEqual([i["instance"] for i in infos], [1])

    def test_probe_all_without_descriptors_skips_slots_that_do_not_probe(self):
        t = _SlottedManagerTransport([ELA_CORE_ID, EIO_CORE_ID])
        t._manager_regs[0xF010] = 0x1
        infos = ElaManager(t).probe_all()
        self.assertEqual([i["instance"] for i in infos], [0])

    def test_switching_slots_drops_the_old_slot_configuration(self):
        t = _SlottedManagerTransport([ELA_CORE_ID, ELA_CORE_ID])
        t._slots[1][0x00C4] = 32  # TIMESTAMP_W on slot 1 only
        analyzer = Analyzer(t, instance=0)
        analyzer.connect()
        analyzer.configure(AnalyzerTests._make_cfg(self))
        analyzer.select_instance(0)  # same slot: configuration kept
        self.assertIsNotNone(analyzer._config)
        analyzer.select_instance(1)
        self.assertIsNone(analyzer._config)
        self.assertEqual(analyzer._hw_timestamp_w, 0)
        analyzer.configure(AnalyzerTests._make_cfg(self))
        self.assertEqual(analyzer._hw_timestamp_w, 32)

    def test_manager_with_more_than_256_deep_slots_is_detected(self):
        # A 256-bit x 2048 slot's DATA window would reach 0xF000 on a
        # standalone core, so the whole manager block is checked.
        t = _SlottedManagerTransport([ELA_CORE_ID] * 300)
        t._slots[0].update({0x000C: 256, 0x0010: 2048})
        analyzer = Analyzer(t)
        self.assertTrue(analyzer._behind_manager())
        self.assertEqual(ElaManager(t).probe()["num_slots"], 300)


class RpcSharedEioTests(unittest.TestCase):
    """An EIO on a core-manager slot must share the analyzer's transport:
    two transports would each cache ACTIVE and race the hub (BUG-222)."""

    def _server(self):
        from fcapz.rpc import RpcServer

        hub = _SlottedManagerTransport([ELA_CORE_ID, EIO_CORE_ID])
        hub._slots[1] = {0x0000: _expected_eio_version_reg(), 0x0004: 8, 0x0008: 8}
        hub.closed = 0

        def close():
            hub.closed += 1

        hub.close = close
        built: list = []

        def build(req):
            if not built:
                built.append(hub)
                return hub
            other = FakeVioTransport()
            built.append(other)
            return other

        server = RpcServer()
        server._build_transport = build  # type: ignore[method-assign]
        return server, hub, built

    def test_managed_eio_uses_the_analyzer_transport(self):
        server, hub, built = self._server()
        self.assertTrue(server.handle({"cmd": "connect", "chain": 1})["ok"])
        reply = server.handle({"cmd": "eio_connect", "chain": 1, "instance": 1})
        self.assertEqual((reply["in_w"], reply["out_w"]), (8, 8))
        self.assertEqual(built, [hub])
        self.assertEqual(hub._manager_regs[0xF008], 1)
        server.handle({"cmd": "eio_close"})
        self.assertEqual(hub.closed, 0)  # the analyzer's session stays open
        server.handle({"cmd": "close"})
        self.assertEqual(hub.closed, 1)

    def test_unmanaged_eio_gets_its_own_transport(self):
        server, hub, built = self._server()
        server.handle({"cmd": "connect", "chain": 1})
        server.handle({"cmd": "eio_connect", "chain": 3})
        self.assertEqual(len(built), 2)
        self.assertIsNot(built[1], hub)

    def test_analyzer_bound_on_connect_keeps_its_slot(self):
        """connect(instance=0): an EIO in slot 1 on the same transport does not
        move the analyzer (BUG-231)."""
        server, hub, _ = self._server()
        server.handle({"cmd": "connect", "chain": 1, "instance": 0})
        self.assertEqual(server._analyzer.instance, 0)
        server.handle({"cmd": "eio_connect", "chain": 1, "instance": 1})
        self.assertEqual(hub._manager_regs[0xF008], 1)
        reply = server.handle({"cmd": "probe"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(hub._manager_regs[0xF008], 0)
        self.assertEqual(reply["probe"]["sample_width"], 8)

    def test_unbound_analyzer_is_pinned_before_a_shared_eio(self):
        """connect without instance binds the first ELA slot; an analyzer
        still unbound when a shared EIO connects is bound to it first, so the
        EIO's select does not take it over."""
        server, hub, _ = self._server()
        server.handle({"cmd": "connect", "chain": 1})
        self.assertEqual(server._analyzer.instance, 0)
        # Rebuild the unbound state connect no longer leaves (an analyzer made
        # outside it, say), so the pin itself is still covered.
        server._analyzer._instance = None
        server.handle({"cmd": "eio_connect", "chain": 1, "instance": 1})
        self.assertEqual(server._analyzer.instance, 0)
        self.assertTrue(server.handle({"cmd": "probe"})["ok"])
        self.assertEqual(hub._manager_regs[0xF008], 0)

    def test_rebind_selects_the_slot(self):
        server, hub, _ = self._server()
        hub._cores[1], hub._slots[1] = ELA_CORE_ID, dict(hub._slots[0])
        server.handle({"cmd": "connect", "chain": 1, "instance": 0})
        server.handle({"cmd": "rebind", "chain": 1, "instance": 1})
        self.assertEqual(server._analyzer.instance, 1)
        server.handle({"cmd": "rebind", "chain": 1})
        self.assertEqual(server._analyzer.instance, 1)  # same chain keeps it
        server.handle({"cmd": "rebind", "chain": 2})
        # The fake answers on every chain: chain 2's first ELA slot.
        self.assertEqual(server._analyzer.instance, 0)

    def test_connect_and_rebind_report_the_bound_slot(self):
        server, hub, _ = self._server()
        hub._cores[1], hub._slots[1] = ELA_CORE_ID, dict(hub._slots[0])
        reply = server.handle({"cmd": "connect", "chain": 1})
        self.assertEqual((reply["chain"], reply["instance"]), (1, 0))
        reply = server.handle({"cmd": "rebind", "chain": 1, "instance": 1})
        self.assertEqual((reply["chain"], reply["instance"]), (1, 1))

    def test_rebind_with_only_an_instance_stays_on_the_chain(self):
        server, hub, _ = self._server()
        hub._cores[1], hub._slots[1] = ELA_CORE_ID, dict(hub._slots[0])
        server.handle({"cmd": "connect", "chain": 1})
        reply = server.handle({"cmd": "rebind", "instance": 1})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["chain"], reply["instance"]), (1, 1))
        self.assertEqual(hub._manager_regs[0xF008], 1)

    def test_rebind_without_a_chain_or_an_instance_is_refused(self):
        server, _, _ = self._server()
        server.handle({"cmd": "connect", "chain": 1})
        with self.assertRaisesRegex(ValueError, "chain or an instance"):
            server.handle({"cmd": "rebind"})
        self.assertEqual(server._analyzer.instance, 0)

    def test_a_failed_rebind_keeps_the_session(self):
        # Slot 1 is the EIO: the rebind is refused and the ELA session, with
        # its slot, stays usable.
        server, hub, _ = self._server()
        server.handle({"cmd": "connect", "chain": 1})
        analyzer = server._analyzer
        with self.assertRaisesRegex(RuntimeError, "identity"):
            server.handle({"cmd": "rebind", "instance": 1})
        self.assertIs(server._analyzer, analyzer)
        self.assertEqual(analyzer.instance, 0)
        self.assertTrue(server.handle({"cmd": "probe"})["ok"])
        self.assertEqual(hub._manager_regs[0xF008], 0)

    def test_a_slot_named_without_a_manager_is_reported_as_none(self):
        from fcapz.rpc import RpcServer

        transport = FakeTransport()
        del transport._manager_regs[0xF000]
        server = RpcServer()
        server._build_transport = lambda req: transport
        reply = server.handle({"cmd": "connect", "chain": 1, "instance": 7})
        self.assertTrue(reply["ok"], reply)
        self.assertIsNone(reply["instance"])
        reply = server.handle({"cmd": "rebind", "instance": 3})
        self.assertIsNone(reply["instance"])
        cores = server.handle({"cmd": "list_cores"})["cores"]
        self.assertIsNone(cores[0]["instance"])

    def test_a_slot_named_on_a_bridge_chain_never_reads_the_manager_block(self):
        # USER4's EJTAG-AXI bridge decodes a 0xF000 read frame as burst write
        # data; reporting the bound slot may send it only the 0x0000 frame.
        from fcapz.rpc import RpcServer

        class _BridgeChain(FakeTransport):
            def __init__(self):
                super().__init__()
                self.chain4_reads: list[int] = []

            def read_reg(self, addr):
                if self._active_chain == 4:
                    self.chain4_reads.append(addr)
                    return 0
                return super().read_reg(addr)

        transport = _BridgeChain()
        server = RpcServer()
        server._build_transport = lambda req: transport
        reply = server.handle({"cmd": "connect", "chain": 4, "instance": 0})
        self.assertTrue(reply["ok"], reply)
        self.assertIsNone(reply["instance"])
        self.assertTrue(transport.chain4_reads)
        self.assertEqual(set(transport.chain4_reads), {0x0000})

    def test_a_failed_slot_check_fails_the_connect(self):
        # The manager read for the report fails: connect raises and closes the
        # transport rather than report a slot nobody confirmed.
        from fcapz.rpc import RpcServer

        transport = FakeTransport()
        del transport._manager_regs[0xF000]
        transport.closed = 0

        def close():
            transport.closed += 1

        transport.close = close
        server = RpcServer()
        server._build_transport = lambda req: transport
        with mock.patch.object(Analyzer, "_behind_manager", side_effect=OSError("lost")):
            with self.assertRaises(OSError):
                server.handle({"cmd": "connect", "chain": 1, "instance": 7})
        self.assertIsNone(server._analyzer)
        self.assertEqual(transport.closed, 1)

    def test_managed_eio_on_another_target_gets_its_own_transport(self):
        """A managed EIO on another board must not borrow the analyzer's
        transport (BUG-238)."""
        for other in ({"backend": "openocd"}, {"host": "10.0.0.2"}, {"port": 3122},
                      {"tap": "xc7a35t"}):
            with self.subTest(other=other):
                server, hub, built = self._server()
                server.handle({"cmd": "connect", "chain": 1})
                server.handle({"cmd": "eio_connect", "chain": 1, "instance": 1, **other})
                self.assertEqual(len(built), 2)
                self.assertFalse(server._eio_shared)
                self.assertEqual(hub._manager_regs[0xF008], 0)  # hub untouched

    def test_managed_eio_on_another_target_keeps_the_session_fields(self):
        """Fields the request leaves out are the session's on the separate
        transport too, as for the comparison (BUG-243)."""
        server, hub, _ = self._server()
        reqs: list = []
        build = server._build_transport

        def recording_build(req):
            reqs.append(dict(req))
            return build(req)

        server._build_transport = recording_build  # type: ignore[method-assign]
        server.handle({"cmd": "connect", "chain": 1, "host": "10.0.0.2", "port": 3122})
        server.handle({"cmd": "eio_connect", "chain": 1, "instance": 1, "tap": "xc7a35t"})
        self.assertEqual(
            {k: reqs[1].get(k) for k in ("host", "port", "tap")},
            {"host": "10.0.0.2", "port": 3122, "tap": "xc7a35t"},
        )

    def test_eio_discover_attaches_a_manager_slot_on_the_session(self):
        """A managed EIO is found in its slot and shares the session's
        transport (BUG-219 on the manager build)."""
        server, hub, built = self._server()
        server.handle({"cmd": "connect", "chain": 1})
        reply = server.handle({"cmd": "eio_discover", "chains": [1]})
        self.assertEqual((reply["chain"], reply["instance"]), (1, 1))
        self.assertEqual(built, [hub])
        self.assertTrue(server._eio_shared)
        self.assertEqual(server._analyzer.instance, 0)  # pinned to its slot

    def test_managed_eio_naming_the_same_target_shares(self):
        server, hub, built = self._server()
        server.handle({"cmd": "connect", "chain": 1, "host": "127.0.0.1"})
        server.handle({"cmd": "eio_connect", "chain": 1, "instance": 1,
                       "backend": "hw_server", "port": 3121, "tap": "xc7a100t"})
        self.assertEqual(built, [hub])
        self.assertTrue(server._eio_shared)


class ManagedDataChainBurstTests(unittest.TestCase):
    """A core manager bursts on its own chain, so behind a transport whose
    two-chain burst targets a separate data chain a managed slot reads through
    the single-chain burst at every sample width."""

    def _capture(self, transport, sample_w):
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=1, posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
            sample_width=sample_w, depth=1024,
        ))
        return analyzer.capture(timeout=0.01)

    def test_managed_slot_bursts_on_its_own_chain_at_every_width(self):
        for sample_w in (8, 24, 32, 64):
            with self.subTest(sample_w=sample_w):
                t = DataChainBurstTransport(sample_w=sample_w, managed=True)
                result = self._capture(t, sample_w)
                self.assertEqual(t.calls, [("sample_burst", 0x0100, 3, sample_w)])
                self.assertEqual(result.samples, [0, 1, 2])

    def test_managed_timestamps_burst_on_its_own_chain(self):
        t = DataChainBurstTransport(sample_w=8, managed=True, timestamp_w=32)
        result = self._capture(t, 8)
        self.assertEqual(
            [c[0] for c in t.calls], ["sample_burst", "ts_burst"]
        )
        self.assertEqual(result.timestamps, [200, 201, 202])
        self.assertEqual(t.on_control_chain, [True, True])

    def test_unmanaged_wide_core_keeps_the_transport_routing(self):
        t = DataChainBurstTransport(sample_w=64, managed=False, timestamp_w=32)
        self._capture(t, 64)
        self.assertEqual(t.on_control_chain, [False, False])

    def test_standalone_axi_monitor_bursts_on_its_own_chain(self):
        t = DataChainBurstTransport(sample_w=152, managed=False, timestamp_w=32)
        t.regs[0x00E8] = 0x414D_0001  # AXI_MON_ID: "AM"
        self._capture(t, 152)
        self.assertEqual([c[0] for c in t.calls], ["sample_burst", "ts_burst"])
        self.assertEqual(t.on_control_chain, [True, True])

    def test_unavailable_managed_burst_reads_the_window_not_the_data_chain(self):
        t = DataChainBurstTransport(sample_w=8, managed=True)
        t.sample_burst_unavailable = True
        result = self._capture(t, 8)
        self.assertEqual(t.calls, [("window", 0x0100, 3)])
        self.assertEqual(result.samples, [0x20, 0x21, 0x22])

    def test_managed_slot_without_burst_reads_the_window(self):
        t = DataChainBurstTransport(sample_w=8, managed=True, slot_caps=0)
        self._capture(t, 8)
        self.assertNotIn("sample_burst", [c[0] for c in t.calls])
        self.assertNotIn("read_block", [c[0] for c in t.calls])

    def test_standalone_ela_keeps_the_data_chain_burst(self):
        t = DataChainBurstTransport(sample_w=8, managed=False, timestamp_w=32)
        result = self._capture(t, 8)
        self.assertEqual(
            [c[0] for c in t.calls], ["read_block", "ts_data_chain"]
        )
        self.assertEqual(result.samples, [0x10, 0x11, 0x12])

    def test_same_chain_transport_keeps_read_block_for_a_managed_slot(self):
        t = DataChainBurstTransport(sample_w=8, managed=True)
        t.burst_on_data_chain = False  # hw_server single-chain burst
        self._capture(t, 8)
        self.assertEqual(t.calls, [("read_block", 0x0100, 3)])


class StorageQualModeTests(unittest.TestCase):
    """stor_qual_mode 1 (match) and 2 (no match) map onto SQ_MODE by core."""

    @staticmethod
    def _sq_core() -> FakeTransport:
        """A core built with STOR_QUAL (FEATURES[4])."""
        transport = FakeTransport()
        transport.regs[0x003C] = int(transport.regs[0x003C]) | (1 << 4)
        return transport

    def _configure(self, caps: int, mode: int, old_sq_mode: int = 0) -> FakeTransport:
        transport = self._sq_core()
        transport.regs[0x00E0] = caps
        transport.regs[0x0030] = old_sq_mode
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(replace(
            AnalyzerTests()._make_cfg(),
            stor_qual_mode=mode, stor_qual_value=0x42, stor_qual_mask=0xFF,
        ))
        return transport

    def test_plus_one_core_takes_eq_and_neq(self):
        caps = 0x3_01FF | (1 << 22)
        self.assertEqual(self._configure(caps, 1).regs[0x0030], 1)  # EQ
        self.assertEqual(self._configure(caps, 2).regs[0x0030], 2)  # NEQ
        regs = self._configure(caps, 1).regs
        self.assertEqual((regs[0x0034], regs[0x0038]), (0x42, 0xFF))

    def test_older_core_maps_no_match_to_raw_neq(self):
        for caps in (0x3_01FF, 0):  # 0 = core older than COMPARE_CAPS
            self.assertEqual(self._configure(caps, 2).regs[0x0030], 1)

    def test_a_core_without_the_qualifier_refuses_before_writing(self):
        # SQ_MODE is not decoded there: the capture would store every sample
        # while the caller believes it was filtered.
        for mode in (1, 2):
            with self.subTest(mode=mode):
                transport = FakeTransport()
                transport.regs[0x00E0] = 0x3_01FF | (1 << 22)
                analyzer = Analyzer(transport)
                analyzer.connect()
                before = dict(transport.regs)
                with self.assertRaisesRegex(ValueError, "STOR_QUAL=0"):
                    analyzer.configure(
                        replace(AnalyzerTests()._make_cfg(), stor_qual_mode=mode)
                    )
                self.assertEqual(transport.regs, before)

    def test_older_core_rejects_match_before_writing(self):
        transport = self._sq_core()
        analyzer = Analyzer(transport)
        analyzer.connect()
        before = dict(transport.regs)
        with self.assertRaisesRegex(ValueError, "bit 22"):
            analyzer.configure(replace(AnalyzerTests()._make_cfg(), stor_qual_mode=1))
        self.assertEqual(transport.regs, before)

    def test_mode_zero_turns_off_an_earlier_qualifier(self):
        regs = self._configure(0x3_01FF | (1 << 22), 0, old_sq_mode=2).regs
        self.assertEqual(regs[0x0030], 0)

    def test_out_of_range_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            self._configure(0x3_01FF | (1 << 22), 3)


class RunLengthTransport(FakeTransport):
    """An ELA built with RLE_W: run counts on the timestamp DATA window
    (read while RLE_CTRL[1] is set) and, optionally, a run-length burst."""

    DEPTH = 1024

    def __init__(self, *, rle_w=8, timestamp_w=0, counts=(2, 0, 5, 0), burst=False):
        super().__init__()
        self.regs[0x00CC] = rle_w
        self.regs[0x00C4] = timestamp_w
        self.regs[0x00E0] = 0x3_01FF | (1 << 19) | (1 << 22)
        self.regs[0x001C] = len(counts)  # CAPTURE_LEN
        self.counts = list(counts)
        self.ctrl_writes: list[int] = []
        self.burst_calls: list[tuple[int, int]] = []
        if burst:
            self.read_run_length_block = self._run_length_burst

    def _run_length_burst(self, n_entries, lane_width, *, on_control_chain=False):
        self.burst_calls.append((n_entries, lane_width))
        self.on_control_chain = on_control_chain
        return self.counts[:n_entries]

    def write_reg(self, addr, value):
        if addr == 0x00A8:
            self.ctrl_writes.append(value)
        super().write_reg(addr, value)

    def read_block(self, addr, words):
        if addr == 0x0100:
            return self.data[:words]
        lane_w = self.regs[0x00C4] or self.regs[0x00CC]
        if addr == 0x0100 + self.DEPTH * 4 and self.regs.get(0x00A8, 0) & 2:
            out: list[int] = []
            for count in self.counts:
                out += [count] + [0] * ((lane_w + 31) // 32 - 1)
            return out[:words]
        return [0] * words


class RunLengthTests(unittest.TestCase):
    """Run-length capture: configure checks, count readout, exports."""

    def _cfg(self, **kw) -> CaptureConfig:
        return replace(AnalyzerTests()._make_cfg(), **kw)

    def _capture(self, transport, **kw):
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._cfg(rle=True, **kw))
        analyzer.arm()
        return analyzer, analyzer.capture(timeout=0.01)

    def test_configure_writes_enable_on_rle_cores_only(self):
        transport = RunLengthTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._cfg(rle=True))
        analyzer.configure(self._cfg())
        self.assertEqual(transport.ctrl_writes, [1, 0])

        plain = RunLengthTransport(rle_w=0)
        analyzer = Analyzer(plain)
        analyzer.connect()
        analyzer.configure(self._cfg())
        self.assertEqual(plain.ctrl_writes, [])

    def test_rejected_configs_write_nothing(self):
        cases = (
            (RunLengthTransport(rle_w=0), {}, "RLE_W=0"),
            (RunLengthTransport(), {"decimation": 3}, "decimation"),
            (RunLengthTransport(), {"stor_qual_mode": 2}, "storage qualification"),
        )
        for transport, kw, msg in cases:
            analyzer = Analyzer(transport)
            analyzer.connect()
            before = dict(transport.regs)
            with self.assertRaisesRegex(ValueError, msg):
                analyzer.configure(self._cfg(rle=True, **kw))
            self.assertEqual(transport.regs, before)

    def test_post_clocks_is_written_and_clamped_to_the_register(self):
        transport = RunLengthTransport(rle_w=8)
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._cfg(rle=True, post_clocks=20))
        self.assertEqual(transport.regs[0x0090], 20)
        # DEPTH 1024: LEN_W 11, + RLE_W 8 = 19 bits.
        analyzer.configure(self._cfg(rle=True, post_clocks=1 << 40))
        self.assertEqual(transport.regs[0x0090], (1 << 19) - 1)
        # A plain capture clears a limit left by an earlier one.
        analyzer.configure(self._cfg())
        self.assertEqual(transport.regs[0x0090], 0)

        wide = RunLengthTransport(rle_w=16)
        analyzer = Analyzer(wide)
        analyzer.connect()
        analyzer.configure(self._cfg(rle=True, post_clocks=1 << 40))
        self.assertEqual(wide.regs[0x0090], (1 << 27) - 1)

        plain = RunLengthTransport(rle_w=0)
        analyzer = Analyzer(plain)
        analyzer.connect()
        analyzer.configure(self._cfg())
        self.assertNotIn(0x0090, plain.regs)

    def test_post_clocks_needs_rle(self):
        for kw, msg in (({"post_clocks": 5}, "needs run-length"),
                        ({"rle": True, "post_clocks": -1}, ">= 0")):
            transport = RunLengthTransport()
            analyzer = Analyzer(transport)
            analyzer.connect()
            before = dict(transport.regs)
            with self.assertRaisesRegex(ValueError, msg):
                analyzer.configure(self._cfg(**kw))
            self.assertEqual(transport.regs, before)

    def test_window_readout_sets_and_restores_the_count_select(self):
        transport = RunLengthTransport()
        _, result = self._capture(transport)
        self.assertEqual(result.samples, [1, 2, 3, 4])
        self.assertEqual(result.run_lengths, [3, 1, 6, 1])
        # enable on configure, then counts on the window and back.
        self.assertEqual(transport.ctrl_writes, [1, 3, 1])

    def test_window_counts_are_masked_and_take_the_low_lane_word(self):
        transport = RunLengthTransport(rle_w=2, timestamp_w=48, counts=(7, 1, 0, 2))
        _, result = self._capture(transport)
        self.assertEqual(result.run_lengths, [4, 2, 1, 3])

    def test_burst_reads_the_lane_width_and_masks_to_rle_w(self):
        transport = RunLengthTransport(timestamp_w=32, counts=(0x1FF, 0, 1, 0), burst=True)
        _, result = self._capture(transport)
        self.assertEqual(transport.burst_calls, [(4, 32)])  # the timestamp lane
        self.assertEqual(result.run_lengths, [0x100, 1, 2, 1])
        self.assertEqual(transport.ctrl_writes, [1])  # no window read

        transport = RunLengthTransport(rle_w=12, burst=True)
        self._capture(transport)
        self.assertEqual(transport.burst_calls, [(4, 12)])  # the counts' own lane

    def test_managed_slot_bursts_its_counts_on_its_own_chain(self):
        """Behind a transport whose two-chain burst misses a core manager's
        slot (the USB-Blaster), the counts burst on the control chain."""
        for data_chain in (False, True):
            with self.subTest(data_chain=data_chain):
                transport = RunLengthTransport(burst=True)
                transport.burst_on_data_chain = data_chain
                _, result = self._capture(transport)
                self.assertEqual(transport.burst_calls, [(4, 8)])
                self.assertEqual(transport.on_control_chain, data_chain)
                self.assertEqual(result.run_lengths, [3, 1, 6, 1])
                self.assertEqual(transport.ctrl_writes, [1])  # no window read

    def test_unavailable_burst_falls_back_to_the_window(self):
        transport = RunLengthTransport(burst=True)

        def unavailable(n_entries, lane_width):
            raise BurstUnavailableError("burst readout is off")

        transport.read_run_length_block = unavailable
        _, result = self._capture(transport)
        self.assertEqual(result.run_lengths, [3, 1, 6, 1])

    def test_plain_capture_on_an_rle_core_has_no_run_lengths(self):
        transport = RunLengthTransport(burst=True)
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(self._cfg())
        analyzer.arm()
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(result.run_lengths, [])
        self.assertEqual(transport.burst_calls, [])

    def test_entries_place_at_their_start_clock(self):
        result = CaptureResult(
            config=self._cfg(rle=True), samples=[1, 2, 3], run_lengths=[3, 1, 2]
        )
        self.assertEqual(entry_start_clocks(result), [0, 3, 4])
        self.assertEqual(vcd_simulation_times(result), [0, 3, 4])
        self.assertEqual(expand_run_lengths(result), [1, 1, 1, 2, 3, 3])
        with self.assertRaises(ValueError):
            expand_run_lengths(result, max_samples=5)
        plain = CaptureResult(config=self._cfg(), samples=[5, 6])
        self.assertEqual(vcd_simulation_times(plain), [0, 1])
        self.assertEqual(expand_run_lengths(plain), [5, 6])

    def test_vcd_keeps_the_last_run_length(self):
        analyzer = Analyzer(RunLengthTransport())
        cfg = self._cfg(rle=True)
        one = CaptureResult(config=cfg, samples=[1, 2], run_lengths=[2, 10])
        self.assertTrue(analyzer.export_vcd_text(one).endswith("#2\nb00000010 s\n#12\n"))
        segments = [
            CaptureResult(config=cfg, samples=[1, 2], run_lengths=[2, 10], segment=0),
            CaptureResult(config=cfg, samples=[3], run_lengths=[5], segment=1),
        ]
        text = analyzer.export_vcd_text_segments(segments)
        # Segment 1 starts where segment 0's last run ends, and the dump ends
        # where segment 1's run does.
        self.assertIn("#12\nb1 t\n", text)
        self.assertTrue(text.endswith("#17\n"))

    def test_exports_carry_the_run_lengths(self):
        analyzer = Analyzer(RunLengthTransport())
        result = CaptureResult(
            config=self._cfg(rle=True), samples=[1, 2], run_lengths=[4, 1]
        )
        self.assertEqual(
            analyzer.export_csv_text(result), "index,value,run_length\n0,1,4\n1,2,1\n"
        )
        self.assertEqual(
            analyzer.export_json(result)["run_lengths"],
            [{"index": 0, "value": 4}, {"index": 1, "value": 1}],
        )
        self.assertIn("#4\n", analyzer.export_vcd_text(result))
        result.timestamps = [10, 14]
        self.assertEqual(
            analyzer.export_csv_text(result),
            "index,value,timestamp,run_length\n0,1,10,4\n1,2,14,1\n",
        )

    def test_probe_reports_the_run_count_width(self):
        analyzer = Analyzer(RunLengthTransport(rle_w=16))
        analyzer.connect()
        self.assertEqual(analyzer.probe()["rle_width"], 16)
        analyzer = Analyzer(RunLengthTransport(rle_w=0))
        analyzer.connect()
        self.assertEqual(analyzer.probe()["rle_width"], 0)


class SequencerTests(unittest.TestCase):
    """Tests for trigger sequencer register writes via configure()."""

    def test_two_stage_sequence_writes_registers(self):
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()

        stage0 = SequencerStage(
            cmp_mode_a=0,     # EQ
            cmp_mode_b=1,     # NEQ
            combine=2,        # AND
            next_state=1,
            is_final=False,
            count_target=3,
            value_a=0x55,
            mask_a=0xFF,
            value_b=0xAA,
            mask_b=0xF0,
        )
        stage1 = SequencerStage(
            cmp_mode_a=6,     # RISING
            cmp_mode_b=0,
            combine=0,        # A_only
            next_state=0,
            is_final=True,
            count_target=1,
            value_a=0x80,
            mask_a=0x80,
            value_b=0,
            mask_b=0xFFFFFFFF,
        )

        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            sequence=[stage0, stage1],
        )
        analyzer.configure(cfg)

        regs = transport.regs

        # Stage 0: SEQ_BASE=0x0040, stride=20
        # SEQ_CFG = cmp_a(0) | cmp_b(1)<<4 | combine(2)<<8
        #         | next(1)<<10 | final(0)<<12 | count(3)<<16
        expected_cfg0 = (
            (0 & 0xF) | ((1 & 0xF) << 4) | ((2 & 0x3) << 8)
            | ((1 & 0x3) << 10) | (0 << 12) | (3 << 16)
        )
        self.assertEqual(regs[0x0040], expected_cfg0)
        self.assertEqual(regs[0x0044], 0x55)      # value_a
        self.assertEqual(regs[0x0048], 0xFF)       # mask_a
        self.assertEqual(regs[0x004C], 0xAA)       # value_b
        self.assertEqual(regs[0x0050], 0xF0)       # mask_b

        # Stage 1: base = 0x0040 + 20 = 0x0054
        expected_cfg1 = (
            (6 & 0xF) | ((0 & 0xF) << 4) | ((0 & 0x3) << 8)
            | ((0 & 0x3) << 10) | (1 << 12) | (1 << 16)
        )
        self.assertEqual(regs[0x0054], expected_cfg1)
        self.assertEqual(regs[0x0058], 0x80)       # value_a
        self.assertEqual(regs[0x005C], 0x80)       # mask_a
        self.assertEqual(regs[0x0060], 0)          # value_b
        self.assertEqual(regs[0x0064], 0xFFFFFFFF) # mask_b

    def test_relational_sequence_mode_requires_compare_capability(self):
        transport = FakeTransport()
        transport.regs[0x00E0] = 0x1C3
        analyzer = Analyzer(transport)
        analyzer.connect()

        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            sequence=[
                SequencerStage(
                    cmp_mode_a=3,
                    combine=0,
                    is_final=True,
                    count_target=1,
                    value_a=0x80,
                    mask_a=0xFF,
                ),
            ],
        )
        with self.assertRaisesRegex(ValueError, "REL_COMPARE=1"):
            analyzer.configure(cfg)

    def test_all_relational_sequence_modes_require_compare_capability(self):
        for mode in (2, 3, 4, 5):
            with self.subTest(mode=mode):
                transport = FakeTransport()
                transport.regs[0x00E0] = 0x1C3
                analyzer = Analyzer(transport)
                analyzer.connect()
                cfg = CaptureConfig(
                    pretrigger=1,
                    posttrigger=2,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    sample_width=8,
                    depth=1024,
                    sequence=[
                        SequencerStage(
                            cmp_mode_a=mode,
                            combine=0,
                            is_final=True,
                            count_target=1,
                            value_a=0x80,
                            mask_a=0xFF,
                        ),
                    ],
                )

                with self.assertRaisesRegex(ValueError, "REL_COMPARE=1"):
                    analyzer.configure(cfg)
                self.assertNotIn(0x0040, transport.regs)

    def test_relational_sequence_modes_allowed_when_compare_capability_present(self):
        for mode in (2, 3, 4, 5):
            with self.subTest(mode=mode):
                transport = FakeTransport()
                transport.regs[0x00E0] = 0x3_01FF
                analyzer = Analyzer(transport)
                analyzer.connect()
                cfg = CaptureConfig(
                    pretrigger=1,
                    posttrigger=2,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    sample_width=8,
                    depth=1024,
                    sequence=[
                        SequencerStage(
                            cmp_mode_a=mode,
                            combine=0,
                            is_final=True,
                            count_target=1,
                            value_a=0x80,
                            mask_a=0xFF,
                        ),
                    ],
                )

                analyzer.configure(cfg)
                self.assertEqual(transport.regs[0x0040] & 0xF, mode)

    def test_b_combine_requires_dual_compare_capability(self):
        transport = FakeTransport()
        transport.regs[0x00E0] = 0x2_01C3
        analyzer = Analyzer(transport)
        analyzer.connect()

        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            sequence=[
                SequencerStage(
                    cmp_mode_a=0,
                    cmp_mode_b=1,
                    combine=2,
                    is_final=True,
                    count_target=1,
                    value_a=0x80,
                    mask_a=0xFF,
                    value_b=0x40,
                    mask_b=0xFF,
                ),
            ],
        )
        with self.assertRaisesRegex(ValueError, "DUAL_COMPARE=0"):
            analyzer.configure(cfg)

    def test_probe_sel_written(self):
        transport = FakeTransport()
        transport.regs[0x00D0] = 32  # PROBE_MUX_W: four 8-bit slices
        analyzer = Analyzer(transport)
        analyzer.connect()

        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            probe_sel=3,
        )
        analyzer.configure(cfg)
        self.assertEqual(transport.regs[0x00AC], 3)

    def test_options_the_core_lacks_are_refused_before_any_write(self):
        # FEATURES 0x00010101: one stage, no DECIM_EN or EXT_TRIG_EN, and
        # PROBE_MUX_W reads 0, like fcapz_ela_tiny or a default fcapz_ela.
        stage = SequencerStage(
            cmp_mode_a=0, cmp_mode_b=0, combine=0, next_state=0,
            is_final=True, count_target=1,
            value_a=0x55, mask_a=0xFF, value_b=0, mask_b=0,
        )
        cases = (
            ({"decimation": 7}, "DECIM_EN=0"),
            ({"ext_trigger_mode": 1}, "EXT_TRIG_EN=0"),
            ({"probe_sel": 1}, "PROBE_MUX_W=0"),
            ({"sequence": [stage]}, "TRIG_STAGES=1"),
        )
        class RecordingTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self.writes: list[tuple[int, int]] = []

            def write_reg(self, addr: int, value: int) -> None:
                if addr < 0xF000:  # ELA registers, not the manager's
                    self.writes.append((addr, value))
                super().write_reg(addr, value)

        for options, message in cases:
            with self.subTest(options=options):
                transport = RecordingTransport()
                transport.regs[0x003C] = 0x00010101
                analyzer = Analyzer(transport)
                analyzer.connect()
                transport.writes.clear()
                cfg = CaptureConfig(
                    pretrigger=1,
                    posttrigger=2,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0),
                    sample_width=8,
                    depth=1024,
                    **options,
                )
                with self.assertRaisesRegex(ValueError, message):
                    analyzer.configure(cfg)
                self.assertEqual(transport.writes, [])

    def test_probe_reports_probe_mux_w(self):
        transport = FakeTransport()
        transport.regs[0x00D0] = 32  # PROBE_MUX_W
        analyzer = Analyzer(transport)
        analyzer.connect()
        info = analyzer.probe()
        self.assertEqual(info["probe_mux_w"], 32)

    def test_probe_reports_trig_stages(self):
        """FEATURES[3:0] is exposed as trig_stages for GUI / tooling."""
        transport = FakeTransport()
        transport.regs[0x003C] = (transport.regs[0x003C] & ~0xF) | 7
        analyzer = Analyzer(transport)
        analyzer.connect()
        self.assertEqual(analyzer.probe()["trig_stages"], 7)

    def test_probe_decodes_version_fields(self):
        """probe() splits VERSION into 8-bit major, 8-bit minor, 16-bit core_id."""
        transport = FakeTransport()
        # Set major=0x12, minor=0x34, core_id="LA"=0x4C41 → 0x12344C41
        transport._chain_regs[1][0x0000] = 0x1234_4C41
        analyzer = Analyzer(transport)
        analyzer.connect()
        info = analyzer.probe()
        self.assertEqual(info["version_major"], 0x12)
        self.assertEqual(info["version_minor"], 0x34)
        self.assertEqual(info["core_id"], 0x4C41)

    def test_probe_rejects_wrong_core_id(self):
        """probe() raises RuntimeError if VERSION[15:0] is not 'LA'."""
        transport = FakeTransport()
        # Wrong magic: keep major/minor but corrupt core_id
        transport._chain_regs[1][0x0000] = 0x0002_DEAD
        analyzer = Analyzer(transport)
        analyzer.connect()
        with self.assertRaisesRegex(RuntimeError, "core identity"):
            analyzer.probe()

    def test_probe_optional_none_when_no_ela(self):
        """probe_optional() returns None when USER1 is not an fcapz ELA."""
        transport = FakeTransport()
        transport._chain_regs[1][0x0000] = 0x0002_DEAD
        analyzer = Analyzer(transport)
        analyzer.connect()
        self.assertIsNone(analyzer.probe_optional())

    def test_probe_optional_matches_probe_when_ela_present(self):
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        opt = analyzer.probe_optional()
        self.assertIsNotNone(opt)
        self.assertEqual(opt, analyzer.probe())

    def test_probe_rejects_zero_version(self):
        """probe() raises RuntimeError if VERSION reads as 0 (unprogrammed FPGA)."""
        transport = FakeTransport()
        transport._chain_regs[1][0x0000] = 0x0000_0000
        analyzer = Analyzer(transport)
        analyzer.connect()
        with self.assertRaisesRegex(RuntimeError, "core identity"):
            analyzer.probe()

    def test_probe_matches_canonical_version(self):
        """probe() returns the major/minor from fcapz.__version__.

        This is the regression guard for option-B drift: if VERSION is
        bumped but tools/sync_version.py was not re-run, the RTL header
        and the Python __version__ will disagree, the FakeTransport's
        expected_ela_version_reg() will return one value, and the test
        will tell you exactly which two sources are out of step.
        """
        major, minor, _patch = _version_tuple()
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        info = analyzer.probe()
        self.assertEqual(info["version_major"], major)
        self.assertEqual(info["version_minor"], minor)
        self.assertEqual(info["core_id"], ELA_CORE_ID)

    def test_trigger_delay_written(self):
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            trigger_delay=42,
        )
        analyzer.configure(cfg)
        self.assertEqual(transport.regs[0x00D4], 42)

    def test_delay_and_holdoff_refused_by_core_without_them(self):
        """A core that drops TRIG_DELAY/TRIG_HOLDOFF (fcapz_ela_tiny) reads
        them back as 0: a nonzero setting is refused, not silently lost."""

        class NoDelayTransport(FakeTransport):
            def write_reg(self, addr: int, value: int) -> None:
                if addr in (0x00D4, 0x00DC):
                    value = 0
                super().write_reg(addr, value)

        for field in ("trigger_delay", "trigger_holdoff"):
            with self.subTest(field=field):
                analyzer = Analyzer(NoDelayTransport())
                analyzer.connect()
                cfg = CaptureConfig(
                    pretrigger=1,
                    posttrigger=2,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    sample_width=8,
                    depth=1024,
                    **{field: 5},
                )
                with self.assertRaisesRegex(ValueError, f"{field}=5 not supported"):
                    analyzer.configure(cfg)
                # Zero is what the core does: still accepted.
                analyzer.configure(replace(cfg, **{field: 0}))

    def test_delay_readback_uses_the_stable_read(self):
        """A transport whose first read after a write is stale overrides
        read_reg_stable; the delay/holdoff check must go through it."""

        class StaleFirstReadTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self._stale: set[int] = set()

            def write_reg(self, addr: int, value: int) -> None:
                super().write_reg(addr, value)
                self._stale.add(addr)

            def read_reg(self, addr: int) -> int:
                if addr in self._stale:
                    self._stale.discard(addr)
                    return 0
                return super().read_reg(addr)

            def read_reg_stable(self, addr: int) -> int:
                self.read_reg(addr)
                return self.read_reg(addr)

        analyzer = Analyzer(StaleFirstReadTransport())
        analyzer.connect()
        analyzer.configure(
            CaptureConfig(
                pretrigger=1,
                posttrigger=2,
                trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                sample_width=8,
                depth=1024,
                trigger_delay=5,
                trigger_holdoff=3,
            )
        )

    def test_delay_cleared_by_a_slot_reset_raises_manager_reset(self):
        """A slot reset between the TRIG_DELAY write and its readback also
        reads 0: that is the reset, not a core without the register."""
        from fcapz.analyzer import _SlotState
        from fcapz.transport import ManagerResetError

        class ClearedTransport(FakeTransport):
            def write_reg(self, addr: int, value: int) -> None:
                super().write_reg(addr, 0 if addr == 0x00D4 else value)

        analyzer = Analyzer(ClearedTransport())
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            trigger_delay=5,
        )
        states = [_SlotState(0, 2, 7, None), _SlotState(0, 4, 7, None)]
        with mock.patch.object(analyzer, "_slot_state", side_effect=states):
            with self.assertRaises(ManagerResetError):
                analyzer.configure(cfg)

    def test_trigger_holdoff_and_startup_arm_written(self):
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            startup_arm=True,
            trigger_holdoff=17,
        )
        analyzer.configure(cfg)
        self.assertEqual(transport.regs[0x00D8], 1)
        self.assertEqual(transport.regs[0x00DC], 17)

    def test_trigger_delay_default_zero_written(self):
        transport = FakeTransport()
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
        )
        analyzer.configure(cfg)
        # Even when not specified, the register is unconditionally written
        # to 0 so a previous run cannot leak in.
        self.assertEqual(transport.regs.get(0x00D4, None), 0)
        self.assertEqual(transport.regs.get(0x00D8, None), 0)
        self.assertEqual(transport.regs.get(0x00DC, None), 0)

    def test_trigger_delay_out_of_range_rejected(self):
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        for bad in (-1, 0x10000, 0x7FFFFFFF):
            cfg = CaptureConfig(
                pretrigger=1,
                posttrigger=2,
                trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                sample_width=8,
                depth=1024,
                trigger_delay=bad,
            )
            with self.assertRaises(ValueError):
                analyzer.configure(cfg)

    def test_trigger_holdoff_out_of_range_rejected(self):
        analyzer = Analyzer(FakeTransport())
        analyzer.connect()
        for bad in (-1, 0x10000, 0x7FFFFFFF):
            cfg = CaptureConfig(
                pretrigger=1,
                posttrigger=2,
                trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                sample_width=8,
                depth=1024,
                trigger_holdoff=bad,
            )
            with self.assertRaises(ValueError):
                analyzer.configure(cfg)


class FakeVioTransport(Transport):
    """Fake transport simulating a fcapz_eio with IN_W=8, OUT_W=8."""

    def __init__(self, probe_in: int = 0xAB):
        self._probe_in = probe_in
        self._active_chain: int = 1
        self.connect_chain: int | None = None
        self.regs = {
            # VERSION computed from canonical fcapz.__version__ so this
            # fake stays in sync when VERSION is bumped.
            0x0000: _expected_eio_version_reg(),
            0x0004: 8,   # IN_W
            0x0008: 8,   # OUT_W
            0x0010: probe_in & 0xFF,  # IN[0]
        }

    def connect(self) -> None:
        self.connect_chain = self._active_chain
        return None

    def close(self) -> None:
        return None

    def select_chain(self, chain: int) -> None:
        self._active_chain = chain

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        return bits

    def read_reg(self, addr: int) -> int:
        return self.regs.get(addr, 0)

    def write_reg(self, addr: int, value: int) -> None:
        self.regs[addr] = value

    def read_block(self, addr: int, words: int):
        return [0] * words


class FakeDiscoveryTransport(Transport):
    """EIO present only at one (chain, base); every other read is non-EIO."""

    def __init__(self, *, eio_chain: int, eio_base: int, ir_table: dict[int, int]):
        self._active_chain = 1
        self.eio_chain = eio_chain
        self.eio_base = eio_base
        self.ir_table = dict(ir_table)

    def connect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def select_chain(self, chain: int) -> None:
        if chain not in self.ir_table:
            raise ValueError(f"chain {chain} not in ir_table")
        self._active_chain = chain

    def read_reg(self, addr: int) -> int:
        if self._active_chain == self.eio_chain and addr == self.eio_base:
            return _expected_eio_version_reg()  # VERSION with 'IO' magic
        if addr == (self.eio_base | 0x0004):
            return 2  # IN_W
        if addr == (self.eio_base | 0x0008):
            return 6  # OUT_W
        if self._active_chain == self.eio_chain and self.eio_base <= addr < self.eio_base + 0x0100:
            return 0  # an EIO reads 0 at addresses it does not decode
        return 0x00004C41  # ELA 'LA' magic elsewhere — not EIO

    def write_reg(self, addr: int, value: int) -> None:
        return None

    def read_block(self, addr: int, words: int):
        return [0] * words


class DiscoverEioTests(unittest.TestCase):
    def test_discovers_shared_chain_location(self):
        """Finds EIO muxed at chain 1 / base 0x8000 (Gowin shape)."""
        t = FakeDiscoveryTransport(eio_chain=1, eio_base=0x8000, ir_table={1: 0x42, 2: 0x43})
        eio = discover_eio(t, chains=(1, 2))
        self.assertIsNotNone(eio)
        self.assertEqual(eio.bscan_chain, 1)
        self.assertEqual(eio._base_addr, 0x8000)
        self.assertEqual((eio.in_w, eio.out_w), (2, 6))

    def test_discovers_standalone_chain(self):
        """Finds a standalone EIO on a non-default chain at base 0."""
        t = FakeDiscoveryTransport(eio_chain=3, eio_base=0x0000, ir_table={1: 1, 2: 2, 3: 3, 4: 4})
        eio = discover_eio(t, chains=(1, 2, 3, 4))
        self.assertIsNotNone(eio)
        self.assertEqual(eio.bscan_chain, 3)

    def test_returns_none_when_no_eio(self):
        """No EIO anywhere -> None (e.g. EIO_EN=0 bitstream)."""
        t = FakeDiscoveryTransport(eio_chain=9, eio_base=0x0, ir_table={1: 1, 2: 2})
        self.assertIsNone(discover_eio(t, chains=(1, 2)))

    def test_default_chains_follow_the_ir_table(self):
        t = FakeDiscoveryTransport(eio_chain=3, eio_base=0x0, ir_table={4: 4, 1: 1, 3: 3})
        self.assertEqual(default_eio_chains(t), [1, 3, 4])

    def test_rpc_eio_discover_without_an_ir_table_scans_the_instances(self):
        """The DE25 shape: Quartus virtual JTAG has no IR table and the EIO is
        instance 3 (BUG-219)."""
        from fcapz.rpc import RpcServer

        class VirtualJtag(FakeDiscoveryTransport):
            def select_chain(self, chain):
                self._active_chain = chain

        t = VirtualJtag(eio_chain=3, eio_base=0x0, ir_table={})
        server = RpcServer()
        server._analyzer = Analyzer(FakeTransport())  # an ELA session is open
        server._build_transport = lambda req: t  # type: ignore[method-assign]
        reply = server.handle({"cmd": "eio_discover", "backend": "usb_blaster"})
        self.assertEqual(reply["chain"], 3)

    def _session_server(self, t, target):
        """An RPC session on *t*, opened with the target fields *target*;
        every transport the server builds after is recorded."""
        from fcapz.rpc import RpcServer

        server = RpcServer()
        server._analyzer = Analyzer(t)
        server._analyzer_target = dict(target)
        built: list = []

        def build(req):
            built.append(dict(req))
            return t

        server._build_transport = build  # type: ignore[method-assign]
        return server, built

    def test_rpc_eio_discover_attaches_a_standalone_eio_on_the_session(self):
        """A bare request on a USB-Blaster session is that board: a standalone
        EIO found there is attached through the session's transport, and no
        hw_server transport is opened (BUG-247)."""
        t = FakeDiscoveryTransport(eio_chain=3, eio_base=0x0, ir_table={1: 1, 2: 2, 3: 3})
        server, built = self._session_server(
            t, {"backend": "usb_blaster", "hardware": "USB-Blaster [USB-0]"})
        reply = server.handle({"cmd": "eio_discover"})
        self.assertEqual((reply["chain"], reply["base_addr"]), (3, 0))
        self.assertIsNone(reply["instance"])
        self.assertEqual(built, [])
        self.assertTrue(server._eio_shared)
        self.assertIs(server._eio._t, t)  # noqa: SLF001

    def test_rpc_eio_discover_on_the_session_board_reports_no_eio(self):
        t = FakeDiscoveryTransport(eio_chain=9, eio_base=0x0, ir_table={1: 1, 2: 2})
        server, built = self._session_server(t, {"host": "10.0.0.2"})
        with self.assertRaisesRegex(RuntimeError, "no EIO"):
            server.handle({"cmd": "eio_discover"})
        self.assertEqual(built, [])

    def test_rpc_eio_discover_on_another_board_keeps_the_session_fields(self):
        """Fields the request leaves out are the session's (BUG-247)."""
        t = FakeDiscoveryTransport(eio_chain=3, eio_base=0x0, ir_table={1: 1, 2: 2, 3: 3})
        server, built = self._session_server(t, {"host": "10.0.0.2", "port": 3122})
        reply = server.handle({"cmd": "eio_discover", "tap": "xc7a35t"})
        self.assertEqual(reply["chain"], 3)
        self.assertEqual(
            {k: built[0].get(k) for k in ("host", "port", "tap")},
            {"host": "10.0.0.2", "port": 3122, "tap": "xc7a35t"},
        )
        self.assertFalse(server._eio_shared)

    def test_default_chains_without_an_ir_table_stop_below_the_bridges(self):
        """Intel virtual JTAG: ELA/EIO instances 1-3, never the bridges on 4/5."""
        self.assertEqual(default_eio_chains(object()), [1, 2, 3])
        t = FakeDiscoveryTransport(eio_chain=3, eio_base=0x0, ir_table={})
        self.assertEqual(default_eio_chains(t), [1, 2, 3])


class EioControllerTests(unittest.TestCase):
    def _make_eio(self, probe_in: int = 0xAB) -> EioController:
        eio = EioController(FakeVioTransport(probe_in))
        eio.connect()
        return eio

    def test_connect_reads_widths(self):
        eio = self._make_eio()
        self.assertEqual(eio.in_w, 8)
        self.assertEqual(eio.out_w, 8)

    def test_read_inputs(self):
        eio = self._make_eio(probe_in=0xAB)
        self.assertEqual(eio.read_inputs(), 0xAB)

    def test_write_and_read_outputs(self):
        eio = self._make_eio()
        eio.write_outputs(0x42)
        self.assertEqual(eio.read_outputs(), 0x42)

    def test_write_outputs_masked(self):
        eio = self._make_eio()
        eio.write_outputs(0x1FF)   # 9 bits but OUT_W=8
        self.assertEqual(eio.read_outputs(), 0xFF)

    def test_set_bit_and_get_bit(self):
        eio = self._make_eio(probe_in=0b0101_1010)
        # Output bit manipulation
        eio.write_outputs(0x00)
        eio.set_bit(3, 1)
        self.assertEqual(eio.read_outputs(), 0x08)
        eio.set_bit(3, 0)
        self.assertEqual(eio.read_outputs(), 0x00)
        # Input bit read
        self.assertEqual(eio.get_bit(1), 1)   # 0b...1010 bit1=1
        self.assertEqual(eio.get_bit(2), 0)   # bit2=0

    def test_bad_id_raises(self):
        """Wrong VERSION[15:0] magic must be rejected."""
        transport = FakeVioTransport()
        transport.regs[0x0000] = 0xDEAD_BEEF  # core_id=0xBEEF, not 0x494F
        eio = EioController(transport)
        with self.assertRaisesRegex(RuntimeError, "core identity"):
            eio.connect()

    def test_zero_version_rejected(self):
        """Unprogrammed FPGA reads zeros — must be rejected, not accepted."""
        transport = FakeVioTransport()
        transport.regs[0x0000] = 0x0000_0000
        eio = EioController(transport)
        with self.assertRaisesRegex(RuntimeError, "core identity"):
            eio.connect()

    def test_connect_decodes_version_fields(self):
        """connect() exposes version_major / version_minor / core_id from VERSION."""
        major, minor, _patch = _version_tuple()
        eio = self._make_eio()
        self.assertEqual(eio.version_major, major)
        self.assertEqual(eio.version_minor, minor)
        self.assertEqual(eio.core_id, EIO_CORE_ID)

    def test_repr(self):
        eio = self._make_eio()
        self.assertIn("in_w=8", repr(eio))

    def test_base_addr_offsets_every_register_access(self):
        """EIO muxed on ELA's chain (base_addr=0x8000) routes reads/writes via bit 15."""
        t = FakeVioTransport()
        # Seed VERSION and widths at the EIO's OWN view (0x0000-base) so the
        # fake transport responds even without the mux; then assert the
        # transport saw 0x8000-OR'd addresses on the wire.
        eio = EioController(t, chain=1, base_addr=0x8000)
        # Trace reads so we can assert every address had bit 15 set.
        seen_reads: list[int] = []
        orig_read = t.read_reg
        def traced_read(addr: int) -> int:
            seen_reads.append(addr)
            # Respond as if bit 15 were stripped (the on-chip regbus_mux does this).
            return orig_read(addr & 0x7FFF)
        t.read_reg = traced_read  # type: ignore[method-assign]

        seen_writes: list[int] = []
        orig_write = t.write_reg
        def traced_write(addr: int, value: int) -> None:
            seen_writes.append(addr)
            orig_write(addr & 0x7FFF, value)
        t.write_reg = traced_write  # type: ignore[method-assign]

        eio.connect()
        eio.read_inputs()
        eio.write_outputs(0xAB)

        self.assertTrue(seen_reads, "no reads observed")
        self.assertTrue(seen_writes, "no writes observed")
        for addr in seen_reads + seen_writes:
            self.assertTrue(
                addr & 0x8000,
                f"address 0x{addr:04X} is missing base_addr bit 15",
            )

    def test_base_addr_default_zero_keeps_backward_compat(self):
        """Without base_addr, addresses remain the core's native 0x0000-based map."""
        t = FakeVioTransport()
        eio = EioController(t, chain=3)
        seen_reads: list[int] = []
        orig_read = t.read_reg
        def traced_read(addr: int) -> int:
            seen_reads.append(addr)
            return orig_read(addr)
        t.read_reg = traced_read  # type: ignore[method-assign]
        eio.connect()
        # 0xF000 is the core-manager identity check, not an EIO register.
        for addr in (a for a in seen_reads if a != 0xF000):
            self.assertFalse(addr & 0x8000, f"unexpected bit 15 on 0x{addr:04X}")

    def test_attach_restores_default_chain(self):
        """attach() must not leave the transport on the EIO USER chain."""
        t = FakeVioTransport()
        self.assertEqual(t._active_chain, 1)
        eio = EioController(t, chain=3)
        eio.attach()
        self.assertEqual(t._active_chain, 1)
        self.assertEqual(eio.in_w, 8)
        self.assertEqual(eio.bscan_chain, 3)

    def test_managed_instance_selected_before_each_access(self):
        """EIO can live behind the active-slot manager on USER1."""
        t = FakeVioTransport()
        writes: list[tuple[int, int]] = []
        orig_write = t.write_reg

        def traced_write(addr: int, value: int) -> None:
            writes.append((addr, value))
            orig_write(addr, value)

        t.write_reg = traced_write  # type: ignore[method-assign]
        t.regs[0xF000] = 0x434D  # manager VERSION ("CM")
        eio = EioController(t, chain=1, instance=2)

        eio.connect()
        eio.read_inputs()
        eio.write_outputs(0x5A)
        eio.read_outputs()

        self.assertEqual(t.connect_chain, 1)
        self.assertEqual(writes.count((0xF008, 2)), 1)
        self.assertEqual(t.regs[0x0100], 0x5A)


class MultiSegmentTests(unittest.TestCase):
    """Unit tests for capture_segment() with a multi-segment fake transport."""

    def _make_4seg_transport(self) -> FakeTransport:
        t = FakeTransport()
        # Override identity registers for 4-segment core
        t._chain_regs[1][0x00B8] = 4     # NUM_SEGMENTS = 4
        t._chain_regs[1][0x003C] = (
            (4 << 16) |   # NUM_SEGMENTS field in FEATURES[23:16]
            (1 << 8)  |   # NUM_CHANNELS field in FEATURES[15:8]
            0x64          # TRIG_STAGES=4, HAS_EXT=1, HAS_DECIM=1
        )
        # Pre-fill data memory with distinct per-segment patterns
        # capture_segment() reads from ADDR_DATA_BASE (0x0100)
        # We use one sample per segment so data = [seg_value]
        t.data = [0xA0, 0xA1, 0xA2, 0xA3]
        return t

    def test_capture_segment_returns_correct_segment_index(self):
        t = self._make_4seg_transport()
        analyzer = Analyzer(t)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=0,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
        )
        analyzer.configure(cfg)
        analyzer.arm()

        for seg in range(4):
            result = analyzer.capture_segment(seg)
            self.assertEqual(result.segment, seg,
                             f"Expected segment={seg}, got {result.segment}")

    def test_capture_segment_writes_seg_sel_register(self):
        t = self._make_4seg_transport()
        analyzer = Analyzer(t)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=0,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
        )
        analyzer.configure(cfg)
        analyzer.arm()

        analyzer.capture_segment(2)
        self.assertEqual(t.regs.get(0x00C0, -1), 2,
                         "ADDR_SEG_SEL (0x00C0) should be written with seg_idx=2")

    def test_capture_segment_waits_and_checks_the_segment(self):
        from fcapz.analyzer import CaptureNotReady

        t = self._make_4seg_transport()
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=0, posttrigger=0, sample_width=8, depth=1024,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
        ))
        analyzer.arm()
        for segment in (-1, 4):
            with self.assertRaisesRegex(ValueError, "segment must be 0..3"):
                analyzer.capture_segment(segment)
        with mock.patch.object(analyzer, "wait_done", return_value=False) as wait:
            with self.assertRaisesRegex(CaptureNotReady, "did not complete"):
                analyzer.capture_segment(0, timeout=0.25)
        wait.assert_called_once_with(0.25)
        self.assertNotIn(0x00C0, t.regs)

    def test_capture_segment_raises_without_configure(self):
        t = self._make_4seg_transport()
        analyzer = Analyzer(t)
        analyzer.connect()
        with self.assertRaises(RuntimeError):
            analyzer.capture_segment(0)

    def test_capture_segment_returns_samples(self):
        t = self._make_4seg_transport()
        analyzer = Analyzer(t)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=0,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
        )
        analyzer.configure(cfg)
        analyzer.arm()

        result = analyzer.capture_segment(0)
        # FakeTransport.read_block returns self.data[:words]; STATUS has done bit.
        self.assertGreater(len(result.samples), 0)

    def test_wait_all_segments_done_returns_true_when_done(self):
        t = self._make_4seg_transport()
        # STATUS already has done bit (0x4) set in the default FakeTransport
        analyzer = Analyzer(t)
        analyzer.connect()
        done = analyzer.wait_all_segments_done(timeout=0.05)
        self.assertTrue(done)


class WideSampleCaptureTests(unittest.TestCase):
    """Tests for capture() sample reassembly at edge SAMPLE_W values."""

    def _make_transport(self, sample_w: int, data: list) -> FakeTransport:
        t = FakeTransport()
        t._chain_regs[1][0x000C] = sample_w   # SAMPLE_W
        t._chain_regs[1][0x0010] = 1024        # DEPTH
        t._chain_regs[1][0x001C] = len(data) // max(1, (sample_w + 31) // 32)
        t.data = list(data)
        return t

    def _configure_and_capture(self, transport, sample_w: int, n_samples: int):
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=n_samples - 1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0x1),
            sample_width=sample_w,
            depth=1024,
        )
        analyzer.configure(cfg)
        analyzer.arm()
        return analyzer.capture(timeout=0.01)

    def test_sample_w1_masks_to_1_bit(self):
        # 1-bit samples: each word contributes one sample, masked to 1 bit
        transport = self._make_transport(sample_w=1, data=[1, 0, 1, 0])
        result = self._configure_and_capture(transport, sample_w=1, n_samples=4)
        self.assertEqual(result.samples, [1, 0, 1, 0])

    def test_sample_w1_high_bits_discarded(self):
        # Words with garbage high bits — only bit 0 should survive
        transport = self._make_transport(sample_w=1, data=[0xFF, 0xFE, 0xFD, 0xFC])
        result = self._configure_and_capture(transport, sample_w=1, n_samples=4)
        self.assertEqual(result.samples, [1, 0, 1, 0])

    def test_sample_w256_reassembles_from_8_words(self):
        # 256-bit sample: 8 × 32-bit words, little-endian
        # Build one known sample value
        words = [0x11111111, 0x22222222, 0x33333333, 0x44444444,
                 0x55555555, 0x66666666, 0x77777777, 0x88888888]
        expected = 0
        for i, w in enumerate(words):
            expected |= (w & 0xFFFF_FFFF) << (i * 32)
        expected &= (1 << 256) - 1

        transport = self._make_transport(sample_w=256, data=words)
        transport._chain_regs[1][0x001C] = 1  # CAPTURE_LEN = 1 sample
        result = self._configure_and_capture(transport, sample_w=256, n_samples=1)
        self.assertEqual(len(result.samples), 1)
        self.assertEqual(result.samples[0], expected)

    def test_sample_w256_two_samples(self):
        # 2 × 256-bit samples = 16 words
        w0 = [0xA0 + i for i in range(8)]  # sample 0
        w1 = [0xB0 + i for i in range(8)]  # sample 1
        transport = self._make_transport(sample_w=256, data=w0 + w1)
        transport._chain_regs[1][0x001C] = 2
        result = self._configure_and_capture(transport, sample_w=256, n_samples=2)
        self.assertEqual(len(result.samples), 2)
        expected0 = sum((w0[i] & 0xFFFF_FFFF) << (i * 32) for i in range(8))
        expected1 = sum((w1[i] & 0xFFFF_FFFF) << (i * 32) for i in range(8))
        self.assertEqual(result.samples[0], expected0 & ((1 << 256) - 1))
        self.assertEqual(result.samples[1], expected1 & ((1 << 256) - 1))


class SequencerBoundsTests(unittest.TestCase):
    """Tests for TRIG_STAGES bounds enforcement in configure()."""

    def _make_transport_with_stages(self, trig_stages: int) -> FakeTransport:
        t = FakeTransport()
        features = t._chain_regs[1][0x003C]
        t._chain_regs[1][0x003C] = (features & ~0xF) | (trig_stages & 0xF)
        return t

    def test_sequence_exceeds_hw_stages_raises(self):
        transport = self._make_transport_with_stages(2)
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            sequence=[SequencerStage(), SequencerStage(), SequencerStage()],  # 3 > 2
        )
        with self.assertRaises(ValueError):
            analyzer.configure(cfg)

    def _refused_writes(self, transport: FakeTransport, cfg: CaptureConfig) -> list:
        """Configure, expecting a refusal; returns the registers it wrote."""
        analyzer = Analyzer(transport)
        analyzer.connect()
        writes = []
        real = transport.write_reg
        transport.write_reg = lambda addr, value: (writes.append(addr), real(addr, value))
        with self.assertRaises(ValueError):
            analyzer.configure(cfg)
        return writes

    def test_a_refused_sequence_writes_nothing(self):
        # A refusal halfway would leave the core holding a configuration the
        # Analyzer does not know, and the next arm would run it.
        for name, sequence in (
            ("too many stages", [SequencerStage()] * 3),
            ("bad last stage", [SequencerStage(), SequencerStage(count_target=1 << 16)]),
        ):
            with self.subTest(name):
                cfg = CaptureConfig(
                    pretrigger=0,
                    posttrigger=1,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    sample_width=8,
                    depth=1024,
                    sequence=sequence,
                )
                writes = self._refused_writes(self._make_transport_with_stages(2), cfg)
                self.assertEqual(writes, [])

    def test_a_refused_wide_trigger_writes_nothing(self):
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=1 << 32, mask=(1 << 33) - 1),
            sample_width=8,
            depth=1024,
        )
        self.assertEqual(self._refused_writes(FakeTransport(), cfg), [])

    def test_stage_fields_wider_than_seq_cfg_are_refused(self):
        # pack_cfg would mask them: a count_target of 65536 programs 0,
        # which the sequencer takes as already reached.
        for field, value in (("count_target", 1 << 16), ("count_target", -1),
                             ("next_state", 4), ("combine", 4)):
            with self.subTest(field=field, value=value):
                transport = self._make_transport_with_stages(2)
                analyzer = Analyzer(transport)
                analyzer.connect()
                cfg = CaptureConfig(
                    pretrigger=0,
                    posttrigger=1,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    sample_width=8,
                    depth=1024,
                    sequence=[SequencerStage(**{field: value})],
                )
                with self.assertRaisesRegex(ValueError, field):
                    analyzer.configure(cfg)

    def _seq_writes(self, trig_stages: int, trigger: TriggerConfig) -> dict:
        """Configure a plain trigger; returns the SEQ-window writes by address."""
        transport = self._make_transport_with_stages(trig_stages)
        analyzer = Analyzer(transport)
        analyzer.connect()
        writes = {}
        real = transport.write_reg

        def record(addr, value):
            if 0x0040 <= addr < 0x0040 + 4 * 20:
                writes[addr] = value
            real(addr, value)

        transport.write_reg = record
        analyzer.configure(CaptureConfig(
            pretrigger=0, posttrigger=1, trigger=trigger, sample_width=8, depth=1024,
        ))
        return writes

    def test_plain_trigger_on_a_multi_stage_core_programs_one_final_stage(self):
        # TRIG_STAGES > 1 cores trigger only from the sequencer; left alone,
        # it runs whatever sequence the core last held.
        cases = (
            ("value_match", 0x00001000, 0),   # A EQ
            ("edge_detect", 0x00001008, 0),   # A CHANGED
            ("both", 0x00001380, 0x5A),       # A EQ | B CHANGED, combine OR
        )
        for mode, cfg_word, value_b in cases:
            with self.subTest(mode=mode):
                writes = self._seq_writes(4, TriggerConfig(mode=mode, value=0x5A, mask=0xF0))
                # count_target 0 (cfg[31:16]): no count check, so the 16-bit
                # match counter wrapping cannot hide a match.
                self.assertEqual(writes[0x0040], cfg_word)
                self.assertEqual((writes[0x0044], writes[0x0048]), (0x5A, 0xF0))
                self.assertEqual(writes[0x004C], value_b)

    def test_plain_trigger_on_a_single_stage_core_leaves_the_sequencer(self):
        self.assertEqual(
            self._seq_writes(1, TriggerConfig(mode="value_match", value=1, mask=0xFF)),
            {},
        )

    def test_sequence_absent_hw_stages_zero_raises(self):
        transport = self._make_transport_with_stages(0)
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            sequence=[SequencerStage()],
        )
        with self.assertRaises(ValueError):
            analyzer.configure(cfg)

    def test_sequence_within_hw_stages_succeeds(self):
        transport = self._make_transport_with_stages(4)
        analyzer = Analyzer(transport)
        analyzer.connect()
        cfg = CaptureConfig(
            pretrigger=0,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=1024,
            sequence=[SequencerStage(is_final=True), SequencerStage()],  # 2 <= 4
        )
        analyzer.configure(cfg)  # must not raise


class ChainSelectionTests(unittest.TestCase):
    """Tests for multi-chain support in Transport and EioController."""

    def test_select_chain_changes_register_bank(self):
        t = FakeTransport()
        # Write to chain 1
        t.select_chain(1)
        t.write_reg(0x0000, 0xAAAA)
        # Switch to chain 3 and write different value
        t.select_chain(3)
        t.write_reg(0x0000, 0xBBBB)
        # Chain 1 still has its value
        t.select_chain(1)
        self.assertEqual(t.read_reg(0x0000), 0xAAAA)
        # Chain 3 has its own value
        t.select_chain(3)
        self.assertEqual(t.read_reg(0x0000), 0xBBBB)

    def test_eio_connect_calls_select_chain_3(self):
        transport = FakeVioTransport()
        eio = EioController(transport, chain=3)
        eio.connect()
        self.assertEqual(transport._active_chain, 3)
        self.assertEqual(transport.connect_chain, 3)

    def test_eio_custom_chain(self):
        transport = FakeVioTransport()
        eio = EioController(transport, chain=4)
        eio.connect()
        self.assertEqual(transport._active_chain, 4)
        self.assertEqual(transport.connect_chain, 4)

    def test_raw_dr_scan_returns_bits(self):
        t = FakeTransport()
        result = t.raw_dr_scan(0xDEAD, 16)
        self.assertEqual(result, 0xDEAD)

    def test_raw_dr_scan_batch(self):
        t = FakeTransport()
        results = t.raw_dr_scan_batch([(0xAA, 8), (0xBB, 8)])
        self.assertEqual(results, [0xAA, 0xBB])

    def test_analyzer_default_chain_unchanged(self):
        """Existing Analyzer tests work without chain selection (chain=1 default)."""
        t = FakeTransport()
        self.assertEqual(t._active_chain, 1)
        analyzer = Analyzer(t)
        analyzer.connect()
        # Analyzer reads registers on chain 1 by default
        info = analyzer.probe()
        self.assertIn("version_major", info)


class ForceIdleTests(unittest.TestCase):
    def test_single_reset_reaches_idle(self):
        t = ResetIdleTransport(resets_to_idle=1, busy_status=0x1)  # armed
        a = Analyzer(t)
        a.connect()
        t.unlocked_ops.clear()  # isolate force_idle's lock discipline
        a.force_idle()
        self.assertEqual(t.reset_writes, 1)
        self.assertEqual(t.regs.get(0x0008, 0) & 0x7, 0)  # idle
        self.assertEqual(t.unlocked_ops, [])  # every access held the lock

    def test_done_state_counts_as_busy(self):
        # Reproduces the observed pre-arm STATUS=0x6 (triggered+done): a "clean"
        # but stale window must still be reset away, not treated as idle.
        t = ResetIdleTransport(resets_to_idle=1, busy_status=0x6)
        a = Analyzer(t)
        a.connect()
        a.force_idle()
        self.assertEqual(t.reset_writes, 1)
        self.assertEqual(t.regs.get(0x0008, 0) & 0x7, 0)

    def test_retries_through_startup_arm_cdc_race(self):
        # First reset comes back still armed (STARTUP_ARM=0 hadn't crossed the
        # CDC yet); the second reset lands idle.
        t = ResetIdleTransport(resets_to_idle=2, busy_status=0x1)
        a = Analyzer(t)
        a.connect()
        a.force_idle(poll_interval=0.001)
        self.assertEqual(t.reset_writes, 2)
        self.assertEqual(t.regs.get(0x0008, 0) & 0x7, 0)

    def test_raises_when_core_never_idle(self):
        # Runtime STARTUP_ARM register still reads 1 (configure() not called):
        # every reset re-arms, so force_idle must give up loudly after max_resets.
        t = ResetIdleTransport(resets_to_idle=999, busy_status=0x1)
        a = Analyzer(t)
        a.connect()
        with self.assertRaises(RuntimeError) as ctx:
            a.force_idle(timeout=1.0, max_resets=3)
        self.assertEqual(t.reset_writes, 3)
        msg = str(ctx.exception)
        self.assertIn("still busy", msg)
        self.assertIn("armed=True", msg)
        self.assertIn("0x00000001", msg)


class ContinuousCaptureTests(unittest.TestCase):
    def _cfg(self) -> CaptureConfig:
        return CaptureConfig(
            pretrigger=1,
            posttrigger=2,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
            sample_width=8,
            depth=1024,
            sample_clock_hz=100_000_000,
        )

    def test_force_idle_resets_before_first_arm(self):
        t = ContinuousTransport()
        a = Analyzer(t)
        a.connect()
        a.configure(self._cfg())
        results = list(a.capture_continuous(count=2, force_idle=True))
        self.assertEqual(len(results), 2)
        # A reset (from force_idle) precedes the first arm.
        self.assertEqual(t.events, ["reset", "arm", "arm"])
        self.assertEqual(t.reset_writes, 1)

    def test_default_does_not_force_idle(self):
        t = ContinuousTransport()
        a = Analyzer(t)
        a.connect()
        a.configure(self._cfg())
        results = list(a.capture_continuous(count=2))
        self.assertEqual(len(results), 2)
        # Back-compat: no reset issued; behavior unchanged.
        self.assertEqual(t.events, ["arm", "arm"])
        self.assertEqual(t.reset_writes, 0)


class _RingTransport(FakeTransport):
    """A 4-segment core with the continuous-capture ring, modelled at the
    register level: each read of the completed count lets the core finish
    one more window if a segment is free."""

    NSEG = 4

    def __init__(self, *, auto: bool = True):
        super().__init__()
        regs = self._chain_regs[1]
        regs[0x00B8] = self.NSEG
        regs[0x003C] = (self.NSEG << 16) | (1 << 8) | 0x64
        # Ring (bit 23), CAPTURE_GEN (bit 21) and so DATA_OFFSET (bit 20).
        regs[0x00E0] = 0x3_01FF | (1 << 23) | (1 << 21) | (1 << 20)
        regs[0x00F8] = 0  # CAPTURE_GEN
        regs[0x001C] = 2  # CAPTURE_LEN: pre 0 + post 1 + 1
        self.auto = auto
        self.stream_ctrl = 0
        self.staged = 0
        self.on = False
        self.raw = False
        self.session = 0
        self.w = 0
        self.r = 0
        self.lost = 0
        self.rel_err = False
        self.payload = 0
        self.bank = [None] * self.NSEG  # seq each segment holds
        self.gap = [False] * self.NSEG
        self.pending_gap = False
        self.writes: list[tuple[int, int]] = []
        # Reads of STREAM_STATUS that still show the state from before the
        # latest arm / reset (bit 6 clear), with this session.
        self.stale_reads = 0
        self.stale_session = 0

    def complete(self) -> None:
        if not self.on:
            return
        if self.w - self.r >= self.NSEG:
            self.lost += 3
            self.pending_gap = True
            return
        seg = self.w % self.NSEG
        self.bank[seg] = self.w
        self.gap[seg] = self.pending_gap
        self.pending_gap = False
        self.w += 1

    def write_reg(self, addr: int, value: int) -> None:
        self.writes.append((addr, value))
        if addr == 0x0094:
            self.stream_ctrl = value & 0x3F
        elif addr == 0x0098:
            self.payload = value
            seq = value & 0xFF_FFFF
            if (self.on and (value >> 24) == self.session
                    and ((seq - self.r) & 0xFF_FFFF) <= self.w - self.r):
                self.r = seq
            else:
                self.rel_err = True
        elif addr == 0x0004 and value & 0x3:
            self.regs[0x00F8] = (self.regs.get(0x00F8, 0) + 1) & 0xFFFF
            self.session = (self.session + 1) & 0xFF
            self.on = bool(value & 0x1 and self.stream_ctrl & 0x1)
            self.raw = self.on and bool(self.stream_ctrl & 0x2)
            self.w = self.r = self.lost = 0
            self.rel_err = False
            self.pending_gap = False
            self.gap = [False] * self.NSEG
        super().write_reg(addr, value)

    def read_reg(self, addr: int) -> int:
        if addr == 0x009C:
            field = (self.stream_ctrl >> 4) & 0x3
            if field == 0:
                if self.auto:
                    self.complete()
                return (self.session << 24) | (self.w & 0xFF_FFFF)
            if field == 1:
                return self.r
            if field == 2:
                return self.lost
            return 0
        if addr == 0x00FC:
            if self.stale_reads:
                self.stale_reads -= 1
                return self.stale_session << 8
            seg = self.regs.get(0x00C0, 0) % self.NSEG
            return ((self.session << 8) | (1 << 6) | (int(self.gap[seg]) << 5)
                    | (int(self.rel_err) << 4) | (int(self.raw) << 2) | (int(self.on) << 1))
        return super().read_reg(addr)

    def read_block(self, addr: int, words: int):
        seg = self.regs.get(0x00C0, 0) % self.NSEG
        seq = self.bank[seg]
        return [(seq * 2 + i) & 0xFF for i in range(words)] if seq is not None else [0] * words


class StreamSegmentsTests(unittest.TestCase):
    def _analyzer(self, t: FakeTransport, **cfg) -> Analyzer:
        analyzer = Analyzer(t)
        analyzer.connect()
        base = dict(
            pretrigger=0,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0),
            sample_width=8,
            depth=1024,
        )
        base.update(cfg)
        analyzer.configure(CaptureConfig(**base))
        return analyzer

    def test_a_failed_cleanup_keeps_the_streams_error(self):
        """A release of unknown outcome drops the link; the stop that follows
        fails too, and must not replace the release's error."""

        class Unknown(Exception):
            pass

        class LostRelease(_RingTransport):
            gone = False

            def write_reg(self, addr, value):
                if self.gone:
                    raise RuntimeError("not connected")
                super().write_reg(addr, value)
                if addr == 0x0098:
                    self.gone = True
                    raise Unknown("the release may or may not have run")

            def read_reg(self, addr):
                if self.gone:
                    raise RuntimeError("not connected")
                return super().read_reg(addr)

        t = LostRelease()
        analyzer = self._analyzer(t)
        with self.assertLogs("fcapz.analyzer", "WARNING"):
            with self.assertRaises(Unknown):
                next(analyzer.stream_segments(count=1))
        self.assertTrue(analyzer._ring_armed)   # still on: the next arm stops it

    def test_a_stream_left_on_another_slot_touches_nothing(self):
        """A stream paused while the analyzer moved to another slot, whose
        session and CAPTURE_GEN may well match this one's: resumed, it must
        not poll, release or stop that slot's ring, even when it fails."""
        from fcapz.analyzer import CaptureChangedError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(count=0)
        next(stream)
        # What select_instance() does on a move to another core.
        analyzer._ring_armed = False
        analyzer._core_moves += 1
        writes = []
        plain = t.write_reg
        t.write_reg = lambda addr, value: (writes.append(addr), plain(addr, value))
        with self.assertRaises(CaptureChangedError):
            next(stream)
        self.assertEqual(writes, [])
        self.assertFalse(analyzer._ring_armed)

    def test_closing_a_stream_left_on_another_slot_writes_nothing(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(count=0)
        next(stream)
        analyzer._ring_armed = False
        analyzer._core_moves += 1
        writes = []
        plain = t.write_reg
        t.write_reg = lambda addr, value: (writes.append(addr), plain(addr, value))
        stream.close()
        self.assertEqual(writes, [])

    def test_configure_turns_a_leftover_ring_off(self):
        t = _RingTransport()
        t.stream_ctrl = 0x3
        self._analyzer(t)
        self.assertEqual(t.stream_ctrl, 0)

    def test_a_pending_command_leaves_the_ring_off(self):
        from fcapz.analyzer import CommandPendingError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        t.writes.clear()
        t.regs[0x0008] = t.regs.get(0x0008, 0) | 0x10
        with mock.patch("fcapz.analyzer._CTRL_CMD_SETTLE_S", 0.0):
            with self.assertRaises(CommandPendingError):
                next(analyzer.stream_segments(count=1))
        self.assertNotIn(0x0094, [addr for addr, _ in t.writes])

    def test_lost_settings_leave_the_ring_off(self):
        from fcapz.analyzer import CaptureChangedError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        t.regs[0x0018] = 0  # a core reset: POSTTRIG at its default
        t.regs[0x00F8] += 1
        t.writes.clear()
        with self.assertRaisesRegex(CaptureChangedError, "call configure"):
            next(analyzer.stream_segments(count=1))
        self.assertEqual(t.writes, [])

    def test_own_reset_or_arm_ends_a_stream(self):
        """Closing the generator after it leaves the capture alone, and the
        ring this analyzer left on is not taken for lost settings."""
        for command in ("reset", "force_idle", "arm"):
            for close in ("before", "after", "never"):
                with self.subTest(command=command, close=close):
                    t = _RingTransport()
                    analyzer = self._analyzer(t)
                    stream = analyzer.stream_segments(count=0)
                    next(stream)
                    t.regs[0x0008] = 0
                    getattr(analyzer, command)()
                    self.assertEqual(t.stream_ctrl & 3, 0)
                    if close == "before":
                        stream.close()
                    analyzer.arm()
                    self.assertFalse(t.on)
                    gen = t.regs[0x00F8]
                    if close == "after":
                        stream.close()
                    self.assertEqual(t.regs[0x00F8], gen)
                    again = analyzer.stream_segments(count=1)
                    self.assertEqual(len(list(again)), 1)
                    self.assertEqual(t.stream_ctrl & 3, 0)

    def test_resuming_an_ended_stream_leaves_the_ring_off(self):
        from fcapz.analyzer import CaptureChangedError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(count=0)
        next(stream)
        analyzer.arm()
        with self.assertRaises(CaptureChangedError):
            next(stream)
        self.assertEqual(t.stream_ctrl & 3, 0)
        analyzer.arm()

    def _locked(self):
        """An analyzer that holds the seam lock, the lock's owner, and every
        address written from here on."""
        t = _RingTransport()
        analyzer = self._analyzer(t)
        owner = [0x4A544147]
        analyzer._lock_token = owner[0]
        analyzer.lock_owner = lambda: owner[0]  # type: ignore[method-assign]
        writes: list[int] = []
        write = t.write_reg

        def recorded(addr, value):
            writes.append(addr)
            write(addr, value)

        t.write_reg = recorded  # type: ignore[method-assign]
        return t, analyzer, owner, writes

    def test_a_stream_without_its_lock_writes_nothing(self):
        from fcapz.analyzer import LockLostError

        _t, analyzer, owner, writes = self._locked()
        owner[0] = 0xDEADBEEF
        with self.assertRaises(LockLostError):
            next(analyzer.stream_segments(count=1))
        self.assertEqual(writes, [])

    def test_a_lock_lost_at_the_stream_arm_leaves_the_ring_to_its_owner(self):
        from fcapz.analyzer import LockLostError

        t, analyzer, owner, writes = self._locked()
        write = t.write_reg

        def lost(addr, value):
            write(addr, value)
            if addr == 0x0094:
                owner[0] = 0xDEADBEEF

        t.write_reg = lost  # type: ignore[method-assign]
        with self.assertRaises(LockLostError):
            next(analyzer.stream_segments(count=1))
        self.assertEqual(writes, [0x0094])
        self.assertEqual(analyzer._ring_ctrl, 0)
        self.assertFalse(analyzer._ring_armed)

    def test_ending_a_stream_whose_lock_is_lost_leaves_the_core_alone(self):
        _t, analyzer, owner, writes = self._locked()
        stream = analyzer.stream_segments(count=0)
        next(stream)
        owner[0] = 0xDEADBEEF
        writes.clear()
        stream.close()
        self.assertEqual(writes, [])

    def test_resuming_a_stream_whose_lock_is_lost_writes_nothing(self):
        from fcapz.analyzer import LockLostError

        t, analyzer, owner, writes = self._locked()
        stream = analyzer.stream_segments(count=0)
        next(stream)
        owner[0] = 0xDEADBEEF
        writes.clear()
        with self.assertRaises(LockLostError):
            for _ in range(8):  # windows read before the loss may still come
                next(stream)
        self.assertEqual(writes, [])
        self.assertEqual((analyzer._ring_ctrl, analyzer._ring_armed), (0, False))

    def test_a_lock_lost_while_a_stream_reads_stops_its_writes(self):
        from fcapz.analyzer import LockLostError

        # Lost at: the completion poll, the segment select, the release.
        for lost_at in (0x0094, 0x00C0, 0x0098):
            with self.subTest(lost_at=hex(lost_at)):
                t, analyzer, owner, writes = self._locked()
                stream = analyzer.stream_segments(count=0)
                next(stream)
                write = t.write_reg

                def lost(addr, value, write=write, lost_at=lost_at, owner=owner):
                    write(addr, value)
                    if addr == lost_at:
                        owner[0] = 0xDEADBEEF

                t.write_reg = lost  # type: ignore[method-assign]
                writes.clear()
                with self.assertRaises(LockLostError):
                    for _ in range(8):
                        next(stream)
                self.assertEqual(writes[writes.index(lost_at) + 1:], [])

    def test_a_lock_lost_while_a_stream_ends_does_not_hide_its_error(self):
        t, analyzer, owner, writes = self._locked()
        stream = analyzer.stream_segments(count=0)
        next(stream)
        write = t.write_reg

        def lost(addr, value):
            write(addr, value)
            if addr == 0x0094 and value == 0:
                owner[0] = 0xDEADBEEF

        t.write_reg = lost  # type: ignore[method-assign]
        writes.clear()
        with self.assertRaisesRegex(ZeroDivisionError, "the caller's"):
            stream.throw(ZeroDivisionError("the caller's"))
        self.assertEqual(writes, [0x0094])  # no reset of the new owner's core

    def test_a_failed_read_at_the_stream_arm_does_not_block_the_next(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        read = t.read_reg

        def broken(addr):
            if t.stream_ctrl & 1 and addr == 0x0018:
                raise RuntimeError("cable glitch")
            return read(addr)

        t.read_reg = broken  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "glitch"):
            next(analyzer.stream_segments(count=1))
        t.read_reg = read  # type: ignore[method-assign]
        analyzer.arm()
        self.assertEqual(t.stream_ctrl & 3, 0)

    def test_an_invalid_configure_still_lets_reset_end_the_stream(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        config = analyzer._config
        stream = analyzer.stream_segments(count=0)
        next(stream)
        with self.assertRaises(ValueError):
            analyzer.configure(replace(config, pretrigger=-1))
        analyzer.reset()
        self.assertEqual(t.stream_ctrl & 3, 0)

    def test_a_stream_does_not_touch_the_ring_of_another_slot(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(count=0)
        next(stream)
        analyzer.select_instance(1)
        t.writes.clear()
        analyzer.reset()
        self.assertNotIn(0x0094, [addr for addr, _ in t.writes])

    def test_a_ring_someone_else_armed_is_not_turned_off(self):
        from fcapz.analyzer import CaptureChangedError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(count=0)
        next(stream)
        t.write_reg(0x0004, 1)
        t.writes.clear()
        with self.assertRaisesRegex(CaptureChangedError, "call configure"):
            analyzer.arm()
        stream.close()
        self.assertEqual([w for w in t.writes if w[0] in (0x0094, 0x0004)], [])

    def test_a_refused_arm_turns_the_ring_back_off(self):
        from fcapz.analyzer import CommandPendingError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        with mock.patch.object(
            analyzer, "arm", side_effect=CommandPendingError("still pending")
        ):
            with self.assertRaises(CommandPendingError):
                next(analyzer.stream_segments(count=1))
        ring_writes = [v for a, v in t.writes if a == 0x0094]
        self.assertEqual(ring_writes[-2:], [0x1, 0x0])

    def test_a_lock_lost_while_waiting_leaves_the_new_owners_ring_alone(self):
        from fcapz.analyzer import CommandPendingError, LockLostError

        for step in ("before the ring", "in the arm", "in configure"):
            with self.subTest(step=step):
                t = _RingTransport()
                analyzer = self._analyzer(t)
                analyzer._lock_token = owner = 0x1234
                t.writes.clear()

                def lose(*_args, **_kwargs):
                    nonlocal owner
                    owner = 0x5678

                def refuse():
                    lose()
                    t.writes.clear()  # the ring write before the arm was ours
                    raise CommandPendingError("still pending")

                name, effect = {
                    "before the ring": ("_wait_ctrl_cmd_idle", lose),
                    "in the arm": ("arm", refuse),
                    "in configure": ("_slot_state", lose),
                }[step]
                with mock.patch.object(analyzer, "lock_owner", side_effect=lambda: owner):
                    with mock.patch.object(analyzer, name, side_effect=effect):
                        with self.assertRaises(LockLostError):
                            if step == "in configure":
                                analyzer.configure(analyzer._config)
                            else:
                                next(analyzer.stream_segments(count=1))
                self.assertEqual(t.writes, [])

    def test_a_manager_change_leaves_the_slot_alone(self):
        """After a ManagerResetError the active slot may be another
        controller's: no ring write goes there, before or after the arm."""
        from fcapz.transport import ManagerResetError

        t = _RingTransport()
        analyzer = self._analyzer(t)
        t.writes.clear()
        with mock.patch.object(
            analyzer, "_check_configured_state", side_effect=ManagerResetError("moved")
        ):
            with self.assertRaises(ManagerResetError):
                next(analyzer.stream_segments(count=1))
        self.assertNotIn(0x0094, [addr for addr, _ in t.writes])

        with mock.patch.object(
            analyzer, "arm", side_effect=ManagerResetError("moved during arm")
        ):
            with self.assertRaises(ManagerResetError):
                next(analyzer.stream_segments(count=1))
        self.assertEqual([v for a, v in t.writes if a == 0x0094], [0x1])

    def test_windows_come_in_order_and_are_released(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        results = list(analyzer.stream_segments(count=10, raw=True))
        self.assertEqual([r.seq for r in results], list(range(10)))
        for r in results:
            self.assertEqual(r.segment, r.seq % 4)
            self.assertEqual(r.samples, [(r.seq * 2) & 0xFF, (r.seq * 2 + 1) & 0xFF])
            self.assertFalse(r.after_gap)
        releases = [v for a, v in t.writes if a == 0x0098]
        self.assertEqual(releases[-1], (1 << 24) | 10)  # session 1, through 10
        self.assertIn((0x0004, 0x1), t.writes)
        # Arms with the ring and raw blocks on, and leaves the core reset
        # with the ring off.
        self.assertIn((0x0094, 0x3), t.writes)
        self.assertEqual(t.writes[-1], (0x0004, 0x2))
        self.assertEqual(t.stream_ctrl & 0x3, 0)

    def test_wait_marks_the_next_window_and_reports_the_loss(self):
        t = _RingTransport(auto=False)
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(timeout=0.2)
        t.auto = False
        # Fill every segment and make the core wait before the first read.
        for _ in range(4):
            t.complete()
        orig = t.read_reg
        state = {"filled": False}

        def read_reg(addr):
            if addr == 0x009C and not state["filled"] and t.on:
                state["filled"] = True
                for _ in range(6):
                    t.complete()
            return orig(addr)

        t.read_reg = read_reg
        first = [next(stream) for _ in range(4)]
        self.assertEqual([r.seq for r in first], [0, 1, 2, 3])
        self.assertTrue(all(r.lost > 0 for r in first))
        t.auto = True
        t.complete()
        fifth = next(stream)
        stream.close()
        self.assertEqual(fifth.seq, 4)
        self.assertTrue(fifth.after_gap)

    def test_another_arm_stops_the_stream_without_resetting(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(timeout=0.2)
        next(stream)
        t.write_reg(0x0004, 0x1)  # another controller arms
        n_writes = len(t.writes)
        from fcapz.analyzer import CaptureChangedError
        with self.assertRaises(CaptureChangedError):
            for _ in range(8):
                next(stream)
        self.assertNotIn((0x0004, 0x2), t.writes[n_writes:])

    def test_closing_after_another_arm_leaves_the_core_alone(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(timeout=0.2)
        next(stream)
        t.write_reg(0x0004, 0x1)  # another controller arms
        n_writes = len(t.writes)
        stream.close()
        self.assertNotIn((0x0004, 0x2), t.writes[n_writes:])
        self.assertNotIn((0x0094, 0), t.writes[n_writes:])

    def test_the_session_is_taken_once_the_arm_is_published(self):
        # A reset still on its way: the core is at session 4 and JTAG still
        # shows 3.  The arm makes it 5; the host waits for STREAM_STATUS[6].
        t = _RingTransport()
        analyzer = self._analyzer(t)
        t.session = 4
        t.stale_session = 3
        t.stale_reads = 3
        results = list(analyzer.stream_segments(count=3))
        self.assertEqual([r.seq for r in results], [0, 1, 2])
        releases = [v for a, v in t.writes if a == 0x0098]
        self.assertEqual(releases[-1] >> 24, 5)

    def test_closing_after_a_hidden_rearm_leaves_the_core_alone(self):
        # Another controller's arm the session does not show yet: CAPTURE_GEN
        # still tells.
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(timeout=0.2)
        next(stream)
        t.regs[0x00F8] += 1
        n_writes = len(t.writes)
        stream.close()
        self.assertEqual(t.writes[n_writes:], [])

    def test_closing_after_this_analyzer_rearms_leaves_the_new_capture(self):
        # A later arm() on the same analyzer moves its own record of the
        # arm; the old stream must still see that the capture is not its own,
        # even while STREAM_STATUS still shows the old session.
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(timeout=0.2)
        next(stream)
        old_session = t.session
        analyzer.arm()
        t.stale_reads, t.stale_session = 5, old_session
        n_writes = len(t.writes)
        stream.close()
        self.assertEqual(t.writes[n_writes:], [])

    def test_refused_release_raises(self):
        t = _RingTransport()
        analyzer = self._analyzer(t)
        stream = analyzer.stream_segments(timeout=0.2)
        orig = t.write_reg

        def write_reg(addr, value):
            if addr == 0x0098:
                value ^= 1 << 24  # wrong session
            orig(addr, value)

        t.write_reg = write_reg
        from fcapz.analyzer import CaptureChangedError
        with self.assertRaises(CaptureChangedError):
            next(stream)

    def test_no_window_times_out(self):
        t = _RingTransport(auto=False)
        analyzer = self._analyzer(t)
        from fcapz.analyzer import CaptureNotReady
        with self.assertRaises(CaptureNotReady):
            next(analyzer.stream_segments(timeout=0.05))
        self.assertEqual(t.writes[-1], (0x0004, 0x2))

    def test_cli_writes_one_json_line_per_window(self):
        import contextlib
        import io
        import tempfile

        from fcapz.cli import _stream_to_jsonl, build_parser

        t = _RingTransport()
        analyzer = self._analyzer(t)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "windows.jsonl"
            args = build_parser().parse_args(
                ["stream", "--raw", "--pretrigger", "0", "--posttrigger", "1",
                 "--count", "5", "--out", str(out)]
            )
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(_stream_to_jsonl(analyzer, args), 0)
            lines = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual([d["stream"]["seq"] for d in lines], [0, 1, 2, 3, 4])
        self.assertEqual(lines[3]["segment"], 3)
        self.assertEqual(lines[4]["samples"][0]["value"], 8)
        self.assertIn("streamed 5 windows", printed.getvalue())

    def test_cli_ctrl_c_stops_the_ring_when_the_session_survives(self):
        import contextlib
        import io
        import tempfile

        from fcapz.cli import _stream_to_jsonl, build_parser

        for lost in (False, True):
            with self.subTest(session_lost=lost), tempfile.TemporaryDirectory() as tmp:
                t = _RingTransport()
                analyzer = self._analyzer(t)
                args = build_parser().parse_args(
                    ["stream", "--pretrigger", "0", "--posttrigger", "1",
                     "--out", str(Path(tmp) / "windows.jsonl")]
                )
                read_reg, read_block, blocks = t.read_reg, t.read_block, []

                def gone(*_args):
                    raise ConnectionError("reconnect")

                def interrupted(addr, words):
                    blocks.append(addr)
                    if len(blocks) == 3:
                        if lost:
                            t.read_reg = t.write_reg = gone
                        raise KeyboardInterrupt
                    return read_block(addr, words)

                t.read_block = interrupted
                with contextlib.redirect_stdout(io.StringIO()) as printed:
                    if lost:
                        with self.assertLogs("fcapz.analyzer", "WARNING") as logged:
                            self.assertEqual(_stream_to_jsonl(analyzer, args), 0)
                        self.assertIn("could not stop", logged.output[0])
                    else:
                        self.assertEqual(_stream_to_jsonl(analyzer, args), 0)
                self.assertIn("streamed ", printed.getvalue())
                t.read_reg = read_reg
                self.assertEqual(t.on, lost)

    def test_checks_the_core_and_config(self):
        t = FakeTransport()  # one segment, no ring
        analyzer = self._analyzer(t)
        with self.assertRaises(RuntimeError):
            next(analyzer.stream_segments())
        ring = self._analyzer(_RingTransport(), pretrigger=1, posttrigger=0)
        with self.assertRaises(ValueError):
            next(ring.stream_segments(raw=True))
        with self.assertRaises(ValueError):
            next(ring.stream_segments(count=-1))
        for cfg in (dict(trigger_delay=3), dict(trigger_holdoff=3), dict(posttrigger=0)):
            ring = self._analyzer(_RingTransport(), **cfg)
            with self.assertRaises(ValueError, msg=str(cfg)):
                next(ring.stream_segments(raw=True))


if __name__ == "__main__":
    unittest.main()
