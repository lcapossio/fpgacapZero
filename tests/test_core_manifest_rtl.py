# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The core.json RTL lists can build the manager shells, tiny and AXI wrappers."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Vendor primitives are not RTL sources; their simulation stubs stand in.
# Gowin's GW_JTAG declaration (rtl/gowin/gw_jtag.v) is in the manifest, and
# the Efinix hub takes its TAP as ports.
STUBS = {
    "xilinx7": ROOT / "sim" / "bscane2_stub.v",
    "xilinxus": ROOT / "sim" / "bscane2_stub.v",
    "intel": ROOT / "sim" / "sld_virtual_jtag_stub.v",
    "ecp5": ROOT / "sim" / "jtagg_stub.v",
    "polarfire": ROOT / "sim" / "ujtag_stub.v",
    "gowin": None,
    "efinix": None,
}


class CoreManifestTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("iverilog"), "iverilog not on PATH")
    def test_manager_shells_elaborate_from_manifest_sources(self):
        self._elaborate_from_manifest(
            [(f"fcapz_debug_multi_{vendor}", stub) for vendor, stub in STUBS.items()]
        )

    @unittest.skipUnless(shutil.which("iverilog"), "iverilog not on PATH")
    def test_tiny_wrappers_elaborate_from_manifest_sources(self):
        tops = [(f"fcapz_ela_tiny_{vendor}", stub) for vendor, stub in STUBS.items()]
        self._elaborate_from_manifest(tops + [("fcapz_ela_tiny_uart", None)])

    @unittest.skipUnless(shutil.which("iverilog"), "iverilog not on PATH")
    def test_axi_wrappers_elaborate_from_manifest_sources(self):
        self._elaborate_from_manifest([("fcapz_ela_axi", None), ("fcapz_eio_axil", None)])

    def _elaborate_from_manifest(self, tops: list[tuple[str, Path | None]]) -> None:
        manifest = json.loads((ROOT / "core.json").read_text(encoding="utf-8"))
        sources = [ROOT / f for f in manifest["files"]]
        missing = [str(s) for s in sources if not s.exists()]
        self.assertEqual(missing, [], "core.json lists files that do not exist")
        with tempfile.TemporaryDirectory(prefix="core-manifest-") as tmpdir:
            # Stage only the manifest's files, so a missing header or module
            # cannot be found elsewhere in the repository.
            staged = Path(tmpdir) / "src"
            for rel in manifest["files"]:
                dest = staged / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / rel, dest)
            include_dirs = sorted({str((staged / rel).parent) for rel in manifest["files"]})
            verilog = [str(staged / rel) for rel in manifest["files"] if rel.endswith(".v")]
            for top, stub in tops:
                with self.subTest(top=top):
                    self.assertIn(f"rtl/{top}.v", manifest["files"])
                    result = subprocess.run(
                        ["iverilog", "-g2012", "-s", top,
                         "-o", str(Path(tmpdir) / f"{top}.vvp")]
                        + [arg for d in include_dirs for arg in ("-I", d)]
                        + ([str(stub)] if stub else []) + verilog,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("ghdl"), "ghdl not on PATH")
    def test_vhdl_axi_tops_elaborate_from_manifest_sources(self):
        manifest = json.loads((ROOT / "core.json").read_text(encoding="utf-8"))
        sources = [str(ROOT / f) for f in manifest["files_vhdl"]]
        with tempfile.TemporaryDirectory(prefix="core-manifest-vhdl-") as tmpdir:
            result = subprocess.run(
                ["ghdl", "-a", "--std=08", *sources],
                cwd=tmpdir, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for top in ("fcapz_ela_axi", "fcapz_eio_axil", "fcapz_dcb", "fcapz_ela_deep"):
                with self.subTest(top=top):
                    result = subprocess.run(
                        ["ghdl", "-e", "--std=08", top],
                        cwd=tmpdir, capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
