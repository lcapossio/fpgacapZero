# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pytest
from fcapz.analyzer import Analyzer, CaptureConfig, CaptureResult, ProbeSpec, TriggerConfig
from fcapz.gui.gtkw_writer import write_gtkw_for_capture
from fcapz.transport import VendorStubTransport

pytestmark = pytest.mark.gui


class TestGtkwWriter(unittest.TestCase):
    def test_offset_probe_is_a_standalone_vcd_vector(self) -> None:
        cfg = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=4,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            probes=[ProbeSpec("valid", width=1, lsb=2), ProbeSpec("data", width=4, lsb=4)],
        )
        result = CaptureResult(config=cfg, samples=[0x14, 0xA0, 0xF4])
        with tempfile.TemporaryDirectory() as td:
            vcd, gtkw = Path(td) / "c.vcd", Path(td) / "c.gtkw"
            Analyzer(VendorStubTransport("offline")).write_vcd(result, str(vcd))
            write_gtkw_for_capture(result, vcd, gtkw)
            self.assertRegex(vcd.read_text(), r"\$var wire 4 \S+ data \$end")
            traces = gtkw.read_text().split("@22\n")[1].splitlines()
            self.assertEqual(traces, ["logic.valid", "logic.data[3:0]"])

    def test_timestamp_range_uses_declared_width_even_for_small_counts(self) -> None:
        cfg = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=4,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
        )
        result = CaptureResult(config=cfg, samples=[1, 2, 3], timestamps=[13, 14, 15])
        analyzer = Analyzer(VendorStubTransport("offline"))
        with tempfile.TemporaryDirectory() as td:
            vcd, gtkw = Path(td) / "c.vcd", Path(td) / "c.gtkw"
            for width in (32, 48):
                analyzer._hw_timestamp_w = width
                analyzer.write_vcd(result, str(vcd))
                write_gtkw_for_capture(result, vcd, gtkw)
                self.assertIn(f"logic.timestamp[{width - 1}:0]", gtkw.read_text().splitlines())

    def test_no_probes_lists_sample_bus(self) -> None:
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=4,
            probes=[],
        )
        result = CaptureResult(config=cfg, samples=[0, 1, 2])
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "c.vcd"
            gtkw = Path(td) / "c.gtkw"
            vcd.write_text("x", encoding="utf-8")
            write_gtkw_for_capture(result, vcd, gtkw)
            text = gtkw.read_text(encoding="utf-8")
            self.assertIn("[dumpfile]", text)
            self.assertIn("logic.sample[7:0]", text)

    def test_str_paths(self) -> None:
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=4,
            probes=[],
        )
        result = CaptureResult(config=cfg, samples=[0, 1, 2])
        with tempfile.TemporaryDirectory() as td:
            vcd = str(Path(td) / "c.vcd")
            gtkw = str(Path(td) / "sub" / "c.gtkw")
            Path(vcd).write_text("x", encoding="utf-8")
            write_gtkw_for_capture(result, vcd, gtkw)
            self.assertIn("[dumpfile]", Path(gtkw).read_text(encoding="utf-8"))

    def test_probes_and_timestamp(self) -> None:
        cfg = CaptureConfig(
            pretrigger=1,
            posttrigger=1,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
            sample_width=8,
            depth=4,
            probes=[ProbeSpec("a", width=2, lsb=0), ProbeSpec("b", width=4, lsb=4)],
        )
        result = CaptureResult(
            config=cfg,
            samples=[0],
            timestamps=[15],
        )
        with tempfile.TemporaryDirectory() as td:
            vcd = Path(td) / "d.vcd"
            gtkw = Path(td) / "d.gtkw"
            vcd.write_text("x", encoding="utf-8")
            write_gtkw_for_capture(result, vcd, gtkw, timestamp_width=8)
            text = gtkw.read_text(encoding="utf-8")
            self.assertIn("logic.a[1:0]", text)
            self.assertIn("logic.b[3:0]", text)
            self.assertIn("logic.timestamp[7:0]", text)


if __name__ == "__main__":
    unittest.main()
