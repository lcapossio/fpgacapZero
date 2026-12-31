# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""``fcapz --udp``: option parsing, chain defaults, and EIO commands run end
to end against the software responder."""

from __future__ import annotations

import argparse
import contextlib
import io

import pytest

from fcapz import cli
from fcapz.broker import TargetSpec
from fcapz.eio import EIO_CORE_ID
from fcapz.udp_responder import UdpRegisterResponder, UdpResponderServer
from fcapz.udp_transport import DEFAULT_PORT, UdpRegisterTransport

EIO_XOR = 0xA5A5_5A5A


class EioRegisters:
    """A lone EIO core on the bus (no core manager); inputs = outputs ^ EIO_XOR."""

    def __init__(self) -> None:
        self.out = 0

    def read(self, addr: int) -> int:
        if addr == 0x0000:
            return EIO_CORE_ID
        if addr in (0x0004, 0x0008):
            return 32
        if addr == 0x0010:
            return self.out ^ EIO_XOR
        if addr == 0x0100:
            return self.out
        return 0

    def write(self, addr: int, value: int) -> None:
        if addr == 0x0100:
            self.out = value


def parse(argv):
    """Parse like main() does, up to building the transport."""
    args = cli.build_parser().parse_args(argv)
    assert cli._apply_udp(args, argv) is None
    return args


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("text, expected", [
    ("192.168.137.200", ("192.168.137.200", DEFAULT_PORT)),
    ("board.local:5000", ("board.local", 5000)),
    ("10.0.0.2:0x10", ("10.0.0.2", 16)),
])
def test_target_parses(text, expected):
    assert cli._udp_target(text) == expected


@pytest.mark.parametrize("text", ["", ":5000", "1.2.3.4:", "1.2.3.4:0", "1.2.3.4:70000",
                                  "1.2.3.4:abc", "::1", "[::1]:5000"])
def test_bad_target_is_refused_at_parse_time(text):
    with pytest.raises(argparse.ArgumentTypeError):
        cli._udp_target(text)


def test_udp_builds_the_udp_transport():
    args = parse(["--udp", "192.168.137.200:5000", "--udp-takeover", "probe"])
    assert args.backend == "udp"
    t = cli._make_transport(args)
    assert isinstance(t, UdpRegisterTransport)
    assert (t.host, t.port, t.takeover) == ("192.168.137.200", 5000, True)


@pytest.mark.parametrize("cmd, jtag, extra", [
    ("eio-read", 3, []), ("axi-read", 4, ["--addr", "0"]), ("uart-recv", 4, []),
])
def test_jtag_chain_defaults_are_kept(cmd, jtag, extra):
    assert parse([cmd, *extra]).chain == jtag


def test_eio_chain_defaults_to_one_over_udp():
    assert parse(["--udp", "10.0.0.2", "eio-read"]).chain == 1
    # An explicit chain is kept, and the transport then refuses it.
    assert parse(["--udp", "10.0.0.2", "eio-read", "--chain", "3"]).chain == 3


def test_ela_chain_stays_one():
    # The ELA commands' --chain is the global option, default 1 everywhere.
    assert parse(["probe"]).chain == 1
    assert parse(["--udp", "10.0.0.2", "probe"]).chain == 1


@pytest.mark.parametrize("argv, message", [
    (["--udp", "10.0.0.2", "--backend", "ftdi", "probe"], "--udp replaces --backend"),
    (["--udp", "10.0.0.2", "--backend=serial", "probe"], "--udp replaces --backend"),
    (["--udp", "10.0.0.2", "--bac", "ftdi", "probe"], "--udp replaces --backend"),
    (["--udp", "10.0.0.2", "--program", "x.bit", "probe"], "--program"),
    (["--udp", "10.0.0.2", "axi-read", "--addr", "0"], "raw DR scans"),
    (["--udp", "10.0.0.2", "uart-recv"], "raw DR scans"),
    (["--udp", "10.0.0.2", "openocd-bridge"], "does not take --udp"),
    (["--udp-takeover", "probe"], "--udp-takeover needs --udp"),
])
def test_conflicting_options_are_refused(argv, message):
    code, _, err = run(argv)
    assert code == 2
    assert message in err


def test_broker_spec_identifies_the_udp_target():
    args = parse(["--udp", "Board.Local:5000", "--udp-takeover", "probe"])
    spec = TargetSpec.from_args(args)
    assert spec.backend == "udp"
    assert spec.identity() == ("udp", "board.local", 5000)
    assert spec.settings() == (True,)
    # The runtime rebuilds the transport from the spec alone.
    rebuilt = cli._make_transport(argparse.Namespace(**spec.to_dict(), program=None))
    assert isinstance(rebuilt, UdpRegisterTransport)
    assert (rebuilt.host, rebuilt.port, rebuilt.takeover) == ("Board.Local", 5000, True)


def test_eio_commands_end_to_end():
    regs = EioRegisters()
    with UdpResponderServer(UdpRegisterResponder(regs)) as server:
        host, port = server.address
        target = ["--udp", f"{host}:{port}"]
        assert run([*target, "eio-write", "0x12345678"])[:2] == (0, "wrote 0x12345678\n")
        assert regs.out == 0x1234_5678
        code, out, _ = run([*target, "eio-read"])
        assert (code, out) == (0, f"0x{0x1234_5678 ^ EIO_XOR:X}\n")
        code, out, _ = run([*target, "eio-probe"])
        assert code == 0
        assert '"chain": 1' in out and '"in_w": 32' in out


def test_explicit_wrong_chain_fails_loudly():
    with UdpResponderServer(UdpRegisterResponder(EioRegisters())) as server:
        host, port = server.address
        code, _, err = run(["--udp", f"{host}:{port}", "eio-read", "--chain", "3"])
    assert code == 1
    assert "only chain 1" in err


def test_busy_target_points_at_takeover():
    regs = EioRegisters()
    with UdpResponderServer(UdpRegisterResponder(regs)) as server:
        host, port = server.address
        holder = UdpRegisterTransport(host, port=port)
        holder.connect()
        try:
            code, _, err = run(["--udp", f"{host}:{port}", "eio-read"])
            assert code == 1
            assert "held by another client" in err and "--udp-takeover" in err
            code, out, _ = run(["--udp", f"{host}:{port}", "--udp-takeover", "eio-read"])
            assert (code, out) == (0, f"0x{EIO_XOR:X}\n")
        finally:
            holder.close()


def test_closed_port_is_reported_as_unreachable():
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    code, _, err = run(["--udp", f"127.0.0.1:{port}", "probe"])
    assert code == 1
    assert "unreachable" in err
