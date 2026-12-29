# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""SPI register frames and the port handling of SpiRegisterTransport."""

import threading
from array import array

import pytest

from fcapz import SpiRegisterTransport
from fcapz.discovery import discover_cores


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
    port = FakePort()
    transport = port.transport()
    transport.connect()
    with pytest.raises(ValueError, match="out of range"):
        transport.read_block(0xFFFC, 2)
    assert port.sent == []
    assert transport.read_block(0xFFFC, 1) == [0]
    assert transport.read_block(0, 0) == []


def test_short_reply_is_a_link_error():
    transport = FakePort(b"\x00" * 7).transport()
    transport.connect()
    with pytest.raises(ConnectionError, match="7 of 8 bytes"):
        transport.read_reg(0)
    with pytest.raises(ConnectionError):  # Not an empty list of cores.
        discover_cores(transport, bridges=False)


def test_port_failure_is_a_link_error():
    def fail(data):
        raise OSError("unplugged")

    transport = SpiRegisterTransport(fail)
    transport.connect()
    with pytest.raises(ConnectionError, match="unplugged"):
        discover_cores(transport, bridges=False)


@pytest.mark.parametrize("reply", [8, None, "00000000"])
def test_reply_that_is_not_bytes(reply):
    transport = FakePort(reply).transport()
    transport.connect()
    with pytest.raises(TypeError, match="must return the bytes received"):
        transport.read_reg(0)


@pytest.mark.parametrize("kind", [list, bytearray, memoryview, lambda data: array("B", data)])
def test_other_byte_replies(kind):
    transport = FakePort(kind(bytes(7) + b"\x05")).transport()
    transport.connect()
    assert transport.read_reg(0) == 5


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


def test_failed_open_closes_the_port_and_leaves_the_transport_closed():
    events = []

    def fail():
        events.append("open")
        raise OSError("no such mode")

    def close():
        events.append("close")
        raise OSError("not open")  # The error of open() must still come through.

    transport = SpiRegisterTransport(lambda data: data, open=fail, close=close)
    with pytest.raises(OSError, match="no such mode"):
        transport.connect()
    transport.close()
    assert events == ["open", "close"]
    with pytest.raises(RuntimeError, match="not connected"):
        transport.read_reg(0)


class BlockingPort(FakePort):
    """Its first exchange waits until the port is closed.  Replies hold the
    number of the session that they were sent in."""

    def __init__(self):
        super().__init__()
        self.session = 0
        self.waiting = threading.Event()
        self.closed = threading.Event()

    def exchange(self, data):
        session = self.session
        self.sent.append(data)
        if len(self.sent) == 1:
            self.waiting.set()
            assert self.closed.wait(10)
        return session.to_bytes(8, "big")

    def transport(self):
        def opened():
            self.session += 1
            self.events.append("open")

        def closed():
            self.events.append("close")
            self.closed.set()

        return SpiRegisterTransport(self.exchange, open=opened, close=closed)


def start(call):
    """Run *call* in a thread; the list gets its result or its exception."""
    result = []

    def run():
        try:
            result.append(call())
        except Exception as exc:  # noqa: BLE001 - for the test to look at
            result.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


@pytest.mark.parametrize("end", ["cancel", "close"])
def test_cancel_and_close_do_not_wait_for_an_exchange(end):
    port = BlockingPort()
    transport = port.transport()
    transport.connect()
    # With a claimed core manager, a close would like to make transfers.
    transport._fcapz_owner_token = 5
    transport._fcapz_owned_managers = {(1, 0xF000)}
    reader, result = start(lambda: transport.read_reg(0))
    assert port.waiting.wait(10)
    ender, _ = start(getattr(transport, end))
    ender.join(10)
    reader.join(10)
    assert not ender.is_alive() and not reader.is_alive()
    assert isinstance(result[0], ConnectionError)
    transport.close()
    assert port.events == ["open", "close"]
    assert len(port.sent) == 1


def test_connect_waits_until_the_old_port_is_closed():
    port_open = []
    closing = threading.Event()
    go_on = threading.Event()

    def close():
        closing.set()
        assert go_on.wait(10)
        port_open.clear()

    transport = SpiRegisterTransport(
        lambda data: bytes(8), open=lambda: port_open.append(1), close=close)
    transport.connect()
    canceller, _ = start(transport.cancel)
    assert closing.wait(10)
    connecter, result = start(transport.connect)
    connecter.join(0.3)
    go_on.set()  # The old close must not reach a port opened after it.
    canceller.join(10)
    connecter.join(10)
    assert result == [None]
    assert port_open == [1]


def test_cancel_is_a_link_error_whatever_the_port_raises():
    def exchange(data):
        transport.cancel()
        raise ValueError("port is not open")  # which discovery would skip

    transport = SpiRegisterTransport(exchange)
    transport.connect()
    with pytest.raises(ConnectionError, match="closed during the transfer"):
        discover_cores(transport, bridges=False)


def test_cancel_while_the_port_opens():
    events = []

    def opened():
        events.append("open")
        transport.cancel()

    transport = SpiRegisterTransport(
        lambda data: data, open=opened, close=lambda: events.append("close"))
    with pytest.raises(ConnectionError, match="cancelled while opening"):
        transport.connect()
    assert events == ["open", "close"]
    with pytest.raises(RuntimeError, match="not connected"):
        transport.read_reg(0)


def block(transport):
    return transport.read_block(0, 2)


def scope(transport):
    with transport.slot_scope(None):
        try:
            transport.read_reg(0)
        except ConnectionError:
            pass  # Even a body that goes on must not reach the new session.
        return transport.read_reg(4)


@pytest.mark.parametrize("operation", [block, scope])
def test_an_operation_does_not_continue_in_a_new_session(operation):
    port = BlockingPort()
    transport = port.transport()
    transport.connect()
    reader, result = start(lambda: operation(transport))
    assert port.waiting.wait(10)
    transport.connect()
    reader.join(10)
    assert isinstance(result[0], ConnectionError)
    assert len(port.sent) == 1
    # The new session works, for this thread and for new operations.
    assert operation(transport) in ([2, 2], 2)
    assert port.events == ["open", "close", "open"]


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
