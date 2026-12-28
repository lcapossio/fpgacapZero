# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from fcapz.ejtagaxi import EjtagAxiController
from fcapz.gui.axi_panel import AxiPanel

pytestmark = pytest.mark.gui


@pytest.fixture
def panel(qtbot):
    widget = AxiPanel()
    qtbot.addWidget(widget)
    bridge = EjtagAxiController(None)
    bridge._fifo_depth = 16
    widget.bind_axi(bridge, {
        "version_major": 1, "version_minor": 2, "addr_w": 32, "data_w": 32, "fifo_depth": 16,
    })
    return widget


def test_burst_dump_splits_at_page_and_fifo_limits(panel):
    words = [0xABCD0000 + i for i in range(23)]

    def read(addr, count):
        offset = (addr - 0xFF8) // 4
        return words[offset:offset + count]

    panel._dump_addr.setText("0xFF8")
    panel._dump_count.setValue(23)
    panel._dump_burst.setChecked(True)
    with patch.object(panel._axi, "burst_read", side_effect=read) as burst:
        panel._dump_btn.click()
    assert [c.args for c in burst.call_args_list] == [(0xFF8, 2), (0x1000, 16), (0x1040, 5)]
    assert panel._log.toPlainText().splitlines() == [
        f"0x{0xFF8 + i * 4:08X}: 0x{word:08X}" for i, word in enumerate(words)
    ]


def test_burst_load_splits_file_and_pads_only_last_word(panel, tmp_path):
    path = tmp_path / "firmware.bin"
    path.write_bytes(bytes(range(83)))
    panel._load_addr.setText("0x1FFC")
    panel._load_burst.setChecked(True)
    with patch("fcapz.gui.axi_panel.QFileDialog.getOpenFileName", return_value=(str(path), "")), \
            patch.object(panel._axi, "burst_write") as burst:
        panel._load_btn.click()
    assert [(c.args[0], len(c.args[1])) for c in burst.call_args_list] == [
        (0x1FFC, 1), (0x2000, 16), (0x2040, 4),
    ]
    data = b"".join(
        word.to_bytes(4, "little") for c in burst.call_args_list for word in c.args[1]
    )
    assert data == bytes(range(83)) + b"\x00"
