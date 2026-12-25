# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Another client that moves a readout selector (DATA_OFFSET, RLE_CTRL,
SEG_SEL) while a capture is read out: none of them moves CAPTURE_GEN."""

from __future__ import annotations

import unittest

from test_data_offset_host import _CAPTURE_GEN, _RLE_CTRL, ElaWindowTransport
from test_host_stack import _RingTransport

from fcapz.analyzer import Analyzer, CaptureChangedError, CaptureConfig, TriggerConfig

_STATUS = 0x0008
_CAPTURE_LEN = 0x001C
_SEG_SEL = 0x00C0
_SEG_START = 0x00C8


class _SharedCore(ElaWindowTransport):
    """*meddle()* runs once, before the *at*-th window read (0: never)."""

    at = 0
    meddle = staticmethod(lambda: None)

    def read_window_block(self, addr, words):
        self.at -= 1
        if self.at == 0:
            self.meddle()
        return super().read_window_block(addr, words)


def _analyzer(t, *, depth, rle=False, posttrigger=None):
    analyzer = Analyzer(t)
    analyzer.connect()
    analyzer.configure(CaptureConfig(
        pretrigger=1, posttrigger=depth - 2 if posttrigger is None else posttrigger,
        depth=depth, sample_width=8, rle=rle,
        trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
    ))
    analyzer.arm()
    return analyzer


class WindowSelectorTests(unittest.TestCase):
    DEEP = 20000  # two sample pages, two timestamp pages

    def shared(self, *, depth, rle=False, **kwargs):
        # Behind a manager, read through the window by read_window_block().
        t = _SharedCore(sample_w=8, depth=depth, capture_gen=True, managed=True,
                        burst=True, bursting=False, **kwargs)
        return _analyzer(t, depth=depth, rle=rle), t

    def test_undisturbed(self):
        analyzer, t = self.shared(depth=self.DEEP, timestamp_w=32, rle_w=16, rle=True)
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(result.samples, [k & 0xFF for k in range(self.DEEP)])
        self.assertEqual(len(result.timestamps), self.DEEP)
        self.assertEqual(len(result.run_lengths), self.DEEP)
        self.assertEqual((t.offset, t.regs[_RLE_CTRL]), (0, 1))

    def test_data_offset_moved_during_a_page(self):
        """The other client's page is left alone, also by the next readout."""
        for at in (1, 2, 3):
            with self.subTest(page=at):
                analyzer, t = self.shared(depth=self.DEEP, timestamp_w=32)
                t.at, t.meddle = at, lambda t=t: setattr(t, "offset", 7)
                with self.assertRaisesRegex(CaptureChangedError, "DATA_OFFSET"):
                    analyzer.capture(timeout=0.01)
                self.assertEqual(t.offset, 7)
                self.assertEqual(analyzer._window_dirty, {})

    def test_data_offset_moved_during_a_short_read(self):
        analyzer, t = self.shared(depth=64, timestamp_w=32)
        for at in (1, 2):
            with self.subTest(read=at):
                t.at, t.meddle = at, lambda: setattr(t, "offset", 7)
                with self.assertRaisesRegex(CaptureChangedError, "DATA_OFFSET"):
                    analyzer.capture(timeout=0.01)
                self.assertEqual(t.offset, 7)
                t.offset = 0
                self.assertEqual(len(analyzer.capture(timeout=0.01).samples), 64)

    def test_run_counts_deselected(self):
        """A configure() without run-length: writing RLE_CTRL back would turn
        run-length capture on for its arm."""
        for depth, at in ((64, 3), (self.DEEP, 5)):
            with self.subTest(depth=depth):
                analyzer, t = self.shared(depth=depth, timestamp_w=32, rle_w=16, rle=True)
                t.at, t.meddle = at, lambda t=t: t.write_reg(_RLE_CTRL, 0)
                with self.assertRaisesRegex(CaptureChangedError, "RLE_CTRL"):
                    analyzer.capture(timeout=0.01)
                self.assertEqual((t.regs[_RLE_CTRL], t.offset), (0, 0))
                self.assertEqual(analyzer._window_dirty, {})

    def test_run_counts_selected_during_the_timestamps(self):
        analyzer, t = self.shared(depth=64, timestamp_w=32, rle_w=16, rle=True)
        t.at, t.meddle = 2, lambda: t.write_reg(_RLE_CTRL, 3)
        with self.assertRaisesRegex(CaptureChangedError, "RLE_CTRL"):
            analyzer.capture(timeout=0.01)

    def test_a_moved_page_puts_the_run_count_select_back(self):
        analyzer, t = self.shared(depth=self.DEEP, timestamp_w=32, rle_w=16, rle=True)
        t.at, t.meddle = 5, lambda: setattr(t, "offset", 7)
        with self.assertRaisesRegex(CaptureChangedError, "DATA_OFFSET"):
            analyzer.capture(timeout=0.01)
        self.assertEqual((t.regs[_RLE_CTRL], t.offset), (1, 7))

    def test_an_interrupt_is_not_replaced_by_the_cleanup(self):
        """Ctrl-C in a page, with the session gone after it: the interrupt
        comes out, and the next readout puts the registers back."""
        for at in (2, 6):  # a sample page, a run-count page
            with self.subTest(page=at):
                analyzer, t = self.shared(
                    depth=self.DEEP, timestamp_w=32, rle_w=16, rle=True
                )
                read, write = t.read_reg, t.write_reg

                def gone(*_args):
                    raise ConnectionError("reconnect")

                def interrupt():
                    t.read_reg = t.write_reg = gone
                    raise KeyboardInterrupt

                t.at, t.meddle = at, interrupt
                with self.assertRaises(KeyboardInterrupt):
                    analyzer.capture(timeout=0.01)
                t.read_reg, t.write_reg = read, write
                self.assertNotEqual(t.offset, 0)
                result = analyzer.capture(timeout=0.01)
                self.assertEqual(result.samples[:3], [0, 1, 2])
                self.assertEqual((t.offset, t.regs[_RLE_CTRL]), (0, 1))


class SegmentSelectorTests(unittest.TestCase):
    def segmented(self):
        t = _RingTransport()
        t.bank = [0, 1, 2, 3]  # segment n holds samples 2n, 2n + 1
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=0, posttrigger=1, depth=1024, sample_width=8,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
        ))
        analyzer.arm()
        return analyzer, t

    def test_capture_reads_the_segment_it_reports(self):
        analyzer, _t = self.segmented()
        self.assertEqual(analyzer.capture_segment(3, timeout=0.01).samples, [6, 7])
        result = analyzer.capture(timeout=0.01)
        self.assertEqual((result.segment, result.samples), (0, [0, 1]))

    def test_seg_sel_moved_during_a_readout(self):
        analyzer, t = self.segmented()
        read = t.read_block

        def meddled(addr, words):
            t.regs[_SEG_SEL] = 1
            return read(addr, words)

        t.read_block = meddled
        for capture in (analyzer.capture, lambda timeout: analyzer.capture_segment(2, timeout)):
            with self.assertRaisesRegex(CaptureChangedError, "SEG_SEL"):
                capture(0.01)

    def test_one_segment_writes_no_seg_sel(self):
        t = _SharedCore(sample_w=8, depth=64, capture_gen=True)
        analyzer = _analyzer(t, depth=64)
        analyzer.capture(timeout=0.01)
        self.assertNotIn(_SEG_SEL, t.regs)


class NoCaptureGenTests(unittest.TestCase):
    """v0.4.x: no CAPTURE_GEN, so a re-arm shows in what it moves."""

    def test_rearmed_between_samples_and_timestamps(self):
        for addr, value in ((_STATUS, 0x1), (_CAPTURE_LEN, 63), (_SEG_START, 5)):
            with self.subTest(register=hex(addr)):
                t = _SharedCore(sample_w=8, depth=64, timestamp_w=32, data_offset=False)
                t.window = True
                analyzer = _analyzer(t, depth=64)
                self.assertEqual(len(analyzer.capture(timeout=0.01).samples), 64)
                self.assertNotIn(_CAPTURE_GEN, t.regs)
                t.at = 2
                t.meddle = lambda t=t, a=addr, v=value: t.regs.__setitem__(a, v)
                with self.assertRaises(CaptureChangedError):
                    analyzer.capture(timeout=0.01)


if __name__ == "__main__":
    unittest.main()
