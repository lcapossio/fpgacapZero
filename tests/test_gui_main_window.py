# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""
Programmatic GUI integration tests for :class:`fcapz.gui.app_window.MainWindow`.

Uses ``pytest-qt``'s ``qtbot`` (``QTest`` under the hood) plus mocked JTAG /
:class:`~fcapz.analyzer.Analyzer`. Marked ``@pytest.mark.gui`` (``pytest -m gui``).

Mark real on-target tests with ``@pytest.mark.hw``; default CI uses ``-m "not hw"``.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QThread, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QPushButton, QToolBar, QToolButton, QTreeWidget

import shiboken6

from fcapz.analyzer import CaptureResult
from fcapz.gui import app_window
from fcapz.gui.app_window import MainWindow
from fcapz.gui.settings import GuiSettings


def _button_with_text(root: Any, text: str) -> QPushButton:
    for b in root.findChildren(QPushButton):
        if b.text() == text:
            return b
    raise AssertionError(f"no QPushButton with text {text!r}")


def _toolbar_action(tb: QToolBar, text: str) -> QAction:
    for a in tb.actions():
        if a.text() == text:
            return a
    raise AssertionError(f"no toolbar QAction with text {text!r}")


class _FakeTransport:
    """Plain transport double for the connect worker.

    A ``MagicMock`` creates attributes (and reference cycles) on first use,
    on whichever thread touches them first; here that is the connect
    worker's thread.  USER1 answers as an ELA (``"LA"``), so the worker also
    asks for the core-manager block, which this core does not have.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def read_reg(self, addr: int) -> int:
        return 0x0004_4C41

    def read_reg_stable(self, addr: int, *args: Any, **kwargs: Any) -> int:
        return self.read_reg(addr)

    def write_reg(self, addr: int, value: int) -> None:
        pass

    def select_chain(self, chain: int) -> None:
        pass

    @contextmanager
    def slot_scope(self, slot: int | None, *, chain: int | None = None) -> Iterator[None]:
        yield

    def transaction_lock(self) -> threading.RLock:
        return self._lock

    def close(self) -> None:
        pass

    def cancel(self) -> None:
        pass


def _enter_successful_connect_mocks(ex: ExitStack, gui_path: Path) -> MagicMock:
    ex.enter_context(
        patch("fcapz.gui.app_window.default_gui_config_path", return_value=gui_path),
    )
    ex.enter_context(
        patch("fcapz.gui.app_window.load_gui_settings", return_value=GuiSettings()),
    )
    ex.enter_context(patch("fcapz.gui.app_window.save_gui_settings"))

    mock_transport = _FakeTransport()
    ex.enter_context(
        patch(
            "fcapz.gui.worker.transport_from_connection",
            return_value=mock_transport,
        ),
    )

    mock_an = MagicMock(name="analyzer")
    # The connect worker calls probe_optional(); probe() is kept for callers
    # that probe again after connecting.
    mock_an.probe_optional.return_value = mock_an.probe.return_value = {
        "version_major": 0,
        "version_minor": 3,
        "core_id": 0x4C41,
        "sample_width": 8,
        "depth": 1024,
        "num_channels": 1,
        "has_decimation": True,
        "has_ext_trigger": True,
        "has_storage_qualification": True,
        "has_timestamp": False,
        "timestamp_width": 32,
        "num_segments": 4,
        "probe_mux_w": 0,
        "trig_stages": 4,
    }
    mock_an.transport = mock_transport
    # Create the child mocks the connect worker calls here, on the GUI
    # thread, not lazily on the worker's.
    mock_an.connect.return_value = None
    mock_an.select_instance.return_value = None
    mock_an.close.return_value = None
    last_cfg: dict = {}

    def _configure(cfg: object) -> None:
        last_cfg["cfg"] = cfg

    def _capture(_timeout: float) -> CaptureResult:
        return CaptureResult(config=last_cfg["cfg"], samples=[0xAA, 0x55], overflow=False)

    mock_an.configure.side_effect = _configure
    mock_an.capture.side_effect = _capture
    mock_an.immediate_variant.side_effect = lambda c: c

    ex.enter_context(patch("fcapz.gui.worker.Analyzer", return_value=mock_an))
    return mock_an


@pytest.mark.gui
def test_main_toolbar_toolbuttons_visible(qtbot: Any, tmp_path: Path) -> None:
    """Regression: main actions toolbar must show labeled buttons with icons (see PR feedback)."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        # Wide enough that Qt does not move actions into the toolbar extension (») menu.
        w.resize(1920, 800)
        w.show()
        qtbot.waitExposed(w)
        tb = w.findChild(QToolBar, "mainToolbar")
        assert tb is not None
        assert tb.isVisible()
        assert tb.height() >= 20
        want = [
            "Connect",
            "Disconnect",
            "Configure",
            "Arm",
            "Trigger Immediate",
            "Stop",
        ]
        assert [a.text() for a in tb.actions() if a.text()] == want
        got: list[str] = []
        for b in tb.findChildren(QToolButton):
            t = b.text()
            if not t:
                continue
            assert b.isVisible(), t
            assert b.width() >= 40, t
            assert b.height() >= 18, t
            assert not b.icon().pixmap(24, 24).isNull(), t
            got.append(t)
        assert got == want


@pytest.mark.gui
def test_main_toolbar_actions_grayed_when_disconnected(qtbot: Any, tmp_path: Path) -> None:
    """Disabled QActions gray out tool buttons; only Connect is usable before connect."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        w.show()
        qtbot.waitExposed(w)
        tb = w.findChild(QToolBar, "mainToolbar")
        assert tb is not None
        assert _toolbar_action(tb, "Connect").isEnabled()
        for label in (
            "Disconnect",
            "Configure",
            "Arm",
            "Trigger Immediate",
            "Stop",
        ):
            assert not _toolbar_action(tb, label).isEnabled(), label

        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        assert not _toolbar_action(tb, "Connect").isEnabled()
        assert _toolbar_action(tb, "Disconnect").isEnabled()
        for label in ("Configure", "Arm", "Trigger Immediate"):
            assert _toolbar_action(tb, label).isEnabled(), label
        assert not _toolbar_action(tb, "Stop").isEnabled()


@pytest.mark.gui
def test_connect_and_disconnect_mocked(qtbot: Any, tmp_path: Path) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)

        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)
        assert "not programmed on connect" in w._conn._status.text()

        qtbot.mouseClick(_button_with_text(w, "Disconnect"), Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert w._analyzer is None


@pytest.mark.gui
def test_connect_worker_is_deleted_on_its_thread(qtbot: Any, tmp_path: Path) -> None:
    """The finished worker's C++ object is gone before the window drops it.

    It is deleted on its own thread as that thread stops, so a Python
    reference that outlives the window (or a garbage-collection pass on
    another thread) can no longer destroy it from the wrong thread.
    """
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        mock_an = _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        # Hold the connect until the observer below is attached.
        observing = threading.Event()
        mock_an.connect.side_effect = lambda *a, **k: observing.wait()

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)

        off_gui_thread: list[bool] = []
        gui_thread = QApplication.instance().thread()
        try:
            qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
            worker = w._connect_worker
            assert worker is not None
            worker.destroyed.connect(
                lambda *_: off_gui_thread.append(QThread.currentThread() is not gui_thread),
                Qt.ConnectionType.DirectConnection,
            )
        finally:
            observing.set()
        qtbot.waitUntil(lambda: w._connect_thread is None, timeout=5000)
        assert w._analyzer is not None
        assert not shiboken6.isValid(worker)
        assert off_gui_thread == [True]


@pytest.mark.gui
def test_parking_a_capture_keeps_its_already_queued_result(
    qtbot: Any, tmp_path: Path
) -> None:
    """A result the run queued before a timed-out stop is still recorded."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        mock_an = _enter_successful_connect_mocks(ex, gui_path)
        for meth in ("critical", "warning", "about"):
            ex.enter_context(patch(f"fcapz.gui.app_window.QMessageBox.{meth}"))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        release = threading.Event()
        started = threading.Event()
        configured = mock_an.capture.side_effect

        def _blocking_capture(timeout: float) -> CaptureResult:
            started.set()
            assert release.wait(10)
            return configured(timeout)

        mock_an.capture.side_effect = _blocking_capture
        before = w._history._table.rowCount()
        qtbot.mouseClick(_button_with_text(w, "Trigger Immediate"), Qt.MouseButton.LeftButton)
        assert started.wait(5)
        worker = w._cap_worker
        # A result emitted off the GUI thread and still queued, as a finished
        # continuous cycle would leave it while the next cycle waits.
        emitter = threading.Thread(target=lambda: worker.progress.emit(configured(1.0)))
        emitter.start()
        emitter.join()
        w._console_interrupt_shutdown = True  # short stop wait, so the run is parked
        try:
            assert w._stop_capture_thread()
        finally:
            w._console_interrupt_shutdown = False
            release.set()
        assert w._history._table.rowCount() == before + 1


@pytest.mark.gui
def test_parked_capture_finishing_late_leaves_the_next_one_alone(
    qtbot: Any, tmp_path: Path
) -> None:
    """A capture parked by a timed-out stop must not clear or feed the next one."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        mock_an = _enter_successful_connect_mocks(ex, gui_path)
        for meth in ("critical", "warning", "about"):
            ex.enter_context(patch(f"fcapz.gui.app_window.QMessageBox.{meth}"))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        releases = [threading.Event(), threading.Event()]
        calls: list[int] = []
        configured = mock_an.capture.side_effect

        def _blocking_capture(timeout: float) -> CaptureResult:
            n = len(calls)
            calls.append(n)
            assert releases[n].wait(10)
            return configured(timeout)

        mock_an.capture.side_effect = _blocking_capture
        before = w._history._table.rowCount()
        trigger = _button_with_text(w, "Trigger Immediate")

        qtbot.mouseClick(trigger, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: calls == [0], timeout=5000)
        thread_a = w._cap_thread
        run_a = w._cap_run
        w._console_interrupt_shutdown = True  # short stop wait, so A is parked
        try:
            w._stop_capture_thread()
        finally:
            w._console_interrupt_shutdown = False
        assert w._cap_thread is None
        assert run_a in app_window._parked_runs and not run_a.active

        qtbot.mouseClick(trigger, Qt.MouseButton.LeftButton)
        thread_b = w._cap_thread
        assert thread_b is not None and thread_b is not thread_a

        releases[0].set()  # A finishes late; B then gets the transaction lock
        qtbot.waitUntil(lambda: calls == [0, 1], timeout=5000)
        # A's thread stops and the run is released on the GUI thread.
        qtbot.waitUntil(lambda: run_a not in app_window._parked_runs, timeout=5000)
        assert run_a.thread is None
        for _ in range(5):
            QApplication.processEvents()
        assert w._cap_thread is thread_b
        assert w._capture_running()

        releases[1].set()
        qtbot.waitUntil(lambda: not w._capture_running(), timeout=5000)
        # Only B's result is recorded; A's was cut off when it was parked.
        assert w._history._table.rowCount() == before + 1


@pytest.mark.gui
def test_single_capture_updates_history_mocked(qtbot: Any, tmp_path: Path) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        for meth in ("critical", "warning", "about"):
            ex.enter_context(patch(f"fcapz.gui.app_window.QMessageBox.{meth}"))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)

        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        before = w._history._table.rowCount()
        qtbot.mouseClick(_button_with_text(w, "Trigger Immediate"), Qt.MouseButton.LeftButton)

        def _done() -> bool:
            return w._history._table.rowCount() > before and not w._capture_running()

        qtbot.waitUntil(_done, timeout=8000)
        assert w._history._table.rowCount() == before + 1


@pytest.mark.gui
def test_connect_failure_does_not_leave_analyzer(qtbot: Any, tmp_path: Path) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        ex.enter_context(
            patch("fcapz.gui.app_window.default_gui_config_path", return_value=gui_path),
        )
        ex.enter_context(
            patch("fcapz.gui.app_window.load_gui_settings", return_value=GuiSettings()),
        )
        ex.enter_context(patch("fcapz.gui.app_window.save_gui_settings"))
        ex.enter_context(
            patch(
                "fcapz.gui.worker.transport_from_connection",
                side_effect=OSError("no cable"),
            ),
        )
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._connect_thread is None, timeout=5000)
        assert w._analyzer is None


@pytest.mark.gui
def test_eio_attach_passes_managed_instance(qtbot: Any, tmp_path: Path) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        eio_cls = ex.enter_context(patch("fcapz.gui.app_window.EioController"))
        eio = eio_cls.return_value
        eio.in_w = 8
        eio.out_w = 8
        eio.version_major = 0
        eio.version_minor = 4
        eio.bscan_chain = 1
        eio.instance = 3
        eio.read_outputs.return_value = 0

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        w._eio_panel._chain_spin.setValue(1)
        w._eio_panel._managed_slot.setChecked(True)
        w._eio_panel._instance_spin.setValue(3)
        qtbot.mouseClick(_button_with_text(w._eio_panel, "Attach EIO"), Qt.MouseButton.LeftButton)

        eio_cls.assert_called_with(
            w._analyzer.transport, chain=1, instance=3, base_addr=0
        )
        eio.attach.assert_called_once()


def test_eio_attach_passes_shared_chain_base_addr(qtbot: Any, tmp_path: Path) -> None:
    """Gowin shared-chain EIO: chain 1, no managed slot, mux offset 0x8000."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        eio_cls = ex.enter_context(patch("fcapz.gui.app_window.EioController"))
        eio = eio_cls.return_value
        eio.in_w = 2
        eio.out_w = 6
        eio.version_major = 0
        eio.version_minor = 4
        eio.bscan_chain = 1
        eio.instance = None
        eio.read_outputs.return_value = 0

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        w._eio_panel._chain_spin.setValue(1)
        w._eio_panel._base_addr_spin.setValue(0x8000)
        qtbot.mouseClick(_button_with_text(w._eio_panel, "Attach EIO"), Qt.MouseButton.LeftButton)

        eio_cls.assert_called_with(
            w._analyzer.transport, chain=1, instance=None, base_addr=0x8000
        )
        eio.attach.assert_called_once()


@pytest.mark.gui
def test_eio_detach_reenables_managed_slot_choice(qtbot: Any, tmp_path: Path) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        eio_cls = ex.enter_context(patch("fcapz.gui.app_window.EioController"))
        eio = eio_cls.return_value
        eio.in_w = 8
        eio.out_w = 8
        eio.version_major = 0
        eio.version_minor = 4
        eio.bscan_chain = 1
        eio.instance = 2
        eio.read_outputs.return_value = 0

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        w._eio_panel._chain_spin.setValue(1)
        w._eio_panel._managed_slot.setChecked(True)
        w._eio_panel._instance_spin.setValue(2)
        qtbot.mouseClick(_button_with_text(w._eio_panel, "Attach EIO"), Qt.MouseButton.LeftButton)

        assert not w._eio_panel._instance_spin.isEnabled()
        qtbot.mouseClick(_button_with_text(w._eio_panel, "Detach EIO"), Qt.MouseButton.LeftButton)
        assert w._eio is None
        assert w._eio_panel._instance_spin.isEnabled()
        w._eio_panel._instance_spin.setValue(3)
        eio.instance = 3
        qtbot.mouseClick(_button_with_text(w._eio_panel, "Attach EIO"), Qt.MouseButton.LeftButton)

        assert eio_cls.call_args_list[-1].kwargs["instance"] == 3


@pytest.mark.gui
@pytest.mark.parametrize("outcome", ["success", "unavailable", "busy"])
def test_managed_eio_switch_keeps_outputs_on_displayed_slot(
    qtbot: Any, tmp_path: Path, outcome: str
) -> None:
    with ExitStack() as ex:
        analyzer = _enter_successful_connect_mocks(ex, tmp_path / "gui.toml")
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        w._analyzer = analyzer
        panel = w._eio_panel
        panel.set_transport(analyzer.transport)
        panel.set_managed_eio_slots([2, 3])
        cores = {}
        for slot in (2, 3):
            core = MagicMock(instance=slot, bscan_chain=1, in_w=4, out_w=4)
            core.read_outputs.return_value = 0
            cores[slot] = core
        w._eio = cores[2]
        panel.bind_eio(analyzer.transport, cores[2])
        # A general discovery sweep returns the first responsive slot.
        ex.enter_context(patch.object(w, "_discover_eio", return_value=cores[2]))
        factory = ex.enter_context(
            patch("fcapz.gui.app_window.EioController", return_value=cores[3])
        )
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.warning"))
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.information"))
        if outcome == "unavailable":
            cores[3].attach.side_effect = RuntimeError("slot unavailable")
        with patch.object(w, "_capture_running", return_value=outcome == "busy"):
            panel._core_combo.setCurrentIndex(1)

        expected = 3 if outcome == "success" else 2
        assert panel._core_combo.currentData() == panel.instance() == expected
        assert panel._slot_value.text() == f"slot {expected}"
        assert w._eio is cores[expected]
        if outcome == "busy":
            factory.assert_not_called()
        else:
            assert factory.call_args.kwargs["instance"] == 3
            cores[3].attach.assert_called_once()
        panel._out_checks[1].click()
        cores[expected].set_bit.assert_called_once_with(1, 1)
        other = 2 if expected == 3 else 3
        cores[other].set_bit.assert_not_called()


@pytest.mark.gui
def test_jtag_hierarchy_shows_managed_slots(qtbot: Any, tmp_path: Path) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))

        class FakeManager:
            def __init__(self, _transport: object) -> None:
                pass

            def probe(self) -> dict[str, int]:
                return {
                    "version_major": 0,
                    "version_minor": 4,
                    "core_id": 0x434D,
                    "num_slots": 4,
                    "active": 0,
                    "window_stride": 0,
                    "capabilities": 3,
                }

            def slot_info(self, instance: int) -> dict[str, int]:
                return {
                    "instance": instance,
                    "core_id": [0x4C41, 0x4C41, 0x494F, 0x494F][instance],
                    "capabilities": [1, 1, 0, 0][instance],
                }

        ex.enter_context(patch("fcapz.gui.worker.ElaManager", FakeManager))
        eio_cls = ex.enter_context(patch("fcapz.gui.app_window.EioController"))
        eio = eio_cls.return_value
        eio.in_w = 8
        eio.out_w = 8
        eio.version_major = 0
        eio.version_minor = 4
        eio.bscan_chain = 1
        eio.instance = 2
        eio.read_outputs.return_value = 0

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        assert w._dock_capture.windowTitle() == "ELA"
        assert w._dock_eio.windowTitle() == "EIO"
        assert w._capture._ela_core.isEnabled()
        assert w._capture._ela_core.itemText(0) == "core 0"
        assert w._capture._ela_core.itemText(1) == "core 1"
        assert w._eio_panel._managed_slot.isChecked()
        assert w._eio_panel._instance_spin.value() == 2
        assert w._eio_panel._core_combo.isEnabled()
        assert w._eio_panel._core_combo.itemText(0) == "core 2"
        assert w._eio_panel._core_combo.itemText(1) == "core 3"
        assert not w._eio_panel._attach_btn.isVisible()
        eio.attach.assert_called_once()

        tree = w.findChild(QTreeWidget)
        assert tree is not None
        rows: list[str] = []
        for i in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(i)
            rows.append(top.text(0))
            for j in range(top.childCount()):
                child = top.child(j)
                rows.append(f"{child.text(0)} {child.text(1)}")
        assert "USER1" in rows
        assert any("slot 2" in r and "EIO" in r for r in rows)
        assert any("slot 0" in r and "Selectable ELA capture" in r for r in rows)


@pytest.mark.gui
def test_connect_selects_the_first_ela_slot(qtbot: Any, tmp_path: Path) -> None:
    """A hub whose slot 0 is an EIO: the capture analyzer takes slot 1."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        mock_an = _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        eio = ex.enter_context(patch("fcapz.gui.app_window.EioController")).return_value
        eio.in_w = eio.out_w = 8
        eio.version_major, eio.version_minor = 0, 4
        eio.bscan_chain, eio.instance = 1, 0
        eio.read_outputs.return_value = 0

        class FakeManager:
            def __init__(self, _transport: object) -> None:
                pass

            def probe(self) -> dict[str, int]:
                return {
                    "version_major": 0,
                    "version_minor": 4,
                    "core_id": 0x434D,
                    "num_slots": 2,
                    "active": 0,
                    "window_stride": 0,
                    "capabilities": 3,
                }

            def slot_info(self, instance: int) -> dict[str, int]:
                return {
                    "instance": instance,
                    "core_id": [0x494F, 0x4C41][instance],
                    "capabilities": [0, 1][instance],
                }

        ex.enter_context(patch("fcapz.gui.worker.ElaManager", FakeManager))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        mock_an.select_instance.assert_any_call(1)
        assert call(0) not in mock_an.select_instance.call_args_list


@pytest.mark.gui
@pytest.mark.parametrize("second_core_id", [0x4C41, 0x414D])
def test_ela_core_selector_selects_managed_instance(
    qtbot: Any, tmp_path: Path, second_core_id: int
) -> None:
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        mock_an = _enter_successful_connect_mocks(ex, gui_path)
        mock_an.instance = 0
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))

        class FakeManager:
            def __init__(self, _transport: object) -> None:
                pass

            def probe(self) -> dict[str, int]:
                return {
                    "version_major": 0,
                    "version_minor": 4,
                    "core_id": 0x434D,
                    "num_slots": 2,
                    "active": 0,
                    "window_stride": 0,
                    "capabilities": 3,
                }

            def slot_info(self, instance: int) -> dict[str, int]:
                return {
                    "instance": instance,
                    "core_id": second_core_id if instance == 1 else 0x4C41,
                    "capabilities": 1,
                }

        ex.enter_context(patch("fcapz.gui.worker.ElaManager", FakeManager))

        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None, timeout=5000)

        w._capture._ela_core.setCurrentIndex(1)

        mock_an.select_instance.assert_any_call(1)
        assert w._capture.selected_ela_instance() == 1


@pytest.mark.gui
def test_attach_is_refused_while_a_capture_runs(qtbot: Any, tmp_path: Path) -> None:
    """The capture worker holds the transport lock for its whole wait, and
    attach takes it on the Qt thread: attaching then would freeze the window
    (Stop included) until the capture ends."""
    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, gui_path)
        ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        info = ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.information"))
        axi_cls = ex.enter_context(patch("fcapz.gui.app_window.EjtagAxiController"))
        uart_cls = ex.enter_context(patch("fcapz.gui.app_window.EjtagUartController"))
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        discover = ex.enter_context(patch.object(w, "_discover_eio"))
        w._analyzer = MagicMock(name="analyzer")
        w._cap_thread = MagicMock(name="capture thread")
        try:
            w._on_eio_attach()
            w._on_axi_attach()
            w._on_uart_attach()
        finally:
            w._cap_thread = None
            w._analyzer = None
        assert info.call_count == 3
        discover.assert_not_called()
        axi_cls.return_value.attach.assert_not_called()
        uart_cls.return_value.attach.assert_not_called()


@pytest.mark.gui
def test_eio_poll_skips_a_tick_while_a_capture_holds_the_transport(qtbot: Any) -> None:
    """The capture worker holds the transport lock for its whole wait; a poll
    tick on the Qt thread must skip, not freeze the window or stop polling."""
    import threading

    from fcapz.gui.eio_panel import EioPanel

    panel = EioPanel()
    qtbot.addWidget(panel)
    transport = MagicMock(name="transport")
    lock = threading.RLock()
    transport.transaction_lock.return_value = lock
    eio = MagicMock(name="eio")
    panel._transport = transport
    panel._eio = eio
    panel._poll_enable.setChecked(True)
    panel._poll_timer.start()
    taken = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with lock:
            taken.set()
            release.wait(5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert taken.wait(5)
    try:
        with patch("fcapz.gui.eio_panel.QMessageBox.warning") as warning:
            panel._poll_tick()
    finally:
        release.set()
        holder.join(5)
    eio.read_inputs.assert_not_called()
    transport.select_chain.assert_not_called()
    warning.assert_not_called()
    assert panel._poll_timer.isActive()
    assert panel._poll_enable.isChecked()
    panel._poll_timer.stop()


@pytest.mark.gui
def test_capture_profiles_save_restore_delete(qtbot: Any, tmp_path: Path) -> None:
    from PySide6.QtWidgets import QMessageBox

    from fcapz.gui.settings import load_gui_settings

    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        ex.enter_context(
            patch("fcapz.gui.app_window.default_gui_config_path", return_value=gui_path),
        )
        ex.enter_context(
            patch("fcapz.gui.capture_panel.QInputDialog.getText", return_value=("fast", True)),
        )
        ex.enter_context(
            patch(
                "fcapz.gui.capture_panel.QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
        )
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        cap = w._capture
        cap.set_hw_probe_info({"sample_width": 8, "depth": 1024, "num_channels": 1})
        cap.apply_trigger_history_entry(
            {"pretrigger": 3, "posttrigger": 9, "trigger_mode": "edge_detect",
             "trigger_value": 5, "trigger_mask": 15, "trigger_holdoff": 7,
             "probes": "a:2:0"},
        )

        qtbot.mouseClick(_button_with_text(w, "Save…"), Qt.MouseButton.LeftButton)
        saved = load_gui_settings(gui_path).capture_profiles
        assert list(saved) == ["fast"]
        assert saved["fast"]["posttrigger"] == 9
        assert saved["fast"]["trigger_holdoff"] == 7
        assert saved["fast"]["probes"] == "a:2:0"
        assert cap.selected_capture_profile() == "fast"

        # Change the form, then pick the profile again: the form comes back.
        cap.apply_trigger_history_entry(
            {"pretrigger": 1, "posttrigger": 2, "trigger_holdoff": 0, "probes": ""},
        )
        cap.set_capture_profiles(load_gui_settings(gui_path).capture_profiles)
        combo = cap._cap_profile_pick
        combo.setCurrentIndex(combo.findData("fast"))
        cfg = cap.build_capture_config()
        assert (cfg.pretrigger, cfg.posttrigger, cfg.trigger_holdoff) == (3, 9, 7)
        assert cfg.trigger.mode == "edge_detect"
        assert [p.name for p in cfg.probes] == ["a"]

        qtbot.mouseClick(_button_with_text(w, "Delete"), Qt.MouseButton.LeftButton)
        assert load_gui_settings(gui_path).capture_profiles == {}
        assert cap.selected_capture_profile() is None


@pytest.mark.gui
def test_saving_over_a_profile_asks_first(qtbot: Any, tmp_path: Path) -> None:
    """Replace is asked against gui.toml as it is now: a profile this
    version cannot read, or one saved by the CLI since, is not lost unasked."""
    from PySide6.QtWidgets import QMessageBox

    gui_path = tmp_path / "gui.toml"
    with ExitStack() as ex:
        ex.enter_context(
            patch("fcapz.gui.app_window.default_gui_config_path", return_value=gui_path),
        )
        name = ex.enter_context(patch("fcapz.gui.capture_panel.QInputDialog.getText"))
        ask = ex.enter_context(
            patch(
                "fcapz.gui.app_window.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ),
        )
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        w._capture.set_hw_probe_info({"sample_width": 8, "depth": 1024, "num_channels": 1})
        gui_path.write_text(
            "[capture_profiles.newer]\nfuture_key = 1\n"
            "[capture_profiles.cli]\nposttrigger = 3\n",
            encoding="utf-8",
        )
        for taken in ("newer", "cli"):
            name.return_value = (taken, True)
            qtbot.mouseClick(_button_with_text(w, "Save…"), Qt.MouseButton.LeftButton)
        assert ask.call_count == 2
        assert "cannot read" in ask.call_args_list[0].args[2]
        text = gui_path.read_text(encoding="utf-8")
        assert "future_key" in text and "posttrigger = 3" in text

        ask.return_value = QMessageBox.StandardButton.Yes
        name.return_value = ("newer", True)
        qtbot.mouseClick(_button_with_text(w, "Save…"), Qt.MouseButton.LeftButton)
        assert "future_key" not in gui_path.read_text(encoding="utf-8")


@pytest.mark.gui
def test_disconnect_drops_the_last_cores_limits(qtbot: Any) -> None:
    w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
    qtbot.addWidget(w)
    cap = w._capture
    cap.set_hw_probe_info(
        {"sample_width": 8, "depth": 1024, "num_channels": 1, "num_segments": 4}
    )
    assert cap._post.maximum() == 255 and cap._channel.maximum() == 0
    for disconnect in (cap.clear_hw, lambda: cap.set_hw_probe_info(None)):
        cap.set_hw_probe_info(
            {"sample_width": 8, "depth": 1024, "num_channels": 1, "num_segments": 4}
        )
        disconnect()
        assert cap._post.maximum() == 1_000_000
        assert cap._pre.maximum() == 1_000_000
        assert cap._channel.maximum() == 15


@pytest.mark.gui
def test_capture_profiles_load_exactly_or_not_at_all(qtbot: Any) -> None:
    from fcapz.capture_profile import normalize_capture_profile

    with ExitStack() as ex:
        warn = ex.enter_context(patch("fcapz.gui.capture_panel.QMessageBox.warning"))
        ex.enter_context(
            patch("fcapz.gui.capture_panel.QInputDialog.getText",
                  return_value=("fast.json", True)),
        )
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        cap = w._capture
        cap.set_hw_probe_info(
            {"sample_width": 8, "depth": 1024, "num_channels": 1, "trig_stages": 2}
        )
        stage = {"cmp_a": 0, "value_a": 1, "mask_a": 255, "is_final": True}
        cap.set_capture_profiles({
            "slow": normalize_capture_profile({"decimation": 100_000}),
            "long": normalize_capture_profile(
                {"posttrigger": 5, "trigger_sequence": [stage, stage, stage]}
            ),
            "boot": normalize_capture_profile({"posttrigger": 5, "startup_arm": True}),
            "runs": normalize_capture_profile({"posttrigger": 5, "rle": True}),
            "uncounted": normalize_capture_profile(
                {"trigger_sequence": [dict(stage, count=0)]}
            ),
        })

        # The full 24-bit decimation fits.
        assert cap.apply_capture_profile("slow")
        assert cap.build_capture_config().decimation == 100_000

        # Three stages on a two-stage core: refused, form unchanged.
        assert not cap.apply_capture_profile("long")
        assert warn.call_count == 1
        assert cap.build_capture_config().posttrigger != 5

        # Settings the form cannot hold here: startup arm, and run-length
        # capture on a core without it.
        assert not cap.apply_capture_profile("boot")
        assert not cap.apply_capture_profile("runs")
        assert warn.call_count == 3
        assert cap.build_capture_config().posttrigger != 5

        # Picked from the list, a refused profile is not left selected.
        combo = cap._cap_profile_pick
        combo.setCurrentIndex(combo.findData("boot"))
        assert cap.selected_capture_profile() is None
        assert warn.call_count == 4

        # count 0 (no count check) is kept, not raised to 1.
        assert cap.apply_capture_profile("uncounted")
        assert cap.build_capture_config().sequence[0].count_target == 0

        # A name the CLI would read as a file is not saved.
        saves: list[str] = []
        cap.capture_profile_save_requested.connect(saves.append)
        qtbot.mouseClick(_button_with_text(w, "Save…"), Qt.MouseButton.LeftButton)
        assert saves == []
        assert warn.call_count == 5

        # A feature the core lacks: the form would hold a value it cannot use.
        cap.set_hw_probe_info(
            {"sample_width": 8, "depth": 1024, "num_channels": 1, "trig_stages": 2,
             "has_ext_trigger": False}
        )
        cap.set_capture_profiles(
            {"ext": normalize_capture_profile({"ext_trigger_mode": "or"})}
        )
        assert not cap.apply_capture_profile("ext")


@pytest.mark.gui
def test_settings_dialog_keeps_capture_profiles(qtbot: Any) -> None:
    from fcapz.capture_profile import normalize_capture_profile
    from fcapz.gui.settings_dialog import SettingsDialog

    prof = normalize_capture_profile({"posttrigger": 3})
    dlg = SettingsDialog(GuiSettings(capture_profiles={"p": prof}))
    qtbot.addWidget(dlg)
    assert dlg.merged_settings().capture_profiles == {"p": prof}


@pytest.mark.gui
def test_worker_results_while_closing_show_no_dialog(qtbot: Any, tmp_path: Path) -> None:
    """Results delivered during closeEvent must not block shutdown on a modal."""
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, tmp_path / "gui.toml")
        info = ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.information"))
        warn = ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.warning"))
        crit = ex.enter_context(patch("fcapz.gui.app_window.QMessageBox.critical"))
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        w._closing = True
        w._on_connect_worker_cancelled()
        w._on_connect_worker_failed("no cable")
        w._on_worker_failed("timeout")
        info.assert_not_called()
        warn.assert_not_called()
        crit.assert_not_called()
        w._closing = False
        w._on_connect_worker_cancelled()
        info.assert_called_once()


@pytest.mark.gui
def test_no_new_runs_once_closing(qtbot: Any, tmp_path: Path) -> None:
    """A click delivered by a close-time event pump must not start a thread."""
    with ExitStack() as ex:
        _enter_successful_connect_mocks(ex, tmp_path / "gui.toml")
        w = MainWindow(restore_saved_layout=False, persist_window_layout=False)
        qtbot.addWidget(w)
        qtbot.mouseClick(_button_with_text(w, "Connect"), Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: w._analyzer is not None and w._connect_run is None, timeout=5000)
        w._closing = True
        w._on_connect()
        w._on_capture_clicked()
        w._on_arm_clicked()
        assert w._connect_run is None and w._cap_run is None
