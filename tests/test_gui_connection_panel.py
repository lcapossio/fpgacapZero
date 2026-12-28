# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.gui

try:
    import PySide6  # noqa: F401
    _HAVE_PYSIDE = True
except ImportError:
    _HAVE_PYSIDE = False

if _HAVE_PYSIDE:
    import shiboken6
    from PySide6.QtCore import Qt, QThread
    from PySide6.QtWidgets import QApplication

    from fcapz.gui.connection_panel import ConnectionPanel, _find_quartus_stp_dir
    from fcapz.gui.settings import ConnectionSettings


@unittest.skipUnless(_HAVE_PYSIDE, "PySide6 not installed")
class TestConnectionPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_roundtrip_connection_settings(self) -> None:
        p = ConnectionPanel()
        src = ConnectionSettings(
            backend="hw_server",
            host="1.2.3.4",
            port=3121,
            tap="xc7.tap",
            program=r"C:\demo\design.bit",
            program_on_connect=False,
            ir_table="ultrascale",
            connect_timeout_sec=45.0,
            hw_ready_timeout_sec=120.0,
        )
        p.load_from_settings(src)
        out = p.connection_settings()
        self.assertEqual(out.backend, src.backend)
        self.assertEqual(out.host, src.host)
        self.assertEqual(out.port, src.port)
        self.assertEqual(out.tap, src.tap)
        self.assertIsNone(out.hardware)
        self.assertIsNone(out.quartus_stp)
        self.assertEqual(out.program, src.program)
        self.assertFalse(out.program_on_connect)
        self.assertEqual(out.ir_table, src.ir_table)
        self.assertEqual(out.connect_timeout_sec, 45.0)
        self.assertEqual(out.hw_ready_timeout_sec, 120.0)

    def test_burst_path_roundtrip_and_disabled_for_openocd(self) -> None:
        p = ConnectionPanel()
        for burst_path in ("two_chain", "none", "single_chain"):
            p.load_from_settings(ConnectionSettings(burst_path=burst_path))
            self.assertEqual(p.connection_settings().burst_path, burst_path)
            self.assertTrue(p._burst_path.isEnabled())
        p.load_from_settings(ConnectionSettings(backend="openocd"))
        self.assertFalse(p._burst_path.isEnabled())

    def test_scan_finish_populates_target_dropdown(self) -> None:
        p = ConnectionPanel()
        p.load_from_settings(ConnectionSettings(tap="custom.tap"))

        p._on_scan_targets_finished(["xc7a100t", "xck26"])

        self.assertEqual(p.connection_settings().tap, "custom.tap")
        items = [p._tap.itemText(i) for i in range(p._tap.count())]
        self.assertEqual(items, ["custom.tap", "xc7a100t", "xck26"])
        self.assertIn("2 target(s) found", p._status.text())

    def test_target_dropdown_accepts_custom_text(self) -> None:
        p = ConnectionPanel()

        p._tap.setEditText("my-custom-tap")

        self.assertEqual(p.connection_settings().tap, "my-custom-tap")

    def test_usb_blaster_roundtrip_connection_settings(self) -> None:
        p = ConnectionPanel()
        src = ConnectionSettings(
            backend="usb_blaster",
            tap="auto",
            hardware="DE25-Nano [USB-1]",
            quartus_stp=r"C:\altera_lite\25.1std\quartus\bin64\quartus_stp.exe",
            connect_timeout_sec=37.0,
        )

        p.load_from_settings(src)
        out = p.connection_settings()

        self.assertEqual(out.backend, "usb_blaster")
        self.assertEqual(out.tap, "auto")
        self.assertEqual(out.hardware, "DE25-Nano [USB-1]")
        self.assertEqual(
            out.quartus_stp,
            r"C:\altera_lite\25.1std\quartus\bin64\quartus_stp.exe",
        )
        self.assertEqual(out.connect_timeout_sec, 37.0)
        self.assertFalse(p._host.isEnabled())
        self.assertFalse(p._port.isEnabled())
        self.assertFalse(p._ir.isEnabled())
        self.assertFalse(p._tcp_timeout.isEnabled())
        self.assertTrue(p._tcp_timeout.isHidden())
        self.assertTrue(p._hardware.isEnabled())
        self.assertFalse(p._hardware.isHidden())
        self.assertFalse(p._quartus_row.isHidden())

    def test_usb_blaster_rewrites_legacy_xilinx_tap_to_auto(self) -> None:
        p = ConnectionPanel()

        p.load_from_settings(ConnectionSettings(backend="usb_blaster", tap="xc7a100t"))

        self.assertEqual(p.connection_settings().tap, "auto")

    def test_usb_blaster_rewrites_empty_tap_to_auto(self) -> None:
        p = ConnectionPanel()

        p.load_from_settings(ConnectionSettings(backend="usb_blaster", tap=""))

        self.assertEqual(p.connection_settings().tap, "auto")

    def test_burst_path_enabled_for_openocd_polarfire(self) -> None:
        p = ConnectionPanel()
        p.load_from_settings(ConnectionSettings(backend="openocd", ir_table="polarfire"))
        self.assertTrue(p._burst_path.isEnabled())
        p._ir.setCurrentIndex(p._ir.findData("gowin"))
        self.assertFalse(p._burst_path.isEnabled())

    def test_saved_ftdi_ir_preset_reaches_transport(self) -> None:
        from fcapz.gui.transport_from_settings import transport_from_connection
        from fcapz.transport import OpenOcdTransport

        panel = ConnectionPanel()
        panel._backend.setCurrentIndex(panel._backend.findData("ftdi"))
        panel._hardware.setText("Embedded FlashPro5 A")
        panel._ir.setCurrentIndex(panel._ir.findData("polarfire"))

        restored = ConnectionPanel()
        restored.load_from_settings(panel.connection_settings())
        settings = restored.connection_settings()
        self.assertEqual(settings.hardware, "Embedded FlashPro5 A")
        self.assertEqual(transport_from_connection(settings).ir_table,
                         OpenOcdTransport.IR_TABLE_POLARFIRE)

    def test_reloading_ftdi_settings_replaces_previous_ir_preset(self) -> None:
        panel = ConnectionPanel()
        panel.load_from_settings(ConnectionSettings(backend="ftdi", ir_table="auto"))
        panel.load_from_settings(ConnectionSettings(backend="ftdi", ir_table="gowin"))
        self.assertEqual(panel.connection_settings().ir_table, "gowin")
        panel.load_from_settings(ConnectionSettings(backend="ftdi", ir_table="auto"))
        self.assertEqual(panel.connection_settings().ir_table, "auto")

    def test_ftdi_backend_fields(self) -> None:
        p = ConnectionPanel()
        p.load_from_settings(ConnectionSettings(backend="hw_server"))
        p._backend.setCurrentIndex(p._backend.findData("ftdi"))
        self.assertEqual(p._ir.currentData(), "auto")
        self.assertFalse(p._host.isEnabled())
        self.assertFalse(p._tap.isEnabled())
        self.assertTrue(p._hardware.isEnabled())
        self.assertFalse(p._hardware.isHidden())
        self.assertTrue(p._quartus_row.isHidden())
        self.assertTrue(p._burst_path.isEnabled())
        self.assertEqual(p._hardware_label.text(), "FTDI adapter")
        self.assertTrue(p._program_on_connect.isEnabled())
        self.assertTrue(p._program.isEnabled())
        p._hardware.setText("Embedded FlashPro5 A")
        out = p.connection_settings()
        self.assertEqual((out.backend, out.ir_table), ("ftdi", "auto"))
        self.assertEqual(out.hardware, "Embedded FlashPro5 A")
        self.assertIsNone(p._validate())
        p._program_on_connect.setChecked(True)
        p._program.setText("")
        self.assertIn("bitfile path is empty", p._validate())
        p._program.setText("missing.bit")
        self.assertIn("Bitfile not found", p._validate())
        p._program_on_connect.setChecked(False)
        p._backend.setCurrentIndex(p._backend.findData("openocd"))
        self.assertEqual(p._ir.currentData(), "xilinx7")

    def test_quartus_rows_hidden_for_non_usb_backends(self) -> None:
        p = ConnectionPanel()

        p.load_from_settings(ConnectionSettings(backend="hw_server"))

        self.assertTrue(p._hardware.isHidden())
        self.assertTrue(p._quartus_row.isHidden())
        self.assertFalse(p._tcp_timeout.isHidden())

    def test_quartus_stp_dialog_uses_current_path_parent(self) -> None:
        p = ConnectionPanel()

        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "quartus_stp.exe"
            exe.write_text("", encoding="utf-8")
            p._quartus_stp.setText(str(exe))

            self.assertEqual(p._quartus_stp_dialog_dir(), str(Path(td)))

    def test_quartus_stp_dialog_uses_quartus_rootdir(self) -> None:
        p = ConnectionPanel()

        with tempfile.TemporaryDirectory() as td:
            quartus_root = Path(td) / "26.1" / "quartus"
            bin_dir = quartus_root / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "quartus_stp").write_text("", encoding="utf-8")
            with patch.dict(
                "os.environ",
                {"QUARTUS_ROOTDIR": str(quartus_root)},
            ):
                os.environ.pop("QUARTUS_ROOTDIR_OVERRIDE", None)
                self.assertEqual(p._quartus_stp_dialog_dir(), str(bin_dir))

    def test_quartus_stp_dialog_prefers_rootdir_override(self) -> None:
        p = ConnectionPanel()

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "25.1" / "quartus"
            override = base / "26.1" / "quartus"
            root_bin = root / "bin64"
            override_bin = override / "bin64"
            root_bin.mkdir(parents=True)
            override_bin.mkdir(parents=True)
            (root_bin / "quartus_stp.exe").write_text("", encoding="utf-8")
            (override_bin / "quartus_stp.exe").write_text("", encoding="utf-8")
            # Env-var precedence is decided before per-root version sorting.
            with patch.dict(
                "os.environ",
                {
                    "QUARTUS_ROOTDIR": str(root),
                    "QUARTUS_ROOTDIR_OVERRIDE": str(override),
                },
            ):
                self.assertEqual(p._quartus_stp_dialog_dir(), str(override_bin))

    def test_find_quartus_stp_dir_prefers_newer_install_and_bin64(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            old_bin = base / "25.1" / "quartus" / "bin64"
            new_bin = base / "26.1" / "quartus" / "bin"
            new_bin64 = base / "26.1" / "quartus" / "bin64"
            old_bin.mkdir(parents=True)
            new_bin.mkdir(parents=True)
            new_bin64.mkdir(parents=True)
            (old_bin / "quartus_stp.exe").write_text("", encoding="utf-8")
            (new_bin / "quartus_stp.exe").write_text("", encoding="utf-8")
            (new_bin64 / "quartus_stp.exe").write_text("", encoding="utf-8")

            self.assertEqual(
                _find_quartus_stp_dir(base),
                str(new_bin64),
            )

    def test_find_quartus_stp_dir_returns_root_when_no_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(_find_quartus_stp_dir(Path(td)), td)

    @patch("fcapz.gui.connection_panel.QMessageBox.information")
    def test_scan_finish_reports_empty_targets(self, info_box) -> None:
        p = ConnectionPanel()

        p._on_scan_targets_finished([])

        self.assertIn("no JTAG taps/targets", p._status.text())
        info_box.assert_called_once()

    @patch("fcapz.gui.connection_panel.QMessageBox.warning")
    def test_scan_failure_updates_status(self, warning_box) -> None:
        p = ConnectionPanel()

        p._on_scan_targets_failed("xsdb not found")

        self.assertEqual(p._status.text(), "Scan failed: xsdb not found")
        warning_box.assert_called_once()

    @patch("fcapz.gui.connection_panel.QMessageBox.information")
    @patch("fcapz.gui.connection_panel.QMessageBox.warning")
    def test_scan_worker_is_dropped_only_after_its_thread_exits(self, *_boxes) -> None:
        """The panel must still hold the worker while its thread deletes it.

        Dropping it then can destroy it from two threads at once and crash.
        """
        p = ConnectionPanel()
        p._backend.setCurrentIndex(p._backend.findData("hw_server"))
        go = threading.Event()
        finishing = threading.Event()
        joining = threading.Event()
        pending_delete: list[bool] = []
        joins: list[tuple[bool, tuple[object, ...]]] = []
        thread = QThread()  # the panel's, owned here so that it is always joined

        def scan(**_kw: object) -> list[str]:
            go.wait(10)
            return ["xck26"]

        def hold_finish() -> None:
            # On the scan thread, after ``finished`` and before the delete.
            pending_delete.append(shiboken6.isValid(worker))
            finishing.set()
            joining.wait(10)

        def join(*args: object) -> bool:
            joins.append((p._scan_worker is worker, args))
            joining.set()
            return QThread.wait(thread, 10_000)

        with (
            patch("fcapz.gui.worker.list_xilinx_hw_server_targets", side_effect=scan),
            patch.object(p, "_replace_scanned_targets"),
            patch.object(p._tap, "showPopup"),
            patch(
                "fcapz.gui.connection_panel.QThread",
                side_effect=[thread, AssertionError("started a second scan")],
            ),
        ):
            try:
                p._scan_targets()
                # Held here too, so an early drop fails a check, not the process.
                worker = p._scan_worker
                self.assertIsNotNone(worker)
                self.assertIs(p._scan_thread, thread)
                thread.wait = join
                thread.finished.connect(hold_finish, Qt.ConnectionType.DirectConnection)
                # Quit first: the thread then never runs its event loop, which
                # leaves the delete pending until after ``finished``.
                thread.quit()
                go.set()
                self.assertTrue(finishing.wait(10))
                # The panel has not seen ``finished`` yet: no second scan.
                p._scan_targets()
                deadline = time.monotonic() + 10
                while p._scan_thread is not None and time.monotonic() < deadline:
                    QApplication.processEvents()
                self.assertIsNone(p._scan_thread)
                self.assertIsNone(p._scan_worker)
                self.assertEqual(pending_delete, [True])
                # Joined once, with no time limit, while still holding the worker.
                self.assertEqual(joins, [(True, ())])
                self.assertFalse(shiboken6.isValid(worker))
            finally:
                go.set()
                joining.set()
                if shiboken6.isValid(thread):
                    thread.quit()
                    self.assertTrue(QThread.wait(thread, 10_000))

    @patch("fcapz.gui.connection_panel.QMessageBox.warning")
    def test_scan_can_be_retried_when_its_thread_does_not_start(self, warning_box) -> None:
        p = ConnectionPanel()
        p._backend.setCurrentIndex(p._backend.findData("hw_server"))

        with patch.object(QThread, "start", lambda *_args: None):
            p._scan_targets()

        warning_box.assert_called_once()
        self.assertIn("could not start", p._status.text())
        self.assertIsNone(p._scan_thread)
        self.assertIsNone(p._scan_worker)
        self.assertTrue(p._scan_targets_btn.isEnabled())


if __name__ == "__main__":
    unittest.main()
