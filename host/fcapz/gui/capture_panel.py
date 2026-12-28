# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from typing import Any

from PySide6.QtCore import QSettings, QSignalBlocker, Signal

from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QWidget,
)

from ..analyzer import CaptureConfig, SequencerStage, TriggerConfig
from ..capture_profile import is_profile_path
from ..cli import _parse_probes
from ..probes import load_probe_file, probes_to_arg
from .collapsible_section import CollapsibleSection
from .settings import ProbeProfile

# Sequencer stage fields a profile may set, with the table widgets' ranges.
_SEQ_PROFILE_LIMITS = (
    ("cmp_a", 8),
    ("cmp_b", 8),
    ("combine", 3),
    ("next_state", 3),
    ("count", 0xFFFF),
)

# Pre/post + 1 must fit in usable depth; invalid pair → both spin boxes get a red outline.
# Keep background/text from the active theme so dark/light palettes stay readable.
_PREPOST_SPIN_INVALID_STYLE = "QSpinBox { border: 2px solid #e57373; border-radius: 3px; }"
_PREPOST_SPIN_NORMAL_STYLE = ""
# Spin box limits with no core connected.
_PREPOST_NO_CORE_MAX = 1_000_000
_CHANNEL_NO_CORE_MAX = 15

_TRIGGER_VALUE_RADIXES: tuple[tuple[str, int], ...] = (
    ("Hex", 16),
    ("Dec", 10),
    ("Oct", 8),
    ("Bin", 2),
)
_COMPARE_CAPS_LEGACY_FULL = 0x1FF
_COMPARE_CAP_DUAL = 1 << 16
_COMPARE_CAP_SCHEMA = 1 << 17


def _compare_mode_available(caps: int, mode: int) -> bool:
    return 0 <= mode <= 8 and bool(caps & (1 << mode))


def _dual_compare_available(caps: int) -> bool:
    return not (caps & _COMPARE_CAP_SCHEMA) or bool(caps & _COMPARE_CAP_DUAL)


def _parse_trigger_value_text(text: str, base: int) -> int:
    s = text.strip().replace("_", "")
    if not s:
        raise ValueError("trigger value empty")
    if base == 16:
        s = s.removeprefix("0x").removeprefix("0X")
        return int(s, 16)
    if base == 10:
        return int(s, 10)
    if base == 8:
        s = s.removeprefix("0o").removeprefix("0O")
        return int(s, 8)
    if base == 2:
        s = s.removeprefix("0b").removeprefix("0B")
        return int(s, 2)
    return int(s, 0)


def _format_trigger_value_int(value: int, base: int) -> str:
    u = int(value)
    if base == 16:
        return hex(u)
    if base == 10:
        return str(u)
    if base == 8:
        return oct(u)
    if base == 2:
        return bin(u)
    return str(u)


def _preset_label(ent: Mapping[str, Any]) -> str:
    pre = ent.get("pretrigger", "?")
    post = ent.get("posttrigger", "?")
    mode = ent.get("trigger_mode", "?")
    return f"{pre}/{post} {mode}"


_SEQ_COL_CMP_A = 0
_SEQ_COL_CMP_B = 1
_SEQ_COL_COMBINE = 2
_SEQ_COL_NEXT = 3
_SEQ_COL_FINAL = 4
_SEQ_COL_COUNT = 5
_SEQ_COL_VAL_A = 6
_SEQ_COL_MASK_A = 7
_SEQ_COL_VAL_B = 8
_SEQ_COL_MASK_B = 9

_SEQ_HEADERS = (
    "cmp_a",
    "cmp_b",
    "combine",
    "next",
    "final",
    "count",
    "val_a",
    "mask_a",
    "val_b",
    "mask_b",
)


class CapturePanel(QGroupBox):
    """ELA capture parameters including optional hardware trigger sequencer stages."""

    ela_core_changed = Signal(int)
    #: Save the current form as the named capture profile.
    capture_profile_save_requested = Signal(str)
    #: Delete the named capture profile.
    capture_profile_delete_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("ELA capture", parent)
        self._hw_sample_w: int | None = None
        self._hw_depth: int | None = None
        self._hw_num_chan: int | None = None
        self._hw_trig_stages: int = 0
        self._hw_has_decimation: bool = True
        self._hw_has_ext_trigger: bool = True
        self._hw_has_dual_compare: bool = True
        self._hw_has_storage_qual: bool = True
        self._hw_probe_mux_w: int = 0
        self._hw_num_segments: int = 1
        self._hw_rle_w: int = 0
        self._hw_compare_caps: int = _COMPARE_CAPS_LEGACY_FULL
        self._ui_busy: bool = False
        self._did_apply_first_connect_prepost_defaults: bool = False

        self._hw_label = QLabel(
            "Connect first (toolbar or Connection panel). "
            "Then sample width and depth load from hardware and the capture buttons unlock.",
        )
        self._hw_label.setWordWrap(True)

        self._ela_core = QComboBox()
        self._ela_core.addItem("core 0", 0)
        self._ela_core.setEnabled(False)
        self._ela_core.setToolTip("Detected ELA core behind the USER-chain manager.")
        self._ela_core.currentIndexChanged.connect(self._on_ela_core_changed)

        self._profiles: dict[str, ProbeProfile] = {}

        self._profile_pick = QComboBox()
        self._profile_pick.addItem("— Probe profile —", None)
        self._profile_pick.currentIndexChanged.connect(self._on_profile_picked)

        self._preset = QComboBox()
        self._preset.addItem("— Trigger preset (from history) —", None)
        self._preset.currentIndexChanged.connect(self._on_preset_picked)

        self._capture_profiles: dict[str, dict[str, Any]] = {}
        self._cap_profile_pick = QComboBox()
        self._cap_profile_pick.addItem("— Capture profile —", None)
        self._cap_profile_pick.setToolTip(
            "Saved capture setups (gui.toml [capture_profiles]): trigger, "
            "sequencer, pre/post-trigger, advanced options and probes. "
            "Shared with `fcapz --capture-profile NAME`."
        )
        self._cap_profile_pick.currentIndexChanged.connect(self._on_cap_profile_picked)
        self._btn_cap_profile_save = QPushButton("Save…")
        self._btn_cap_profile_save.setToolTip("Save the current capture settings as a profile")
        self._btn_cap_profile_save.clicked.connect(self._on_cap_profile_save_clicked)
        self._btn_cap_profile_delete = QPushButton("Delete")
        self._btn_cap_profile_delete.setToolTip("Delete the selected capture profile")
        self._btn_cap_profile_delete.setEnabled(False)
        self._btn_cap_profile_delete.clicked.connect(self._on_cap_profile_delete_clicked)

        self._pre = QSpinBox()
        self._pre.setRange(0, _PREPOST_NO_CORE_MAX)
        self._pre.setValue(8)
        self._post = QSpinBox()
        self._post.setRange(0, _PREPOST_NO_CORE_MAX)
        self._post.setValue(16)
        self._pre.valueChanged.connect(self._on_pre_post_changed)
        self._post.valueChanged.connect(self._on_pre_post_changed)

        self._btn_pre_max = QPushButton("Max")
        self._btn_pre_max.setToolTip(
            "Set pre-trigger as high as allowed for the current post-trigger and usable depth "
            "(pre + post + 1 ≤ depth per segment).",
        )
        self._btn_pre_max.setMaximumWidth(52)
        self._btn_pre_max.clicked.connect(self._on_pre_max_clicked)
        self._btn_post_max = QPushButton("Max")
        self._btn_post_max.setToolTip(
            "Set post-trigger as high as allowed for the current pre-trigger and usable depth.",
        )
        self._btn_post_max.setMaximumWidth(52)
        self._btn_post_max.clicked.connect(self._on_post_max_clicked)

        row_pre = QWidget()
        lay_pre = QHBoxLayout(row_pre)
        lay_pre.setContentsMargins(0, 0, 0, 0)
        lay_pre.setSpacing(6)
        lay_pre.addWidget(self._pre, 1)
        lay_pre.addWidget(self._btn_pre_max, 0)

        row_post = QWidget()
        lay_post = QHBoxLayout(row_post)
        lay_post.setContentsMargins(0, 0, 0, 0)
        lay_post.setSpacing(6)
        lay_post.addWidget(self._post, 1)
        lay_post.addWidget(self._btn_post_max, 0)

        self._trig_mode = QComboBox()
        for m in ("value_match", "edge_detect", "both"):
            self._trig_mode.addItem(m)
        self._trig_val = QLineEdit("0")
        self._trig_val.setObjectName("fcapz_capture_trig_val")
        self._trig_val_parse_base = 16
        trig_val_wrap = QWidget()
        trig_val_row = QHBoxLayout(trig_val_wrap)
        trig_val_row.setContentsMargins(0, 0, 0, 0)
        trig_val_row.addWidget(self._trig_val, 1)
        self._trig_val_radix = QComboBox()
        for label, base in _TRIGGER_VALUE_RADIXES:
            self._trig_val_radix.addItem(label, base)
        self._trig_val_radix.setCurrentIndex(0)
        self._trig_val_radix.setObjectName("fcapz_capture_trig_val_radix")
        self._trig_val_radix.setToolTip(
            "Radix for the trigger value field (value_match / edge_detect / both).",
        )
        trig_val_row.addWidget(self._trig_val_radix, 0)
        self._trig_val_radix.currentIndexChanged.connect(self._on_trig_val_radix_changed)

        self._trig_mask = QLineEdit("0xFF")

        self._clock_hz = QSpinBox()
        self._clock_hz.setRange(1, 2_000_000_000)
        self._clock_hz.setValue(100_000_000)

        self._channel = QSpinBox()
        self._channel.setRange(0, _CHANNEL_NO_CORE_MAX)
        self._channel.setValue(0)

        self._decim = QSpinBox()
        self._decim.setObjectName("fcapz_capture_decim")
        self._decim.setRange(0, 0xFF_FFFF)  # DECIM is 24 bits
        self._decim.setValue(0)

        self._probe_sel = QSpinBox()
        self._probe_sel.setRange(0, 1023)
        self._probe_sel.setValue(0)

        self._ext_trig = QComboBox()
        self._ext_trig.setObjectName("fcapz_capture_ext_trig")
        for m in ("disabled", "or", "and"):
            self._ext_trig.addItem(m)

        self._stor_mode = QSpinBox()
        self._stor_mode.setObjectName("fcapz_capture_stor_mode")
        self._stor_mode.setRange(0, 2)
        self._stor_val = QLineEdit("0")
        self._stor_mask = QLineEdit("0")

        self._trig_holdoff = QSpinBox()
        self._trig_holdoff.setObjectName("fcapz_capture_trig_holdoff")
        self._trig_holdoff.setRange(0, 65535)
        self._trig_holdoff.setValue(0)

        self._trig_delay = QSpinBox()
        self._trig_delay.setRange(0, 65535)
        self._trig_delay.setValue(0)

        self._rle = QCheckBox("Store runs of a repeated sample once")
        self._rle.setObjectName("fcapz_capture_rle")
        self._post_clocks = QSpinBox()
        self._post_clocks.setObjectName("fcapz_capture_post_clocks")
        self._post_clocks.setRange(0, 2_147_483_647)
        self._post_clocks.setValue(0)
        self._post_clocks.setSpecialValueText("off")
        self._post_clocks.setToolTip(
            "Run-length capture: also end the post-trigger window this many "
            "sample clocks after the trigger, if the post-trigger entries have "
            "not ended it first. 0 = off.",
        )
        self._rle.toggled.connect(self._sync_post_clocks_enabled)
        self._sync_post_clocks_enabled()

        self._probes = QLineEdit()
        self._probes.setPlaceholderText("name:width:lsb,... (optional)")
        self._probe_layout_id: int | None = None
        self._probes.textChanged.connect(self._clear_probe_layout_id)
        self._btn_load_probes = QPushButton("Load .prob")
        self._btn_load_probes.clicked.connect(self._on_load_probe_file)
        row_probes = QHBoxLayout()
        row_probes.addWidget(self._probes, 1)
        row_probes.addWidget(self._btn_load_probes)

        self._timeout = QLineEdit("10.0")

        self._seq_status = QLabel(
            "Connect to see hardware trigger sequencer depth (FEATURES[3:0]).",
        )
        self._seq_status.setWordWrap(True)
        self._seq_enable = QCheckBox("Use trigger sequencer")
        self._seq_enable.setObjectName("fcapz_capture_seq_enable")
        self._seq_enable.toggled.connect(self._on_seq_enable_toggled)
        self._btn_seq_add = QPushButton("Add stage")
        self._btn_seq_add.clicked.connect(self._seq_add_row)
        self._btn_seq_remove = QPushButton("Remove stage")
        self._btn_seq_remove.clicked.connect(self._seq_remove_row)
        row_seq_btns = QHBoxLayout()
        row_seq_btns.addWidget(self._seq_enable)
        row_seq_btns.addWidget(self._btn_seq_add)
        row_seq_btns.addWidget(self._btn_seq_remove)
        row_seq_btns.addStretch(1)

        self._seq_table = QTableWidget(0, len(_SEQ_HEADERS))
        self._seq_table.setObjectName("fcapz_capture_seq_table")
        self._seq_table.setHorizontalHeaderLabels(list(_SEQ_HEADERS))
        self._seq_table.verticalHeader().setVisible(True)
        self._seq_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._seq_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._seq_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self._seq_table.horizontalHeader().setStretchLastSection(True)
        self._seq_table.setMinimumHeight(96)

        self._btn_cfg = QPushButton("Configure")
        self._btn_cfg.setToolTip("Write capture and trigger registers from this panel.")
        self._btn_arm = QPushButton("Arm")
        self._btn_arm.setToolTip(
            "Normal capture: use the selected trigger, arm, wait until it fires, then read back. "
            "Use Auto re-arm on the toolbar (beside Stop) to repeat.",
        )
        self._btn_cap = QPushButton("Trigger Immediate")
        self._btn_cap.setToolTip(
            "Immediate trigger: force capture as soon as the pre-trigger buffer is ready "
            "(always-true compare), then read back. "
            "Use Auto re-arm on the toolbar (beside Stop) to repeat.",
        )
        self._btn_stop = QPushButton("Stop")
        self._btn_stop.setEnabled(False)

        for b in (
            self._btn_cfg,
            self._btn_arm,
            self._btn_cap,
            self._btn_stop,
        ):
            b.setEnabled(False)

        row_btns = QHBoxLayout()
        row_btns.addWidget(self._btn_cfg)
        row_btns.addWidget(self._btn_arm)
        row_btns.addWidget(self._btn_cap)
        row_btns.addWidget(self._btn_stop)
        row_btns.addStretch(1)

        form_main = QFormLayout()
        form_main.addRow(self._hw_label)
        form_main.addRow("ELA core", self._ela_core)
        form_main.addRow("Probe profile", self._profile_pick)
        form_main.addRow("Trigger preset", self._preset)
        row_cap_profile = QHBoxLayout()
        row_cap_profile.addWidget(self._cap_profile_pick, 1)
        row_cap_profile.addWidget(self._btn_cap_profile_save)
        row_cap_profile.addWidget(self._btn_cap_profile_delete)
        form_main.addRow("Capture profile", row_cap_profile)
        form_main.addRow("Pre-trigger samples", row_pre)
        form_main.addRow("Post-trigger samples", row_post)
        form_main.addRow("Trigger mode", self._trig_mode)
        form_main.addRow("Trigger value", trig_val_wrap)
        form_main.addRow("Trigger mask", self._trig_mask)
        form_main.addRow("Sample clock (Hz)", self._clock_hz)
        form_main.addRow("Channel", self._channel)
        form_main.addRow("Capture timeout (s)", self._timeout)

        adv_body = QWidget()
        form_adv = QFormLayout(adv_body)
        form_adv.addRow("Decimation", self._decim)
        form_adv.addRow("Probe mux sel", self._probe_sel)
        form_adv.addRow("Ext trigger mode", self._ext_trig)
        form_adv.addRow("Storage qual mode", self._stor_mode)
        form_adv.addRow("Storage qual value", self._stor_val)
        form_adv.addRow("Storage qual mask", self._stor_mask)
        form_adv.addRow("Trigger holdoff", self._trig_holdoff)
        form_adv.addRow("Trigger delay", self._trig_delay)
        form_adv.addRow("Run-length capture", self._rle)
        form_adv.addRow("Post-trigger clock limit", self._post_clocks)
        form_adv.addRow("Probes", row_probes)
        self._adv_section = CollapsibleSection(
            "Advanced (decimation, mux, ext trig, storage qual, probes, …)",
            adv_body,
            start_open=False,
        )

        seq_body = QWidget()
        seq_lay = QGridLayout(seq_body)
        seq_lay.setContentsMargins(0, 0, 0, 0)
        seq_lay.addLayout(row_seq_btns, 0, 0)
        seq_lay.addWidget(self._seq_table, 1, 0)
        self._seq_section = CollapsibleSection(
            "Trigger sequencer table",
            seq_body,
            start_open=False,
        )

        grid = QGridLayout(self)
        grid.addLayout(form_main, 0, 0)
        grid.addWidget(self._adv_section, 1, 0)
        grid.addWidget(self._seq_status, 2, 0)
        grid.addWidget(self._seq_section, 3, 0)
        grid.addLayout(row_btns, 4, 0)

        self._refresh_seq_ui_state()
        self._apply_hw_feature_availability()
        self._refresh_pre_post_validity()

    def _clear_probe_layout_id(self) -> None:
        self._probe_layout_id = None

    def _on_load_probe_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            "Load probe sidecar",
            "",
            "Probe sidecar (*.prob);;JSON files (*.json);;All files (*)",
        )
        if not path:
            return
        try:
            probe_file = load_probe_file(path)
        except ValueError as exc:
            QMessageBox.warning(self, "Load .prob", str(exc))
            return
        self._probes.setText(probes_to_arg(probe_file.probes))
        self._probe_layout_id = probe_file.layout_id
        if probe_file.sample_clock_hz is not None:
            self._clock_hz.setValue(int(probe_file.sample_clock_hz))

    def clear_hw(self) -> None:
        self._hw_sample_w = None
        self._hw_depth = None
        self._hw_num_chan = None
        self._hw_trig_stages = 0
        self._hw_has_decimation = True
        self._hw_has_ext_trigger = True
        self._hw_has_storage_qual = True
        self._hw_probe_mux_w = 0
        self._hw_num_segments = 1
        self._hw_rle_w = 0
        self._hw_compare_caps = _COMPARE_CAPS_LEGACY_FULL
        self._hw_has_dual_compare = True
        self._channel.setMaximum(_CHANNEL_NO_CORE_MAX)
        self._ui_busy = False
        self.set_managed_ela_slots([], current=0)
        self._btn_stop.setEnabled(False)
        self._hw_label.setText(
            "Connect first (toolbar or Connection panel). "
            "Then sample width and depth load from hardware and the capture buttons unlock.",
        )
        with QSignalBlocker(self._seq_enable):
            self._seq_enable.setChecked(False)
        self._seq_table.setRowCount(0)
        self._refresh_seq_ui_state()
        self._apply_hw_feature_availability()
        self._refresh_pre_post_validity()

    def _pre_post_depth_limit(self) -> int | None:
        """Max samples in one run: ``pre + post + 1`` must be ≤ this (per segment if segmented)."""
        if self._hw_depth is None:
            return None
        d = max(1, int(self._hw_depth))
        nseg = max(1, int(self._hw_num_segments))
        return max(1, d // nseg)

    def _pre_post_pair_valid(self) -> bool:
        lim = self._pre_post_depth_limit()
        if lim is None:
            return True
        return self._pre.value() + self._post.value() + 1 <= lim

    def _sync_main_capture_buttons(self) -> None:
        hw_ok = self._hw_sample_w is not None
        pair_ok = self._pre_post_pair_valid()
        en = not self._ui_busy and hw_ok and pair_ok
        self._btn_cfg.setEnabled(en)
        self._btn_arm.setEnabled(en)
        self._btn_cap.setEnabled(en)

    def _refresh_pre_post_validity(self) -> None:
        lim = self._pre_post_depth_limit()
        if lim is None:
            # No core: drop the last core's limits.
            with QSignalBlocker(self._pre):
                self._pre.setMaximum(_PREPOST_NO_CORE_MAX)
            with QSignalBlocker(self._post):
                self._post.setMaximum(_PREPOST_NO_CORE_MAX)
            self._pre.setStyleSheet(_PREPOST_SPIN_NORMAL_STYLE)
            self._post.setStyleSheet(_PREPOST_SPIN_NORMAL_STYLE)
            self._btn_pre_max.setEnabled(False)
            self._btn_post_max.setEnabled(False)
            self._sync_main_capture_buttons()
            return
        cap = max(0, lim - 1)
        with QSignalBlocker(self._pre):
            self._pre.setMaximum(cap)
        with QSignalBlocker(self._post):
            self._post.setMaximum(cap)
        ok = self._pre_post_pair_valid()
        st = _PREPOST_SPIN_NORMAL_STYLE if ok else _PREPOST_SPIN_INVALID_STYLE
        self._pre.setStyleSheet(st)
        self._post.setStyleSheet(st)
        self._btn_pre_max.setEnabled(True)
        self._btn_post_max.setEnabled(True)
        self._sync_main_capture_buttons()

    def _on_pre_post_changed(self, _v: int) -> None:
        self._refresh_pre_post_validity()

    def _on_pre_max_clicked(self) -> None:
        lim = self._pre_post_depth_limit()
        if lim is None:
            return
        post = int(self._post.value())
        new_pre = max(0, lim - 1 - post)
        with QSignalBlocker(self._pre):
            self._pre.setValue(new_pre)
        self._refresh_pre_post_validity()

    def _on_post_max_clicked(self) -> None:
        lim = self._pre_post_depth_limit()
        if lim is None:
            return
        pre = int(self._pre.value())
        new_post = max(0, lim - 1 - pre)
        with QSignalBlocker(self._post):
            self._post.setValue(new_post)
        self._refresh_pre_post_validity()

    def _apply_hw_feature_availability(self) -> None:
        """Enable/disable advanced fields from :meth:`fcapz.analyzer.Analyzer.probe` flags."""
        connected = self._hw_sample_w is not None
        if not connected:
            self._decim.setEnabled(True)
            self._decim.setToolTip("")
            self._ext_trig.setEnabled(True)
            self._ext_trig.setToolTip("")
            self._stor_mode.setEnabled(True)
            self._stor_val.setEnabled(True)
            self._stor_mask.setEnabled(True)
            self._stor_mode.setToolTip("")
            self._stor_val.setToolTip("")
            self._stor_mask.setToolTip("")
            self._rle.setEnabled(True)
            self._rle.setToolTip("")
            self._sync_post_clocks_enabled()
            with QSignalBlocker(self._probe_sel):
                self._probe_sel.setMaximum(1023)
            self._probe_sel.setEnabled(True)
            self._probe_sel.setToolTip("")
            return

        if self._hw_has_decimation:
            self._decim.setEnabled(True)
            self._decim.setToolTip("")
        else:
            self._decim.setValue(0)
            self._decim.setEnabled(False)
            self._decim.setToolTip(
                "This ELA build has no decimation (FEATURES bit 5). "
                "Rebuild with DECIM_EN to enable it.",
            )

        if self._hw_has_ext_trigger:
            self._ext_trig.setEnabled(True)
            self._ext_trig.setToolTip("")
        else:
            with QSignalBlocker(self._ext_trig):
                if self._ext_trig.currentText() != "disabled":
                    self._ext_trig.setCurrentIndex(0)
            self._ext_trig.setEnabled(False)
            self._ext_trig.setToolTip(
                "External trigger is not in this bitstream (FEATURES bit 6).",
            )

        if self._hw_has_storage_qual:
            self._stor_mode.setEnabled(True)
            self._stor_val.setEnabled(True)
            self._stor_mask.setEnabled(True)
            self._stor_mode.setToolTip("")
            self._stor_val.setToolTip("")
            self._stor_mask.setToolTip("")
        else:
            self._stor_mode.setValue(0)
            self._stor_mode.setEnabled(False)
            self._stor_val.setEnabled(False)
            self._stor_mask.setEnabled(False)
            tip = (
                "Storage qualification was compiled out (FEATURES bit 4). "
                "Rebuild with STOR_QUAL to enable it."
            )
            self._stor_mode.setToolTip(tip)
            self._stor_val.setToolTip(tip)
            self._stor_mask.setToolTip(tip)

        if self._hw_rle_w:
            self._rle.setEnabled(True)
            self._rle.setToolTip(
                "Each stored entry is a sample and how many sample clocks it held "
                f"(up to {1 << self._hw_rle_w}). Pre/post-trigger lengths count "
                "entries. Not with decimation or storage qualification.",
            )
        else:
            with QSignalBlocker(self._rle):
                self._rle.setChecked(False)
            self._rle.setEnabled(False)
            self._rle.setToolTip("This ELA build has no run-length capture (RLE_W=0).")
        self._sync_post_clocks_enabled()

        sw = max(1, int(self._hw_sample_w))
        pmw = int(self._hw_probe_mux_w)
        n_slices = max(1, pmw // sw) if pmw > sw else 1
        if n_slices <= 1:
            with QSignalBlocker(self._probe_sel):
                self._probe_sel.setValue(0)
                self._probe_sel.setMaximum(0)
            self._probe_sel.setEnabled(False)
            self._probe_sel.setToolTip(
                "Only one probe mux slice (mux width ≤ sample width). Index is fixed at 0.",
            )
        else:
            max_ix = n_slices - 1
            with QSignalBlocker(self._probe_sel):
                if self._probe_sel.value() > max_ix:
                    self._probe_sel.setValue(max_ix)
                self._probe_sel.setMaximum(max_ix)
            self._probe_sel.setEnabled(True)
            self._probe_sel.setToolTip(
                f"Probe mux slice 0..{max_ix} ({pmw}-bit mux, {sw}-bit samples).",
            )

    def set_probe_profiles(self, profiles: Mapping[str, ProbeProfile]) -> None:
        self._profiles = dict(profiles)
        with QSignalBlocker(self._profile_pick):
            self._profile_pick.clear()
            self._profile_pick.addItem("— Probe profile —", None)
            for name in sorted(self._profiles):
                self._profile_pick.addItem(name, name)
            self._profile_pick.setCurrentIndex(0)

    def set_capture_profiles(
        self, profiles: Mapping[str, Mapping[str, Any]], *, select: str | None = None
    ) -> None:
        """List the saved capture profiles; *select* one without applying it."""
        self._capture_profiles = {name: dict(body) for name, body in profiles.items()}
        with QSignalBlocker(self._cap_profile_pick):
            self._cap_profile_pick.clear()
            self._cap_profile_pick.addItem("— Capture profile —", None)
            for name in sorted(self._capture_profiles):
                self._cap_profile_pick.addItem(name, name)
            idx = self._cap_profile_pick.findData(select) if select else 0
            self._cap_profile_pick.setCurrentIndex(max(idx, 0))
        self._btn_cap_profile_delete.setEnabled(self.selected_capture_profile() is not None)

    def selected_capture_profile(self) -> str | None:
        name = self._cap_profile_pick.currentData()
        return None if name is None else str(name)

    def capture_profile_problem(self, body: Mapping[str, Any]) -> str | None:
        """Why the form cannot hold *body* exactly for the connected core.

        The form's spin boxes clamp and the sequencer table keeps only the
        core's stages, so a profile is refused rather than loaded changed.
        """
        for key, spin in self._profile_spins():
            if key not in body:
                continue
            try:
                value = int(body[key])
            except (TypeError, ValueError):
                return f"{key} is not a number ({body[key]!r})"
            if not spin.minimum() <= value <= spin.maximum():
                return (
                    f"{key} = {value} is outside {spin.minimum()}..{spin.maximum()} "
                    "here"
                )
        if body.get("startup_arm"):
            return "it turns startup arm on, which the GUI does not set"
        if body.get("decimation") and not self._hw_has_decimation:
            return "it uses decimation, which the connected core does not have"
        ext = str(body.get("ext_trigger_mode", "disabled")).lower()
        if ext != "disabled" and not self._hw_has_ext_trigger:
            return "it uses the external trigger, which the connected core does not have"
        if body.get("stor_qual_mode") and not self._hw_has_storage_qual:
            return "it uses storage qualification, which the connected core does not have"
        if body.get("rle") and not self._rle.isEnabled():
            return "it uses run-length capture, which the connected core does not have"
        seq = body.get("trigger_sequence")
        if not isinstance(seq, list):
            return None
        if len(seq) > self._hw_trig_stages:
            return (
                f"its trigger sequence has {len(seq)} stage(s), and the connected "
                f"core takes {self._hw_trig_stages}"
            )
        for n, stage in enumerate(seq, 1):
            if not isinstance(stage, Mapping):
                return f"sequencer stage {n} is not a table"
            for key, top in _SEQ_PROFILE_LIMITS:
                if key not in stage:
                    continue
                try:
                    value = int(stage[key])
                except (TypeError, ValueError):
                    return f"sequencer stage {n} {key} is not a number"
                if not 0 <= value <= top:
                    return f"sequencer stage {n} {key} = {value} is outside 0..{top}"
        return None

    def _profile_spins(self) -> tuple[tuple[str, QSpinBox], ...]:
        return (
            ("pretrigger", self._pre),
            ("posttrigger", self._post),
            ("sample_clock_hz", self._clock_hz),
            ("channel", self._channel),
            ("decimation", self._decim),
            ("probe_sel", self._probe_sel),
            ("stor_qual_mode", self._stor_mode),
            ("trigger_holdoff", self._trig_holdoff),
            ("trigger_delay", self._trig_delay),
            ("post_clocks", self._post_clocks),
        )

    def apply_capture_profile(self, name: str) -> bool:
        """Fill the form from the named saved profile.

        Returns ``False``, leaving the form alone, if the profile is unknown
        or the form cannot hold it (:meth:`capture_profile_problem`).
        """
        body = self._capture_profiles.get(name)
        if body is None:
            return False
        problem = self.capture_profile_problem(body)
        if problem is not None:
            QMessageBox.warning(
                self, "Capture profile", f"Cannot load the profile {name!r}: {problem}."
            )
            return False
        self.apply_trigger_history_entry(body)
        return True

    def set_trigger_history(self, entries: list[dict[str, Any]]) -> None:
        with QSignalBlocker(self._preset):
            self._preset.clear()
            self._preset.addItem("— Trigger preset (from history) —", None)
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                label = _preset_label(ent)
                self._preset.addItem(label, ent)
            self._preset.setCurrentIndex(0)

    def apply_trigger_history_entry(self, entry: Mapping[str, Any]) -> None:
        """Fill the form from a ``trigger_history`` dict (partial / best-effort)."""
        try:
            pre = int(entry.get("pretrigger", 0))
            post = int(entry.get("posttrigger", 0))
            with QSignalBlocker(self._pre), QSignalBlocker(self._post):
                self._pre.setValue(pre)
                self._post.setValue(post)
        except (TypeError, ValueError):
            pass
        mode = str(entry.get("trigger_mode", "value_match"))
        idx = self._trig_mode.findText(mode)
        if idx >= 0:
            self._trig_mode.setCurrentIndex(idx)
        radix_raw = entry.get("trigger_value_radix")
        radix: int | None = None
        if radix_raw is not None:
            try:
                r = int(radix_raw)
                if r in (2, 8, 10, 16):
                    radix = r
            except (TypeError, ValueError):
                radix = None
        if radix is not None:
            ri = self._trig_val_radix.findData(radix)
            if ri >= 0:
                with QSignalBlocker(self._trig_val_radix):
                    self._trig_val_radix.setCurrentIndex(ri)
                self._trig_val_parse_base = radix
        if "trigger_value" in entry:
            try:
                v = int(entry["trigger_value"])
                base = int(self._trig_val_radix.currentData())
                self._trig_val.setText(_format_trigger_value_int(v, base))
            except (TypeError, ValueError):
                self._trig_val.setText(str(entry["trigger_value"]))
        if "trigger_mask" in entry:
            try:
                m = int(entry["trigger_mask"])
                self._trig_mask.setText(hex(m))
            except (TypeError, ValueError):
                self._trig_mask.setText(str(entry["trigger_mask"]))
        for key, spin, default in (
            ("sample_clock_hz", self._clock_hz, 100_000_000),
            ("channel", self._channel, 0),
            ("decimation", self._decim, 0),
            ("probe_sel", self._probe_sel, 0),
            ("stor_qual_mode", self._stor_mode, 0),
            ("trigger_holdoff", self._trig_holdoff, 0),
            ("trigger_delay", self._trig_delay, 0),
            ("post_clocks", self._post_clocks, 0),
        ):
            if key in entry:
                try:
                    spin.setValue(int(entry[key]))
                except (TypeError, ValueError):
                    spin.setValue(default)
        ext = entry.get("ext_trigger_mode", "disabled")
        if isinstance(ext, int):
            ext = {0: "disabled", 1: "or", 2: "and"}.get(ext, "disabled")
        ext_s = str(ext).lower()
        ei = self._ext_trig.findText(ext_s)
        if ei >= 0:
            self._ext_trig.setCurrentIndex(ei)
        if "stor_qual_value" in entry:
            try:
                self._stor_val.setText(str(int(entry["stor_qual_value"])))
            except (TypeError, ValueError):
                self._stor_val.setText(str(entry["stor_qual_value"]))
        if "stor_qual_mask" in entry:
            try:
                self._stor_mask.setText(hex(int(entry["stor_qual_mask"])))
            except (TypeError, ValueError):
                self._stor_mask.setText(str(entry["stor_qual_mask"]))
        if "probes" in entry and entry["probes"] is not None:
            self._probes.setText(str(entry["probes"]))
        if "rle" in entry:
            self._rle.setChecked(bool(entry["rle"]) and self._rle.isEnabled())
        if "trigger_sequence" in entry:
            self._apply_trigger_sequence_entry(entry["trigger_sequence"])
        # History can come from a different core. Programmatic edits bypass
        # disabled controls, so apply the same limits as a core switch.
        self._apply_hw_feature_availability()
        self._refresh_pre_post_validity()

    def _apply_trigger_sequence_entry(self, raw: Any) -> None:
        if self._hw_trig_stages <= 0:
            with QSignalBlocker(self._seq_enable):
                self._seq_enable.setChecked(False)
            self._seq_table.setRowCount(0)
            self._refresh_seq_ui_state()
            return
        if raw is None or raw == []:
            with QSignalBlocker(self._seq_enable):
                self._seq_enable.setChecked(False)
            self._seq_table.setRowCount(0)
            self._refresh_seq_ui_state()
            return
        if not isinstance(raw, list):
            return
        with QSignalBlocker(self._seq_enable):
            self._seq_enable.setChecked(True)
        self._seq_table.setRowCount(0)
        limit = self._hw_trig_stages
        for ent in raw[:limit]:
            if not isinstance(ent, Mapping):
                continue
            self._append_sequencer_row()
            self._fill_sequencer_row(self._seq_table.rowCount() - 1, ent)
        self._refresh_seq_ui_state()

    def _refresh_seq_ui_state(self) -> None:
        if self._hw_trig_stages <= 0:
            self._seq_status.setText(
                "Bitstream reports TRIG_STAGES=0 — hardware trigger sequencer is unavailable."
            )
            self._seq_section.setEnabled(False)
            return
        self._seq_section.setEnabled(True)
        self._seq_status.setText(
            f"Hardware supports up to {self._hw_trig_stages} sequencer stage(s) "
            "(next_state is 0–3 per register layout)."
        )
        use = self._seq_enable.isChecked()
        self._seq_table.setEnabled(use)
        n = self._seq_table.rowCount()
        self._btn_seq_add.setEnabled(use and n < self._hw_trig_stages)
        self._btn_seq_remove.setEnabled(use and n > 0)

    def _on_seq_enable_toggled(self, checked: bool) -> None:
        if checked and self._hw_trig_stages > 0 and self._seq_table.rowCount() == 0:
            self._append_sequencer_row()
        self._refresh_seq_ui_state()

    def _append_sequencer_row(self) -> None:
        row = self._seq_table.rowCount()
        self._seq_table.insertRow(row)
        ca = QSpinBox()
        ca.setRange(0, 8)
        cb = QSpinBox()
        cb.setRange(0, 8)
        comb = QComboBox()
        for label, val in (("A only", 0), ("B only", 1), ("AND", 2), ("OR", 3)):
            comb.addItem(label, val)
        nxt = QSpinBox()
        nxt.setRange(0, 3)
        fin = QCheckBox()
        cnt = QSpinBox()
        cnt.setRange(0, 65535)  # 0 skips the count check
        cnt.setValue(1)
        va = QLineEdit("0")
        ma = QLineEdit("0xFFFFFFFF")
        vb = QLineEdit("0")
        mb = QLineEdit("0xFFFFFFFF")
        self._seq_table.setCellWidget(row, _SEQ_COL_CMP_A, ca)
        self._seq_table.setCellWidget(row, _SEQ_COL_CMP_B, cb)
        self._seq_table.setCellWidget(row, _SEQ_COL_COMBINE, comb)
        self._seq_table.setCellWidget(row, _SEQ_COL_NEXT, nxt)
        self._seq_table.setCellWidget(row, _SEQ_COL_FINAL, fin)
        self._seq_table.setCellWidget(row, _SEQ_COL_COUNT, cnt)
        self._seq_table.setCellWidget(row, _SEQ_COL_VAL_A, va)
        self._seq_table.setCellWidget(row, _SEQ_COL_MASK_A, ma)
        self._seq_table.setCellWidget(row, _SEQ_COL_VAL_B, vb)
        self._seq_table.setCellWidget(row, _SEQ_COL_MASK_B, mb)

    def _seq_add_row(self) -> None:
        if self._hw_trig_stages <= 0:
            return
        if self._seq_table.rowCount() >= self._hw_trig_stages:
            return
        self._append_sequencer_row()
        self._refresh_seq_ui_state()

    def _seq_remove_row(self) -> None:
        r = self._seq_table.currentRow()
        if r < 0:
            r = self._seq_table.rowCount() - 1
        if r >= 0:
            self._seq_table.removeRow(r)
        self._refresh_seq_ui_state()

    def _fill_sequencer_row(self, row: int, ent: Mapping[str, Any]) -> None:
        w = self._seq_table.cellWidget(row, _SEQ_COL_CMP_A)
        if isinstance(w, QSpinBox):
            w.setValue(int(ent.get("cmp_a", 0)))
        w = self._seq_table.cellWidget(row, _SEQ_COL_CMP_B)
        if isinstance(w, QSpinBox):
            w.setValue(int(ent.get("cmp_b", 0)))
        w = self._seq_table.cellWidget(row, _SEQ_COL_COMBINE)
        if isinstance(w, QComboBox):
            v = int(ent.get("combine", 0))
            i = w.findData(v)
            if i >= 0:
                w.setCurrentIndex(i)
        w = self._seq_table.cellWidget(row, _SEQ_COL_NEXT)
        if isinstance(w, QSpinBox):
            w.setValue(int(ent.get("next_state", 0)))
        w = self._seq_table.cellWidget(row, _SEQ_COL_FINAL)
        if isinstance(w, QCheckBox):
            w.setChecked(bool(ent.get("is_final", False)))
        w = self._seq_table.cellWidget(row, _SEQ_COL_COUNT)
        if isinstance(w, QSpinBox):
            w.setValue(max(0, min(65535, int(ent.get("count", 1)))))
        for col, key, default in (
            (_SEQ_COL_VAL_A, "value_a", "0"),
            (_SEQ_COL_MASK_A, "mask_a", "0xFFFFFFFF"),
            (_SEQ_COL_VAL_B, "value_b", "0"),
            (_SEQ_COL_MASK_B, "mask_b", "0xFFFFFFFF"),
        ):
            le = self._seq_table.cellWidget(row, col)
            if not isinstance(le, QLineEdit):
                continue
            if key in ent:
                try:
                    n = int(str(ent[key]), 0)
                    le.setText(hex(n) if key.startswith("mask") else str(n))
                except (TypeError, ValueError):
                    le.setText(str(ent[key]))
            else:
                le.setText(default)

    def _parse_sequencer_row(self, row: int) -> SequencerStage:
        def _spin(col: int) -> QSpinBox:
            w = self._seq_table.cellWidget(row, col)
            if not isinstance(w, QSpinBox):
                raise ValueError(f"Stage {row + 1}: missing spin control (column {col}).")
            return w

        comb = self._seq_table.cellWidget(row, _SEQ_COL_COMBINE)
        if not isinstance(comb, QComboBox):
            raise ValueError(f"Stage {row + 1}: missing combine control.")
        raw_c = comb.currentData()
        combine = int(raw_c) if raw_c is not None else comb.currentIndex()
        fin = self._seq_table.cellWidget(row, _SEQ_COL_FINAL)
        if not isinstance(fin, QCheckBox):
            raise ValueError(f"Stage {row + 1}: missing final-stage control.")
        try:
            va_s = self._seq_line(row, _SEQ_COL_VAL_A, "value_a")
            ma_s = self._seq_line(row, _SEQ_COL_MASK_A, "mask_a")
            vb_s = self._seq_line(row, _SEQ_COL_VAL_B, "value_b")
            mb_s = self._seq_line(row, _SEQ_COL_MASK_B, "mask_b")
            value_a = int(va_s.strip(), 0)
            mask_a = int(ma_s.strip(), 0)
            value_b = int(vb_s.strip(), 0)
            mask_b = int(mb_s.strip(), 0)
        except ValueError as exc:
            raise ValueError(f"Stage {row + 1}: value/mask fields must be integers.") from exc
        return SequencerStage(
            cmp_mode_a=int(_spin(_SEQ_COL_CMP_A).value()),
            cmp_mode_b=int(_spin(_SEQ_COL_CMP_B).value()),
            combine=combine,
            next_state=int(_spin(_SEQ_COL_NEXT).value()),
            is_final=bool(fin.isChecked()),
            count_target=int(_spin(_SEQ_COL_COUNT).value()),
            value_a=value_a,
            mask_a=mask_a,
            value_b=value_b,
            mask_b=mask_b,
        )

    def _seq_line(self, row: int, col: int, name: str) -> str:
        w = self._seq_table.cellWidget(row, col)
        if not isinstance(w, QLineEdit):
            raise ValueError(f"Stage {row + 1}: missing {name} field.")
        return w.text()

    def _on_profile_picked(self, _idx: int) -> None:
        name = self._profile_pick.currentData()
        if name is None:
            return
        prof = self._profiles.get(str(name))
        if prof is not None:
            self._probes.setText(prof.probes)

    def _on_cap_profile_picked(self, _idx: int) -> None:
        name = self.selected_capture_profile()
        if name is not None and not self.apply_capture_profile(name):
            # Refused: the form still holds other settings, so show none
            # picked (and let the same profile be picked again later).
            with QSignalBlocker(self._cap_profile_pick):
                self._cap_profile_pick.setCurrentIndex(0)
            name = None
        self._btn_cap_profile_delete.setEnabled(name is not None)

    def _on_cap_profile_save_clicked(self) -> None:
        name, ok = QInputDialog.getText(
            self,
            "Save capture profile",
            "Profile name:",
            text=self.selected_capture_profile() or "",
        )
        name = name.strip()
        if not ok or not name:
            return
        if is_profile_path(name):
            QMessageBox.warning(
                self,
                "Save capture profile",
                f"{name!r} reads as a file to the CLI (--capture-profile): use a "
                "name without '/', '\\' or a .json ending.",
            )
            return
        # The main window asks before replacing a profile: it checks gui.toml
        # as it is now, with profiles this list cannot show.
        self.capture_profile_save_requested.emit(name)

    def _on_cap_profile_delete_clicked(self) -> None:
        name = self.selected_capture_profile()
        if name is None:
            return
        answer = QMessageBox.question(
            self, "Delete capture profile", f"Delete the capture profile {name!r}?"
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.capture_profile_delete_requested.emit(name)

    def _on_preset_picked(self, _idx: int) -> None:
        data = self._preset.currentData()
        if data is None:
            return
        if isinstance(data, dict):
            self.apply_trigger_history_entry(data)

    def _on_trig_val_radix_changed(self, index: int) -> None:
        raw = self._trig_val_radix.itemData(index)
        new_base = int(raw) if raw is not None else 16
        old_base = self._trig_val_parse_base
        if new_base == old_base:
            return
        text = self._trig_val.text().strip()
        if not text:
            v = 0
        else:
            try:
                v = _parse_trigger_value_text(text, old_base)
            except ValueError:
                try:
                    v = int(text, 0)
                except ValueError:
                    self._trig_val_parse_base = new_base
                    return
        self._trig_val.setText(_format_trigger_value_int(v, new_base))
        self._trig_val_parse_base = new_base

    def trigger_value_radix(self) -> int:
        raw = self._trig_val_radix.currentData()
        return int(raw) if raw is not None else 16

    def set_hw_probe_info(self, info: Mapping[str, Any] | None) -> None:
        if info is None:
            self._hw_sample_w = None
            self._hw_depth = None
            self._hw_num_chan = None
            self._hw_trig_stages = 0
            self._hw_has_decimation = True
            self._hw_has_ext_trigger = True
            self._hw_has_storage_qual = True
            self._hw_probe_mux_w = 0
            self._hw_num_segments = 1
            self._hw_rle_w = 0
            self._hw_compare_caps = _COMPARE_CAPS_LEGACY_FULL
            self._hw_has_dual_compare = True
            self._channel.setMaximum(_CHANNEL_NO_CORE_MAX)
            self.set_managed_ela_slots([], current=0)
            self._btn_stop.setEnabled(False)
            self._hw_label.setText(
                "JTAG connected — no fcapz ELA on USER1. Capture controls stay disabled; "
                "attach EIO, EJTAG-AXI, or UART on their chains if your design includes them.",
            )
            with QSignalBlocker(self._seq_enable):
                self._seq_enable.setChecked(False)
            self._seq_table.setRowCount(0)
            self._refresh_seq_ui_state()
            self._apply_hw_feature_availability()
            self._refresh_pre_post_validity()
            return
        sw = int(info["sample_width"])
        depth = int(info["depth"])
        nch = int(info.get("num_channels", 1))
        self._hw_sample_w = sw
        self._hw_depth = depth
        self._hw_num_chan = max(1, nch)
        self._hw_trig_stages = max(0, int(info.get("trig_stages", 0)))
        self._hw_has_decimation = bool(info.get("has_decimation", True))
        self._hw_has_ext_trigger = bool(info.get("has_ext_trigger", True))
        self._hw_has_storage_qual = bool(info.get("has_storage_qualification", True))
        self._hw_probe_mux_w = int(info.get("probe_mux_w", 0))
        self._hw_num_segments = max(1, int(info.get("num_segments", 1)))
        self._hw_rle_w = int(info.get("rle_width", 0))
        self._hw_compare_caps = int(info.get("compare_caps", _COMPARE_CAPS_LEGACY_FULL)) or (
            _COMPARE_CAPS_LEGACY_FULL
        )
        self._hw_has_dual_compare = bool(
            info.get("has_dual_compare", _dual_compare_available(self._hw_compare_caps))
        )
        self._channel.setMaximum(self._hw_num_chan - 1)
        self._hw_label.setText(
            f"Hardware: sample width = {sw} bits, depth = {depth}, channels = {self._hw_num_chan}."
        )
        if not self._did_apply_first_connect_prepost_defaults:
            usable_depth = max(1, depth // self._hw_num_segments)
            with QSignalBlocker(self._pre), QSignalBlocker(self._post):
                self._pre.setValue(min(8, max(0, usable_depth - 1)))
                self._post.setValue(max(0, usable_depth - 1 - self._pre.value()))
            self._did_apply_first_connect_prepost_defaults = True
        if self._hw_trig_stages == 0:
            self._apply_trigger_sequence_entry([])
        else:
            while self._seq_table.rowCount() > self._hw_trig_stages:
                self._seq_table.removeRow(self._seq_table.rowCount() - 1)
            self._refresh_seq_ui_state()
        self._apply_hw_feature_availability()
        self._refresh_pre_post_validity()

    def set_managed_ela_slots(self, slots: list[int], *, current: int = 0) -> None:
        with QSignalBlocker(self._ela_core):
            self._ela_core.clear()
            if slots:
                for slot in slots:
                    self._ela_core.addItem(f"core {int(slot)}", int(slot))
                idx = self._ela_core.findData(int(current))
                self._ela_core.setCurrentIndex(idx if idx >= 0 else 0)
                self._ela_core.setEnabled(len(slots) > 1)
            else:
                self._ela_core.addItem("core 0", 0)
                self._ela_core.setCurrentIndex(0)
                self._ela_core.setEnabled(False)

    def selected_ela_instance(self) -> int:
        data = self._ela_core.currentData()
        return int(data) if data is not None else 0

    def _on_ela_core_changed(self, _index: int) -> None:
        self.ela_core_changed.emit(self.selected_ela_instance())

    def set_busy(self, busy: bool, *, continuous: bool = False) -> None:
        self._ui_busy = busy
        self._btn_stop.setEnabled(busy and continuous)
        self._apply_hw_feature_availability()
        self._sync_main_capture_buttons()

    def timeout_seconds(self) -> float:
        return float(self._timeout.text().strip() or "10.0")

    def build_capture_config(self) -> CaptureConfig:
        if self._hw_sample_w is None or self._hw_depth is None:
            raise ValueError("Not connected — hardware sample width / depth unknown.")
        if not self._pre_post_pair_valid():
            lim = self._pre_post_depth_limit()
            raise ValueError(
                f"pre + post + 1 must be ≤ usable capture depth ({lim} samples); "
                "adjust the spin boxes or use Max.",
            )
        mode = self._trig_mode.currentText().strip()
        base = self.trigger_value_radix()
        try:
            tval = _parse_trigger_value_text(self._trig_val.text(), base)
            tmask = int(self._trig_mask.text().strip(), 0)
        except ValueError as exc:
            raise ValueError(
                "Trigger value must be a valid integer in the selected radix; "
                "mask must be an integer (0x hex allowed).",
            ) from exc
        raw_probes = self._probes.text().strip()
        try:
            probes = _parse_probes(raw_probes) if raw_probes else []
        except argparse.ArgumentTypeError as exc:
            raise ValueError(str(exc)) from exc
        ext_key = self._ext_trig.currentText().strip().lower()
        ext_mode = {"disabled": 0, "or": 1, "and": 2}[ext_key]
        if not self._hw_has_decimation and int(self._decim.value()) != 0:
            raise ValueError(
                "Decimation is not available in this ELA build (FEATURES bit 5); set to 0.",
            )
        if not self._hw_has_ext_trigger and ext_key != "disabled":
            raise ValueError(
                "External trigger is not available in this ELA build (FEATURES bit 6).",
            )
        try:
            sqv = int(self._stor_val.text().strip(), 0)
            sqm = int(self._stor_mask.text().strip(), 0)
        except ValueError as exc:
            raise ValueError("Storage qual value/mask must be integers.") from exc
        stor_m = int(self._stor_mode.value())
        if not self._hw_has_storage_qual and stor_m != 0:
            raise ValueError(
                "Storage qualification is not in this bitstream (FEATURES bit 4); set mode to 0.",
            )
        rle = self._rle.isChecked()
        if rle and not self._hw_rle_w:
            raise ValueError("Run-length capture is not in this bitstream (RLE_W=0).")
        if rle and (int(self._decim.value()) != 0 or stor_m != 0):
            raise ValueError(
                "Run-length capture cannot be combined with decimation or storage "
                "qualification; set both to 0.",
            )
        sequence: list[SequencerStage] | None = None
        if self._seq_enable.isChecked():
            if self._hw_trig_stages <= 0:
                raise ValueError(
                    "Trigger sequencer is enabled but this bitstream reports TRIG_STAGES=0."
                )
            n = self._seq_table.rowCount()
            if n < 1:
                raise ValueError("Trigger sequencer enabled: add at least one stage.")
            if n > self._hw_trig_stages:
                raise ValueError(
                    f"Too many sequencer stages ({n}); hardware allows {self._hw_trig_stages}."
                )
            sequence = []
            for r in range(n):
                stage = self._parse_sequencer_row(r)
                if not _compare_mode_available(self._hw_compare_caps, stage.cmp_mode_a):
                    raise ValueError(
                        f"Stage {r + 1}: comparator A mode {stage.cmp_mode_a} is not "
                        "available in this bitstream; rebuild with REL_COMPARE=1 for modes 2-5."
                    )
                if not _compare_mode_available(self._hw_compare_caps, stage.cmp_mode_b):
                    raise ValueError(
                        f"Stage {r + 1}: comparator B mode {stage.cmp_mode_b} is not "
                        "available in this bitstream; rebuild with REL_COMPARE=1 for modes 2-5."
                    )
                if stage.combine != 0 and not self._hw_has_dual_compare:
                    raise ValueError(
                        f"Stage {r + 1}: comparator B is not available in this "
                        "ELA build; rebuild with DUAL_COMPARE=1 or use A-only combine."
                    )
                sequence.append(stage)
        return CaptureConfig(
            pretrigger=int(self._pre.value()),
            posttrigger=int(self._post.value()),
            trigger=TriggerConfig(mode=mode, value=tval, mask=tmask),
            sample_width=self._hw_sample_w,
            depth=self._hw_depth,
            sample_clock_hz=int(self._clock_hz.value()),
            probes=probes,
            probe_layout_id=self._probe_layout_id,
            channel=int(self._channel.value()),
            decimation=int(self._decim.value()),
            ext_trigger_mode=ext_mode,
            sequence=sequence,
            probe_sel=int(self._probe_sel.value()),
            stor_qual_mode=stor_m,
            stor_qual_value=sqv,
            stor_qual_mask=sqm,
            startup_arm=False,
            trigger_holdoff=int(self._trig_holdoff.value()),
            trigger_delay=int(self._trig_delay.value()),
            rle=rle,
            post_clocks=int(self._post_clocks.value()) if rle else 0,
        )

    def _sync_post_clocks_enabled(self, *_args: object) -> None:
        """The clock limit applies to run-length captures only."""
        self._post_clocks.setEnabled(self._rle.isEnabled() and self._rle.isChecked())

    def wire_collapsible_persistence(self, callback: Callable[[], None]) -> None:
        self._adv_section.expandedChanged.connect(lambda _e: callback())
        self._seq_section.expandedChanged.connect(lambda _e: callback())
        self._trig_val_radix.currentIndexChanged.connect(lambda _i: callback())

    def save_collapsible_ui_prefs(self, st: QSettings) -> None:
        st.setValue("ui/capture_adv_open", self._adv_section.isExpanded())
        st.setValue("ui/capture_seq_open", self._seq_section.isExpanded())
        st.setValue("ui/trigger_value_radix", self.trigger_value_radix())

    def load_collapsible_ui_prefs(self, st: QSettings) -> None:
        if st.contains("ui/capture_adv_open"):
            self._adv_section.setExpanded(bool(st.value("ui/capture_adv_open")))
        if st.contains("ui/capture_seq_open"):
            self._seq_section.setExpanded(bool(st.value("ui/capture_seq_open")))
        if st.contains("ui/trigger_value_radix"):
            try:
                r = int(st.value("ui/trigger_value_radix"))
                if r in (2, 8, 10, 16):
                    ri = self._trig_val_radix.findData(r)
                    if ri >= 0:
                        with QSignalBlocker(self._trig_val_radix):
                            self._trig_val_radix.setCurrentIndex(ri)
                        self._trig_val_parse_base = r
            except (TypeError, ValueError):
                pass

    def wire_handlers(
        self,
        *,
        on_configure: Callable[[], None],
        on_arm: Callable[[], None],
        on_capture: Callable[[], None],
        on_stop: Callable[[], None],
    ) -> None:
        self._btn_cfg.clicked.connect(on_configure)
        self._btn_arm.clicked.connect(on_arm)
        self._btn_cap.clicked.connect(on_capture)
        self._btn_stop.clicked.connect(on_stop)
