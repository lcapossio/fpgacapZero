# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host side of the ELA's DATA_OFFSET: window reads past the 16-bit address
space (or the core manager's 0xF000) are paged."""

from __future__ import annotations

import unittest
from dataclasses import replace

from fcapz import _version_tuple
from fcapz.analyzer import (
    _FEATURE_STOR_QUAL,
    CORE_MANAGER_CORE_ID,
    Analyzer,
    CaptureChangedError,
    CaptureConfig,
    TriggerConfig,
)
from fcapz.transport import DataWindowError, Transport, check_data_window

_DATA_OFFSET = 0x00F4
_CAP_DATA_OFFSET = 1 << 20
_CAP_CAPTURE_GEN = 1 << 21
_CAPTURE_GEN = 0x00F8
_RLE_W = 0x00CC
_RLE_CTRL = 0x00A8
# fcapz_eio: VERSION, IN_W, OUT_W, IN[0].
_EIO_REGS = {0x0000: 0x0005_494F, 0x0004: 8, 0x0008: 8, 0x0010: 0xA5}


class ElaWindowTransport(Transport):
    """An ELA whose DATA / timestamp windows are modelled word by word.

    Window word ``k`` (DATA words first, then timestamp words) reads as
    ``0x1000_0000 + k``.  DATA_OFFSET moves every window read by its value,
    as the RTL does.  *burst* is the slot's burst wiring (``DESC_CAPS``);
    *bursting* whether this transport bursts ``read_block(0x0100)`` at all
    (OpenOCD does not; hw_server not for some sample widths).  *data_offset*
    is ``USER1_DATA_EN``: without it the window reads as zeros.
    *capture_gen* adds COMPARE_CAPS bit 21, which a core that reports bit 20
    has.  *eio* is ``EIO_EN=1``: ``fcapz_regbus_mux`` sends every address from
    0x8000 up to the EIO.  *rle_w* adds the run-length lane, whose counts read
    as the window words do while RLE_CTRL bit 1 selects them, and as 0 else.
    """

    def __init__(self, *, sample_w, depth, timestamp_w=0, data_offset=True,
                 managed=False, burst=False, bursting=None, capture_gen=False,
                 eio=False, rle_w=0):
        self.sample_w, self.depth, self.timestamp_w = sample_w, depth, timestamp_w
        self.words_per_sample = (sample_w + 31) // 32
        self.ts_words = ((timestamp_w or rle_w) + 31) // 32
        self.total_words = depth * (self.words_per_sample + self.ts_words)
        caps = 0x3_01FF | (1 << 19) | (_CAP_DATA_OFFSET if data_offset else 0)
        caps |= _CAP_CAPTURE_GEN if capture_gen else 0
        self.window = data_offset
        self.regs = {
            0x0000: ((_version_tuple()[0] & 0xFF) << 24)
            | ((_version_tuple()[1] & 0xFF) << 16) | 0x4C41,
            0x0008: 0x4,  # STATUS: done, until a reset
            0x000C: sample_w,
            0x0010: depth,
            0x001C: depth,  # CAPTURE_LEN
            0x003C: 0x0001_0164,
            0x00A4: 1,
            0x00B8: 1,
            0x00C4: timestamp_w,
            0x00E0: caps,
            _RLE_W: rle_w,
        }
        self.eio = dict(_EIO_REGS) if eio else None
        self.manager = {}
        if managed:
            self.manager = {
                0xF000: ((_version_tuple()[0] & 0xFF) << 24)
                | ((_version_tuple()[1] & 0xFF) << 16) | CORE_MANAGER_CORE_ID,
                0xF004: 1, 0xF008: 0, 0xF00C: 0, 0xF010: 0x3, 0xF014: 0,
                0xF01C: int(burst),  # DESC_CAPS
            }
        self.bursting = burst if bursting is None else bursting
        self.offset = 0
        self.offsets_written: list[int] = []
        self.window_reads: list[tuple[int, int]] = []
        self.burst_reads = 0

    def connect(self):
        return None

    def close(self):
        return None

    def select_chain(self, chain):
        return None

    def raw_dr_scan(self, bits, width, *, chain=None):
        return bits

    def _window_word(self, addr: int) -> int:
        if self.eio is not None and addr & 0x8000:
            return self.eio.get(addr & 0x7FFF, 0)
        if not self.window:
            return 0
        k = (addr - 0x0100) // 4 + self.offset
        if (
            self.regs[_RLE_W]
            and k >= self.depth * self.words_per_sample
            and not self.regs.get(_RLE_CTRL, 0) & 2
        ):
            return 0
        return 0x1000_0000 + k if k < self.total_words else 0

    def read_reg(self, addr):
        addr &= 0xFFFF
        if self.manager and 0xF000 <= addr < 0xF100:
            return self.manager.get(addr, 0)
        if addr == _DATA_OFFSET:
            return self.offset
        if addr >= 0x0100:
            return self._window_word(addr)
        return self.regs.get(addr, 0)

    def write_reg(self, addr, value):
        if addr in self.manager:
            self.manager[addr] = value
        elif addr == _DATA_OFFSET:
            if self.regs[0x00E0] & _CAP_DATA_OFFSET:
                self.offset = value
                self.offsets_written.append(value)
        elif addr < 0x0100:
            self.regs[addr] = value
            if addr == 0x0004:  # CTRL: an arm completes at once
                self.regs[0x0008] = 0x4 if value & 1 else 0
                if self.regs[0x00E0] & _CAP_CAPTURE_GEN:
                    self.regs[_CAPTURE_GEN] = self.regs.get(_CAPTURE_GEN, 0) + 1

    def bursts_data_window(self, *, timestamp=False):
        return self.bursting

    def read_block(self, addr, words):
        if addr == 0x0100 and self.bursting:  # a burst: no window limit
            self.burst_reads += 1
            return self._ram(words)
        return self.read_window_block(addr, words)

    def _ram(self, words):
        """The first *words* window words, by burst: no address decode."""
        return [0x1000_0000 + k for k in range(words)]

    def read_window_block(self, addr, words):
        check_data_window(addr, words, self.data_window_end)
        self.window_reads.append((addr, words))
        if not self.window:
            return [0] * words
        return [self._window_word(addr + 4 * i) for i in range(words)]


def capture(transport, *, instance=None, rle=False, stor_qual_mode=0):
    analyzer = Analyzer(transport, instance=instance)
    analyzer.connect()
    analyzer.configure(CaptureConfig(
        pretrigger=1, posttrigger=transport.depth - 2,
        trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
        sample_width=transport.sample_w, depth=transport.depth, rle=rle,
        stor_qual_mode=stor_qual_mode,
    ))
    analyzer.reset()
    analyzer.arm()
    return analyzer.capture(timeout=0.01)


class DataOffsetTests(unittest.TestCase):
    def test_managed_slot_past_manager_block_is_paged(self):
        """8-bit x 16384 behind a manager, no burst: the window would end at
        0x10100, past 0xF000.  Each page sets DATA_OFFSET; it ends at 0."""
        t = ElaWindowTransport(sample_w=8, depth=16384, managed=True)
        result = capture(t, instance=0)
        page = (0xF000 - 0x0100) // 4
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(16384)])
        self.assertEqual(t.offsets_written, [0, 0, page, 0])  # configure, pages, restore
        self.assertEqual(t.offset, 0)

    def test_window_that_fits_is_not_paged(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, managed=True)
        capture(t, instance=0)
        self.assertEqual(t.offsets_written, [0])  # configure only

    def test_core_without_data_offset_still_refuses(self):
        t = ElaWindowTransport(sample_w=8, depth=16384, managed=True, data_offset=False)
        with self.assertRaises(DataWindowError):
            capture(t, instance=0)
        self.assertEqual(t.offsets_written, [])

    def test_narrow_slot_reads_blocks_when_the_transport_says_they_are_stable(self):
        """8 bits x 16384 behind a manager, no burst, on a transport whose
        window blocks equal per-register reads (UDP READ_RANGE): two pages
        of block reads, no per-register window reads."""
        t = ElaWindowTransport(sample_w=8, depth=16384, managed=True)
        t.stable_window_blocks = True
        per_register = []
        read_reg = t.read_reg

        def spy(addr):
            if 0x0100 <= addr < 0xF000:
                per_register.append(addr)
            return read_reg(addr)

        t.read_reg = spy
        result = capture(t, instance=0)
        page = (0xF000 - 0x0100) // 4
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(16384)])
        self.assertEqual(t.window_reads, [(0x0100, page), (0x0100, 16384 - page)])
        self.assertEqual(t.offsets_written, [0, 0, page, 0])
        self.assertEqual(per_register, [])

    def test_narrow_slot_reads_registers_without_the_flag(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, managed=True)
        capture(t, instance=0)
        self.assertEqual(t.window_reads, [])

    def test_wide_managed_window_pages_through_the_window_reader(self):
        """256-bit samples read with read_window_block, never read_block(0x0100)."""
        t = ElaWindowTransport(sample_w=256, depth=2048, managed=True)
        result = capture(t, instance=0)
        self.assertEqual(len(result.samples), 2048)
        self.assertEqual(result.samples[-1] & 0xFFFF_FFFF, 0x1000_0000 + 2047 * 8)
        self.assertTrue(all(addr == 0x0100 for addr, _ in t.window_reads))
        self.assertEqual(t.burst_reads, 0)
        self.assertEqual(t.offset, 0)

    def test_timestamps_past_the_manager_block_are_paged(self):
        """8-bit x 16384 with 32-bit timestamps behind a manager, no burst: the
        timestamp window starts at 0x10100, which no 16-bit address reaches."""
        t = ElaWindowTransport(sample_w=8, depth=16384, timestamp_w=32, managed=True)
        result = capture(t, instance=0)
        self.assertEqual(result.timestamps[:2], [0x1000_0000 + 16384, 0x1000_0000 + 16385])
        self.assertEqual(result.timestamps[-1], 0x1000_0000 + 2 * 16384 - 1)
        page = (0xF000 - 0x0100) // 4
        self.assertIn(16384, t.offsets_written)
        self.assertIn(16384 + page, t.offsets_written)
        self.assertEqual(t.offset, 0)
        self.assertEqual(t.burst_reads, 0)

    def test_burst_slot_on_a_bursting_transport_is_one_burst(self):
        t = ElaWindowTransport(sample_w=8, depth=16384, managed=True, burst=True)
        result = capture(t, instance=0)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(16384)])
        self.assertEqual(t.burst_reads, 1)
        self.assertEqual(t.window_reads, [])
        self.assertEqual(t.offsets_written, [0])  # configure only

    def test_burst_slot_on_a_transport_that_does_not_burst_is_paged(self):
        """The slot has burst wiring but the transport reads read_block(0x0100)
        through the window: it is paged like a slot without wiring, not left to
        overrun the window (BUG-237)."""
        t = ElaWindowTransport(sample_w=8, depth=16384, managed=True, burst=True,
                               bursting=False)
        result = capture(t, instance=0)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(16384)])
        self.assertEqual(t.burst_reads, 0)
        page = (0xF000 - 0x0100) // 4
        self.assertEqual(t.offsets_written, [0, 0, page, 0])
        self.assertEqual(t.offset, 0)

    def test_offset_restored_when_a_page_fails(self):
        t = ElaWindowTransport(sample_w=256, depth=2048, managed=True)
        read = t.read_window_block
        offsets = []

        def broken(addr, words):
            offsets.append(t.offset)
            if t.offset:
                raise RuntimeError("cable unplugged")
            return read(addr, words)

        t.read_window_block = broken  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            capture(t, instance=0)
        self.assertGreater(offsets[-1], 0)
        self.assertEqual(t.offset, 0)

    def test_offset_is_left_alone_after_another_arm(self):
        """Another controller arms during page one, or the last page: the
        offset is its own from then on, so nothing here writes it again."""
        for page in (0, 1):
            with self.subTest(page=page):
                t = ElaWindowTransport(sample_w=256, depth=2048, managed=True, capture_gen=True)
                read = t.read_window_block

                def taken(addr, words, t=t, read=read, page=page):
                    out = read(addr, words)
                    if bool(t.offset) == bool(page):
                        t.regs[_CAPTURE_GEN] += 1
                        t.offset = 77
                        t.offsets_written.clear()
                    return out

                t.read_window_block = taken  # type: ignore[method-assign]
                with self.assertRaisesRegex(CaptureChangedError, "during the readout"):
                    capture(t, instance=0)
                self.assertEqual((t.offset, t.offsets_written), (77, []))


class FailedRestoreTests(unittest.TestCase):
    """A register that moves the window and could not be written back goes
    back before the next readout, whose short reads would not touch it."""

    def readouts(self, addr, restore, **kwargs):
        """A deep readout whose *addr* = *restore* write fails, then two of
        three samples each, the first with that write failing again."""
        rle = bool(kwargs.get("rle_w"))
        t = ElaWindowTransport(sample_w=8, depth=8192, eio=True, **kwargs)
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=1, posttrigger=8190, depth=8192, sample_width=8, rle=rle,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
        ))
        write = t.write_reg
        fail = True

        def flaky(a, value):
            if fail and (a, value) == (addr, restore) and t.read_reg(a) != restore:
                raise RuntimeError("link lost")
            write(a, value)

        t.write_reg = flaky  # type: ignore[method-assign]
        with self.assertRaisesRegex(RuntimeError, "link lost"):
            analyzer.capture(timeout=0.01)
        t.regs[0x001C] = 3
        with self.assertRaisesRegex(RuntimeError, "link lost"):
            analyzer.capture(timeout=0.01)
        fail = False
        return analyzer, t

    def test_data_offset(self):
        analyzer, t = self.readouts(_DATA_OFFSET, 0, timestamp_w=32)
        self.assertNotEqual(t.offset, 0)
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(result.samples, [0, 1, 2])
        self.assertEqual(result.timestamps, [0x1000_0000 + 8192 + k for k in range(3)])
        writes = len(t.offsets_written)
        analyzer._read_data_words(3)  # back for good: not written again
        self.assertEqual(len(t.offsets_written), writes)

    def test_run_count_select(self):
        """RLE_CTRL bit 1 left set returns counts as timestamps."""
        analyzer, t = self.readouts(_RLE_CTRL, 1, timestamp_w=32, rle_w=16)
        self.assertEqual(t.regs[_RLE_CTRL], 3)
        seen = []
        read = t.read_window_block

        def watched(addr, words):
            seen.append(t.regs[_RLE_CTRL])
            return read(addr, words)

        t.read_window_block = watched  # type: ignore[method-assign]
        analyzer.capture(timeout=0.01)
        self.assertEqual(seen, [1, 1, 3])  # samples, timestamps, run lengths
        self.assertEqual(t.regs[_RLE_CTRL], 1)

    def test_configure_forgets_it(self):
        """A run-length enable must not come back after rle=False."""
        analyzer, t = self.readouts(_RLE_CTRL, 1, timestamp_w=32, rle_w=16)
        analyzer.configure(CaptureConfig(
            pretrigger=1, posttrigger=8190, depth=8192, sample_width=8,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
        ))
        analyzer.capture(timeout=0.01)
        self.assertEqual(t.regs[_RLE_CTRL], 0)


class SharedEioTests(unittest.TestCase):
    """An ELA wrapper built with EIO_EN=1 (BUG-347): 0x8000 up is the EIO, so
    the window holds 8128 words; a read past them returned EIO registers as
    samples."""

    PAGE = (0x8000 - 0x0100) // 4

    def test_samples_past_the_eio_are_paged(self):
        t = ElaWindowTransport(sample_w=8, depth=8192, eio=True)
        result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(8192)])
        self.assertEqual(t.offsets_written, [0, 0, self.PAGE, 0])
        self.assertEqual(t.offset, 0)

    def test_without_an_eio_the_window_is_read_in_one_piece(self):
        """Paging writes DATA_OFFSET, which another program reading the same
        core shares, so a core without an EIO is not paged at 0x8000."""
        t = ElaWindowTransport(sample_w=8, depth=8192)
        result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(8192)])
        self.assertEqual(t.offsets_written, [0])  # configure only

    def test_window_below_the_eio_is_not_paged(self):
        t = ElaWindowTransport(sample_w=8, depth=4096, eio=True)
        capture(t)
        self.assertEqual(t.offsets_written, [0])  # configure only

    def test_wide_sample_across_the_eio(self):
        """160-bit samples: word 8128 is inside sample 1625."""
        t = ElaWindowTransport(sample_w=160, depth=2048, eio=True)
        result = capture(t)
        self.assertEqual(result.samples, [
            sum((0x1000_0000 + s * 5 + w) << (32 * w) for w in range(5)) for s in range(2048)
        ])
        self.assertEqual(t.offset, 0)

    def test_timestamps_across_and_past_the_eio(self):
        """The timestamp window starts at 0x4100 and runs past 0x8000 (depth
        4096), or starts past it (depth 8192 and up)."""
        for depth in (4096, 8192, 16384):
            for timestamp_w in (32, 48):
                with self.subTest(depth=depth, timestamp_w=timestamp_w):
                    t = ElaWindowTransport(sample_w=8, depth=depth,
                                           timestamp_w=timestamp_w, eio=True)
                    result = capture(t)
                    self.assertEqual(result.samples,
                                     [(0x1000_0000 + k) & 0xFF for k in range(depth)])
                    words = [0x1000_0000 + depth + k for k in range(depth * t.ts_words)]
                    if timestamp_w == 48:
                        words = [(lo | (hi << 32)) & ((1 << 48) - 1)
                                 for lo, hi in zip(words[::2], words[1::2])]
                    self.assertEqual(result.timestamps, words)
                    self.assertEqual(t.offset, 0)

    def test_run_lengths_past_the_eio(self):
        t = ElaWindowTransport(sample_w=8, depth=8192, rle_w=16, eio=True)
        result = capture(t, rle=True)
        self.assertEqual(result.run_lengths,
                         [((8192 + k) & 0xFFFF) + 1 for k in range(8192)])
        self.assertEqual(t.offset, 0)

    def test_run_lengths_alone_reach_the_eio(self):
        """At half that depth the samples end below 0x8000."""
        t = ElaWindowTransport(sample_w=8, depth=4096, rle_w=16, eio=True)
        result = capture(t, rle=True)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(4096)])
        self.assertEqual(result.run_lengths,
                         [((4096 + k) & 0xFFFF) + 1 for k in range(4096)])
        self.assertEqual(t.offset, 0)

    def test_the_eio_limit_ends_with_the_readout(self):
        """Also when the readout fails: a block read of EIO registers on the
        same transport is not a window read."""
        t = ElaWindowTransport(sample_w=8, depth=8192, eio=True)
        capture(t)
        self.assertEqual(t.read_block(0x8010, 1), [0xA5])
        t = ElaWindowTransport(sample_w=8, depth=8192, eio=True, data_offset=False)
        t.window = True
        with self.assertRaises(DataWindowError):
            capture(t)
        self.assertEqual(t.read_block(0x8010, 1), [0xA5])

    def test_burst_is_not_paged(self):
        t = ElaWindowTransport(sample_w=8, depth=8192, eio=True, managed=False)
        t.bursting = True
        result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(8192)])
        self.assertEqual((t.burst_reads, t.window_reads), (1, []))

    def test_without_an_eio_reads_the_same(self):
        t = ElaWindowTransport(sample_w=8, depth=8192, timestamp_w=32)
        result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(8192)])
        self.assertEqual(result.timestamps, [0x1000_0000 + 8192 + k for k in range(8192)])

    def test_eio_registers_still_read_after_a_capture(self):
        t = ElaWindowTransport(sample_w=8, depth=8192, eio=True)
        capture(t)
        self.assertEqual(t.read_reg(0x8010), 0xA5)

    def test_core_without_data_offset_refuses_past_an_eio(self):
        """A core older than DATA_OFFSET cannot page, so the capture is an
        error and not EIO registers."""
        t = ElaWindowTransport(sample_w=8, depth=8192, data_offset=False, eio=True)
        t.window = True
        with self.assertRaises(DataWindowError):
            capture(t)

    def test_core_without_data_offset_or_eio_reads_to_the_address_limit(self):
        for samples_zero in (False, True):
            t = ElaWindowTransport(sample_w=8, depth=8192, data_offset=False)
            t.window = True
            if samples_zero:
                t._window_word = lambda addr: 0  # type: ignore[method-assign]
            result = capture(t)
            self.assertEqual(len(result.samples), 8192)
            self.assertEqual(
                result.samples,
                [0 if samples_zero else (0x1000_0000 + k) & 0xFF for k in range(8192)],
            )


class NoDataWindowTests(unittest.TestCase):
    """A core built with USER1_DATA_EN=0 (BUG-263): its window reads zeros,
    so only a burst may read it."""

    def test_window_read_raises_instead_of_returning_zeros(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, data_offset=False,
                               capture_gen=True)
        with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
            capture(t)
        self.assertEqual(t.window_reads, [])

    def test_managed_slot_without_burst_raises(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, managed=True,
                               data_offset=False, capture_gen=True)
        with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
            capture(t, instance=0)
        self.assertEqual(t.window_reads, [])

    def test_wide_core_raises(self):
        t = ElaWindowTransport(sample_w=256, depth=64, managed=True,
                               data_offset=False, capture_gen=True)
        with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
            capture(t, instance=0)

    def test_burst_still_reads_it(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, managed=True, burst=True,
                               data_offset=False, capture_gen=True)
        result = capture(t, instance=0)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(1024)])
        self.assertEqual(t.burst_reads, 1)
        self.assertEqual(t.window_reads, [])

    def test_core_older_than_bit_21_is_read_as_before(self):
        """No bit 21: the core cannot report USER1_DATA_EN, so the window is
        read (this one has it)."""
        t = ElaWindowTransport(sample_w=8, depth=1024, data_offset=False)
        t.window = True
        result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(1024)])

    def test_timestamps_prove_an_unreported_missing_window(self):
        """v0.4.x with USER1_DATA_EN=0 sets neither bit 20 nor 21 (BUG-353).
        No two samples share a timestamp, so two that read 0 mean no window."""
        for timestamp_w in (32, 48):
            for bursting in (False, True):
                with self.subTest(timestamp_w=timestamp_w, bursting=bursting):
                    t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=timestamp_w,
                                           data_offset=False, bursting=bursting)
                    with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
                        capture(t)
                    self.assertEqual(t.window_reads, [])

    def test_samples_by_burst_do_not_need_the_window(self):
        """The same core read all by burst, samples and timestamps."""
        t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=32,
                               data_offset=False, bursting=True)
        t.read_timestamp_block = lambda addr, words, width: list(range(7, 7 + words))
        with self.assertNoLogs("fcapz.analyzer", "WARNING"):
            result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(1024)])
        self.assertEqual(result.timestamps, list(range(7, 7 + 1024)))
        self.assertEqual(t.window_reads, [])

    def test_a_transport_without_its_own_window_check_is_refused(self):
        """A minimal transport inherits read_window_block, which checks
        nothing: the analyzer must not read a missing window through it."""
        class Minimal(ElaWindowTransport):
            def read_block(self, addr, words):
                return [self.read_reg(addr + 4 * i) for i in range(words)]

            read_window_block = Transport.read_window_block

        for sample_w in (8, 64):
            for capture_gen in (False, True):
                with self.subTest(sample_w=sample_w, capture_gen=capture_gen):
                    t = Minimal(sample_w=sample_w, depth=64, timestamp_w=32,
                                data_offset=False, capture_gen=capture_gen)
                    with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
                        capture(t)

    def test_storage_qualification_can_repeat_a_timestamp(self):
        """Qualified samples can be a whole counter period apart, so two zero
        timestamps only warn there, and not when the samples read through the
        same window are not 0."""
        for samples in ([5, 6, 7], [0, 0, 0]):
            t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=32, data_offset=False)
            t.window = True
            t.regs[0x001C] = 3
            t.regs[0x003C] |= _FEATURE_STOR_QUAL
            words = {0x0100 + 4 * i: s for i, s in enumerate(samples)}
            t._window_word = (  # type: ignore[method-assign]
                lambda addr, w=words: w.get(addr, 0)
            )
            with self.subTest(samples=samples):
                if any(samples):
                    with self.assertNoLogs("fcapz.analyzer", "WARNING"):
                        result = capture(t, stor_qual_mode=2)
                else:
                    with self.assertLogs("fcapz.analyzer", "WARNING") as logs:
                        result = capture(t, stor_qual_mode=2)
                    self.assertEqual(len(logs.output), 1)
                    self.assertIn("every sample and timestamp reads 0", logs.output[0])
                self.assertEqual((result.samples, result.timestamps), (samples, [0, 0, 0]))

    def test_a_narrow_counter_can_repeat_a_timestamp(self):
        """The RTL builds a 16-bit counter, though only 32 and 48 are
        documented: decimation can space two samples by its whole period."""
        t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=16, data_offset=False)
        t.window = True
        t.regs[0x001C] = 3
        words = {0x0100: 5, 0x0104: 6, 0x0108: 7}
        t._window_word = lambda addr: words.get(addr, 0)  # type: ignore[method-assign]
        with self.assertNoLogs("fcapz.analyzer", "WARNING"):
            result = capture(t)
        self.assertEqual((result.samples, result.timestamps), ([5, 6, 7], [0, 0, 0]))

    def test_retained_history_can_repeat_a_timestamp(self):
        """A one-segment core keeps samples of the previous capture before the
        trigger, and those can be a whole counter period old."""
        t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=32, data_offset=False)
        t.window = True
        t.regs[0x001C] = 3
        ts_base = 0x0100 + 4 * 1024
        words = {0x0100: 42, 0x0104: 7, 0x0108: 99, ts_base + 8: 1}
        t._window_word = lambda addr: words.get(addr, 0)  # type: ignore[method-assign]
        with self.assertNoLogs("fcapz.analyzer", "WARNING"):
            result = capture(t)
        self.assertEqual((result.samples, result.timestamps), ([42, 7, 99], [0, 0, 1]))

    def test_a_missing_window_is_not_remembered_after_the_readout(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=32, data_offset=False)
        with self.assertRaises(DataWindowError):
            capture(t)
        self.assertEqual(t.data_window_end, 0x10000)

    def test_one_sample_from_a_missing_window_warns(self):
        """Also when only the timestamp needs the window (48 bits, with the
        samples read by burst)."""
        for timestamp_w, bursting, lanes in (
            (0, False, "sample"),
            (32, False, "sample and timestamp"),
            (48, True, "timestamp"),
        ):
            with self.subTest(timestamp_w=timestamp_w, bursting=bursting):
                t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=timestamp_w,
                                       data_offset=False, bursting=bursting)
                t.regs[0x001C] = 1
                with self.assertLogs("fcapz.analyzer", "WARNING") as logs:
                    capture(t)
                self.assertEqual(len(logs.output), 1)
                self.assertIn(f"every {lanes} reads 0", logs.output[0])

    def test_a_tiny_ela_is_not_taken_for_a_core_without_a_window(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, data_offset=False)
        t.regs[0x00E0] = 0x004A_01C3  # fcapz_ela_tiny, whose probes read 0
        with self.assertNoLogs("fcapz.analyzer", "WARNING"):
            self.assertEqual(capture(t).samples, [0] * 1024)

    def test_a_first_timestamp_of_zero_does_not_condemn_the_window(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=32, data_offset=False)
        t.window = True
        word = t._window_word
        ts_base = 0x0100 + 4 * 1024
        t._window_word = (  # type: ignore[method-assign]
            lambda addr: 0 if addr == ts_base else word(addr)
        )
        result = capture(t)
        self.assertEqual(result.samples, [(0x1000_0000 + k) & 0xFF for k in range(1024)])
        self.assertEqual(result.timestamps[:2], [0, 0x1000_0000 + 1025])

    def test_one_sample_proves_nothing(self):
        t = ElaWindowTransport(sample_w=8, depth=1024, timestamp_w=32, data_offset=False)
        t.window = True
        t.regs[0x001C] = 1
        t._window_word = (  # type: ignore[method-assign]
            lambda addr: 7 if addr == 0x0100 else 0
        )
        with self.assertNoLogs("fcapz.analyzer", "WARNING"):
            self.assertEqual(capture(t).timestamps, [0])

    def test_all_zero_samples_without_timestamps_warn(self):
        """Nothing proves these wrong, so they are returned with a warning."""
        t = ElaWindowTransport(sample_w=8, depth=1024, data_offset=False)
        with self.assertLogs("fcapz.analyzer", "WARNING") as logs:
            result = capture(t)
        self.assertEqual(result.samples, [0] * 1024)
        self.assertIn("USER1_DATA_EN=0", logs.output[0])

    def test_check_data_window_at_base(self):
        with self.assertRaisesRegex(DataWindowError, "USER1_DATA_EN=0"):
            check_data_window(0x0100, 1, 0x0100)
        check_data_window(0x0100, 0, 0x0100)
        check_data_window(0x0040, 4, 0x0100)


class OldCoreHistoryTests(unittest.TestCase):
    """v0.4.x cores can put old samples in a capture, depending on the state
    they are armed in.  Checked against their RTL: one segment goes wrong when
    armed while DONE, segment 0 of several unless armed while DONE."""

    OLD_HISTORY = "before the trigger can be old"
    OLD_SEGMENT = "segment 0 can hold old samples"

    def analyzer(self, *, segments=1, pretrigger=1, caps=0x3_01FF):
        t = ElaWindowTransport(sample_w=8, depth=64, data_offset=False)
        t.window = True
        t.regs[0x00E0] = caps
        t.regs[0x00B8] = segments
        a = Analyzer(t)
        a.connect()
        a.configure(CaptureConfig(
            pretrigger=pretrigger, posttrigger=8,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
            sample_width=8, depth=64,
        ))
        return a

    def check(self, warning, read):
        if warning is None:
            with self.assertNoLogs("fcapz.analyzer", "WARNING"):
                read()
        else:
            with self.assertLogs("fcapz.analyzer", "WARNING") as logs:
                read()
            self.assertEqual(len(logs.output), 1)
            self.assertIn(warning, logs.output[0])

    def test_one_segment(self):
        a = self.analyzer()
        self.check(self.OLD_HISTORY, a.capture)  # armed by someone else
        a.arm()  # while DONE
        self.check(self.OLD_HISTORY, a.capture)
        for reset in (a.reset, a.force_idle):
            reset()
            a.arm()
            self.check(None, a.capture)
            a.arm()
            self.check(self.OLD_HISTORY, a.capture)

    def test_one_segment_armed_while_still_armed(self):
        """It may finish between the STATUS read and the arm."""
        a = self.analyzer()
        a.transport.regs[0x0008] = 0x1
        a.arm()
        self.check(self.OLD_HISTORY, a.capture)

    def test_continuous_capture_resets_nothing_in_between(self):
        a = self.analyzer()
        results = a.capture_continuous(2, force_idle=True)
        self.check(None, lambda: next(results))
        self.check(self.OLD_HISTORY, lambda: next(results))

    def test_a_core_that_arms_itself_on_a_reset_has_no_history(self):
        """With startup_arm the reset arms the core: no arm() follows."""
        a = self.analyzer()
        for reset in (a.reset, a.force_idle):
            a.arm()  # while DONE
            reset()
            a.transport.regs[0x0008] = 0x4
            self.check(None, a.capture)

    def test_no_pretrigger_has_no_history(self):
        a = self.analyzer(pretrigger=0)
        a.arm()
        self.check(None, a.capture)

    def test_several_segments(self):
        a = self.analyzer(segments=2)
        self.check(self.OLD_SEGMENT, lambda: a.capture_segment(0))
        a.reset()
        a.arm()
        self.check(self.OLD_SEGMENT, lambda: a.capture_segment(0))
        self.check(self.OLD_SEGMENT, a.capture)
        self.check(None, lambda: a.capture_segment(1))
        a.arm()  # while DONE
        self.check(None, lambda: a.capture_segment(0))

    def test_several_segments_armed_before_they_all_finished(self):
        """DONE with ARMED set: segments still wait (0x1 none finished yet)."""
        for status in (0x1, 0x5, 0x7):
            with self.subTest(status=hex(status)):
                a = self.analyzer(segments=2)
                a.transport.regs[0x0008] = status
                a.arm()
                self.assertIsNone(a._armed_from)
                self.check(self.OLD_SEGMENT, lambda: a.capture_segment(0))

    def test_done_right_after_a_reset_is_not_trusted(self):
        """It is a startup_arm capture, or a STATUS from before the reset."""
        for segments, warning in ((1, self.OLD_HISTORY), (2, self.OLD_SEGMENT)):
            with self.subTest(segments=segments):
                a = self.analyzer(segments=segments)
                a.reset()
                a.transport.regs[0x0008] = 0x4
                a.arm()
                self.assertIsNone(a._armed_from)
                self.check(warning, lambda: a.capture_segment(0))

    def test_a_reset_with_startup_arm_is_not_idle(self):
        """The core arms itself after the reset, maybe after the STATUS read
        that arm() takes as idle; also before configure() sets STARTUP_ARM."""
        for configured in (True, False):
            for command in ("reset", "force_idle"):
                for status in (0x0, 0x4):
                    with self.subTest(configured=configured, command=command,
                                      status=hex(status)):
                        a = self.analyzer()
                        if configured:
                            a.configure(replace(a._config, startup_arm=True))
                            getattr(a, command)()
                        else:
                            config = a._config
                            a._config = None
                            getattr(a, command)()
                            a.configure(config)
                        self.assertEqual(a._armed_from, "startup")
                        a.transport.regs[0x0008] = 0x4
                        self.check(None, a.capture)  # its own arm, from idle
                        a.transport.regs[0x0008] = status
                        a.arm()
                        self.assertIsNone(a._armed_from)
                        self.check(self.OLD_HISTORY, a.capture)

    def test_segments_after_a_startup_arm_reset_warn(self):
        a = self.analyzer(segments=2)
        a.configure(replace(a._config, startup_arm=True))
        a.reset()
        a.transport.regs[0x0008] = 0x4
        self.check(self.OLD_SEGMENT, lambda: a.capture_segment(0))

    def test_the_startup_arm_written_counts_not_the_config_object(self):
        """The caller can change the config object after configure()."""
        for written in (True, False):
            with self.subTest(written=written):
                a = self.analyzer()
                config = replace(a._config, startup_arm=written)
                a.configure(config)
                config.startup_arm = not written
                a.reset()
                self.assertEqual(a._armed_from, "startup" if written else "reset")

    def test_the_startup_arm_is_read_once_in_configure(self):
        """The value saved is the one written, even if the object changes
        during the write."""
        a = self.analyzer()
        config = replace(a._config, startup_arm=True)
        write_reg = a.transport.write_reg

        def write(addr, value):
            write_reg(addr, value)
            if addr == 0x00D8:
                config.startup_arm = False

        a.transport.write_reg = write
        a.configure(config)
        a.transport.write_reg = write_reg
        config.startup_arm = True
        a.reset()
        self.assertEqual(a._armed_from, "startup")

    def test_a_reconnect_forgets_the_startup_arm_written(self):
        """The connect may have reprogrammed the FPGA to its build default."""
        for connect in ("connect", "attach"):
            with self.subTest(connect=connect):
                a = self.analyzer()  # configured with startup_arm off
                getattr(a, connect)()
                self.assertIsNotNone(a._config)  # same slot: kept
                a.reset()
                self.assertEqual(a._armed_from, "startup")
                a.configure(a._config)
                a.reset()
                self.assertEqual(a._armed_from, "reset")

    def test_a_failed_command_leaves_the_arm_unknown(self):
        """The capture before it may still be the one read."""
        for segments, warning in ((1, self.OLD_HISTORY), (2, self.OLD_SEGMENT)):
            for command in ("reset", "force_idle", "arm"):
                with self.subTest(segments=segments, command=command):
                    a = self.analyzer(segments=segments)
                    status = 0x0 if (segments, command) == (1, "arm") else 0x4
                    a.transport.regs[0x0008] = status
                    # Trusted before, so the failed write must clear it.
                    a._armed_from = "idle" if segments == 1 else "done"
                    write_reg = a.transport.write_reg

                    def refuse(addr, value, write_reg=write_reg):
                        if addr == 0x0004:
                            raise RuntimeError("rejected")
                        write_reg(addr, value)

                    a.transport.write_reg = refuse
                    with self.assertRaisesRegex(RuntimeError, "rejected"):
                        getattr(a, command)()
                    a.transport.write_reg = write_reg
                    a.transport.regs[0x0008] = 0x4  # that capture has finished
                    self.check(warning, lambda: a.capture_segment(0))

    def test_a_new_connection_forgets_the_arm(self):
        for connect in ("connect", "attach"):
            with self.subTest(connect=connect):
                a = self.analyzer()
                a.reset()
                a.arm()
                self.check(None, a.capture)
                config = a._config
                getattr(a, connect)()
                a.configure(config)
                self.check(self.OLD_HISTORY, a.capture)

    def test_arm_reads_status_once(self):
        """On these cores the time from a RESET to the ARM decides which
        samples are lost, so the check must not add an access.  A core with
        CAPTURE_GEN (caps bit 21) loses none: there arm() reads the settings
        back first, with or without a reset."""
        for caps, reset in ((0x3_01FF, True), (0x7A_01FF, True), (0x7A_01FF, False)):
            with self.subTest(caps=hex(caps), reset=reset):
                a = self.analyzer(caps=caps)
                if reset:
                    a.reset()
                ops = []
                read_reg, write_reg = a.transport.read_reg, a.transport.write_reg

                def read(addr, ops=ops, read_reg=read_reg):
                    ops.append(("r", addr))
                    return read_reg(addr)

                def write(addr, value, ops=ops, write_reg=write_reg):
                    ops.append(("w", addr, value))
                    write_reg(addr, value)

                a.transport.read_reg, a.transport.write_reg = read, write
                a.arm()
                # As at 2f108203: CAPTURE_GEN (0xF8) only where caps bit 21 has it.
                gen = [("r", 0x00F8)] if caps & (1 << 21) else []
                tail = [("r", 0x0008), ("w", 0x0004, 0x1), *gen]
                self.assertEqual(ops[-len(tail):], tail)
                before = ops[:-len(tail)]
                if gen:
                    self.assertEqual(before[:2], [*gen, ("r", 0x0014)])
                    self.assertNotIn(("r", 0x0008), before)
                    self.assertEqual([op for op in before if op[0] == "w"], [])
                else:
                    self.assertEqual(before, [])

    def test_current_cores_do_not_warn(self):
        """v0.5 without and with the window, and the tiny ELA."""
        for caps in (0x6A_01FF, 0x7A_01FF, 0x4A_01C3):
            for segments in (1, 2):
                with self.subTest(caps=hex(caps), segments=segments):
                    a = self.analyzer(segments=segments, caps=caps)
                    a.transport.bursting = True
                    a.arm()
                    self.check(None, lambda: a.capture_segment(0))

    def test_another_slot_forgets_the_arm(self):
        a = self.analyzer()
        a.reset()
        a.arm()
        config = a._config
        a.select_instance(1)
        a._config, a._hw_compare_caps = config, 0x3_01FF
        self.check(self.OLD_HISTORY, lambda: a._warn_old_capture(None))


class SlowSampleClockTransport(ElaWindowTransport):
    """v0.3.0 window reads cross into the sample clock and back.  With that
    clock slow, a read returns the word the previous read asked for."""

    def __init__(self, **kwargs):
        super().__init__(depth=1024, data_offset=False, bursting=True, **kwargs)
        self.regs[0x00E0] = 0
        self.regs[0x001C] = 1000
        self.window = True
        self.word = 0

    def read_reg(self, addr):
        if not 0x0100 <= addr < 0xF000:
            return super().read_reg(addr)
        self.word, previous = self._window_word(addr), self.word
        return previous

    def read_window_block(self, addr, words):
        return [self.read_reg(addr + 4 * i) for i in range(words)]


class PipelinedSlowTransport(SlowSampleClockTransport):
    """The same over hw_server, which reads many registers in one sequence."""

    def read_regs_pipelined_user1(self, addrs):
        assert len(addrs) <= 512
        return [self.read_reg(a) for a in addrs]

    def read_reg_stable(self, addr):
        assert not 0x0100 <= addr < 0xF000, "a window word read on its own"
        return self.read_reg(addr)


class FirstBurstEngineTests(unittest.TestCase):
    """v0.3.0 has no COMPARE_CAPS (it reads 0).  Its burst returns samples from
    the first scan, which the host discards, and never timestamps (BUG-353)."""

    def test_it_is_read_through_the_window_each_word_twice(self):
        for cls in (SlowSampleClockTransport, PipelinedSlowTransport):
            for sample_w in (8, 64):
                with self.subTest(cls=cls.__name__, sample_w=sample_w):
                    t = cls(sample_w=sample_w, timestamp_w=32)
                    wps = (sample_w + 31) // 32
                    with self.assertLogs("fcapz.analyzer", "WARNING"):
                        result = capture(t)
                    self.assertEqual(t.burst_reads, 0)
                    self.assertEqual(
                        [s & 0xFF for s in result.samples],
                        [(0x1000_0000 + wps * k) & 0xFF for k in range(1000)],
                    )
                    self.assertEqual(
                        result.timestamps,
                        [0x1000_0000 + wps * 1024 + k for k in range(1000)],
                    )

    def test_every_capture_warns_once(self):
        """Nothing in the data tells a wrong v0.3.0 capture from a right one."""
        for timestamp_w in (0, 32, 48):
            with self.subTest(timestamp_w=timestamp_w):
                t = SlowSampleClockTransport(sample_w=8, timestamp_w=timestamp_w)
                with self.assertLogs("fcapz.analyzer", "WARNING") as logs:
                    capture(t)
                self.assertEqual(len(logs.output), 1)
                self.assertIn("v0.3.0 or older", logs.output[0])
                self.assertEqual("2**32" in logs.output[0], timestamp_w > 32)

    def test_samples_like_a_manager_block_do_not_hide_the_version(self):
        """Old samples at 0xF000 that spell a one-slot manager: still no burst
        and still the warning."""
        t = ElaWindowTransport(sample_w=16, depth=16384, data_offset=False, bursting=True)
        t.window = True
        t.regs[0x00E0] = 0
        t.regs[0x001C] = 3
        block = dict(zip(range(0xF000, 0xF014, 4), (CORE_MANAGER_CORE_ID, 1, 0, 0, 1)))
        word = t._window_word
        t._window_word = (  # type: ignore[method-assign]
            lambda addr: block.get(addr, word(addr) & 0xFFFF)
        )
        with self.assertLogs("fcapz.analyzer", "WARNING") as logs:
            self.assertEqual(capture(t).samples, [0, 1, 2])
        self.assertIn("v0.3.0 or older", logs.output[0])
        self.assertEqual(t.burst_reads, 0)

    def test_a_slow_window_is_not_taken_for_an_eio(self):
        """The EIO probe reads the window too: late words must not look like
        an EIO's ID and the 0 after it."""
        t = SlowSampleClockTransport(sample_w=8, timestamp_w=0)
        t.depth = t.total_words = t.regs[0x0010] = t.regs[0x001C] = 8192
        t.word = 5
        t._window_word = lambda addr: 0  # type: ignore[method-assign]
        with self.assertLogs("fcapz.analyzer", "WARNING"):
            self.assertEqual(capture(t).samples, [0] * 8192)


if __name__ == "__main__":
    unittest.main()
