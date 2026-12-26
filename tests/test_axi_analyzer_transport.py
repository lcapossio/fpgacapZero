# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side proof: an unmodified Analyzer drives an AXI-attached ELA.

AxiAnalyzerTransport maps the Analyzer's read_reg/write_reg/read_block onto AXI
transactions through an EjtagAxiController at the ELA slave's AXI base. These
tests cover the two things that make that a real attach path:

  * the register map is byte-address 1:1 and every access is offset by `base`
    (control regs and the USER1 data window alike), and
  * a real Analyzer probes identity/features, configures + arms, observes the
    STATUS bits, and reads captured samples back -- all over the AXI path,
    matching the JTAG register semantics (docs/specs/axi_slave_attach.md).

The controller is duck-typed: AxiAnalyzerTransport only calls
axi_read/axi_write/connect/close/attach, so these fakes stand in for a real
EjtagAxiController without the 72-bit DR protocol.
"""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from fcapz.analyzer import Analyzer, CaptureConfig, LockLostError, TriggerConfig
from fcapz.eio import EioController
from fcapz.ejtagaxi import AxiAnalyzerTransport, AXIError, EjtagAxiController
from fcapz.mcp_server import FcapzMcpSession, McpCapabilities
from fcapz.rpc import RpcServer
from fcapz.transport import DataWindowError, Transport


class RecordingAxiController:
    """Duck-typed EjtagAxiController that records absolute AXI addresses."""

    def __init__(self) -> None:
        self.ops: list[tuple] = []
        self.mem: dict[int, int] = {}
        self.connected = 0
        self.attached = 0
        self.closed = 0

    def connect(self) -> dict:
        self.connected += 1
        return {}

    def attach(self) -> dict:
        self.attached += 1
        return {}

    def close(self) -> None:
        self.closed += 1

    def axi_read(self, addr: int) -> int:
        self.ops.append(("r", addr))
        return self.mem.get(addr, 0)

    def axi_write(self, addr: int, value: int, wstrb: int = 0xF) -> int:
        self.ops.append(("w", addr, value))
        self.mem[addr] = value & 0xFFFFFFFF
        return 0


class BurstAxiController(RecordingAxiController):
    """RecordingAxiController that also exposes an AXI4 ``burst_read``.

    Records each burst as ``("burst", base_addr, count)`` so the chunking /
    stitching logic (FIFO-depth cap, AXI 4 KB boundary split) is checkable.
    ``_fifo_depth`` mirrors the real controller's FEATURES-derived cap (0 = the
    bridge did not report one, so only the 256-beat AXI limit applies).
    """

    def __init__(self, fifo_depth: int = 0) -> None:
        super().__init__()
        self._fifo_depth = int(fifo_depth)

    def burst_read(self, base_addr: int, count: int) -> list[int]:
        self.ops.append(("burst", base_addr, count))
        return [self.mem.get(base_addr + i * 4, 0) for i in range(count)]


class FakeAxiEla:
    """In-memory ELA register model reachable as an AXI slave at ``base``.

    Duck-typed EjtagAxiController. Every access is asserted to land inside the
    ELA's own 4 KB slave window, so a wrong base offset fails loudly.
    """

    CTRL = 0x0004
    STATUS = 0x0008
    CAPTURE_LEN = 0x001C
    DATA_BASE = 0x0100
    ARMED, TRIGGERED, DONE = 0x1, 0x2, 0x4
    C_ARM, C_RESET = 0x1, 0x2

    # COMPARE_CAPS of a current fcapz_ela_axi (rtl/fcapz_ela.v, no relational
    # compare): its compare modes plus bits 17 and 19-22.
    CURRENT_COMPARE_CAPS = 0x0002_01C3 | (0xF << 19)
    CAPTURE_GEN = 0x00F8

    def __init__(self, base: int, *, sample_w: int = 8, depth: int = 16,
                 current: bool = False) -> None:
        self.base = int(base)
        self.connected = 0
        self.attached = 0
        self.closed = 0
        self.regs: dict[int, int] = {
            0x0000: 0x0004_4C41,   # VERSION: v0.4, core id 'LA'
            0x000C: sample_w,      # SAMPLE_W
            0x0010: depth,         # DEPTH
            0x003C: 0x0000_0061,   # FEATURES: 1 trig stage, decimation, ext-trig
            0x00A4: 1,             # NUM_CHANNELS
            0x00B8: 1,             # NUM_SEGMENTS
            0x00C4: 0,             # TIMESTAMP_W
            0x00D0: 0,             # PROBE_MUX_W
            0x00E0: 0,             # COMPARE_CAPS (0 -> host applies legacy-full)
            self.STATUS: 0,
            self.CAPTURE_LEN: 0,
        }
        if current:
            # A v0.5 core: the host reads it as such, not as a v0.3.0 one.
            self.regs[0x0000] = 0x0005_4C41
            self.regs[0x00E0] = self.CURRENT_COMPARE_CAPS
            self.regs[self.CAPTURE_GEN] = 0

    # -- lifecycle --
    def connect(self) -> dict:
        self.connected += 1
        return {}

    def attach(self) -> dict:
        self.attached += 1
        return {}

    def close(self) -> None:
        self.closed += 1

    def _off(self, abs_addr: int) -> int:
        # fcapz_ela_axi decodes 16 address bits: the host probes 0xF000 for
        # a core manager, so the whole 64 KB aperture is the slave's.
        assert self.base <= abs_addr < self.base + 0x10000, (
            f"access 0x{abs_addr:X} outside ELA slave window "
            f"[0x{self.base:X}, 0x{self.base + 0x10000:X})"
        )
        if abs_addr % 4:
            # fcapz_ela_axi answers SLVERR for these.
            raise AXIError(f"SLVERR at 0x{abs_addr:X}")
        return abs_addr - self.base

    def axi_read(self, abs_addr: int) -> int:
        return self.regs.get(self._off(abs_addr), 0) & 0xFFFFFFFF

    def axi_write(self, abs_addr: int, value: int, wstrb: int = 0xF) -> int:
        off = self._off(abs_addr)
        value &= 0xFFFFFFFF
        if off == self.CTRL:
            if value & (self.C_ARM | self.C_RESET) and self.CAPTURE_GEN in self.regs:
                self.regs[self.CAPTURE_GEN] = (self.regs[self.CAPTURE_GEN] + 1) & 0xFFFF
            if value & self.C_RESET:
                self.regs[self.STATUS] = 0
                self.regs[self.CAPTURE_LEN] = 0
            if value & self.C_ARM:
                self.regs[self.STATUS] = self.ARMED
        self.regs[off] = value
        return 0

    def complete_capture(self, samples: list[int]) -> None:
        """Simulate a finished capture: fill the data window and set done."""
        for i, s in enumerate(samples):
            self.regs[self.DATA_BASE + i * 4] = s & 0xFFFFFFFF
        self.regs[self.CAPTURE_LEN] = len(samples)
        self.regs[self.STATUS] = self.ARMED | self.TRIGGERED | self.DONE


class BurstFakeAxiEla(FakeAxiEla):
    """FakeAxiEla whose data window is reachable as AXI4 read bursts.

    Each burst beat still lands through ``_off``, so a burst that walks off the
    ELA's 4 KB slave window fails loudly -- proving read_block's chunking keeps
    every beat in range.
    """

    def __init__(self, base: int, *, sample_w: int = 8, depth: int = 16,
                 fifo_depth: int = 16, current: bool = False) -> None:
        super().__init__(base, sample_w=sample_w, depth=depth, current=current)
        self._fifo_depth = int(fifo_depth)

    def burst_read(self, base_addr: int, count: int) -> list[int]:
        return [self.axi_read(base_addr + i * 4) for i in range(count)]


class SelectTheOnlyCoreTest(unittest.TestCase):
    """``None`` and slot 0 are the same core on an AXI attach, so moving
    between them keeps its configuration and its lock."""

    TOKEN = 0x4A544147
    LOCK_CAPS, LOCK = 0xFFF4, 0xFFF8

    def _claimed(self, instance):
        self.ela = FakeAxiEla(0x4000_0000, current=True)
        self.ela.regs[0x00E0] |= 1 << 31
        self.ela.regs[self.LOCK_CAPS] = 0x4C4B0001
        a = Analyzer(AxiAnalyzerTransport(self.ela, base=0x4000_0000), instance=instance)
        a.connect()
        a.configure(CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
        ))
        a.claim(self.TOKEN)
        return a

    def _assert_still_checked(self, a):
        self.assertIsNotNone(a._config)
        a.reset()
        self.ela.regs[self.LOCK] = 0xDEADBEEF
        gen = self.ela.regs[FakeAxiEla.CAPTURE_GEN]
        with self.assertRaises(LockLostError):
            a.reset()
        self.assertEqual(self.ela.regs[FakeAxiEla.CAPTURE_GEN], gen)

    def test_the_same_core_under_its_other_name(self):
        for old, new in ((None, 0), (0, None)):
            with self.subTest(old=old, new=new):
                a = self._claimed(old)
                a.select_instance(new)
                self.assertEqual(a.instance, new)
                self._assert_still_checked(a)

    def test_a_refused_slot_changes_nothing(self):
        for bad in (5, -1):
            with self.subTest(slot=bad):
                a = self._claimed(None)
                with self.assertRaisesRegex(ValueError, "slot"):
                    a.select_instance(bad)
                self.assertIsNone(a.instance)
                self._assert_still_checked(a)


class AxiAnalyzerTransportMapTest(unittest.TestCase):
    def test_read_write_apply_base_offset(self):
        ctrl = RecordingAxiController()
        t = AxiAnalyzerTransport(ctrl, base=0x4000)
        ctrl.mem[0x4008] = 0xDEAD_BEEF
        self.assertEqual(t.read_reg(0x0008), 0xDEAD_BEEF)
        t.write_reg(0x0004, 0x0000_00A5)
        self.assertEqual(
            ctrl.ops,
            [("r", 0x4008), ("w", 0x4004, 0x0000_00A5)],
        )

    def test_read_block_walks_word_stride_from_base(self):
        ctrl = RecordingAxiController()
        t = AxiAnalyzerTransport(ctrl, base=0x1_0000)
        for i in range(4):
            ctrl.mem[0x1_0100 + i * 4] = 0x10 + i
        got = t.read_block(0x0100, 4)
        self.assertEqual(got, [0x10, 0x11, 0x12, 0x13])
        self.assertEqual(
            [op[1] for op in ctrl.ops],
            [0x1_0100, 0x1_0104, 0x1_0108, 0x1_010C],
        )

    def test_default_base_is_zero_and_empty_block(self):
        ctrl = RecordingAxiController()
        t = AxiAnalyzerTransport(ctrl)
        t.read_reg(0x0008)
        self.assertEqual(ctrl.ops[-1], ("r", 0x0008))
        self.assertEqual(t.read_block(0x0100, 0), [])
        self.assertEqual(t.read_block(0x0100, -3), [])

    def test_negative_base_rejected(self):
        with self.assertRaises(ValueError):
            AxiAnalyzerTransport(RecordingAxiController(), base=-4)

    def test_block_cannot_cross_aperture(self):
        ctrl = BurstAxiController()
        t = AxiAnalyzerTransport(ctrl)
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            t.read_block(0xFFFC, 2)
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            t.read_reg(-4)
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            t.write_reg(0x10000, 0)
        with self.assertRaisesRegex(ValueError, "word-aligned"):
            t.read_reg(0x0101)
        with self.assertRaisesRegex(ValueError, "word-aligned"):
            t.write_reg(0x0102, 0)
        self.assertEqual(ctrl.ops, [])

    def test_lock_registers_are_accessible_outside_the_sample_window(self):
        ctrl = BurstAxiController()
        t = AxiAnalyzerTransport(ctrl)
        t.data_window_end = 0xFFF4
        ctrl.mem[0xFFF4] = 0x4C4B0001
        with self.assertRaises(DataWindowError):
            t.read_window_block(0xFFF0, 2)
        self.assertEqual(ctrl.ops, [])
        self.assertEqual(t.read_block(0xFFF4, 1), [0x4C4B0001])

    def test_split_sample_base_requires_nonnegative_64_kib_alignment(self):
        for sample_base in (-0x10000, 0x24000):
            with self.subTest(sample_base=sample_base):
                with self.assertRaisesRegex(ValueError, "nonnegative 64 KiB-aligned"):
                    AxiAnalyzerTransport(RecordingAxiController(), sample_base=sample_base)

    def test_apertures_must_fit_the_bridge(self):
        ctrl = RecordingAxiController()
        for bad in ({"base": 1 << 32}, {"base": 0xFFFF0004}, {"base": 2},
                    {"sample_base": 1 << 32}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                AxiAnalyzerTransport(ctrl, **bad)
        AxiAnalyzerTransport(ctrl, 0xFFFF0000, sample_base=0xFFFF0000)

        ctrl.addr_w = 20  # as the bridge reports it
        AxiAnalyzerTransport(ctrl, 0xE0000, sample_base=0xF0000).connect()
        with self.assertRaisesRegex(ValueError, "20-bit"):
            AxiAnalyzerTransport(ctrl, 0, sample_base=0x100000).connect()
        self.assertEqual(ctrl.closed, 1)
        # Sharing a connected bridge: attach() does not connect the transport.
        ctrl.mem[0x10000] = 0x0005_494F
        ctrl.ops.clear()
        shared = AxiAnalyzerTransport(ctrl, 0x110000, owns_controller=False)
        with self.assertRaisesRegex(ValueError, "20-bit"):
            EioController(shared).attach()
        self.assertEqual(ctrl.ops, [])

    def test_split_sample_aperture_keeps_control_on_single_beats(self):
        ctrl = BurstAxiController()
        t = AxiAnalyzerTransport(ctrl, base=0x10000, sample_base=0x20000)
        ctrl.mem.update({0x10000: 0x4C41, 0x10004: 2, 0x20100: 7, 0x20104: 8})
        self.assertEqual(t.read_block(0, 2), [0x4C41, 2])
        self.assertEqual(t.read_window_block(0x0100, 2), [7, 8])
        self.assertEqual(ctrl.ops, [("r", 0x10000), ("r", 0x10004), ("burst", 0x20100, 2)])


class AxiAnalyzerTransportLifecycleTest(unittest.TestCase):
    def test_adapters_share_physical_transaction_lock(self):
        physical = Mock(spec=Transport)
        ctrl = EjtagAxiController(physical)
        first = AxiAnalyzerTransport(ctrl, owns_controller=False)
        second = AxiAnalyzerTransport(ctrl, base=0x10000, owns_controller=False)
        self.assertIs(first.transaction_lock(), second.transaction_lock())
        self.assertIs(first.transaction_lock(), physical.transaction_lock())

    def test_duck_typed_adapters_share_fallback_transaction_lock(self):
        ctrl = RecordingAxiController()
        first = AxiAnalyzerTransport(ctrl, owns_controller=False)
        second = AxiAnalyzerTransport(ctrl, owns_controller=False)
        self.assertIs(first.transaction_lock(), second.transaction_lock())

    def test_owned_controller_connect_close(self):
        ctrl = RecordingAxiController()
        t = AxiAnalyzerTransport(ctrl, base=0x1000)
        t.connect()
        t.close()
        self.assertEqual((ctrl.connected, ctrl.attached, ctrl.closed), (1, 0, 1))

    def test_shared_controller_attaches_and_leaves_open(self):
        ctrl = RecordingAxiController()
        t = AxiAnalyzerTransport(ctrl, base=0x1000, owns_controller=False)
        t.connect()
        t.close()
        self.assertEqual((ctrl.connected, ctrl.attached, ctrl.closed), (0, 1, 0))


class DeepCaptureOverAxiTest(unittest.TestCase):
    """The host's search for an EIO or a manager on the same bus reads odd
    addresses, which an AXI slave answers with SLVERR.  A deep buffer reaches
    0x8000 and 0xF000, where that search looks."""

    def _capture(self, depth: int, manager: bool | None, split: bool,
                 sample_port_given: bool = True) -> None:
        give_sample = split and sample_port_given
        base, sample_base = 0x40000, 0x50000
        ela = FakeAxiEla(base, sample_w=8, depth=depth, current=True)
        if split:
            samples = FakeAxiEla(sample_base, depth=depth)
            samples.regs = ela.regs
            control_read = ela.axi_read

            def split_read(addr: int) -> int:
                if addr >= sample_base:
                    return samples.axi_read(addr)
                if base + 0x100 <= addr < base + 0xFFF4:
                    raise AXIError(f"SLVERR at 0x{addr:X}")  # as fcapz_ela_axi
                return control_read(addr)

            ela.axi_read = split_read
        analyzer = Analyzer(
            AxiAnalyzerTransport(ela, base=base, sample_base=sample_base if give_sample else None),
            manager=manager)
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=1, posttrigger=depth - 2, sample_width=8, depth=depth,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF)))
        analyzer.arm()
        want = [(i * 7 + 1) & 0xFF for i in range(depth)]
        ela.complete_capture(want)
        self.assertEqual(analyzer.capture(timeout=1.0).samples, want)

    def test_deep_buffers_read_back(self):
        for depth in (4096, 8192):
            for manager in (None, False):
                for split in (False, True):
                    with self.subTest(depth=depth, manager=manager, split=split):
                        self._capture(depth, manager, split)

    def test_a_split_core_without_sample_base_is_an_error(self):
        with self.assertRaisesRegex(AXIError, "sample_base"):
            self._capture(16, None, True, sample_port_given=False)

    def test_a_single_core_has_slot_zero_only(self):
        for make in (Analyzer, EioController):
            with self.subTest(make=make.__name__):
                ctrl = RecordingAxiController()
                ctrl.mem[0] = 0x0005_4C41 if make is Analyzer else 0x0005_494F
                transport = AxiAnalyzerTransport(ctrl)
                make(transport, instance=0).connect()
                self.assertFalse([op for op in ctrl.ops if op[1] >= 0xF000], ctrl.ops)
                ctrl.ops.clear()
                with self.assertRaisesRegex(ValueError, "slot 3"):
                    make(transport, instance=3).connect()
                self.assertEqual([op for op in ctrl.ops if op[0] == "w"], [])

    def test_no_manager_or_eio_search(self):
        # With a DMA paused on the sample port, a DATA window read would wait.
        ctrl = RecordingAxiController()
        analyzer = Analyzer(AxiAnalyzerTransport(ctrl))
        self.assertFalse(analyzer._behind_manager())
        self.assertEqual(ctrl.ops, [])


class AnalyzerOverAxiTest(unittest.TestCase):
    """Acceptance 1-2: a real Analyzer works end-to-end over the AXI path."""

    BASE = 0x8000

    def _analyzer(self) -> tuple[Analyzer, FakeAxiEla]:
        ela = FakeAxiEla(self.BASE, sample_w=8, depth=16)
        analyzer = Analyzer(AxiAnalyzerTransport(ela, base=self.BASE))
        analyzer.connect()
        return analyzer, ela

    def test_probe_identity_and_features_over_axi(self):
        analyzer, ela = self._analyzer()
        info = analyzer.probe()
        self.assertEqual(info["core_id"], 0x4C41)
        self.assertEqual(info["version_minor"], 4)
        self.assertEqual(info["sample_width"], 8)
        self.assertEqual(info["depth"], 16)
        self.assertEqual(info["num_channels"], 1)
        self.assertEqual(info["trig_stages"], 1)
        self.assertTrue(info["has_decimation"])
        self.assertTrue(info["has_ext_trigger"])
        self.assertFalse(info["has_timestamp"])
        self.assertEqual(ela.connected, 1)

    def test_configure_arm_status_over_axi(self):
        analyzer, ela = self._analyzer()
        cfg = CaptureConfig(
            pretrigger=2,
            posttrigger=3,
            trigger=TriggerConfig(mode="value_match", value=0x20, mask=0xFF),
            sample_width=8,
            depth=16,
        )
        analyzer.configure(cfg)
        # Config landed 1:1 in the ELA register file (offset, not base+offset,
        # inside the model -- the base mapping is verified by the map tests).
        self.assertEqual(ela.regs[0x0014], 2)      # PRETRIG
        self.assertEqual(ela.regs[0x0018], 3)      # POSTTRIG
        self.assertEqual(ela.regs[0x0024], 0x20)   # TRIG_VALUE
        self.assertEqual(ela.regs[0x0028], 0xFF)   # TRIG_MASK

        analyzer.arm()
        status = analyzer.transport.read_reg(0x0008)
        self.assertTrue(status & FakeAxiEla.ARMED)
        self.assertFalse(status & FakeAxiEla.DONE)

        ela.complete_capture([0x1E, 0x1F, 0x20, 0x21, 0x22, 0x23])
        self.assertTrue(analyzer.wait_done(timeout=1.0))
        status = analyzer.transport.read_reg(0x0008)
        self.assertTrue(status & FakeAxiEla.DONE)
        self.assertTrue(status & FakeAxiEla.TRIGGERED)

    def test_sample_readback_through_data_window_over_axi(self):
        analyzer, ela = self._analyzer()
        expected = [0x1E, 0x1F, 0x20, 0x21, 0x22, 0x23]
        ela.complete_capture(expected)
        self.assertEqual(analyzer.transport.read_reg(0x001C), len(expected))
        got = analyzer.transport.read_block(0x0100, len(expected))
        self.assertEqual(got, expected)

    def test_capture_reads_from_split_sample_aperture(self):
        sample_base = 0x20000
        timestamp_base = 0x140  # 16 one-word sample slots above DATA_BASE
        rle_ctrl = 0x00A8
        run_lengths = [3, 1, 6]

        class SplitAxiEla(BurstFakeAxiEla):
            def axi_read(self, abs_addr: int) -> int:
                if sample_base <= abs_addr < sample_base + 0x10000:
                    offset = abs_addr - sample_base
                    assert offset >= self.DATA_BASE
                    if offset >= timestamp_base and self.regs.get(rle_ctrl, 0) & 2:
                        return run_lengths[(offset - timestamp_base) // 4] - 1
                    return self.regs.get(offset, 0)
                if self.base + self.DATA_BASE <= abs_addr < self.base + 0x10000:
                    return 0  # DATA and timestamps are absent on the control port
                return super().axi_read(abs_addr)

        # Model a split ELA with RLE support to exercise the host fallback.
        control_base = 0x10000
        ela = SplitAxiEla(control_base, current=True)
        ela.regs[0x00C4] = 16  # TIMESTAMP_W
        ela.regs[0x00CC] = 8   # RLE_W
        analyzer = Analyzer(AxiAnalyzerTransport(ela, control_base, sample_base=sample_base))
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16, rle=True,
            trigger=TriggerConfig(mode="value_match", value=0x20, mask=0xFF),
        ))
        analyzer.arm()
        ela.complete_capture([0x1F, 0x20, 0x21])
        timestamps = [0x1234, 0x1237, 0x123A]
        for i, timestamp in enumerate(timestamps):
            ela.regs[timestamp_base + i * 4] = timestamp
        capture = analyzer.capture()
        self.assertEqual(capture.samples, [0x1F, 0x20, 0x21])
        self.assertEqual(capture.timestamps, timestamps)
        self.assertEqual(capture.run_lengths, run_lengths)
        self.assertEqual(ela.regs[rle_ctrl], 1)

    def test_sample_readback_rejects_a_core_with_no_window(self):
        ela = FakeAxiEla(self.BASE)
        ela.regs[0x00E0] = 1 << 21  # CAPTURE_GEN, with DATA_OFFSET absent
        analyzer = Analyzer(AxiAnalyzerTransport(ela, base=self.BASE))
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=1,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=16,
        ))
        with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
            analyzer._read_data_words(4)

    def test_sample_readback_pages_before_lock_registers(self):
        lock_base = 0xFFF4
        data_offset = 0x00F4
        page_words = (lock_base - FakeAxiEla.DATA_BASE) // 4

        class PagedAxiEla(BurstFakeAxiEla):
            def axi_read(self, abs_addr: int) -> int:
                addr = self._off(abs_addr)
                if self.DATA_BASE <= addr < lock_base:
                    return self.regs.get(data_offset, 0) + (addr - self.DATA_BASE) // 4 + 1
                assert not lock_base <= addr < 0x10000, "sample read reached the lock"
                return super().axi_read(abs_addr)

        ela = PagedAxiEla(self.BASE, sample_w=32, depth=16384)
        ela.regs[0x00E0] = (1 << 31) | (1 << 21) | (1 << 20)
        analyzer = Analyzer(AxiAnalyzerTransport(ela, base=self.BASE))
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=1,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=32,
            depth=16384,
        ))
        self.assertEqual(analyzer._read_data_words(page_words + 2), list(range(1, page_words + 3)))
        self.assertEqual(ela.regs[data_offset], 0)


class AxiAnalyzerTransportBurstTest(unittest.TestCase):
    """read_block pulls the sample window as AXI4 read bursts."""

    def test_read_block_uses_single_burst_when_it_fits(self):
        ctrl = BurstAxiController()
        t = AxiAnalyzerTransport(ctrl, base=0x2000)
        for i in range(6):
            ctrl.mem[0x2100 + i * 4] = 0x1E + i
        got = t.read_block(0x0100, 6)
        self.assertEqual(got, [0x1E, 0x1F, 0x20, 0x21, 0x22, 0x23])
        # One burst at base+addr, no per-word reads.
        self.assertEqual(ctrl.ops, [("burst", 0x2100, 6)])

    def test_read_block_chunks_at_fifo_depth(self):
        ctrl = BurstAxiController(fifo_depth=4)
        t = AxiAnalyzerTransport(ctrl, base=0)
        for i in range(10):
            ctrl.mem[i * 4] = i
        got = t.read_block(0, 10)
        self.assertEqual(got, list(range(10)))
        self.assertEqual(
            ctrl.ops,
            [("burst", 0, 4), ("burst", 16, 4), ("burst", 32, 2)],
        )

    def test_read_block_rejects_an_unaligned_address_at_a_page_boundary(self):
        transport = AxiAnalyzerTransport(BurstAxiController())
        with self.assertRaisesRegex(ValueError, "word-aligned"):
            transport.read_block(0xFFF, 2)

    def test_read_block_splits_on_4k_boundary(self):
        # A burst may not cross a 4 KB boundary. Start 4 words before one.
        ctrl = BurstAxiController()  # no FIFO cap; only the 4 KB rule applies
        t = AxiAnalyzerTransport(ctrl, base=0)
        for i in range(8):
            ctrl.mem[0x0FF0 + i * 4] = 0xA0 + i
        got = t.read_block(0x0FF0, 8)
        self.assertEqual(got, [0xA0 + i for i in range(8)])
        self.assertEqual(
            ctrl.ops,
            [("burst", 0x0FF0, 4), ("burst", 0x1000, 4)],
        )

    def test_read_block_over_burst_stays_in_window_and_orders(self):
        base = 0x8000
        ela = BurstFakeAxiEla(base, sample_w=8, depth=16)
        t = AxiAnalyzerTransport(ela, base=base)
        expected = [0x1E, 0x1F, 0x20, 0x21, 0x22, 0x23]
        ela.complete_capture(expected)
        # Burst readback (via _off assertions) yields the same ordered window as
        # the per-word path -- and every beat lands inside the slave window.
        self.assertEqual(t.read_block(0x0100, len(expected)), expected)

    def test_no_burst_engine_falls_back_to_per_word(self):
        ctrl = RecordingAxiController()  # no burst_read attribute
        t = AxiAnalyzerTransport(ctrl, base=0x1000)
        for i in range(3):
            ctrl.mem[0x1100 + i * 4] = 0x50 + i
        self.assertEqual(t.read_block(0x0100, 3), [0x50, 0x51, 0x52])
        self.assertEqual([op[0] for op in ctrl.ops], ["r", "r", "r"])


class StreamAxiController(BurstAxiController):
    """BurstAxiController whose bridge reports the streaming read (FEATURES[24])."""

    def __init__(self, has_stream: bool, fifo_depth: int = 16) -> None:
        super().__init__(fifo_depth)
        self.has_stream = has_stream

    def stream_read(self, base_addr: int, count: int) -> list[int]:
        self.ops.append(("stream", base_addr, count))
        return [self.mem.get(base_addr + i * 4, 0) for i in range(count)]


class AxiAnalyzerTransportStreamTest(unittest.TestCase):
    """read_block streams a read longer than one burst when the bridge can."""

    def test_long_read_is_one_stream_read(self):
        ctrl = StreamAxiController(has_stream=True)
        t = AxiAnalyzerTransport(ctrl, base=0x4000)
        n = 600     # longer than a burst and across 4 KB
        for i in range(n):
            ctrl.mem[0x4F00 + i * 4] = 0x100 + i
        self.assertEqual(t.read_block(0x0F00, n), [0x100 + i for i in range(n)])
        # The bridge cuts the stream's bursts at 4 KB itself.
        self.assertEqual(ctrl.ops, [("stream", 0x4F00, n)])

    def test_read_of_one_burst_stays_a_burst(self):
        ctrl = StreamAxiController(has_stream=True)
        t = AxiAnalyzerTransport(ctrl, base=0)
        for i in range(16):
            ctrl.mem[0x100 + i * 4] = 0xFFFF_FF00 + i
        self.assertEqual(t.read_block(0x100, 16), [0xFFFF_FF00 + i for i in range(16)])
        self.assertEqual(ctrl.ops, [("burst", 0x100, 16)])

    def test_bridge_without_streaming_bursts(self):
        ctrl = StreamAxiController(has_stream=False)
        t = AxiAnalyzerTransport(ctrl, base=0)
        t.read_block(0, 40)
        self.assertEqual({op[0] for op in ctrl.ops}, {"burst"})


class FakeAxiEio(RecordingAxiController):
    """fcapz_eio_axil register map at ``base``: probe_out loops back to probe_in."""

    def __init__(self, base: int, *, in_w: int = 16, out_w: int = 8) -> None:
        super().__init__()
        self.base = base
        self.out = 0
        self.mem[base + 0x0000] = 0x0001_494F  # VERSION, core id "IO"
        self.mem[base + 0x0004] = in_w
        self.mem[base + 0x0008] = out_w

    def axi_read(self, addr: int) -> int:
        self.ops.append(("r", addr))
        if addr == self.base + 0x0010:   # IN[0]
            return self.out
        if addr == self.base + 0x0100:   # OUT[0]
            return self.out
        return self.mem.get(addr, 0)

    def axi_write(self, addr: int, value: int, wstrb: int = 0xF) -> int:
        self.ops.append(("w", addr, value))
        if addr == self.base + 0x0100:
            self.out = value & 0xFF
        return 0


class EioOverAxiTest(unittest.TestCase):
    """An unmodified EioController drives an AXI-attached EIO."""

    BASE = 0x1_0000

    def test_default_chain_controller_connects_and_loops_back(self):
        # EioController defaults to chain 3; over AXI there is no chain to
        # select, so that must not raise.
        eio_bus = FakeAxiEio(self.BASE)
        eio = EioController(AxiAnalyzerTransport(eio_bus, base=self.BASE))
        eio.connect()
        self.assertEqual((eio.core_id, eio.in_w, eio.out_w), (0x494F, 16, 8))
        eio.write_outputs(0xA5)
        self.assertEqual(eio.read_outputs(), 0xA5)
        self.assertEqual(eio.read_inputs(), 0xA5)
        self.assertIn(("w", self.BASE + 0x0100, 0xA5), eio_bus.ops)
        # Every access stayed inside the EIO's window.
        for op in eio_bus.ops:
            self.assertTrue(self.BASE <= op[1] < self.BASE + 0x1_0000, hex(op[1]))


class FakeMcpAxiBridge(BurstFakeAxiEla):
    ELA = 0x4000_0000
    EIO = 0x4001_0000
    SAMPLES = 0x4100_0000
    CAPTURE = [0x21, 0x22, 0x23]

    def __init__(self, transport, *, split: bool = True, addr_w: int = 32):
        super().__init__(self.ELA, current=True)
        self._transport = transport
        self.split = split
        self.addr_w = addr_w
        self.eio = FakeAxiEio(self.EIO)
        self.ops = []

    def connect(self) -> dict:
        super().connect()
        return {"addr_w": self.addr_w}

    def attach(self) -> dict:
        super().attach()
        return {"addr_w": self.addr_w}

    def axi_read(self, addr: int) -> int:
        self.ops.append(("read", addr))
        if self.EIO <= addr < self.EIO + 0x10000:
            return self.eio.axi_read(addr)
        if self.split and self.SAMPLES <= addr < self.SAMPLES + 0x10000:
            return super().axi_read(self.ELA + addr - self.SAMPLES)
        if self.split and self.ELA + self.DATA_BASE <= addr < self.ELA + 0x10000:
            return 0
        return super().axi_read(addr)

    def axi_write(self, addr: int, value: int, wstrb: int = 0xF) -> int:
        self.ops.append(("write", addr, value))
        if self.EIO <= addr < self.EIO + 0x10000:
            return self.eio.axi_write(addr, value, wstrb)
        result = super().axi_write(addr, value, wstrb)
        if addr == self.ELA + self.CTRL and value & self.C_ARM:
            self.complete_capture(self.CAPTURE)
        return result


class McpOverAxiTest(unittest.TestCase):
    def _session(self, *, split=True, addr_w=32, **permissions):
        transport = Mock(spec=Transport)
        bridge = FakeMcpAxiBridge(transport, split=split, addr_w=addr_w)
        session = FcapzMcpSession(capabilities=McpCapabilities(**permissions))
        factory = patch.object(session.rpc, "_build_transport", return_value=transport)
        builder = patch("fcapz.rpc.EjtagAxiController", return_value=bridge)
        self.addCleanup(factory.stop)
        self.addCleanup(builder.stop)
        self.addCleanup(session.shutdown)
        return session, bridge, factory.start(), builder.start()

    def test_capture_routes_control_and_samples_and_shares_eio_bridge(self):
        session, bridge, build, controller = self._session(
            allow_axi_write=True, allow_eio_write=True,
            axi_write_ranges=(
                (0x4000_0000, 0x4000_00FF),
                (0x4001_0100, 0x4001_0103),
            ),
        )
        connected = session.connect_core("ela", axi_base="0x40000000", sample_base=bridge.SAMPLES)
        self.assertEqual((connected["chain"], connected["sample_base"]), (4, bridge.SAMPLES))
        self.assertTrue(session.axi_connected)
        self.assertEqual(session.probe()["probe"]["depth"], 16)
        session.connect_core("eio", axi_base=bridge.EIO)
        session.eio_write(0xA5)
        self.assertEqual(session.eio_read()["value"], 0xA5)
        session.capture(config={"pretrigger": 1, "posttrigger": 1}, immediate=True)
        samples = session.last_capture["result"]["samples"]
        self.assertEqual([sample["value"] for sample in samples], bridge.CAPTURE)
        self.assertIn(("read", bridge.SAMPLES + bridge.DATA_BASE), bridge.ops)
        self.assertNotIn(("read", bridge.ELA + bridge.DATA_BASE), bridge.ops)
        self.assertIn(("write", bridge.ELA + bridge.CTRL, 1), bridge.ops)
        self.assertEqual(
            [core["axi_base"] for core in session.list_cores()["cores"]],
            [bridge.ELA, bridge.EIO],
        )
        build.assert_called_once()
        controller.assert_called_once()
        self.assertEqual((bridge.connected, bridge.attached), (1, 0))
        with self.assertRaisesRegex(ValueError, "close the AXI-attached cores"):
            session.axi_close()
        session.eio_close()
        self.assertEqual(bridge.closed, 0)
        session.close()
        self.assertEqual(bridge.closed, 1)

    def test_combined_ela_uses_the_control_aperture_for_data(self):
        session, bridge, _, _ = self._session(split=False, allow_axi_write=True)
        session.connect_core("ela", axi_base=bridge.ELA)
        session.capture(config={"pretrigger": 1, "posttrigger": 1}, immediate=True)
        samples = session.last_capture["result"]["samples"]
        self.assertEqual([sample["value"] for sample in samples], bridge.CAPTURE)
        self.assertIn(("read", bridge.ELA + bridge.DATA_BASE), bridge.ops)

    def test_first_eio_can_read_but_writes_require_axi_opt_in(self):
        session, bridge, _, _ = self._session(allow_eio_write=True)
        session.connect_core("eio", axi_base=bridge.EIO, chain=2)
        self.assertEqual(session.eio_read()["value"], 0)
        self.assertEqual(session.list_cores()["cores"][0]["axi_base"], bridge.EIO)
        self.assertEqual(session.axi_read(bridge.EIO)["value"], "0x0001494F")
        with self.assertRaisesRegex(PermissionError, "AXI writes are disabled"):
            session.eio_write(0x33)
        with self.assertRaisesRegex(ValueError, "target and chain"):
            session.connect_core("eio", axi_base=bridge.EIO, chain=4)
        self.assertEqual(session.eio_read()["value"], 0)
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))
        session.eio_close()
        session.axi_close()
        self.assertEqual(bridge.closed, 1)

    def test_addressed_eio_refuses_a_register_base(self):
        session, bridge, build, _ = self._session()
        with self.assertRaisesRegex(ValueError, "base_addr applies to a JTAG EIO"):
            session.connect_core("eio", axi_base=bridge.EIO, base_addr=0x8000)
        build.assert_not_called()
        self.assertEqual(bridge.ops, [])

    def test_eio_range_refusal_precedes_any_multiword_output_write(self):
        session, bridge, _, _ = self._session(
            allow_axi_write=True, allow_eio_write=True,
            axi_write_ranges=((0x4001_0100, 0x4001_0103),),
        )
        bridge.eio.mem[bridge.EIO + 8] = 64
        session.connect_core("eio", axi_base=bridge.EIO)
        with self.assertRaisesRegex(PermissionError, "outside the allowed range"):
            session.eio_write("0xFFFFFFFFFFFFFFFF")
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))

    def test_ela_probe_works_without_write_permission(self):
        session, bridge, _, _ = self._session()
        session.connect_core("ela", axi_base=bridge.ELA, sample_base=bridge.SAMPLES)
        self.assertEqual(session.probe()["probe"]["sample_width"], 8)
        self.assertTrue(session.capture_status()["ok"])
        with self.assertRaisesRegex(PermissionError, "AXI writes are disabled"):
            session.arm()
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))

    def test_capture_range_denial_does_not_change_hardware_state(self):
        session, bridge, _, _ = self._session(
            allow_axi_write=True,
            axi_write_ranges=((0x4000_0004, 0x4000_0007), (0x4000_0014, 0x4000_0017)),
        )
        session.connect_core("ela", axi_base=bridge.ELA, sample_base=bridge.SAMPLES)
        with self.assertRaisesRegex(PermissionError, "outside the allowed range"):
            session.capture(config={"pretrigger": 1, "posttrigger": 1}, immediate=True)
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))

    def test_segment_select_denial_comes_before_the_arm(self):
        # The readout writes SEG_SEL: refused only then, the core stays armed.
        session, bridge, _, _ = self._session(
            allow_axi_write=True,
            axi_write_ranges=((0x4000_0000, 0x4000_00BF), (0x4000_00C4, 0x4000_FFFF)),
        )
        session.connect_core("ela", axi_base=bridge.ELA, sample_base=bridge.SAMPLES)
        request = {"cmd": "capture", "pretrigger": 1, "posttrigger": 1, "immediate": True,
                   "sample_width": 8, "depth": 16}
        with self.assertRaisesRegex(PermissionError, "0x400000c0|0x400000C0"):
            session.rpc._handle({**request, "segments": True})
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))
        # A plain capture writes it only on a core with several segments.
        bridge.regs[0x00B8] = 4
        with self.assertRaisesRegex(PermissionError, "0x400000c0|0x400000C0"):
            session.rpc._handle(request)
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))
        # configure and arm on their own must not arm either.
        with self.assertRaisesRegex(PermissionError, "0x400000c0|0x400000C0"):
            session.rpc._handle({**request, "cmd": "configure"})
        self.assertFalse(any(op[0] == "write" for op in bridge.ops))
        bridge.regs[0x00B8] = 1
        self.assertTrue(session.rpc._handle(request)["ok"])

    def test_an_eio_backend_that_is_not_the_open_bridges_is_refused(self):
        session, bridge, _, _ = self._session()
        session.connect_core(
            "ela", backend="ftdi", axi_base=bridge.ELA, sample_base=bridge.SAMPLES
        )
        with self.assertRaisesRegex(ValueError, "target and chain"):
            session.connect_core("eio", backend="hw_server", axi_base=bridge.EIO)
        self.assertFalse(session.eio_connected)
        session.connect_core("eio", axi_base=bridge.EIO)  # omitted: the open one
        self.assertTrue(session.eio_connected)

    def test_a_base_string_is_hex_with_or_without_the_prefix(self):
        for text in ("40000000", "0x40000000", "0X4000_0000"):
            self.assertEqual(RpcServer._axi_core_base(text), 0x4000_0000)
        self.assertEqual(RpcServer._axi_core_base(0x4000_0000), 0x4000_0000)
        # Aligned both ways, so only the reading of the string tells.
        self.assertEqual(RpcServer._axi_core_base("40960000"), 0x4096_0000)
        with self.assertRaises(ValueError):
            RpcServer._axi_core_base("not an address")

    def test_rejected_jtag_eio_reconnect_preserves_the_axi_binding(self):
        session, bridge, _, _ = self._session()
        session.connect_core("ela", axi_base=bridge.ELA)
        session.connect_core("eio", axi_base=bridge.EIO)
        with self.assertRaisesRegex(ValueError, "specify axi_base"):
            session.connect_core("eio")
        self.assertEqual(session.eio_read()["value"], 0)
        self.assertEqual(bridge.closed, 0)

    def test_address_validation_precedes_open(self):
        session, bridge, _, controller = self._session()
        with self.assertRaisesRegex(ValueError, "64 KiB-aligned"):
            session.connect_core("ela", axi_base=bridge.ELA, sample_base=bridge.SAMPLES + 4)
        with self.assertRaisesRegex(ValueError, "only to an AXI ELA"):
            session.connect_core("eio", axi_base=bridge.EIO, sample_base=bridge.SAMPLES)
        with self.assertRaisesRegex(ValueError, "combined"):
            session.connect_core("ela", axi_base=bridge.ELA, sample_base=bridge.ELA)
        controller.assert_not_called()

    def test_wrong_id_and_bridge_address_width_are_rejected(self):
        session, bridge, _, _ = self._session(addr_w=31)
        with self.assertRaisesRegex(ValueError, "31-bit address space"):
            session.connect_core("ela", axi_base=bridge.ELA, sample_base=0x8000_0000)
        self.assertEqual(bridge.ops, [])
        self.assertEqual(bridge.closed, 1)
        with self.assertRaisesRegex(RuntimeError, "identity check failed"):
            session.connect_core("eio", axi_base=bridge.ELA)
        self.assertFalse(session.eio_connected)
        self.assertEqual(bridge.closed, 2)

    def _rpc_beside_a_jtag_ela(self):
        """An RPC server with a JTAG ELA open on the link the bridge shares."""
        session, bridge, build, _ = self._session()
        rpc = session.rpc
        rpc._analyzer = Mock(transport=bridge._transport)
        rpc._analyzer_target = {}
        return rpc, bridge, build

    def test_a_failed_axi_connect_leaves_the_shared_jtag_link_open(self):
        rpc, bridge, build = self._rpc_beside_a_jtag_ela()
        with self.assertRaisesRegex(RuntimeError, "identity check failed"):
            rpc._handle({"cmd": "eio_connect", "axi_base": bridge.ELA})
        with patch.object(bridge, "attach", side_effect=RuntimeError("no bridge")):
            with self.assertRaisesRegex(RuntimeError, "no bridge"):
                rpc._handle({"cmd": "eio_connect", "axi_base": bridge.EIO})
        build.assert_not_called()  # it was the ELA's link that was used
        self.assertEqual((bridge.attached, bridge.connected, bridge.closed), (1, 0, 0))
        bridge._transport.close.assert_not_called()
        self.assertIsNone(rpc._axi)

    def test_dropping_a_shared_bridge_leaves_the_jtag_link_open(self):
        rpc, bridge, _ = self._rpc_beside_a_jtag_ela()
        self.assertTrue(rpc._handle({"cmd": "eio_connect", "axi_base": bridge.EIO})["ok"])
        self.assertEqual(rpc._handle({"cmd": "eio_read"})["value"], 0)
        rpc._handle({"cmd": "eio_close"})
        rpc._handle({"cmd": "axi_close"})
        self.assertIsNone(rpc._axi)
        self.assertEqual(bridge.closed, 0)
        bridge._transport.close.assert_not_called()

    def test_a_failed_eio_reconnect_keeps_the_addressed_eio(self):
        rpc, bridge, _ = self._rpc_beside_a_jtag_ela()
        rpc._handle({"cmd": "eio_connect", "axi_base": bridge.EIO})
        bound = rpc._eio
        with self.assertRaisesRegex(RuntimeError, "identity check failed"):
            rpc._handle({"cmd": "eio_connect", "axi_base": bridge.ELA})
        self.assertIs(rpc._eio, bound)
        with patch("fcapz.rpc.EioController") as jtag_eio:
            jtag_eio.return_value.connect.side_effect = RuntimeError("no EIO")
            with self.assertRaisesRegex(RuntimeError, "no EIO"):
                rpc._handle({"cmd": "eio_connect", "chain": 3})
        self.assertIs(rpc._eio, bound)
        self.assertEqual(rpc._handle({"cmd": "eio_read"})["value"], 0)
        self.assertEqual(bridge.closed, 0)

    def test_an_addressed_core_refuses_what_its_bridge_cannot_give(self):
        session, bridge, build, _ = self._session()
        rpc = session.rpc
        for field in ({"instance": 0}, {"base_addr": 0x8000}):
            with self.subTest(**field), self.assertRaisesRegex(ValueError, "selected by address"):
                rpc._handle({"cmd": "eio_connect", "axi_base": bridge.EIO, **field})
        for request, message in (
            ({"cmd": "eio_connect", "axi_base": bridge.EIO, "sample_base": bridge.SAMPLES},
             "applies only to an AXI ELA"),
            ({"cmd": "connect", "axi_base": bridge.ELA, "sample_base": bridge.ELA},
             "omit sample_base"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                rpc._handle(request)
        build.assert_not_called()

        rpc._handle({"cmd": "connect", "axi_base": bridge.ELA, "tck_mhz": 10})
        with self.assertRaisesRegex(ValueError, "target and chain"):
            rpc._handle({"cmd": "eio_connect", "axi_base": bridge.EIO, "tck_mhz": 15})
        with self.assertRaisesRegex(ValueError, "already open for an addressed core"):
            rpc._handle({"cmd": "axi_connect"})
        self.assertEqual(bridge.closed, 0)
        rpc._handle({"cmd": "eio_connect", "axi_base": bridge.EIO, "tck_mhz": 10})
        build.assert_called_once()

    def test_a_sample_base_needs_an_axi_base(self):
        session, bridge, build, _ = self._session()
        with self.assertRaisesRegex(ValueError, "requires an AXI ELA address"):
            session.connect_core("ela", sample_base=bridge.SAMPLES)
        build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
