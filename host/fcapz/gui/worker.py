# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Background capture and connect so the Qt event loop stays responsive."""

from __future__ import annotations

import logging
import threading
import time

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from ..analyzer import ELA_CORE_ID, Analyzer, CaptureConfig, ElaManager
from ..transport import (
    connect_timing_logs_enabled,
    list_openocd_swd_targets,
    list_openocd_taps,
    list_xilinx_hw_server_targets,
    register_pipe_identity,
)
from .connect_errors import format_connect_error
from .settings import ConnectionSettings
from .transport_from_settings import transport_from_connection

_log = logging.getLogger("fcapz.gui.capture")
_conn_log = logging.getLogger("fcapz.gui.connect")


def start_thread(thread: QThread) -> bool:
    """Start *thread*; False if Qt could not (it emits no ``finished``).

    Some Qt versions mark a thread that failed to start as finished, so a
    direct ``started`` flag tells a fast run from one that never started.
    """
    started = threading.Event()
    thread.started.connect(started.set, Qt.ConnectionType.DirectConnection)
    thread.start()
    return thread.isRunning() or started.is_set()


class CaptureWorker(QObject):
    """Runs :meth:`~fcapz.analyzer.Analyzer.capture` on a :class:`~PySide6.QtCore.QThread`."""

    finished = Signal(object)
    """``CaptureResult`` after a single capture, or ``None`` after continuous mode stops."""

    failed = Signal(str)
    progress = Signal(object)
    """Emitted for each completed capture in continuous mode."""

    def __init__(
        self,
        analyzer: Analyzer,
        *,
        inter_cycle_delay_s: float = 0.0,
    ) -> None:
        super().__init__()
        self._analyzer = analyzer
        self._cancel_cont = False
        self._inter_cycle_delay_s = max(0.0, float(inter_cycle_delay_s))
        self._pending_cfg: CaptureConfig | None = None
        self._pending_timeout: float = 1.0
        self._pending_auto_rearm: bool = False
        self._pending_immediate: bool = False

    def set_pending_run(
        self,
        cfg: CaptureConfig,
        timeout: float,
        *,
        auto_rearm: bool,
        immediate: bool,
    ) -> None:
        """Read by :meth:`thread_started` after ``QThread.started`` (do not use ``partial``)."""
        self._pending_cfg = cfg
        self._pending_timeout = float(timeout)
        self._pending_auto_rearm = auto_rearm
        self._pending_immediate = immediate
        # Reset here, before the thread starts: resetting in run_auto_rearm()
        # would undo a Stop pressed before the worker got going.
        self.reset_cancel()

    @Slot()
    def thread_started(self) -> None:
        cfg = self._pending_cfg
        if cfg is None:
            _log.warning("CaptureWorker.thread_started with no pending config")
            return
        timeout = self._pending_timeout
        if self._pending_auto_rearm:
            self.run_auto_rearm(cfg, timeout, immediate=self._pending_immediate)
        else:
            self.run_single(cfg, timeout, immediate=self._pending_immediate)

    def reset_cancel(self) -> None:
        self._cancel_cont = False

    def cancel_continuous(self) -> None:
        self._cancel_cont = True

    def _sleep_interruptible(self, seconds: float) -> None:
        if seconds <= 0.0:
            return
        end = time.monotonic() + seconds
        while not self._cancel_cont and time.monotonic() < end:
            remaining = end - time.monotonic()
            if remaining <= 0.0:
                break
            time.sleep(min(0.05, remaining))

    def run_single(self, cfg: CaptureConfig, timeout: float, *, immediate: bool) -> None:
        try:
            with self._analyzer.transport.transaction_lock():
                use = self._analyzer.immediate_variant(cfg) if immediate else cfg
                self._analyzer.configure(use)
                self._analyzer.arm()
                result = self._analyzer.capture(timeout)
            self.finished.emit(result)
        except Exception as exc:  # noqa: BLE001 — surfaced via GUI
            _log.exception("Single capture failed")
            self.failed.emit(str(exc))

    def run_auto_rearm(self, cfg: CaptureConfig, timeout: float, *, immediate: bool) -> None:
        try:
            while not self._cancel_cont:
                with self._analyzer.transport.transaction_lock():
                    use = self._analyzer.immediate_variant(cfg) if immediate else cfg
                    self._analyzer.configure(use)
                    self._analyzer.arm()
                    result = self._analyzer.capture(timeout)
                self.progress.emit(result)
                self._sleep_interruptible(self._inter_cycle_delay_s)
            self.finished.emit(None)
        except Exception as exc:  # noqa: BLE001
            _log.exception("Auto re-arm capture failed")
            self.failed.emit(str(exc))


class ConnectWorker(QObject):
    """Background connect: build transport, ``Analyzer.connect()``, ``probe_optional()``."""

    finished = Signal(object, object, object)
    """
    ``(analyzer, probe_info, topology)`` on success.

    ``probe_info`` is ``None`` if USER1 has no ELA.
    """

    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, conn: ConnectionSettings) -> None:
        super().__init__()
        self._conn = conn
        self._cancel_requested = False
        self._transport: object | None = None

    def request_cancel(self) -> None:
        """Ask the worker to stop; cancels the transport from any thread (may unblock I/O).

        ``Transport.cancel()`` closes it without waiting on the connect in
        flight (FTDI programming only flags it and stops shortly after).
        """
        self._cancel_requested = True
        t = self._transport
        if t is not None:
            try:
                cancel = getattr(t, "cancel", None) or getattr(t, "close", None)
                if callable(cancel):
                    cancel()
            except OSError:
                pass

    def run(self) -> None:
        if self._cancel_requested:
            self.cancelled.emit()
            return
        analyzer: Analyzer | None = None
        try:
            t0 = time.monotonic()
            transport = transport_from_connection(self._conn)
            t_build = time.monotonic()
            self._transport = transport
            if self._cancel_requested:
                transport.close()
                self.cancelled.emit()
                return
            analyzer = Analyzer(transport)
            c = self._conn
            if c.backend == "hw_server":
                if c.program_on_connect and c.program:
                    _conn_log.info("hw_server: will program bitfile on connect: %s", c.program)
                elif c.program and not c.program_on_connect:
                    _conn_log.warning(
                        "hw_server: connecting without programming; captures reflect the "
                        "bitstream already loaded on the FPGA, not the saved path: %s",
                        c.program,
                    )
                else:
                    _conn_log.warning(
                        "hw_server: no bitfile path; connecting without programming, "
                        "so captures reflect the image already loaded on the FPGA",
                    )
            analyzer.connect()
            t_connect = time.monotonic()
            if self._cancel_requested:
                analyzer.close()
                self.cancelled.emit()
                return
            topology = None
            manager_info = None
            # Ask for the manager block only once USER1 has answered as an
            # fcapz register core: on a bridge, 0xF000 is a burst command.
            if register_pipe_identity(transport, 1) is not None:
                try:
                    manager = ElaManager(transport)
                    manager_info = manager.probe()
                except RuntimeError:
                    manager_info = None
            if manager_info is not None:
                slots = []
                for idx in range(max(0, int(manager_info.get("num_slots", 0)))):
                    try:
                        slots.append(manager.slot_info(idx))
                    except RuntimeError:
                        slots.append({"instance": idx, "core_id": 0, "capabilities": 0})
                topology = {"chain": 1, "manager": manager_info, "slots": slots}
                # Capture on the first slot described as an ELA.  Without
                # descriptors, probe_optional() below finds it.
                first_ela = next(
                    (s["instance"] for s in slots if s.get("core_id") == ELA_CORE_ID),
                    None,
                )
                if first_ela is not None:
                    analyzer.select_instance(first_ela)
                _conn_log.info(
                    "USER1 core manager detected: %d slots; GUI ELA capture defaults to slot %s",
                    int(manager_info.get("num_slots", 0)),
                    "the first ELA" if first_ela is None else first_ela,
                )
            info = analyzer.probe_optional()
            t_probe = time.monotonic()
            if info is None:
                _conn_log.info(
                    "USER1 has no fcapz ELA ('LA' core id); JTAG session open for "
                    "subsidiary chains (EIO, EJTAG-AXI, UART, …).",
                )
            if connect_timing_logs_enabled():
                _conn_log.info(
                    "GUI connect worker timing: transport_build=%.3fs transport.connect=%.3fs "
                    "probe=%.3fs total=%.3fs",
                    t_build - t0,
                    t_connect - t_build,
                    t_probe - t_connect,
                    t_probe - t0,
                )
        except Exception as exc:  # noqa: BLE001 — surfaced via GUI
            if self._cancel_requested:
                if analyzer is not None:
                    try:
                        analyzer.close()
                    except OSError:
                        pass
                self.cancelled.emit()
                return
            _conn_log.exception("Connect worker failed")
            self.failed.emit(format_connect_error(exc, self._conn))
            if analyzer is not None:
                try:
                    analyzer.close()
                except OSError:
                    pass
            return
        if self._cancel_requested:
            # The window may have stopped waiting; nobody would close it.
            try:
                analyzer.close()
            except OSError:
                pass
            self.cancelled.emit()
            return
        self.finished.emit(analyzer, info, topology)


class TargetScanWorker(QObject):
    """Background JTAG scan so the connection panel stays responsive.

    ``hw_server`` lists XSDB JTAG targets; ``openocd`` lists tap names from a
    running OpenOCD instance (``jtag names``); ``openocd_swd`` lists its
    ``mem_ap`` targets.
    """

    finished = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        host: str,
        port: int,
        timeout_sec: float,
        backend: str = "hw_server",
    ) -> None:
        super().__init__()
        self._host = host
        self._port = int(port)
        self._timeout_sec = float(timeout_sec)
        self._backend = backend

    @Slot()
    def run(self) -> None:
        try:
            if self._backend == "openocd":
                targets = list_openocd_taps(
                    host=self._host,
                    port=self._port,
                    timeout_sec=self._timeout_sec,
                )
            elif self._backend == "openocd_swd":
                targets = list_openocd_swd_targets(
                    host=self._host,
                    port=self._port,
                    timeout_sec=self._timeout_sec,
                )
            else:
                targets = list_xilinx_hw_server_targets(
                    host=self._host,
                    port=self._port,
                    timeout_sec=self._timeout_sec,
                )
        except Exception as exc:  # noqa: BLE001 - surfaced via GUI
            self.failed.emit(str(exc))
            return
        self.finished.emit(targets)
