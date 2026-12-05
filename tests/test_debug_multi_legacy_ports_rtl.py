# SPDX-License-Identifier: Apache-2.0

"""The public Verilog ELA/EIO wrappers accept their original positional ports."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RTL = ROOT / "rtl"
# Port counts from the ELA/EIO interfaces before AXI monitor support.
LEGACY_PORT_COUNTS = {
    "fcapz_debug_multi_core": 25,
    "fcapz_debug_multi": 18,
    "fcapz_debug_multi_ecp5": 8,
    "fcapz_debug_multi_efinix": 16,
    "fcapz_debug_multi_gowin": 14,
    "fcapz_debug_multi_intel": 8,
    "fcapz_debug_multi_polarfire": 14,
    "fcapz_debug_multi_xilinx7": 8,
    "fcapz_debug_multi_xilinxus": 8,
}


@pytest.mark.skipif(shutil.which("iverilog") is None, reason="requires Icarus Verilog")
@pytest.mark.parametrize(("module", "count"), LEGACY_PORT_COUNTS.items())
def test_legacy_positional_instantiation(tmp_path, module, count):
    # Compile each hub on its own so library lookup has to find its dependencies.
    # Leave ports open to isolate the check from port widths.
    bench = tmp_path / "legacy_positional.v"
    ports = "," * (count - 1)
    bench.write_text(f"module legacy_positional;\n{module} dut ({ports});\nendmodule\n")
    primitive_stubs = (
        "bscane2", "gw_jtag", "jtagg", "sld_virtual_jtag", "ujtag",
    )
    result = subprocess.run(
        ["iverilog", "-g2001", "-tnull", "-s", "legacy_positional",
         "-I", str(RTL), "-y", str(RTL), "-y", str(RTL / "jtag_tap"),
         *[str(ROOT / "sim" / f"{name}_stub.v") for name in primitive_stubs], str(bench)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
