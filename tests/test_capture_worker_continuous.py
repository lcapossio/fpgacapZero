# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Regression: continuous capture uses QThread.started + Slot, not partial; sleep runs."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, QThread, Slot
from PySide6.QtWidgets import QApplication

from fcapz.analyzer import CaptureConfig, CaptureResult, TriggerConfig
from fcapz.gui import worker as worker_mod
from fcapz.gui.worker import CaptureWorker


class _ProgressCtrl(QObject):
    def __init__(self, cap_worker: CaptureWorker) -> None:
        super().__init__()
        self._w = cap_worker
        self.count = 0

    @Slot(object)
    def on_progress(self, _result: object) -> None:
        self.count += 1
        if self.count >= 2:
            self._w.cancel_continuous()


def test_continuous_capture_sleeps_between_cycles() -> None:
    app = QApplication.instance() or QApplication([])

    cfg = CaptureConfig(
        pretrigger=0,
        posttrigger=1,
        trigger=TriggerConfig(mode="value_match", value=0, mask=255),
    )
    result = CaptureResult(config=cfg, samples=[0xAA], overflow=False)
    an = MagicMock()
    an.configure = MagicMock()
    an.arm = MagicMock()
    an.capture = MagicMock(return_value=result)
    an.immediate_variant = MagicMock(side_effect=lambda c: c)

    delay_s = 0.25
    cap_w = CaptureWorker(an, inter_cycle_delay_s=delay_s)
    cap_w.set_pending_run(cfg, 1.0, auto_rearm=True, immediate=False)

    thread = QThread()
    cap_w.moveToThread(thread)
    thread.started.connect(cap_w.thread_started)
    ctrl = _ProgressCtrl(cap_w)
    cap_w.progress.connect(ctrl.on_progress)
    cap_w.finished.connect(thread.quit)
    thread.finished.connect(ctrl.deleteLater)
    thread.finished.connect(cap_w.deleteLater)

    sleeps: list[float] = []

    def _record_sleep(dt: float) -> None:
        sleeps.append(float(dt))

    with patch.object(worker_mod.time, "sleep", side_effect=_record_sleep):
        thread.start()
        # Queued progress delivery needs the main thread event loop while we wait.
        deadline = time.monotonic() + 15.0
        while thread.isRunning() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert not thread.isRunning(), "QThread did not finish"
        # isRunning() is already False while the thread still deletes cap_w;
        # returning then would delete it from this thread as well.
        assert thread.wait(15000), "QThread did not exit"

    assert ctrl.count == 2
    # One full interruptible delay after 1st progress, another after 2nd before loop exits.
    assert sum(sleeps) >= delay_s * 1.5, f"expected ~{delay_s * 2}s of sleep, got {sum(sleeps)}"
    an.capture.assert_called()


def test_connect_cancel_uses_transport_cancel() -> None:
    """Cancel must not wait on a connect in flight: Transport.cancel(), not
    close() (FTDI programming holds its channel registry for seconds)."""
    from fcapz.gui.settings import ConnectionSettings
    from fcapz.gui.worker import ConnectWorker

    w = ConnectWorker(ConnectionSettings(backend="ftdi"))
    t = MagicMock()
    w._transport = t
    w.request_cancel()
    t.cancel.assert_called_once_with()
    t.close.assert_not_called()


def test_connect_cancelled_during_probe_closes_the_analyzer() -> None:
    """A cancel that lands during the final probe must not hand the analyzer
    to a window that may have stopped waiting: close it and report cancelled."""
    from fcapz.gui.settings import ConnectionSettings
    from fcapz.gui.worker import ConnectWorker

    w = ConnectWorker(ConnectionSettings(backend="hw_server"))
    an = MagicMock(name="analyzer")
    an.probe_optional.side_effect = lambda: (w.request_cancel(), None)[1]
    finished: list[object] = []
    cancelled: list[bool] = []
    w.finished.connect(lambda *a: finished.append(a))
    w.cancelled.connect(lambda: cancelled.append(True))
    with (
        patch.object(worker_mod, "transport_from_connection", return_value=MagicMock()),
        patch.object(worker_mod, "register_pipe_identity", return_value=None),
        patch.object(worker_mod, "Analyzer", return_value=an),
    ):
        w.run()
    assert finished == [] and cancelled == [True]
    an.close.assert_called_once_with()
