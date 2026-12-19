# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""An ECP5 has one JTAGG site, so no ECP5 wrapper may instantiate two.

sim/run_yosys_check.py counts the cells of the elaborated Verilog; this covers
the VHDL wrappers too, which it does not read, by counting TAP adapters in the
source.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

RTL = Path(__file__).resolve().parent.parent / "rtl"

# A Verilog instance (module name, then #( or an instance name), or a VHDL
# direct entity instantiation.
TAP = {
    ".v": re.compile(r"^\s*jtag_tap_ecp5\s+(?:#|\w+\s*\()", re.MULTILINE),
    ".vhd": re.compile(r":\s*entity\s+work\.jtag_tap_ecp5\b", re.IGNORECASE),
}


class Ecp5SingleJtaggTests(unittest.TestCase):
    def test_each_wrapper_has_at_most_one_tap(self):
        wrappers = [*RTL.glob("fcapz_*_ecp5.v"), *(RTL / "vhdl").glob("fcapz_*_ecp5.vhd")]
        counts = {
            path.relative_to(RTL).as_posix(): len(
                TAP[path.suffix].findall(path.read_text(encoding="utf-8"))
            )
            for path in wrappers
        }
        self.assertEqual(counts.get("fcapz_ela_ecp5.v"), 1)
        self.assertEqual(counts.get("vhdl/fcapz_ela_ecp5.vhd"), 1)
        self.assertEqual({name: n for name, n in counts.items() if n > 1}, {})


if __name__ == "__main__":
    unittest.main()
