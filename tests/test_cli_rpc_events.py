# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from fcapz.analyzer import (
    Analyzer,
    CaptureConfig,
    CaptureResult,
    ProbeSpec,
    TriggerConfig,
    expected_ela_version_reg,
)
from fcapz.cli import (
    _build_config,
    _chain_shape_kwargs,
    _make_transport,
    _non_negative_int,
    _parse_trigger_sequence,
    _positive_float,
    _positive_int,
    _tcp_port,
    _uint16,
    build_parser,
)
from fcapz.transport import (
    OpenOcdTransport,
    QuartusStpTransport,
    XilinxHwServerTransport,
)
from fcapz.events import (
    ProbeDefinition,
    find_bursts,
    find_edges,
    frequency_estimate,
    summarize,
)
from fcapz.rpc import RpcServer
from fcapz.transport import Transport


class FakeTransport(Transport):
    def __init__(self, *, sample_w: int = 8, depth: int = 1024, num_chan: int = 2, data=None):
        self.regs = {
            # VERSION computed from canonical fcapz.__version__
            0x0000: expected_ela_version_reg(),
            0x0008: 0x4,
            0x000C: sample_w,
            0x0010: depth,
            0x001C: 0,
            0x00A4: num_chan,
        }
        self.data = list(data or [1, 2, 3, 4])
        self.connected = False

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def read_reg(self, addr: int) -> int:
        return self.regs.get(addr, 0)

    def write_reg(self, addr: int, value: int) -> None:
        self.regs[addr] = value

    def read_block(self, addr: int, words: int):
        if addr == 0x0100:
            return self.data[:words]
        return [0] * words


class StaleFirstReadTransport(FakeTransport):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._last_addr: int | None = None
        self._stale_value = 0

    def read_reg(self, addr: int) -> int:
        value = super().read_reg(addr)
        if addr != self._last_addr:
            stale = self._stale_value
            self._last_addr = addr
            self._stale_value = value
            return stale
        self._stale_value = value
        return value

    def read_reg_stable(self, addr: int) -> int:
        self.read_reg(addr)
        return self.read_reg(addr)


class AnalyzerValidationTests(unittest.TestCase):
    def test_probe_stabilizes_all_identity_register_reads(self):
        analyzer = Analyzer(StaleFirstReadTransport(sample_w=8, depth=1024, num_chan=1))
        analyzer.connect()

        info = analyzer.probe()
        expected_version = expected_ela_version_reg()

        self.assertEqual(info["version_major"], (expected_version >> 24) & 0xFF)
        self.assertEqual(info["version_minor"], (expected_version >> 16) & 0xFF)
        self.assertEqual(info["sample_width"], 8)
        self.assertEqual(info["depth"], 1024)
        self.assertEqual(info["num_channels"], 1)

    def test_wide_samples_reassembled_from_words(self):
        transport = FakeTransport(
            sample_w=64,
            data=[0x55667788, 0x11223344, 0xEEFF0011, 0xAABBCCDD],
        )
        transport.regs[0x001C] = 2
        transport.regs[0x00E0] = 0x13_01FF  # COMPARE_CAPS; 0 is a v0.3.0 core
        analyzer = Analyzer(transport)
        analyzer.connect()
        analyzer.configure(
            CaptureConfig(
                pretrigger=0,
                posttrigger=1,
                trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                sample_width=64,
                depth=1024,
            )
        )
        analyzer.arm()
        result = analyzer.capture(timeout=0.01)
        self.assertEqual(
            result.samples,
            [0x1122334455667788, 0xAABBCCDDEEFF0011],
        )

    def test_channel_must_fit_hardware_range(self):
        analyzer = Analyzer(FakeTransport(num_chan=2))
        analyzer.connect()
        with self.assertRaisesRegex(ValueError, "channel out of range"):
            analyzer.configure(
                CaptureConfig(
                    pretrigger=0,
                    posttrigger=0,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    channel=2,
                )
            )

    def test_overlapping_probes_are_rejected(self):
        analyzer = Analyzer(FakeTransport(sample_w=8))
        analyzer.connect()
        with self.assertRaisesRegex(ValueError, "overlaps"):
            analyzer.configure(
                CaptureConfig(
                    pretrigger=0,
                    posttrigger=0,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    probes=[ProbeSpec("lo", 4, 0), ProbeSpec("mid", 4, 2)],
                )
            )

    def test_probe_must_fit_sample_width(self):
        analyzer = Analyzer(FakeTransport(sample_w=8))
        analyzer.connect()
        with self.assertRaisesRegex(ValueError, "exceeds sample width"):
            analyzer.configure(
                CaptureConfig(
                    pretrigger=0,
                    posttrigger=0,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0xFF),
                    probes=[ProbeSpec("wide", 9, 0)],
                )
            )


class ProbeDefinitionTests(unittest.TestCase):
    """Tests for ProbeDefinition validation and extract() edge cases."""

    def test_zero_width_raises(self):
        with self.assertRaises(ValueError):
            ProbeDefinition("bad", width=0, lsb=0)

    def test_negative_width_raises(self):
        with self.assertRaises(ValueError):
            ProbeDefinition("bad", width=-1, lsb=0)

    def test_negative_lsb_raises(self):
        with self.assertRaises(ValueError):
            ProbeDefinition("bad", width=4, lsb=-1)

    def test_extract_1bit(self):
        p = ProbeDefinition("b", width=1, lsb=3)
        self.assertEqual(p.extract(0b1000), 1)
        self.assertEqual(p.extract(0b0111), 0)

    def test_extract_wide_64bit(self):
        p = ProbeDefinition("wide", width=64, lsb=0)
        val = (1 << 64) - 1
        self.assertEqual(p.extract(val), val)
        self.assertEqual(p.extract(val | (0xFF << 64)), val)

    def test_extract_high_lsb(self):
        p = ProbeDefinition("hi", width=4, lsb=28)
        self.assertEqual(p.extract(0xA0000000), 0xA)

    def test_extract_lsb_plus_width_overflow(self):
        # lsb=30, width=4: bits 30-33
        p = ProbeDefinition("cross", width=4, lsb=30)
        sample = 0xF << 30  # bits 30-33 set
        self.assertEqual(p.extract(sample), 0xF)


class EventHelperTests(unittest.TestCase):
    def test_edges_bursts_frequency_and_summary(self):
        result = CaptureResult(
            config=CaptureConfig(
                pretrigger=1,
                posttrigger=4,
                trigger=TriggerConfig(mode="edge_detect", value=0, mask=1),
                sample_width=2,
                depth=16,
                sample_clock_hz=100,
                probes=[ProbeSpec("bit0", 1, 0)],
            ),
            samples=[0, 1, 0, 1, 0, 1],
        )
        probe = ProbeDefinition("bit0", 1, 0)

        edges = find_edges(result, probe)
        bursts = find_bursts(result, probe)
        summary = summarize(result, [probe])

        self.assertEqual(len(edges), 5)
        self.assertEqual(len(bursts), 6)
        self.assertEqual(frequency_estimate(result, 0, probe), 50.0)
        self.assertEqual(summary["signals"][0]["name"], "bit0")
        self.assertEqual(summary["signals"][0]["edge_count"], 5)


class FrequencyEstimateTests(unittest.TestCase):
    """Tests for frequency_estimate edge cases."""

    def _result(self, samples):
        return CaptureResult(
            config=CaptureConfig(
                pretrigger=0,
                posttrigger=len(samples) - 1,
                trigger=TriggerConfig(mode="value_match", value=0, mask=1),
                sample_width=8,
                depth=1024,
                sample_clock_hz=1000,
            ),
            samples=samples,
        )

    def test_returns_none_with_no_edges(self):
        result = self._result([0, 0, 0, 0])
        self.assertIsNone(frequency_estimate(result, 0))

    def test_returns_none_with_one_rising_edge(self):
        result = self._result([0, 1, 1, 1])
        self.assertIsNone(frequency_estimate(result, 0))

    def test_returns_value_with_two_rising_edges(self):
        result = self._result([0, 1, 0, 1])
        freq = frequency_estimate(result, 0)
        self.assertIsNotNone(freq)
        self.assertAlmostEqual(freq, 500.0)

    def test_returns_none_on_empty_samples(self):
        result = self._result([])
        self.assertIsNone(frequency_estimate(result, 0))


class SummarizeSchemaTests(unittest.TestCase):
    """Tests for consistent keys in summarize() output."""

    def test_no_edges_still_has_keys(self):
        result = CaptureResult(
            config=CaptureConfig(
                pretrigger=0,
                posttrigger=3,
                trigger=TriggerConfig(mode="value_match", value=0, mask=1),
                sample_width=8,
                depth=1024,
                sample_clock_hz=100,
            ),
            samples=[5, 5, 5, 5],  # constant — no edges
        )
        summary = summarize(result)
        sig = summary["signals"][0]
        self.assertIn("longest_burst", sig)
        self.assertIn("first_edge", sig)
        self.assertIn("last_edge", sig)
        self.assertIsNone(sig["first_edge"])
        self.assertIsNone(sig["last_edge"])
        self.assertIsNotNone(sig["longest_burst"])  # one burst of length 4

    def test_empty_samples_has_none_keys(self):
        result = CaptureResult(
            config=CaptureConfig(
                pretrigger=0,
                posttrigger=0,
                trigger=TriggerConfig(mode="value_match", value=0, mask=1),
                sample_width=8,
                depth=1024,
                sample_clock_hz=100,
            ),
            samples=[],
        )
        summary = summarize(result)
        sig = summary["signals"][0]
        self.assertIsNone(sig["longest_burst"])
        self.assertIsNone(sig["first_edge"])
        self.assertIsNone(sig["last_edge"])


class CliAxiDecodeTests(unittest.TestCase):
    """`fcapz axi-decode` reads a saved capture; it must not need a board."""

    def setUp(self):
        from fcapz import axi_layout

        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.probes = axi_layout.axi_probes(32, 32, True)
        self.by_name = {probe.name: probe for probe in self.probes}
        self.samples = []

    def _cycle(self, **fields):
        word = 0
        for name, value in fields.items():
            probe = self.by_name[name]
            word |= (value & ((1 << probe.width) - 1)) << probe.lsb
        self.samples.append(word)

    def _write(self, addr, data, resp=0, strb=0xF):
        self._cycle()
        self._cycle(awvalid=1, awready=1, awaddr=addr)
        self._cycle(wvalid=1, wready=1, wdata=data, wstrb=strb)
        self._cycle(bvalid=1, bready=1, bresp=resp)

    def _capture_file(self, sample_width=None, **extra):
        from fcapz import axi_layout

        path = Path(self._dir.name) / "cap.json"
        path.write_text(
            json.dumps({
                "version": "1.0",
                "sample_width": (
                    axi_layout.sample_width(32, 32, True)
                    if sample_width is None
                    else sample_width
                ),
                "samples": [
                    {"index": i, "value": v} for i, v in enumerate(self.samples)
                ],
                **extra,
            }),
            encoding="utf-8",
        )
        return str(path)

    def _recorded_probes(self):
        return [
            {"name": probe.name, "width": probe.width, "lsb": probe.lsb}
            for probe in self.probes
        ]

    def _run(self, *argv):
        from unittest.mock import patch

        from fcapz import cli

        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["fcapz", *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main()
        return code, out.getvalue(), err.getvalue()

    def test_it_decodes_a_saved_capture_without_a_transport(self):
        self._write(0x1000, 0xCAFEBABE)
        self._write(0x2000, 0x11, resp=2, strb=0x3)

        code, out, _ = self._run("axi-decode", self._capture_file())

        self.assertEqual(code, 0)
        self.assertIn("2 transactions", out)
        self.assertIn("0x00001000", out)
        self.assertIn("SLVERR", out)

    def test_a_recorded_probe_map_is_used_as_is(self):
        # The exporter records the map, so nothing has to be guessed.
        self._write(0x40, 0x5)
        code, out, err = self._run(
            "axi-decode", self._capture_file(probes=self._recorded_probes())
        )
        self.assertEqual(code, 0)
        self.assertIn("0x00000040", out)
        self.assertNotIn("assuming", err)

    def test_inference_from_the_width_alone_says_it_is_a_guess(self):
        # A width does not identify a geometry -- 32/32 with the decode word
        # and 36/32 without it are both 160 bits -- so the fallback has to
        # name what it assumed instead of shifting every field in silence.
        self._write(0x40, 0x5)
        code, out, err = self._run("axi-decode", self._capture_file())
        self.assertEqual(code, 0)
        self.assertIn("0x00000040", out)
        self.assertIn("records no probe map", err)
        self.assertIn("--probe-file", err)

    def test_an_unknown_width_asks_for_a_probe_file(self):
        self._write(0x40, 0x5)
        code, _, err = self._run("axi-decode", self._capture_file(sample_width=999))
        self.assertEqual(code, 2)
        self.assertIn("--probe-file", err)

    def test_only_anomalies_filters(self):
        self._write(0x1000, 0xCAFEBABE)
        self._write(0x2000, 0x11, resp=2)

        code, out, _ = self._run("axi-decode", self._capture_file(), "--only-anomalies")

        self.assertEqual(code, 0)
        self.assertIn("0x00002000", out)
        self.assertNotIn("0x00001000", out)

    def test_json_output_is_the_decode_itself(self):
        self._write(0x1000, 0xCAFEBABE)
        code, out, _ = self._run("axi-decode", self._capture_file(), "--json")

        self.assertEqual(code, 0)
        decoded = json.loads(out)
        self.assertEqual(decoded["protocol"], "axi4lite")
        self.assertEqual(decoded["transactions"][0]["addr"], "0x00001000")

    def test_a_run_length_capture_decodes_like_the_dense_one(self):
        # Idle cycles before the response collapse into one run-length entry;
        # read entry by entry, the latency would shrink from 7 cycles to 3.
        self._cycle()
        self._cycle(awvalid=1, awready=1, awaddr=0x1000)
        self._cycle(wvalid=1, wready=1, wdata=0x5, wstrb=0xF)
        for _ in range(5):
            self._cycle()
        self._cycle(bvalid=1, bready=1, bresp=0)
        code, out, _ = self._run("axi-decode", self._capture_file(), "--json")
        self.assertEqual(code, 0)
        dense = json.loads(out)["transactions"]

        values, runs = [], []
        for sample in self.samples:
            if values and values[-1] == sample:
                runs[-1] += 1
            else:
                values.append(sample)
                runs.append(1)
        self.samples = values
        code, out, _ = self._run("axi-decode", self._capture_file(run_lengths=[
            {"index": i, "value": n} for i, n in enumerate(runs)
        ]), "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["transactions"], dense)
        self.assertEqual(dense[0]["latency"], 7)

    def test_a_capture_with_no_samples_is_reported(self):
        code, _, err = self._run("axi-decode", self._capture_file())
        self.assertEqual(code, 1)
        self.assertIn("no samples", err)

    def test_a_missing_file_is_reported(self):
        code, _, err = self._run(
            "axi-decode", str(Path(self._dir.name) / "nope.json")
        )
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("error:"))

    def test_pre_window_traffic_is_warned_about_not_hidden(self):
        # A response with no visible request means the pairing of everything
        # after it may be shifted; the user has to be told.
        self._cycle(bvalid=1, bready=1, bresp=0)
        self._write(0x1000, 0xCAFEBABE)

        code, _, err = self._run("axi-decode", self._capture_file())

        self.assertEqual(code, 0)
        self.assertIn("already outstanding", err)

    def test_a_decimated_capture_is_refused_not_misread(self):
        # Only selected cycles were stored, so handshakes are missing and
        # in-order pairing would put data at the wrong address.
        self._write(0x1000, 0xCAFEBABE)
        code, out, err = self._run("axi-decode", self._capture_file(decimation=3))

        self.assertEqual(code, 0)
        self.assertIn("cannot decode", err)
        self.assertNotIn("0x00001000", out)

    def test_a_storage_qualified_capture_is_refused_too(self):
        self._write(0x1000, 0xCAFEBABE)
        code, _, err = self._run("axi-decode", self._capture_file(stor_qual_mode=1))

        self.assertEqual(code, 0)
        self.assertIn("storage qualification", err)

    def test_the_pairing_assumption_is_stated_even_when_nothing_looks_wrong(self):
        # The dangerous case: a window that opened mid-transaction yields
        # rows that read perfectly and carry the wrong address. Nothing in
        # the trace marks them, so the note cannot be conditional on
        # evidence.
        self._write(0x1000, 0xCAFEBABE)
        code, _, err = self._run("axi-decode", self._capture_file())

        self.assertEqual(code, 0)
        self.assertIn("assume the bus was idle", err)

    def test_window_edges_are_not_counted_as_bus_faults(self):
        # A write whose W beat falls past the end of the window is legal.
        self._cycle(awvalid=1, awready=1, awaddr=0x40)
        code, out, _ = self._run("axi-decode", self._capture_file())

        self.assertEqual(code, 0)
        self.assertIn("0 bus faults", out)
        self.assertIn("1 flagged", out)

    def test_only_anomalies_does_not_surface_a_window_edge(self):
        self._cycle(awvalid=1, awready=1, awaddr=0x40)
        code, out, _ = self._run("axi-decode", self._capture_file(), "--only-anomalies")

        self.assertEqual(code, 0)
        self.assertIn("no matching transactions", out)


class CliTriggerSequenceTests(unittest.TestCase):
    """Tests for --trigger-sequence JSON parsing edge cases."""

    def test_inline_json_single_stage(self):
        stages = _parse_trigger_sequence('[{"cmp_a": 0, "is_final": true, "value_a": "0xFF"}]')
        self.assertEqual(len(stages), 1)
        self.assertTrue(stages[0].is_final)
        self.assertEqual(stages[0].value_a, 0xFF)

    def test_inline_json_empty_array(self):
        stages = _parse_trigger_sequence("[]")
        self.assertEqual(stages, [])

    def test_inline_json_hex_values(self):
        stages = _parse_trigger_sequence(
            '[{"value_a": "0xDEAD", "mask_a": "0xFF00", "value_b": "0xBEEF", "mask_b": "0x0F"}]'
        )
        self.assertEqual(stages[0].value_a, 0xDEAD)
        self.assertEqual(stages[0].mask_a, 0xFF00)
        self.assertEqual(stages[0].value_b, 0xBEEF)
        self.assertEqual(stages[0].mask_b, 0x0F)

    def test_inline_json_defaults_filled(self):
        stages = _parse_trigger_sequence("[{}]")
        self.assertEqual(len(stages), 1)
        self.assertFalse(stages[0].is_final)
        self.assertEqual(stages[0].cmp_mode_a, 0)
        self.assertEqual(stages[0].count_target, 1)

    def test_non_array_raises(self):
        import argparse
        with self.assertRaises(argparse.ArgumentTypeError):
            _parse_trigger_sequence('{"stage": 0}')

    def test_invalid_json_raises(self):
        with self.assertRaises(Exception):
            _parse_trigger_sequence("not json at all")

    def test_file_path_loaded(self):
        stages_data = [{"cmp_a": 6, "is_final": True, "count": 3}]
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                         delete=False, encoding="utf-8") as f:
            json.dump(stages_data, f)
            tmp_path = f.name
        try:
            stages = _parse_trigger_sequence(tmp_path)
            self.assertEqual(len(stages), 1)
            self.assertEqual(stages[0].cmp_mode_a, 6)
            self.assertEqual(stages[0].count_target, 3)
            self.assertTrue(stages[0].is_final)
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    def test_multi_stage_next_state(self):
        raw = '[{"next_state": 1, "is_final": false}, {"next_state": 0, "is_final": true}]'
        stages = _parse_trigger_sequence(raw)
        self.assertEqual(len(stages), 2)
        self.assertEqual(stages[0].next_state, 1)
        self.assertFalse(stages[0].is_final)
        self.assertEqual(stages[1].next_state, 0)
        self.assertTrue(stages[1].is_final)


class RpcProbeValidationTests(unittest.TestCase):
    """Tests for _parse_probes() input validation in RpcServer."""

    def test_negative_lsb_string_raises(self):
        with self.assertRaises(ValueError):
            RpcServer._parse_probes("sig:-1:0")

    def test_zero_width_string_raises(self):
        with self.assertRaises(ValueError):
            RpcServer._parse_probes("sig:0:0")

    def test_negative_width_string_raises(self):
        with self.assertRaises(ValueError):
            RpcServer._parse_probes("sig:-4:0")

    def test_negative_lsb_list_raises(self):
        with self.assertRaises(ValueError):
            RpcServer._parse_probes([{"name": "sig", "width": 4, "lsb": -1}])

    def test_zero_width_list_raises(self):
        with self.assertRaises(ValueError):
            RpcServer._parse_probes([{"name": "sig", "width": 0, "lsb": 0}])

    def test_valid_probe_string(self):
        probes = RpcServer._parse_probes("lo:4:0,hi:4:4")
        self.assertEqual(len(probes), 2)
        self.assertEqual(probes[0].name, "lo")
        self.assertEqual(probes[1].lsb, 4)

    def test_valid_probe_list(self):
        probes = RpcServer._parse_probes([{"name": "clk", "width": 1, "lsb": 7}])
        self.assertEqual(probes[0].width, 1)
        self.assertEqual(probes[0].lsb, 7)


class CliArgValidatorTests(unittest.TestCase):
    """Tests for CLI argument type validators."""

    def test_positive_int_rejects_zero(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _positive_int("0")

    def test_positive_int_rejects_negative(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _positive_int("-5")

    def test_positive_int_accepts_positive(self):
        self.assertEqual(_positive_int("42"), 42)

    def test_non_negative_int_rejects_negative(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _non_negative_int("-1")

    def test_non_negative_int_accepts_zero(self):
        self.assertEqual(_non_negative_int("0"), 0)

    def test_positive_float_rejects_zero(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _positive_float("0")

    def test_positive_float_rejects_negative(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _positive_float("-1.5")

    def test_positive_float_rejects_nan(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _positive_float("nan")

    def test_positive_float_accepts_positive(self):
        self.assertAlmostEqual(_positive_float("2.5"), 2.5)

    def test_tcp_port_rejects_zero(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _tcp_port("0")

    def test_tcp_port_rejects_negative(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _tcp_port("-1")

    def test_tcp_port_rejects_too_large(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _tcp_port("65536")

    def test_tcp_port_accepts_valid(self):
        self.assertEqual(_tcp_port("6666"), 6666)
        self.assertEqual(_tcp_port("1"), 1)
        self.assertEqual(_tcp_port("65535"), 65535)

    def test_uint16_accepts_zero_and_max(self):
        self.assertEqual(_uint16("0"), 0)
        self.assertEqual(_uint16("65535"), 0xFFFF)
        self.assertEqual(_uint16("0xABCD"), 0xABCD)

    def test_uint16_rejects_negative(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _uint16("-1")

    def test_uint16_rejects_too_large(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _uint16("65536")

    def test_trigger_sequence_malformed_json_gives_type_error(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            _parse_trigger_sequence("{not valid json")

    def test_trigger_sequence_missing_file_gives_type_error(self):
        # Pass a string that looks like a path but doesn't exist (and isn't valid JSON)
        with self.assertRaises((argparse.ArgumentTypeError, Exception)):
            _parse_trigger_sequence("{bad json")


class RpcSqModeValidationTests(unittest.TestCase):
    """Tests for stor_qual_mode validation in RPC _build_config."""

    def test_valid_modes_accepted(self):
        for mode in (0, 1, 2):
            self.assertEqual(RpcServer._validated_sq_mode(mode), mode)

    def test_invalid_mode_rejected(self):
        for mode in (-1, 3, 99):
            with self.assertRaises(ValueError):
                RpcServer._validated_sq_mode(mode)


class RpcTriggerDelayValidationTests(unittest.TestCase):
    """Tests for trigger_delay validation in RPC _build_config."""

    def test_valid_values_accepted(self):
        for v in (0, 1, 1234, 0xFFFF):
            self.assertEqual(RpcServer._validated_trigger_delay(v), v)

    def test_invalid_values_rejected(self):
        for v in (-1, 0x10000, 0x7FFFFFFF):
            with self.assertRaises(ValueError):
                RpcServer._validated_trigger_delay(v)


class RpcTriggerHoldoffValidationTests(unittest.TestCase):
    """Tests for trigger_holdoff validation in RPC _build_config."""

    def test_valid_values_accepted(self):
        for v in (0, 1, 1234, 0xFFFF):
            self.assertEqual(RpcServer._validated_trigger_holdoff(v), v)

    def test_invalid_values_rejected(self):
        for v in (-1, 0x10000, 0x7FFFFFFF):
            with self.assertRaises(ValueError):
                RpcServer._validated_trigger_holdoff(v)


class RpcBooleanValidationTests(unittest.TestCase):
    """Tests for strict boolean parsing in RPC _build_config."""

    def test_valid_startup_arm_values(self):
        cases = [
            (False, False),
            (True, True),
            (0, False),
            (1, True),
            ("false", False),
            ("true", True),
            ("off", False),
            ("on", True),
        ]
        for raw, expected in cases:
            cfg = RpcServer._build_config({"startup_arm": raw})
            self.assertEqual(cfg.startup_arm, expected)

    def test_invalid_startup_arm_values_rejected(self):
        for raw in (2, "maybe", object()):
            with self.assertRaises(ValueError):
                RpcServer._build_config({"startup_arm": raw})

    def test_rle_flag(self):
        self.assertFalse(RpcServer._build_config({}).rle)
        self.assertTrue(RpcServer._build_config({"rle": True}).rle)
        with self.assertRaises(ValueError):
            RpcServer._build_config({"rle": 2})

    def test_post_clocks(self):
        self.assertEqual(RpcServer._build_config({}).post_clocks, 0)
        cfg = RpcServer._build_config({"rle": True, "post_clocks": 300})
        self.assertEqual(cfg.post_clocks, 300)
        with self.assertRaises(ValueError):
            RpcServer._build_config({"post_clocks": -1})

    def test_probe_sel(self):
        self.assertEqual(RpcServer._build_config({}).probe_sel, 0)
        self.assertEqual(RpcServer._build_config({"probe_sel": 5}).probe_sel, 5)
        self.assertEqual(RpcServer._build_config({"probe_sel": 255}).probe_sel, 255)
        for bad in (-1, 256):
            with self.assertRaises(ValueError):
                RpcServer._build_config({"probe_sel": bad})


class CliSerialTests(unittest.TestCase):
    def test_serial_backend_builds_the_bridge_transport(self):
        from fcapz.cli import _make_transport
        from fcapz.transport import SerialTapTransport

        args = build_parser().parse_args(
            ["--backend", "serial", "--serial-port", "COM16", "--baud", "2000000", "probe"]
        )
        t = _make_transport(args)
        self.assertIsInstance(t, SerialTapTransport)
        self.assertEqual(t.port, "COM16")
        self.assertEqual(t.baudrate, 2_000_000)

    def test_serial_backend_without_a_port_is_actionable(self):
        from fcapz.cli import _make_transport

        args = build_parser().parse_args(["--backend", "serial", "probe"])
        with self.assertRaises(SystemExit) as caught:
            _make_transport(args)
        self.assertIn("--serial-port", str(caught.exception))

    def test_baud_is_validated_at_parse_time(self):
        parser = build_parser()
        for bad in ("0", "-1", "1.5", "abc", "99000000"):
            with self.subTest(baud=bad), self.assertRaises(SystemExit):
                parser.parse_args(
                    ["--backend", "serial", "--serial-port", "COM16", "--baud", bad, "probe"]
                )
        self.assertEqual(parser.parse_args(["list-ports"]).baud, 1_000_000)

    def test_list_ports_needs_no_transport(self):
        # The subcommand must be reachable without a board attached, and must
        # never open a port -- opening asserts DTR and resets an RP2350.
        import fcapz.cli as cli

        calls = []
        orig_list, orig_make = cli.list_serial_ports, cli._make_transport
        cli.list_serial_ports = lambda: [
            {"device": "COM16", "description": "USB Serial Device", "hwid": "x"}
        ]
        cli._make_transport = lambda args: calls.append(args)
        sys_argv = sys.argv
        try:
            sys.argv = ["fcapz", "list-ports"]
            self.assertEqual(cli.main(), 0)
        finally:
            sys.argv = sys_argv
            cli.list_serial_ports, cli._make_transport = orig_list, orig_make
        self.assertEqual(calls, [])


class CliTests(unittest.TestCase):
    def test_eio_parsers_accept_base_addr_for_shared_chain(self):
        parser = build_parser()
        for cmd, extra in (("eio-probe", []), ("eio-read", []), ("eio-write", ["0x3f"])):
            args = parser.parse_args([cmd, "--chain", "1", "--base-addr", "0x8000", *extra])
            self.assertEqual(args.chain, 1)
            self.assertEqual(args.base_addr, 0x8000)
        # Default is 0 (standalone chain, e.g. Xilinx USER3)
        self.assertEqual(parser.parse_args(["eio-read"]).base_addr, 0)

    def test_capture_parser_accepts_channel_and_probes(self):
        parser = build_parser()
        args = parser.parse_args(
            [
                "capture",
                "--channel",
                "1",
                "--probes",
                "lo:4:0,hi:4:4",
                "--out",
                "capture.json",
            ]
        )
        config = _build_config(args)
        self.assertEqual(config.channel, 1)
        self.assertEqual([probe.name for probe in config.probes], ["lo", "hi"])

    def test_capture_parser_accepts_startup_arm_and_trigger_holdoff(self):
        parser = build_parser()
        args = parser.parse_args(
            [
                "capture",
                "--startup-arm",
                "--trigger-holdoff",
                "12",
                "--out",
                "capture.json",
            ]
        )
        config = _build_config(args)
        self.assertTrue(config.startup_arm)
        self.assertEqual(config.trigger_holdoff, 12)

    def test_capture_parser_accepts_rle(self):
        parser = build_parser()
        base = ["capture", "--out", "capture.json"]
        self.assertFalse(_build_config(parser.parse_args(base)).rle)
        self.assertTrue(_build_config(parser.parse_args([*base, "--rle"])).rle)
        args = parser.parse_args([*base, "--rle", "--post-clocks", "500"])
        self.assertEqual(_build_config(args).post_clocks, 500)
        self.assertEqual(_build_config(parser.parse_args(base)).post_clocks, 0)


class RpcServerHarness(RpcServer):
    def __init__(self, transport: Transport):
        super().__init__()
        self._transport = transport

    def _build_transport(self, req, **_):
        return self._transport


class RpcTests(unittest.TestCase):
    def test_capture_supports_csv_vcd_summary_and_schema_version(self):
        transport = FakeTransport(data=[0, 1, 2, 3])
        transport.regs[0x001C] = 4
        server = RpcServerHarness(transport)

        connect_resp = server.handle({"cmd": "connect"})
        self.assertTrue(connect_resp["ok"])
        self.assertEqual(connect_resp["schema_version"], "1.2")

        csv_resp = server.handle(
            {
                "cmd": "capture",
                "format": "csv",
                "summarize": True,
                "channel": 1,
                "probes": [{"name": "lo", "width": 2, "lsb": 0}],
                "pretrigger": 1,
                "posttrigger": 2,
            }
        )
        self.assertEqual(csv_resp["format"], "csv")
        self.assertIn("index,value", csv_resp["content"])
        self.assertEqual(csv_resp["channel"], 1)
        self.assertIn("summary", csv_resp)

        vcd_resp = server.handle(
            {
                "cmd": "capture",
                "format": "vcd",
                "pretrigger": 0,
                "posttrigger": 3,
            }
        )
        self.assertEqual(vcd_resp["format"], "vcd")
        self.assertIn("$enddefinitions $end", vcd_resp["content"])

    def test_omitted_geometry_is_read_from_the_core(self):
        """A 256-deep, 16-bit core needs no depth/sample_width from the client."""
        server = RpcServerHarness(FakeTransport(sample_w=16, depth=256))
        server.handle({"cmd": "connect"})
        server.handle({"cmd": "configure", "pretrigger": 2, "posttrigger": 5})
        cfg = server._analyzer._config  # noqa: SLF001
        self.assertEqual((cfg.depth, cfg.sample_width), (256, 16))

    def test_explicit_geometry_still_wins_and_fails_loudly(self):
        server = RpcServerHarness(FakeTransport(depth=256))
        server.handle({"cmd": "connect"})
        with self.assertRaisesRegex(ValueError, "depth mismatch: config=1024, hw=256"):
            server.handle({"cmd": "configure", "depth": 1024})


class ChainShapeKwargsTests(unittest.TestCase):
    """CLI auto-detection of XilinxHwServerTransport kwargs from fpga_name."""

    def test_zynq_us_plus_mpsoc_kria_uses_register_ir(self):
        """Kria K26 uses -register userN mode — one flag, no opcode table."""
        kwargs = _chain_shape_kwargs("xck26")
        self.assertEqual(kwargs, {"use_register_ir": True})

    def test_zynq_us_plus_zcu_uses_register_ir(self):
        kwargs = _chain_shape_kwargs("xczu7ev")
        self.assertEqual(kwargs, {"use_register_ir": True})

    def test_standalone_ultrascale_uses_register_ir(self):
        """xsdb looks up each part's USER instructions: multi-die parts
        (xcku115, most Virtex US+) have a longer IR than any fixed table
        assumes (validated on a KU035)."""
        for part in ("xcku035", "xcku115", "xcvu9p", "xcau15p"):
            with self.subTest(part=part):
                self.assertEqual(_chain_shape_kwargs(part), {"use_register_ir": True})

    def test_7_series_artix_returns_empty_dict(self):
        """Empty dict means 'use all transport defaults'."""
        self.assertEqual(_chain_shape_kwargs("xc7a100t"), {})

    def test_7_series_zynq_7000_returns_empty_dict(self):
        """xc7z* is Zynq-7000 (different from xczu* MPSoC)."""
        self.assertEqual(_chain_shape_kwargs("xc7z020"), {})

    def test_case_insensitive(self):
        kwargs = _chain_shape_kwargs("XCK26")
        self.assertEqual(kwargs, {"use_register_ir": True})

    def test_unknown_name_returns_empty_dict(self):
        self.assertEqual(_chain_shape_kwargs("some_custom_name"), {})

    def test_mpsoc_kwargs_are_transport_constructor_compatible(self):
        """The dict must ``**``-unpack into XilinxHwServerTransport cleanly."""
        kwargs = _chain_shape_kwargs("xck26")
        t = XilinxHwServerTransport(fpga_name="xck26", **kwargs)
        self.assertTrue(t.use_register_ir)
        # In register mode, dr_extra_bits is forced to 0 (xsdb handles bypass).
        self.assertEqual(t.dr_extra_bits, 0)


class RpcFtdiProgramTests(unittest.TestCase):
    def test_connect_program_reaches_the_ftdi_transport(self):
        t = RpcServer()._build_transport({"backend": "ftdi", "program": "top.bit"})
        self.assertEqual(t.bitfile, "top.bit")
        self.assertIsNone(RpcServer()._build_transport({"backend": "ftdi"}).bitfile)

    def test_side_connects_never_program(self):
        # An EIO/AXI/UART controller's own transport must not reprogram the
        # FPGA under the session, even if the client sends `program`.
        for backend in ("ftdi", "hw_server"):
            with self.subTest(backend=backend):
                req = {"backend": backend, "program": "top.bit"}
                self.assertIsNone(RpcServer()._new_transport(req, side=True).bitfile)
                self.assertEqual(req["program"], "top.bit")  # caller's dict untouched


class RpcChainShapeTests(unittest.TestCase):
    """The RPC server (web UI, MCP) builds hw_server transports like the CLI."""

    def _transport(self, **req):
        return RpcServer()._build_transport({"backend": "hw_server", **req})

    def test_mpsoc_tap_uses_register_ir(self):
        # Without register-IR mode, raw opcodes on the PL TAP + ARM DAP chain
        # leave USER2-4 unreachable.
        for tap in ("xck26", "xczu7ev"):
            with self.subTest(tap=tap):
                self.assertTrue(self._transport(tap=tap).use_register_ir)

    def test_mpsoc_explicit_ir_table_still_uses_register_ir(self):
        t = self._transport(tap="xck26", ir_table="xilinx7")
        self.assertTrue(t.use_register_ir)
        self.assertEqual(t.dr_extra_bits, 0)

    def test_standalone_ultrascale_uses_register_ir(self):
        t = self._transport(tap="xcku040")
        self.assertTrue(t.use_register_ir)
        self.assertEqual(t.dr_extra_bits, 0)

    def test_explicit_ir_table_wins_over_the_inferred_one(self):
        t = self._transport(tap="xc7a100t", ir_table="gowin")
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_GOWIN)

    def test_7_series_keeps_transport_defaults(self):
        t = self._transport(tap="xc7a100t")
        self.assertFalse(t.use_register_ir)
        self.assertEqual(t.ir_length, 6)


class MakeTransportTests(unittest.TestCase):
    """CLI transport construction convenience."""

    def test_openocd_gowin_tap_uses_gowin_ir_table(self):
        args = argparse.Namespace(
            backend="openocd",
            host="127.0.0.1",
            port=6666,
            tap="GW1NR-9C.tap",
        )
        t = _make_transport(args)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_GOWIN)

    def test_openocd_future_gowin_tap_uses_gowin_ir_table(self):
        args = argparse.Namespace(
            backend="openocd",
            host="127.0.0.1",
            port=6666,
            tap="GW5A-25.tap",
        )
        t = _make_transport(args)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_GOWIN)

    def test_openocd_polarfire_tap_uses_polarfire_ir_table(self):
        for tap in ("MPFS095T.tap", "mpf300t.tap"):
            args = argparse.Namespace(
                backend="openocd",
                host="127.0.0.1",
                port=6666,
                tap=tap,
            )
            t = _make_transport(args)
            self.assertIsInstance(t, OpenOcdTransport)
            self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_POLARFIRE, tap)

    def test_openocd_efinix_tap_uses_efinix_ir_table(self):
        args = argparse.Namespace(
            backend="openocd",
            host="127.0.0.1",
            port=6666,
            tap="trion-t20.tap",
        )
        t = _make_transport(args)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_EFINIX)

    def test_openocd_ecp5_tap_uses_ecp5_ir_table(self):
        for tap in ("ecp5.tap", "lfe5u25.tap", "LFE5UM5G-85F.tap"):
            args = argparse.Namespace(
                backend="openocd", host="127.0.0.1", port=6666, tap=tap,
            )
            t = _make_transport(args)
            self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_ECP5, tap)
            self.assertEqual(t.ir_table, {1: 0x32, 2: 0x38})

    def test_openocd_xilinx_tap_keeps_default_ir_table(self):
        args = argparse.Namespace(
            backend="openocd",
            host="127.0.0.1",
            port=6666,
            tap="xc7a100t.tap",
        )
        t = _make_transport(args)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_XILINX7)

    def test_usb_blaster_backend_uses_quartus_stp_transport(self):
        args = argparse.Namespace(
            backend="usb_blaster",
            host="127.0.0.1",
            port=6666,
            tap="@1: 10M50DA",
            hardware="USB-Blaster [USB-0]",
            quartus_stp="quartus_stp",
        )
        t = _make_transport(args)
        self.assertIsInstance(t, QuartusStpTransport)
        self.assertEqual(t.hardware_name, "USB-Blaster [USB-0]")
        self.assertEqual(t.device_name, "@1: 10M50DA")

    def test_usb_blaster_default_tap_auto_selects_device(self):
        for tap in ("", "auto", "xc7a100t", "xc7a100t.tap"):
            with self.subTest(tap=tap):
                args = argparse.Namespace(
                    backend="usb_blaster",
                    host="127.0.0.1",
                    port=6666,
                    tap=tap,
                    hardware=None,
                    quartus_stp=None,
                )
                t = _make_transport(args)
                self.assertIsInstance(t, QuartusStpTransport)
                self.assertIsNone(t.device_name)

    def test_openocd_bursts_by_default_only_for_polarfire(self):
        parser = build_parser()
        cases = (
            ("MPFS095T.tap", [], True),
            ("MPFS095T.tap", ["--no-burst"], False),
            ("xc7a100t.tap", [], False),
            ("xc7a100t.tap", ["--burst"], True),
            ("GW1NR-9C.tap", [], False),
        )
        for tap, flags, burst in cases:
            with self.subTest(tap=tap, flags=flags):
                args = parser.parse_args(
                    ["--backend", "openocd", "--tap", tap, *flags, "probe"]
                )
                t = _make_transport(args)
                self.assertEqual(t.burst, burst)
                self.assertTrue(t.single_chain_burst)
        args = parser.parse_args(
            ["--backend", "openocd", "--tap", "MPFS095T.tap", "--two-chain-burst", "probe"]
        )
        self.assertFalse(_make_transport(args).single_chain_burst)

    def test_ftdi_backend_detects_family_unless_tap_given(self):
        from fcapz.ftdi_transport import FtdiMpsseTransport

        parser = build_parser()
        args = parser.parse_args(
            ["--backend", "ftdi", "--hardware", "Embedded FlashPro5 A",
             "--tck-mhz", "15", "probe"]
        )
        t = _make_transport(args)
        self.assertIsInstance(t, FtdiMpsseTransport)
        self.assertEqual(t.device, "Embedded FlashPro5 A")
        self.assertEqual(t.tck_hz, 15e6)
        self.assertEqual(t.ir_table, {})
        self.assertIsNone(t._burst_arg)
        args = parser.parse_args(
            ["--backend", "ftdi", "--tap", "MPFS095T", "--no-burst", "probe"]
        )
        t = _make_transport(args)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_POLARFIRE)
        self.assertIs(t._burst_arg, False)
        args = parser.parse_args(["--backend", "ftdi", "--burst", "probe"])
        self.assertIs(_make_transport(args)._burst_arg, True)
        args = parser.parse_args(["--backend", "ftdi", "--tap", "xcku040", "probe"])
        self.assertEqual(_make_transport(args).ir_table, OpenOcdTransport.IR_TABLE_US)
        self.assertIsNone(_make_transport(args).bitfile)
        args = parser.parse_args(["--backend", "ftdi", "--program", "top.bit", "probe"])
        self.assertEqual(_make_transport(args).bitfile, "top.bit")

    def test_no_burst_flag_declares_a_build_without_burst(self):
        parser = build_parser()
        for backend, tap in (("hw_server", "xc7a100t"), ("usb_blaster", "auto")):
            for flags, burst in (([], True), (["--no-burst"], False)):
                with self.subTest(backend=backend, flags=flags):
                    args = parser.parse_args(
                        ["--backend", backend, "--tap", tap, *flags, "probe"]
                    )
                    self.assertEqual(_make_transport(args).burst, burst)



class RpcMainErrorEnvelopeTests(unittest.TestCase):
    def test_error_reply_carries_no_traceback(self):
        # BUG-298: the stdin server's error reply has no source path (trace
        # is just "Type: message"); the traceback is logged at DEBUG on
        # fcapz.rpc instead.
        from unittest import mock

        from fcapz import rpc

        lines = iter(["{not json", '{"cmd": "bogus"}'])

        def fake_input():
            try:
                return next(lines)
            except StopIteration:
                raise EOFError from None

        out = io.StringIO()
        with mock.patch("builtins.input", fake_input), contextlib.redirect_stdout(out):
            with self.assertLogs("fcapz.rpc", level="DEBUG") as logs:
                self.assertEqual(rpc.main(), 0)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(len(replies), 2)
        for reply in replies:
            self.assertIs(reply["ok"], False)
            self.assertEqual(reply["trace"], f"{reply['type']}: {reply['error']}")
            self.assertNotIn("File", reply["trace"])
        self.assertEqual(replies[0]["type"], "JSONDecodeError")
        self.assertTrue(any("Traceback" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
