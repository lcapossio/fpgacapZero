# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The RPC server and web gateway on the UDP backend, against the software
responder over real sockets."""

from __future__ import annotations

import time

import pytest

from fcapz.rpc import RpcServer, error_envelope

try:  # fcapz.web loads fastapi, an optional extra
    from fcapz.web.gateway import RpcGateway
except ImportError:  # pragma: no cover - depends on env
    RpcGateway = None

import udp_fake


@pytest.fixture
def board():
    regs = udp_fake.ArtyRegisters()
    server = udp_fake.serve(regs)
    try:
        yield regs, server
    finally:
        server.stop()


def call(rpc, **req):
    try:
        return rpc.handle(req)
    except Exception as exc:  # noqa: BLE001 - as rpc.main reports it
        return error_envelope(exc, req, log=False)


def connect(rpc, server, **extra):
    host, port = server.address
    resp = call(rpc, cmd="connect", backend="udp", host=host, port=port, **extra)
    assert resp["ok"], resp
    return resp


def capture(rpc):
    assert call(rpc, cmd="configure", pretrigger=8, posttrigger=55,
                trigger_mode="value_match", trigger_value=0x50, trigger_mask=0xFF,
                sample_width=8, depth=udp_fake.DEPTH)["ok"]
    assert call(rpc, cmd="arm")["ok"]
    resp = call(rpc, cmd="capture", timeout=2)
    assert resp["ok"], resp
    return [s["value"] for s in resp["result"]["samples"]]


def test_connect_capture_and_eio_share_one_session(board):
    regs, server = board
    rpc = RpcServer()
    resp = connect(rpc, server)
    assert resp["transport_kind"] == "bytestream"
    assert resp["ir_table"] is None
    assert resp["link"]["link"] == "udp"
    assert resp["chain"] == 1

    samples = capture(rpc)
    assert samples == [(k + 0x40) & 0xFF for k in range(udp_fake.DEPTH)]
    assert regs.window_reads == udp_fake.DEPTH  # one READ_RANGE pass, no re-reads

    # The EIO comes up on chain 1, in its manager slot, on the same session.
    eio = call(rpc, cmd="eio_connect")
    assert eio["ok"], eio
    assert (eio["chain"], eio["instance"]) == (1, 1)
    assert call(rpc, cmd="eio_write", value=0x3C)["ok"]
    assert call(rpc, cmd="eio_read")["value"] == 0x3C ^ udp_fake.EIO_XOR
    # The ELA still captures after the EIO moved the manager's slot.
    assert capture(rpc)[:2] == [0x40, 0x41]
    assert call(rpc, cmd="close")["ok"]


@pytest.mark.parametrize("cmd", ["axi_connect", "uart_connect"])
def test_jtag_bridges_are_refused(board, cmd):
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    resp = call(rpc, cmd=cmd)
    assert not resp["ok"]
    assert "raw DR scans" in resp["error"]
    call(rpc, cmd="close")


def test_bridge_probe_finds_nothing_and_keeps_the_session(board):
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    assert call(rpc, cmd="ejtag_axi_probe") == {**call(rpc, cmd="ejtag_axi_probe"),
                                                "present": False}
    assert capture(rpc)[0] == 0x40
    call(rpc, cmd="close")


def test_eio_on_another_chain_is_refused_plainly(board):
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    resp = call(rpc, cmd="eio_connect", chain=3)
    assert not resp["ok"]
    assert "one session at a time" in resp["error"]
    call(rpc, cmd="close")


def test_eio_on_another_port_without_a_backend_is_refused(board):
    # The left-out backend is the session's: a second UDP connection, which
    # the link cannot serve, and never an hw_server on that port.
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    resp = call(rpc, cmd="eio_connect", port=server.address[1] + 1)
    assert not resp["ok"]
    assert "one session at a time" in resp["error"]
    call(rpc, cmd="close")


def test_a_closed_udp_session_leaves_no_backend_behind(board):
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    assert call(rpc, cmd="close")["ok"]
    assert rpc._analyzer_target == {}
    assert rpc._session_backend({}) is None


def test_program_is_refused(board):
    _, server = board
    host, port = server.address
    resp = call(RpcServer(), cmd="connect", backend="udp", host=host, port=port,
                program="design.bit")
    assert not resp["ok"]
    assert "JTAG backend" in resp["error"]


def test_a_second_client_gets_busy_and_takeover_moves_the_session(board):
    _, server = board
    first, second = RpcServer(), RpcServer()
    connect(first, server)
    host, port = server.address
    busy = call(second, cmd="connect", backend="udp", host=host, port=port)
    assert not busy["ok"]
    assert "held by another client" in busy["error"]

    connect(second, server, takeover=True)
    lost = call(first, cmd="capture_status")
    assert not lost["ok"]
    assert "NO_SESSION" in lost["error"] or "NOT_OWNER" in lost["error"]
    assert capture(second)[0] == 0x40
    # The first client reconnects (taking the board back) and works again.
    connect(first, server, takeover=True)
    assert capture(first)[0] == 0x40
    for rpc in (first, second):
        call(rpc, cmd="close")


def test_session_timeout_then_reconnect(board):
    regs, _ = board
    server = udp_fake.serve(regs, session_timeout=0.2)
    try:
        rpc, other = RpcServer(), RpcServer()
        connect(rpc, server)
        time.sleep(0.4)
        connect(other, server)  # the idle session expired: no takeover needed
        resp = call(rpc, cmd="capture_status")
        assert not resp["ok"]
        call(other, cmd="close")
        connect(rpc, server)
        assert capture(rpc)[0] == 0x40
        call(rpc, cmd="close")
    finally:
        server.stop()


def test_same_target_resolves_the_udp_port_default():
    fields = {"backend": "udp", "host": "Board.Local"}
    assert RpcServer._resolved_target(fields) == ("udp", "board.local", 0xFCA0)
    assert RpcServer._resolved_target({**fields, "port": 5000}) == ("udp", "board.local", 5000)


@pytest.mark.skipif(RpcGateway is None, reason="needs the [web] extra (fastapi)")
def test_remote_web_clients_may_use_a_udp_session(board):
    """The serial-port token rule does not cover a UDP session: it reaches the
    board over the network, as hw_server and OpenOCD sessions do."""
    _, server = board
    host, port = server.address
    gateway = RpcGateway()
    resp = gateway.call({"cmd": "connect", "backend": "udp", "host": host, "port": port},
                        serial_allowed=False)
    assert resp["ok"], resp
    assert gateway.call({"cmd": "capture_status"}, serial_allowed=False)["ok"]
    # Serial ports stay token-only.
    denied = gateway.call({"cmd": "connect", "backend": "serial", "serial_port": "COM9"},
                          serial_allowed=False)
    assert denied["type"] == "PermissionError"
    assert gateway.call({"cmd": "close"}, serial_allowed=False)["ok"]


def test_a_failed_stateless_command_never_ends_the_session(board):
    # scan_targets runs beside session commands (the web gateway takes no
    # lock for it), so a reconnect may be under way: only session commands
    # end a session the link dropped.
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    try:
        rpc._analyzer.transport.cancel()      # the link dropped it
        plain = rpc._handle

        def failing(req):
            if req.get("cmd") == "scan_targets":
                raise RuntimeError("no hw_server")
            return plain(req)

        rpc._handle = failing
        assert not call(rpc, cmd="scan_targets")["ok"]
        assert rpc._analyzer is not None and rpc.link_drops == 0
        resp = call(rpc, cmd="probe")         # a session command ends it
        assert not resp["ok"]
        assert rpc._analyzer is None and rpc.link_drops == 1
    finally:
        call(rpc, cmd="close")


def test_a_command_that_succeeds_without_the_link_fails(board):
    # Discovery swallows some probe errors: a takeover in the middle still
    # leaves the session gone, and the command must say so.
    _, server = board
    rpc = RpcServer()
    connect(rpc, server)
    try:
        plain = rpc._handle

        def swallowed(req):
            resp = plain(req)
            rpc._analyzer.transport.cancel()
            return resp

        rpc._handle = swallowed
        resp = call(rpc, cmd="probe")
        assert not resp["ok"] and "session ended" in resp["error"]
        assert rpc._analyzer is None and rpc.link_drops == 1
    finally:
        call(rpc, cmd="close")


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_cancel_as_a_connect_finishes_is_one_or_the_other(board, when):
    # A cancel that lands as a successful connect finishes either interrupts
    # it (the connect fails, the session is closed) or finds nothing to
    # cancel (the session stays and works): never both "cancelled" and a
    # dead session left installed.
    import threading

    _, server = board
    host, port = server.address
    rpc = RpcServer()
    out = {}

    def cancel():
        out["cancel"] = rpc.handle({"cmd": "cancel"})

    if when == "before":
        # After the command ran, before the final decision.
        plain_drop = rpc._link_dropped

        def link_dropped():
            cancel()
            return plain_drop()

        rpc._link_dropped = link_dropped
    else:
        # From another thread while the decision holds the lock.
        plain_finish = rpc._finish_call

        def finish(*args):
            th = threading.Thread(target=cancel)
            th.start()
            th.join(0.2)              # blocked on the registry lock
            out["thread"] = th
            plain_finish(*args)

        rpc._finish_call = finish
    resp = call(rpc, cmd="connect", backend="udp", host=host, port=port)
    if when == "after":
        out["thread"].join(5.0)
    try:
        if out["cancel"]["cancelled"]:
            assert not resp["ok"] and rpc._analyzer is None
        else:
            assert resp["ok"] and rpc._analyzer.transport.connected
            assert call(rpc, cmd="probe")["ok"]
        assert out["cancel"]["cancelled"] == (when == "before")
    finally:
        call(rpc, cmd="close")
