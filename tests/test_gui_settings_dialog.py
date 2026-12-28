# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QDialogButtonBox, QMessageBox

from fcapz.gui.settings import GuiSettings, ProbeProfile, load_gui_settings, save_gui_settings
from fcapz.gui.settings_dialog import SettingsDialog

pytestmark = pytest.mark.gui


@pytest.mark.parametrize(
    "name, probes",
    [(" bus ", "flags:4:0"), (" ", "flags:4:0"), ("flags", " ")],
    ids=["duplicate-name", "missing-name", "missing-probes"],
)
def test_probe_profile_edits_survive_correction_and_reload(qtbot, tmp_path, name, probes):
    original = ProbeProfile(name="bus", probes="data:8:0")
    dialog = SettingsDialog(GuiSettings(probe_profiles={"bus": original}))
    qtbot.addWidget(dialog)
    dialog._append_profile_row(name, probes)
    dialog._append_profile_row()  # An unused row should not prevent saving.
    ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
    with patch.object(QMessageBox, "warning") as warning:
        ok.click()
        assert not dialog.result()
        warning.assert_called_once()
        assert dialog._prof_table.item(1, 0).text() == name
        assert dialog._prof_table.item(1, 1).text() == probes

        dialog._prof_table.item(1, 0).setText(" flags ")
        dialog._prof_table.item(1, 1).setText("flags:4:0")
        ok.click()
        assert dialog.result() == dialog.DialogCode.Accepted
        warning.assert_called_once()

    path = tmp_path / "gui.toml"
    save_gui_settings(dialog.merged_settings(), path)
    assert load_gui_settings(path).probe_profiles == {
        "bus": original, "flags": ProbeProfile(name="flags", probes="flags:4:0"),
    }
