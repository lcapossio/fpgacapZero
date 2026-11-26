# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Hardware test of the Arty A7 tiny ELA example (fcapz_ela_tiny_xilinx7).

Programs the bitstream built by ``build_tiny.py``, then checks the core's
identity and runs value, full-depth and edge captures of the counter it
watches, once with burst readout and once through the register window.

Run (from the repository root):

    python -m pytest examples/arty_a7/tiny/test_hw_tiny.py -v

Environment:

FPGACAP_SKIP_HW=1                  skip the module
FPGACAP_BACKEND=hw_server|ftdi     transport (default hw_server; ftdi needs
                                   hw_server stopped or not holding the cable)
FPGACAP_TINY_HDL=verilog|vhdl      which build to load (default verilog)
FPGACAP_BITFILE=<path>             a bitstream other than the default one
FPGACAP_FTDI_DEVICE=<name>         FTDI device (default "Digilent USB Device A")
FPGACAP_FTDI_TCK_MHZ=<mhz>         FTDI TCK (default 15)
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig

_ROOT = Path(__file__).resolve().parents[3]
_HDL = os.environ.get("FPGACAP_TINY_HDL", "verilog").lower()
_DEFAULT_BIT = _ROOT / "build" / "arty_a7_tiny" / (
    "arty_a7_tiny_top" + ("_vhdl" if _HDL == "vhdl" else "") + ".bit")
BITFILE = str(Path(os.environ.get("FPGACAP_BITFILE") or _DEFAULT_BIT).resolve())
_BACKEND = os.environ.get("FPGACAP_BACKEND", "hw_server").lower()
_FTDI_DEVICE = os.environ.get("FPGACAP_FTDI_DEVICE") or "Digilent USB Device A"
_FTDI_TCK_MHZ = float(os.environ.get("FPGACAP_FTDI_TCK_MHZ", "15"))

SAMPLE_W = 8
DEPTH = 1024


def setUpModule():
    if os.environ.get("FPGACAP_SKIP_HW"):
        raise unittest.SkipTest("FPGACAP_SKIP_HW set")
    if not Path(BITFILE).exists():
        raise unittest.SkipTest(f"bitfile not found: {BITFILE} (run build_tiny.py)")
    # Program once; the tests then connect without reprogramming.
    t = _make_transport(program=True, burst=True)
    t.connect()
    t.close()


def _make_transport(*, program: bool, burst: bool):
    if _BACKEND == "ftdi":
        from fcapz.ftdi_transport import FtdiMpsseTransport
        t = FtdiMpsseTransport(device=_FTDI_DEVICE, tck_hz=_FTDI_TCK_MHZ * 1e6,
                               bitfile=BITFILE if program else None, burst=burst)
    else:
        from fcapz.transport import XilinxHwServerTransport
        t = XilinxHwServerTransport(bitfile=BITFILE if program else None, burst=burst)
    return t


def _counting(samples, start):
    return all(s == (start + i) & 0xFF for i, s in enumerate(samples))


class _TinyCaptures:
    BURST = True

    def setUp(self):
        self.analyzer = Analyzer(_make_transport(program=False, burst=self.BURST))
        self.analyzer.connect()

    def tearDown(self):
        self.analyzer.close()

    def _capture(self, pre, post, trigger):
        self.analyzer.configure(CaptureConfig(
            pretrigger=pre, posttrigger=post, trigger=trigger,
            sample_width=SAMPLE_W, depth=DEPTH))
        self.analyzer.arm()
        return self.analyzer.capture(timeout=5.0).samples

    def test_identity(self):
        info = self.analyzer.probe()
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
            self.analyzer.configure(CaptureConfig(
                pretrigger=4, posttrigger=8, trigger_delay=5,
                trigger=TriggerConfig("value_match", 0x10, 0xFF),
                sample_width=SAMPLE_W, depth=DEPTH))


class TestTinyBurst(_TinyCaptures, unittest.TestCase):
    BURST = True


class TestTinyRegisterWindow(_TinyCaptures, unittest.TestCase):
    BURST = False


if __name__ == "__main__":
    unittest.main()
