# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from fcapz.gui.uart_panel import UartPanel

pytestmark = pytest.mark.gui
_INFO = {"id": 0x4A55, "version_major": 1, "version_minor": 0}


@pytest.mark.parametrize("text", ["25 °C", "電圧: 3.3 V", "status: 🟢"])
def test_uart_preserves_utf8_across_empty_polls(qtbot, text):
    panel = UartPanel()
    qtbot.addWidget(panel)
    uart = Mock()
    panel.bind_uart(uart, _INFO)
    for byte in text.encode("utf-8"):
        uart.recv.return_value = bytes([byte])
        panel._poll_tick()
        uart.recv.return_value = b""
        panel._poll_tick()
    assert panel._term.toPlainText() == text


def test_uart_send_status_does_not_interrupt_pending_rx(qtbot):
    panel = UartPanel()
    qtbot.addWidget(panel)
    uart = Mock()
    panel.bind_uart(uart, _INFO)
    uart.recv.side_effect = [b"cost: \xe2\x82", b"\xac5"]
    panel._poll_tick()
    panel._send_edit.setText("µV")
    panel._send_btn.click()
    uart.send.assert_called_once_with(b"\xc2\xb5V")
    panel._poll_tick()
    assert panel._term.toPlainText() == "cost: \n>> sent 3 bytes\n€5"


def test_uart_rebind_ends_incomplete_character(qtbot):
    panel = UartPanel()
    qtbot.addWidget(panel)
    first, second = Mock(), Mock()
    first.recv.return_value = b"old: \xe2\x82"
    second.recv.return_value = b"\xac new"
    panel.bind_uart(first, _INFO)
    panel._poll_tick()
    assert panel._term.toPlainText() == "old: "
    panel.bind_uart(second, _INFO)
    panel._poll_tick()
    assert panel._term.toPlainText() == "old: \ufffd\ufffd new"
