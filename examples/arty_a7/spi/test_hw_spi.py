# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Hardware test of fcapz_spi_reg_iface on the Arty A7.

Programs the bitstream built by ``build_spi.py`` and runs ``spi_checks.py`` at
several SCK rates.  Run from the repository root:

    python -m pytest examples/arty_a7/spi/test_hw_spi.py -v

Environment:

FPGACAP_SKIP_HW=1              skip the module
FPGACAP_SPI_HDL=verilog|vhdl   which adapter to load (default verilog)
FPGACAP_BITFILE=<path>         a bitstream other than the default one
FPGACAP_HW_PORT=<port>         hw_server port (default 3121)
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import spi_checks  # noqa: E402
from spi_link import JtagSpiPort  # noqa: E402

from fcapz.transport import XilinxHwServerTransport  # noqa: E402

_ROOT = Path(__file__).resolve().parents[3]
_HDL = os.environ.get("FPGACAP_SPI_HDL", "verilog").lower()
_DEFAULT_BIT = _ROOT / "build" / "arty_a7_spi" / (
    "arty_a7_spi_top" + ("_vhdl" if _HDL == "vhdl" else "") + ".bit")
BITFILE = Path(os.environ.get("FPGACAP_BITFILE") or _DEFAULT_BIT).resolve()

# SCK half periods in 100 MHz clocks: 1, 5, 12.5 and 25 MHz.
HALF_PERIODS = (50, 10, 4, 2)
FASTEST = 2

_jtag = None
_port = None


def setUpModule():
    global _jtag, _port
    if os.environ.get("FPGACAP_SKIP_HW"):
        raise unittest.SkipTest("FPGACAP_SKIP_HW set")
    if _HDL not in ("verilog", "vhdl"):
        raise ValueError(f"FPGACAP_SPI_HDL must be verilog or vhdl, not {_HDL!r}")
    if not BITFILE.exists():
        raise unittest.SkipTest(f"bitfile not found: {BITFILE} (run build_spi.py)")
    # Bound to the Arty's FPGA by name: other boards may share the hw_server.
    _jtag = XilinxHwServerTransport(
        port=int(os.environ.get("FPGACAP_HW_PORT", "3121")),
        fpga_name="xc7a100t", bitfile=BITFILE.as_posix())
    try:
        _jtag.connect()
        _port = JtagSpiPort(_jtag)
        _port.check_id()
        _port.set_half_period(FASTEST)
        # Only the first frame after programming can show the reset release.
        spi_checks.check_first_frame(_port)
    except BaseException:
        _jtag.close()
        raise


def tearDownModule():
    if _jtag is not None:
        _jtag.close()


class ArtySpiTests(unittest.TestCase):
    def setUp(self):
        _port.enable_errors.clear()
        _port.set_half_period(FASTEST)

    def _at_each_rate(self, check, *args):
        for half in HALF_PERIODS:
            with self.subTest(sck_mhz=_port.set_half_period(half) / 1e6):
                _port.enable_errors.clear()
                check(_port, *args)

    def test_discovery(self):
        spi_checks.check_discovery(_port)

    def test_frames(self):
        self._at_each_rate(spi_checks.check_frames)

    def test_eio(self):
        self._at_each_rate(spi_checks.check_eio, 100)

    def test_captures(self):
        self._at_each_rate(spi_checks.check_captures, 5)

    def test_full_depth(self):
        spi_checks.check_full_depth(_port)

    def test_reset(self):
        spi_checks.check_reset(_port)


if __name__ == "__main__":
    unittest.main()
