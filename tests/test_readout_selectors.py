# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Another client that moves a readout selector (DATA_OFFSET, RLE_CTRL,
SEG_SEL) while a capture is read out: none of them moves CAPTURE_GEN."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from test_data_offset_host import _CAPTURE_GEN, _RLE_CTRL, ElaWindowTransport
from test_host_stack import _RingTransport

from fcapz.analyzer import (
    Analyzer,
    CaptureChangedError,
    CaptureConfig,
    LockLostError,
    TriggerConfig,
)

_STATUS = 0x0008
_CAPTURE_LEN = 0x001C
_SEG_SEL = 0x00C0
_SEG_START = 0x00C8
_STREAM_STATUS = 0x00FC
_DATA_OFFSET = 0x00F4


class _SharedCore(ElaWindowTransport):
    """*meddle()* runs once, before the *at*-th window read (0: never)."""

    at = 0
    meddle = staticmethod(lambda: None)
    after = staticmethod(lambda: None)  # once, right after that read

    def read_window_block(self, addr, words):
        self.at -= 1
        if self.at == 0:
            self.meddle()
        out = super().read_window_block(addr, words)
        if self.at == 0:
            self.after()
        return out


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

    def test_a_page_put_back_during_the_read(self):
        """The other client was in its own page when this read began."""
        analyzer, t = self.shared(depth=64, timestamp_w=32)
        read = t.read_reg

        def moved(addr):
            if addr == _CAPTURE_LEN:  # after the readout began, before its reads
                t.write_reg(_DATA_OFFSET, 7)
            return read(addr)

        t.at, t.after = 1, lambda: t.write_reg(_DATA_OFFSET, 0)
        with patch.object(t, "read_reg", moved):
            with self.assertRaisesRegex(CaptureChangedError, "DATA_OFFSET"):
                analyzer.capture(timeout=0.01)

    def test_run_counts_put_back_during_the_timestamps(self):
        analyzer, t = self.shared(depth=64, timestamp_w=32, rle_w=16, rle=True)
        t.at, t.after = 1, lambda: t.write_reg(_RLE_CTRL, 3)
        read = t.read_window_block

        def block(addr, words):
            out = read(addr, words)
            if t.at == -1:  # the timestamps, which these were not
                t.write_reg(_RLE_CTRL, 1)
            return out

        t.read_window_block = block
        with self.assertRaisesRegex(CaptureChangedError, "RLE_CTRL"):
            analyzer.capture(timeout=0.01)

    def test_a_page_left_behind(self):
        """By a client that died in a page: the first readout works, not only
        the one after the next arm."""
        for depth in (64, self.DEEP):
            with self.subTest(depth=depth):
                analyzer, t = self.shared(depth=depth, timestamp_w=32, rle_w=16, rle=True)
                want = analyzer.capture(timeout=0.01)
                t.write_reg(_DATA_OFFSET, 7)
                got = analyzer.capture(timeout=0.01)
                self.assertEqual(got.samples, want.samples)
                self.assertEqual(got.timestamps, want.timestamps)
                self.assertEqual((t.offset, t.regs[_RLE_CTRL]), (0, 1))

    def test_run_counts_left_selected_by_another_client(self):
        """RLE_CTRL also holds run-length enable, which another client may
        have configured since: the readout raises instead of writing it."""
        for depth in (64, self.DEEP):
            with self.subTest(depth=depth):
                analyzer, t = self.shared(depth=depth, timestamp_w=32, rle_w=16, rle=True)
                t.write_reg(_RLE_CTRL, 3)
                writes, write = [], t.write_reg
                t.write_reg = lambda a, v, w=write: (writes.append(a), w(a, v))
                with self.assertRaisesRegex(CaptureChangedError, "configure"):
                    analyzer.capture(timeout=0.01)
                self.assertNotIn(_RLE_CTRL, writes)
                self.assertEqual(t.regs[_RLE_CTRL], 3)

    def test_a_configure_between_the_read_and_the_write_is_kept(self):
        """Another client turns run-length capture on while this readout
        starts: nothing of this readout turns it off again."""
        t = _SharedCore(sample_w=8, depth=64, capture_gen=True, rle_w=16)
        analyzer = _analyzer(t, depth=64)
        t.write_reg(_RLE_CTRL, 2)  # a run-count select another client left
        read = t.read_reg

        def configured_meanwhile(addr):
            value = read(addr)
            if addr == _RLE_CTRL:
                t.read_reg = read
                t.regs[_RLE_CTRL] = 1  # the other client's configure()
            return value

        writes, write = [], t.write_reg
        t.read_reg = configured_meanwhile
        t.write_reg = lambda a, v: (writes.append((a, v)), write(a, v))
        analyzer.capture(timeout=0.01)
        self.assertEqual([w for w in writes if w[0] == _RLE_CTRL], [])
        self.assertTrue(t.regs[_RLE_CTRL] & 1 or t.regs[_RLE_CTRL] == 2)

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

    def test_seg_sel_moved_and_put_back_across_window_reads(self):
        """Each window read checks SEG_SEL, not only the end of the readout."""
        analyzer, t = self.segmented()
        t.regs[0xC4] = 32  # timestamps, which tell the segments apart
        read, block = t.read_reg, t.read_block

        def meddled(addr):
            if addr == _CAPTURE_LEN:
                t.regs[_SEG_SEL] = 1
            return read(addr)

        def by_segment(addr, words):
            if addr == 0x100:
                return block(addr, words)
            return [100 * t.regs[_SEG_SEL] + i for i in range(words)]

        t.read_reg, t.read_block = meddled, by_segment
        run_lengths = analyzer._read_run_lengths

        def put_back(total):
            t.regs[_SEG_SEL] = 0
            return run_lengths(total)

        with patch.object(analyzer, "_read_run_lengths", put_back):
            with self.assertRaisesRegex(CaptureChangedError, "SEG_SEL"):
                analyzer.capture(timeout=0.01)

    def test_a_lost_lock_leaves_the_selectors_alone(self):
        for one_segment in (False, True):
            with self.subTest(one_segment=one_segment):
                if one_segment:
                    t = _SharedCore(sample_w=8, depth=64, capture_gen=True)
                    analyzer = _analyzer(t, depth=64)
                    t.write_reg(_DATA_OFFSET, 7)
                else:
                    analyzer, t = self.segmented()
                    t.regs[_SEG_SEL] = 3
                writes, write = [], t.write_reg
                t.write_reg = lambda a, v, w=write, log=writes: (log.append(a), w(a, v))
                with patch.object(analyzer, "_check_lock_held", side_effect=LockLostError):
                    with self.assertRaises(LockLostError):
                        analyzer.capture(timeout=0.01)
                self.assertEqual(writes, [])

    def test_the_gap_flag_is_of_the_segment_read(self):
        """STREAM_STATUS follows SEG_SEL too."""
        analyzer, t = self.segmented()
        t.gap = [False, True, False, False]
        read = t.read_reg

        def meddled(addr):
            if addr == _STREAM_STATUS:
                t.regs[_SEG_SEL] = 0
            return read(addr)

        with analyzer._selected():
            self.assertTrue(analyzer._read_capture(1).after_gap)
            t.read_reg = meddled
            with self.assertRaisesRegex(CaptureChangedError, "SEG_SEL"):
                analyzer._read_capture(1)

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

    def test_the_length_is_the_one_the_marks_compare(self):
        """CAPTURE_LEN read 64, 2, 64: a separate read of it is covered by
        neither of the marks."""
        t = _SharedCore(sample_w=8, depth=64, data_offset=False)
        t.window = True
        analyzer = _analyzer(t, depth=64)
        read, seen = t.read_reg, []

        def length(addr):
            if addr == _CAPTURE_LEN:
                seen.append(2 if len(seen) == 1 else 64)
                return seen[-1]
            return read(addr)

        t.read_reg = length
        try:
            result = analyzer.capture(timeout=0.01)
        except CaptureChangedError:
            return
        self.assertEqual(len(result.samples), 64)

    def test_rearmed_right_after_the_status_check(self):
        """It then captures during the whole readout, and nothing moves."""
        t = _SharedCore(sample_w=8, depth=64, timestamp_w=32, data_offset=False)
        t.window = True
        analyzer = _analyzer(t, depth=64)
        capture_marks = analyzer._capture_marks

        def rearmed():
            t.regs[_STATUS] = 0x1
            return capture_marks()

        with patch.object(analyzer, "_capture_marks", rearmed):
            with self.assertRaisesRegex(CaptureChangedError, "no longer finished"):
                analyzer.capture(timeout=0.01)


class _BurstRing(_RingTransport):
    """Bursts that read the segment SEG_SEL selects, as at a BURST_PTR
    write.  *first* runs inside the sample burst, *second* at the start of
    the timestamp or run-count one."""

    def __init__(self, *, ts_w=32, rle_w=0, sw=8):
        super().__init__()
        self._chain_regs[1][0x000C] = sw
        self._chain_regs[1][0x00C4] = ts_w
        self._chain_regs[1][0x00CC] = rle_w
        self.first = self.second = lambda: None
        self.bank = [0, 1, 2, 3]  # segment n holds samples 2n, 2n + 1

    def seg(self):
        return self.regs.get(_SEG_SEL, 0) % self.NSEG

    def bursts_data_window(self, *, timestamp=False):
        return True

    def read_block(self, addr, words):
        self.first()
        return super().read_block(addr, words)

    def read_sample_block(self, addr, n, sw, **_kwargs):
        self.first()
        return [w for i in range(n) for w in (10 * self.seg() + i, 0)]

    def read_timestamp_block(self, addr, total, width):
        self.second()
        return [1000 * self.seg() + i for i in range(total)]

    def read_timestamp_block_single_chain(self, addr, total, width, **_kwargs):
        self.second()
        return [1000 * self.seg() + i for i in range(total)]

    def read_run_length_block(self, total, lane_w, **_kwargs):
        self.second()
        return [100 * self.seg() + i for i in range(total)]


class BurstSegmentTests(unittest.TestCase):
    """A burst takes the segment at its BURST_PTR write, so SEG_SEL is read
    around each burst, not only at the end of the readout."""

    VARIANTS = {
        "timestamps": {},
        "run lengths": {"ts_w": 0, "rle_w": 16, "rle": True},
        "wide samples": {"sw": 64},
    }

    def ring(self, *, ts_w=32, rle_w=0, sw=8, rle=False):
        t = _BurstRing(ts_w=ts_w, rle_w=rle_w, sw=sw)
        analyzer = Analyzer(t)
        analyzer.connect()
        analyzer.configure(CaptureConfig(
            pretrigger=0, posttrigger=1, depth=1024, sample_width=sw, rle=rle,
            trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
        ))
        analyzer.arm()
        return analyzer, t

    def test_undisturbed(self):
        for name, kwargs in self.VARIANTS.items():
            with self.subTest(name):
                analyzer, _t = self.ring(**kwargs)
                self.assertEqual(analyzer.capture(timeout=0.01).segment, 0)

    def test_moved_in_one_burst_and_put_back_before_the_next(self):
        for name, kwargs in self.VARIANTS.items():
            with self.subTest(name):
                analyzer, t = self.ring(**kwargs)
                t.first = lambda t=t: t.regs.__setitem__(_SEG_SEL, 1)
                t.second = lambda t=t: t.regs.__setitem__(_SEG_SEL, 0)
                with self.assertRaisesRegex(CaptureChangedError, "SEG_SEL"):
                    analyzer.capture(timeout=0.01)

    def test_the_length_is_read_with_the_segment_held(self):
        """CAPTURE_LEN follows SEG_SEL on a segmented clock-limited
        run-length core."""
        analyzer, t = self.ring()
        lengths, read = [2, 1, 2, 2], t.read_reg

        def by_segment(addr):
            if addr == _CAPTURE_LEN:
                value = lengths[t.seg()]
                t.regs[_SEG_SEL] = 0  # put back right after
                return value
            return read(addr)

        reset = analyzer._reset_window_selectors

        def moved_after_the_select():
            reset()
            t.regs[_SEG_SEL] = 1

        t.read_reg = by_segment
        with patch.object(analyzer, "_reset_window_selectors", moved_after_the_select):
            with self.assertRaisesRegex(CaptureChangedError, "SEG_SEL"):
                analyzer.capture(timeout=0.01)


class SampleSideResetTests(unittest.TestCase):
    """A reset of the sample side alone clears DONE, CAPTURE_LEN and the
    buffer, and does not move CAPTURE_GEN."""

    def core(self):
        t = _SharedCore(sample_w=8, depth=64, capture_gen=True, timestamp_w=32)
        return _analyzer(t, depth=64), t

    def test_a_length_of_0_for_a_finished_capture(self):
        analyzer, t = self.core()
        read = t.read_reg
        t.read_reg = lambda addr: 0 if addr == _CAPTURE_LEN else read(addr)
        with self.assertRaisesRegex(CaptureChangedError, "CAPTURE_LEN reads 0"):
            analyzer.capture(timeout=0.01)

    def test_reset_during_the_reads(self):
        analyzer, t = self.core()
        self.assertEqual(len(analyzer.capture(timeout=0.01).samples), 64)
        t.at, t.meddle = 1, lambda: t.regs.__setitem__(_STATUS, 0)
        with self.assertRaisesRegex(CaptureChangedError, "no longer finished"):
            analyzer.capture(timeout=0.01)


class RunLengthEnableTests(unittest.TestCase):
    """RLE_CTRL holds the run-length enable another client's arm takes, and
    the run-count select of this client's readout."""

    def test_the_run_count_read_keeps_another_clients_enable(self):
        t = _SharedCore(sample_w=8, depth=64, capture_gen=True, timestamp_w=32, rle_w=16)
        analyzer = _analyzer(t, depth=64, rle=True)
        t.regs[_RLE_CTRL] = 0  # another client's configure(rle=False)
        writes, write = [], t.write_reg
        t.write_reg = lambda a, v: (writes.append((a, v)), write(a, v))
        self.assertEqual(len(analyzer.capture(timeout=0.01).run_lengths), 64)
        self.assertEqual([v & 1 for a, v in writes if a == _RLE_CTRL], [0, 0])
        self.assertEqual(t.regs[_RLE_CTRL], 0)

    def test_an_enable_written_between_the_readback_and_the_arm(self):
        """Another client's run-count read that read the enable before this
        client's configure() writes it back just before the ARM."""
        for rle in (False, True):
            with self.subTest(rle=rle):
                t = _SharedCore(sample_w=8, depth=64, capture_gen=True, rle_w=16)
                analyzer = _analyzer(t, depth=64, rle=rle)
                wait = analyzer._wait_ctrl_cmd_idle

                def overtaken(*args, **kwargs):
                    status = wait(*args, **kwargs)
                    t.regs[_RLE_CTRL] = (0 if rle else 1) | 2
                    return status

                with patch.object(analyzer, "_wait_ctrl_cmd_idle", overtaken):
                    with self.assertRaisesRegex(CaptureChangedError, "RLE_CTRL"):
                        analyzer.arm()
                # The capture taken would be misread with this configuration.
                with self.assertRaisesRegex(RuntimeError, "configure"):
                    analyzer.capture(timeout=0.01)


class LockedPutBackTests(unittest.TestCase):
    def test_no_put_back_write_once_the_lock_is_gone(self):
        """A run-count select left by a failed readout stays until the lock
        is claimed and the core configured again."""
        t = _SharedCore(sample_w=8, depth=64, capture_gen=True, timestamp_w=32, rle_w=16)
        analyzer = _analyzer(t, depth=64, rle=True)
        write = t.write_reg

        def lost(addr, value):
            if (addr, value) == (_RLE_CTRL, 1) and t.regs.get(_RLE_CTRL) != 1:
                raise RuntimeError("link lost")
            write(addr, value)

        t.write_reg = lost
        with self.assertRaisesRegex(RuntimeError, "link lost"):
            analyzer.capture(timeout=0.01)
        self.assertIn(_RLE_CTRL, analyzer._window_dirty)
        writes = []
        t.write_reg = lambda a, v: (writes.append(a), write(a, v))
        with patch.object(analyzer, "_check_lock_held", side_effect=LockLostError("gone")):
            with self.assertRaises(LockLostError):
                analyzer.capture(timeout=0.01)
        self.assertEqual(writes, [])
        self.assertEqual(t.regs[_RLE_CTRL], 3)


if __name__ == "__main__":
    unittest.main()
