# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The MCP server on the UDP backend, against the software responder."""

from __future__ import annotations

import pytest

from fcapz.mcp_server import FcapzMcpSession, McpCapabilities

import udp_fake


@pytest.fixture
def board():
    regs = udp_fake.ArtyRegisters()
    server = udp_fake.serve(regs)
    try:
        yield regs, server
    finally:
        server.stop()


def session(**caps):
    return FcapzMcpSession(capabilities=McpCapabilities(**caps))


def test_ela_capture_and_eio_over_udp(board):
    _, server = board
    host, port = server.address
    mcp = session(allow_eio_write=True)
    resp = mcp.connect_core("ela", backend="udp", host=host, port=port)
    assert resp["transport_kind"] == "bytestream"
    assert resp["link"]["link"] == "udp"

    assert mcp.capture(immediate=True)["sample_count"] == udp_fake.DEPTH
    page = mcp.capture_samples(count=3, radix="int")
    samples = [s["value"] for s in page["samples"]]
    assert samples[:3] == [0x40, 0x41, 0x42]

    eio = mcp.connect_core("eio", backend="udp", host=host, port=port)
    assert (eio["chain"], eio["instance"]) == (1, 1)
    mcp.eio_write(0x5A)
    assert mcp.eio_read()["value"] == 0x5A ^ udp_fake.EIO_XOR
    mcp.close()


def test_board_host_must_be_allowed():
    with pytest.raises(PermissionError, match="--allow-host"):
        session().connect_core("ela", backend="udp", host="192.0.2.7")


def test_host_is_required_and_jtag_fields_are_refused():
    with pytest.raises(ValueError, match="needs host"):
        session().connect_core("ela", backend="udp")
    with pytest.raises(ValueError, match="tap"):
        session().connect_core("ela", backend="udp", host="127.0.0.1", tap="xc7a100t")


@pytest.mark.parametrize("core", ["axi", "uart"])
def test_jtag_bridges_are_refused(board, core):
    _, server = board
    host, port = server.address
    mcp = session()
    mcp.connect_core("ela", backend="udp", host=host, port=port)
    with pytest.raises(ValueError, match="raw DR scans"):
        mcp.connect_core(core, backend="udp", host=host, port=port)
    mcp.close()


def test_eio_must_be_on_the_session_board(board):
    _, server = board
    host, port = server.address
    mcp = session()
    mcp.connect_core("ela", backend="udp", host=host, port=port)
    with pytest.raises(ValueError, match="shares the ELA session"):
        mcp.connect_core("eio", backend="udp", host=host, port=port + 1)
    with pytest.raises(ValueError, match="chain 1"):
        mcp.connect_core("eio", backend="udp", host=host, port=port, chain=3)
    mcp.close()


def test_takeover_is_udp_and_ela_only(board):
    _, server = board
    host, port = server.address
    with pytest.raises(ValueError, match="udp"):
        session().connect_core("ela", backend="openocd", takeover=True)
    first, second = session(), session()
    first.connect_core("ela", backend="udp", host=host, port=port)
    with pytest.raises(Exception, match="BUSY"):
        second.connect_core("ela", backend="udp", host=host, port=port)
    second.connect_core("ela", backend="udp", host=host, port=port, takeover=True)
    with pytest.raises(ValueError, match="core='ela'"):
        second.connect_core("eio", backend="udp", host=host, port=port, takeover=True)
    second.close()
    first.close()


def test_a_session_taken_over_is_no_longer_reported_connected(board):
    _, server = board
    host, port = server.address
    first, second = session(), session()
    first.connect_core("ela", backend="udp", host=host, port=port)
    first.connect_core("eio", backend="udp", host=host, port=port)
    second.connect_core("ela", backend="udp", host=host, port=port, takeover=True)
    try:
        with pytest.raises(Exception, match="NOT_OWNER|NO_SESSION"):
            first.probe()
        status = first.status()
        assert not status["connected"] and not status["eio_connected"]
        assert first.rpc._analyzer is None
    finally:
        second.close()
        first.close()


@pytest.mark.parametrize("code", ["busy", "session_recovering"])
def test_a_close_refused_before_it_ran_keeps_the_flags(board, monkeypatch, code):
    from fcapz.mcp_server import FcapzMcpError

    _, server = board
    host, port = server.address
    mcp = session()
    mcp.connect_core("ela", backend="udp", host=host, port=port)
    mcp.connect_core("eio", backend="udp", host=host, port=port)

    def refused(*args, **kw):
        raise FcapzMcpError(f"close refused ({code})", code=code)

    with monkeypatch.context() as m:
        m.setattr(mcp, "_rpc_call", refused)
        with pytest.raises(FcapzMcpError):
            mcp.close()
    status = mcp.status()
    assert status["connected"] and status["eio_connected"]
    mcp.close()
    assert not mcp.rpc._analyzer
