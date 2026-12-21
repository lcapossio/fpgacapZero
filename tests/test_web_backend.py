# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Web backend tests: the JSON-RPC-over-HTTP gateway against a fake transport.

The web server speaks the same ``cmd`` protocol as ``python -m fcapz.rpc``, so
these drive ``POST /api/rpc`` with command dicts.  Skips cleanly when the
optional ``[web]`` deps (fastapi) or httpx aren't installed.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from fcapz.analyzer import expected_ela_version_reg  # noqa: E402
from fcapz.ejtagaxi import CMD_CONFIG  # noqa: E402
from fcapz.rpc import RpcServer  # noqa: E402
from fcapz.transport import OpenOcdTransport, Transport  # noqa: E402
from fcapz.web import create_app  # noqa: E402


class FakeTransport(Transport):
    """ELA identity at 0x0000 and a shared-chain EIO at base 0x8000."""

    def __init__(self) -> None:
        self.regs = {
            0x0000: expected_ela_version_reg(),  # ELA VERSION ('LA')
            0x0008: 0x4,  # STATUS: DONE set so capture completes immediately
            0x000C: 8,  # SAMPLE_W
            0x0010: 64,  # DEPTH
            0x001C: 0,
            0x00A4: 6,  # NUM_CHANNELS
            0x00E0: 0x3_01FF,  # COMPARE_CAPS
            0x8000: (4 << 16) | 0x494F,  # EIO VERSION ('IO')
            0x8004: 2,  # EIO IN_W
            0x8008: 6,  # EIO OUT_W
            0x8010: 0b01,  # EIO IN[0]
            0x8100: 0,  # EIO OUT[0]
        }
        self.data = list(range(10, 90))
        self.active_chain = 1

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def select_chain(self, chain: int) -> None:
        self.active_chain = chain

    # Chains carrying the debug cores' register windows. Real cores answer
    # only on their own USER chain; a chain-agnostic fake would make every
    # chain look populated once list_cores/connect scan across chains.
    CORE_CHAINS = (1,)

    def read_reg(self, addr: int) -> int:
        if addr < 0x8000 and self.active_chain not in self.CORE_CHAINS:
            return 0
        return self.regs.get(addr, 0)

    def write_reg(self, addr: int, value: int) -> None:
        self.regs[addr] = value
        if addr == 0x0004:  # CTRL: mirror the capture FSM in STATUS
            if value & 0x2:  # RESET -> verified idle (disarm)
                self.regs[0x0008] = 0
            elif value & 0x1:  # ARM -> "completes" immediately (DONE)
                self.regs[0x0008] = 0x4

    def read_block(self, addr: int, words: int):
        if addr == 0x0100:
            return self.data[:words]
        return [0] * words


class FakeSegmentTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.regs[0x00B8] = 2
        self.regs[0x0010] = 8
        self.segment = 0

    def write_reg(self, addr: int, value: int) -> None:
        super().write_reg(addr, value)
        if addr == 0x00C0:  # _ADDR_SEG_SEL
            self.segment = int(value)

    def read_block(self, addr: int, words: int):
        if addr == 0x0100:
            base = 0x10 if self.segment == 0 else 0x20
            return [base + i for i in range(words)]
        return [0] * words


class FakeAxiMonTransport(FakeTransport):
    """FakeTransport plus the AXI monitor identity/geometry registers."""

    def __init__(self, decode: bool = True) -> None:
        super().__init__()
        # AXI_MON_ID: "AM" magic | proto=1 (AXI4-Lite) | CAP_FLAGS bit0=DECODE_EN
        self.regs[0x00E8] = (0x414D << 16) | (1 << 8) | (1 if decode else 0)
        self.regs[0x00EC] = 32 | (32 << 8)  # AXI_GEOM: addr_w=32, data_w=32


def _client(monkeypatch, **app_kwargs) -> TestClient:
    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: FakeTransport())
    return TestClient(create_app(**app_kwargs))


def _rpc(client: TestClient, cmd: str, **kw):
    return client.post("/api/rpc", json={"cmd": cmd, **kw})


_GOWIN = {"backend": "openocd", "tap": "GW1NR-9C.tap", "ir_table": "gowin", "chain": 1}


def test_connect_then_probe(monkeypatch):
    c = _client(monkeypatch)
    r = _rpc(c, "connect", **_GOWIN)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    p = _rpc(c, "probe").json()
    assert p["ok"] is True
    assert p["probe"]["sample_width"] == 8
    assert p["probe"]["depth"] == 64


def test_connect_echoes_resolved_ir_table(monkeypatch):
    c = _client(monkeypatch)
    # Explicit preset is echoed verbatim.
    r = _rpc(c, "connect", **_GOWIN).json()
    assert r["ok"] is True and r["ir_table"] == "gowin"
    # Omitted preset: the server infers it from the tap name — the one
    # authoritative copy of that mapping (clients no longer duplicate it).
    r = _rpc(c, "connect", backend="openocd", tap="GW1NR-9C.tap", chain=1).json()
    assert r["ok"] is True and r["ir_table"] == "gowin"
    r = _rpc(c, "connect", backend="openocd", tap="xcku040.tap", chain=1).json()
    assert r["ok"] is True and r["ir_table"] == "ultrascale"
    r = _rpc(c, "connect", backend="openocd", tap="xc7a100t.tap", chain=1).json()
    assert r["ok"] is True and r["ir_table"] == "xilinx7"
    # USB-Blaster is Intel/Altera sld_virtual_jtag: no Xilinx IR preset, so the
    # session is labeled by vendor instead of defaulting to xilinx7.
    r = _rpc(c, "connect", backend="usb_blaster", tap="auto").json()
    assert r["ok"] is True and r["ir_table"] == "intel"


def test_capture_returns_samples(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    # The RPC protocol takes sample_width/depth explicitly (client reads them
    # from `probe` first), matching the hardware shape.
    r = _rpc(
        c, "capture", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64, timeout=0.2,
    ).json()
    assert r["ok"] is True, r
    assert r["sample_count"] == len(r["result"]["samples"])
    assert r["sample_count"] > 0


def test_capture_wait_reads_armed_capture(monkeypatch):
    """configure + arm + capture_wait: the poll returns the capture without
    re-arming, so clients can hold one hardware arm across many short polls."""
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    assert _rpc(
        c, "configure", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64,
    ).json()["ok"] is True
    assert _rpc(c, "arm").json()["ok"] is True
    r = _rpc(c, "capture_wait", timeout=0.2, include_vcd=True).json()
    assert r["ok"] is True, r
    assert r["sample_count"] > 0
    assert "$enddefinitions $end" in r["vcd"]


def test_capture_wait_requires_configure(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "capture_wait", timeout=0.1).json()
    assert r["ok"] is False
    assert "configure" in r["error"]


def test_disarm_soft_resets_to_idle(monkeypatch):
    """Stop-while-armed: disarm force-idles the core and reports ok."""
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "disarm").json()
    assert r["ok"] is True, r
    # The session stays usable afterwards.
    assert _rpc(c, "probe").json()["ok"] is True


def test_capture_include_vcd(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(
        c, "capture", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64, timeout=0.2, include_vcd=True,
    ).json()
    assert r["ok"] is True, r
    vcd = r["vcd"]
    # Valid-enough VCD for an embedded viewer (Surfer) to parse.
    assert "$timescale" in vcd
    assert "$enddefinitions $end" in vcd
    assert "$dumpvars" in vcd
    # Omitted by default so normal captures stay lean.
    bare = _rpc(
        c, "capture", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64, timeout=0.2,
    ).json()
    assert "vcd" not in bare


def test_capture_accepts_web_probe_defs_and_include_csv(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(
        c, "capture", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64, timeout=0.2, include_vcd=True, include_csv=True,
        probes=[{"name": "lo", "width": 4, "lsb": 0}, {"name": "hi", "width": 4, "lsb": 4}],
    ).json()
    assert r["ok"] is True, r
    assert " lo " in r["vcd"]
    assert " hi " in r["vcd"]
    assert "index,value" in r["csv"]


def test_capture_accepts_trigger_sequence(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(
        c, "capture", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64, timeout=0.2,
        sequence=[
            {
                "cmp_mode_a": 0,
                "value_a": "0x00",
                "mask_a": "0xFF",
                "is_final": True,
            }
        ],
    ).json()
    assert r["ok"] is False
    assert "trigger sequencer not present" in r["error"]


def test_segmented_capture_bundle(monkeypatch):
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeSegmentTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(
        c, "capture", pretrigger=0, posttrigger=0, channel=0,
        sample_width=8, depth=8, timeout=0.2, segments=True,
        include_vcd=True, include_csv=True,
    ).json()
    assert r["ok"] is True, r
    assert r["sample_count"] == 2
    assert len(r["result"]["segments"]) == 2
    assert len(r["segments"]) == 2
    assert "segment,index,value" in r["csv"]
    assert "$timescale" in r["vcd"]


def test_segmented_capture_vcd_contains_all_segments(monkeypatch):
    """include_vcd must return every segment's samples (concatenated, with a
    segment marker wire), not just segment 0's waveform."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeSegmentTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(
        c, "capture", pretrigger=0, posttrigger=0, channel=0,
        sample_width=8, depth=8, timeout=0.2, segments=True, include_vcd=True,
    ).json()
    assert r["ok"] is True, r
    vcd = r["vcd"]
    # FakeSegmentTransport: segment 0 samples start at 0x10, segment 1 at 0x20.
    assert f"b{0x10:08b} s" in vcd
    assert f"b{0x20:08b} s" in vcd
    assert " segment " in vcd  # boundary marker wire


def test_segmented_capture_honors_wide_format(monkeypatch):
    """format='vcd' (the client's >53-bit guard) must not attach JSON-number
    samples — a wide segmented capture downloaded as JSON would round."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeSegmentTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(
        c, "capture", pretrigger=0, posttrigger=0, channel=0,
        sample_width=8, depth=8, timeout=0.2, segments=True,
        format="vcd", include_vcd=True,
    ).json()
    assert r["ok"] is True, r
    assert r["format"] == "vcd"
    assert "result" not in r  # no JSON-number samples to mis-download
    assert all(s["format"] == "vcd" and "content" in s for s in r["segments"])
    assert "$timescale" in r["vcd"]


def test_capture_immediate(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    # "Trigger Immediate" rewrites the trigger to always-true; still returns samples.
    r = _rpc(
        c, "capture", pretrigger=2, posttrigger=4, channel=0,
        sample_width=8, depth=64, timeout=0.2, immediate=True,
    ).json()
    assert r["ok"] is True, r
    assert r["sample_count"] > 0


def test_errors_are_in_band_http_200(monkeypatch):
    c = _client(monkeypatch)
    r = _rpc(c, "capture", pretrigger=2, posttrigger=4)  # not connected
    assert r.status_code == 200  # JSON-RPC carries errors in-band
    body = r.json()
    assert body["ok"] is False
    assert "not connected" in body["error"]


def test_unknown_cmd_in_band(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    body = _rpc(c, "bogus").json()
    assert body["ok"] is False
    assert body["type"] == "ValueError"
    # BUG-298: no source path in a reply; trace is only "Type: message".
    assert body["trace"] == f"ValueError: {body['error']}"
    assert "File" not in body["trace"]


def test_eio_shared_chain_over_rpc(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "eio_connect", **_GOWIN, base_addr=0x8000).json()
    assert r["ok"] is True
    assert (r["in_w"], r["out_w"]) == (2, 6)
    assert r["base_addr"] == 0x8000
    assert _rpc(c, "eio_write", value=0x15).json()["ok"] is True
    rd = _rpc(c, "eio_read").json()
    assert rd["ok"] is True
    assert rd["value"] == 0b01  # the EIO input register


def test_scan_targets_openocd(monkeypatch):
    monkeypatch.setattr("fcapz.rpc.list_openocd_taps", lambda **kw: ["GW1NR-9C.tap"])
    c = _client(monkeypatch)
    r = _rpc(c, "scan_targets", backend="openocd").json()
    assert r["ok"] is True
    assert r["targets"] == ["GW1NR-9C.tap"]
    assert r["backend"] == "openocd"


def test_list_cores_reports_ela_and_eio(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "list_cores").json()
    assert r["ok"] is True
    cores = r["cores"]
    assert [x["type"] for x in cores] == ["ela", "eio"]
    ela = cores[0]
    assert ela["name"] == "Embedded Logic Analyzer" and ela["chain"] == 1
    assert ela["info"]["sample_width"] == 8 and ela["info"]["depth"] == 64
    eio = cores[1]
    assert eio["name"] == "Embedded I/O"
    assert eio["chain"] == 1 and eio["base_addr"] == 0x8000
    assert (eio["info"]["in_w"], eio["info"]["out_w"]) == (2, 6)


def test_discover_boards_only_returns_compatible(monkeypatch):
    """Aggregate compatible taps across ports; skip unreachable ports/incompatible taps."""
    import fcapz.analyzer as az

    taps_by_port = {6666: ["GW1NR-9C.tap", "dummy.tap"], 6668: ["xc7a100t.tap"]}

    def fake_list_taps(*, host, port, timeout_sec, register=None):
        if port not in taps_by_port:
            raise OSError("nothing listening")  # e.g. port 6667 has no OpenOCD
        return taps_by_port[port]

    def fake_probe(*, host, port, tap, chain, timeout_sec, register=None):
        if tap == "dummy.tap":
            return None  # present tap, but not an fcapz ELA
        return {
            "backend": "openocd", "host": host, "port": port, "tap": tap,
            "ir_table": "gowin" if tap.startswith("GW") else "xilinx7",
            "identity": {"sample_width": 8, "depth": 64, "num_channels": 6,
                         "version_major": 0, "version_minor": 4},
            "label": f"{tap} @ :{port}",
        }

    monkeypatch.setattr(az, "list_openocd_taps", fake_list_taps)
    monkeypatch.setattr(az, "_probe_openocd_board", fake_probe)

    boards = az.discover_boards(ports=[6666, 6667, 6668])
    assert [b["tap"] for b in boards] == ["GW1NR-9C.tap", "xc7a100t.tap"]
    assert {b["port"] for b in boards} == {6666, 6668}


def test_caller_waits_are_clamped(monkeypatch):
    """Huge caller-supplied timeouts must be clamped: in the web gateway each
    request holds a threadpool worker for its full wait."""
    from fcapz.rpc import _MAX_WAIT_SEC, _wait_sec

    assert _wait_sec({"timeout": 999999}, "timeout", 5.0) == _MAX_WAIT_SEC
    assert _wait_sec({"timeout": -3}, "timeout", 5.0) == 0.0
    assert _wait_sec({}, "timeout", 5.0) == 5.0

    captured = {}

    def fake_list_taps(*, host, port, timeout_sec, register=None):
        captured["timeout"] = timeout_sec
        return []

    monkeypatch.setattr("fcapz.rpc.list_openocd_taps", fake_list_taps)
    c = _client(monkeypatch)
    r = _rpc(c, "scan_targets", backend="openocd", timeout=999999).json()
    assert r["ok"] is True
    assert captured["timeout"] == _MAX_WAIT_SEC


def test_discover_boards_budget_caps_sweep(monkeypatch):
    """budget_sec bounds the whole sweep so the server can't outlive the web
    client's abort while holding the gateway lock."""
    import fcapz.analyzer as az

    clock = {"t": 0.0}

    class _FakeTime:
        @staticmethod
        def monotonic() -> float:
            return clock["t"]

    def fake_list_taps(*, host, port, timeout_sec, register=None):
        assert timeout_sec <= 5.0  # per-step timeout clamped to what's left
        clock["t"] += 5.0  # this port costs the full per-step timeout
        return []

    monkeypatch.setattr(az, "time", _FakeTime())
    monkeypatch.setattr(az, "list_openocd_taps", fake_list_taps)
    boards = az.discover_boards(
        ports=[6666, 6667, 6668, 6669], timeout_sec=5.0, budget_sec=6.0
    )
    assert boards == []
    assert clock["t"] == 10.0  # ports 3 and 4 were never probed


def test_discover_boards_rpc_forwards_budget(monkeypatch):
    captured = {}

    def fake_discover(*, host, ports, timeout_sec, budget_sec=None, register=None):
        captured["budget"] = budget_sec
        return []

    monkeypatch.setattr("fcapz.rpc.discover_boards", fake_discover)
    c = _client(monkeypatch)
    r = _rpc(c, "discover_boards", backend="openocd", port=6666, budget=12).json()
    assert r["ok"] is True
    assert captured["budget"] == 12.0


def test_discover_boards_rpc_expands_port_span(monkeypatch):
    calls = {}

    def fake_discover(*, host, ports, timeout_sec, budget_sec=None, register=None):
        calls["ports"] = ports
        return [{
            "backend": "openocd", "host": host, "port": ports[0],
            "tap": "GW1NR-9C.tap", "ir_table": "gowin",
            "identity": {"sample_width": 8, "depth": 64, "num_channels": 6,
                         "version_major": 0, "version_minor": 4},
            "label": "GW1NR-9C.tap @ :6666",
        }]

    monkeypatch.setattr("fcapz.rpc.discover_boards", fake_discover)
    c = _client(monkeypatch)
    r = _rpc(c, "discover_boards", backend="openocd", port=6666, port_span=3).json()
    assert r["ok"] is True
    assert r["backend"] == "openocd"
    assert [b["tap"] for b in r["boards"]] == ["GW1NR-9C.tap"]
    assert calls["ports"] == [6666, 6667, 6668]  # port_span -> sweep


def test_discover_boards_rpc_empty_when_none(monkeypatch):
    """No compatible boards -> ok with an empty list (caller fails only then)."""
    monkeypatch.setattr("fcapz.rpc.discover_boards", lambda **kw: [])
    c = _client(monkeypatch)
    r = _rpc(c, "discover_boards", backend="openocd").json()
    assert r["ok"] is True
    assert r["boards"] == []


def _local_client(monkeypatch, **app_kwargs) -> TestClient:
    """A TestClient whose peer looks like loopback, so openocd_* isn't guarded."""
    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: FakeTransport())
    return TestClient(create_app(**app_kwargs), client=("127.0.0.1", 50000))


class _FakeLauncher:
    def status(self):
        return {"enabled": True, "configs": ["brd"], "running": []}

    def start(self, *, name=None, port=6666, wait_sec=10.0):
        return {"started": True, "already_running": False, "port": port,
                "pid": 999, "config": name or "brd"}

    def stop(self, *, port=6666):
        return {"stopped": True, "port": port}

    def shutdown(self):
        pass


def test_openocd_stop_runs_under_session_lock():
    """openocd_stop kills the process the session may be using, so it must not
    run lock-free; start/status don't touch the live transport, so they may."""
    from fcapz.web.gateway import RpcGateway

    assert "openocd_stop" not in RpcGateway._LOCK_FREE_CMDS
    assert "openocd_start" in RpcGateway._LOCK_FREE_CMDS
    assert "openocd_status" in RpcGateway._LOCK_FREE_CMDS


def test_discover_boards_caps_port_span(monkeypatch):
    captured = {}

    def fake_discover(*, host, ports, timeout_sec, budget_sec=None, register=None):
        captured["ports"] = ports
        return []

    monkeypatch.setattr("fcapz.rpc.discover_boards", fake_discover)
    c = _client(monkeypatch)
    r = _rpc(c, "discover_boards", backend="openocd", port=6666, port_span=1000).json()
    assert r["ok"] is True
    assert len(captured["ports"]) == 64  # _MAX_DISCOVERY_PORTS


def test_discover_boards_rejects_invalid_port(monkeypatch):
    c = _client(monkeypatch)
    r = _rpc(c, "discover_boards", backend="openocd", port=99999).json()
    assert r["ok"] is False and "port out of range" in r["error"]


def test_host_header_rebinding_guard(monkeypatch):
    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: FakeTransport())
    c = TestClient(create_app(bind_host="127.0.0.1"))
    # A loopback Host is accepted.
    ok = c.post("/api/rpc", json={"cmd": "connect", **_GOWIN}, headers={"Host": "127.0.0.1:8000"})
    assert ok.json()["ok"] is True
    # A foreign Host (DNS-rebinding shape) is rejected.
    bad = c.post("/api/rpc", json={"cmd": "probe"}, headers={"Host": "evil.example"})
    assert bad.json()["ok"] is False and bad.json()["type"] == "PermissionError"


def test_host_header_guard_disabled_for_non_loopback_bind(monkeypatch):
    # Bound to 0.0.0.0 we can't allow-list external names, so any Host passes
    # (those deployments rely on --token instead).
    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: FakeTransport())
    c = TestClient(create_app(bind_host="0.0.0.0"))
    r = c.post("/api/rpc", json={"cmd": "connect", **_GOWIN}, headers={"Host": "anything.example"})
    assert r.json()["ok"] is True


def test_openocd_guard_localhost_only():
    from fcapz.web.app import _openocd_guard

    assert _openocd_guard({"cmd": "openocd_start"}, "10.0.0.5")["type"] == "PermissionError"
    assert _openocd_guard({"cmd": "openocd_start"}, "127.0.0.1") is None
    assert _openocd_guard({"cmd": "connect"}, "10.0.0.5") is None  # non-openocd unaffected


@pytest.mark.parametrize("field", ["program", "quartus_stp", "probe_file"])
def test_server_path_fields_are_refused_by_the_guard(field):
    from fcapz.web.app import _server_path_guard

    for value in ("/etc/passwd", "", 0):
        blocked = _server_path_guard({"cmd": "connect", field: value})
        assert blocked["type"] == "PermissionError", (field, value)
    assert _server_path_guard({"cmd": "connect", field: None}) is None
    assert _server_path_guard({"cmd": "connect"}) is None


@pytest.mark.parametrize(
    "req",
    [
        {"cmd": "connect", "backend": "usb_blaster", "quartus_stp": "calc.exe"},
        {"cmd": "eio_connect", "backend": "usb_blaster", "quartus_stp": "calc.exe"},
        {"cmd": "configure", "probe_file": "/etc/passwd"},
        {"cmd": "capture", "probe_file": "/etc/passwd"},
    ],
)
def test_server_files_and_programs_are_refused_on_both_endpoints(monkeypatch, req):
    """A web client must not choose the executable the server launches
    (``quartus_stp``) or a file it reads (``probe_file``)."""
    import json as _json

    built = []
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, r, **_: built.append(r) or FakeTransport()
    )
    loaded = []
    monkeypatch.setattr("fcapz.rpc.load_probe_file", lambda path: loaded.append(path))
    c = TestClient(create_app(), client=("127.0.0.1", 50000))
    r = c.post("/api/rpc", json=req).json()
    assert (r["ok"], r["type"]) == (False, "PermissionError")
    with c.websocket_connect("/api/ws") as ws:
        ws.send_text(_json.dumps(req))
        assert ws.receive_json()["type"] == "PermissionError"
    assert built == [] and loaded == []


def test_program_is_refused_for_every_web_client(monkeypatch):
    """``program`` would make the server open that path and reprogram the
    FPGA: refused on both endpoints, loopback clients included."""
    import json as _json

    built = []
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: built.append(req) or FakeTransport()
    )
    c = TestClient(create_app())
    req = {"cmd": "connect", **_GOWIN, "program": "design.fs", "request_id": 7}
    r = c.post("/api/rpc", json=req).json()
    assert (r["ok"], r["type"], r["request_id"]) == (False, "PermissionError", 7)
    with c.websocket_connect("/api/ws") as ws:
        ws.send_text(_json.dumps(req))
        r = ws.receive_json()
        assert (r["ok"], r["type"]) == (False, "PermissionError")
    assert built == []  # no transport was opened
    assert c.post("/api/rpc", json={"cmd": "connect", **_GOWIN}).json()["ok"] is True


def test_serial_allowed_needs_a_token_for_remote_clients():
    from fcapz.web.app import _serial_allowed

    assert not _serial_allowed("10.0.0.5", None)
    assert _serial_allowed("127.0.0.1", None)
    assert _serial_allowed("10.0.0.5", "s3cret")


class FakeSerialTransport(FakeTransport):
    transport_kind = "bytestream"


_SERIAL = {"backend": "serial", "serial_port": "COM_TEST"}


def _listed_ports(monkeypatch, *names):
    """Make the gateway see *names* as this machine's serial ports."""

    def resolve(name):
        for device in names:
            if device.casefold() == str(name or "").strip().casefold():
                return device
        raise ValueError(f"serial_port {name!r} is not a serial port on this machine")

    monkeypatch.setattr("fcapz.rpc.resolve_serial_port", resolve)


def _serial_app(monkeypatch, **app_kwargs):
    """One app, a loopback client and a remote one (TestClient's own peer)."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeSerialTransport()
    )
    _listed_ports(monkeypatch, "COM_TEST")
    app = create_app(**app_kwargs)
    return TestClient(app, client=("127.0.0.1", 50000)), TestClient(app)


def test_a_remote_client_cannot_name_a_serial_port(monkeypatch):
    local, remote = _serial_app(monkeypatch)
    for cmd, kw in (("list_serial_ports", {}), ("connect", _SERIAL)):
        r = _rpc(remote, cmd, **kw).json()
        assert r["ok"] is False and r["type"] == "PermissionError", cmd
    assert _rpc(local, "connect", **_SERIAL).json()["ok"] is True


def test_a_web_client_can_only_open_a_listed_serial_port(monkeypatch):
    """The serial transport opens serial_port as a device path: a file or a
    UNC path never reaches it, and a listed port is passed on as listed."""
    built = []
    monkeypatch.setattr(
        "fcapz.rpc.SerialTapTransport",
        lambda name, **_: built.append(name) or FakeSerialTransport(),
    )
    _listed_ports(monkeypatch, "COM_TEST")
    local = TestClient(create_app(), client=("127.0.0.1", 50000))
    for name in (r"\\attacker\share\x", "/etc/passwd", "", None):
        r = _rpc(local, "connect", backend="serial", serial_port=name).json()
        assert r["ok"] is False and "serial" in r["error"], name
    assert built == []
    assert _rpc(local, "connect", backend="serial", serial_port="com_test").json()["ok"]
    assert built == ["COM_TEST"]
    # Session commands repeating the connect fields are not re-resolved: a
    # close still ends the session after the adapter is gone.
    _listed_ports(monkeypatch)
    r = _rpc(local, "close", backend="serial", serial_port="COM_TEST").json()
    assert r["ok"] is True


def test_a_cancel_while_serial_ports_are_listed_stops_the_open(monkeypatch):
    """The port is resolved inside the tracked connect, so a cancel landing
    while the ports are being listed still keeps the port closed."""
    import threading

    from fcapz.web.gateway import RpcGateway

    listing, go_on = threading.Event(), threading.Event()

    def slow_resolve(name):
        listing.set()
        go_on.wait(5)
        return "COM_TEST"

    opened = []

    class Recorder(FakeSerialTransport):
        def connect(self):
            opened.append(True)

    monkeypatch.setattr("fcapz.rpc.resolve_serial_port", slow_resolve)
    monkeypatch.setattr("fcapz.rpc.SerialTapTransport", lambda name, **_: Recorder())
    gateway = RpcGateway()
    box = {}
    thread = threading.Thread(
        target=lambda: box.update(r=gateway.call({"cmd": "connect", **_SERIAL}))
    )
    thread.start()
    assert listing.wait(5)
    assert gateway.call({"cmd": "cancel"})["ok"] is True
    go_on.set()
    thread.join(5)
    assert box["r"]["ok"] is False
    assert opened == []


def test_rpc_post_refuses_a_cross_site_page(monkeypatch):
    """CORS only hides the reply; a simple cross-site POST must not act."""
    c = _client(monkeypatch)
    evil = {"origin": "https://evil.example"}
    r = c.post("/api/rpc", json={"cmd": "connect", **_GOWIN}, headers=evil).json()
    assert (r["ok"], r["type"]) == (False, "PermissionError")
    for origin in ("http://testserver", None):  # this server, or a script
        headers = {"origin": origin} if origin else {}
        r = c.post("/api/rpc", json={"cmd": "connect", **_GOWIN}, headers=headers)
        assert r.json()["ok"] is True, origin


def test_a_remote_client_cannot_drive_an_open_serial_session(monkeypatch):
    """capture / probe / close name no backend, but on a serial session they
    drive the serial port all the same."""
    local, remote = _serial_app(monkeypatch)
    assert _rpc(local, "connect", **_SERIAL).json()["ok"] is True

    for cmd in ("probe", "capture", "rebind", "close"):
        r = _rpc(remote, cmd).json()
        assert r["ok"] is False and r["type"] == "PermissionError", cmd
    # The JTAG backends cannot be used to close the serial session either.
    r = _rpc(remote, "connect", **_GOWIN).json()
    assert r["type"] == "PermissionError"
    with remote.websocket_connect("/api/ws") as ws:
        ws.send_json({"cmd": "probe"})
        assert ws.receive_json()["type"] == "PermissionError"

    assert _rpc(local, "probe").json()["ok"] is True


def test_an_authenticated_remote_client_may_drive_a_serial_session(monkeypatch):
    local, remote = _serial_app(monkeypatch, token="s3cret")
    auth = {"Authorization": "Bearer s3cret"}
    r = remote.post("/api/rpc", json={"cmd": "connect", **_SERIAL}, headers=auth)
    assert r.json()["ok"] is True
    r = remote.post("/api/rpc", json={"cmd": "probe"}, headers=auth)
    assert r.json()["ok"] is True


def test_a_jtag_session_is_not_serial_gated(monkeypatch):
    c = _client(monkeypatch)
    assert _rpc(c, "connect", **_GOWIN).json()["ok"] is True
    assert _rpc(c, "probe").json()["ok"] is True


# -- WebSocket Origin ---------------------------------------------------------

def _ws_refused(client, origin, host="testserver"):
    from starlette.websockets import WebSocketDisconnect

    headers = {"origin": origin, "host": host}
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/ws", headers=headers) as ws:
            ws.send_json({"cmd": "probe"})
            ws.receive_json()
    return exc.value.code == 1008


def _ws_served(client, origin):
    with client.websocket_connect("/api/ws", headers={"origin": origin}) as ws:
        ws.send_json({"cmd": "connect", **_GOWIN})
        return ws.receive_json()["ok"] is True


def test_ws_refuses_a_cross_site_page(monkeypatch):
    """CORS does not apply to WebSockets: without an Origin check any website
    the user has open could drive a token-less loopback server.  The page's
    handshake carries the server's real (loopback) Host, so the rebinding
    check lets it through; only Origin gives it away."""
    c = _local_client(monkeypatch, bind_host="127.0.0.1")
    host = "127.0.0.1:7373"
    assert _ws_refused(c, "https://evil.example", host)
    assert _ws_refused(c, "null", host)


def test_ws_serves_its_own_page_and_the_dev_proxy(monkeypatch):
    c = _local_client(monkeypatch)
    assert _ws_served(c, "http://testserver")         # same origin
    assert _ws_served(c, "http://localhost:5173")     # Vite dev proxy


def test_ws_same_origin_means_scheme_host_and_port(monkeypatch):
    """A plain-HTTP page on the same name is not the TLS server's origin."""
    from fcapz.web.app import _origin_ok

    def ok(origin, host, scheme):
        return _origin_ok(origin, host, "10.0.0.5", (), scheme)

    assert ok("https://board.example", "board.example", "wss")
    assert ok("https://board.example:443", "board.example", "wss")
    assert not ok("http://board.example", "board.example", "wss")
    assert not ok("https://board.example", "board.example", "ws")
    assert not ok("http://board.example:8080", "board.example", "ws")
    assert not ok("http://board.example:bad", "board.example", "ws")
    assert ok("http://[fd00::5]:7373", "[fd00::5]:7373", "ws")

    c = _client(monkeypatch)                          # remote peer, ws://
    assert _ws_refused(c, "https://testserver")
    assert _ws_served(c, "http://testserver:80")


def test_ws_loopback_origin_needs_a_loopback_client(monkeypatch):
    c = _client(monkeypatch)                          # remote peer
    assert _ws_refused(c, "http://localhost:5173")


def test_ws_serves_a_configured_cors_origin(monkeypatch):
    c = _client(monkeypatch, cors_origins=["https://ui.example"])
    assert _ws_served(c, "https://ui.example")


def test_is_loopback_forms():
    from fcapz.web.app import _is_loopback

    assert _is_loopback("127.0.0.1")
    assert _is_loopback("127.0.0.2")  # whole 127/8 block
    assert _is_loopback("::1")
    assert _is_loopback("localhost")
    # Dual-stack binds report local IPv4 clients as IPv4-mapped IPv6.
    assert _is_loopback("::ffff:127.0.0.1")
    assert not _is_loopback("192.168.1.10")
    assert not _is_loopback("::ffff:192.168.1.10")
    assert not _is_loopback("evil.example")
    assert not _is_loopback(None)


def test_ws_non_object_json_answers_in_band(monkeypatch):
    """Valid-JSON non-object payloads must get an in-band error, not kill the
    socket (the protocol promises errors arrive as {ok:false} envelopes)."""
    import json as _json

    c = _client(monkeypatch)
    with c.websocket_connect("/api/ws") as ws:
        for bad in ("42", '"probe"', "[1]"):
            ws.send_text(bad)
            r = ws.receive_json()
            assert r["ok"] is False and r["type"] == "TypeError"
        # The connection survives and still serves real requests.
        ws.send_text(_json.dumps({"cmd": "connect", **_GOWIN}))
        assert ws.receive_json()["ok"] is True


def test_ws_cancel_is_read_while_a_request_runs(monkeypatch):
    """BUG-292: the socket keeps reading during a request, so a cancel
    interrupts a blocked connect; replies match by request_id."""
    import threading

    entered, cancelled = threading.Event(), threading.Event()

    class _Hung(FakeTransport):
        def connect(self) -> None:
            entered.set()
            cancelled.wait(10)
            raise ConnectionError("transport cancelled")

        def cancel(self) -> None:
            cancelled.set()

    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: _Hung())
    c = TestClient(create_app())
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"cmd": "connect", "request_id": "c1", **_GOWIN})
        assert entered.wait(5)
        ws.send_json({"cmd": "cancel", "target": "c1", "request_id": "x1"})
        replies = {r["request_id"]: r for r in (ws.receive_json(), ws.receive_json())}
    assert replies["x1"]["cancelled"] is True
    assert replies["c1"]["ok"] is False


def test_ws_close_interrupts_its_own_request_in_flight(monkeypatch):
    """A close on the same socket as a hung connect interrupts it instead of
    queueing behind it."""
    import threading

    entered, cancelled = threading.Event(), threading.Event()

    class _Hung(FakeTransport):
        def connect(self) -> None:
            entered.set()
            cancelled.wait(10)
            raise ConnectionError("transport cancelled")

        def cancel(self) -> None:
            cancelled.set()

    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: _Hung())
    c = TestClient(create_app())
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"cmd": "connect", "request_id": "c1", **_GOWIN})
        assert entered.wait(5)
        ws.send_json({"cmd": "close", "request_id": "z1"})
        replies = {r["request_id"]: r for r in (ws.receive_json(), ws.receive_json())}
    assert cancelled.is_set()
    assert replies["c1"]["ok"] is False
    assert replies["z1"]["ok"] is True


def test_ws_close_drops_what_was_queued_behind_the_request_in_flight(monkeypatch):
    import threading

    entered, cancelled = threading.Event(), threading.Event()

    class _Hung(FakeTransport):
        def connect(self) -> None:
            entered.set()
            cancelled.wait(10)
            raise ConnectionError("transport cancelled")

        def cancel(self) -> None:
            cancelled.set()

    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: _Hung())
    c = TestClient(create_app())
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"cmd": "connect", "request_id": "c1", **_GOWIN})
        assert entered.wait(5)
        ws.send_json({"cmd": "connect", "request_id": "c2", **_GOWIN})
        ws.send_json({"cmd": "close", "request_id": "z1"})
        replies = {r["request_id"]: r for r in (ws.receive_json() for _ in range(3))}
    assert replies["c2"]["type"] == "RequestCancelled"
    assert replies["c1"]["ok"] is False
    assert replies["z1"]["ok"] is True


def test_ws_a_non_string_cmd_is_refused_and_the_socket_keeps_serving(monkeypatch):
    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: FakeTransport())
    c = TestClient(create_app())
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"cmd": [], "request_id": "bad"})
        bad = ws.receive_json()
        assert bad["ok"] is False and bad["request_id"] == "bad"
        ws.send_json({"cmd": "connect", **_GOWIN})
        assert ws.receive_json()["ok"] is True


def test_openocd_status_disabled_without_launcher(monkeypatch):
    c = _local_client(monkeypatch)
    r = _rpc(c, "openocd_status").json()
    assert r["ok"] is True and r["enabled"] is False and r["configs"] == []


def test_openocd_start_disabled_errors(monkeypatch):
    c = _local_client(monkeypatch)
    r = _rpc(c, "openocd_start").json()
    assert r["ok"] is False and "not enabled" in r["error"]


def test_openocd_start_blocked_for_remote_client(monkeypatch):
    # Default TestClient host is "testclient" (non-loopback) -> guarded off.
    c = _client(monkeypatch)
    r = _rpc(c, "openocd_start").json()
    assert r["ok"] is False and r["type"] == "PermissionError"


def test_openocd_start_stop_via_launcher(monkeypatch):
    c = _local_client(monkeypatch, openocd_launcher=_FakeLauncher())
    s = _rpc(c, "openocd_status").json()
    assert s["enabled"] is True and s["configs"] == ["brd"]
    st = _rpc(c, "openocd_start", name="brd", port=6666).json()
    assert st["ok"] is True and st["started"] is True and st["port"] == 6666
    sp = _rpc(c, "openocd_stop", port=6666).json()
    assert sp["ok"] is True and sp["stopped"] is True


def test_eio_discover_finds_shared_chain(monkeypatch):
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "eio_discover", **_GOWIN).json()
    assert r["ok"] is True, r
    assert r["discovered"] is True
    assert r["chain"] == 1
    assert r["base_addr"] == 0x8000
    assert (r["in_w"], r["out_w"]) == (2, 6)


def test_axi_mon_probe_reports_geometry_and_probes(monkeypatch):
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeAxiMonTransport(decode=True)
    )
    c = TestClient(create_app())
    _rpc(c, "connect", instance=2, **_GOWIN)
    r = _rpc(c, "axi_mon_probe").json()
    assert r["ok"] is True and r["present"] is True
    assert r["chain"] == 1  # the monitor is the connected core
    assert r["instance"] is None  # a direct monitor has no manager slot
    assert r["proto"] == "AXI4LITE"
    assert r["decode"] is True
    assert (r["addr_w"], r["data_w"]) == (32, 32)
    assert r["sample_width"] == 160  # 152 + 8-bit events word
    names = [p["name"] for p in r["probes"]]
    assert "awaddr" in names and "any_err" in names  # fields + decode events


def test_axi_mon_probe_absent_on_plain_ela(monkeypatch):
    """A plain ELA (no AXI_MON_ID magic) reports present=False, not an error."""
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "axi_mon_probe").json()
    assert r["ok"] is True and r["present"] is False


class FakeChainedAxiMonTransport(FakeTransport):
    """ELA on USER1 and USER2, AXI monitor identity only on USER2 (Arty shape)."""

    CORE_CHAINS = (1, 2)

    _AXI_REGS = {
        0x00E8: (0x414D << 16) | (1 << 8) | 1,
        0x00EC: 32 | (32 << 8),
    }

    def read_reg(self, addr: int) -> int:
        if addr in self._AXI_REGS:
            return self._AXI_REGS[addr] if self.active_chain == 2 else 0
        return super().read_reg(addr)


class FakeMonitorOnlyTransport(FakeChainedAxiMonTransport):
    """A monitor-only design: the sole ELA (an AXI monitor) lives on USER2."""

    CORE_CHAINS = (2,)


class FakeDe25AxiMonTransport(FakeTransport):
    """DE25-Nano shape: ELA on USER1, AXI monitor on sld_virtual_jtag 5.

    Unlike the Arty shape (monitor on USER2), the DE25 monitor sits on instance
    5, outside the old USER1/2 discovery sweep -- exercises _ELA_SCAN_CHAINS.
    """

    CORE_CHAINS = (1, 5)

    _AXI_REGS = {
        0x00E8: (0x414D << 16) | (1 << 8) | 1,
        0x00EC: 32 | (32 << 8),
    }

    def read_reg(self, addr: int) -> int:
        if addr in self._AXI_REGS:
            return self._AXI_REGS[addr] if self.active_chain == 5 else 0
        return super().read_reg(addr)


def test_axi_mon_probe_finds_monitor_on_other_chain(monkeypatch):
    """Connected to chain 1 while the monitor lives on chain 2: the probe
    still returns the monitor's full identity, with `chain` saying where it
    is, and leaves the session on its own chain."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeChainedAxiMonTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)  # explicit chain 1
    r = _rpc(c, "axi_mon_probe").json()
    assert r["ok"] is True and r["present"] is True
    assert r["chain"] == 2
    assert r["proto"] == "AXI4LITE"
    assert "awaddr" in [p["name"] for p in r["probes"]]
    # the session's own core is untouched by the scan
    probe = _rpc(c, "probe").json()
    assert probe["ok"] is True


def test_connect_autodetects_chain_when_omitted(monkeypatch):
    """No chain in the request: connect binds the first chain with an ELA and
    echoes it — a monitor-only design lands on USER2 with zero user input."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeMonitorOnlyTransport()
    )
    c = TestClient(create_app())
    r = _rpc(c, "connect", backend="openocd", tap="GW1NR-9C.tap").json()
    assert r["ok"] is True
    assert r["chain"] == 2  # autodetected
    mon = _rpc(c, "axi_mon_probe").json()
    assert mon["present"] is True and mon["decode"] is True
    assert mon["chain"] == 2


def test_connect_explicit_chain_is_honored(monkeypatch):
    """An explicit chain must never be second-guessed, even with no ELA on it."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeMonitorOnlyTransport()
    )
    c = TestClient(create_app())
    r = _rpc(c, "connect", backend="openocd", tap="GW1NR-9C.tap", chain=1).json()
    assert r["ok"] is True and r["chain"] == 1


def test_list_cores_reports_other_chain_monitor(monkeypatch):
    """Connected to the USER1 ELA, list_cores still reports the USER2 monitor
    so the UI can offer a one-click switch."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeChainedAxiMonTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)  # explicit chain 1
    cores = _rpc(c, "list_cores").json()["cores"]
    mon = [x for x in cores if x["type"] == "axi_mon"]
    assert len(mon) == 1 and mon[0]["chain"] == 2
    assert mon[0]["info"]["decode"] is True


def test_list_cores_reports_monitor_on_instance_5(monkeypatch):
    """The DE25-Nano AXI monitor sits on sld_virtual_jtag instance 5, outside
    the original USER1/2 sweep. Connected to the USER1 ELA, list_cores and
    axi_mon_probe must still surface the monitor on chain 5."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeDe25AxiMonTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)  # explicit chain 1 (the ELA)
    cores = _rpc(c, "list_cores").json()["cores"]
    mon = [x for x in cores if x["type"] == "axi_mon"]
    assert len(mon) == 1 and mon[0]["chain"] == 5
    assert mon[0]["info"]["decode"] is True
    r = _rpc(c, "axi_mon_probe").json()
    assert r["ok"] is True and r["present"] is True and r["chain"] == 5


def test_rebind_switches_chain_without_reconnect(monkeypatch):
    """Rebinding to the monitor's chain hops the tap on the live transport:
    no new transport is built and no reconnect happens, yet the session is now
    bound to the USER2 core."""
    transport = FakeChainedAxiMonTransport()
    built: list = []
    connects = {"n": 0}
    orig_connect = transport.connect

    def counting_connect() -> None:
        connects["n"] += 1
        orig_connect()

    transport.connect = counting_connect  # type: ignore[assignment]

    def build(self, req):  # noqa: ANN001 - test stub
        built.append(req)
        return transport

    monkeypatch.setattr(RpcServer, "_build_transport", build)
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)  # explicit chain 1
    assert len(built) == 1 and connects["n"] == 1
    r = _rpc(c, "rebind", chain=2).json()
    assert r["ok"] is True and r["chain"] == 2
    assert r["probe"]["core_id"] == 0x4C41
    # No teardown/reopen: same transport instance, no extra connect() call.
    assert len(built) == 1 and connects["n"] == 1
    # The session is now the USER2 core — axi_mon_probe answers on the
    # connected chain.
    mon = _rpc(c, "axi_mon_probe").json()
    assert mon["present"] is True and mon["chain"] == 2


def test_rebind_same_chain_is_a_noop_reprobe(monkeypatch):
    """Rebinding to the current chain just re-probes; it never rebuilds."""
    c = _client(monkeypatch)
    _rpc(c, "connect", **_GOWIN)  # chain 1
    r = _rpc(c, "rebind", chain=1).json()
    assert r["ok"] is True and r["chain"] == 1 and r["probe"]["core_id"] == 0x4C41


def test_rebind_requires_connection(monkeypatch):
    """Rebind before any connect is an error, not a silent transport build."""
    c = _client(monkeypatch)
    r = _rpc(c, "rebind", chain=2).json()
    assert r["ok"] is False and "not connected" in r["error"]


class FakeElaAndBridgeTransport(FakeTransport):
    """ELA on USER1 plus an EJTAG-AXI bridge (identity only) on USER4.

    The bridge speaks the 72-bit pipelined CONFIG DR — each scan returns the
    *previous* command's result — so identity reads lag one scan, matching the
    real hardware `EjtagAxiController.attach` decode.
    """

    _BRIDGE_CONFIG = {
        0x0000: (0x01 << 24) | (0x02 << 16) | 0x4A58,  # VERSION: v1.2, "JX"
        0x002C: (0x0F << 16) | 0x2020,  # FEATURES: addr_w=32, data_w=32, fifo=16
    }

    def __init__(self) -> None:
        super().__init__()
        self._prev_cfg_addr: int | None = None

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        # The bridge only lives on USER4 — other chains shift into nothing.
        if self.active_chain != 4:
            self._prev_cfg_addr = None
            return 0
        addr = bits & 0xFFFFFFFF
        cmd = (bits >> 68) & 0xF
        # Pipelined: answer with the register the *previous* CONFIG read named.
        rdata = (
            self._BRIDGE_CONFIG.get(self._prev_cfg_addr, 0)
            if self._prev_cfg_addr is not None
            else 0
        )
        self._prev_cfg_addr = addr if cmd == CMD_CONFIG else None
        # status=0 (never busy), resp=0 -> rdata is the whole payload.
        return rdata & 0xFFFFFFFF


def test_ejtag_axi_probe_detects_bridge_on_user4(monkeypatch):
    """Connected to the USER1 ELA, ejtag_axi_probe finds the bridge on USER4
    via its own CONFIG scan and reports its identity, leaving the ELA session
    untouched."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeElaAndBridgeTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)  # ELA on chain 1
    r = _rpc(c, "ejtag_axi_probe").json()
    assert r["ok"] is True and r["present"] is True
    assert r["chain"] == 4
    assert r["core_id"] == 0x4A58
    assert r["addr_w"] == 32 and r["data_w"] == 32 and r["fifo_depth"] == 16
    assert r["version_major"] == 1 and r["version_minor"] == 2
    # The ELA session is unaffected by the bridge probe.
    assert _rpc(c, "probe").json()["ok"] is True


def test_ejtag_axi_probe_honors_explicit_chains(monkeypatch):
    """A caller can point the probe at a specific chain set."""
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeElaAndBridgeTransport()
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)
    # The bridge is only on 4 — scanning just chain 3 must not find it.
    assert _rpc(c, "ejtag_axi_probe", chains=[3]).json()["present"] is False
    assert _rpc(c, "ejtag_axi_probe", chains=[3, 4]).json()["chain"] == 4


def test_ejtag_axi_probe_absent_without_bridge(monkeypatch):
    """No bridge on the target -> {present: False}, no error."""
    c = _client(monkeypatch)  # plain FakeTransport, no raw DR access
    _rpc(c, "connect", **_GOWIN)
    r = _rpc(c, "ejtag_axi_probe").json()
    assert r["ok"] is True and r["present"] is False


def test_list_cores_reports_axi_mon(monkeypatch):
    monkeypatch.setattr(
        RpcServer, "_build_transport", lambda self, req, **_: FakeAxiMonTransport(decode=False)
    )
    c = TestClient(create_app())
    _rpc(c, "connect", **_GOWIN)
    cores = _rpc(c, "list_cores").json()["cores"]
    mon = [x for x in cores if x["type"] == "axi_mon"]
    assert len(mon) == 1
    assert mon[0]["name"] == "AXI Monitor"
    assert mon[0]["info"]["proto"] == "AXI4LITE"
    assert mon[0]["info"]["decode"] is False
    assert mon[0]["info"]["sample_width"] == 152


def test_ir_table_mapping():
    assert RpcServer._ir_table("xilinx7") is None
    assert RpcServer._ir_table("gowin") is not None
    assert RpcServer._ir_table("polarfire") == OpenOcdTransport.IR_TABLE_POLARFIRE


def test_build_transport_openocd_burst_defaults():
    rpc = RpcServer()
    pf = rpc._build_transport({"backend": "openocd", "tap": "MPFS095T.tap"})
    assert pf.burst and pf.single_chain_burst
    assert not rpc._build_transport({"backend": "openocd", "tap": "xc7a100t.tap"}).burst
    off = rpc._build_transport({"backend": "openocd", "tap": "MPFS095T.tap", "burst": False})
    assert not off.burst
    two = rpc._build_transport(
        {"backend": "openocd", "tap": "xc7a100t.tap", "burst": True,
         "single_chain_burst": False}
    )
    assert two.burst and not two.single_chain_burst


def test_build_transport_ftdi():
    from fcapz.ftdi_transport import FtdiMpsseTransport

    rpc = RpcServer()
    req = {"backend": "ftdi", "hardware": "Embedded FlashPro5 A", "tap": "auto"}
    assert RpcServer._resolved_ir_name(req) == "auto"
    t = rpc._build_transport(req)
    assert isinstance(t, FtdiMpsseTransport)
    assert t.device == "Embedded FlashPro5 A"
    assert t.ir_table == {} and t._burst_arg is None
    t = rpc._build_transport({"backend": "ftdi", "ir_table": "polarfire", "burst": False})
    assert t.ir_table == OpenOcdTransport.IR_TABLE_POLARFIRE
    assert t.device is None and t._burst_arg is False


def test_discovery_infers_polarfire_from_tap_name():
    from fcapz.analyzer import _DISCOVERY_IR_TABLES, _infer_ir_table_name

    for tap in ("MPFS095T.tap", "mpf300t.tap"):
        assert _infer_ir_table_name(tap) == "polarfire"
    assert _infer_ir_table_name("ecp5.tap") == "ecp5"
    assert _infer_ir_table_name("LFE5U-25F.tap") == "ecp5"
    assert _infer_ir_table_name("trion-t20.tap") == "efinix"
    assert _infer_ir_table_name("xc7a100t.tap") == "xilinx7"
    assert _DISCOVERY_IR_TABLES["ecp5"] == OpenOcdTransport.IR_TABLE_ECP5
    assert _DISCOVERY_IR_TABLES["polarfire"] == OpenOcdTransport.IR_TABLE_POLARFIRE
    assert RpcServer._ir_table("ultrascale") is not None
    assert RpcServer._ir_table("efinix") == OpenOcdTransport.IR_TABLE_EFINIX
    assert RpcServer._ir_table("trion") == OpenOcdTransport.IR_TABLE_EFINIX
    assert RpcServer._ir_table("ecp5") == OpenOcdTransport.IR_TABLE_ECP5
    assert RpcServer._ir_table("lattice") == OpenOcdTransport.IR_TABLE_ECP5
    with pytest.raises(ValueError):
        RpcServer._ir_table("bogus")


def test_version_endpoint(monkeypatch):
    from fcapz import __version__

    c = _client(monkeypatch)
    r = c.get("/api/version")  # public metadata, no token required
    assert r.status_code == 200
    assert r.json()["version"] == __version__


def test_logs_endpoint_returns_captured_records(monkeypatch):
    import logging

    c = _client(monkeypatch)
    # A record emitted on the fcapz logger after the app installed its ring
    # handler must show up in /api/logs with its level and message.
    logging.getLogger("fcapz.transport.quartus_stp").warning("burst fallback 42")
    r = c.get("/api/logs")
    assert r.status_code == 200
    body = r.json()
    assert "lines" in body and "next" in body
    msgs = [ln["msg"] for ln in body["lines"]]
    assert any("burst fallback 42" in m for m in msgs), body
    hit = next(ln for ln in body["lines"] if "burst fallback 42" in ln["msg"])
    assert hit["level"] == "WARNING"
    # Incremental: since=next returns nothing new until another record arrives.
    assert c.get(f"/api/logs?since={body['next']}").json()["lines"] == []


def test_logs_endpoint_requires_token_when_set(monkeypatch):
    c = _client(monkeypatch, token="sekret")
    assert c.get("/api/logs").status_code == 401
    ok = c.get("/api/logs", headers={"Authorization": "Bearer sekret"})
    assert ok.status_code == 200


def test_surfer_viewer_is_mounted(monkeypatch):
    import os

    from fcapz.web.app import _default_surfer_dir

    if not os.path.isdir(_default_surfer_dir()):
        pytest.skip("vendored Surfer build not present")
    c = _client(monkeypatch)
    r = c.get("/surfer/index.html")
    assert r.status_code == 200
    assert "integration.js" in r.text  # the postMessage LoadUrl bridge
    assert "serviceWorker" not in r.text  # SW registration stripped for offline embed
    w = c.get("/surfer/surfer_bg.wasm")
    assert w.status_code == 200
    assert w.headers["content-type"] == "application/wasm"


def test_token_auth(monkeypatch):
    c = _client(monkeypatch, token="secret")
    assert c.post("/api/rpc", json={"cmd": "probe"}).status_code == 401
    ok = c.post(
        "/api/rpc", json={"cmd": "probe"}, headers={"Authorization": "Bearer secret"}
    )
    assert ok.status_code == 200


def test_build_config_parses_wide_bit_vectors_without_rounding():
    """Wide trigger/stor-qual values must survive as base-prefixed strings.

    A JS ``Number`` is exact only to 53 bits, so the web path sends bit vectors
    as strings; the backend must parse them without rounding (regression for
    160-bit AXI-sample triggers).
    """
    big = (0xDEAD_BEEF_CAFE_F00D << 96) | 0x1234_5678_9ABC_DEF0_1122_3344
    mask = (1 << 160) - 1
    assert big > 2**53  # beyond JS-safe integer range
    cfg = RpcServer._build_config(
        {
            "trigger_mode": "value_match",
            "trigger_value": hex(big),
            "trigger_mask": hex(mask),
            "sample_width": 160,
            "stor_qual_value": hex(big),
            "stor_qual_mask": hex(mask),
        }
    )
    assert cfg.trigger.value == big
    assert cfg.trigger.mask == mask
    assert cfg.stor_qual_value == big
    assert cfg.stor_qual_mask == mask


def test_build_config_trigger_value_backward_compatible():
    """Plain ints and decimal strings still parse (older clients unaffected)."""
    assert RpcServer._build_config({"trigger_value": 255}).trigger.value == 255
    assert RpcServer._build_config({"trigger_value": "255"}).trigger.value == 255
    assert RpcServer._build_config({"trigger_value": "0x1F"}).trigger.value == 0x1F


def test_connect_tears_down_stale_side_sessions(monkeypatch):
    """Reconnect without `close` must release stale EIO/AXI/UART, not just the ELA."""

    class _Sess:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(RpcServer, "_build_transport", lambda self, req, **_: FakeTransport())
    srv = RpcServer()
    old_analyzer = _Sess()
    srv._analyzer = old_analyzer
    srv._eio = _Sess()
    srv._axi = _Sess()
    srv._uart = _Sess()
    stale = [srv._eio, srv._axi, srv._uart]

    srv.handle({**_GOWIN, "cmd": "connect"})

    assert old_analyzer.closed and all(s.closed for s in stale)
    assert srv._eio is None and srv._axi is None and srv._uart is None
    assert srv._analyzer is not None  # a fresh session replaced them


def test_close_tears_down_all_hardware_sessions():
    """`close` (web/GUI Disconnect) must release EIO/AXI/UART, not just the ELA."""

    class _Sess:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    srv = RpcServer()
    srv._analyzer = _Sess()
    srv._eio = _Sess()
    srv._axi = _Sess()
    srv._axi_transport = _Sess()
    srv._uart = _Sess()
    srv._uart_transport = _Sess()
    analyzer, eio, axi, uart = srv._analyzer, srv._eio, srv._axi, srv._uart

    assert srv.handle({"cmd": "close"})["ok"] is True

    assert analyzer.closed and eio.closed and axi.closed and uart.closed
    assert srv._analyzer is None and srv._eio is None
    assert srv._axi is None and srv._axi_transport is None
    assert srv._uart is None and srv._uart_transport is None


def test_close_releases_bare_transport_from_partial_connect():
    """A transport opened without its controller (partial connect) is closed too."""

    class _Sess:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    srv = RpcServer()
    srv._axi_transport = _Sess()
    srv._uart_transport = _Sess()
    axi_t, uart_t = srv._axi_transport, srv._uart_transport

    srv.handle({"cmd": "close"})

    assert axi_t.closed and uart_t.closed
    assert srv._axi_transport is None and srv._uart_transport is None


class _FakeEio:
    def __init__(self, value: int = 0) -> None:
        self.value = value
        self.written: int | None = None

    def read_inputs(self) -> int:
        return self.value

    def write_outputs(self, v: int) -> None:
        self.written = v


def test_eio_wide_value_round_trips_via_value_hex_and_hex_string_write():
    """Multiword EIO (>53 bits) survives JSON via value_hex / hex-string write."""
    wide = (1 << 80) | (1 << 40) | 1  # bits set above 53 and above 31
    assert wide > 2**53

    srv = RpcServer()
    srv._analyzer = object()  # eio_* runs after the connected-analyzer guard
    srv._eio = _FakeEio(wide)

    rd = srv.handle({"cmd": "eio_read"})
    assert int(rd["value_hex"], 16) == wide  # full width preserved
    assert rd["value"] == wide  # numeric field kept for back-compat

    srv.handle({"cmd": "eio_write", "value": hex(wide)})
    assert srv._eio.written == wide  # hex string parsed exactly


def test_eio_write_accepts_plain_int_backward_compatible():
    srv = RpcServer()
    srv._analyzer = object()
    srv._eio = _FakeEio()
    srv.handle({"cmd": "eio_write", "value": 0x15})
    assert srv._eio.written == 0x15
