# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import os
import re
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QWidget,
)

from ..transport import QUARTUS_AUTO_DEVICE_TAPS, openocd_swd_auto_target
from .settings import ConnectionSettings
from .worker import TargetScanWorker, start_thread


def _find_quartus_stp_dir(root: Path) -> str | None:
    root = root.expanduser()
    if not root.is_dir():
        return None
    matches: list[Path] = []
    for pattern in (
        "bin64/quartus_stp*",
        "bin/quartus_stp*",
        "quartus/bin64/quartus_stp*",
        "quartus/bin/quartus_stp*",
        "*/quartus/bin64/quartus_stp*",
        "*/quartus/bin/quartus_stp*",
    ):
        matches.extend(p for p in root.glob(pattern) if p.is_file())
    if matches:
        return str(max(matches, key=_quartus_path_version_key).parent)
    return str(root)


def _quartus_path_version_key(path: Path) -> tuple[int, ...]:
    # Heuristic for preferring newer installs and bin64 over bin, not a
    # strict Quartus version parser; unrelated digits in paths also count.
    nums = [int(n) for n in re.findall(r"\d+", str(path))]
    return tuple(nums) if nums else (0,)


class ConnectionPanel(QGroupBox):
    """Transport parameters, connect/disconnect, and optional bitfile for hw_server or FTDI."""

    connect_requested = Signal()
    disconnect_requested = Signal()
    connect_cancel_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Connection", parent)
        self._connected = False
        self._scan_thread: QThread | None = None
        self._scan_worker: TargetScanWorker | None = None

        self._backend = QComboBox()
        self._backend.addItem("AMD/Xilinx hw_server", "hw_server")
        self._backend.addItem("OpenOCD", "openocd")
        self._backend.addItem("OpenOCD (SWD probe)", "openocd_swd")
        self._backend.addItem("Intel Quartus JTAG", "usb_blaster")
        self._backend.addItem("FTDI (direct JTAG)", "ftdi")

        self._host = QLineEdit()
        self._host.setPlaceholderText("127.0.0.1")

        self._port = QSpinBox()
        self._port.setRange(1, 65535)
        self._port.setValue(6666)

        self._tap = QComboBox()
        self._tap.setEditable(True)
        self._tap.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._tap.lineEdit().setPlaceholderText(
            "xc7a100t.tap, FPGA target, or 'auto' (OpenOCD picks the first tap)"
        )
        self._scan_targets_btn = QPushButton("Scan")
        self._scan_targets_btn.setToolTip(
            "List JTAG targets (hw_server/XSDB), tap names (OpenOCD 'jtag names') "
            "or mem_ap targets (OpenOCD with an SWD probe)."
        )
        self._scan_targets_btn.clicked.connect(self._scan_targets)

        tap_row = QWidget()
        tl = QHBoxLayout(tap_row)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.addWidget(self._tap, stretch=1)
        tl.addWidget(self._scan_targets_btn)

        self._ir = QComboBox()
        self._ir.addItem("AMD/Xilinx 7-series", "xilinx7")
        self._ir.addItem("UltraScale+", "ultrascale")
        self._ir.addItem("Gowin", "gowin")
        self._ir.addItem("Microchip PolarFire", "polarfire")
        self._ir.addItem("Lattice ECP5", "ecp5")
        self._ir.addItem("Auto from IDCODE (FTDI)", "auto")
        self._ir.currentIndexChanged.connect(self._refresh_burst_enabled)

        self._burst_path = QComboBox()
        self._burst_path.addItem("Single chain (default)", "single_chain")
        self._burst_path.addItem("Two chain (legacy USER2)", "two_chain")
        self._burst_path.addItem("None (register window)", "none")
        self._burst_path.setToolTip(
            "The bitstream's burst readout path. Single chain matches the default "
            "SINGLE_CHAIN_BURST=1 build; two chain is for SINGLE_CHAIN_BURST=0 "
            "builds with the USER2 burst chain; none is for builds with no burst "
            "path, read through the slower register window. A burst that fails is "
            "reported, not read around. OpenOCD reads by burst for PolarFire only; "
            "FTDI follows the detected family (none for Gowin).",
        )

        self._hardware = QLineEdit()
        self._hardware.setPlaceholderText("auto or <board name> [USB-N]")
        self._hardware.setToolTip(
            "Quartus: hardware name, typically like '<board name> [USB-N]'. "
            "FTDI: adapter channel description (e.g. 'Embedded FlashPro5 A') or "
            "serial. Leave empty to auto-select when exactly one cable is present.",
        )

        self._quartus_stp = QLineEdit()
        self._quartus_stp.setPlaceholderText("quartus_stp from PATH")
        self._quartus_stp.setToolTip(
            "Optional path to quartus_stp.exe when Quartus is not on PATH.",
        )
        self._browse_quartus = QPushButton("Browse...")
        self._browse_quartus.clicked.connect(self._browse_quartus_stp)

        quartus_row = QWidget()
        ql = QHBoxLayout(quartus_row)
        ql.setContentsMargins(0, 0, 0, 0)
        ql.addWidget(self._quartus_stp, stretch=1)
        ql.addWidget(self._browse_quartus)
        self._quartus_row = quartus_row

        self._program_on_connect = QCheckBox("Program on connect")
        self._program_on_connect.setChecked(ConnectionSettings().program_on_connect)
        self._program_on_connect.setToolTip(
            "When checked, Connect programs the bitstream below: hw_server runs "
            "XSDB fpga -file, FTDI configures an AMD/Xilinx 7-series FPGA (.bit/.bin) "
            "or a Gowin GW1NR-9C's SRAM (.fs) over JTAG. "
            "Uncheck to attach over JTAG only (FPGA must already hold the right image, "
            "and captures will reflect whatever image is already loaded)."
        )
        self._program_on_connect.stateChanged.connect(lambda _s: self._refresh_timeout_row_state())

        self._program = QLineEdit()
        self._program.setPlaceholderText(
            "Path to .bit / .fs (required if program on connect is checked)"
        )
        self._program.setToolTip(
            "Bitstream used when “Program on connect” is checked. "
            "You can keep a path here and uncheck the box to reconnect without reprogramming."
        )
        self._program.textChanged.connect(self._refresh_timeout_row_state)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_bitfile)

        prog_row = QWidget()
        pl = QHBoxLayout(prog_row)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addWidget(self._program, stretch=1)
        pl.addWidget(browse)

        self._status = QLabel("Disconnected")
        self._status.setWordWrap(True)

        self._connect_btn = QPushButton("Connect")
        self._connect_btn.clicked.connect(self._on_connect_clicked)
        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setVisible(False)
        self._cancel_btn.setToolTip(
            "Stop this connect attempt. Closes the transport; if the server hung, "
            "TCP/JTAG may take a moment to unwind before you try again.",
        )
        self._cancel_btn.clicked.connect(self.connect_cancel_requested.emit)
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.clicked.connect(self.disconnect_requested.emit)
        self._disconnect_btn.setEnabled(False)

        self._tcp_timeout = QSpinBox()
        self._tcp_timeout.setRange(3, 600)
        self._tcp_timeout.setValue(60)
        self._tcp_timeout.setSuffix(" s")
        self._tcp_timeout.setToolTip(
            "OpenOCD: TCP connect timeout. For hw_server, use Cancel if XSDB hangs.",
        )
        self._hw_ready = QSpinBox()
        self._hw_ready.setRange(5, 600)
        self._hw_ready.setValue(60)
        self._hw_ready.setSuffix(" s")
        self._hw_ready.setToolTip(
            "After programming a .bit, maximum wait for the FPGA to answer on JTAG.",
        )
        self._post_program_ms = QSpinBox()
        self._post_program_ms.setRange(0, 3000)
        self._post_program_ms.setValue(200)
        self._post_program_ms.setSuffix(" ms")
        self._post_program_ms.setToolTip(
            "Tcl wait after fpga -file before probing for readiness. Lower speeds up connect "
            "if your bitstream comes up quickly; raise if connect fails right after program.",
        )
        self._ready_poll_ms = QSpinBox()
        self._ready_poll_ms.setRange(5, 500)
        self._ready_poll_ms.setValue(20)
        self._ready_poll_ms.setSuffix(" ms")
        self._ready_poll_ms.setToolTip(
            "Delay between JTAG reads while waiting for a non-zero probe. Lower is snappier.",
        )

        btn_row = QWidget()
        bl = QHBoxLayout(btn_row)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(self._connect_btn)
        bl.addWidget(self._cancel_btn)
        bl.addWidget(self._disconnect_btn)
        bl.addStretch(1)

        form = QFormLayout()
        form.addRow("Backend", self._backend)
        form.addRow("Host", self._host)
        form.addRow("Port", self._port)
        form.addRow("TAP / target", tap_row)
        form.addRow("IR table", self._ir)
        form.addRow("Burst readout", self._burst_path)
        self._hardware_label = QLabel("Quartus hardware")
        self._quartus_stp_label = QLabel("quartus_stp")
        self._tcp_timeout_label = QLabel("Connect timeout")
        form.addRow(self._hardware_label, self._hardware)
        form.addRow(self._quartus_stp_label, quartus_row)
        form.addRow("", self._program_on_connect)
        form.addRow("Bitfile path", prog_row)
        form.addRow(self._tcp_timeout_label, self._tcp_timeout)
        form.addRow("HW ready timeout", self._hw_ready)
        form.addRow("Post-program delay", self._post_program_ms)
        form.addRow("Ready poll interval", self._ready_poll_ms)

        grid = QGridLayout(self)
        grid.addLayout(form, 0, 0)
        grid.addWidget(self._status, 1, 0)
        grid.addWidget(btn_row, 2, 0)

        self._backend.currentIndexChanged.connect(self._on_backend_changed)
        self._on_backend_changed()

    def _backend_supports_scan(self) -> bool:
        return self._backend.currentData() in ("hw_server", "openocd", "openocd_swd")

    def _burst_path_applies(self) -> bool:
        """OpenOCD reads by burst only with the PolarFire preset, and never
        over SWD."""
        if self._backend.currentData() == "openocd_swd":
            return False
        if self._backend.currentData() == "openocd":
            return self._ir.currentData() == "polarfire"
        return True

    def _refresh_burst_enabled(self) -> None:
        self._burst_path.setEnabled(not self._connected and self._burst_path_applies())

    def _apply_backend_state(self, editable: bool) -> None:
        backend = self._backend.currentData()
        is_hw = backend == "hw_server"
        is_usb = backend == "usb_blaster"
        is_ftdi = backend == "ftdi"
        local = is_usb or is_ftdi
        self._set_quartus_rows_visible(is_usb, hardware=local)
        self._hardware_label.setText("FTDI adapter" if is_ftdi else "Quartus hardware")
        self._set_tcp_timeout_row_visible(not local)
        self._host.setEnabled(editable and not local)
        self._port.setEnabled(editable and not local)
        self._tap.setEnabled(editable and not is_ftdi)
        self._ir.setEnabled(editable and not is_usb and backend != "openocd_swd")
        self._burst_path.setEnabled(editable and self._burst_path_applies())
        self._hardware.setEnabled(editable and local)
        self._quartus_stp.setEnabled(editable and is_usb)
        self._quartus_row.setEnabled(editable and is_usb)
        self._tcp_timeout.setEnabled(editable and not local)
        self._program_on_connect.setEnabled(editable and (is_hw or is_ftdi))
        self._program.setEnabled(editable and (is_hw or is_ftdi))
        self._scan_targets_btn.setEnabled(editable and self._backend_supports_scan())

    def _on_backend_changed(self) -> None:
        backend = self._backend.currentData()
        if backend == "ftdi":
            auto = self._ir.findData("auto")
            if auto >= 0:
                self._ir.setCurrentIndex(auto)
        elif self._ir.currentData() == "auto":
            self._ir.setCurrentIndex(self._ir.findData("xilinx7"))
        self._apply_backend_state(not self._connected)
        if backend == "usb_blaster" and self._tap_text() in QUARTUS_AUTO_DEVICE_TAPS:
            self._set_tap_text("auto")
        if backend == "openocd_swd" and openocd_swd_auto_target(self._tap_text()):
            self._set_tap_text("auto")
        self._refresh_timeout_row_state()

    def _set_quartus_rows_visible(self, visible: bool, *, hardware: bool | None = None) -> None:
        hardware = visible if hardware is None else hardware
        self._hardware_label.setVisible(hardware)
        self._hardware.setVisible(hardware)
        self._quartus_stp_label.setVisible(visible)
        self._quartus_row.setVisible(visible)

    def _set_tcp_timeout_row_visible(self, visible: bool) -> None:
        self._tcp_timeout_label.setVisible(visible)
        self._tcp_timeout.setVisible(visible)

    def _scan_targets(self) -> None:
        if self._scan_thread is not None:
            return  # cleared by _on_scan_thread_finished
        backend = self._backend.currentData()
        if not self._backend_supports_scan():
            QMessageBox.information(
                self,
                "Scan targets",
                "Scanning is available for the hw_server and OpenOCD backends.",
            )
            return
        host = self._host.text().strip() or "127.0.0.1"
        port = int(self._port.value())
        if backend == "hw_server" and port == 6666:
            port = 3121
        kind = {"hw_server": "JTAG targets", "openocd": "JTAG taps"}.get(backend, "SWD targets")
        self._status.setText(f"Scanning {kind} on {host}:{port}...")
        self._scan_targets_btn.setEnabled(False)
        thread = QThread()
        worker = TargetScanWorker(
            host=host,
            port=port,
            timeout_sec=float(self._tcp_timeout.value()),
            backend=backend,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_scan_targets_finished)
        worker.failed.connect(self._on_scan_targets_failed)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._on_scan_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._scan_thread = thread
        self._scan_worker = worker
        if not start_thread(thread):
            self._on_scan_thread_finished()
            self._on_scan_targets_failed("could not start the scan thread")

    def _tap_text(self) -> str:
        return self._tap.currentText().strip()

    def _set_tap_text(self, text: str) -> None:
        idx = self._tap.findText(text)
        if idx >= 0:
            self._tap.setCurrentIndex(idx)
        else:
            self._tap.setEditText(text)

    def _replace_scanned_targets(self, targets: list[str]) -> None:
        current = self._tap_text()
        self._tap.blockSignals(True)
        self._tap.clear()
        seen: set[str] = set()
        if current:
            self._tap.addItem(current)
            seen.add(current)
        for target in targets:
            target = target.strip()
            if target and target not in seen:
                self._tap.addItem(target)
                seen.add(target)
        if current:
            self._set_tap_text(current)
        elif targets:
            self._tap.setCurrentIndex(0)
        self._tap.blockSignals(False)

    def _on_scan_targets_finished(self, targets: object) -> None:
        target_list = [str(t) for t in targets] if isinstance(targets, list) else []
        if not target_list:
            self._status.setText("Scan complete: no taps/targets reported.")
            QMessageBox.information(
                self,
                "Scan targets",
                "The backend responded but reported no taps/targets.",
            )
            return
        self._replace_scanned_targets(target_list)
        self._tap.showPopup()
        self._status.setText(f"Scan complete: {len(target_list)} target(s) found.")

    def _on_scan_targets_failed(self, message: str) -> None:
        self._status.setText(f"Scan failed: {message}")
        QMessageBox.warning(self, "Scan targets failed", message)

    def _on_scan_thread_finished(self) -> None:
        # ``finished`` can come before the thread has run the worker's deferred
        # delete.  Dropping the worker here could then race that delete and
        # destroy it twice, so let the thread exit first.
        if self._scan_thread is not None:
            self._scan_thread.wait()
        self._scan_worker = None
        self._scan_thread = None
        self._scan_targets_btn.setEnabled(
            self._backend_supports_scan() and not self._connected
        )

    def _will_program_bitfile(self) -> bool:
        return (
            self._backend.currentData() == "hw_server"
            and self._program_on_connect.isChecked()
            and bool(self._program.text().strip())
        )

    def _refresh_timeout_row_state(self) -> None:
        en_prog = self._will_program_bitfile()
        self._hw_ready.setEnabled(en_prog)
        self._post_program_ms.setEnabled(en_prog)
        self._ready_poll_ms.setEnabled(en_prog)

    def _browse_bitfile(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select bitstream",
            "",
            "Bitstreams (*.bit *.bin *.fs);;All files (*.*)",
        )
        if path:
            self._program.setText(path)

    def _browse_quartus_stp(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select quartus_stp",
            self._quartus_stp_dialog_dir(),
            "Executables (quartus_stp*);;All files (*.*)",
        )
        if path:
            self._quartus_stp.setText(path)

    def _quartus_stp_dialog_dir(self) -> str:
        current = self._quartus_stp.text().strip()
        if current:
            parent = Path(current).expanduser().parent
            if parent.is_dir():
                return str(parent)
        for env_name in ("QUARTUS_ROOTDIR_OVERRIDE", "QUARTUS_ROOTDIR"):
            root = os.environ.get(env_name)
            if root:
                found = _find_quartus_stp_dir(Path(root))
                if found:
                    return found
        for root in (
            Path("C:/altera_pro"),
            Path("C:/intelFPGA_pro"),
            Path("C:/intelFPGA_lite"),
            Path("/opt/intelFPGA_pro"),
            Path("/opt/intelFPGA_lite"),
            Path("/opt/altera"),
        ):
            found = _find_quartus_stp_dir(root)
            if found:
                return found
        return ""

    def _on_connect_clicked(self) -> None:
        err = self._validate()
        if err:
            QMessageBox.warning(self, "Invalid connection", err)
            return
        self.connect_requested.emit()

    def request_connect(self) -> None:
        """Same as clicking Connect (runs validation, then emits ``connect_requested``)."""
        self._on_connect_clicked()

    def set_connect_in_progress(self, busy: bool) -> None:
        """While connecting: show Cancel; freeze Connect/Disconnect and timeout edits."""
        self._cancel_btn.setVisible(busy)
        self._tcp_timeout.setEnabled(not busy and self._backend.currentData() != "usb_blaster")
        en = not busy and self._refresh_hw_ready_enabled()
        self._hw_ready.setEnabled(en)
        self._post_program_ms.setEnabled(en)
        self._ready_poll_ms.setEnabled(en)
        if busy:
            self._connect_btn.setEnabled(False)
            self._disconnect_btn.setEnabled(False)
        else:
            self._connect_btn.setEnabled(not self._connected)
            self._disconnect_btn.setEnabled(self._connected)
            self._refresh_timeout_row_state()

    def _refresh_hw_ready_enabled(self) -> bool:
        return self._will_program_bitfile()

    def _validate(self) -> str | None:
        backend = self._backend.currentData()
        host = self._host.text().strip()
        if backend not in ("usb_blaster", "ftdi") and not host:
            return "Host must not be empty."
        tap = self._tap_text()
        if not tap and backend != "ftdi":
            return "TAP / target must not be empty."
        if backend == "usb_blaster":
            quartus = self._quartus_stp.text().strip()
            if quartus and not Path(quartus).is_file():
                return f"quartus_stp not found: {quartus}"
        if backend in ("hw_server", "ftdi"):
            if self._program_on_connect.isChecked():
                raw = self._program.text().strip()
                if not raw:
                    return "Program on connect is checked but the bitfile path is empty."
                if not Path(raw).is_file():
                    return f"Bitfile not found: {raw}"
        return None

    def connection_settings(self) -> ConnectionSettings:
        program_raw = self._program.text().strip()
        hardware_raw = self._hardware.text().strip()
        quartus_raw = self._quartus_stp.text().strip()
        return ConnectionSettings(
            backend=str(self._backend.currentData()),
            host=self._host.text().strip(),
            port=int(self._port.value()),
            tap=self._tap_text(),
            hardware=hardware_raw if hardware_raw else None,
            quartus_stp=quartus_raw if quartus_raw else None,
            program=program_raw if program_raw else None,
            program_on_connect=self._program_on_connect.isChecked(),
            ir_table=str(self._ir.currentData()),
            connect_timeout_sec=float(self._tcp_timeout.value()),
            hw_ready_timeout_sec=float(self._hw_ready.value()),
            hw_post_program_delay_ms=int(self._post_program_ms.value()),
            hw_ready_poll_interval_ms=int(self._ready_poll_ms.value()),
            burst_path=str(self._burst_path.currentData()),
        )

    def load_from_settings(self, conn: ConnectionSettings) -> None:
        idx = self._backend.findData(conn.backend)
        if idx >= 0:
            self._backend.setCurrentIndex(idx)
        self._host.setText(conn.host)
        self._port.setValue(conn.port)
        self._set_tap_text(conn.tap)
        self._hardware.setText(conn.hardware or "")
        self._quartus_stp.setText(conn.quartus_stp or "")
        ir_idx = self._ir.findData(conn.ir_table)
        if ir_idx >= 0:
            self._ir.setCurrentIndex(ir_idx)
        burst_idx = self._burst_path.findData(conn.burst_path)
        if burst_idx >= 0:
            self._burst_path.setCurrentIndex(burst_idx)
        self._program.setText(conn.program or "")
        self._program_on_connect.setChecked(conn.program_on_connect)
        self._tcp_timeout.setValue(int(max(3, min(600, round(conn.connect_timeout_sec)))))
        self._hw_ready.setValue(int(max(5, min(600, round(conn.hw_ready_timeout_sec)))))
        self._post_program_ms.setValue(
            int(max(0, min(3000, round(conn.hw_post_program_delay_ms))))
        )
        self._ready_poll_ms.setValue(
            int(max(5, min(500, round(conn.hw_ready_poll_interval_ms))))
        )
        # Changing the backend can fire _on_backend_changed before the saved TAP
        # is loaded; run it again now so legacy TAP migration sees final fields.
        self._on_backend_changed()

    def set_connected(self, connected: bool, message: str | None = None) -> None:
        self._connected = connected
        self._connect_btn.setEnabled(not connected)
        self._disconnect_btn.setEnabled(connected)
        editable = not connected
        self._backend.setEnabled(editable)
        self._apply_backend_state(editable)
        hw_prog = editable and self._will_program_bitfile()
        self._hw_ready.setEnabled(hw_prog)
        self._post_program_ms.setEnabled(hw_prog)
        self._ready_poll_ms.setEnabled(hw_prog)
        if message is not None:
            self._status.setText(message)
        elif connected:
            self._status.setText("Connected.")
        else:
            self._status.setText("Disconnected")

    @property
    def is_connected(self) -> bool:
        return self._connected
