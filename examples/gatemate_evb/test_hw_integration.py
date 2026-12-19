# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Chili.CHIPS

"""
Integration tests for fpgacapZero on the Olimex GateMateA1-EVB
(Cologne Chip GateMate CCGM1A1), driven over the UART TAP bridge.

GateMate has no user JTAG, so the design uses fcapz_ela_uart.  The board's
RP2040 (pico-dirtyJtag firmware) bridges the FPGA's debug UART to a USB CDC
serial port.  The transport does not program the FPGA, so before running:

  1. Build the bitstream:
       python examples/gatemate_evb/build.py
  2. Load build/gatemate_evb/fcapz_gatemate_evb.bit into the FPGA
     (openFPGALoader, see README.md).
  3. Find the CDC port of the RP2040 (``fcapz list-ports``).

The reference design instantiates a 16-bit / 1024-deep ELA.  probe[14:0] is a
free-running 15-bit counter, probe[15] the user button, also the external
trigger input.

Environment variables
---------------------
FPGACAP_SKIP_HW=1            Skip all hardware tests (CI default).
FPGACAP_SERIAL_PORT=<port>   CDC port of the RP2040, e.g. /dev/ttyACM0 or COM5.
                             Without it the tests skip.
FPGACAP_SERIAL_BAUD=<n>      Baud rate.  Defaults to 1000000 (the design's
                             BAUD_RATE).
FPGACAP_PROBE_FILE=<path>    Stamped probe map from the build.  Defaults to
                             build/gatemate_evb/gatemate_evb.prob.

Run:
    FPGACAP_SERIAL_PORT=/dev/ttyACM0 \
        python -m pytest examples/gatemate_evb/test_hw_integration.py -v

Skip if no hardware:
    FPGACAP_SKIP_HW=1 python -m pytest examples/gatemate_evb/test_hw_integration.py -v
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

_SKIP = os.environ.get("FPGACAP_SKIP_HW", "")
_PORT = os.environ.get("FPGACAP_SERIAL_PORT", "")
_BAUD = int(os.environ.get("FPGACAP_SERIAL_BAUD", "1000000"))
_ROOT = Path(__file__).resolve().parents[2]
_PROBE_FILE = Path(os.environ.get(
    "FPGACAP_PROBE_FILE", _ROOT / "build" / "gatemate_evb" / "gatemate_evb.prob"
))

# Shape of the GateMateA1-EVB reference design.
SAMPLE_W = 16
DEPTH = 1024
NUM_CHANNELS = 1
SAMPLE_CLOCK_HZ = 10_000_000
COUNTER_W = 15                # probe[14:0]
COUNTER_MASK = (1 << COUNTER_W) - 1
BUTTON_BIT = 15               # probe[15]
ADDR_PRETRIG_LEN = 0x0014


def _make_transport():
    from fcapz.transport import SerialTapTransport

    return SerialTapTransport(_PORT, baudrate=_BAUD)


def _connect_analyzer_or_skip():
    """Return a connected, identity-verified Analyzer, or raise SkipTest.

    Skips (rather than fails) when no port is given, the port cannot be opened,
    or the board does not answer with the fcapz design, so the suite is a no-op
    without hardware.
    """
    from fcapz.analyzer import Analyzer

    if not _PORT:
        raise unittest.SkipTest("set FPGACAP_SERIAL_PORT to the RP2040's CDC port")
    a = Analyzer(_make_transport())
    try:
        a.connect()
        a.probe()  # raises RuntimeError if the ELA identity magic is wrong
    except OSError as exc:  # no port, or no bridge answering (ConnectionError)
        a.close()
        raise unittest.SkipTest(f"serial port {_PORT!r} not usable ({exc})")
    except RuntimeError as exc:
        a.close()
        raise unittest.SkipTest(
            f"fcapz ELA not reachable on {_PORT!r} ({exc}); "
            f"load build/gatemate_evb/fcapz_gatemate_evb.bit first"
        )
    return a


@unittest.skipIf(_SKIP, "FPGACAP_SKIP_HW is set")
class TestProbe(unittest.TestCase):
    """Basic connectivity: the bridge identity and the ELA identity registers."""

    def test_probe_returns_valid_identity(self):
        from fcapz import _version_tuple
        from fcapz.analyzer import ELA_CORE_ID

        a = _connect_analyzer_or_skip()
        try:
            info = a.probe()
            major, minor, _patch = _version_tuple()
            self.assertEqual(info["version_major"], major)
            self.assertEqual(info["version_minor"], minor)
            self.assertEqual(info["core_id"], ELA_CORE_ID)
            self.assertEqual(info["sample_width"], SAMPLE_W)
            self.assertEqual(info["depth"], DEPTH)
            self.assertEqual(info["num_channels"], NUM_CHANNELS)
        finally:
            a.close()

    def test_link_info_reports_uart_bridge(self):
        """CMD_INFO: two chains (control, burst) and a 64-bit widest DR."""
        a = _connect_analyzer_or_skip()
        try:
            info = a.transport.link_info()
            self.assertIsNotNone(info)
            self.assertEqual(info["num_chains"], 2)
            self.assertEqual(info["max_dr_bits"], 64)
            self.assertEqual(info["baudrate"], _BAUD)
        finally:
            a.close()

    def test_build_id_matches_probe_file(self):
        """ADDR_BUILD_ID holds the layout ID build.py stamped into the .prob."""
        from fcapz.probes import load_probe_file

        if not _PROBE_FILE.is_file():
            self.skipTest(f"no stamped probe map at {_PROBE_FILE}; run build.py")
        expected = load_probe_file(_PROBE_FILE).layout_id
        self.assertIsNotNone(expected, f"{_PROBE_FILE} has no layout_id")
        a = _connect_analyzer_or_skip()
        try:
            self.assertEqual(a.check_probe_layout(expected), expected)
        finally:
            a.close()


@unittest.skipIf(_SKIP, "FPGACAP_SKIP_HW is set")
class TestCapture(unittest.TestCase):
    """End-to-end ELA capture over the UART bridge's burst chain."""

    def setUp(self):
        self.a = _connect_analyzer_or_skip()
        self.t = self.a.transport

    def tearDown(self):
        self.a.close()

    def _capture(self, pretrig, posttrig, trig_val=0, trig_mask=COUNTER_MASK,
                 mode="value_match"):
        from fcapz.analyzer import CaptureConfig, TriggerConfig

        cfg = CaptureConfig(
            pretrigger=pretrig,
            posttrigger=posttrig,
            trigger=TriggerConfig(mode=mode, value=trig_val, mask=trig_mask),
            sample_width=SAMPLE_W,
            depth=DEPTH,
            sample_clock_hz=SAMPLE_CLOCK_HZ,
        )
        self.a.configure(cfg)
        self.a.arm()
        return self.a.capture(timeout=5.0)

    def _counter_errors(self, samples):
        values = [s & COUNTER_MASK for s in samples]
        return [
            (i - 1, values[i - 1], values[i])
            for i in range(1, len(values))
            if ((values[i] - values[i - 1]) & COUNTER_MASK) != 1
        ]

    def test_basic_capture_value_match(self):
        """Trigger on counter == 0, capture 4 + 1 + 8 samples."""
        result = self._capture(pretrig=4, posttrig=8)
        self.assertEqual(len(result.samples), 4 + 1 + 8)
        self.assertFalse(result.overflow)

    def test_counter_increments(self):
        """probe[14:0] is a free-running counter; adjacent samples differ by +1."""
        result = self._capture(pretrig=8, posttrig=55)
        errors = self._counter_errors(result.samples)
        self.assertEqual(errors, [], f"counter errors in samples={result.samples}")

    def test_full_depth_capture(self):
        """A capture that fills the whole buffer (the block RAM) reads back clean."""
        result = self._capture(pretrig=16, posttrig=DEPTH - 17)
        self.assertEqual(len(result.samples), DEPTH)
        errors = self._counter_errors(result.samples)
        self.assertEqual(errors, [], f"{len(errors)} counter errors in a full capture")

    def test_trigger_value_is_captured(self):
        """value_match on 0x1234 lands at the trigger position."""
        result = self._capture(pretrig=4, posttrig=8, trig_val=0x1234)
        self.assertEqual(result.samples[4] & COUNTER_MASK, 0x1234)

    def test_register_roundtrip(self):
        """PRETRIG_LEN read/writes back on silicon."""
        self.t.write_reg(ADDR_PRETRIG_LEN, 7)
        self.assertEqual(self.t.read_reg(ADDR_PRETRIG_LEN) & 0xFFFF, 7)
        self.t.write_reg(ADDR_PRETRIG_LEN, 0)

    def test_json_export(self):
        result = self._capture(pretrig=4, posttrig=8)
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            path = f.name
        try:
            self.a.write_json(result, path)
            obj = json.loads(Path(path).read_text())
            self.assertEqual(obj["sample_width"], SAMPLE_W)
            self.assertEqual(len(obj["samples"]), len(result.samples))
        finally:
            Path(path).unlink(missing_ok=True)

    def test_vcd_export(self):
        result = self._capture(pretrig=4, posttrig=8)
        with tempfile.NamedTemporaryFile(suffix=".vcd", delete=False) as f:
            path = f.name
        try:
            self.a.write_vcd(result, path)
            self.assertIn("$enddefinitions", Path(path).read_text())
        finally:
            Path(path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
