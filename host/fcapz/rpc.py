# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import base64
import collections
import json
import logging
import queue
import threading
from typing import Any, Callable, Dict, Optional

from .analyzer import (
    Analyzer,
    CaptureConfig,
    CaptureNotReady,
    ProbeSpec,
    SequencerStage,
    TriggerConfig,
    _ADDR_CTRL,
    _ADDR_SEG_SEL,
    _infer_ir_table_name,
    discover_boards,
)
from .axi_decode import decode_axi, looks_like_axi
from .axi_monitor import AXI_MON_MAGIC, AxiMonitor
from .discovery import discover_cores, find_axi_monitor
from .eio import _ADDR_OUT_BASE, EioController, default_eio_chains, discover_eio
from .ejtagaxi import AxiAnalyzerTransport, EjtagAxiController
from .ejtaguart import EjtagUartController
from .events import ProbeDefinition, summarize
from .openocd_launcher import OpenOcdLauncher
from .probes import load_probe_file
from .udp_transport import DEFAULT_PORT as UDP_DEFAULT_PORT
from .udp_transport import UdpRegisterTransport
from .transport import (
    OpenOcdTransport,
    openocd_burst_default,
    QuartusStpTransport,
    SerialTapTransport,
    Transport,
    XilinxHwServerTransport,
    hw_server_chain_shape_kwargs,
    list_openocd_taps,
    list_serial_ports,
    list_xilinx_hw_server_targets,
    register_pipe_identity,
    resolve_serial_port,
    validate_baudrate,
)

_SCHEMA_VERSION = "1.2"

_log = logging.getLogger("fcapz.rpc")


class RpcError(RuntimeError):
    """A request the session cannot serve in its current state.

    A distinct type so a caller can tell "you asked for the wrong thing" from
    "this server has a bug". Both used to arrive as a bare ``RuntimeError``,
    which left the MCP layer classifying an ordinary "not connected" as an
    internal error and telling the agent to report a bug.
    """


class NotConnectedError(RpcError):
    """No session is open for the core the request names."""


class NotEnabledError(RpcError):
    """The feature exists but this server was not started with it turned on."""


class RequestCancelled(RpcError):
    """A ``cancel`` command stopped this request, or stopped it before it ran."""

    #: Lets helpers that swallow per-item failures (board auto-discovery)
    #: tell a cancel apart without importing this module.
    cancels_request = True


# Commands that touch no session (the web gateway runs them without its lock).
# Cancelling one touches only what it opened, never the session.
_STATELESS_CMDS = frozenset(
    {"scan_targets", "openocd_start", "openocd_status", "list_serial_ports"}
)

# How many cancelled request ids are kept for requests that had not started
# when their cancel arrived (queued behind the gateway lock).
_CANCELLED_IDS_KEPT = 64

# Commands that start or end a session (the analyzer's, or a side
# controller's): each bumps session_epoch when it finishes.
_EPOCH_CMDS = frozenset(
    {
        "connect",
        "close",
        "eio_connect",
        "eio_discover",
        "eio_close",
        "axi_connect",
        "axi_close",
        "uart_connect",
        "uart_close",
    }
)


class _Call:
    """One running :meth:`RpcServer.handle` call, as ``cancel`` sees it."""

    __slots__ = ("session", "serial", "opened", "cancelled")

    def __init__(self, session: bool, serial: bool) -> None:
        self.session = session  # acts on the shared session
        self.serial = serial  # names the serial backend
        self.opened: list[Any] = []  # handles it registered
        self.cancelled = False

# Upper bound on how many TCL ports discover_boards will sweep in one request,
# so an over-large port_span / ports list can't trigger a huge scan.
_MAX_DISCOVERY_PORTS = 64

# Hard ceiling on caller-supplied waits (capture timeouts, scans, OpenOCD
# start). In the web gateway each request holds a threadpool worker for its
# full wait, so a handful of huge timeouts would pin every worker and hang the
# server for all clients. 300 s is far above any legitimate interactive wait.
_MAX_WAIT_SEC = 300.0


def _wait_sec(req: Dict[str, Any], key: str, default: float) -> float:
    return min(max(0.0, float(req.get(key, default))), _MAX_WAIT_SEC)


def _valid_port(value: Any) -> int:
    p = int(value)
    if not (1 <= p <= 65535):
        raise ValueError(f"port out of range (1-65535): {p}")
    return p


# fcapz debug-core magic (VERSION[15:0], ASCII) -> friendly name, for list_cores.
_CORE_NAMES = {
    0x4C41: "Embedded Logic Analyzer",
    0x494F: "Embedded I/O",
    0x434D: "Core Manager",
    0x4A58: "EJTAG-AXI bridge",
    0x4A55: "EJTAG-UART",
    0x414D: "AXI Monitor",
}

# Auto-discovery sweep for ELA / AXI-monitor cores. USER1/2 carry the ELA
# control/data; some reference designs place an AXI monitor on a higher
# sld_virtual_jtag instance (the DE25-Nano monitor is on instance 5). All of
# these speak the ELA register DR protocol, so probing them is a read-only
# identity check -- a chain with no such core, or no such instance, simply
# reports no identity and is skipped. The EJTAG-AXI bridge (canonically chain 4)
# speaks a different DR protocol and is deliberately excluded so it never sees a
# stray ELA read frame.
_ELA_SCAN_CHAINS = (1, 2, 5)


def _scan_chains(transport, chains=_ELA_SCAN_CHAINS) -> tuple[int, ...]:
    """*chains* minus the ones this transport says are not register interfaces.

    A byte-stream TAP bridge dedicates one chain to the burst reader's data DR
    (see ``TapBridgeTransport.unprobeable_chains``); probing it would be the
    wrong protocol on that chain and could report a core that is not there.
    """
    blocked = getattr(transport, "unprobeable_chains", ())
    return tuple(c for c in chains if c not in blocked)


class RpcServer:
    def __init__(
        self,
        openocd_launcher: OpenOcdLauncher | None = None,
        quartus_stp_path: str | None = None,
        *,
        confine_serial_ports: bool = False,
    ):
        # True: a serial connect opens only a port the OS lists (see
        # resolve_serial_port), never another path a client names.  The web
        # gateway sets it, since it serves remote clients.
        self.confine_serial_ports = confine_serial_ports
        self._analyzer: Analyzer | None = None
        # Target fields of the connect that opened the analyzer's transport.
        self._analyzer_target: Dict[str, Any] = {}
        self._eio: EioController | None = None
        # True when the EIO borrows the analyzer's transport (a core-manager
        # slot): dropping it must not close the analyzer's session.
        self._eio_shared = False
        self._axi: EjtagAxiController | None = None
        self._axi_transport: Transport | None = None
        self._axi_info: Dict[str, Any] = {}
        self._axi_target: Dict[str, Any] = {}
        self._axi_shared = False
        self.axi_core_write_guard: Callable[[int], None] | None = None
        self._uart: EjtagUartController | None = None
        self._uart_transport: Transport | None = None
        # Transports a running command built but has not yet installed in a
        # session field (they are still connecting or probing).  cancel_active
        # runs on another thread and must reach them too, without taking any
        # lock a command holds: writers replace this tuple whole under
        # _opening_lock, and readers just read the attribute.  Each handle()
        # call removes only the transports it opened (its _Call.opened): the
        # web gateway runs some commands concurrently with a blocked one.
        self._opening: tuple[Any, ...] = ()
        self._opening_lock = threading.Lock()
        self._invocation = threading.local()
        # Cancel bookkeeping, all under _opening_lock (held only briefly,
        # never across I/O).  _calls holds every running call, _in_flight the
        # ones carrying each request_id.  A cancel marks the calls it names;
        # a marked call registers no new transport and fails when it returns.
        # _cancelled_ids remembers requests cancelled before they started,
        # _finished_ids the last ones to finish (a late cancel for one of
        # those is not remembered).
        self._calls: list[_Call] = []
        self._in_flight: Dict[Any, list[_Call]] = {}
        self._cancelled_ids: list[Any] = []
        self._finished_ids: collections.deque = collections.deque(maxlen=_CANCELLED_IDS_KEPT)
        # Bumped when a command that starts or ends a session finishes, and
        # when a cancel ends one: a cancel naming an older epoch is for a
        # session that is gone, and does nothing.
        self._session_epoch = 0
        # Sessions ended because their transport dropped them (see
        # _link_dropped): read by the MCP server to stop reporting them.
        self.link_drops = 0
        # Optional server-managed OpenOCD (None = the openocd_* commands are
        # disabled and report so). Configured only by the web server launch.
        self._openocd_launcher = openocd_launcher
        # Optional quartus_stp override for USB-Blaster connects. When a request
        # omits "quartus_stp", this server default is used; when both are None
        # the transport auto-detects (PATH / $QUARTUS_ROOTDIR / install roots).
        self._quartus_stp_path = quartus_stp_path

    @staticmethod
    def _ok(**payload: Any) -> Dict[str, Any]:
        return {"ok": True, "schema_version": _SCHEMA_VERSION, **payload}

    def _ensure_analyzer(self) -> Analyzer:
        if self._analyzer is None:
            raise NotConnectedError("not connected")
        return self._analyzer

    def _drop_eio(self) -> None:
        """Forget the EIO session, closing its transport only if it owns one."""
        eio, shared = self._eio, self._eio_shared
        self._eio = None
        self._eio_shared = False
        if eio is not None and not shared:
            eio.close()
    # Where each held object keeps its transport. A controller is asked for
    # its own attribute rather than being closed directly, because cancelling
    # has to reach the thing that is actually blocked -- the socket or the
    # child process -- not the wrapper around it.
    _TRANSPORT_ATTRS = ("transport", "_t", "_transport")

    def _new_transport(self, req: Dict[str, Any], *, side: bool = False) -> Transport:
        """Build a transport and register it for cancellation until the
        command that built it returns.

        *side* marks an EIO/AXI/UART controller's own transport, a SECOND one
        alongside the analyzer's.  On a JTAG probe that is fine -- the probe
        daemon multiplexes them.  A serial bridge owns its port exclusively,
        so a second one can only fail, and with the OS's error rather than
        ours.  Say so plainly instead.  (An EIO on the session's own port
        shares the analyzer's transport and never gets here.)
        """
        if side:
            self._refuse_serial_side(req)
            # Only the session's connect programs the FPGA: a side controller
            # reprogramming it would wipe the cores the session is using.
            req = {k: v for k, v in req.items() if k != "program"}
        transport = self._build_transport(req)
        self._register_opening(transport)
        return transport

    @staticmethod
    def _refuse_serial_side(req: Dict[str, Any]) -> None:
        """Raise if *req* would open a side transport on the serial backend.
        Callers that replace a controller check this before dropping the old
        one, so a refused reconnect keeps it."""
        if req.get("backend") == "serial":
            raise ValueError(
                "the serial backend does not support EIO/AXI/UART side "
                "connections on their own transport: the analyzer holds the "
                "port exclusively, so a second connection to it cannot be opened"
            )
        if req.get("backend") == "udp":
            raise ValueError(
                "the UDP link serves one session at a time, which the analyzer "
                "holds: connect the EIO on the session's board (chain 1, or a "
                "core-manager instance) instead of opening a second connection"
            )

    def _session_backend(self, req: Dict[str, Any]) -> Any:
        """The backend *req* acts on: its own, else the live session's."""
        if req.get("backend"):
            return req["backend"]
        return self._analyzer_target.get("backend") if self._analyzer is not None else None

    def _refuse_udp_bridge(self, req: Dict[str, Any]) -> None:
        """Raise for a JTAG-bridge command (EJTAG-AXI, EJTAG-UART) on the UDP
        link: those bridges shift raw DR scans, which a register bus cannot
        carry."""
        if self._session_backend(req) == "udp":
            raise ValueError(
                f"{req.get('cmd')} drives a JTAG bridge with raw DR scans, which "
                "the UDP register link does not carry"
            )

    def _register_opening(self, handle: Any) -> None:
        """Make *handle* (anything with ``cancel()``: a transport, or a
        discovery helper's child process) reachable by :meth:`cancel_active`
        until the command that opened it returns."""
        call = getattr(self._invocation, "call", None)
        with self._opening_lock:
            self._opening = (*self._opening, handle)
            # Checked in the same locked step as the append: a cancel either
            # came first (and this call sees it) or its snapshot of the
            # call's handles includes *handle*.
            if call is not None:
                call.opened.append(handle)
            cancelled = call is not None and call.cancelled
        if cancelled:
            try:
                handle.cancel()
            except Exception:
                pass
            raise RequestCancelled("request cancelled; reconnect")

    def _live_transports(self) -> list[Transport]:
        """Every transport this session currently holds, deduplicated.

        Includes the ones the running command is still opening.  Several
        controllers can share one transport (an EIO session opened on the
        analyzer's), and cancelling the same one twice is pointless at best.
        """
        opening = self._opening  # an immutable snapshot; see __init__
        return self._resolve((*self._session_holders(), *opening))

    def _session_holders(self) -> tuple[Any, ...]:
        return (
            self._analyzer,
            self._eio,
            self._axi,
            self._axi_transport,
            self._uart,
            self._uart_transport,
        )

    def _resolve(self, holders: Any) -> list[Transport]:
        """The transports behind *holders*, deduplicated."""
        found: list[Transport] = []
        seen: set[int] = set()
        for holder in holders:
            if holder is None:
                continue
            transport = holder
            if not hasattr(holder, "cancel"):
                for attr in self._TRANSPORT_ATTRS:
                    candidate = getattr(holder, attr, None)
                    if candidate is not None:
                        transport = candidate
                        break
            if isinstance(transport, AxiAnalyzerTransport):
                transport = transport.axi._transport  # noqa: SLF001 - cancel the underlying link
            if transport is None or id(transport) in seen:
                continue
            seen.add(id(transport))
            found.append(transport)
        return found

    def cancel_active(self) -> None:
        """Abort whatever hardware call is in flight. Called from elsewhere.

        Without this the MCP watchdog has nothing to pull: it can only mark a
        command abandoned and hope the backend returns by itself, and a
        backend that never does takes the single hardware owner thread with
        it, refusing every later command for the life of the process.

        Cancelling destroys the session -- that is the point. Each transport's
        ``cancel`` closes its socket or kills its child process, which is what
        makes a blocked read return. The caller is told to reconnect, and the
        owner reconciles by tearing the rest down.

        Runs on a different thread from the call it is aborting, so it must
        not take any lock that call might hold: it only closes handles, and
        every ``cancel`` is documented idempotent. One failure must not stop
        the others, so each is guarded.
        """
        self._cancel_each(self._live_transports())

    @staticmethod
    def _cancel_each(transports: list[Transport]) -> None:
        for transport in transports:
            try:
                transport.cancel()
            except Exception:
                # Best effort by definition -- we are already past the point
                # where anything about this session is trustworthy.
                pass

    def _close_all(self) -> None:
        """Full session teardown: analyzer plus any EIO/AXI/UART transports.

        The ``close`` command (web/GUI "Disconnect") must release every
        hardware session, not just the analyzer, so no transport is left open
        on the board/hw_server. A controller owns and closes its own transport;
        a bare transport from a partial connect is closed directly. Each close
        is guarded so one failure cannot leak the others.
        """

        def _shut(obj: Any) -> None:
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

        if self._eio_shared:
            self._eio = None  # the analyzer's transport, closed just below
            self._eio_shared = False
        _shut(self._eio)
        _shut(self._analyzer)
        self._drop_axi()
        _shut(self._uart if self._uart is not None else self._uart_transport)
        self._analyzer = None
        self._analyzer_target = {}
        self._eio = None
        self._uart = None
        self._uart_transport = None

    @staticmethod
    def _axi_core_base(value: int | str) -> int:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("AXI base must be an integer or a hex address string")
        # A string is hex with or without the 0x, as in axi_read and axi_write.
        addr = int(value, 16) if isinstance(value, str) else value
        if not 0 <= addr <= 0xFFFF0000 or addr % 0x10000:
            raise ValueError("AXI base must be a 64 KiB-aligned 32-bit address")
        return addr

    def _open_axi_bridge(
        self, req: Dict[str, Any], *, share_analyzer: bool = False
    ) -> tuple[EjtagAxiController, Transport, Dict[str, Any], bool]:
        self._refuse_udp_bridge(req)
        self._refuse_serial_side(req)
        shared = (
            share_analyzer
            and self._analyzer is not None
            and self._same_target(req)
            and not any(k in req for k in self._AXI_LINK_OPTIONS)
        )
        transport = (
            self._analyzer.transport if shared
            else self._new_transport(req, side=req.get("cmd") != "connect")
        )
        chain = int(req.get("chain", 4))
        ctrl = EjtagAxiController(transport, chain=chain)
        try:
            info = ctrl.attach() if shared else ctrl.connect()
        except BaseException:
            if not shared:
                try:
                    transport.close()
                except Exception:
                    pass
            raise
        return ctrl, transport, {**info, "chain": chain}, shared

    _AXI_LINK_OPTIONS = ("ir_table", "tck_mhz", "quartus_stp")

    def _install_axi_bridge(
        self,
        bridge: tuple[EjtagAxiController, Transport, Dict[str, Any], bool],
        req: Dict[str, Any],
    ) -> None:
        self._axi, self._axi_transport, self._axi_info, self._axi_shared = bridge
        self._axi_target = {
            **self._target_fields(req),
            **{k: req[k] for k in self._AXI_LINK_OPTIONS if k in req},
        }

    def _drop_axi(self) -> None:
        ctrl, transport, shared = self._axi, self._axi_transport, self._axi_shared
        self._axi = self._axi_transport = None
        self._axi_info = self._axi_target = {}
        self._axi_shared = False
        if not shared:
            try:
                if ctrl is not None:
                    ctrl.close()
                elif transport is not None:
                    transport.close()
            except Exception:
                pass

    def _addressed_ela(self) -> bool:
        return isinstance(getattr(self._analyzer, "transport", None), AxiAnalyzerTransport)

    def _addressed_eio(self) -> bool:
        return isinstance(getattr(self._eio, "_t", None), AxiAnalyzerTransport)

    def _connect_axi_core(self, req: Dict[str, Any]) -> Dict[str, Any]:
        ela = req["cmd"] == "connect"
        base = self._axi_core_base(req["axi_base"])
        raw_sample = req.get("sample_base")
        if not ela and raw_sample is not None:
            raise ValueError("sample_base applies only to an AXI ELA")
        sample = None if raw_sample is None else self._axi_core_base(raw_sample)
        if sample == base:
            raise ValueError("omit sample_base for a combined AXI ELA aperture")
        if req.get("instance") is not None or req.get("base_addr"):
            raise ValueError("AXI cores are selected by address, without a JTAG slot or mux offset")
        self._refuse_serial_side(req)

        if ela:
            # An ELA connect starts a new board session, just as it does for JTAG.
            self._close_all()
        target = req
        opened = None
        if self._axi is None:
            if not ela and self._analyzer is not None:
                target = self._with_session_target(req)
            opened = self._open_axi_bridge(target, share_analyzer=not ela)
            ctrl, _, info, _ = opened
        else:
            requested = {**self._axi_target, **self._target_fields(req)}
            if (
                self._resolved_target(requested) != self._resolved_target(self._axi_target)
                or int(req.get("chain", self._axi_info["chain"])) != self._axi_info["chain"]
                or any(
                    k in req and req[k] != self._axi_target.get(k)
                    for k in self._AXI_LINK_OPTIONS
                )
            ):
                raise ValueError("AXI EIO must use the open bridge's target and chain")
            ctrl, info = self._axi, self._axi_info

        try:
            addr_w = min(32, int(info["addr_w"]))
            if any(b + 0x10000 > 1 << addr_w for b in (base, sample) if b is not None):
                raise ValueError(
                    f"AXI core aperture exceeds the bridge's {addr_w}-bit address space"
                )
            chain = info["chain"]
            adapter = AxiAnalyzerTransport(
                ctrl, base, sample_base=sample, owns_controller=False,
                write_guard=self.axi_core_write_guard,
            )
            if ela:
                analyzer = Analyzer(adapter, chain=chain, manager=False)
                analyzer.attach()
                analyzer.probe()
            else:
                eio = EioController(adapter, chain=chain, manager=False)
                eio.attach()
        except BaseException:
            if opened is not None and not opened[3]:
                try:
                    ctrl.close()
                except Exception:
                    pass
            raise

        if opened is not None:
            self._install_axi_bridge(opened, target)
        if ela:
            self._analyzer = analyzer
            self._analyzer_target = self._target_fields(req)
            return self._ok(
                chain=chain, instance=None, transport_kind="axi",
                axi_base=base, sample_base=sample, axi_bridge=info,
            )

        self._drop_eio()
        self._eio, self._eio_shared = eio, True
        return self._ok(chain=chain, axi_base=base, instance=None,
                        in_w=eio.in_w, out_w=eio.out_w, axi_bridge=info)

    @staticmethod
    def _eio_core_entry(eio: EioController) -> Dict[str, Any]:
        adapter = eio._t  # noqa: SLF001 - RPC owns the binding
        entry = {
            "type": "eio",
            "name": _CORE_NAMES.get(eio.core_id, "Embedded I/O"),
            "core_id": eio.core_id,
            "chain": eio.bscan_chain,
            "base_addr": eio._base_addr,  # noqa: SLF001 - report discovered offset
            "instance": eio.instance,
            "version_major": eio.version_major,
            "version_minor": eio.version_minor,
            "info": {"in_w": eio.in_w, "out_w": eio.out_w},
        }
        if isinstance(adapter, AxiAnalyzerTransport):
            entry["axi_base"] = adapter.base
        return entry

    def _list_addressed_cores(self) -> list[Dict[str, Any]]:
        cores = []
        if self._addressed_ela():
            analyzer = self._analyzer
            adapter = analyzer.transport
            info = analyzer.probe()
            cores.append({
                "type": "ela",
                "name": _CORE_NAMES.get(info["core_id"], "Logic Analyzer"),
                "core_id": info["core_id"],
                "chain": analyzer.bscan_chain,
                "base_addr": 0,
                "instance": None,
                "version_major": info["version_major"],
                "version_minor": info["version_minor"],
                "info": info,
                "axi_base": adapter.base,
                "sample_base": adapter.sample_base,
            })
        if self._addressed_eio():
            cores.append(self._eio_core_entry(self._eio))
        return cores

    def _list_cores(self, analyzer: Analyzer) -> list[Dict[str, Any]]:
        """Enumerate the fcapz cores reachable on the connected session.

        Always reports the connected ELA; adds the EIO if one is discoverable
        (reusing an already-attached controller, else a read-only probe that
        restores chain 1). When the connected chain is a core manager, the
        manager and its other slots are listed too, each with its ``instance``.
        Capture cores on other chains carry their slot too. The ``discover``
        command scans every chain and includes bridges. Each entry: ``{type, name, core_id, chain,
        base_addr, instance, version_major, version_minor, info}``.
        """
        cores: list[Dict[str, Any]] = []
        try:
            ela = analyzer.probe()
        except RuntimeError:
            ela = None
        bound = self._bound_slot(analyzer) if ela is not None else None
        if ela is not None:
            cores.append(self._axi_mon_entry(analyzer, ela) or {
                "type": "ela",
                "name": _CORE_NAMES.get(ela["core_id"], "Logic Analyzer"),
                "core_id": ela["core_id"],
                "chain": analyzer.bscan_chain,
                "base_addr": 0,
                "instance": bound,
                "version_major": ela["version_major"],
                "version_minor": ela["version_minor"],
                "info": ela,
            })

        # A core manager on the connected chain: list it and its other slots.
        # The manager block is read only once 0x0000 has answered as an ELA
        # or EIO: the session may be on a bridge chain, where 0xF000 is a
        # burst command.
        slots: list[Dict[str, Any]] = []
        try:
            transport = analyzer.transport
            chain = analyzer.bscan_chain
            if transport.manager_chain_known(chain) or (
                register_pipe_identity(transport, chain) is not None
                and analyzer._behind_manager()  # noqa: SLF001
            ):
                slots = discover_cores(
                    transport, chains=(analyzer.bscan_chain,), bridges=False
                )
        except Exception:
            slots = []
        for entry in slots:
            if (
                ela is not None
                and entry["type"] in ("ela", "axi_mon")
                and entry["instance"] == bound
            ):
                continue
            cores.append(entry)

        eio = self._eio
        if eio is None and any(e["type"] == "eio" for e in slots):
            eio = False  # the manager's EIO slots are listed above
        if eio is None:
            transport = analyzer.transport
            try:
                eio = discover_eio(transport, chains=_scan_chains(transport, (1, 2)))
            except Exception:
                eio = None
            try:
                transport.invalidate_manager_instance_cache()
            except Exception:
                pass
        if eio:
            cores.append(self._eio_core_entry(eio))

        # Other ELA-protocol chains can also contain several capture slots.
        other_chains = tuple(
            c for c in _scan_chains(analyzer.transport) if c != analyzer.bscan_chain
        )
        if other_chains:
            try:
                cores.extend(
                    entry for entry in discover_cores(
                        analyzer.transport, chains=other_chains, bridges=False
                    )
                    if entry["type"] in ("ela", "axi_mon")
                )
            except Exception:
                pass
        try:
            analyzer.transport.select_chain(analyzer.bscan_chain)
        except NotImplementedError:
            pass
        try:
            analyzer.transport.invalidate_manager_instance_cache()
        except Exception:
            pass
        return cores

    @staticmethod
    def _axi_mon_entry(analyzer: Analyzer, ela_ident) -> Dict[str, Any] | None:
        """Core-list entry for the AXI monitor on ``analyzer``'s chain, or None."""
        if ela_ident is None:
            return None
        try:
            mon = AxiMonitor(analyzer)
            geo = mon.geometry() if mon.present else None
        except Exception:
            geo = None
        if geo is None:
            return None
        return {
            "type": "axi_mon",
            "name": _CORE_NAMES[AXI_MON_MAGIC],
            "core_id": AXI_MON_MAGIC,
            "chain": analyzer.bscan_chain,
            "base_addr": 0,
            "instance": RpcServer._bound_slot(analyzer),
            "version_major": ela_ident["version_major"],
            "version_minor": ela_ident["version_minor"],
            "info": {
                "proto": geo.proto,
                "addr_w": geo.addr_w,
                "data_w": geo.data_w,
                "decode": geo.decode,
                "sample_width": geo.sample_width,
            },
        }

    def _capture_readout(self, analyzer: Analyzer, cfg, req: Dict[str, Any]):
        """Wait for the armed capture to complete and serialize it as requested
        (shared by `capture`, which arms first, and `capture_wait`, which polls
        an existing arm)."""
        timeout = _wait_sec(req, "timeout", 10.0)
        if req.get("segments"):
            if not analyzer.wait_all_segments_done(timeout=timeout):
                raise CaptureNotReady(
                    "segmented capture did not complete within timeout"
                )
            probe_info = analyzer.probe()
            nseg = max(1, int(probe_info.get("num_segments", 1)))
            results = [analyzer.capture_segment(i, timeout=timeout) for i in range(nseg)]
            fmt = str(req.get("format", "json"))
            payload = self._ok(
                format=fmt,
                overflow=any(r.overflow for r in results),
                sample_count=sum(len(r.samples) for r in results),
                channel=cfg.channel,
                segments=[
                    self._serialize_capture(
                        analyzer,
                        cfg,
                        r,
                        fmt=fmt,
                        include_summary=bool(req.get("summarize", False)),
                        decode_axi_txns=bool(req.get("decode_axi", False)),
                    )
                    for r in results
                ],
            )
            # Wide captures request a non-json format precisely because JSON
            # numbers round above 53 bits — only attach the JSON-number
            # result when the caller asked for it (mirrors _serialize_capture).
            if fmt == "json":
                payload["result"] = {
                    "segments": [analyzer.export_json(r) for r in results]
                }
            if req.get("include_vcd") and results:
                # All segments in one waveform — not just segment 0.
                payload["vcd"] = analyzer.export_vcd_text_segments(results)
            if req.get("include_csv"):
                lines = ["segment,index,value"]
                for r in results:
                    for idx, value in enumerate(r.samples):
                        lines.append(f"{r.segment},{idx},{value}")
                payload["csv"] = "\n".join(lines) + "\n"
            return payload

        result = analyzer.capture(timeout=timeout)
        payload = self._serialize_capture(
            analyzer,
            cfg,
            result,
            fmt=str(req.get("format", "json")),
            include_summary=bool(req.get("summarize", False)),
            decode_axi_txns=bool(req.get("decode_axi", False)),
        )
        # Optional VCD text for embedded viewers (e.g. the web Surfer iframe),
        # produced by the same exporter the CLI/GUI use.
        if req.get("include_vcd"):
            payload["vcd"] = analyzer.export_vcd_text(result)
        if req.get("include_csv"):
            payload["csv"] = analyzer.export_csv_text(result)
        return self._ok(**payload)

    # ir_table preset name -> table (None = transport default, Xilinx 7-series).
    # "intel"/"altera" are vendor labels for the USB-Blaster (sld_virtual_jtag)
    # transport, which uses no IR preset; they map to None so echoing one back
    # is a harmless no-op on the shared build path.
    _IR_TABLES = {
        "": None,
        "xilinx7": None,
        "7series": None,
        "series7": None,
        "ultrascale": OpenOcdTransport.IR_TABLE_US,
        "us": OpenOcdTransport.IR_TABLE_US,
        "gowin": OpenOcdTransport.IR_TABLE_GOWIN,
        "gw": OpenOcdTransport.IR_TABLE_GOWIN,
        "polarfire": OpenOcdTransport.IR_TABLE_POLARFIRE,
        "microchip": OpenOcdTransport.IR_TABLE_POLARFIRE,
        "efinix": OpenOcdTransport.IR_TABLE_EFINIX,
        "trion": OpenOcdTransport.IR_TABLE_EFINIX,
        "titanium": OpenOcdTransport.IR_TABLE_EFINIX,
        "ecp5": OpenOcdTransport.IR_TABLE_ECP5,
        "lattice": OpenOcdTransport.IR_TABLE_ECP5,
        "intel": None,
        "altera": None,
        # FTDI: read the family from the IDCODE at connect.
        "auto": None,
    }

    @classmethod
    def _ir_table(cls, name):
        key = (name or "").strip().lower().replace("-", "_")
        if key not in cls._IR_TABLES:
            raise ValueError(f"unknown ir_table: {name!r}")
        table = cls._IR_TABLES[key]
        return dict(table) if table is not None else None

    @staticmethod
    def _bound_slot(analyzer: Analyzer) -> int | None:
        """The core-manager slot *analyzer* reaches, or ``None`` for a core
        reached directly.

        An analyzer keeps a slot it was given even on a chain without a
        manager, where the transport ignores it; report none there.  The
        manager block is read only once ``0x0000`` has answered as an ELA or
        EIO: on a bridge chain a ``0xF000`` read is a burst command.  A failed
        read raises rather than report a slot nobody confirmed.
        """
        if analyzer.instance is None:
            return None
        if not analyzer.speaks_register_protocol():
            return None
        return analyzer.instance if analyzer._behind_manager() else None  # noqa: SLF001

    @staticmethod
    def _pin_manager_slot(analyzer: Analyzer) -> None:
        """Bind the session to the first ELA or AXI monitor slot on a managed chain.

        Without a slot the analyzer uses whichever slot the manager last
        selected, and an EIO side session on that chain moves it: connect then
        saw no ELA on USER1 and autodetected another chain, and a later
        capture could address an EIO.  A pinned slot is re-selected before
        every access.
        """
        analyzer.bind_manager_slot()

    @staticmethod
    def _resolved_ir_name(req: Dict[str, Any]) -> str | None:
        # No explicit ir_table: infer the preset from the tap name so every
        # client (CLI, GUI, web) gets the same default from one place.
        # The byte-stream TAP bridge has no IR at all -- it addresses chains
        # directly by index -- so there is no preset to resolve and nothing a
        # client could sensibly pass.  Answer null rather than inventing a
        # sentinel preset name, and do it before honouring an explicit value so
        # an arbitrary string cannot be echoed back unvalidated.
        if req.get("backend") in ("serial", "udp"):
            return None
        name = req.get("ir_table")
        if name is not None and str(name).strip():
            return str(name)
        # USB-Blaster is Intel/Altera sld_virtual_jtag -- it has no Xilinx IR
        # preset, so label the session by vendor instead of defaulting to the
        # Xilinx-7 preset (which mislabeled Agilex/Cyclone boards in the GUI).
        if req.get("backend") == "usb_blaster":
            return "intel"
        # The FTDI transport reads the family from the IDCODE; connect echoes
        # the detected one.
        if req.get("backend") == "ftdi":
            return "auto"
        return _infer_ir_table_name(str(req.get("tap", "")))

    @staticmethod
    def _probe_ejtag_axi(analyzer: Analyzer, chains):
        """``(chain, identity)`` of an EJTAG-AXI bridge on one of ``chains``, or
        ``None``.

        The bridge sits on its own USER chain (canonically USER4) and speaks a
        different DR protocol than the ELA, so this probes with the bridge's own
        read-only CONFIG identity scan (``EjtagAxiController.attach`` on the
        shared transport, which restores chain 1). A chain whose identity magic
        doesn't match just falls through. Restores the analyzer's chain
        afterwards so the ELA/monitor session is untouched wherever the bridge
        was (or wasn't) found.
        """
        found = None
        for chain in chains:
            try:
                info = EjtagAxiController(analyzer.transport, chain=chain).attach()
            except Exception:
                info = None
            if info is not None:
                found = (chain, info)
                break
        try:
            analyzer.transport.select_chain(analyzer.bscan_chain)
        except NotImplementedError:
            pass
        try:
            analyzer.transport.invalidate_manager_instance_cache()
        except Exception:
            pass
        return found

    # Request fields that pick the board a transport opens (_build_transport).
    _TARGET_FIELDS = ("backend", "host", "port", "tap", "hardware", "serial_port")

    @classmethod
    def _target_fields(cls, req: Dict[str, Any]) -> Dict[str, Any]:
        return {f: req[f] for f in cls._TARGET_FIELDS if req.get(f) is not None}

    @staticmethod
    def _resolved_target(fields: Dict[str, Any]) -> tuple:
        """The board *fields* open, with _build_transport's defaults."""
        backend = str(fields.get("backend", "hw_server"))
        if backend == "serial":
            return (backend, str(fields.get("serial_port", "") or "").strip())
        if backend == "udp":
            host = str(fields.get("host", "") or "").strip().lower()
            return (backend, host, int(fields.get("port", UDP_DEFAULT_PORT)))
        if backend == "ftdi":
            # The adapter, by D2XX description or serial; none is the only one.
            return (backend, fields.get("hardware") or None)
        if backend == "usb_blaster":
            tap = str(fields.get("tap", "auto"))
            if tap in ("", "xc7a100t.tap"):
                tap = "auto"
            return (backend, fields.get("hardware"), tap)
        port = int(fields.get("port", 6666 if backend == "openocd" else 3121))
        tap = str(fields.get("tap", "xc7a100t.tap" if backend == "openocd" else "xc7a100t"))
        return (backend, str(fields.get("host", "127.0.0.1")), port, tap)

    def _same_target(self, req: Dict[str, Any]) -> bool:
        """Whether *req* names the analyzer's board.  Fields it leaves out are
        the analyzer's."""
        base = self._analyzer_target
        merged = {**base, **self._target_fields(req)}
        return self._resolved_target(merged) == self._resolved_target(base)

    def _with_session_target(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """*req* with the target fields it leaves out taken from the session,
        as :meth:`_same_target` reads them (BUG-243/247)."""
        return {
            **req,
            **{f: v for f, v in self._analyzer_target.items() if req.get(f) is None},
        }

    @staticmethod
    def _session_eio(analyzer: Analyzer, req: Dict[str, Any]) -> Dict[str, Any] | None:
        """The :func:`discover_cores` entry of the first EIO on the session's
        transport, standalone or in a core-manager slot, on ``req["chains"]``
        or the transport's discovery chains; ``None`` if there is none.  The
        session's chain is selected again after."""
        raw = req.get("chains")
        transport = analyzer.transport
        try:
            found = discover_cores(
                transport,
                chains=tuple(int(c) for c in raw) if raw else None,
                bridges=False,
            )
        finally:
            try:
                transport.select_chain(analyzer.bscan_chain)
            except NotImplementedError:
                pass
            transport.invalidate_manager_instance_cache()
        for entry in found:
            if entry["type"] == "eio":
                return entry
        return None

    def _build_transport(self, req: Dict[str, Any]):
        backend = req.get("backend", "hw_server")
        host = req.get("host", "127.0.0.1")
        if backend == "serial":
            # Byte-stream virtual TAP (rtl/fcapz_uart_tap.v): a serial port
            # instead of a JTAG probe, so there is no host/port/tap here.  The
            # bridge's identity probe runs inside connect(), so pointing this
            # at the wrong port fails with a clear message rather than
            # returning garbage.
            name = str(req.get("serial_port", "") or "").strip()
            if not name:
                raise ValueError("serial backend needs a serial_port")
            if self.confine_serial_ports:
                # Here, inside the tracked connect, so a cancel that lands
                # while the ports are being listed still stops the open.
                name = resolve_serial_port(name)
            return SerialTapTransport(name, baudrate=validate_baudrate(req.get("baudrate")))
        if backend == "udp":
            # Register bus behind rtl/fcapz_udp_reg_iface.v: one bus (chain 1),
            # one session.  host/port name the board, not a probe daemon.
            if req.get("program"):
                raise ValueError(
                    "program needs a JTAG backend: the UDP link cannot configure the FPGA"
                )
            udp_host = str(req.get("host", "") or "").strip()
            if not udp_host:
                raise ValueError("udp backend needs the board's host")
            return UdpRegisterTransport(
                udp_host,
                int(req.get("port", UDP_DEFAULT_PORT)),
                takeover=bool(req.get("takeover", False)),
            )
        ir = self._ir_table(self._resolved_ir_name(req))
        burst = req.get("burst")
        single_chain_burst = bool(req.get("single_chain_burst", True))
        if backend == "openocd":
            return OpenOcdTransport(
                host=host,
                port=int(req.get("port", 6666)),
                tap=req.get("tap", "xc7a100t.tap"),
                ir_table=ir,
                burst=openocd_burst_default(ir) if burst is None else bool(burst),
                single_chain_burst=single_chain_burst,
            )
        if backend == "ftdi":
            from .ftdi_transport import FtdiMpsseTransport

            return FtdiMpsseTransport(
                device=req.get("hardware") or None,
                ir_table=ir,
                tck_hz=float(req.get("tck_mhz", 6.0)) * 1e6,
                burst=None if burst is None else bool(burst),
                single_chain_burst=single_chain_burst,
                bitfile=req.get("program"),
            )
        if backend == "hw_server":
            fpga_name = str(req.get("tap", "xc7a100t"))
            # The part family sets the chain shape exactly as the CLI and GUI
            # do: register-IR mode on Zynq US+ MPSoC (xck*/xczu*), 6-bit IR on
            # standalone UltraScale.  The resolved ir_table (explicit, or
            # inferred from the same tap) supplies the opcodes; register-IR
            # mode names USER chains directly and does not use them.
            shape = hw_server_chain_shape_kwargs(fpga_name)
            shape.pop("ir_table", None)
            return XilinxHwServerTransport(
                host=host,
                port=req.get("port", 3121),  # checked whole there, not truncated
                fpga_name=fpga_name,
                bitfile=req.get("program"),
                single_chain_burst=bool(req.get("single_chain_burst", True)),
                burst=bool(req.get("burst", True)),
                ir_table=ir,
                **shape,
            )
        if backend == "usb_blaster":
            tap = str(req.get("tap", "auto"))
            return QuartusStpTransport(
                hardware_name=req.get("hardware"),
                device_name=None if tap in ("", "auto", "xc7a100t.tap") else tap,
                quartus_stp_path=req.get("quartus_stp") or self._quartus_stp_path,
                burst=bool(req.get("burst", True)),
            )
        raise ValueError(f"unknown backend: {backend}")

    @staticmethod
    def _parse_int(value: Any) -> int:
        if not isinstance(value, str):
            return int(value)
        s = value.strip()
        # ``int(s, 0)`` honours the 0x/0o/0b/plain-decimal convention but rejects
        # two forms users type by hand: decimals with a leading zero ("08") and
        # bare hex without the 0x prefix ("FF"). Fall back to each explicitly so
        # a capture doesn't fail with a cryptic ValueError.
        for base in (0, 10, 16):
            try:
                return int(s, base)
            except ValueError:
                continue
        raise ValueError(
            f"could not parse integer from {value!r}; use decimal (e.g. 255) "
            f"or 0x-prefixed hex (e.g. 0xFF)"
        )

    @staticmethod
    def _parse_probes(raw: Any) -> list[ProbeSpec]:
        if raw is None:
            return []
        if isinstance(raw, str):
            probes = []
            for part in raw.split(","):
                name, width_s, lsb_s = part.strip().rsplit(":", 2)
                width = int(width_s)
                lsb = int(lsb_s)
                if width <= 0:
                    raise ValueError(f"probe '{name}' width must be > 0, got {width}")
                if lsb < 0:
                    raise ValueError(f"probe '{name}' lsb must be >= 0, got {lsb}")
                probes.append(ProbeSpec(name=name, width=width, lsb=lsb))
            return probes
        if isinstance(raw, list):
            probes = []
            for item in raw:
                if not isinstance(item, dict):
                    raise ValueError("probe entries must be objects")
                name = str(item["name"])
                width = int(item["width"])
                lsb = int(item.get("lsb", 0))
                if width <= 0:
                    raise ValueError(f"probe '{name}' width must be > 0, got {width}")
                if lsb < 0:
                    raise ValueError(f"probe '{name}' lsb must be >= 0, got {lsb}")
                probes.append(ProbeSpec(name=name, width=width, lsb=lsb))
            return probes
        raise ValueError("probes must be a string or a list of objects")

    @classmethod
    def _parse_sequence(cls, raw: Any) -> list[SequencerStage] | None:
        if raw is None:
            return None
        if isinstance(raw, str):
            raw = json.loads(raw)
        if not isinstance(raw, list):
            raise ValueError("sequence must be a JSON array")
        stages = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("sequence entries must be objects")
            stages.append(
                SequencerStage(
                    cmp_mode_a=int(item.get("cmp_mode_a", 0)),
                    cmp_mode_b=int(item.get("cmp_mode_b", 0)),
                    combine=int(item.get("combine", 0)),
                    next_state=int(item.get("next_state", 0)),
                    is_final=cls._validated_bool(
                        item.get("is_final", False), field="is_final"
                    ),
                    count_target=int(item.get("count_target", 1)),
                    value_a=cls._parse_int(item.get("value_a", 0)),
                    mask_a=cls._parse_int(item.get("mask_a", 0xFFFFFFFF)),
                    value_b=cls._parse_int(item.get("value_b", 0)),
                    mask_b=cls._parse_int(item.get("mask_b", 0xFFFFFFFF)),
                )
            )
        return stages

    @staticmethod
    def _validated_sq_mode(mode: int) -> int:
        if mode not in (0, 1, 2):
            raise ValueError(f"stor_qual_mode must be 0, 1, or 2, got {mode}")
        return mode

    @staticmethod
    def _validated_trigger_delay(delay: int) -> int:
        if not (0 <= delay <= 0xFFFF):
            raise ValueError(f"trigger_delay must be 0..65535, got {delay}")
        return delay

    def _config_for(self, analyzer: Analyzer, req: Dict[str, Any]) -> CaptureConfig:
        """Build the request's config, reading omitted geometry from the core.

        ``depth`` and ``sample_width`` must equal the synthesized core's, so a
        fixed default is wrong for every core built another size (an AXI
        monitor is often 256 deep). The CLI and GUI read them from the core
        too. Probes only when one is missing; explicit values still win and
        still fail loudly on a mismatch.
        """
        hw = None
        if req.get("depth") is None or req.get("sample_width") is None:
            hw = analyzer.probe()
        return self._build_config(req, hw)

    @staticmethod
    def _validated_probe_sel(sel: int) -> int:
        # ADDR_PROBE_SEL is 8 bits wide in the core.
        if not (0 <= sel <= 0xFF):
            raise ValueError(f"probe_sel must be 0..255, got {sel}")
        return sel

    @staticmethod
    def _validated_post_clocks(clocks: int) -> int:
        if clocks < 0:
            raise ValueError(f"post_clocks must be >= 0, got {clocks}")
        return clocks

    @staticmethod
    def _validated_trigger_holdoff(delay: int) -> int:
        if not (0 <= delay <= 0xFFFF):
            raise ValueError(f"trigger_holdoff must be 0..65535, got {delay}")
        return delay

    @staticmethod
    def _validated_bool(value: Any, *, field: str) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            if value in (0, 1):
                return bool(value)
            raise ValueError(f"{field} must be a boolean, got {value}")
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("0", "false", "no", "off"):
                return False
            if lowered in ("1", "true", "yes", "on"):
                return True
            raise ValueError(f"{field} must be a boolean, got {value!r}")
        raise ValueError(f"{field} must be a boolean, got {value!r}")

    @classmethod
    def _build_config(
        cls, req: Dict[str, Any], hw: Dict[str, Any] | None = None
    ) -> CaptureConfig:
        """Build a CaptureConfig; ``hw`` (a probe dict) supplies omitted geometry."""
        probe_file = load_probe_file(req["probe_file"]) if req.get("probe_file") else None
        if probe_file is not None and req.get("probes") is not None:
            raise ValueError("probes and probe_file are mutually exclusive")
        probes = (
            probe_file.probes
            if probe_file is not None
            else cls._parse_probes(req.get("probes"))
        )
        file_sample_width = (
            probe_file.sample_width
            if probe_file is not None and probe_file.sample_width is not None
            else int((hw or {}).get("sample_width", 8))
        )
        file_sample_clock_hz = (
            probe_file.sample_clock_hz
            if probe_file is not None and probe_file.sample_clock_hz is not None
            else 100_000_000
        )

        return CaptureConfig(
            pretrigger=int(req.get("pretrigger", 8)),
            posttrigger=int(req.get("posttrigger", 16)),
            trigger=TriggerConfig(
                mode=req.get("trigger_mode", "value_match"),
                # Bit vectors: accept base-prefixed strings so values wider than
                # a JS-safe integer (53 bits) survive JSON transport unrounded.
                value=cls._parse_int(req.get("trigger_value", 0)),
                mask=cls._parse_int(req.get("trigger_mask", 0xFF)),
            ),
            sample_width=int(
                file_sample_width
                if req.get("sample_width") is None
                else req["sample_width"]
            ),
            depth=int(
                (hw or {}).get("depth", 1024)
                if req.get("depth") is None
                else req["depth"]
            ),
            sample_clock_hz=int(req.get("sample_clock_hz", file_sample_clock_hz)),
            probes=probes,
            probe_layout_id=(
                probe_file.layout_id if probe_file is not None else req.get("probe_layout_id")
            ),
            allow_probe_layout_mismatch=cls._validated_bool(
                req.get("allow_probe_layout_mismatch", False),
                field="allow_probe_layout_mismatch",
            ),
            channel=int(req.get("channel", 0)),
            probe_sel=cls._validated_probe_sel(int(req.get("probe_sel", 0))),
            decimation=int(req.get("decimation", 0)),
            ext_trigger_mode=int(req.get("ext_trigger_mode", 0)),
            sequence=cls._parse_sequence(
                req.get("sequence", req.get("trigger_sequence"))
            ),
            stor_qual_mode=cls._validated_sq_mode(int(req.get("stor_qual_mode", 0))),
            stor_qual_value=cls._parse_int(req.get("stor_qual_value", 0)),
            stor_qual_mask=cls._parse_int(req.get("stor_qual_mask", 0)),
            startup_arm=cls._validated_bool(
                req.get("startup_arm", False), field="startup_arm"
            ),
            trigger_holdoff=cls._validated_trigger_holdoff(
                int(req.get("trigger_holdoff", 0))
            ),
            trigger_delay=cls._validated_trigger_delay(int(req.get("trigger_delay", 0))),
            rle=cls._validated_bool(req.get("rle", False), field="rle"),
            post_clocks=cls._validated_post_clocks(int(req.get("post_clocks", 0))),
        )

    @staticmethod
    def _probe_defs(config: CaptureConfig) -> list[ProbeDefinition] | None:
        if not config.probes:
            return None
        return [
            ProbeDefinition(name=probe.name, width=probe.width, lsb=probe.lsb)
            for probe in config.probes
        ]

    def _serialize_capture(
        self,
        analyzer: Analyzer,
        config: CaptureConfig,
        result,
        fmt: str,
        include_summary: bool,
        decode_axi_txns: bool = False,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "format": fmt,
            "overflow": result.overflow,
            "sample_count": len(result.samples),
            "channel": config.channel,
        }
        if fmt == "json":
            payload["result"] = analyzer.export_json(result)
        elif fmt == "csv":
            payload["content"] = analyzer.export_csv_text(result)
        elif fmt == "vcd":
            payload["content"] = analyzer.export_vcd_text(result)
        else:
            raise ValueError(f"unsupported rpc format: {fmt}")

        probe_defs = self._probe_defs(config)
        if probe_defs:
            # Echo the field map so consumers can slice samples without
            # re-deriving it (the MCP sample pager names fields from this).
            payload["probes"] = [
                {"name": p.name, "width": p.width, "lsb": p.lsb} for p in probe_defs
            ]
        if include_summary:
            payload["summary"] = summarize(result, probe_defs)
        if decode_axi_txns:
            # Only meaningful when the capture is actually an AXI monitor's;
            # the caller can ask unconditionally and get it when it applies.
            if probe_defs and looks_like_axi(p.name for p in probe_defs):
                # How the capture was taken decides whether it can be read as
                # transactions at all: reassembly needs consecutive cycles.
                payload["axi"] = decode_axi(
                    result.samples,
                    probe_defs,
                    decimation=config.decimation,
                    storage_qualified=bool(config.stor_qual_mode),
                    run_lengths=result.run_lengths,
                )
        return payload

    def session_transport_kind(self) -> Optional[str]:
        """``transport_kind`` of the open session's link, or ``None``.

        Lets a front end authorise a request against the session it will
        actually act on, not just against what the request names: a
        ``capture`` carries no backend, yet on a serial session it drives the
        serial port.
        """
        if self._analyzer is None:
            return None
        return getattr(self._analyzer.transport, "transport_kind", "jtag")

    def session_uses_serial_port(self) -> bool:
        """True while the open session, or a transport a running command is
        still opening, drives a serial port (the serial backend's TAP
        bridge): a cancel or a session command would act on that port.

        A UDP session is a byte-stream link too, but it reaches the board
        over the network, as hw_server and OpenOCD sessions do."""
        if self._analyzer is not None and self._analyzer_target.get("backend") == "serial":
            return True
        if any(call.serial for call in self._calls):
            return True  # a serial connect, before its transport registers
        return any(isinstance(t, SerialTapTransport) for t in self._opening)

    def would_run(self, req: Dict[str, Any]) -> bool:
        """False for a request :meth:`handle` would refuse before running:
        a malformed ``request_id``, or one cancelled before it started."""
        try:
            request_id = _check_request_id(req.get("request_id"), "request_id")
        except ValueError:
            return False
        with self._opening_lock:
            return request_id is None or request_id not in self._cancelled_ids

    @property
    def session_epoch(self) -> int:
        """Bumped by every ``connect`` and ``close``."""
        return self._session_epoch

    def cancel(self, req: Dict[str, Any], *, session_only: bool = False) -> Dict[str, Any]:
        """The ``cancel`` command: interrupt the call in flight.

        Safe from any thread while another command runs; it takes no lock a
        command holds and does no I/O itself.  ``target`` (a request_id) limits it to
        that request: running, it is interrupted; not started yet, it is
        refused when it starts; finished, nothing happens.  ``session_epoch``
        limits it to that session.  With neither, it interrupts every
        command running, and does nothing when the server is idle
        (*session_only*: only the session commands).

        Interrupting a session command ends the session: the caller
        reconnects.  Interrupting a stateless one (a target scan) touches
        only what that command opened.
        """
        request_id = _check_request_id(req.get("target"), "target")
        epoch = req.get("session_epoch")
        targets: list[Transport] = []
        with self._opening_lock:
            calls: list[_Call] = []
            if epoch is not None and epoch != self._session_epoch:
                reason = "session ended"
            elif request_id is not None:
                calls = list(self._in_flight.get(request_id, ()))
                if calls:
                    reason = None
                elif request_id in self._finished_ids:
                    reason = "request finished"
                else:
                    if request_id not in self._cancelled_ids:
                        self._cancelled_ids.append(request_id)
                        del self._cancelled_ids[:-_CANCELLED_IDS_KEPT]
                    reason = "request not running"
            else:
                calls = [c for c in self._calls if c.session or not session_only]
                reason = None if calls else "idle"
            if reason is None:
                # Marked and snapshotted in the same locked step as the
                # checks: no new command can start (it needs this lock) in
                # between, so a cancel never reaches a session opened after
                # it, and a marked call registers nothing new.
                holders: list[Any] = []
                for call in calls:
                    call.cancelled = True
                    holders.extend(call.opened)
                if any(call.session for call in calls):
                    holders.extend(self._session_holders())
                targets = self._resolve(holders)
        if reason is not None:
            return self._ok(cancelled=False, reason=reason)
        self._cancel_each(targets)
        return self._ok(cancelled=True)

    def handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = req.get("cmd")
        if cmd is not None and not isinstance(cmd, str):
            raise ValueError(f"unknown cmd: {cmd!r}")
        request_id = _check_request_id(req.get("request_id"), "request_id")
        if cmd == "cancel":
            # Before any bookkeeping or the per-command cache invalidation:
            # a cancel must not touch the transports it interrupts.
            resp = self.cancel(req)
        else:
            resp = self._handle_tracked(req, cmd, request_id)
        if request_id is not None:
            resp.setdefault("request_id", request_id)
        resp.setdefault("session_epoch", self._session_epoch)
        return resp

    def _handle_tracked(self, req: Dict[str, Any], cmd: Any, request_id: Any) -> Dict[str, Any]:
        call = _Call(session=cmd not in _STATELESS_CMDS, serial=req.get("backend") == "serial")
        with self._opening_lock:
            if request_id is not None and request_id in self._cancelled_ids:
                self._cancelled_ids.remove(request_id)
                raise RequestCancelled("request cancelled before it started")
            self._calls.append(call)
            if request_id is not None:
                self._in_flight.setdefault(request_id, []).append(call)
        outer = getattr(self._invocation, "call", None)
        self._invocation.call = call
        finished = False
        try:
            try:
                resp = self._handle(req)
            except BaseException:
                if call.cancelled and call.session:
                    self._end_cancelled_session()
                elif call.session and self._link_dropped():
                    # Another client took the board, or a write's outcome is
                    # unknown: the transport ended the session itself.  End
                    # this one too, so no client is told it is still
                    # connected.  Only on a session command: those run one
                    # at a time, while a stateless one (scan_targets) may run
                    # beside a reconnect and must not end the new session.
                    self._end_link_dropped_session()
                raise
            if call.session and not call.cancelled and self._link_dropped():
                # The command got by without the link, say a discovery probe
                # that swallowed the error: it failed all the same.
                self._end_link_dropped_session()
                raise ConnectionError(
                    "the board session ended during this command (another "
                    "client took the UDP link, or it failed): reconnect"
                )
            # Decide and leave the registry in one locked step: a cancel
            # either came before (and is honoured below) or finds no call.
            with self._opening_lock:
                if not call.cancelled:
                    self._finish_call(call, request_id, cmd)
                    finished = True
            if not finished:
                # The cancel came while this ran, but may have reached a
                # transport before its connect (which that connect does not
                # notice), or arrived as the command finished.  Either way
                # the cancel said the request was interrupted: keep that
                # promise rather than leave a session it meant to end.
                if call.session:
                    self._end_cancelled_session()
                raise RequestCancelled("request cancelled; reconnect")
            return resp
        finally:
            self._invocation.call = outer
            if not finished:
                with self._opening_lock:
                    self._finish_call(call, request_id, cmd)

    def _finish_call(self, call: _Call, request_id: Any, cmd: Any) -> None:
        """Take *call* out of the registry cancel searches.  Hold
        ``_opening_lock``."""
        self._calls.remove(call)
        if request_id is not None:
            left = self._in_flight.get(request_id, [])
            if call in left:
                left.remove(call)
            if not left:
                self._in_flight.pop(request_id, None)
                self._finished_ids.append(request_id)
        if cmd in _EPOCH_CMDS:
            self._session_epoch += 1
        # This call's transports are installed in a session field or closed
        # by now; either way cancel no longer needs to find them here.  Other
        # calls' entries stay.
        if call.opened:
            self._opening = tuple(
                t for t in self._opening if all(t is not o for o in call.opened)
            )

    def _link_dropped(self) -> bool:
        """Whether a session transport (the UDP link) ended its session on
        its own; transports that cannot say count as connected."""
        for t in (getattr(self._analyzer, "transport", None),
                  getattr(self._eio, "_t", None)):
            if t is not None and getattr(t, "connected", True) is False:
                return True
        return False

    def _end_link_dropped_session(self) -> None:
        """End a session its transport already dropped, and count it in
        :attr:`link_drops` for the MCP server."""
        self._end_cancelled_session()
        self.link_drops += 1

    def _end_cancelled_session(self) -> None:
        """Tear down the session a cancel interrupted.

        Its transports are already cancelled; closing them now (on the
        command's own thread, so nothing else is using them) releases what
        cancel leaves held -- a reaped child process, a USB channel -- and
        clears the session fields, so no dead session stays installed.
        """
        try:
            self._close_all()
        except Exception:  # pragma: no cover - best effort
            _log.debug("teardown after cancel failed", exc_info=True)
        with self._opening_lock:
            self._session_epoch += 1

    def _handle(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = req.get("cmd")

        # Each session holds its own transport, and each transport caches the
        # core-manager slot it last wrote.  Another session (or a transient
        # probe) can move MGR_ACTIVE between commands, so that cache can lie:
        # forget it, and this command's first access re-selects its own slot.
        for transport in self._live_transports():
            invalidate = getattr(transport, "invalidate_manager_instance_cache", None)
            if callable(invalidate):
                invalidate()

        if cmd in ("connect", "eio_connect") and req.get("axi_base") is not None:
            return self._connect_axi_core(req)
        if cmd in ("connect", "eio_connect") and req.get("sample_base") is not None:
            raise ValueError("sample_base requires an AXI ELA address")

        if cmd == "connect":
            # Reconnecting must start from a clean slate: release any prior
            # session (ELA + EIO/AXI/UART transports), not just the analyzer, so
            # stale side sessions can't survive still pointing at the old board.
            self._close_all()
            requested = req.get("chain")
            # A core-manager slot: the analyzer selects it before every access,
            # so a side session in another slot cannot move it (BUG-231).
            instance = req.get("instance")
            instance = None if instance is None else int(instance)
            transport = self._new_transport(req)
            analyzer = Analyzer(
                transport,
                chain=int(requested) if requested is not None else 1,
                instance=instance,
            )
            try:
                # Binds the first capture slot when the chain has a manager.
                analyzer.connect()
                if requested is None and analyzer.probe_optional() is None:
                    # No chain given and no ELA on the default chain:
                    # autodetect on the conservative scan set (USER1/2 —
                    # bridges on 3/4 speak a different DR protocol and must not
                    # see stray shifts), minus any chain the transport reserves
                    # for a non-register protocol such as a burst data DR.
                    for chain in _scan_chains(transport, (2,)):
                        alt = Analyzer(transport, chain=chain, instance=instance)
                        self._pin_manager_slot(alt)
                        if alt.probe_optional() is not None:
                            analyzer = alt
                            break
                bound = self._bound_slot(analyzer)
            except BaseException:
                # Nothing owns this transport until it lands in self._analyzer,
                # so a failure here (wrong port, board unplugged mid-probe,
                # hw_server down, program failure) would otherwise leak an open
                # handle that ``close`` can no longer reach — on Windows an
                # exclusive serial port that blocks the user's next attempt.
                try:
                    transport.close()
                except Exception:  # noqa: BLE001 - already failing
                    pass
                raise
            self._analyzer = analyzer
            self._analyzer_target = self._target_fields(req)
            # Echo the resolved preset/chain so a client that omitted them can
            # label the session and reuse them for eio/axi side connects, plus
            # the actual FPGA the backend opened (when it can name it) so the UI
            # shows the connected device, not just the vendor.
            ir_name = self._resolved_ir_name(req)
            if ir_name == "auto":
                ir_name = getattr(analyzer.transport, "family", None) or ir_name
            # ``link`` describes what we are talking *through* (the byte-stream
            # bridge negotiates a protocol version, chain count and DR width on
            # connect); a plain JTAG probe has nothing to report and answers
            # null.  ``transport_kind`` says whether IR-table semantics apply at
            # all, so a client does not have to infer that from the backend name.
            try:
                link = analyzer.transport.link_info()
            except Exception:  # noqa: BLE001 - a third-party transport may not have it
                link = None
            return self._ok(
                ir_table=ir_name,
                transport_kind=getattr(analyzer.transport, "transport_kind", "jtag"),
                link=link,
                chain=analyzer.bscan_chain,
                instance=bound,
                device=getattr(analyzer.transport, "opened_device", None),
            )

        if cmd == "rebind":
            if self._addressed_ela():
                raise ValueError("an AXI ELA is selected by address; reconnect to change it")
            # Re-bind the session to a core on another BSCAN chain WITHOUT
            # reconnecting. Both cores share one JTAG transport; hopping taps is
            # just a chain select + re-probe (probe() selects its own chain), so
            # this skips the connect() teardown/reopen. Used for the seamless
            # ELA <-> AXI monitor switch. Side sessions (EIO/AXI/UART) are left
            # untouched — a chain hop on the ELA control interface is unrelated.
            analyzer = self._ensure_analyzer()
            requested = req.get("chain")
            if requested is not None:
                new_chain = int(requested)
            elif "instance" in req:
                # Only a slot: switch slots on the session's chain.
                new_chain = analyzer.bscan_chain
            else:
                raise ValueError("rebind requires a chain or an instance")
            # ``instance`` names the core-manager slot on the new chain; left
            # out, a rebind to the same chain keeps the slot and one to
            # another chain binds that chain's first capture slot, if it has a
            # manager.
            if "instance" in req:
                instance = req["instance"]
                new_instance = None if instance is None else int(instance)
            elif new_chain == analyzer.bscan_chain:
                new_instance = analyzer.instance
            else:
                new_instance = None
            if new_chain != analyzer.bscan_chain or new_instance != analyzer.instance:
                # Keep the SAME transport; point a fresh Analyzer at the new tap.
                # It replaces the session only once it probes as an ELA, so a
                # rebind to an EIO slot or an empty chain keeps the old one.
                candidate = Analyzer(
                    analyzer.transport, chain=new_chain, instance=new_instance
                )
                self._pin_manager_slot(candidate)
                ident = candidate.probe()
                bound = self._bound_slot(candidate)
                self._analyzer = analyzer = candidate
            else:
                ident = analyzer.probe()
                bound = self._bound_slot(analyzer)
            return self._ok(chain=analyzer.bscan_chain, instance=bound, probe=ident)

        if cmd == "close":
            self._close_all()
            return self._ok()

        if cmd == "list_serial_ports":
            # Identification only -- nothing is opened, so this cannot reset a
            # board or disturb an unrelated debug probe.  Needs no connection.
            return self._ok(ports=list_serial_ports())

        if cmd == "scan_targets":
            backend = req.get("backend", "hw_server")
            host = req.get("host", "127.0.0.1")
            if backend == "openocd":
                taps = list_openocd_taps(
                    host=host,
                    port=int(req.get("port", 6666)),
                    timeout_sec=_wait_sec(req, "timeout", 5.0),
                    register=self._register_opening,
                )
                return self._ok(backend="openocd", targets=taps)
            if backend == "hw_server":
                targets = list_xilinx_hw_server_targets(
                    host=host,
                    port=req.get("port", 3121),
                    timeout_sec=_wait_sec(req, "timeout", 10.0),
                    register=self._register_opening,
                )
                return self._ok(backend="hw_server", targets=targets)
            if backend == "ftdi":
                from .ftdi_transport import list_ftdi_targets

                targets = list_ftdi_targets()
                return self._ok(backend="ftdi", targets=targets)
            raise ValueError(f"unknown backend: {backend}")

        if cmd == "discover_boards":
            # Find fpgacapZero-compatible boards across running OpenOCD
            # instances. Probes each tap for the ELA identity and returns only
            # compatible boards, so the GUI fails only when none are found.
            host = req.get("host", "127.0.0.1")
            raw_ports = req.get("ports")
            if raw_ports:
                ports = [_valid_port(p) for p in raw_ports][:_MAX_DISCOVERY_PORTS]
            else:
                base = _valid_port(req.get("port", 6666))
                span = min(max(1, int(req.get("port_span", 1))), _MAX_DISCOVERY_PORTS)
                ports = [base + i for i in range(span) if base + i <= 65535]
            boards = discover_boards(
                host=host,
                ports=ports,
                timeout_sec=_wait_sec(req, "timeout", 5.0),
                budget_sec=None if req.get("budget") is None else _wait_sec(req, "budget", 0.0),
                register=self._register_opening,
            )
            return self._ok(backend="openocd", boards=boards)

        if cmd == "openocd_discover":
            # Auto-discover compatible boards without the user picking a config:
            # filter the allow-listed configs by which USB JTAG adapters are
            # actually plugged in, then start OpenOCD per surviving config and
            # probe for an fpgacapZero core. Confirmed boards come back with the
            # config that reached them and a running TCL port to connect to.
            # Spawns processes, so it is loopback-gated by the web layer.
            if self._openocd_launcher is None:
                raise NotEnabledError(
                    "OpenOCD launching is not enabled on this server; start "
                    "fcapz-web with --openocd <exe> and --openocd-cfg/-cfg-dir"
                )
            from .board_autodiscover import auto_discover_boards

            boards = auto_discover_boards(
                self._openocd_launcher,
                port_base=_valid_port(req.get("port", 6666)),
                chain=int(req.get("chain", 1)),
                wait_sec=_wait_sec(req, "wait", 10.0),
                timeout_sec=_wait_sec(req, "timeout", 5.0),
                register=self._register_opening,
            )
            return self._ok(backend="openocd", boards=boards)

        if cmd in ("openocd_start", "openocd_stop", "openocd_status"):
            # Server-managed OpenOCD (web only, loopback-gated by the web layer).
            # Disabled unless fcapz-web was launched with --openocd/--openocd-cfg.
            if self._openocd_launcher is None:
                if cmd == "openocd_status":
                    return self._ok(enabled=False, configs=[], running=[])
                raise NotEnabledError(
                    "OpenOCD launching is not enabled on this server; start "
                    "fcapz-web with --openocd <exe> and --openocd-cfg <cfg>"
                )
            if cmd == "openocd_status":
                return self._ok(**self._openocd_launcher.status())
            if cmd == "openocd_start":
                return self._ok(
                    **self._openocd_launcher.start(
                        name=req.get("name"),
                        port=int(req.get("port", 6666)),
                        wait_sec=_wait_sec(req, "wait", 10.0),
                    )
                )
            return self._ok(
                **self._openocd_launcher.stop(port=int(req.get("port", 6666)))
            )

        if self._addressed_ela():
            if cmd in ("discover", "list_cores"):
                return self._ok(cores=self._list_addressed_cores())
            if cmd == "axi_mon_probe":
                return self._ok(present=False)
            if cmd == "ejtag_axi_probe":
                return self._ok(present=True, **self._axi_info)
            if cmd in ("eio_discover", "eio_connect"):
                raise ValueError("specify axi_base to select an AXI EIO")

        if cmd == "list_cores" and self._analyzer is None and self._addressed_eio():
            return self._ok(cores=self._list_addressed_cores())

        if cmd not in (
            "eio_read", "eio_write", "eio_close",
            "axi_read", "axi_write", "axi_write_block", "axi_dump", "axi_close",
        ):
            analyzer = self._ensure_analyzer()

        if cmd == "probe":
            return self._ok(probe=analyzer.probe())

        if cmd == "list_cores":
            return self._ok(cores=self._list_cores(analyzer))

        if cmd == "discover":
            # Every fcapz core on the session, chain by chain: register cores
            # (ELA, EIO, core manager slots, AXI monitor) and the bridges.
            # `chains` narrows the sweep; the session's chain is restored.
            raw = req.get("chains")
            try:
                found = discover_cores(
                    analyzer.transport,
                    chains=tuple(int(c) for c in raw) if raw else None,
                    bridges=bool(req.get("bridges", True)),
                )
            finally:
                try:
                    analyzer.transport.select_chain(analyzer.bscan_chain)
                except NotImplementedError:
                    pass
                analyzer.transport.invalidate_manager_instance_cache()
            return self._ok(cores=found)

        if cmd == "axi_mon_probe":
            chains = (analyzer.bscan_chain, *_scan_chains(analyzer.transport))
            found = find_axi_monitor(analyzer, chains=chains)
            if found is None:
                return self._ok(present=False)
            monitor, geo = found
            probes = AxiMonitor(monitor).probe_map(geo).probes
            return self._ok(
                present=True,
                chain=monitor.bscan_chain,
                instance=monitor.instance,
                proto=geo.proto,
                addr_w=geo.addr_w,
                data_w=geo.data_w,
                decode=geo.decode,
                sample_width=geo.sample_width,
                probes=[{"name": p.name, "width": p.width, "lsb": p.lsb} for p in probes],
            )

        if cmd == "ejtag_axi_probe":
            # Auto-detect an EJTAG-AXI bridge on its own USER chain (default
            # USER4). Bridges speak a different DR protocol than the ELA, so
            # this uses the bridge's read-only CONFIG identity scan on the
            # shared transport and restores the session's chain. `chains` may
            # override the candidate set. Absent -> {present: False}.
            if self._session_backend(req) == "udp":
                return self._ok(present=False)  # no DR scans on a register bus
            raw = req.get("chains")
            chains = tuple(int(c) for c in raw) if raw else (4,)
            found = self._probe_ejtag_axi(analyzer, chains)
            if found is None:
                return self._ok(present=False)
            chain, info = found
            return self._ok(present=True, chain=chain, **info)

        if cmd == "configure":
            analyzer.configure(self._config_for(analyzer, req))
            return self._ok()

        if cmd == "arm":
            analyzer.arm()
            return self._ok()

        if cmd == "disarm":
            # Soft-reset the capture FSM to a verified idle (discards any
            # in-flight capture) — the web UI's Stop while armed.
            analyzer.force_idle()
            return self._ok()

        if cmd == "capture":
            if self._addressed_ela():
                # Before configuring: a range that allows only part of what a
                # capture writes must not leave the core armed. configure()
                # checks its own registers and the readout's, but `segments`
                # selects one on a core with a single segment too.
                needed = [_ADDR_CTRL]
                if req.get("segments"):
                    needed.append(_ADDR_SEG_SEL)
                analyzer.transport.check_reg_writes(needed)
            cfg = self._config_for(analyzer, req)
            # "Trigger Immediate": rewrite the config to an always-true trigger
            # so the capture fires now instead of waiting (matches the GUI).
            if req.get("immediate"):
                cfg = analyzer.immediate_variant(cfg)
            analyzer.configure(cfg)
            analyzer.arm()
            return self._capture_readout(analyzer, cfg, req)

        if cmd == "capture_wait":
            # Wait on the already-armed capture (`configure` + `arm`) and read
            # it out. Clients hold one hardware arm across many short polls, so
            # an armed wait has no deadline and no re-arm blind gaps; a timeout
            # here just means "still waiting" and leaves the core armed.
            cfg = analyzer._config  # noqa: SLF001 - the session's active config
            if cfg is None:
                raise RpcError("not configured - send `configure` and `arm` first")
            return self._capture_readout(analyzer, cfg, req)

        if cmd == "capture_status":
            # Cheap status poll (no sample transfer): lets a client show the
            # real "waiting for trigger" phase, then switch to "reading back"
            # once the trigger has fired -- instead of one opaque blocking wait.
            return self._ok(**analyzer.status())

        if cmd == "eio_connect":
            # The UDP link has one bus: its EIO is on chain 1, not USER3.
            chain = int(req.get("chain", 1 if self._session_backend(req) == "udp" else 3))
            base_addr = int(req.get("base_addr", 0))
            instance = req.get("instance")
            # A core-manager slot shares the hub's ACTIVE register with the
            # analyzer, so it goes through the analyzer's transport: one lock
            # and one slot cache.  A second transport would race it.  That is
            # a named slot, or an EIO on the analyzer's chain, which binds
            # itself to the first EIO slot when the chain has a manager.  Only
            # for the analyzer's target: a request that names another board
            # gets its own transport (BUG-238).
            shared = (
                self._analyzer is not None
                and (instance is not None or chain == self._analyzer.bscan_chain)
                and self._same_target(req)
            )
            target_req = req
            if self._analyzer is not None and not shared and (
                instance is not None or self._same_target(req)
            ):
                # Another board named by the fields given, or the session's
                # board on another chain: the fields left out are the
                # session's, as for the comparison (BUG-243), not the
                # hw_server defaults.
                target_req = self._with_session_target(req)
            if not shared:
                if req.get("backend") is None and self._session_backend(req) == "udp":
                    # The chain default above is the UDP one, and the
                    # comparison read the left-out fields as the session's:
                    # this is a second UDP connection, never hw_server.
                    self._refuse_serial_side({"backend": "udp"})
                self._refuse_serial_side(target_req)
            keep_addressed = self._addressed_eio()
            if not keep_addressed:
                self._drop_eio()
            if shared and chain == self._analyzer.bscan_chain:
                # The EIO's selects move MGR_ACTIVE: an analyzer that connect
                # could not bind (its chain's active slot did not answer then)
                # is bound to its first capture slot before they start.
                self._analyzer.bind_manager_slot()
            eio = EioController(
                self._analyzer.transport if shared
                else self._new_transport(target_req, side=True),
                chain=chain,
                base_addr=base_addr,
                instance=None if instance is None else int(instance),
            )
            try:
                if shared:
                    eio.attach()
                else:
                    eio.connect()
            except Exception:
                if not shared:
                    try:
                        eio.close()
                    except Exception:
                        pass
                raise
            if keep_addressed:
                self._drop_eio()
            self._eio, self._eio_shared = eio, shared
            return self._ok(
                in_w=eio.in_w,
                out_w=eio.out_w,
                chain=chain,
                base_addr=base_addr,
                instance=eio.instance,
            )

        if cmd == "eio_discover":
            self._drop_eio()
            # On the session's board the EIO, standalone or in a core-manager
            # slot, goes through the session's transport: one lock and one
            # slot cache, and no second connection to the board.  An unbound
            # analyzer is bound first, as eio_connect does (BUG-247).
            if self._same_target(req):
                entry = self._session_eio(analyzer, req)
                if entry is None:
                    raise RuntimeError("no EIO core found on the target")
                chain, base_addr = int(entry["chain"]), int(entry["base_addr"])
                instance = entry["instance"]
                if instance is not None and chain == analyzer.bscan_chain:
                    analyzer.bind_manager_slot()
                eio = EioController(
                    analyzer.transport, chain=chain, base_addr=base_addr,
                    instance=None if instance is None else int(instance),
                )
                eio.attach()
                self._eio, self._eio_shared = eio, True
                return self._ok(
                    discovered=True,
                    in_w=eio.in_w,
                    out_w=eio.out_w,
                    chain=chain,
                    base_addr=base_addr,
                    instance=instance,
                )
            # Another board: the fields the request leaves out are the
            # session's, as for the comparison.
            transport = self._new_transport(self._with_session_target(req), side=True)
            try:
                transport.connect()
                chains = req.get("chains")
                chains = (
                    [int(c) for c in chains] if chains else default_eio_chains(transport)
                )
                eio = discover_eio(transport, chains=chains)
                if eio is None:
                    raise RpcError("no EIO core found on the target")
                self._eio = eio
                return self._ok(
                    discovered=True,
                    in_w=eio.in_w,
                    out_w=eio.out_w,
                    chain=eio.bscan_chain,
                    base_addr=eio._base_addr,  # noqa: SLF001 - report discovered offset
                    instance=eio.instance,
                )
            except Exception:
                try:
                    transport.close()
                except Exception:
                    pass
                raise

        if cmd == "eio_close":
            self._drop_eio()
            return self._ok()

        if cmd == "eio_read":
            if self._eio is None:
                raise NotConnectedError("eio not connected")
            v = self._eio.read_inputs()
            # value stays a JSON number for back-compat; value_hex carries the
            # full width so wide (multiword) EIO survives a 53-bit JS client.
            return self._ok(value=v, value_hex=hex(v))

        if cmd == "eio_write":
            if self._eio is None:
                raise NotConnectedError("eio not connected")
            # Accept a base-prefixed string so wide output words don't round.
            value = self._parse_int(req["value"])
            if self._addressed_eio():
                adapter = self._eio._t  # noqa: SLF001 - RPC owns the binding
                words = (self._eio.out_w + 31) // 32
                adapter.check_reg_writes(range(_ADDR_OUT_BASE, _ADDR_OUT_BASE + 4 * words, 4))
            self._eio.write_outputs(value)
            return self._ok()

        if cmd == "axi_connect":
            self._refuse_serial_side(req)
            if self._addressed_ela() or self._addressed_eio():
                raise ValueError("the AXI bridge is already open for an addressed core")
            self._drop_axi()
            bridge = self._open_axi_bridge(req)
            self._install_axi_bridge(bridge, req)
            return self._ok(**self._axi_info)

        if cmd == "axi_close":
            if self._addressed_ela() or self._addressed_eio():
                raise ValueError("close the AXI-attached cores before closing their bridge")
            self._drop_axi()
            return self._ok()

        if cmd == "axi_read":
            if self._axi is None:
                raise NotConnectedError("axi not connected")
            addr = int(req["addr"], 16) if isinstance(req["addr"], str) else int(req["addr"])
            val = self._axi.axi_read(addr)
            return self._ok(value=f"0x{val:08X}")

        if cmd == "axi_write":
            if self._axi is None:
                raise NotConnectedError("axi not connected")
            addr = int(req["addr"], 16) if isinstance(req["addr"], str) else int(req["addr"])
            data = int(req["data"], 16) if isinstance(req["data"], str) else int(req["data"])
            wstrb_raw = req.get("wstrb", "0xF")
            wstrb = int(wstrb_raw, 16) if isinstance(wstrb_raw, str) else int(wstrb_raw)
            resp = self._axi.axi_write(addr, data, wstrb=wstrb)
            return self._ok(resp=resp)

        if cmd == "axi_write_block":
            if self._axi is None:
                raise NotConnectedError("axi not connected")
            addr = int(req["addr"], 16) if isinstance(req["addr"], str) else int(req["addr"])
            data_raw = req["data"]
            data = [int(d, 16) if isinstance(d, str) else int(d) for d in data_raw]
            burst = bool(req.get("burst", False))
            if burst:
                self._axi.burst_write_range(addr, data)
            else:
                self._axi.write_block(addr, data)
            return self._ok(count=len(data))

        if cmd == "axi_dump":
            if self._axi is None:
                raise NotConnectedError("axi not connected")
            addr = int(req["addr"], 16) if isinstance(req["addr"], str) else int(req["addr"])
            count = int(req["count"])
            burst = bool(req.get("burst", False))
            if burst:
                words = self._axi.burst_read_range(addr, count)
            else:
                words = self._axi.read_block(addr, count)
            return self._ok(words=[f"0x{w:08X}" for w in words])

        if cmd == "uart_connect":
            self._refuse_udp_bridge(req)
            self._refuse_serial_side(req)
            if self._uart is not None:
                try:
                    self._uart.close()
                except Exception:
                    pass
                self._uart = None
                self._uart_transport = None
            elif self._uart_transport is not None:
                try:
                    self._uart_transport.close()
                except Exception:
                    pass
                self._uart_transport = None
            chain = int(req.get("chain", 4))
            transport = self._new_transport(req, side=True)
            ctrl = EjtagUartController(transport, chain=chain)
            try:
                info = ctrl.connect()
            except Exception:
                try:
                    transport.close()
                except Exception:
                    pass
                raise
            self._uart = ctrl
            self._uart_transport = transport
            return self._ok(**info)

        if cmd == "uart_close":
            if self._uart is not None:
                try:
                    self._uart.close()
                except Exception:
                    pass
                self._uart = None
                self._uart_transport = None
            return self._ok()

        if cmd == "uart_send":
            if self._uart is None:
                raise NotConnectedError("uart not connected")
            raw = req.get("data", "")
            data = base64.b64decode(raw)
            self._uart.send(data)
            return self._ok(bytes_sent=len(data))

        if cmd == "uart_recv":
            if self._uart is None:
                raise NotConnectedError("uart not connected")
            count = int(req.get("count", 0))
            timeout = _wait_sec(req, "timeout", 1.0)
            data = self._uart.recv(count=count, timeout=timeout)
            return self._ok(data=base64.b64encode(data).decode("ascii"),
                            bytes_received=len(data))

        if cmd == "uart_status":
            if self._uart is None:
                raise NotConnectedError("uart not connected")
            return self._ok(**self._uart.status())

        raise ValueError(f"unknown cmd: {cmd}")


def _check_request_id(value: Any, field: str) -> Any:
    """A request id is a string or a number (``null`` means none)."""
    if value is None or (isinstance(value, (str, int, float)) and not isinstance(value, bool)):
        return value
    raise ValueError(f"{field} must be a string or a number")


def error_envelope(
    exc: BaseException,
    req: Any = None,
    *,
    log: bool = True,
    session_epoch: Optional[int] = None,
) -> Dict[str, Any]:
    """The reply for a request that raised *exc*.

    The traceback is logged (DEBUG on ``fcapz.rpc``, unless *log* is false
    because the caller logs it), not sent: a reply carries no source path.
    ``trace`` stays in the reply for clients written against schema 1.1, as
    the traceback's last line, ``Type: message``.
    """
    if log:
        _log.debug("request failed", exc_info=(type(exc), exc, exc.__traceback__))
    kind = exc.__class__.__name__
    resp: Dict[str, Any] = {
        "ok": False,
        "schema_version": _SCHEMA_VERSION,
        "error": str(exc),
        "type": kind,
        "trace": f"{kind}: {exc}" if str(exc) else kind,
    }
    if isinstance(req, dict) and req.get("request_id") is not None:
        resp["request_id"] = req["request_id"]
    if session_epoch is not None:
        resp["session_epoch"] = session_epoch
    return resp


def main() -> int:
    """The line protocol on stdin/stdout.

    Requests run one at a time, in order, on a worker thread, so this thread
    keeps reading: a ``cancel`` line is answered at once and interrupts the
    request in flight.  Replies to a request and to its cancel can therefore
    come in either order; match them by ``request_id``.
    """
    server = RpcServer()
    out_lock = threading.Lock()
    work: "queue.Queue[Any]" = queue.Queue()
    stop = object()  # not None: a "null" line is a request, answered in-band

    def reply(req: Any, run) -> None:
        try:
            resp = run()
        except Exception as exc:
            resp = error_envelope(exc, req, session_epoch=server.session_epoch)
        with out_lock:
            print(json.dumps(resp), flush=True)

    def worker() -> None:
        while True:
            req = work.get()
            if req is stop:
                return
            reply(req, lambda: server.handle(req))

    thread = threading.Thread(target=worker, name="fcapz-rpc-worker", daemon=True)
    thread.start()
    try:
        while True:
            try:
                line = input()
            except EOFError:
                break
            if not line.strip():
                continue
            try:
                req = json.loads(line)
            except Exception as exc:
                reply(None, lambda exc=exc: _raise(exc))
                continue
            if isinstance(req, dict) and req.get("cmd") == "cancel":
                reply(req, lambda req=req: server.handle(req))
            else:
                work.put(req)
    finally:
        work.put(stop)
        thread.join()
    return 0


def _raise(exc: BaseException) -> Dict[str, Any]:
    raise exc


if __name__ == "__main__":
    raise SystemExit(main())
