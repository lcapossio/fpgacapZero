# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import unittest

import pytest
from fcapz.gui.settings import ConnectionSettings
from fcapz.gui.transport_from_settings import transport_from_connection
from fcapz.transport import (
    OpenOcdSwdTransport,
    OpenOcdTransport,
    QuartusStpTransport,
    XilinxHwServerTransport,
)

pytestmark = pytest.mark.gui


class TestTransportFromSettings(unittest.TestCase):
    def test_openocd_ultrascale_ir(self) -> None:
        c = ConnectionSettings(
            backend="openocd",
            host="10.0.0.1",
            port=7777,
            tap="foo.tap",
            ir_table="ultrascale",
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.host, "10.0.0.1")
        self.assertEqual(t.port, 7777)
        self.assertEqual(t.tap, "foo.tap")
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_US)
        self.assertEqual(t._connect_timeout_sec, 60.0)

    def test_openocd_swd(self) -> None:
        t = transport_from_connection(ConnectionSettings(
            backend="openocd_swd", host="10.0.0.1", port=7777, tap="fcapz.mem"))
        self.assertIsInstance(t, OpenOcdSwdTransport)
        self.assertEqual((t.host, t.port, t.target), ("10.0.0.1", 7777, "fcapz.mem"))
        self.assertEqual(t._connect_timeout_sec, 60.0)

    def test_openocd_gowin_ir(self) -> None:
        c = ConnectionSettings(
            backend="openocd",
            host="127.0.0.1",
            port=6666,
            tap="GW1NR-9C.tap",
            ir_table="gowin",
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.tap, "GW1NR-9C.tap")
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_GOWIN)

    def test_openocd_polarfire_ir(self) -> None:
        c = ConnectionSettings(
            backend="openocd",
            host="127.0.0.1",
            port=6666,
            tap="MPFS095T.tap",
            ir_table="polarfire",
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, OpenOcdTransport)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_POLARFIRE)
        self.assertTrue(t.burst)
        c.burst_path = "none"
        self.assertFalse(transport_from_connection(c).burst)

    def test_openocd_burst_stays_off_outside_polarfire(self) -> None:
        c = ConnectionSettings(backend="openocd", tap="xc7a100t.tap", ir_table="xilinx7")
        self.assertFalse(transport_from_connection(c).burst)

    def test_ftdi_auto_ir(self) -> None:
        from fcapz.ftdi_transport import FtdiMpsseTransport

        c = ConnectionSettings(
            backend="ftdi", hardware="Embedded FlashPro5 A", ir_table="auto"
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, FtdiMpsseTransport)
        self.assertEqual(t.device, "Embedded FlashPro5 A")
        self.assertEqual(t.ir_table, {})
        self.assertIsNone(t._burst_arg)
        c.burst_path = "none"
        c.ir_table = "polarfire"
        t = transport_from_connection(c)
        self.assertIs(t._burst_arg, False)
        self.assertEqual(t.ir_table, OpenOcdTransport.IR_TABLE_POLARFIRE)
        self.assertIsNone(t.bitfile)

    def test_ftdi_program_on_connect(self) -> None:
        c = ConnectionSettings(
            backend="ftdi", ir_table="auto", program="top.bit", program_on_connect=True
        )
        self.assertEqual(transport_from_connection(c).bitfile, "top.bit")
        c.program_on_connect = False
        self.assertIsNone(transport_from_connection(c).bitfile)

    def test_hw_server_port_remap_and_fpga_name(self) -> None:
        c = ConnectionSettings(
            backend="hw_server",
            host="127.0.0.1",
            port=6666,
            tap="xc7a35t.tap",
            program=None,
            ir_table="xilinx7",
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertEqual(t.port, 3121)
        self.assertEqual(t.fpga_name, "xc7a35t")
        self.assertEqual(t.ready_probe_timeout, 2.0)

    def test_hw_server_tap_without_suffix(self) -> None:
        c = ConnectionSettings(backend="hw_server", tap="myfpga")
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertEqual(t.fpga_name, "myfpga")

    def test_hw_server_xck26_uses_register_ir(self) -> None:
        c = ConnectionSettings(backend="hw_server", tap="xck26")
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertTrue(t.use_register_ir)
        self.assertEqual(t.dr_extra_bits, 0)

    def test_hw_server_ultrascale_uses_register_ir(self) -> None:
        c = ConnectionSettings(backend="hw_server", tap="xcku040")
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertTrue(t.use_register_ir)

    def test_hw_server_ready_timeout_when_program_set(self) -> None:
        c = ConnectionSettings(
            backend="hw_server",
            tap="xc7a100t",
            program="/tmp/x.bit",
            program_on_connect=True,
            hw_ready_timeout_sec=90.0,
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertEqual(t.ready_probe_timeout, 90.0)

    def test_hw_server_program_disabled_skips_bitfile(self) -> None:
        c = ConnectionSettings(
            backend="hw_server",
            tap="xc7a100t",
            program="/tmp/x.bit",
            program_on_connect=False,
            hw_ready_timeout_sec=90.0,
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertIsNone(t.bitfile)
        self.assertEqual(t.ready_probe_timeout, 2.0)

    def test_hw_server_post_program_and_poll_from_settings(self) -> None:
        c = ConnectionSettings(
            backend="hw_server",
            tap="xc7a100t",
            program="/tmp/x.bit",
            hw_post_program_delay_ms=350,
            hw_ready_poll_interval_ms=40,
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, XilinxHwServerTransport)
        self.assertEqual(t.post_program_delay_ms, 350)
        self.assertAlmostEqual(t.ready_poll_interval_sec, 0.04)

    def test_hw_server_burst_path_from_settings(self) -> None:
        for burst_path, single_chain, burst in (
            ("single_chain", True, True),
            ("two_chain", False, True),
            ("none", True, False),
        ):
            with self.subTest(burst_path=burst_path):
                t = transport_from_connection(ConnectionSettings(
                    backend="hw_server", tap="xc7a100t", burst_path=burst_path,
                ))
                self.assertEqual(t.single_chain_burst, single_chain)
                self.assertEqual(t.burst, burst)

    def test_usb_blaster_burst_path_from_settings(self) -> None:
        for burst_path, burst in (("single_chain", True), ("none", False)):
            with self.subTest(burst_path=burst_path):
                t = transport_from_connection(ConnectionSettings(
                    backend="usb_blaster", tap="auto", burst_path=burst_path,
                ))
                self.assertEqual(t.burst, burst)

    def test_usb_blaster_transport_from_settings(self) -> None:
        c = ConnectionSettings(
            backend="usb_blaster",
            tap="auto",
            hardware="DE25-Nano [USB-1]",
            quartus_stp=r"C:\altera_lite\quartus\bin64\quartus_stp.exe",
            connect_timeout_sec=42.0,
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, QuartusStpTransport)
        self.assertEqual(t.hardware_name, "DE25-Nano [USB-1]")
        self.assertIsNone(t.device_name)
        self.assertEqual(t._quartus_stp_path, r"C:\altera_lite\quartus\bin64\quartus_stp.exe")
        self.assertEqual(t.read_timeout_sec, 60.0)

    def test_usb_blaster_legacy_xilinx_tap_defaults_to_auto_device(self) -> None:
        for tap in ("", "auto", "xc7a100t", "xc7a100t.tap"):
            with self.subTest(tap=tap):
                c = ConnectionSettings(backend="usb_blaster", tap=tap)
                t = transport_from_connection(c)
                self.assertIsInstance(t, QuartusStpTransport)
                self.assertIsNone(t.device_name)

    def test_usb_blaster_explicit_tap_is_device_name(self) -> None:
        c = ConnectionSettings(
            backend="usb_blaster",
            tap="@1: A5E(A013BB23B|B013BB23BCS)/.. (0x4362C0DD)",
        )
        t = transport_from_connection(c)
        self.assertIsInstance(t, QuartusStpTransport)
        self.assertEqual(t.device_name, "@1: A5E(A013BB23B|B013BB23BCS)/.. (0x4362C0DD)")

    def test_unknown_backend(self) -> None:
        c = ConnectionSettings(backend="nope")
        with self.assertRaises(ValueError):
            transport_from_connection(c)


if __name__ == "__main__":
    unittest.main()
