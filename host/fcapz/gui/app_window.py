# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import logging
import os
import re
import signal
import sys
import threading
import weakref
from pathlib import Path
from collections.abc import Mapping
from typing import Any

from PySide6.QtCore import (
    QByteArray,
    QCoreApplication,
    QElapsedTimer,
    QEvent,
    QMetaObject,
    QObject,
    QSettings,
    QSignalBlocker,
    QSize,
    QThread,
    QTimer,
    Qt,
    QUrl,
    Slot,
)
import shiboken6
from PySide6.QtGui import QAction, QDesktopServices, QFont, QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDockWidget,
    QInputDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QStyleFactory,
    QToolBar,
    QWidget,
)

from ..analyzer import CAPTURE_CORE_IDS, Analyzer, CaptureConfig, CaptureResult
from ..capture_profile import capture_profile_from_config, normalize_capture_profile
from ..eio import EIO_CORE_ID, EioController, default_eio_chains, discover_eio
from ..ejtagaxi import AXIError, EjtagAxiController
from ..ejtaguart import EjtagUartController
from .branding import GUI_DISPLAY_TITLE
from .axi_panel import AxiPanel
from .capture_panel import CapturePanel
from .connection_panel import ConnectionPanel
from .eio_panel import EioPanel
from .history_panel import HistoryPanel
from .hierarchy_panel import HierarchyPanel
from .log_panel import LogPanel
from .probe_panel import ProbePanel
from .reject_spin_combo_wheel import install_reject_spin_combo_wheel_filter
from .uart_panel import UartPanel
from .settings import (
    GuiSettings,
    append_trigger_history,
    default_gui_config_path,
    live_wave_dir,
    load_gui_settings,
    save_gui_settings,
    trigger_history_entry_from_config,
)
from .scroll_wrap import scroll_wrap
from .settings_dialog import SettingsDialog
from .toolbar_icons import main_toolbar_icon
from .viewer_registry import viewers_for_settings
from .worker import CaptureWorker, ConnectWorker

_log = logging.getLogger("fcapz.gui")

_GUI_ASSETS = Path(__file__).resolve().parent / "assets"
_LOGO_PATH = _GUI_ASSETS / "fcapz_logo.png"


def application_window_icon() -> QIcon | None:
    """Load packaged ``assets/fcapz_logo.png`` for window / taskbar branding.

    Windows shell (taskbar, Alt+Tab) is picky: a single PNG path often yields only the
    title-bar icon. Register multiple pixmap sizes and re-apply after the native HWND
    exists (see :meth:`MainWindow._apply_post_show_layout`).
    """
    if not _LOGO_PATH.is_file():
        return None
    pm0 = QPixmap(str(_LOGO_PATH))
    if pm0.isNull():
        return None
    icon = QIcon()
    for size in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        icon.addPixmap(
            pm0.scaled(
                size,
                size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
    return icon


def apply_application_window_icon(app: QGuiApplication) -> None:
    """Set default window icon (favicon-style) for all Qt top-level windows."""
    icon = application_window_icon()
    if icon is not None:
        app.setWindowIcon(icon)

# Preferred first-run size; clamped to the primary screen in _fit_initial_geometry().
_DEFAULT_WINDOW_SIZE = QSize(1280, 820)

# Explicit area: default addToolBar() placement can look empty on some Windows setups.
_TOP_TOOLBAR_AREA = Qt.ToolBarArea.TopToolBarArea

# Weak ref so SIGINT / Windows Ctrl+C can tear down external viewers before quitting.
_main_window_ref: weakref.ref[MainWindow] | None = None

# Worker runs still going when the window let go of them (a stop or close
# that timed out).  Destroying a running QThread aborts the process, so they
# are held here and released on the GUI thread once their thread has exited.
# run_app() joins any left at exit.
_parked_runs: list[_WorkerRun] = []


def _thread_exited(thread: QThread, wait_ms: int = 0) -> bool:
    """True once *thread* has exited (or never started).

    ``isRunning()`` is already False while the thread is still finishing
    (emitting ``finished`` and running its deferred deletes); only ``wait()``
    reports that it has exited.
    """
    return bool(thread.wait(wait_ms))


class _WorkerRun(QObject):
    """One worker thread's link back to the window, living on the GUI thread.

    The worker's and the thread's signals reach the window only through this
    object, as queued calls.  When the window lets go of a run (a stop or
    close that timed out), ``active`` is cleared and calls still queued for
    it are dropped: a disconnect does not remove calls Qt has already posted,
    and ``sender()`` is None once the worker is deleted, so neither can tell
    an old run from the current one.  ``finished`` of the thread always gets
    through, so the run can be released.
    """

    def __init__(
        self,
        window: QObject,
        thread: QThread,
        worker: QObject,
        handlers: Mapping[str, str],
        on_thread_finished: str,
    ) -> None:
        super().__init__(window)  # owned by the window, deleted with deleteLater
        self._window = weakref.ref(window)
        self.thread: QThread | None = thread
        self.worker: QObject | None = worker
        self.active = True
        self._handlers = dict(handlers)
        self._on_thread_finished_name = on_thread_finished
        for signal_name in handlers:
            getattr(worker, signal_name).connect(getattr(self, "_relay_" + signal_name))
            # quit() from the worker's own thread, so a parked run stops
            # without the GUI event loop.
            if signal_name != "progress":
                getattr(worker, signal_name).connect(
                    thread.quit, Qt.ConnectionType.DirectConnection
                )
        thread.finished.connect(self._relay_thread_finished)

    def _relay(self, signal_name: str, args: tuple[Any, ...]) -> None:
        window = self._window()
        if self.active and window is not None:
            getattr(window, self._handlers[signal_name])(*args)

    def _relay_finished(self, *args: Any) -> None:
        self._relay("finished", args)

    def _relay_failed(self, *args: Any) -> None:
        self._relay("failed", args)

    def _relay_cancelled(self, *args: Any) -> None:
        self._relay("cancelled", args)

    def _relay_progress(self, *args: Any) -> None:
        self._relay("progress", args)

    def _relay_thread_finished(self) -> None:
        window = self._window()
        if window is not None:
            getattr(window, self._on_thread_finished_name)(self)
        else:
            _release_run(self)

    def start(self) -> bool:
        """Start the thread; False if Qt could not (it emits no ``finished``).

        The worker is deleted on its own thread when that thread stops:
        ``finished`` is emitted from the stopping thread, which then runs the
        deferred deletes posted to it.  Some Qt versions mark a thread that
        failed to start as finished, so a direct ``started`` flag tells a
        fast run from one that never started.
        """
        assert self.thread is not None and self.worker is not None
        started = threading.Event()
        self.thread.started.connect(started.set, Qt.ConnectionType.DirectConnection)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.start()
        return self.thread.isRunning() or started.is_set()

    def detach(self) -> None:
        """Drop the thread and worker (the thread has exited) and delete self."""
        self.active = False
        thread, self.thread = self.thread, None
        self.worker = None  # already deleted on its own thread
        if thread is not None and shiboken6.isValid(thread):
            thread.deleteLater()
        if shiboken6.isValid(self):
            self.deleteLater()


def _release_run(run: _WorkerRun, wait_ms: int = 2000) -> None:
    """Release *run* once its thread has exited, else park it."""
    run.active = False
    thread = run.thread
    if thread is None:
        return
    if _thread_exited(thread, wait_ms):
        if run in _parked_runs:
            _parked_runs.remove(run)
        run.detach()
    elif run not in _parked_runs:
        _log.warning("Worker thread still running; keeping it until it stops")
        _parked_runs.append(run)
    if _parked_runs:
        _schedule_parked_retry()


_parked_retry_pending = False


def _schedule_parked_retry() -> None:
    """Poll parked runs from the GUI loop.

    A run's thread can exit after the one ``finished`` call that would have
    released it (its deferred deletes outlast the wait), so retry here.
    """
    global _parked_retry_pending
    if _parked_retry_pending or QApplication.instance() is None:
        return
    _parked_retry_pending = True
    QTimer.singleShot(500, _retry_parked_runs)


def _retry_parked_runs() -> None:
    global _parked_retry_pending
    _parked_retry_pending = False
    for run in list(_parked_runs):
        _release_run(run, 0)


def _join_parked_runs(timeout_ms: int) -> None:
    timer = QElapsedTimer()
    timer.start()
    while True:
        for run in list(_parked_runs):
            _release_run(run, 0)
        if not _parked_runs or timer.elapsed() >= timeout_ms:
            break
        thread = _parked_runs[0].thread
        if thread is not None:
            thread.wait(50)
    if _parked_runs:
        _log.warning("%d worker thread(s) still running at exit", len(_parked_runs))


_DOCK_FEATURES = (
    QDockWidget.DockWidgetFeature.DockWidgetClosable
    | QDockWidget.DockWidgetFeature.DockWidgetMovable
    | QDockWidget.DockWidgetFeature.DockWidgetFloatable
)

# Bump when dock object names / layout schema change so old blobs are not restored.
_WINDOW_STATE_VERSION = 7

# Shipped ``saveState(_WINDOW_STATE_VERSION)`` blob (docks + main toolbar). Regenerate when
# the schema bumps or the preferred first-run layout changes (filename must match version).
_DEFAULT_LAYOUT_STATE_PATH = _GUI_ASSETS / f"default_window_state_v{_WINDOW_STATE_VERSION}.bin"


def _builtin_default_window_state() -> QByteArray | None:
    """Packaged Qt main-window state (docks/toolbar), or ``None`` if missing."""
    if not _DEFAULT_LAYOUT_STATE_PATH.is_file():
        return None
    data = _DEFAULT_LAYOUT_STATE_PATH.read_bytes()
    if not data:
        return None
    return QByteArray(data)


# Continuous capture: max rate for history / preview / viewer refresh (coalesces bursts).
_CONTINUOUS_UI_REFRESH_MS = 333


def _settings_bool(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (bytes, bytearray)):
        val = val.decode("ascii", errors="ignore")
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _sanitize_user_layout_key(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_")[:48]
    return s or "layout"


def _qsettings_to_qbytearray(val: object) -> QByteArray | None:
    if isinstance(val, QByteArray):
        return None if val.isEmpty() else val
    if isinstance(val, (bytes, bytearray)) and len(val) > 0:
        return QByteArray(bytes(val))
    return None


class MainWindow(QMainWindow):
    def __init__(
        self,
        *,
        restore_saved_layout: bool = True,
        persist_window_layout: bool = True,
        demo_continuous_cycle_delay_s: float = 0.0,
    ) -> None:
        super().__init__()
        _ico = application_window_icon()
        if _ico is not None:
            self.setWindowIcon(_ico)
        self.setWindowTitle(GUI_DISPLAY_TITLE)
        # Narrow laptops: docks use scroll areas; toolbar may use » overflow below ~900px.
        self.setMinimumSize(720, 480)
        self._fit_initial_geometry()
        self._demo_continuous_cycle_delay_s = max(0.0, float(demo_continuous_cycle_delay_s))
        self._gui_log_handler: logging.Handler | None = None
        self._persist_window_layout = persist_window_layout
        self._initial_post_show_layout = False
        self._m_user_load: QMenu | None = None
        self._m_user_delete: QMenu | None = None

        self._reflow_timer = QTimer(self)
        self._reflow_timer.setSingleShot(True)
        self._reflow_timer.setInterval(50)
        self._reflow_timer.timeout.connect(self._reflow_dock_areas)

        self._persist_layout_timer = QTimer(self)
        self._persist_layout_timer.setSingleShot(True)
        self._persist_layout_timer.setInterval(400)
        self._persist_layout_timer.timeout.connect(self._save_window_layout_to_settings)

        self._ui_prefs_timer = QTimer(self)
        self._ui_prefs_timer.setSingleShot(True)
        self._ui_prefs_timer.setInterval(300)
        self._ui_prefs_timer.timeout.connect(self._save_collapsible_ui_prefs)

        self._cont_ui_timer = QTimer(self)
        self._cont_ui_timer.setSingleShot(True)
        self._cont_ui_timer.setInterval(_CONTINUOUS_UI_REFRESH_MS)
        self._cont_ui_timer.timeout.connect(self._flush_continuous_progress_ui)
        self._cont_pending_result: CaptureResult | None = None

        self._config_path = default_gui_config_path()
        self._analyzer: Analyzer | None = None
        self._ela_present: bool = False
        self._cap_thread: QThread | None = None
        self._cap_worker: CaptureWorker | None = None
        self._connect_thread: QThread | None = None
        self._connect_worker: ConnectWorker | None = None
        self._cap_run: _WorkerRun | None = None
        self._closing = False  # no modal dialogs once closeEvent has begun
        self._connect_run: _WorkerRun | None = None
        self._continuous_mode = False
        self._console_interrupt_shutdown = False
        self._viewer_minimized_with_main = False
        self._main_toolbar: QToolBar | None = None
        self._tb_act_connect: QAction | None = None
        self._tb_act_disconnect: QAction | None = None
        self._tb_act_configure: QAction | None = None
        self._tb_act_arm: QAction | None = None
        self._tb_act_capture: QAction | None = None
        self._tb_act_stop: QAction | None = None
        self._tb_chk_auto_rearm: QCheckBox | None = None
        self._eio: EioController | None = None
        self._axi: EjtagAxiController | None = None
        self._uart: EjtagUartController | None = None
        self._jtag_topology: Mapping[str, Any] | None = None

        self._conn = ConnectionPanel()
        self._conn.connect_requested.connect(self._on_connect)
        self._conn.disconnect_requested.connect(self._on_disconnect)
        self._conn.connect_cancel_requested.connect(self._on_cancel_connect_requested)

        self._probe = ProbePanel()
        self._capture = CapturePanel()
        self._capture.ela_core_changed.connect(self._on_ela_core_changed)
        self._capture.capture_profile_save_requested.connect(self._on_capture_profile_save)
        self._capture.capture_profile_delete_requested.connect(
            self._on_capture_profile_delete
        )
        self._capture.wire_handlers(
            on_configure=self._on_configure,
            on_arm=self._on_arm_clicked,
            on_capture=self._on_capture_clicked,
            on_stop=self._on_stop_continuous,
        )

        self._history = HistoryPanel()
        self._history.set_live_wave_root(live_wave_dir(self._config_path))
        self._history.status_message.connect(self.statusBar().showMessage)
        self._history.open_after_capture_changed.connect(
            self._on_open_viewer_after_capture_changed,
        )
        self._history.reuse_external_viewer_changed.connect(
            self._on_reuse_external_viewer_changed,
        )

        self._eio_panel = EioPanel()
        self._eio_panel.attach_requested.connect(self._on_eio_attach)
        self._eio_panel.detach_requested.connect(self._on_eio_detach)
        self._axi_panel = AxiPanel()
        self._axi_panel.attach_requested.connect(self._on_axi_attach)
        self._uart_panel = UartPanel()
        self._uart_panel.attach_requested.connect(self._on_uart_attach)

        self._log_panel = LogPanel()
        self._gui_log_handler = self._log_panel.make_handler()
        self._gui_log_handler.setLevel(logging.INFO)
        _fcapz_log = logging.getLogger("fcapz")
        _fcapz_log.addHandler(self._gui_log_handler)
        if _fcapz_log.level == logging.NOTSET:
            _fcapz_log.setLevel(logging.INFO)
        self._log_panel.set_qt_handler(self._gui_log_handler)
        _log.info("fcapz-gui started")

        _ui_st = self._window_qsettings()
        self._capture.load_collapsible_ui_prefs(_ui_st)
        self._probe.load_collapsible_ui_prefs(_ui_st)

        self.setDockOptions(
            QMainWindow.DockOption.AnimatedDocks
            | QMainWindow.DockOption.AllowTabbedDocks
            | QMainWindow.DockOption.AllowNestedDocks
        )

        # QMainWindow requires a central widget; keep this hidden so dock areas share the
        # space (no empty “gutter” between left probe and right capture history).
        self._central_placeholder = QWidget()
        self._central_placeholder.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Ignored,
        )
        self._central_placeholder.setMinimumSize(0, 0)
        self.setCentralWidget(self._central_placeholder)

        self._dock_capture = QDockWidget("ELA capture", self)
        self._dock_capture.setObjectName("dock_elacapture")
        self._dock_capture.setWidget(
            scroll_wrap(self._capture, min_width=260, min_height=220),
        )
        self._dock_capture.setFeatures(_DOCK_FEATURES)

        self._dock_eio = QDockWidget("EIO", self)
        self._dock_eio.setObjectName("dock_eio")
        self._dock_eio.setWidget(scroll_wrap(self._eio_panel, min_width=240, min_height=200))
        self._dock_eio.setFeatures(_DOCK_FEATURES)

        self._dock_axi = QDockWidget("AXI", self)
        self._dock_axi.setObjectName("dock_axi")
        self._dock_axi.setWidget(scroll_wrap(self._axi_panel, min_width=240, min_height=220))
        self._dock_axi.setFeatures(_DOCK_FEATURES)

        self._dock_uart = QDockWidget("UART", self)
        self._dock_uart.setObjectName("dock_uart")
        self._dock_uart.setWidget(scroll_wrap(self._uart_panel, min_width=240, min_height=180))
        self._dock_uart.setFeatures(_DOCK_FEATURES)

        self._workbench_docks: list[QDockWidget] = [
            self._dock_capture,
            self._dock_eio,
            self._dock_axi,
            self._dock_uart,
        ]

        self._dock_conn = QDockWidget("Connection", self)
        self._dock_conn.setObjectName("dock_connection")
        self._dock_conn.setWidget(
            scroll_wrap(self._conn, min_width=200, min_height=160),
        )
        self._dock_conn.setFeatures(_DOCK_FEATURES)

        self._dock_probe = QDockWidget("ELA identity", self)
        self._dock_probe.setObjectName("dock_identity")
        self._dock_probe.setWidget(
            scroll_wrap(self._probe, min_width=200, min_height=100),
        )
        self._dock_probe.setFeatures(_DOCK_FEATURES)

        self._hierarchy = HierarchyPanel()
        self._dock_hierarchy = QDockWidget("JTAG hierarchy", self)
        self._dock_hierarchy.setObjectName("dock_jtag_hierarchy")
        self._dock_hierarchy.setWidget(
            scroll_wrap(self._hierarchy, min_width=240, min_height=160),
        )
        self._dock_hierarchy.setFeatures(_DOCK_FEATURES)

        self._dock_log = QDockWidget("Log", self)
        self._dock_log.setObjectName("dock_log")
        self._dock_log.setWidget(
            scroll_wrap(self._log_panel, min_width=200, min_height=96),
        )
        self._dock_log.setFeatures(_DOCK_FEATURES)
        # Keep a visible log strip; reflow used to squeeze this to a few pixels.
        self._dock_log.setMinimumHeight(112)

        self._dock_history = QDockWidget("Capture history", self)
        self._dock_history.setObjectName("dock_history")
        self._dock_history.setWidget(self._history)
        self._dock_history.setFeatures(_DOCK_FEATURES)
        self._dock_history.setMinimumWidth(320)

        self._tool_docks: list[QDockWidget] = [
            *self._workbench_docks,
            self._dock_conn,
            self._dock_probe,
            self._dock_hierarchy,
            self._dock_history,
            self._dock_log,
        ]

        # Top band: Connection | ELA capture (+ EIO / AXI / UART tabs) above probe + history dock.
        self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, self._dock_conn)
        self.splitDockWidget(
            self._dock_conn,
            self._dock_capture,
            Qt.Orientation.Horizontal,
        )
        # Default workbench tabs (one tile east of Connection): ELA capture, EIO, AXI, UART.
        self.tabifyDockWidget(self._dock_capture, self._dock_eio)
        self.tabifyDockWidget(self._dock_capture, self._dock_axi)
        self.tabifyDockWidget(self._dock_capture, self._dock_uart)
        self._dock_capture.raise_()

        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._dock_probe)
        self.splitDockWidget(
            self._dock_probe,
            self._dock_hierarchy,
            Qt.Orientation.Vertical,
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self._dock_history)

        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self._dock_log)

        for _dock in self._tool_docks:
            _dock.visibilityChanged.connect(self._on_tool_dock_geometry_changed)
            _dock.topLevelChanged.connect(self._on_tool_dock_geometry_changed)
            _dock.dockLocationChanged.connect(self._on_tool_dock_geometry_changed)

        # Toolbar must exist before saveState/restoreState so Qt never applies a layout that
        # omits or hides it (otherwise the bar can look empty after restore).
        self._build_toolbar()
        self._ensure_no_central_gutter()
        builtin_default = _builtin_default_window_state()
        self._layout_default_state = (
            QByteArray(builtin_default)
            if builtin_default is not None
            else self.saveState(_WINDOW_STATE_VERSION)
        )
        if restore_saved_layout:
            self._restore_window_layout_from_settings()
        elif builtin_default is not None:
            if not self._restore_window_state_blob(builtin_default):
                _log.warning("Could not restore packaged default window layout.")
        # Restored or packaged layout can leave another workbench tab on top; match first-run UX.
        self._dock_capture.raise_()
        # restoreState() resets toolbar widgets; re-apply prefs saved in the INI.
        self._apply_auto_rearm_pref_from_settings()
        self._ensure_no_central_gutter()
        self._ensure_main_toolbar_visible()

        self.statusBar().showMessage("Ready")

        self._build_menus()
        self._sync_toolbar_actions()

        self._capture.wire_collapsible_persistence(self._schedule_ui_prefs_save)
        self._probe.wire_collapsible_persistence(self._schedule_ui_prefs_save)

        settings = load_gui_settings(self._config_path)
        self._conn.load_from_settings(settings.connection)
        self._capture.set_probe_profiles(settings.probe_profiles)
        self._capture.set_trigger_history(settings.trigger_history)
        self._capture.set_capture_profiles(settings.capture_profiles)
        self._apply_viewer_choices(settings)
        self._history.set_open_viewer_after_capture(
            settings.viewers.open_viewer_after_capture,
        )
        self._history.set_reuse_external_viewer(settings.viewers.reuse_external_viewer)
        self._log_panel.set_log_font_point_size(settings.ui.log_font_size_pt)

    def _apply_viewer_choices(self, gui_settings: GuiSettings) -> None:
        choices = viewers_for_settings(gui_settings)
        self._history.set_viewer_choices(choices)
        default = gui_settings.viewers.default_viewer.strip().lower()
        for i, (label, _) in enumerate(choices):
            if label.lower() == default or default in label.lower():
                self._history.select_viewer_index(i)
                break

    def _on_open_viewer_after_capture_changed(self, checked: bool) -> None:
        gui = load_gui_settings(self._config_path)
        gui.viewers.open_viewer_after_capture = checked
        save_gui_settings(gui, self._config_path)

    def _on_reuse_external_viewer_changed(self, checked: bool) -> None:
        gui = load_gui_settings(self._config_path)
        gui.viewers.reuse_external_viewer = checked
        save_gui_settings(gui, self._config_path)

    def _capture_running(self) -> bool:
        # True for the whole capture lifecycle, including after QThread creation but
        # before start() returns (toolbar used to sync before start and saw isRunning()=False).
        return self._cap_thread is not None

    def _on_connect(self) -> None:
        # Also wait for the previous run's finished handler to clear it.  No
        # new run once closing: close-time event pumps can deliver a click
        # after the joins, and a QThread still running at exit aborts.
        if self._connect_run is not None or self._closing:
            return
        conn = self._conn.connection_settings()
        self.statusBar().showMessage("Connecting…")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self._conn.set_connect_in_progress(True)
        _log.info("Connecting (backend=%s host=%s port=%s)", conn.backend, conn.host, conn.port)

        thread = QThread()
        worker = ConnectWorker(conn)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        run = _WorkerRun(
            self,
            thread,
            worker,
            {
                "finished": "_on_connect_worker_finished",
                "failed": "_on_connect_worker_failed",
                "cancelled": "_on_connect_worker_cancelled",
            },
            "_on_connect_run_finished",
        )

        self._connect_run = run
        self._connect_thread = thread
        self._connect_worker = worker
        self._sync_toolbar_actions()
        if not run.start():
            self._connect_run = None
            self._connect_thread = None
            self._connect_worker = None
            run.detach()
            QApplication.restoreOverrideCursor()
            self._conn.set_connect_in_progress(False)
            self.statusBar().showMessage("Could not start the connect thread")
            _log.error("Could not start the connect thread")
            self._sync_toolbar_actions()

    def _on_connect_worker_finished(
        self,
        analyzer: Analyzer,
        info: Mapping[str, Any] | None,
        topology: Mapping[str, Any] | None,
    ) -> None:
        QApplication.restoreOverrideCursor()
        conn = self._conn.connection_settings()
        hw_attach_only = (
            conn.backend == "hw_server"
            and (not bool(conn.program_on_connect) or not bool(conn.program))
        )
        self._ela_present = info is not None
        if info is not None:
            _log.info(
                "Connected: %d-bit samples depth=%d trig_stages=%d",
                int(info.get("sample_width", 0)),
                int(info.get("depth", 0)),
                int(info.get("trig_stages", 0)),
            )
        else:
            _log.info(
                "Connected: JTAG up, no ELA on USER1 — use EIO / EJTAG-AXI / UART "
                "docks on their BSCAN chains if present.",
            )
        self._analyzer = analyzer
        self._jtag_topology = topology
        if info is not None:
            self._probe.set_probe_info(info)
            self._capture.set_hw_probe_info(info)
        else:
            self._probe.set_probe_info(None)
            self._capture.set_hw_probe_info(None)
        self._hierarchy.set_topology(topology, info)
        self._history.set_analyzer_ref(analyzer)
        self._eio_panel.set_transport(analyzer.transport)
        ela_slots = []
        eio_slots = []
        if topology is not None:
            ela_slots = [
                int(s.get("instance", 0))
                for s in topology.get("slots", [])
                if isinstance(s, Mapping)
                and (int(s.get("core_id", 0)) & 0xFFFF) in CAPTURE_CORE_IDS
            ]
            eio_slots = [
                int(s.get("instance", 0))
                for s in topology.get("slots", [])
                if isinstance(s, Mapping) and (int(s.get("core_id", 0)) & 0xFFFF) == EIO_CORE_ID
            ]
        self._capture.set_managed_ela_slots(ela_slots, current=analyzer.instance or 0)
        self._eio_panel.set_managed_eio_slots(eio_slots)
        self._dock_capture.setWindowTitle("ELA")
        self._dock_eio.setWindowTitle("EIO")
        # The EJTAG bridges need raw DR scans, which an SWD port has not.
        swd = conn.backend == "openocd_swd"
        self._axi_panel.set_transport_available(not swd)
        self._uart_panel.set_transport_available(not swd)
        if info is not None and hw_attach_only:
            msg = (
                "Connected — JTAG only; FPGA was not programmed on connect, so ELA captures "
                "reflect the image already loaded on the board."
            )
        elif info is not None:
            msg = "Connected — ELA identity OK."
        elif hw_attach_only:
            msg = (
                "Connected — JTAG only; FPGA was not programmed on connect, and no ELA was "
                "found on USER1 in the currently loaded image."
            )
        elif swd:
            msg = "Connected — SWD OK; no ELA found (EIO still available)."
        else:
            msg = "Connected — JTAG OK; no ELA on USER1 (EIO/AXI/UART still available)."
        self._conn.set_connected(True, msg)
        self.statusBar().showMessage(msg)
        self._auto_attach_eio(analyzer.transport, eio_slots)

        gui = load_gui_settings(self._config_path)
        gui.connection = conn
        save_gui_settings(gui, self._config_path)
        self._apply_viewer_choices(gui)
        self._history.set_open_viewer_after_capture(gui.viewers.open_viewer_after_capture)
        self._history.set_reuse_external_viewer(gui.viewers.reuse_external_viewer)
        self._capture.set_probe_profiles(gui.probe_profiles)
        self._capture.set_trigger_history(gui.trigger_history)
        self._capture.set_capture_profiles(gui.capture_profiles)
        self._sync_toolbar_actions()

    def _on_connect_worker_failed(self, message: str) -> None:
        QApplication.restoreOverrideCursor()
        self.statusBar().showMessage("Connect failed")
        _log.error("Connection failed: %s", message)
        if not self._closing:  # a modal would block shutdown
            QMessageBox.critical(self, "Connection failed", message)
        self._sync_toolbar_actions()

    def _on_cancel_connect_requested(self) -> None:
        if self._connect_worker is not None:
            self._connect_worker.request_cancel()

    def _on_connect_worker_cancelled(self) -> None:
        QApplication.restoreOverrideCursor()
        self.statusBar().showMessage("Connect cancelled")
        _log.info("Connect cancelled")
        if self._closing:
            self._sync_toolbar_actions()
            return
        QMessageBox.information(
            self,
            "Connect cancelled",
            "The connect attempt was stopped.\n\n"
            "If hw_server or OpenOCD was hung, TCP/JTAG can take a few seconds to release "
            "before you connect again.",
        )
        self._sync_toolbar_actions()

    def _on_connect_run_finished(self, run: _WorkerRun, wait_ms: int = 2000) -> None:
        if run is self._connect_run:
            self._connect_run = None
            self._connect_thread = None
            self._connect_worker = None
            self._conn.set_connect_in_progress(False)
            _release_run(run, wait_ms)
            self._sync_toolbar_actions()
        else:
            _release_run(run)  # a parked run

    def _join_connect_thread(self) -> None:
        """Wait for an in-flight connect without deadlocking the GUI thread."""
        run = self._connect_run
        if run is None or run.thread is None:
            return
        t = run.thread
        timer = QElapsedTimer()
        timer.start()
        limit_ms = 400 if self._console_interrupt_shutdown else 15_000
        # processEvents() can run the finished handler, which clears
        # _connect_run and releases t; check ownership before touching t.
        while self._connect_run is run and not t.wait(50) and timer.elapsed() < limit_ms:
            QApplication.processEvents()
        if self._connect_run is not run:
            return  # released, and t possibly deleted, by a nested loop
        exited = _thread_exited(t)
        if exited:
            QApplication.processEvents()  # deliver its queued result first
            if self._connect_run is not run:
                return
        else:
            _log.warning("Connect thread did not finish before window close")
            QApplication.restoreOverrideCursor()  # its result will not arrive
        self._on_connect_run_finished(run, 0)

    def _window_settings_path(self) -> Path:
        d = self._config_path.parent
        d.mkdir(parents=True, exist_ok=True)
        return d / "fcapz-gui-window.ini"

    def _fit_initial_geometry(self) -> None:
        """Size the window to the primary screen; keep usable on small laptops."""
        screen = QGuiApplication.primaryScreen()
        margin = 24
        tw, th = _DEFAULT_WINDOW_SIZE.width(), _DEFAULT_WINDOW_SIZE.height()
        if screen is None:
            self.resize(tw, th)
            return
        ag = screen.availableGeometry()
        min_w = max(1, self.minimumWidth())
        min_h = max(1, self.minimumHeight())
        max_w = max(min_w, ag.width() - 2 * margin)
        max_h = max(min_h, ag.height() - 2 * margin)
        self.resize(min(tw, max_w), min(th, max_h))
        fr = self.frameGeometry()
        fr.moveCenter(ag.center())
        self.move(fr.topLeft())

    def _window_qsettings(self) -> QSettings:
        """INI next to ``gui.toml`` so layout survives restarts reliably (incl. QByteArray)."""
        return QSettings(str(self._window_settings_path()), QSettings.Format.IniFormat)

    def _on_tool_dock_geometry_changed(self, *_args: object) -> None:
        self._schedule_dock_reflow()
        self._schedule_persist_layout()

    def _ensure_no_central_gutter(self) -> None:
        """Keep the central stub hidden so docks absorb the main area (Qt expands side docks)."""
        self._central_placeholder.hide()

    def _schedule_dock_reflow(self) -> None:
        self._reflow_timer.start()

    def _schedule_persist_layout(self) -> None:
        if not self._persist_window_layout:
            return
        self._persist_layout_timer.start()

    def _reflow_dock_areas(self) -> None:
        """After docks show/hide, nudge Qt sizes only when a strip is unrealistically small.

        Avoid forcing heights on every reflow: that capped the top workbench dock at 480px
        and overwrote splitter drags. We only resize when the current dock is clearly
        squashed so the capture history dock can stay usable without fighting the user.
        """
        h = max(1, self.height())
        left = [
            d
            for d in (self._dock_probe,)
            if d.isVisible() and not d.isFloating()
        ]
        if len(left) == 1 and left[0].height() < 140:
            self.resizeDocks(
                left,
                [max(180, min(440, (h - 120) * 2 // 5))],
                Qt.Orientation.Vertical,
            )

        top_rep = next(
            (
                d
                for d in self._workbench_docks
                if d.isVisible() and not d.isFloating()
            ),
            None,
        )
        if top_rep is not None:
            if (
                self._dock_conn.isVisible()
                and not self._dock_conn.isFloating()
                and self._dock_conn.width() < 200
            ):
                w_win = max(1, self.width())
                w_conn = max(260, min(380, w_win // 3))
                w_bench = max(320, w_win - w_conn - 80)
                self.resizeDocks(
                    [self._dock_conn, top_rep],
                    [w_conn, w_bench],
                    Qt.Orientation.Horizontal,
                )
            if top_rep.height() < 180:
                h_top = max(220, min(max(280, h - 320), (h * 2) // 5))
                self.resizeDocks([top_rep], [h_top], Qt.Orientation.Vertical)

        if self._dock_log.isVisible() and not self._dock_log.isFloating():
            if self._dock_log.height() < 96:
                h_bottom = max(120, min(340, h // 4))
                self.resizeDocks([self._dock_log], [h_bottom], Qt.Orientation.Vertical)

    def _apply_post_show_layout(self) -> None:
        if sys.platform == "win32":
            self._reapply_window_icon_for_windows_shell()
        self._ensure_no_central_gutter()
        self._reflow_dock_areas()

    def _reapply_window_icon_for_windows_shell(self) -> None:
        """Taskbar / switcher often need the icon set again once ``windowHandle()`` exists."""
        icon = application_window_icon()
        if icon is None or icon.isNull():
            return
        self.setWindowIcon(icon)
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.setWindowIcon(icon)
        wh = self.windowHandle()
        if wh is not None:
            wh.setIcon(icon)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        if not self._initial_post_show_layout:
            self._initial_post_show_layout = True
            QTimer.singleShot(0, self._apply_post_show_layout)

    def _restore_window_state_blob(self, blob: QByteArray) -> bool:
        ok = self.restoreState(blob, _WINDOW_STATE_VERSION)
        for legacy_ver in (5, 4, 3, 2, 1, 0):
            if ok:
                break
            ok = self.restoreState(blob, legacy_ver)
        return ok

    def _apply_builtin_default_window_state_if_any(self) -> None:
        b = _builtin_default_window_state()
        if b is None:
            return
        if not self._restore_window_state_blob(b):
            _log.warning("Built-in default dock layout could not be restored.")

    def _restore_window_layout_from_settings(self) -> None:
        st = self._window_qsettings()
        geom = st.value("mainWindow/geometry")
        if isinstance(geom, QByteArray) and not geom.isEmpty():
            self.restoreGeometry(geom)
        elif isinstance(geom, bytes) and len(geom) > 0:
            self.restoreGeometry(QByteArray(geom))

        ws = st.value("mainWindow/windowState")
        blob: QByteArray | None = None
        if isinstance(ws, QByteArray) and not ws.isEmpty():
            blob = ws
        elif isinstance(ws, bytes) and len(ws) > 0:
            blob = QByteArray(ws)
        if blob is not None:
            ok = self._restore_window_state_blob(blob)
            if not ok:
                _log.warning("Saved dock layout was rejected; using built-in default.")
                self._apply_builtin_default_window_state_if_any()
        else:
            self._apply_builtin_default_window_state_if_any()

        if _settings_bool(st.value("mainWindow/maximized")):
            self.showMaximized()

    def _save_window_layout_to_settings(self) -> None:
        if not self._persist_window_layout:
            return
        st = self._window_qsettings()
        st.setValue("mainWindow/geometry", self.saveGeometry())
        st.setValue("mainWindow/maximized", self.isMaximized())
        st.setValue("mainWindow/windowState", self.saveState(_WINDOW_STATE_VERSION))
        st.setValue("mainWindow/stateSchema", _WINDOW_STATE_VERSION)
        st.sync()

    def _build_toolbar(self) -> None:
        tb = QToolBar("Main actions", self)
        tb.setObjectName("mainToolbar")
        tb.setMovable(True)
        # Do not set a stylesheet on QToolButton: Qt often stops painting icons/text for them.
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        tb.setIconSize(QSize(24, 24))
        lay = tb.layout()
        if lay is not None:
            lay.setSpacing(4)
            lay.setContentsMargins(4, 2, 6, 2)

        def _tb_spacer(px: int = 8) -> QWidget:
            w = QWidget()
            w.setFixedWidth(px)
            w.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.MinimumExpanding)
            return w

        pal = tb.palette()

        def _add(which: str, text: str, slot: object) -> QAction:
            act = QAction(main_toolbar_icon(which, toolbar_palette=pal), text, self)
            act.setToolTip(text)
            act.setStatusTip(text)
            act.triggered.connect(slot)
            tb.addAction(act)
            return act

        tb.addWidget(_tb_spacer(8))
        self._tb_act_connect = _add("connect", "Connect", self._conn.request_connect)
        self._tb_act_disconnect = _add("disconnect", "Disconnect", self._on_disconnect)
        tb.addWidget(_tb_spacer(10))
        tb.addSeparator()
        self._tb_act_configure = _add("configure", "Configure", self._on_configure)
        self._tb_act_arm = _add("arm", "Arm", self._on_arm_clicked)
        self._tb_act_arm.setToolTip(
            "Normal capture: selected trigger, arm, wait until it fires, read back. "
            "Enable Auto re-arm on the toolbar (beside Stop) to repeat.",
        )
        self._tb_act_arm.setStatusTip(self._tb_act_arm.toolTip())
        tb.addWidget(_tb_spacer())
        tb.addSeparator()
        self._tb_act_capture = _add("capture", "Trigger Immediate", self._on_capture_clicked)
        self._tb_act_capture.setToolTip(
            "Force trigger when pre-trigger is ready (always-true compare). "
            "Enable Auto re-arm on the toolbar (beside Stop) to repeat.",
        )
        self._tb_act_capture.setStatusTip(self._tb_act_capture.toolTip())
        self._tb_act_stop = _add("stop", "Stop", self._on_stop_continuous)
        tb.addWidget(_tb_spacer(6))
        self._tb_chk_auto_rearm = QCheckBox("Auto re-arm")
        self._tb_chk_auto_rearm.setObjectName("fcapz_capture_auto_rearm")
        self._tb_chk_auto_rearm.setToolTip(
            "After each finished capture, arm again for another. Applies to Arm "
            "(normal trigger) and Trigger Immediate. Use Stop to end the loop.",
        )
        self._tb_chk_auto_rearm.toggled.connect(lambda _on: self._schedule_ui_prefs_save())
        self._apply_auto_rearm_pref_from_settings()
        tb.addWidget(self._tb_chk_auto_rearm)
        self.addToolBar(_TOP_TOOLBAR_AREA, tb)
        tb.setVisible(True)
        tb.visibilityChanged.connect(self._on_tool_dock_geometry_changed)
        self._main_toolbar = tb

    def _sync_toolbar_actions(self) -> None:
        """Mirror Connection + capture panel enablement (disabled actions render grayed out)."""
        acts = (
            self._tb_act_connect,
            self._tb_act_disconnect,
            self._tb_act_configure,
            self._tb_act_arm,
            self._tb_act_capture,
            self._tb_act_stop,
        )
        if any(a is None for a in acts):
            return
        assert self._tb_act_connect is not None
        assert self._tb_act_disconnect is not None
        assert self._tb_act_configure is not None
        assert self._tb_act_arm is not None
        assert self._tb_act_capture is not None
        assert self._tb_act_stop is not None

        connected = self._analyzer is not None
        # Thread may still spin down after success; once we have an analyzer we are connected.
        connecting = (
            not connected
            and self._connect_thread is not None
            and self._connect_thread.isRunning()
        )
        busy = self._capture_running()
        cont = self._continuous_mode

        self._tb_act_connect.setEnabled(not connected and not connecting)
        self._tb_act_disconnect.setEnabled(connected and not connecting)

        can_elact = connected and not busy and self._ela_present
        self._tb_act_configure.setEnabled(can_elact)
        self._tb_act_arm.setEnabled(can_elact)
        self._tb_act_capture.setEnabled(can_elact)
        self._tb_act_stop.setEnabled(busy and cont)
        if self._tb_chk_auto_rearm is not None:
            self._tb_chk_auto_rearm.setEnabled(can_elact)

        # Match ELA dock buttons to toolbar (single source of truth).
        self._capture.set_busy(busy, continuous=cont)

    def changeEvent(self, event: QEvent) -> None:  # type: ignore[override]
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            if self._persist_window_layout:
                self._schedule_persist_layout()
            min_now = bool(self.windowState() & Qt.WindowState.WindowMinimized)
            if min_now:
                if not self._viewer_minimized_with_main:
                    self._history.sync_external_viewers_minimized(True)
                    self._viewer_minimized_with_main = True
            elif self._viewer_minimized_with_main:
                self._history.sync_external_viewers_minimized(False)
                self._viewer_minimized_with_main = False

    def _ensure_main_toolbar_visible(self) -> None:
        tb = self._main_toolbar
        if tb is None:
            return
        tb.setVisible(True)
        tb.show()

    def _schedule_ui_prefs_save(self) -> None:
        self._ui_prefs_timer.start()

    def _save_collapsible_ui_prefs(self) -> None:
        st = self._window_qsettings()
        self._capture.save_collapsible_ui_prefs(st)
        self._probe.save_collapsible_ui_prefs(st)
        if self._tb_chk_auto_rearm is not None:
            st.setValue("ui/capture_auto_rearm", self._tb_chk_auto_rearm.isChecked())
        st.sync()

    def _apply_auto_rearm_pref_from_settings(self) -> None:
        """Set Auto re-arm from ``fcapz-gui-window.ini``.

        Needed after ``restoreState`` clobbers the toolbar.
        """
        chk = self._tb_chk_auto_rearm
        if chk is None:
            return
        st = self._window_qsettings()
        if not st.contains("ui/capture_auto_rearm"):
            return
        with QSignalBlocker(chk):
            chk.setChecked(_settings_bool(st.value("ui/capture_auto_rearm")))

    def _auto_rearm(self) -> bool:
        if self._tb_chk_auto_rearm is None:
            return False
        return self._tb_chk_auto_rearm.isChecked()

    def _user_layout_keys(self) -> list[str]:
        st = self._window_qsettings()
        st.beginGroup("userLayouts")
        keys = sorted(st.childKeys())
        st.endGroup()
        return keys

    def _refresh_user_layout_menus(self) -> None:
        if self._m_user_load is None or self._m_user_delete is None:
            return
        self._m_user_load.clear()
        self._m_user_delete.clear()
        keys = self._user_layout_keys()
        if not keys:
            na = QAction("(none)", self)
            na.setEnabled(False)
            self._m_user_load.addAction(na)
            nb = QAction("(none)", self)
            nb.setEnabled(False)
            self._m_user_delete.addAction(nb)
            return
        for key in keys:
            disp = key.replace("_", " ")
            act_load = QAction(disp, self)
            act_load.triggered.connect(
                lambda _checked=False, k=key: self._restore_user_layout(k),
            )
            self._m_user_load.addAction(act_load)
            act_del = QAction(disp, self)
            act_del.triggered.connect(
                lambda _checked=False, k=key: self._on_delete_user_layout(k),
            )
            self._m_user_delete.addAction(act_del)

    def _on_save_user_layout(self) -> None:
        name, ok = QInputDialog.getText(self, "Save layout", "Layout name:")
        if not ok or not name.strip():
            return
        key = _sanitize_user_layout_key(name)
        st = self._window_qsettings()
        st.beginGroup("userLayouts")
        st.setValue(key, self.saveState(_WINDOW_STATE_VERSION))
        st.endGroup()
        st.sync()
        self._refresh_user_layout_menus()
        _log.info("Saved user layout %r", key)

    def _restore_user_layout(self, key: str) -> None:
        st = self._window_qsettings()
        st.beginGroup("userLayouts")
        raw = st.value(key)
        st.endGroup()
        blob = _qsettings_to_qbytearray(raw)
        if blob is None:
            QMessageBox.warning(self, "User layout", f"No saved data for {key!r}.")
            return
        ok = self._restore_window_state_blob(blob)
        if not ok:
            QMessageBox.warning(self, "User layout", "Saved layout could not be restored.")
            return
        self._ensure_no_central_gutter()
        self._schedule_dock_reflow()
        self._ensure_main_toolbar_visible()
        self._schedule_persist_layout()
        self._apply_auto_rearm_pref_from_settings()

    def _on_delete_user_layout(self, key: str) -> None:
        r = QMessageBox.question(
            self,
            "Delete layout",
            f"Delete saved layout {key!r}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if r != QMessageBox.StandardButton.Yes:
            return
        st = self._window_qsettings()
        st.beginGroup("userLayouts")
        st.remove(key)
        st.endGroup()
        st.sync()
        self._refresh_user_layout_menus()

    def _build_menus(self) -> None:
        m_file = self.menuBar().addMenu("&File")
        act_settings = QAction("&Settings…", self)
        act_settings.setShortcut("Ctrl+,")
        act_settings.triggered.connect(self._on_open_settings)
        m_file.addAction(act_settings)
        act_cfg_dir = QAction("Open settings &folder", self)
        act_cfg_dir.triggered.connect(self._on_open_config_folder)
        m_file.addAction(act_cfg_dir)
        act_clear_log = QAction("Clear &log", self)
        act_clear_log.triggered.connect(self._log_panel.clear)
        m_file.addAction(act_clear_log)

        m_window = self.menuBar().addMenu("&Window")
        for dock in self._tool_docks:
            m_window.addAction(dock.toggleViewAction())
        m_window.addSeparator()
        act_show_all = QAction("Show &all panels", self)
        act_show_all.triggered.connect(self._show_all_tool_docks)
        m_window.addAction(act_show_all)
        assert self._main_toolbar is not None
        act_tb = self._main_toolbar.toggleViewAction()
        act_tb.setText("Main &toolbar")
        act_tb.setStatusTip(
            "Show or hide the Connect / Capture / Stop toolbar "
            "(same as the toolbar’s context menu)."
        )
        m_window.addAction(act_tb)
        m_window.addSeparator()
        m_layouts = m_window.addMenu("Layout &presets")
        act_def = QAction("&Default", self)
        act_def.setStatusTip("Restore the built-in dock layout (also forgets saved positions).")
        act_def.triggered.connect(self._layout_preset_default)
        m_layouts.addAction(act_def)
        act_min = QAction("&Minimal", self)
        act_min.setStatusTip(
            "Connection beside ELA capture, history, and identity; hide EIO/AXI/UART tabs and log.",
        )
        act_min.triggered.connect(self._layout_preset_minimal)
        m_layouts.addAction(act_min)
        act_wave = QAction("&Waveform focus", self)
        act_wave.setStatusTip(
            "Maximize capture history / preview (hide workbench tabs, connection, identity, log).",
        )
        act_wave.triggered.connect(self._layout_preset_waveform_focus)
        m_layouts.addAction(act_wave)
        act_diag = QAction("&Diagnostics", self)
        act_diag.setStatusTip(
            "Show every dock (connection + workbench tabs in the top band, identity, log).",
        )
        act_diag.triggered.connect(self._layout_preset_diagnostics)
        m_layouts.addAction(act_diag)

        m_window.addSeparator()
        act_save_ul = QAction("Save layout &as…", self)
        act_save_ul.triggered.connect(self._on_save_user_layout)
        m_window.addAction(act_save_ul)
        self._m_user_load = m_window.addMenu("Load &user layout")
        self._m_user_delete = m_window.addMenu("Delete &user layout")
        self._refresh_user_layout_menus()

        m_help = self.menuBar().addMenu("&Help")
        act_about = QAction(f"&About {GUI_DISPLAY_TITLE}", self)
        act_about.triggered.connect(self._on_about)
        m_help.addAction(act_about)

    def _show_all_tool_docks(self) -> None:
        for d in self._tool_docks:
            d.show()
            d.raise_()
        self._ensure_main_toolbar_visible()
        self._schedule_dock_reflow()
        self._schedule_persist_layout()

    def _layout_preset_default(self) -> None:
        for d in self._tool_docks:
            d.show()
        if not self._restore_window_state_blob(self._layout_default_state):
            _log.warning("Could not restore default layout bytes.")
        self._ensure_no_central_gutter()
        self._dock_capture.raise_()
        self._dock_log.raise_()
        self._ensure_main_toolbar_visible()
        self._schedule_dock_reflow()
        self._schedule_persist_layout()

    def _layout_preset_minimal(self) -> None:
        self._show_all_tool_docks()
        self._dock_probe.hide()
        self._dock_eio.hide()
        self._dock_axi.hide()
        self._dock_uart.hide()
        self._dock_log.hide()
        self._dock_capture.raise_()
        self._schedule_dock_reflow()
        self._schedule_persist_layout()

    def _layout_preset_waveform_focus(self) -> None:
        self._show_all_tool_docks()
        self._dock_conn.hide()
        self._dock_probe.hide()
        for d in self._workbench_docks:
            d.hide()
        self._dock_log.hide()
        self._dock_history.show()
        self._dock_history.raise_()
        self._schedule_dock_reflow()
        self._schedule_persist_layout()

    def _layout_preset_diagnostics(self) -> None:
        self._show_all_tool_docks()
        self._dock_capture.raise_()
        self._dock_log.raise_()
        self._schedule_dock_reflow()
        self._schedule_persist_layout()

    def _on_open_settings(self) -> None:
        gui = load_gui_settings(self._config_path)
        dlg = SettingsDialog(gui, self)
        if dlg.exec() != SettingsDialog.DialogCode.Accepted:
            return
        merged = dlg.merged_settings()
        save_gui_settings(merged, self._config_path)
        apply_application_ui_font(QApplication.instance(), merged.ui.font_size_pt)
        self._log_panel.set_log_font_point_size(merged.ui.log_font_size_pt)
        self._apply_viewer_choices(merged)
        self._history.set_open_viewer_after_capture(merged.viewers.open_viewer_after_capture)
        self._history.set_reuse_external_viewer(merged.viewers.reuse_external_viewer)
        self._capture.set_probe_profiles(merged.probe_profiles)
        self._capture.set_trigger_history(merged.trigger_history)
        self._capture.set_capture_profiles(merged.capture_profiles)

    def _on_open_config_folder(self) -> None:
        p = self._config_path.parent
        p.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.resolve())))

    def _on_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {GUI_DISPLAY_TITLE}",
            f"<p><b>{GUI_DISPLAY_TITLE}</b> — fpgacapZero desktop control panel.</p>"
            "<p>Connect to an ELA over JTAG, capture, and inspect waveforms "
            "(embedded preview or external viewers).</p>",
        )

    def _on_capture_profile_save(self, name: str) -> None:
        try:
            cfg = self._capture.build_capture_config()
            # Normalized as on load, so what is saved also loads back.
            profile = normalize_capture_profile(
                capture_profile_from_config(
                    cfg, trigger_value_radix=self._capture.trigger_value_radix()
                )
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Save capture profile", str(exc))
            return
        gui = load_gui_settings(self._config_path)
        # Checked against gui.toml now: the list may predate a CLI save, and
        # does not show profiles this version cannot read.
        if name in gui.unreadable_capture_profiles:
            question = (
                f"gui.toml holds a capture profile {name!r} this version cannot "
                "read. Replace it?"
            )
        elif name in gui.capture_profiles:
            question = f"Replace the capture profile {name!r}?"
        else:
            question = None
        if question is not None:
            answer = QMessageBox.question(self, "Save capture profile", question)
            if answer != QMessageBox.StandardButton.Yes:
                return
        gui.capture_profiles[name] = profile
        gui.unreadable_capture_profiles.pop(name, None)
        save_gui_settings(gui, self._config_path)
        self._capture.set_capture_profiles(gui.capture_profiles, select=name)
        self.statusBar().showMessage(f"Saved capture profile {name!r}")

    def _on_capture_profile_delete(self, name: str) -> None:
        gui = load_gui_settings(self._config_path)
        gui.capture_profiles.pop(name, None)
        gui.unreadable_capture_profiles.pop(name, None)
        save_gui_settings(gui, self._config_path)
        self._capture.set_capture_profiles(gui.capture_profiles)
        self.statusBar().showMessage(f"Deleted capture profile {name!r}")

    def _persist_trigger_snapshot(self, cfg: CaptureConfig) -> None:
        try:
            entry = trigger_history_entry_from_config(
                cfg,
                trigger_value_radix=self._capture.trigger_value_radix(),
            )
        except ValueError as exc:
            # Optional: a capture that history cannot hold still completes.
            self.statusBar().showMessage(f"Not added to the trigger history: {exc}")
            return
        gui = load_gui_settings(self._config_path)
        append_trigger_history(gui, entry)
        save_gui_settings(gui, self._config_path)
        self._capture.set_trigger_history(gui.trigger_history)

    def _on_disconnect(self) -> None:
        if self._stop_capture_thread():
            self._cancel_transport()
        self._ela_present = False
        if self._analyzer is not None:
            try:
                self._analyzer.close()
            except OSError:
                pass
            self._analyzer = None
        self._history.set_analyzer_ref(None)
        self._clear_subsidiary_controllers()
        self._probe.clear()
        self._hierarchy.clear()
        self._jtag_topology = None
        self._capture.clear_hw()
        self._conn.set_connected(False)
        self.statusBar().showMessage("Disconnected")
        _log.info("Disconnected")
        self._sync_toolbar_actions()

    def _clear_subsidiary_controllers(self) -> None:
        self._eio = None
        self._axi = None
        self._uart = None
        self._eio_panel.set_transport(None)
        self._axi_panel.clear()
        self._axi_panel.set_transport_available(False)
        self._uart_panel.clear()
        self._uart_panel.set_transport_available(False)
        self._dock_capture.setWindowTitle("ELA capture")
        self._dock_eio.setWindowTitle("EIO")

    def _discover_eio(self, transport, eio_slots) -> EioController | None:
        """Probe known locations for the EIO core; never raise into the UI."""
        try:
            return discover_eio(
                transport, chains=default_eio_chains(transport), instances=eio_slots or None
            )
        except Exception:  # noqa: BLE001 - discovery must not break the UI
            _log.exception("EIO discovery failed")
            return None

    def _auto_attach_eio(self, transport, eio_slots) -> None:
        """Auto-attach EIO on connect so the user needn't pick a chain.

        A core-manager slot is already known from topology, so attach it
        directly; otherwise probe for a standalone / shared EIO.  Silent when
        none is found.
        """
        if eio_slots:
            try:
                eio = EioController(transport, chain=1, instance=int(eio_slots[0]))
                eio.attach()
            except (OSError, RuntimeError, ValueError):
                return
        else:
            eio = self._discover_eio(transport, None)
            if eio is None:
                return
        self._eio = eio
        self._eio_panel.bind_eio(transport, eio)
        _log.info("EIO auto-attached (chain=%d)", eio.bscan_chain)

    def _attach_blocked_by_capture(self, what: str) -> bool:
        """Refuse an attach while a capture runs.

        The capture worker holds the transport's transaction lock for its whole
        wait, and attach takes that lock on the Qt thread: it would freeze the
        window (Stop included) until the capture ends or times out.
        """
        if not self._capture_running():
            return False
        QMessageBox.information(
            self, f"{what} attach",
            "A capture is running and holds the JTAG connection. "
            "Stop it, then attach.",
        )
        return True

    def _on_eio_attach(self) -> None:
        if self._analyzer is None or self._attach_blocked_by_capture("EIO"):
            return
        t = self._analyzer.transport
        # Auto-discover first so the user needn't pick a USER chain / offset.
        eio = self._discover_eio(t, self._eio_panel.managed_slots())
        if eio is None:
            # Fall back to the panel's manual location (advanced override).
            try:
                eio = EioController(
                    t,
                    chain=self._eio_panel.chain(),
                    instance=self._eio_panel.instance(),
                    base_addr=self._eio_panel.base_addr(),
                )
                eio.attach()
            except (OSError, RuntimeError, ValueError) as exc:
                QMessageBox.warning(self, "EIO attach", str(exc))
                return
        self._eio = eio
        self._eio_panel.bind_eio(t, eio)
        self.statusBar().showMessage("EIO attached")
        _log.info("EIO attached (chain=%d)", eio.bscan_chain)

    def _on_eio_detach(self) -> None:
        self._eio = None
        self._eio_panel.detach_eio()
        self.statusBar().showMessage("EIO detached")
        _log.info("EIO detached")

    def _on_ela_core_changed(self, instance: int) -> None:
        if self._analyzer is None:
            return
        try:
            self._analyzer.select_instance(int(instance))
            info = self._analyzer.probe_optional()
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "ELA core", str(exc))
            return
        self._ela_present = info is not None
        self._probe.set_probe_info(info)
        self._capture.set_hw_probe_info(info)
        if info is not None:
            self._capture.set_managed_ela_slots(
                [
                    int(s.get("instance", 0))
                    for s in (self._jtag_topology or {}).get("slots", [])
                    if isinstance(s, Mapping)
                    and (int(s.get("core_id", 0)) & 0xFFFF) in CAPTURE_CORE_IDS
                ],
                current=int(instance),
            )
            self.statusBar().showMessage(f"ELA core {int(instance)} selected")
            _log.info("ELA core selected (instance=%d)", int(instance))
        self._sync_toolbar_actions()

    def _on_axi_attach(self) -> None:
        if self._analyzer is None or self._attach_blocked_by_capture("AXI"):
            return
        t = self._analyzer.transport
        try:
            axi = EjtagAxiController(t, chain=self._axi_panel.chain())
            info = axi.attach()
        except (AXIError, OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "AXI attach", str(exc))
            return
        self._axi = axi
        self._axi_panel.bind_axi(axi, info)
        self.statusBar().showMessage("AXI bridge attached")
        _log.info("AXI bridge attached (chain=%d)", self._axi_panel.chain())

    def _on_uart_attach(self) -> None:
        if self._analyzer is None or self._attach_blocked_by_capture("UART"):
            return
        t = self._analyzer.transport
        try:
            uart = EjtagUartController(t, chain=self._uart_panel.chain())
            info = uart.attach()
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "UART attach", str(exc))
            return
        self._uart = uart
        self._uart_panel.bind_uart(uart, info)
        self.statusBar().showMessage("UART bridge attached")
        _log.info("UART bridge attached (chain=%d)", self._uart_panel.chain())

    def _on_configure(self) -> None:
        if self._analyzer is None or not self._ela_present:
            return
        try:
            cfg = self._capture.build_capture_config()
            self._analyzer.configure(cfg)
        except ValueError as exc:
            _log.warning("Configure rejected: %s", exc)
            QMessageBox.warning(self, "Configure", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            _log.warning("Configure failed: %s", exc)
            QMessageBox.warning(self, "Configure", str(exc))
            return
        self.statusBar().showMessage("Configured")
        _log.info("ELA configured")

    def _on_arm_clicked(self) -> None:
        if self._closing:
            return
        if self._analyzer is None or not self._ela_present or self._capture_running():
            return
        try:
            cfg = self._capture.build_capture_config()
            timeout = self._capture.timeout_seconds()
        except ValueError as exc:
            _log.warning("Arm: invalid config: %s", exc)
            QMessageBox.warning(self, "Arm", str(exc))
            return
        ar = self._auto_rearm()
        _log.info(
            "Starting normal capture (timeout=%.1fs, auto_rearm=%s)",
            timeout,
            ar,
        )
        self._spawn_capture_thread(cfg, timeout, immediate=False, auto_rearm=ar)

    def _on_capture_clicked(self) -> None:
        if self._closing:
            return
        if self._analyzer is None or not self._ela_present or self._capture_running():
            return
        try:
            cfg = self._capture.build_capture_config()
            timeout = self._capture.timeout_seconds()
        except ValueError as exc:
            _log.warning("Trigger Immediate: invalid config: %s", exc)
            QMessageBox.warning(self, "Trigger Immediate", str(exc))
            return
        ar = self._auto_rearm()
        _log.info(
            "Starting immediate capture (timeout=%.1fs, auto_rearm=%s)",
            timeout,
            ar,
        )
        self._spawn_capture_thread(cfg, timeout, immediate=True, auto_rearm=ar)

    def _on_stop_continuous(self) -> None:
        if self._cap_worker is not None:
            self._cap_worker.cancel_continuous()

    def _spawn_capture_thread(
        self,
        cfg: CaptureConfig,
        timeout: float,
        *,
        immediate: bool,
        auto_rearm: bool,
    ) -> None:
        assert self._analyzer is not None
        self._continuous_mode = auto_rearm
        self._cap_thread = QThread()
        self._cap_worker = CaptureWorker(
            self._analyzer,
            inter_cycle_delay_s=self._demo_continuous_cycle_delay_s if auto_rearm else 0.0,
        )
        self._cap_worker.set_pending_run(
            cfg, timeout, immediate=immediate, auto_rearm=auto_rearm
        )
        self._cap_worker.moveToThread(self._cap_thread)
        self._cap_thread.started.connect(self._cap_worker.thread_started)
        run = _WorkerRun(
            self,
            self._cap_thread,
            self._cap_worker,
            {
                "finished": "_on_worker_finished",
                "failed": "_on_worker_failed",
                "progress": "_on_worker_progress",
            },
            "_on_capture_run_finished",
        )
        self._cap_run = run
        self._capture.set_busy(True, continuous=auto_rearm)
        self._sync_toolbar_actions()
        if not run.start():
            self._cap_run = None
            self._cap_thread = None
            self._cap_worker = None
            run.detach()
            self._continuous_mode = False
            self._capture.set_busy(False, continuous=False)
            _log.error("Could not start the capture thread")
            QMessageBox.warning(self, "Capture", "Could not start the capture thread.")
            self._sync_toolbar_actions()

    def _on_worker_progress(self, result: CaptureResult) -> None:
        if self._analyzer is None:
            return
        if not self._continuous_mode:
            self._record_capture(result)
            return
        self._cont_pending_result = result
        if not self._cont_ui_timer.isActive():
            self._cont_ui_timer.start()

    def _flush_continuous_progress_ui(self) -> None:
        if self._analyzer is None:
            return
        pending = self._cont_pending_result
        self._cont_pending_result = None
        if pending is not None:
            self._record_capture(pending)
        if self._continuous_mode and self._cont_pending_result is not None:
            self._cont_ui_timer.start()

    def _drain_continuous_progress_pending(self) -> None:
        self._cont_ui_timer.stop()
        if self._analyzer is None:
            self._cont_pending_result = None
            return
        pending = self._cont_pending_result
        self._cont_pending_result = None
        if pending is not None:
            self._record_capture(pending)

    def _on_worker_finished(self, result: CaptureResult | None) -> None:
        was_cont = self._continuous_mode
        if was_cont:
            self._drain_continuous_progress_pending()
        self._continuous_mode = False
        if (
            not was_cont
            and result is not None
            and self._analyzer is not None
        ):
            _log.info(
                "Capture done: %d samples overflow=%s",
                len(result.samples),
                result.overflow,
            )
            self._record_capture(result)
            self._persist_trigger_snapshot(result.config)
        elif was_cont and result is None:
            _log.info("Auto re-arm capture stopped")
        self._sync_toolbar_actions()

    def _record_capture(self, result: CaptureResult) -> None:
        if self._analyzer is None:
            return
        self._history.add_capture(self._analyzer, result)

    def _on_worker_failed(self, message: str) -> None:
        _log.error("Capture worker failed: %s", message)
        if self._continuous_mode:
            self._drain_continuous_progress_pending()
        self._continuous_mode = False
        if not self._closing:  # a modal would block shutdown
            QMessageBox.warning(self, "Capture", message)
        self._sync_toolbar_actions()

    def _on_capture_run_finished(self, run: _WorkerRun, wait_ms: int = 2000) -> None:
        if run is not self._cap_run:
            _release_run(run)  # a parked run
            return
        self._cap_run = None
        self._cap_thread = None
        self._cap_worker = None
        _release_run(run, wait_ms)
        self._capture.set_busy(False, continuous=False)
        self._sync_toolbar_actions()

    def _stop_capture_thread(self) -> bool:
        """Stop the current capture; True if its thread had to be parked."""
        run = self._cap_run
        parked = False
        if run is not None and run.thread is not None:
            if self._cap_worker is not None:
                self._cap_worker.cancel_continuous()
            if not _thread_exited(run.thread):
                run.thread.quit()
                cap_wait_ms = 400 if self._console_interrupt_shutdown else 8_000
                if not run.thread.wait(cap_wait_ms):
                    parked = True
                    # Keep results it already queued (a finished continuous
                    # cycle), delivering only this run's calls, then drop
                    # anything later.
                    QCoreApplication.sendPostedEvents(run, QEvent.Type.MetaCall)
                    run.active = False
        if not parked:
            # Deliver the run's queued results.  Not when parked: a panel's
            # poll timer could block here on the transport the stuck capture
            # holds, before the caller gets to cancel it.
            QApplication.processEvents()
        self._drain_continuous_progress_pending()
        if run is not None and run is self._cap_run:
            self._on_capture_run_finished(run, 0)
        elif run is None:
            self._capture.set_busy(False, continuous=False)
            self._sync_toolbar_actions()
        if self._cap_run is None:
            self._continuous_mode = False
        return parked

    def _cancel_transport(self) -> None:
        """Unblock a worker stuck in transport I/O before closing the analyzer."""
        transport = getattr(self._analyzer, "transport", None)
        cancel = getattr(transport, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except OSError:
                pass

    @Slot()
    def stop_viewers_for_console_quit(self) -> None:
        """Runs on the GUI thread when the user presses Ctrl+C in a terminal."""
        self._console_interrupt_shutdown = True
        self._history.stop_viewer_processes(aggressive=True)
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event) -> None:  # type: ignore[no-untyped-def]
        self._reflow_timer.stop()
        self._persist_layout_timer.stop()
        self._ui_prefs_timer.stop()
        self._cont_ui_timer.stop()
        self._save_collapsible_ui_prefs()
        if self._persist_window_layout:
            self._save_window_layout_to_settings()
        self._log_panel.shutdown()
        if self._gui_log_handler is not None:
            logging.getLogger("fcapz").removeHandler(self._gui_log_handler)
            self._gui_log_handler = None
        self._closing = True
        if self._connect_worker is not None:
            self._connect_worker.request_cancel()
        self._join_connect_thread()
        if self._stop_capture_thread():
            self._cancel_transport()
        if self._analyzer is not None:
            try:
                self._analyzer.close(fast=self._console_interrupt_shutdown)
            except OSError:
                pass
            self._analyzer = None
        self._history.stop_viewer_processes(aggressive=self._console_interrupt_shutdown)
        self._history.cleanup_temp_dirs()
        self._clear_subsidiary_controllers()
        self._probe.clear()
        self._capture.clear_hw()
        super().closeEvent(event)


def _request_quit(app: QApplication) -> None:
    """Thread-safe: console handlers may run off the Qt GUI thread."""
    QMetaObject.invokeMethod(app, "quit", Qt.ConnectionType.QueuedConnection)


def _stop_external_viewers_then_quit(app: QApplication) -> None:
    """Terminate Surfer/GTKWave so Ctrl+C can exit even when a viewer holds focus."""
    ref = _main_window_ref
    if ref is not None:
        w = ref()
        if w is not None:
            # One queued call: aggressive viewer kill + quit() on the GUI thread (no
            # extra queued app.quit after a slow terminate wait).
            QMetaObject.invokeMethod(
                w,
                "stop_viewers_for_console_quit",
                Qt.ConnectionType.QueuedConnection,
            )
            return
    _request_quit(app)


def _install_windows_console_ctrl_handler(app: QApplication) -> Any | None:
    """
    Windows: Ctrl+C is delivered via SetConsoleCtrlHandler, not reliably as SIGINT
    once a GUI message loop is active.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    kernel32 = ctypes.windll.kernel32
    HandlerRoutine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    CTRL_C_EVENT = 0
    CTRL_BREAK_EVENT = 1

    def _handler(ctrl_type: int) -> bool:
        if ctrl_type in (CTRL_C_EVENT, CTRL_BREAK_EVENT):
            _stop_external_viewers_then_quit(app)
            return True
        return False

    callback = HandlerRoutine(_handler)
    if kernel32.SetConsoleCtrlHandler(callback, True):
        return callback
    return None


def _install_ctrl_c_quit(app: QApplication) -> tuple[QTimer, Any | None]:
    """
    Quit on Ctrl+C from a terminal.

    - Unix: SIGINT + a short wake timer (25 ms) so Python can run the handler while Qt
      owns the event loop.
    - Windows: add a console control handler (SIGINT alone is often unreliable).
    """

    def _on_sigint(_signum: int, _frame: object | None) -> None:
        _stop_external_viewers_then_quit(app)

    signal.signal(signal.SIGINT, _on_sigint)
    wake = QTimer()
    wake.timeout.connect(lambda: None)
    # Short interval so SIGINT is picked up promptly while Qt owns the event loop.
    wake.start(10)
    win_cb = _install_windows_console_ctrl_handler(app)
    return wake, win_cb


def apply_application_ui_font(app: QApplication | None, size_pt: int) -> None:
    """Apply persisted UI font size; most widgets inherit :meth:`QApplication.font`."""
    if app is None:
        return
    pt = max(8, min(24, int(size_pt)))
    f = QFont(app.font())
    f.setPointSize(pt)
    app.setFont(f)


def apply_gui_application_style(app: QApplication) -> None:
    """
    Windows: default to the Fusion style so toolbars and custom icons paint reliably.

    Set ``FCAPZ_GUI_NATIVE_STYLE=1`` to keep the native Qt style (e.g. Windows 11).
    """
    if sys.platform != "win32":
        return
    if os.environ.get("FCAPZ_GUI_NATIVE_STYLE", "").strip().lower() in ("1", "true", "yes"):
        return
    fusion = QStyleFactory.create("Fusion")
    if fusion is not None:
        app.setStyle(fusion)


def _windows_set_taskbar_app_identity() -> None:
    """Give this process its own taskbar entry (not grouped under generic python.exe)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
    except ImportError:
        return
    # Must run before any top-level window / QApplication (MSDN); stable ID for grouping.
    app_id = "fpgacapZero.fcapz.gui.1"
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except (AttributeError, OSError):
        pass


def _show_gui_deprecation_notice(parent: QWidget) -> None:
    """Tell the user, once per launch, that this desktop GUI is frozen.

    The PySide6 GUI is kept working but no longer developed — the web frontend
    (``fcapz-web``) is the maintained interface. Shown modally after the window
    appears so it can't be missed, but dismissible so the GUI stays usable.
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Python GUI no longer maintained")
    box.setText("This desktop GUI is no longer maintained.")
    box.setInformativeText(
        "Development has moved to the web frontend, which is the supported "
        "interface going forward. Start it with:\n\n"
        "    fcapz-web\n\n"
        "This GUI still works, but won't get new features or fixes."
    )
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    box.exec()


def run_app(argv: list[str] | None = None) -> int:
    global _main_window_ref
    args = argv if argv is not None else sys.argv
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough,
    )
    _windows_set_taskbar_app_identity()
    app = QApplication(args)
    apply_application_window_icon(app)
    install_reject_spin_combo_wheel_filter(app)
    apply_application_ui_font(app, load_gui_settings().ui.font_size_pt)
    apply_gui_application_style(app)
    app.setApplicationName("fcapz-gui")
    app.setApplicationDisplayName(GUI_DISPLAY_TITLE)
    app.setOrganizationName("fpgacapzero")
    _wake, _win_cb = _install_ctrl_c_quit(app)
    w = MainWindow()
    _main_window_ref = weakref.ref(w)
    w.show()
    _show_gui_deprecation_notice(w)
    try:
        rc = app.exec()
    finally:
        _wake.stop()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        if _win_cb is not None and sys.platform == "win32":
            import ctypes

            ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_cb, False)
    _join_parked_runs(5_000)
    if _parked_runs:
        # A worker stuck in blocking I/O cannot be stopped, and Python's
        # teardown would destroy its running QThread, which aborts.
        logging.shutdown()
        os._exit(rc)
    return rc
