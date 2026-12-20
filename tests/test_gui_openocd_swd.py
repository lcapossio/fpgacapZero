# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The GUI over SWD: the main window, real OpenOCD and the simulated board."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import swd_sim  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QPushButton  # noqa: E402

from fcapz.gui.app_window import MainWindow  # noqa: E402
from fcapz.gui.settings import GuiSettings  # noqa: E402

pytestmark = pytest.mark.gui


@pytest.fixture
def sim():
    if not (shutil.which("iverilog") and shutil.which("vvp")):
        pytest.skip("Icarus Verilog not found")
    openocd = swd_sim.find_openocd()
    if openocd is None:
        pytest.skip("no OpenOCD with SWD over remote_bitbang (see FCAPZ_SIM_OPENOCD)")
    board = swd_sim.SwdSim(openocd)
    yield board
    assert board.close() == 0, "the testbench found a fault on the SWD wires"


def test_scan_connect_capture_and_eio(qtbot, tmp_path, sim):
    settings = GuiSettings()
    settings.connection.backend = "openocd_swd"
    settings.connection.port = sim.tcl_port
    settings.viewers.open_viewer_after_capture = False
    window = "fcapz.gui.app_window."
    with (
        patch(window + "default_gui_config_path", return_value=tmp_path / "gui.toml"),
        patch(window + "load_gui_settings", return_value=settings),
        patch(window + "save_gui_settings"),
        patch(window + "QMessageBox.critical") as failed,
        patch(window + "QMessageBox.warning") as warned,
    ):
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        w._conn._scan_targets()
        qtbot.waitUntil(lambda: w._conn._scan_thread is None, timeout=20_000)
        assert w._conn._tap.findText("fcapz.mem") >= 0
        w._conn._tap.hidePopup()

        w._conn.request_connect()
        qtbot.waitUntil(lambda: w._analyzer is not None or failed.called, timeout=30_000)
        assert not failed.called, failed.call_args
        try:
            assert w._conn._status.text() == "Connected \u2014 ELA identity OK."
            # The EIO attaches itself; the EJTAG bridges cannot.
            assert (w._eio.bscan_chain, w._eio.instance) == (1, 1)
            assert not w._axi_panel._attach.isEnabled()
            assert not w._uart_panel._attach.isEnabled()
            w._eio.write_outputs(0x55)
            assert w._eio.read_inputs() == 0xFFFF_FFAA

            w._capture._pre.setValue(4)
            w._capture._post.setValue(8)
            w._capture._trig_val.setText("0")
            w._capture._trig_mask.setText("0xFF")
            w._capture._timeout.setText("60")
            button = next(b for b in w._capture.findChildren(QPushButton)
                          if b.text() == "Arm")
            qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
            qtbot.waitUntil(
                lambda: w._history._table.rowCount() > 0 and not w._capture_running(),
                timeout=60_000)
            assert w._history._entries[-1].result.samples == [
                (i - 4) & 0xFF for i in range(13)]
        finally:
            w._on_disconnect()
        assert not warned.called, warned.call_args
