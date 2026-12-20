# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Hardware test of the Forgix tiny ELA build (fcapz_ela_tiny_uart).

Talks to a Forgix board already programmed with ``efinity/outflow/
forgix_tiny.hex`` and in bridge mode (see README.md).  Checks the core's
identity, runs value, full-depth and edge captures of the counter it
watches, checks that a trigger delay is refused, and repeats full-depth
captures.  The single-chain bridge has no burst chain, so the captures run
once with the transport's default (it finds one chain and reads the
register window) and once with ``burst=False``.

Run (from the repository root):

    FPGACAP_SERIAL_PORT=COM5 python -m pytest examples/forgix/test_hw_tiny.py -v

Environment:

FPGACAP_SERIAL_PORT=<port>     the board's serial port (required; the module
                               is skipped without it)
FPGACAP_SKIP_HW=1              skip the module
"""

from __future__ import annotations

import os
import time
import unittest

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz.transport import SerialTapTransport

PORT = os.environ.get("FPGACAP_SERIAL_PORT", "")
SAMPLE_W = 8
DEPTH = 1024


def setUpModule():
    if os.environ.get("FPGACAP_SKIP_HW"):
        raise unittest.SkipTest("FPGACAP_SKIP_HW set")
    if not PORT:
        raise unittest.SkipTest("FPGACAP_SERIAL_PORT not set")


def _counting(samples, start):
    return all(s == (start + i) & 0xFF for i, s in enumerate(samples))


def _config(pre, post, trigger, **kw):
    return CaptureConfig(pretrigger=pre, posttrigger=post, trigger=trigger,
                         sample_width=SAMPLE_W, depth=DEPTH, **kw)


class _TinyCaptures:
    BURST = True

    def setUp(self):
        self.analyzer = Analyzer(SerialTapTransport(PORT, burst=self.BURST))
        self.analyzer.connect()

    def tearDown(self):
        self.analyzer.close()

    def _capture(self, pre, post, trigger):
        self.analyzer.configure(_config(pre, post, trigger))
        self.analyzer.arm()
        return self.analyzer.capture(timeout=5.0).samples

    def test_identity(self):
        info = self.analyzer.probe()
        self.assertEqual(info["core_id"], 0x4C41)
        self.assertEqual(info["sample_width"], SAMPLE_W)
        self.assertEqual(info["depth"], DEPTH)
        self.assertEqual(info["trig_stages"], 1)
        self.assertFalse(info["has_dual_compare"])

    def test_value_match(self):
        samples = self._capture(16, 100, TriggerConfig("value_match", 0x40, 0xFF))
        self.assertEqual(len(samples), 117)
        self.assertEqual(samples[16], 0x40)
        self.assertTrue(_counting(samples, 0x40 - 16), samples[:8])

    def test_full_depth(self):
        samples = self._capture(1000, 23, TriggerConfig("value_match", 0x99, 0xFF))
        self.assertEqual(len(samples), DEPTH)
        self.assertTrue(_counting(samples, (0x99 - 1000) & 0xFF), samples[:8])

    def test_edge_on_one_bit(self):
        # Any change of bit 7: the counter crosses 0x7F->0x80 or 0xFF->0x00.
        samples = self._capture(4, 8, TriggerConfig("edge_detect", 0, 0x80))
        self.assertIn(samples[4], (0x00, 0x80))
        self.assertTrue(_counting(samples, (samples[4] - 4) & 0xFF), samples)

    def test_trigger_delay_refused(self):
        with self.assertRaisesRegex(ValueError, "trigger_delay"):
            self.analyzer.configure(_config(
                4, 8, TriggerConfig("value_match", 0x10, 0xFF), trigger_delay=5))


class TestTinyDefault(_TinyCaptures, unittest.TestCase):
    BURST = True


class TestTinyRegisterWindow(_TinyCaptures, unittest.TestCase):
    BURST = False


class TestTinyRepeat(unittest.TestCase):
    def test_repeated_full_depth(self):
        analyzer = Analyzer(SerialTapTransport(PORT))
        analyzer.connect()
        try:
            times = []
            for i in range(20):
                trig = (0x11 * i) & 0xFF
                analyzer.configure(_config(
                    512, 511, TriggerConfig("value_match", trig, 0xFF)))
                t0 = time.perf_counter()
                analyzer.arm()
                samples = analyzer.capture(timeout=5.0).samples
                times.append(time.perf_counter() - t0)
                self.assertEqual(len(samples), DEPTH)
                self.assertEqual(samples[512], trig)
                self.assertTrue(_counting(samples, (trig - 512) & 0xFF),
                                (i, samples[:8]))
            print(f"\n{len(times)} full-depth captures: "
                  f"mean {sum(times) / len(times):.3f} s, max {max(times):.3f} s")
        finally:
            analyzer.close()


if __name__ == "__main__":
    unittest.main()
