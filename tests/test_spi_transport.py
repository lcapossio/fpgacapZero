# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""SPI register frames and the port handling of SpiRegisterTransport."""

import pytest

from fcapz import SpiRegisterTransport


class FakePort:
    def __init__(self, reply=bytes(8)):
        self.sent = []
        self.events = []
        self.reply = reply

    def exchange(self, data):
        self.sent.append(data)
        return self.reply

    def transport(self, **kwargs):
        return SpiRegisterTransport(
            self.exchange, open=lambda: self.events.append("open"),
            close=lambda: self.events.append("close"), **kwargs)


def test_read_and_write_frames():
    port = FakePort(bytes.fromhex("ffffffff a569c73d"))
    transport = port.transport()
    transport.connect()
    assert transport.read_reg(0xFEDC) == 0xA569_C73D
    transport.write_reg(0x8123, 0x94E1_5AB7)
    assert port.sent == [bytes.fromhex("00 fedc 00 00000000"),
                         bytes.fromhex("80 8123 94e15ab7 00")]


def test_custom_opcodes():
    port = FakePort()
    transport = port.transport(cmd_read=0xF1, cmd_write=0xF2)
    transport.connect()
    transport.read_reg(0)
    transport.write_reg(0, -1)
    assert [frame[0] for frame in port.sent] == [0xF1, 0xF2]
    assert port.sent[1][3:7] == b"\xff" * 4


def test_block_reads_one_frame_per_word():
    port = FakePort()
    transport = port.transport()
    transport.connect()
    assert transport.read_block(0x0100, 3) == [0, 0, 0]
    assert [frame[1:3].hex() for frame in port.sent] == ["0100", "0104", "0108"]


def test_block_past_the_address_space_is_refused():
    transport = FakePort().transport()
    transport.connect()
    with pytest.raises(ValueError, match="out of range"):
        transport.read_block(0xFFFC, 2)


def test_short_reply_is_an_error():
    transport = FakePort(b"\x00" * 7).transport()
    transport.connect()
    with pytest.raises(RuntimeError, match="7 of 8 bytes"):
        transport.read_reg(0)


def test_port_is_opened_and_closed_once():
    port = FakePort()
    transport = port.transport()
    with pytest.raises(RuntimeError, match="not connected"):
        transport.read_reg(0)
    transport.connect()
    transport.connect()  # Reconnects: the old session is closed first.
    transport.close()
    transport.close()
    assert port.events == ["open", "close", "open", "close"]
    assert port.sent == []
    with pytest.raises(RuntimeError, match="not connected"):
        transport.write_reg(0, 0)


def test_failed_open_leaves_the_transport_closed():
    def fail():
        raise OSError("no such port")

    transport = SpiRegisterTransport(lambda data: data, open=fail)
    with pytest.raises(OSError, match="no such port"):
        transport.connect()
    with pytest.raises(RuntimeError, match="not connected"):
        transport.read_reg(0)


def test_only_chain_one():
    transport = FakePort().transport()
    transport.select_chain(1)
    assert transport.discovery_chains() == (1,)
    with pytest.raises(ValueError, match="only chain 1"):
        transport.select_chain(2)


@pytest.mark.parametrize("opcodes", [(0x80, 0x80), (0x100, 0x80), (0x00, -1)])
def test_bad_opcodes(opcodes):
    with pytest.raises(ValueError):
        SpiRegisterTransport(lambda data: data, cmd_read=opcodes[0], cmd_write=opcodes[1])
