# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""MCP server for fpgacapZero lab automation.

The MCP SDK is an optional dependency. Import this module freely in the normal
package; the SDK is only imported when building/running the server.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import errno
import functools
import hmac
import importlib.metadata
import inspect
import math
import os
import stat
import queue
import json
import sys
import threading
import time
from threading import RLock
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, Optional

try:
    from pydantic import ConfigDict, Field, ValidationError
except ImportError:  # pragma: no cover - no SDK installed
    ConfigDict = dict  # type: ignore[assignment,misc]

    def Field(**_kw: Any) -> None:  # type: ignore[no-redef]  # noqa: N802
        return None

    class ValidationError(Exception):  # type: ignore[no-redef]
        pass

try:
    # pydantic -- and so the MCP tool schema -- refuses typing.TypedDict on
    # Python < 3.12, and the project supports 3.10. typing_extensions ships
    # with pydantic, so it is there whenever a schema is actually built; the
    # fallback only keeps this module importable without the MCP extra.
    from typing_extensions import NotRequired, TypedDict
except ImportError:  # pragma: no cover - no SDK installed
    from typing import TypedDict

    # typing.NotRequired is 3.11+, and this branch has to stay importable on
    # 3.10. Nothing evaluates the annotation without pydantic, so the name
    # only has to exist.
    try:
        from typing import NotRequired  # type: ignore[attr-defined]
    except ImportError:
        NotRequired = Optional  # type: ignore[assignment,misc]

from ._version import __version__
from .analyzer import CaptureNotReady
from .axi_decode import FAULT_FLAGS, PAIRING_ASSUMPTION
from .ejtagaxi import AXIError
from .probes import load_probe_text
from .transport import resolve_serial_port, validate_baudrate
from .udp_transport import DEFAULT_PORT as UDP_DEFAULT_PORT
from .rpc import (
    _SCHEMA_VERSION,
    NotConnectedError,
    NotEnabledError,
    RpcError,
    RpcServer,
)


JsonDict = dict[str, Any]

# Closed sets, spelled so the MCP client sees them as `enum` in the tool
# schema and can reject a bad value before spending a round trip on it. The
# session still validates: a schema is the client's contract, not the
# server's guarantee.
Backend = Literal["hw_server", "openocd", "usb_blaster", "ftdi", "serial", "udp"]
# JTAG IR-code presets; omitted, RPC infers one from the tap name.
IrTable = Literal["xilinx7", "ultrascale", "gowin", "polarfire", "efinix", "ecp5"]
# The debug cores one fcapz_connect can open. RPC `close` tears the whole
# board session down, so the ELA has no close of its own: "all" is it.
Core = Literal["ela", "eio", "axi", "uart"]
CloseTarget = Literal["all", "eio", "axi", "uart"]
CaptureFormat = Literal["json", "csv", "vcd"]
SampleRadix = Literal["hex", "int"]
TransactionKind = Literal["read", "write"]
FindOp = Literal["edges", "rising", "falling", "match", "bursts"]
TriggerMode = Literal["value_match", "edge_detect", "both"]
ExtTriggerMode = Literal[0, 1, 2]  # 0=disabled, 1=OR, 2=AND
StorQualMode = Literal[0, 1, 2]  # 0=off, 1=store on match, 2=store on no match
# 0=EQ 1=NEQ 2=LT 3=GT 4=LEQ 5=GEQ (2-5 need REL_COMPARE) 6=RISING 7=FALLING 8=CHANGED
CompareMode = Literal[0, 1, 2, 3, 4, 5, 6, 7, 8]
StageCombine = Literal[0, 1, 2, 3]  # 0=A only, 1=B only, 2=A and B, 3=A or B
StageIndex = Literal[0, 1, 2, 3]


class ProbeEntry(TypedDict):
    """One named sub-signal of the packed sample word."""

    name: str
    width: int
    # Optional: the probe parser defaults it to 0 (rpc._parse_probes).
    # Declaring it required would reject a map the CLI and web UI accept.
    lsb: NotRequired[int]


# ---------------------------------------------------------------------------
# Result shapes.
#
# A declared outputSchema is not documentation: FastMCP validates the return
# against it and drops anything the schema does not name from
# `structuredContent`. So only the payloads this module builds end to end are
# typed here. Everything else is an RPC response passed through verbatim --
# its keys vary with backend and core revision, and naming a subset would
# quietly delete the rest for any client reading structured output. Those
# tools keep an open `JsonDict` on purpose.
# ---------------------------------------------------------------------------


# Every field of these is always present. An optional TypedDict field is not
# actually optional on the wire: FastMCP dumps the validated model, so an
# absent field comes back as an injected null anyway -- and is advertised with
# a `"default": null` that contradicts its own declared type. One complete
# shape is both honest and easier to consume than two.


class SamplePage(TypedDict):
    """One page of `fcapz_get_capture_samples`."""

    available: bool
    reason: str | None
    total: int
    start: int
    count: int
    next_start: int | None
    radix: SampleRadix
    sample_width: int | None
    trigger_index: int | None
    # Sample records are shaped by the capture's probe map, so they stay open.
    samples: list[dict[str, Any]]
    segments: int | None
    fields: list[str] | None
    # A run-length capture stores each value once, with the sample clocks it
    # held: its records carry `run_length` and `clock`, and `total` counts
    # stored entries, not clocks.
    run_length_capture: bool


class AxiTransactionPage(TypedDict):
    """One page of `fcapz_axi_transactions`."""

    available: bool
    reason: str | None
    total: int
    start: int
    count: int
    next_start: int | None
    filters: dict[str, Any] | None
    # On every page, not just the first, and not only when the trace happened
    # to prove the assumption false. AXI4-Lite has no transaction IDs, so a
    # window that opened mid-transaction yields addresses that look perfectly
    # ordinary and are wrong. A reader who is shown the rows without the
    # caveat has no way to know that.
    pairing: dict[str, Any] | None
    # How the capture was taken, when it decides what can be reconstructed
    # (decimation and storage qualification drop cycles, and with them
    # handshakes). Null when no decode is cached.
    sampling: dict[str, Any] | None
    transactions: list[dict[str, Any]]


class CaptureMatches(TypedDict):
    """One page of `fcapz_find_in_capture`."""

    available: bool
    reason: str | None
    op: FindOp
    field: str | None
    radix: SampleRadix
    # Over every match, not just this page: "first/last sample where ..." is
    # answered without paging at all.
    total: int
    first_position: int | None
    last_position: int | None
    start: int
    count: int
    next_start: int | None
    trigger_index: int | None
    # Entry keys depend on `op` (an edge has from/to, a burst a length), so
    # the records stay open like sample records do.
    matches: list[dict[str, Any]]
    # Matches carry `clock` and a burst's `length` counts clocks.
    run_length_capture: bool


class CaptureChunk(TypedDict):
    """One byte window of `fcapz_get_last_capture_chunk`."""

    available: bool
    reason: str | None
    encoding: str | None
    offset: int
    max_bytes: int | None
    size_bytes: int
    chunk: str
    next_offset: int | None
    eof: bool


class SessionStatus(TypedDict):
    """Everything `fcapz_status` reports. Every field is always present."""

    mcp_server_version: str | None
    rpc_schema_version: str | None
    session_state: Literal["ready", "busy", "poisoned"]
    rpc_busy: bool
    active_rpc_cmd: str | None
    connected: bool
    eio_connected: bool
    axi_connected: bool
    uart_connected: bool
    capabilities: dict[str, Any]
    last_probe: dict[str, Any] | None
    last_capture_summary: dict[str, Any] | None
    last_capture_size_bytes: int | None
    last_eio_read: dict[str, Any] | None


class SequencerStageDict(TypedDict, total=False):
    """One trigger-sequencer stage; fields default as in `SequencerStage`.

    Two comparators (A, B) with their own compare mode, value and mask,
    combined by `combine`; once that holds `count_target` times the stage
    fires: to `next_state`, or the trigger itself when `is_final`.
    """

    __pydantic_config__ = ConfigDict(extra="forbid")

    cmp_mode_a: CompareMode
    cmp_mode_b: CompareMode
    combine: StageCombine
    next_state: StageIndex
    is_final: bool
    # SEQ_CFG holds 16 bits of it.
    count_target: Annotated[int, Field(ge=0, le=0xFFFF)]
    value_a: int | str
    mask_a: int | str
    value_b: int | str
    mask_b: int | str


class CaptureConfigDict(TypedDict, total=False):
    """Capture fields an agent may set.

    A TypedDict rather than `dict[str, Any]` so the tool schema names every
    field and its type instead of accepting anything and explaining the
    rejection afterwards. Bit vectors accept a base-prefixed string as well as
    an integer, because a value wider than 53 bits cannot survive a JSON
    number in a JavaScript client.

    `extra="forbid"` is load-bearing, not tidiness. Pydantic validates a
    TypedDict by *filtering*: without it `{"posttriger": 9}` is dropped before
    the call is made, the capture runs with the default posttrigger, the
    session's own unknown-key check never sees the typo, and the agent is
    told it succeeded. Forbidding extras puts `additionalProperties: false`
    in the published schema and names the offending field instead.
    """

    __pydantic_config__ = ConfigDict(extra="forbid")

    pretrigger: int
    posttrigger: int
    trigger_mode: TriggerMode
    trigger_value: int | str
    trigger_mask: int | str
    sample_width: int
    depth: int
    sample_clock_hz: int
    probes: list[ProbeEntry] | str
    probe_file: str
    allow_probe_layout_mismatch: bool
    channel: int
    # Runtime probe-mux slice (cores with probe_mux_w > 0 in fcapz_probe).
    probe_sel: int
    decimation: int
    ext_trigger_mode: ExtTriggerMode
    stor_qual_mode: StorQualMode
    stor_qual_value: int | str
    stor_qual_mask: int | str
    startup_arm: bool
    trigger_holdoff: int
    trigger_delay: int
    rle: bool
    post_clocks: int
    # The hardware trigger sequencer: up to fcapz_probe's trig_stages stages.
    trigger_sequence: list[SequencerStageDict]


_DEFAULT_CAPTURE_CHUNK_BYTES = 64 * 1024
_DEFAULT_FULL_CAPTURE_MAX_BYTES = 1024 * 1024
# Hard ceiling on a single full-capture tool result. A tool result is turned
# back into JSON on the event loop after the offloaded call returns, so the
# payload handed over here is a stall nothing else can interleave with --
# measured at roughly 5 ms per MB, and unbounded while `max_bytes=null` meant
# "no limit" (a 24 MB capture froze the loop for 125 ms and a deep segmented
# one for far longer). A caller may still ask for less, never for more: the
# whole payload is available from fcapz://last-capture, which serves a string
# that is already built and so costs nothing to serialize, or in pieces from
# fcapz_get_last_capture_chunk.
_MAX_FULL_CAPTURE_BYTES = 8 * 1024 * 1024
# Ceiling on AXI block ops: a single tool call reads/writes at most this many
# 32-bit words. Bounds both the JTAG round-trip time (watchdog) and the size of
# a dump landing straight in model context; larger transfers must be chunked.
_MAX_AXI_WORDS = 4096
_RPC_CANCEL_GRACE_SEC = 1.0
# How often a still-running hardware call reports that it is still running.
# Short enough that a client's progress bar moves, long enough that a 300 s
# capture does not produce a notification storm.
_PROGRESS_INTERVAL_SEC = 1.0
# The RPC layer caps every wait-bearing command at this many seconds
# (rpc._MAX_WAIT_SEC); callers are rejected above it rather than silently
# clamped, so the watchdog and the docstrings stay honest.
_MAX_WAIT_SEC = 300.0


@dataclass
class McpCapabilities:
    """Safety switches for MCP-exposed hardware operations."""

    allow_capture: bool = True
    allow_eio_write: bool = False
    allow_axi_write: bool = False
    # Inclusive byte-address ranges AXI writes are confined to. Empty means
    # the whole bus once allow_axi_write is on; --axi-write-range sets both.
    axi_write_ranges: tuple[tuple[int, int], ...] = ()
    allow_uart_send: bool = False
    allow_program: bool = False
    bitfile_root: Path | None = None
    probe_root: Path | None = None
    # Hosts the agent may point a backend at. Empty means loopback only:
    # `host` otherwise lets an agent reach any hw_server/OpenOCD on the LAN.
    allowed_hosts: tuple[str, ...] = ()
    rpc_timeout_sec: float = 30.0
    rpc_cancel_grace_sec: float = _RPC_CANCEL_GRACE_SEC


def _format_ranges(ranges: tuple[tuple[int, int], ...]) -> list[str]:
    return [f"0x{lo:08X}-0x{hi:08X}" for lo, hi in ranges]


def _axi_write_range(text: str) -> tuple[int, int]:
    """argparse type for --axi-write-range LO:HI (inclusive byte addresses)."""
    lo_text, sep, hi_text = text.partition(":")
    try:
        if not sep:
            raise ValueError
        lo, hi = int(lo_text, 0), int(hi_text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected LO:HI byte addresses such as 0x40000000:0x4000FFFF, got {text!r}"
        ) from None
    if not 0 <= lo <= hi <= 0xFFFFFFFF:
        raise argparse.ArgumentTypeError(
            f"range {text!r} must satisfy 0 <= LO <= HI <= 0xFFFFFFFF"
        )
    return lo, hi


class FcapzMcpError(RuntimeError):
    """Error raised for structured MCP/session failures."""

    def __init__(
        self,
        message: str,
        *,
        payload: JsonDict | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.payload = dict(payload or {"error": message})
        self.code = code


# What a caller should do about each failure. MCP has no structured error
# channel -- a tool error reaches the agent as text -- so every failure is
# rendered as one compact JSON object instead of prose the agent has to
# pattern-match. `retryable` says whether repeating the identical call could
# ever work; `action` says what to do first when it could not.
_ERROR_ACTIONS: dict[str, tuple[bool, str]] = {
    "busy": (
        True,
        "wait for the running command to finish (fcapz_status shows "
        "active_rpc_cmd); JTAG runs one command at a time",
    ),
    "session_recovering": (
        True,
        "wait for the session to finish tearing down the abandoned command "
        "(fcapz_status shows session_state), then reconnect",
    ),
    "watchdog_timeout": (
        True,
        "the board session was torn down; call fcapz_connect again before "
        "retrying",
    ),
    "capture_not_ready": (
        True,
        "the trigger has not fired yet and the core is still armed; keep "
        "polling with fcapz_capture_wait, or widen the trigger",
    ),
    "timeout": (
        True,
        "the wait expired without the hardware finishing; retry with a larger "
        "timeout, or check that the trigger can fire",
    ),
    "not_connected": (
        True,
        "call fcapz_connect with the matching `core` first",
    ),
    "not_permitted": (
        False,
        "the operator must restart fcapz-mcp with the capability flag named "
        "in the message; no call can enable it",
    ),
    "invalid_argument": (False, "fix the argument named in the message"),
    "not_found": (False, "check the path; it does not exist on the server"),
    "unknown_tool": (
        False,
        "this server does not publish that tool; list the tools again -- the "
        "surface depends on which capability flags the operator enabled",
    ),
    "hardware_error": (
        True,
        "the board or backend rejected the command; check the connection and "
        "the core's state (fcapz_status, fcapz_probe)",
    ),
    "internal": (False, "report this; it is a bug in fcapz-mcp"),
}


class UnknownToolError(LookupError):
    """A call for a tool this server does not publish."""


class McpWatchdogTimeout(TimeoutError):
    """The MCP watchdog gave up on a still-running RPC worker.

    Distinct from a plain ``TimeoutError`` delivered *through* the worker (an
    RPC-layer wait that expired but returned control cleanly): a watchdog
    timeout means the worker is or was abandoned, so callers that treat an
    RPC-side timeout as normal polling can re-raise this one instead.
    """


# JSON numbers are IEEE-754 doubles in most MCP clients (Claude Code and any
# other JS/TS host parse with `JSON.parse`), so integers above 2**53-1 are
# silently rounded. A 160-bit AXI-monitor sample would lose its low bits --
# exactly the awaddr/wdata/wstrb an agent is trying to read. Encode anything
# too wide as a hex string instead, and say so in the payload.
_JSON_SAFE_INT_MAX = (1 << 53) - 1
_WIDE_VALUE_KEYS = ("samples", "timestamps")


def _is_wide_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and (
        value > _JSON_SAFE_INT_MAX or value < -_JSON_SAFE_INT_MAX
    )


def _hex_int(value: int) -> str:
    return f"-0x{-value:x}" if value < 0 else f"0x{value:x}"


def _encode_wide_ints(obj: Any) -> tuple[Any, bool]:
    """Recursively hex-encode ints that exceed JSON's exact-integer range.

    Returns ``(converted, changed)``. Within a ``samples``/``timestamps`` list
    the encoding is all-or-nothing: if any entry is too wide every entry in
    that list is encoded, so an agent never has to handle a list that mixes
    ints and hex strings.
    """
    if isinstance(obj, dict):
        out: JsonDict = {}
        changed = False
        for key, value in obj.items():
            if key in _WIDE_VALUE_KEYS and isinstance(value, list):
                value, sub = _encode_value_list(value)
            else:
                value, sub = _encode_wide_ints(value)
            changed = changed or sub
            out[key] = value
        return out, changed
    if isinstance(obj, list):
        items = [_encode_wide_ints(item) for item in obj]
        changed = any(sub for _, sub in items)
        return [item for item, _ in items], changed
    if _is_wide_int(obj):
        return _hex_int(obj), True
    return obj, False


def _encode_value_list(entries: list[Any]) -> tuple[list[Any], bool]:
    """Hex-encode a samples/timestamps list uniformly if any value is too wide."""
    if not any(
        _is_wide_int(e.get("value")) for e in entries if isinstance(e, dict)
    ):
        return entries, False
    out = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("value"), int):
            entry = {**entry, "value": _hex_int(entry["value"])}
        out.append(entry)
    return out, True


class _CommandState:
    """Lifecycle of one hardware command, guarded by the session state lock."""

    PENDING = "pending"    # queued or running
    COMMITTED = "committed"  # finished and session state updated; reply posted
    ABANDONED = "abandoned"  # watchdog gave up; owner must recover, not commit
    RECONCILED = "reconciled"  # owner finished tearing the abandoned call down


@dataclass
class _HardwareCommand:
    """One RPC request plus the state commit that must be atomic with it.

    The commit runs on the owner thread while the command still holds the
    hardware, so a caller can never observe (or interleave with) a completed
    RPC whose session state has not been written yet.
    """

    req: JsonDict
    commit: Callable[..., Any]
    # Optional heavy derivation from the response (a capture's JSON snapshot),
    # run on the owner thread *before* the lock is taken. Its result is handed
    # to ``commit`` as a second argument.
    prepare: Callable[[JsonDict], Any] | None = None
    reply: "queue.Queue[tuple[bool, object]]" = field(
        default_factory=lambda: queue.Queue(maxsize=1)
    )
    done: threading.Event = field(default_factory=threading.Event)
    state: str = _CommandState.PENDING


@dataclass(frozen=True)
class _CaptureCache:
    """Immutable snapshot of the last capture, published by a single assignment.

    Every derived view — the JSON text, its UTF-8 bytes, the byte size, and the
    compact summary — is computed once at store time and never mutated. A reader
    that grabs one ``_capture_cache`` reference therefore sees a fully
    consistent set even if a new capture lands concurrently (FastMCP runs sync
    tools/resources in a thread pool, so stores and reads can interleave).
    """

    payload: JsonDict
    json_text: str
    json_bytes: bytes
    size_bytes: int
    summary: JsonDict


def _error_code(exc: BaseException) -> str:
    """Classify a failure into one of the codes callers can act on.

    The RPC layer is called in-process, so its exceptions arrive as
    themselves rather than as an ``{"ok": false}`` envelope. Both routes are
    classified here: an ordinary "not connected" must read the same whichever
    way it came, and must never be reported as an internal bug.
    """
    if isinstance(exc, PermissionError):
        return "not_permitted"
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    if isinstance(exc, UnknownToolError):
        return "unknown_tool"
    if isinstance(exc, NotEnabledError):
        return "not_permitted"
    if isinstance(exc, NotConnectedError):
        return "not_connected"
    if isinstance(exc, McpWatchdogTimeout):
        return "watchdog_timeout"
    if isinstance(exc, CaptureNotReady):
        return "capture_not_ready"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, FcapzMcpError):
        if exc.code:
            return exc.code
        # An RPC refusal relayed as an envelope. "not connected" is the one
        # worth separating: the common first-call mistake, obvious remedy.
        if _reads_as_not_connected(exc):
            return "not_connected"
        return "hardware_error"
    if isinstance(exc, ValidationError):
        # Argument validation, raised by the schema before the tool ran.
        return "invalid_argument"
    if isinstance(exc, ValueError):
        return "invalid_argument"
    if isinstance(exc, (RpcError, ConnectionError, OSError, AXIError)):
        # The board or the backend refused, the link failed, or the AXI bus
        # answered with an error response. Not a bug in this server.
        return "hardware_error"
    if isinstance(exc, RuntimeError) and getattr(exc, "_fcapz_from_backend", False):
        # A transport's own failure report. A TypeError or KeyError from the
        # same call is still a bug, and still says so.
        return "hardware_error"
    if _reads_as_not_connected(exc):
        return "not_connected"
    return "internal"


def _reads_as_not_connected(exc: BaseException) -> bool:
    """Last-resort match for a backend that reports it in prose only."""
    return "not connected" in str(exc).lower()


def _coded_error(exc: BaseException) -> Exception:
    """Re-render a failure as one machine-readable JSON object.

    A tool error reaches the agent as the exception's text and nothing else,
    so the code, whether a retry could help, and what to do instead all have
    to travel in it.
    """
    code = _error_code(exc)
    retryable, action = _ERROR_ACTIONS.get(code, _ERROR_ACTIONS["internal"])
    body: JsonDict = {
        "code": code,
        "message": str(exc),
        "retryable": retryable,
        "action": action,
    }
    detail = getattr(exc, "payload", None)
    if isinstance(detail, dict):
        rpc_error = detail.get("error")
        if rpc_error is not None:
            body["detail"] = rpc_error
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    try:
        # Preserve the class where we can: callers (and tests) catch by type.
        coded = type(exc)(text)
    except Exception:  # noqa: BLE001
        # Not every exception takes a single message argument -- pydantic's
        # ValidationError does not. The body is what has to survive.
        coded = FcapzMcpError(text)
    # So the call_tool seam can tell an already-coded failure from one that
    # never reached a tool body, and pass the former through untouched.
    coded._fcapz_coded = body  # type: ignore[attr-defined]
    return coded


def _coded_body(exc: BaseException) -> JsonDict | None:
    """The coded body already attached somewhere in this exception's chain."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        body = getattr(cur, "_fcapz_coded", None)
        if isinstance(body, dict):
            return body
        cur = cur.__cause__ or cur.__context__
    return None


def _coded_call_failure(name: str, exc: BaseException) -> JsonDict:
    """One coded body for any failure of a tool call, however it arose.

    Two things can fail: the tool body, already coded by :func:`_coded`, and
    argument validation, which runs *before* the body and would otherwise
    reach the agent as pydantic prose with no code, no ``retryable`` and no
    remedy. Both end up here so a client can parse one shape unconditionally.
    """
    body = _coded_body(exc)
    if body is None:
        cause = exc.__cause__ or exc.__context__ or exc
        coded = _coded_error(cause)
        body = getattr(coded, "_fcapz_coded")
    return {**body, "tool": name}


def _coded(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Give a tool's failures a code and retry guidance."""

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def guarded_async(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:
                raise _coded_error(exc) from exc

        return guarded_async

    @functools.wraps(fn)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            raise _coded_error(exc) from exc

    return guarded


def _offloaded(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a blocking tool in a worker thread.

    FastMCP awaits a sync tool directly on the event loop, so every JTAG
    round trip froze the whole server -- a 300 s capture made it answer
    nothing at all, not even a status poll, for five minutes. Hardware access
    is still serialized by the owner thread; this only keeps the loop free to
    serve the calls that do not need hardware.
    """
    if inspect.iscoroutinefunction(fn):
        return fn

    @functools.wraps(fn)
    async def offloaded(*args: Any, **kwargs: Any) -> Any:
        import anyio.to_thread

        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    return offloaded


async def _with_progress(ctx: Any, label: str, call: Callable[[], Any], total: float):
    """Run a blocking call, saying it is still running while it runs.

    There is no progress to report from inside a JTAG readout, so the honest
    measure is elapsed time against the timeout the caller set -- enough for a
    client to show that the server is alive and how much of the budget is
    gone.
    """
    import anyio

    outcome: dict[str, Any] = {}

    async with anyio.create_task_group() as tg:

        async def worker() -> None:
            try:
                outcome["value"] = await anyio.to_thread.run_sync(call)
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                outcome["error"] = exc
            finally:
                tg.cancel_scope.cancel()

        async def ticker() -> None:
            started = time.monotonic()
            while True:
                await anyio.sleep(_PROGRESS_INTERVAL_SEC)
                elapsed = time.monotonic() - started
                try:
                    await ctx.report_progress(
                        min(elapsed, total),
                        total,
                        f"{label}: {elapsed:.0f}s elapsed of up to {total:.0f}s",
                    )
                except Exception:  # noqa: BLE001
                    # No progress token, or a client that will not take one.
                    # Saying so is optional; finishing the capture is not.
                    return

        tg.start_soon(worker)
        tg.start_soon(ticker)

    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


@dataclass
class FcapzMcpSession:
    """Small stateful facade over :class:`RpcServer` for MCP tools."""

    rpc: RpcServer = field(default_factory=RpcServer)
    capabilities: McpCapabilities = field(default_factory=McpCapabilities)
    connected: bool = False
    eio_connected: bool = False
    axi_connected: bool = False
    uart_connected: bool = False
    last_probe: JsonDict | None = None
    last_eio_read: JsonDict | None = None
    last_rpc_schema_version: str | None = _SCHEMA_VERSION
    _capture_cache: "_CaptureCache | None" = field(default=None, init=False, repr=False)
    # The connected AXI bridge's address width, which bounds a confined write.
    _axi_addr_w: int | None = field(default=None, init=False, repr=False)
    _eio_addressed: bool = field(default=False, init=False, repr=False)
    # (port, chain) of an ELA session on the serial backend: the only place a
    # serial EIO can go.
    _serial_session: tuple[str, int] | None = field(default=None, init=False, repr=False)
    # (host, port) of an ELA session on the UDP register link.
    _udp_session: tuple[str, int] | None = field(default=None, init=False, repr=False)
    # One lock guards session state, the active-command slot and every command
    # state transition, so a commit and a watchdog giveup cannot interleave.
    _rpc_lock: RLock = field(default_factory=RLock, init=False, repr=False)
    _active_rpc_cmd: str | None = field(default=None, init=False, repr=False)
    _poisoned: bool = field(default=False, init=False, repr=False)
    _owner: threading.Thread | None = field(default=None, init=False, repr=False)
    _command_q: "queue.Queue[_HardwareCommand | None]" = field(
        default_factory=queue.Queue, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if isinstance(self.rpc, RpcServer):
            self.rpc.axi_core_write_guard = self._check_axi_core_write

    # Derived from the schema the agent is shown, so the two cannot drift.
    _CAPTURE_CONFIG_KEYS = frozenset(CaptureConfigDict.__annotations__)

    @property
    def last_capture(self) -> JsonDict | None:
        """The last capture's raw payload, or None. Read-only view of the cache."""
        cache = self._capture_cache
        return cache.payload if cache is not None else None

    def _worker_join_timeout(self, req: JsonDict) -> float:
        """Seconds to let the RPC worker run before the watchdog declares a timeout.

        Wait-bearing commands (``capture``/``capture_wait``/``uart_recv``) carry
        their own ``timeout``; the watchdog must outlast it. Otherwise a caller
        that legitimately waits longer than ``rpc_timeout_sec`` for a trigger
        would trip the watchdog, orphan the still-running worker, and force a
        teardown-and-reconnect on a call that was only ever going to be slow.

        The extra headroom on top of the caller's own ``timeout`` is a full
        ``rpc_timeout_sec`` window, not a small constant: the RPC call also has
        to *read back* the samples after the trigger fires, and on the slow
        transports (quartus_stp per-register fallback, OpenOCD) a deep capture's
        readback can take many seconds. A fixed margin would trip mid-readback.
        """
        base = self.capabilities.rpc_timeout_sec
        wait = req.get("timeout")
        if wait is None:
            return base
        try:
            wait = float(wait)
        except (TypeError, ValueError):
            return base
        return max(base, wait + base)

    # ---- single hardware owner ---------------------------------------
    #
    # The JTAG transport is strictly single-threaded, and the RPC call plus the
    # session-state write that follows it must be one indivisible step. Both
    # are therefore done on one long-lived owner thread fed by a queue, rather
    # than on a thread spawned per call: a caller can no longer slip between a
    # finished RPC and its commit (losing a close, or publishing an older
    # capture over a newer one), and an abandoned command can be reconciled
    # instead of silently leaving the wrapper's view of the board wrong.

    def _ensure_owner(self) -> None:
        """Start the owner thread on first use. Caller holds ``_rpc_lock``."""
        if self._owner is not None and self._owner.is_alive():
            return
        self._owner = threading.Thread(
            target=self._owner_loop, name="fcapz-mcp-hardware", daemon=True
        )
        self._owner.start()

    def _owner_loop(self) -> None:
        while True:
            cmd = self._command_q.get()
            if cmd is None:  # shutdown sentinel
                return
            self._run_command(cmd)

    def _run_command(self, cmd: _HardwareCommand) -> None:
        drops = getattr(self.rpc, "link_drops", None)
        try:
            raw: object = self.rpc.handle(cmd.req)
            failure: BaseException | None = None
        except BaseException as exc:  # noqa: BLE001 - relayed to the caller
            raw, failure = None, exc
            # Transports report a board that answered wrongly -- no cores in
            # the bitstream, a quartus_stp error line -- as a bare
            # RuntimeError. Mark where it came from so it is classified as
            # the hardware condition it is, not as a bug in this server.
            try:
                exc._fcapz_from_backend = True  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - a slotted exception; leave it
                pass

        # Response checking and any heavy derivation happen off the lock: they
        # read only this response, and holding the hardware lock through a
        # megabyte of json.dumps would stall fcapz_status and delay a
        # concurrent caller's "busy" reply for exactly as long.
        checked: JsonDict | None = None
        prepared: Any = None
        if failure is None:
            try:
                checked = self._ok_response(raw)  # type: ignore[arg-type]
                if cmd.prepare is not None:
                    prepared = cmd.prepare(checked)
            except BaseException as exc:  # noqa: BLE001
                failure = exc

        with self._rpc_lock:
            if cmd.state == _CommandState.ABANDONED:
                # The watchdog already gave up and told the caller so. Do not
                # commit: the session must be reconciled, not quietly advanced.
                recover = True
            else:
                recover = False
                if failure is not None:
                    outcome: tuple[bool, object] = (False, failure)
                    if drops is not None and getattr(self.rpc, "link_drops", drops) != drops:
                        # The RPC ended the session while failing (the UDP
                        # link was taken over or lost): stop reporting it.
                        self._reset_session_state()
                else:
                    try:
                        outcome = (
                            True,
                            cmd.commit(checked, prepared)
                            if cmd.prepare is not None
                            else cmd.commit(checked),
                        )
                    except BaseException as exc:  # noqa: BLE001
                        outcome = (False, exc)
                cmd.state = _CommandState.COMMITTED
                cmd.reply.put(outcome)
                self._active_rpc_cmd = None

        if recover:
            self._recover_after_abandoned(cmd)
        cmd.done.set()

    def _recover_after_abandoned(self, cmd: _HardwareCommand) -> None:
        """Reconcile after a command the caller stopped waiting for.

        The RPC layer may have connected, closed, or captured in the meantime,
        so the only safe assumption is that nothing is where the wrapper left
        it. Tear the board session down for real, wipe wrapper state, and only
        then accept new commands.
        """
        # Teardown runs on this thread, so a transport that blocks here would
        # wedge the owner for good. Give the abort hook a second chance from a
        # timer thread rather than trusting the close to return on its own.
        nudge = self._recovery_nudge(cmd)
        try:
            self.rpc.handle({"cmd": "close"})
        except Exception as exc:  # noqa: BLE001 - best effort teardown
            self._emit_rpc_error("recover_teardown", "close", exc)
        finally:
            if nudge is not None:
                nudge.cancel()
        with self._rpc_lock:
            # Ordering matters: whichever of this and _poison() takes the lock
            # first, the session ends up usable. Taking it second clears the
            # flag; taking it first marks the command reconciled so _poison()
            # knows not to set one.
            self._reset_session_state()
            self._active_rpc_cmd = None
            self._poisoned = False
            cmd.state = _CommandState.RECONCILED

    def _cancel_for(self, cmd: _HardwareCommand, name: str, step: str) -> None:
        """Abort the backend, but only while ``cmd`` still owns the hardware.

        ``cancel_active`` is not command-scoped -- it aborts whatever the RPC
        session currently holds. Called a moment too late it reaches straight
        through a finished command and kills the one that started after it,
        which for a watchdog whose grace window has expired, or for a nudge
        timer that fires just as recovery completes, is a real ordering.

        The check and the abort are therefore one step under ``_rpc_lock``:
        while it is held the owner cannot advance this command and
        ``_rpc_call`` cannot admit the next one. Holding it across the abort
        is safe and deliberate -- the blocked owner thread does not take this
        lock until its RPC call returns, and a transport's ``cancel`` only
        closes a handle or kills a child. It can hold the lock for as long as
        that takes (a second or two at worst), which is the price of not
        cancelling the wrong command.
        """
        cancel = getattr(self.rpc, "cancel_active", None)
        if not callable(cancel):
            return
        with self._rpc_lock:
            if cmd.state not in (_CommandState.PENDING, _CommandState.ABANDONED):
                # Committed or reconciled: whatever is on the hardware now is
                # not ours to abort.
                return
            try:
                cancel()
            except Exception as exc:  # noqa: BLE001
                self._emit_rpc_error(step, name, exc)

    def _recovery_nudge(self, cmd: _HardwareCommand) -> "threading.Timer | None":
        """Arm a delayed second abort in case the teardown close hangs."""
        if not callable(getattr(self.rpc, "cancel_active", None)):
            return None
        timer = threading.Timer(
            self.capabilities.rpc_cancel_grace_sec,
            self._cancel_for,
            args=(cmd, "close", "recover_nudge"),
        )
        timer.daemon = True
        timer.start()
        return timer

    def _rpc_call(
        self,
        req: JsonDict,
        commit: Callable[..., Any] | None = None,
        prepare: Callable[[JsonDict], Any] | None = None,
    ) -> Any:
        """Run one hardware command on the owner thread and commit it atomically.

        ``commit`` runs on the owner thread with the hardware still held, and
        its return value is what this call returns (default: the response).
        ``prepare`` runs first, without the lock, for work too expensive to do
        under it; its result becomes ``commit``'s second argument.
        """
        cmd = _HardwareCommand(
            req=req,
            commit=commit or (lambda response: response),
            prepare=prepare,
        )
        name = str(req.get("cmd"))
        with self._rpc_lock:
            if self._poisoned:
                raise FcapzMcpError(
                    f"fcapz session is recovering from an abandoned "
                    f"{self._active_rpc_cmd!r} call and is not accepting hardware "
                    "commands; retry shortly (fcapz_status shows session_state)",
                    code="session_recovering",
                )
            if self._active_rpc_cmd is not None:
                raise FcapzMcpError(
                    f"fcapz is busy running {self._active_rpc_cmd!r}; the JTAG "
                    "transport takes one command at a time — wait for it to "
                    "finish (fcapz_status shows session_state)",
                    code="busy",
                )
            self._active_rpc_cmd = name
            self._ensure_owner()
        self._command_q.put(cmd)

        timeout = self._worker_join_timeout(req)
        try:
            ok, value = cmd.reply.get(timeout=timeout)
        except queue.Empty:
            return self._handle_watchdog_timeout(cmd, name, timeout)
        if not ok:
            raise value  # type: ignore[misc]
        return value

    def _handle_watchdog_timeout(
        self, cmd: _HardwareCommand, name: str, timeout: float
    ) -> Any:
        """Decide what to do about a command that outran its watchdog."""
        if callable(getattr(self.rpc, "cancel_active", None)):
            # A transport that can abort: stop it, then give it the grace
            # window to unwind. The result is not trustworthy either way.
            #
            # The decision is taken once, under the lock, from the state this
            # thread just wrote. Re-reading `cmd.state` outside it was a race:
            # the owner can reconcile an abandoned command in between, and the
            # reader would then see neither PENDING nor ABANDONED, fall
            # through, and call `reply.get_nowait()` on a command that
            # reconciliation never posts a reply for -- surfacing as a bare
            # queue.Empty instead of the watchdog error.
            with self._rpc_lock:
                abandoned = cmd.state == _CommandState.PENDING
                if abandoned:
                    cmd.state = _CommandState.ABANDONED
            if abandoned:
                self._cancel_for(cmd, name, "cancel_active")
                cmd.done.wait(self.capabilities.rpc_cancel_grace_sec)
                if self._reconciled(cmd):
                    raise McpWatchdogTimeout(
                        f"fcapz RPC call {name!r} was cancelled after {timeout:g}s; "
                        "the board session was torn down — reconnect before retrying"
                    )
                self._poison(cmd, name, timeout)
            # It committed while we were deciding: fall through and take it.
        else:
            # No abort hook. The call may simply be a slow readback finishing
            # late, so allow the grace window and salvage a real result rather
            # than throwing away a completed capture.
            try:
                ok, value = cmd.reply.get(timeout=self.capabilities.rpc_cancel_grace_sec)
            except queue.Empty:
                with self._rpc_lock:
                    if cmd.state == _CommandState.PENDING:
                        cmd.state = _CommandState.ABANDONED
                        self._poison(cmd, name, timeout)
            else:
                if not ok:
                    raise value  # type: ignore[misc]
                return value
        try:
            ok, value = cmd.reply.get_nowait()
        except queue.Empty:
            # Belt and braces. Every path above either raises or leaves a
            # reply behind, but an empty queue here must still read as the
            # watchdog firing rather than as an internal error.
            raise McpWatchdogTimeout(
                f"fcapz RPC call {name!r} timed out after {timeout:g}s and left "
                "no result; the board session was torn down — reconnect before "
                "retrying"
            ) from None
        if not ok:
            raise value  # type: ignore[misc]
        return value

    def _reconciled(self, cmd: _HardwareCommand) -> bool:
        with self._rpc_lock:
            return cmd.state == _CommandState.RECONCILED

    def _poison(self, cmd: _HardwareCommand, name: str, timeout: float) -> None:
        """Refuse further hardware commands until the owner has reconciled.

        ``done.wait()`` can miss its deadline by a hair while recovery is
        finishing, so the flag is only raised for a command the owner has not
        already reconciled — otherwise nothing would ever clear it again and
        the session would refuse hardware for the rest of its life.
        """
        with self._rpc_lock:
            if cmd.state == _CommandState.RECONCILED:
                raise McpWatchdogTimeout(
                    f"fcapz RPC call {name!r} was cancelled after {timeout:g}s; "
                    "the board session was torn down — reconnect before retrying"
                )
            self._poisoned = True
        raise McpWatchdogTimeout(
            f"fcapz RPC call {name!r} timed out after {timeout:g}s and is still "
            "running; the session will be torn down and reset when it returns "
            "(fcapz_status shows session_state) — reconnect after that"
        )

    def _ok_response(self, response: JsonDict) -> JsonDict:
        if not response.get("ok", False):
            error = response.get("error", response)
            if isinstance(error, str):
                message = error
            elif isinstance(error, dict) and isinstance(error.get("message"), str):
                # Prefer the sentence over a dump of the whole error object;
                # the object still travels as `detail` (see _coded_error).
                message = error["message"]
            else:
                message = json.dumps(error, sort_keys=True)
            raise FcapzMcpError(message, payload=response)
        if "schema_version" in response:
            self.last_rpc_schema_version = str(response["schema_version"])
        return response

    @staticmethod
    def _emit_rpc_error(step: str, cmd: str, exc: BaseException) -> None:
        payload = {
            "event": "rpc_cancel_error",
            "errors": [
                {
                    "step": step,
                    "cmd": cmd,
                    "type": exc.__class__.__name__,
                    "message": str(exc),
                }
            ],
        }
        print(json.dumps(payload, separators=(",", ":")), file=sys.stderr)

    # ---- commits ------------------------------------------------------
    # Each runs on the owner thread, under the session lock, while the command
    # still holds the hardware. Keep them small and non-blocking.

    def _commit_connected(self, response: JsonDict, req: JsonDict) -> JsonDict:
        self.connected = True
        if "axi_bridge" in response:
            self._commit_axi_connected(response["axi_bridge"])
        chain = response.get("chain")
        self._serial_session = (
            (req["serial_port"], chain)
            if req.get("backend") == "serial" and isinstance(chain, int)
            else None
        )
        self._udp_session = (
            (req["host"], req["port"]) if req.get("backend") == "udp" else None
        )
        return response

    def _commit_closed(self, response: JsonDict) -> JsonDict:
        self._reset_session_state()
        return response

    def _commit_probe(self, response: JsonDict) -> JsonDict:
        self.last_probe = dict(response.get("probe", {}))
        return response

    def _commit_eio_connected(self, response: JsonDict) -> JsonDict:
        self.eio_connected = True
        self._eio_addressed = "axi_base" in response
        self.last_eio_read = None
        if "axi_bridge" in response:
            self._commit_axi_connected(response["axi_bridge"])
        return response

    def _commit_eio_closed(self, response: JsonDict) -> JsonDict:
        self.eio_connected = False
        self._eio_addressed = False
        self.last_eio_read = None
        return response

    def _commit_eio_read(self, response: JsonDict) -> JsonDict:
        response = dict(response)
        value = response.get("value")
        if _is_wide_int(value):
            # RPC sends both `value` (a JSON number) and `value_hex`. Past 53
            # bits a JS client rounds the number, so the same register would
            # read two different ways in one response. Hand over the exact
            # one and say so.
            response["value"] = _hex_int(value)
            response["value_encoding"] = "hex"
        self.last_eio_read = dict(response)
        return response

    def _commit_axi_connected(self, response: JsonDict) -> JsonDict:
        self.axi_connected = True
        addr_w = response.get("addr_w")
        self._axi_addr_w = addr_w if isinstance(addr_w, int) and 0 < addr_w <= 64 else None
        return response

    def _commit_axi_closed(self, response: JsonDict) -> JsonDict:
        self.axi_connected = False
        self._axi_addr_w = None
        return response

    def _commit_uart_connected(self, response: JsonDict) -> JsonDict:
        self.uart_connected = True
        return response

    def _commit_uart_closed(self, response: JsonDict) -> JsonDict:
        self.uart_connected = False
        return response

    def _reset_session_state_after_cancel(self) -> None:
        self._reset_session_state()

    def _reset_session_state(self) -> None:
        """Drop every connection flag and cached readout in one place."""
        self.connected = False
        self.eio_connected = False
        self._eio_addressed = False
        self.axi_connected = False
        self._axi_addr_w = None
        self.uart_connected = False
        self._serial_session = None
        self._udp_session = None
        self.last_probe = None
        self._capture_cache = None
        self.last_eio_read = None

    @staticmethod
    def _server_version() -> str | None:
        try:
            return importlib.metadata.version("fpgacapzero")
        except importlib.metadata.PackageNotFoundError:
            return __version__ or None

    @staticmethod
    def _default_tap(backend: str) -> str:
        return "xc7a100t.tap" if backend == "openocd" else "xc7a100t"

    @staticmethod
    def _default_eio_chain(backend: str) -> int:
        if backend == "usb_blaster":
            return 0
        if backend == "udp":
            return 1  # the link has one register bus
        return 3

    @staticmethod
    def _reject_fields(backend: str, fields: dict[str, object | None]) -> None:
        present = sorted(name for name, value in fields.items() if value is not None)
        if present:
            raise ValueError(
                f"{', '.join(present)} not supported for backend {backend!r}"
            )

    # FtdiMpsseTransport's TCK range.
    _TCK_MHZ_RANGE = (0.001, 30.0)

    @classmethod
    def _validated_tck_mhz(cls, tck_mhz: float) -> float:
        lo, hi = cls._TCK_MHZ_RANGE
        value = float(tck_mhz)
        if not lo <= value <= hi:  # also refuses NaN
            raise ValueError(f"tck_mhz must be in {lo}..{hi}, got {tck_mhz!r}")
        return value

    @staticmethod
    def _validated_serial_port(serial_port: str | None) -> str:
        """Confine `serial_port` to a serial port this machine has (see
        :func:`fcapz.transport.resolve_serial_port`)."""
        return resolve_serial_port(serial_port)

    @staticmethod
    def _validated_port(port: int) -> int:
        port_i = int(port)
        if not 1 <= port_i <= 65535:
            raise ValueError(f"port must be in 1..65535, got {port_i}")
        return port_i

    def _add_connection_fields(
        self,
        req: JsonDict,
        *,
        backend: str,
        host: str | None,
        port: int | None,
        tap: str | None,
        hardware: str | None,
        quartus_stp: str | None,
        ir_table: IrTable | None,
        serial_port: str | None,
        baudrate: int | None,
        tck_mhz: float | None,
    ) -> None:
        if backend in ("hw_server", "openocd"):
            self._reject_fields(
                backend,
                {
                    "hardware": hardware,
                    "quartus_stp": quartus_stp,
                    "serial_port": serial_port,
                    "baudrate": baudrate,
                    "tck_mhz": tck_mhz,
                },
            )
            req["host"] = self._validated_host(host)
            req["tap"] = tap or self._default_tap(backend)
            if ir_table is not None:
                req["ir_table"] = ir_table
            if port is not None:
                req["port"] = self._validated_port(port)
            return

        if backend == "ftdi":
            # A USB adapter in this machine: `hardware` names it (D2XX
            # description or serial), and the IR codes come from the IDCODE
            # unless `ir_table` says otherwise.
            self._reject_fields(
                backend,
                {
                    "host": host,
                    "port": port,
                    "tap": tap,
                    "quartus_stp": quartus_stp,
                    "serial_port": serial_port,
                    "baudrate": baudrate,
                },
            )
            if hardware is not None:
                req["hardware"] = hardware
            if ir_table is not None:
                req["ir_table"] = ir_table
            if tck_mhz is not None:
                req["tck_mhz"] = self._validated_tck_mhz(tck_mhz)
            return

        if backend == "udp":
            # The board's register bus over Ethernet: host/port name the
            # board itself, not a probe daemon, so nothing JTAG-shaped
            # applies.  A board address is a network host like any other:
            # loopback only unless started with --allow-host.
            self._reject_fields(
                backend,
                {
                    "tap": tap,
                    "hardware": hardware,
                    "quartus_stp": quartus_stp,
                    "ir_table": ir_table,
                    "serial_port": serial_port,
                    "baudrate": baudrate,
                    "tck_mhz": tck_mhz,
                },
            )
            if not host:
                raise ValueError("backend 'udp' needs host: the board's IP address or name")
            req["host"] = self._validated_host(host)
            req["port"] = UDP_DEFAULT_PORT if port is None else self._validated_port(port)
            return

        if backend == "serial":
            # The byte-stream TAP bridge: a serial port, no JTAG probe, so
            # nothing JTAG-shaped applies.
            self._reject_fields(
                backend,
                {
                    "host": host,
                    "port": port,
                    "tap": tap,
                    "hardware": hardware,
                    "quartus_stp": quartus_stp,
                    "ir_table": ir_table,
                    "tck_mhz": tck_mhz,
                },
            )
            req["serial_port"] = self._validated_serial_port(serial_port)
            if baudrate is not None:
                req["baudrate"] = validate_baudrate(baudrate)
            return

        if backend == "usb_blaster":
            self._reject_fields(
                backend,
                {
                    "tap": tap,
                    "port": port,
                    "host": host,
                    "ir_table": ir_table,
                    "serial_port": serial_port,
                    "baudrate": baudrate,
                    "tck_mhz": tck_mhz,
                },
            )
            if hardware is not None:
                req["hardware"] = hardware
            if quartus_stp is not None:
                # quartus_stp names a host executable that gets spawned
                # (transport -> subprocess). Letting an agent pick an arbitrary
                # path would sidestep the whole capability model, including
                # --read-only. Require the same opt-in as programming; the
                # operator-configured default is still used when omitted.
                if not self.capabilities.allow_program:
                    raise PermissionError(
                        "naming a quartus_stp executable is disabled; restart "
                        "fcapz-mcp with --allow-program to allow it, or omit "
                        "quartus_stp to use the server's configured toolchain"
                    )
                req["quartus_stp"] = quartus_stp
            return

        raise ValueError(f"unknown backend: {backend}")

    def connect(
        self,
        *,
        backend: Backend = "hw_server",
        host: str | None = None,
        port: int | None = None,
        tap: str | None = None,
        chain: int | None = None,
        program: str | None = None,
        single_chain_burst: bool = True,
        hardware: str | None = None,
        quartus_stp: str | None = None,
        ir_table: IrTable | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        tck_mhz: float | None = None,
        takeover: bool = False,
    ) -> JsonDict:
        program_path = self._validated_program_path(program, backend=backend)
        req: JsonDict = {
            "cmd": "connect",
            "backend": backend,
        }
        if takeover:
            if backend != "udp":
                raise ValueError("takeover applies to backend 'udp' only")
            req["takeover"] = True
        if chain is not None:
            req["chain"] = int(chain)
        self._add_connection_fields(
            req,
            backend=backend,
            host=host,
            port=port,
            tap=tap,
            hardware=hardware,
            quartus_stp=quartus_stp,
            ir_table=ir_table,
            serial_port=serial_port,
            baudrate=baudrate,
            tck_mhz=tck_mhz,
        )
        if backend == "hw_server":
            req["single_chain_burst"] = single_chain_burst
        elif single_chain_burst is not True:
            raise ValueError(f"single_chain_burst not supported for backend {backend!r}")
        if program_path is not None:
            req["program"] = str(program_path)
        # Only once the request is known good: a refused reconnect keeps
        # the session it would have replaced.
        self.close()
        return self._rpc_call(
            req, commit=lambda response: self._commit_connected(response, req)
        )

    _LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

    def _validated_host(self, host: str | None) -> str:
        """Confine backend connections to loopback unless told otherwise.

        `host` reaches a network client (hw_server / OpenOCD), so without this
        an agent could point the server at any such daemon on the network.
        """
        if not host:
            return "127.0.0.1"
        host = str(host)
        if host in self._LOOPBACK_HOSTS or host in self.capabilities.allowed_hosts:
            return host
        allowed = ", ".join(sorted(self.capabilities.allowed_hosts))
        raise PermissionError(
            f"host {host!r} is not allowed; this MCP server connects to "
            "loopback only"
            + (f" plus: {allowed}" if allowed else "")
            + " (start it with --allow-host HOST to permit another)"
        )

    def _confined_probe_path(self, probe_file: object) -> tuple[Path, str]:
        """Split `probe_file` into the allowed root and one name inside it.

        Purely lexical -- nothing here touches the filesystem. Resolving the
        path would follow links, and a check made on a followed path is a
        check on whatever that path named at that instant, which is exactly
        what the opener then has to re-establish. :meth:`_open_confined`
        does the lookup itself, refusing to follow rather than trusting.

        `--probe-root` names a directory of probe maps, not a tree: the file
        has to sit directly in it. That is not tidiness. With one component
        the only name an attacker can swap is the file's own, and an open
        that refuses links plus an identity check closes that completely --
        on every platform. Allow a subdirectory and the check has to walk,
        and a walk without directory handles (Windows has none to give) can
        be redirected between two of its own steps, which is precisely the
        hole this replaces.
        """
        root = self.capabilities.probe_root
        if root is None:
            raise PermissionError(
                "probe_file reads a file on the MCP server's filesystem and is "
                "disabled; start fcapz-mcp with --probe-root DIR to allow it, "
                "or pass the probe definitions inline via `probes`"
            )
        # The root is the operator's own command-line argument, not a
        # caller's, so resolving it once is safe and lets an absolute
        # argument be compared against it.
        root_resolved = root.expanduser().resolve()
        path = Path(str(probe_file)).expanduser()
        parent, name = (path.parent, path.name)
        if not name or name in (".", ".."):
            raise ValueError(f"probe_file {path} names no file")
        if path.is_absolute():
            if parent != root_resolved:
                raise PermissionError(
                    f"probe file {path} is not directly inside the allowed "
                    f"root {root_resolved}"
                )
        elif str(parent) not in ("", "."):
            raise PermissionError(
                f"probe file {path} names a subdirectory; --probe-root "
                f"{root_resolved} holds probe files directly"
            )
        return root_resolved, name

    def _inlined_probe_file(self, config: JsonDict) -> JsonDict:
        """Replace `probe_file` with the probe map it names.

        Handing the RPC layer a path meant the file was checked here and
        opened there, a queue hop and a thread handoff later: anyone able to
        write inside --probe-root could swap the file, or an ancestor, in
        between and have different content loaded than was approved. Reading
        it once, here, removes the second open altogether.
        """
        if config.get("probes") is not None:
            raise ValueError("probes and probe_file are mutually exclusive")
        root, name = self._confined_probe_path(config["probe_file"])
        parsed = load_probe_text(
            self._read_confined(root, name), source=root / name
        )

        inlined = {k: v for k, v in config.items() if k != "probe_file"}
        if parsed.layout_id is not None:
            inlined["probe_layout_id"] = parsed.layout_id
        inlined["probes"] = [
            {"name": spec.name, "width": spec.width, "lsb": spec.lsb}
            for spec in parsed.probes
        ]
        # The file's values are defaults the caller may override, which is
        # what RPC did when it loaded the file itself.
        if parsed.sample_width is not None and "sample_width" not in config:
            inlined["sample_width"] = parsed.sample_width
        if parsed.sample_clock_hz is not None and "sample_clock_hz" not in config:
            inlined["sample_clock_hz"] = parsed.sample_clock_hz
        return inlined

    # A probe map is a small text file. The cap is here so a hostile or
    # mistaken --probe-root entry cannot pull an arbitrary amount of the
    # server's memory through a capture config.
    _MAX_PROBE_FILE_BYTES = 1 << 20

    @classmethod
    def _open_confined(cls, root: Path, name: str) -> int:
        """Open ``root/name`` without ever following a link, and prove it.

        Anyone who can write inside `--probe-root` can replace a name with a
        link to somewhere else. Checking the path and then opening it does
        not stop them, and neither does re-checking the same path
        afterwards: the second look follows the same new link and cheerfully
        agrees with the first.
        """
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            # Race-free by construction: the name is resolved relative to a
            # descriptor already held for the root, so nothing about the
            # path can be reinterpreted, and O_NOFOLLOW fails the open
            # outright rather than following a link that appeared.
            root_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                return os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd)
            except OSError as exc:
                raise cls._confinement_error(root / name, exc) from None
            finally:
                os.close(root_fd)

        # No descriptor to open relative to (Windows). With a single
        # component the only thing that can change is the file itself, so
        # the open is verified instead of prevented: a link already in place
        # is refused, and a swap in the gap between the check and the open
        # makes the two identities disagree. A swap after the open cannot
        # reach the descriptor.
        target = root / name
        try:
            before = os.lstat(target)
        except OSError as exc:
            raise cls._confinement_error(target, exc) from None
        if stat.S_ISLNK(before.st_mode) or cls._is_reparse_point(before):
            raise PermissionError(
                f"probe file {target} is a link; links are not followed out "
                "of the probe root"
            )
        try:
            handle = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except OSError as exc:
            raise cls._confinement_error(target, exc) from None
        if (os.fstat(handle).st_dev, os.fstat(handle).st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            os.close(handle)
            raise PermissionError(
                f"probe file {target} changed identity between the check and "
                "the open; refusing to use it"
            )
        return handle

    @staticmethod
    def _is_reparse_point(info: os.stat_result) -> bool:
        """True for a Windows symlink or junction (a POSIX stat has neither)."""
        attributes = getattr(info, "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))

    @staticmethod
    def _confinement_error(target: Path, exc: OSError) -> Exception:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            return PermissionError(
                f"probe file {target} is a link; links are not followed out "
                "of the probe root"
            )
        if exc.errno == errno.ENOENT:
            return FileNotFoundError(f"probe file {target} does not exist")
        if exc.errno in (errno.EISDIR, errno.ENOTDIR, errno.EACCES):
            return ValueError(f"probe file {target} is not a readable file: {exc}")
        return ValueError(f"cannot read probe file {target}: {exc}")

    @classmethod
    def _read_confined(cls, root: Path, name: str) -> str:
        """Read the probe file ``name`` from inside ``root``."""
        target = root / name
        handle = cls._open_confined(root, name)
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"probe file {target} is not a regular file")
            if info.st_nlink > 1:
                # A second name for one inode is a way in that no link check
                # sees: the entry is an ordinary file and its identity
                # matches every time it is looked at, but the bytes belong
                # to a file outside the root. A probe map has one name.
                raise PermissionError(
                    f"probe file {target} has more than one hard link; "
                    "refusing to use it"
                )
            if info.st_size > cls._MAX_PROBE_FILE_BYTES:
                raise ValueError(
                    f"probe file {target} is {info.st_size} bytes; the limit "
                    f"is {cls._MAX_PROBE_FILE_BYTES}"
                )
            stream = open(handle, encoding="utf-8", closefd=True)
        except BaseException:
            os.close(handle)
            raise
        with stream:
            return stream.read(cls._MAX_PROBE_FILE_BYTES + 1)

    def _validated_capture_config(self, config: JsonDict | None) -> JsonDict | None:
        if not config:
            return config
        unknown = sorted(set(config) - self._CAPTURE_CONFIG_KEYS)
        if unknown:
            raise ValueError(f"unsupported capture config field(s): {', '.join(unknown)}")
        if config.get("probe_file") is not None:
            config = self._inlined_probe_file(config)
        return config

    def _validated_program_path(self, program: str | None, *, backend: str) -> Path | None:
        if not program:
            return None
        if not self.capabilities.allow_program:
            raise PermissionError(
                "FPGA programming is disabled; restart with --allow-program to enable it"
            )
        if backend not in ("hw_server", "ftdi"):
            raise ValueError(
                "program= is only supported for backends 'hw_server' and 'ftdi' "
                "in this MCP server"
            )
        path = Path(program).expanduser().resolve()
        if path.suffix.lower() != ".bit":
            raise ValueError(f"program must be a .bit file, got {path}")
        if not path.is_file():
            raise FileNotFoundError(f"program bitfile not found: {path}")
        root = self.capabilities.bitfile_root
        if root is not None:
            root_resolved = root.expanduser().resolve()
            if path != root_resolved and root_resolved not in path.parents:
                raise ValueError(
                    f"program bitfile {path} is outside allowed root {root_resolved}"
                )
        return path

    def close(self) -> JsonDict:
        """Close the whole board session: ELA plus any EIO/AXI/UART controller.

        RPC ``close`` is ``_close_all()`` — it tears down every controller, not
        just the analyzer. So this must run whenever *any* subsystem is open
        (not only when the ELA is), and must clear every wrapper flag
        afterwards; otherwise the session reports subsystems as connected whose
        hardware handle the RPC layer has already released, or silently leaves
        a side-only EIO/AXI/UART session open on the board.
        """
        if self._closed_locally(
            *self._SUBSYSTEM_FLAGS, reset=self._reset_session_state
        ):
            return {"ok": True}
        try:
            return self._rpc_call({"cmd": "close"}, commit=self._commit_closed)
        except FcapzMcpError as exc:
            # RPC close releases every controller even when it reports a
            # failure part way through (each teardown is individually
            # guarded), so the wrapper must not keep advertising stale
            # connections on the error path either.  A close refused before
            # it ran (another command holds the hardware) closed nothing.
            if getattr(exc, "code", None) not in ("busy", "session_recovering"):
                with self._rpc_lock:
                    self._reset_session_state()
            raise

    def _closed_locally(self, *flags: str, reset: Callable[[], None]) -> bool:
        """Settle a close with no RPC when nothing is open — atomically.

        The flags only describe reality while the owner is idle. With a
        command in flight they describe the *pre-command* world — a connect
        that has not committed yet still reads as disconnected — so a close
        must not conclude it has nothing to do; returning False sends it to
        ``_rpc_call``, which arbitrates (busy) instead of silently dropping
        it.

        The decision and ``reset`` run under one hold of the lock. Splitting
        them let a connect commit in between, leaving the board connected and
        the wrapper reporting otherwise — a state no serial ordering of the
        two calls could produce.
        """
        with self._rpc_lock:
            if self._active_rpc_cmd is not None:
                return False
            if any(getattr(self, flag) for flag in flags):
                return False
            reset()
            return True

    _SUBSYSTEM_FLAGS = (
        "connected",
        "eio_connected",
        "axi_connected",
        "uart_connected",
    )

    def drop_last_capture(self) -> JsonDict:
        # Captures may contain large sample payloads. Probe and EIO caches are small
        # enough to retain until overwritten or closed.
        had_capture = self._capture_cache is not None
        self._capture_cache = None
        return {"ok": True, "had_capture": had_capture}

    def get_last_capture(self, max_bytes: int | None = _DEFAULT_FULL_CAPTURE_MAX_BYTES) -> JsonDict:
        cache = self._capture_cache  # one consistent snapshot for this call
        if cache is None:
            return {"available": False}
        if max_bytes is not None and int(max_bytes) < 0:
            raise ValueError("max_bytes must be >= 0 or null")
        size_bytes = cache.size_bytes
        # The caller sets the bound, but only downwards: see
        # _MAX_FULL_CAPTURE_BYTES for why there has to be a ceiling at all.
        asked_for_more = max_bytes is None or int(max_bytes) > _MAX_FULL_CAPTURE_BYTES
        limit = (
            _MAX_FULL_CAPTURE_BYTES
            if max_bytes is None
            else min(int(max_bytes), _MAX_FULL_CAPTURE_BYTES)
        )
        if size_bytes > limit:
            body: JsonDict = {
                "available": True,
                "truncated": True,
                "size_bytes": size_bytes,
                "max_bytes": limit,
                "summary": self._bounded_capture_summary(cache.summary),
                "message": (
                    "cached capture is larger than max_bytes; use "
                    "fcapz_get_last_capture_chunk for bounded retrieval"
                ),
            }
            if asked_for_more:
                # Say plainly that the server, not the caller, set this bound
                # -- an agent that asked for everything and got a marker back
                # should not conclude the capture is unavailable.
                body["ceiling_bytes"] = _MAX_FULL_CAPTURE_BYTES
                body["message"] = (
                    f"cached capture is {size_bytes} bytes, over the server's "
                    f"{_MAX_FULL_CAPTURE_BYTES}-byte ceiling for one tool "
                    "result; read fcapz://last-capture for the whole payload "
                    "or fcapz_get_last_capture_chunk for bounded retrieval"
                )
            return body
        response = dict(cache.payload)
        response.setdefault("available", True)
        response.setdefault("truncated", False)
        response.setdefault("size_bytes", size_bytes)
        return response

    _AXI_MAX_PAGE = 256
    _SAMPLES_MAX_PAGE = 512

    @staticmethod
    def _capture_results(payload: JsonDict) -> list[JsonDict]:
        """Every result block in a capture, in order.

        A plain capture has one; a segmented capture has one per segment.
        Returning only the first would silently hide the rest.
        """
        result = payload.get("result")
        if not isinstance(result, dict):
            return []
        if isinstance(result.get("samples"), list):
            return [result]
        segments = result.get("segments")
        if isinstance(segments, list):
            return [
                seg for seg in segments
                if isinstance(seg, dict) and isinstance(seg.get("samples"), list)
            ]
        return []

    @staticmethod
    def _as_int(value: Any) -> int | None:
        """Sample values are ints, or hex strings when too wide for JSON."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            try:
                return int(value, 16 if value.lower().startswith(("0x", "-0x")) else 10)
            except ValueError:
                return None
        return None

    def capture_samples(
        self,
        *,
        start: int = 0,
        count: int = 128,
        fields: list[str] | None = None,
        radix: SampleRadix = "hex",
        around_trigger: int | None = None,
    ) -> SamplePage:
        """Page the cached capture's samples as whole, self-contained records.

        Unlike the byte-chunked payload, each page is valid JSON on its own
        and carries the context needed to read it (total, trigger_index).
        `around_trigger=N` replaces start/count with the N samples either
        side of the trigger, when the capture's layout locates it.
        """
        if radix not in ("hex", "int"):
            raise ValueError(f"radix must be 'hex' or 'int'; got {radix!r}")
        cache = self._capture_cache  # one consistent snapshot for this call
        if cache is None:
            return self._empty_sample_page(radix, None)
        results = self._capture_results(cache.payload)
        if not results:
            return self._empty_sample_page(
                radix,
                "the cached capture has no JSON sample list; capture with "
                'format="json" to page samples',
            )
        start_i, count_i = int(start), int(count)
        if start_i < 0:
            raise ValueError("start must be >= 0")
        if count_i <= 0:
            raise ValueError("count must be > 0")
        multi = len(results) > 1
        if around_trigger is not None:
            span = int(around_trigger)
            if span < 0:
                raise ValueError("around_trigger must be >= 0")
            # Rejected, not clamped: a clamped window drops samples after the
            # trigger first, and past the page size the trigger itself.
            max_span = (self._SAMPLES_MAX_PAGE - 1) // 2
            if span > max_span:
                raise ValueError(
                    f"around_trigger must be <= {max_span} (a page holds "
                    f"{self._SAMPLES_MAX_PAGE} samples); page with start/count "
                    "for a wider window"
                )
            if start_i != 0:
                raise ValueError("pass either start or around_trigger, not both")
            trigger = None if multi else self._trigger_index(
                results[0], len(results[0]["samples"])
            )
            if trigger is None:
                # Guessing from pretrigger would point at the wrong sample in
                # exactly the captures where it matters (see _trigger_index).
                return self._empty_sample_page(
                    radix,
                    "the trigger sample cannot be located in this capture "
                    "(segmented, or shorter than pretrigger+posttrigger+1); "
                    "page with start/count instead",
                )
            start_i = max(0, trigger - span)
            count_i = trigger + span + 1 - start_i
        count_i = min(count_i, self._SAMPLES_MAX_PAGE)

        probes = self._selected_probes(cache.payload, fields)
        # (segment, entry, run length, start clock); the last two only on a
        # run-length capture, with clocks counted from the segment's start.
        entries: list[tuple[int | None, Any, int | None, int | None]] = []
        for position, result in enumerate(results):
            segment = result.get("segment", position) if multi else None
            runs = self._run_lengths(result)
            clocks = self._start_clocks(runs)
            for i, entry in enumerate(result["samples"]):
                if runs is None or clocks is None:
                    entries.append((segment, entry, None, None))
                else:
                    entries.append((segment, entry, runs[i], clocks[i]))

        page = entries[start_i : start_i + count_i]
        next_start = start_i + len(page)
        rendered = []
        for segment, entry, run, clock in page:
            sample = self._render_sample(entry, probes, radix)
            if run is not None:
                sample["run_length"] = run
                sample["clock"] = clock
            if segment is not None:
                sample["segment"] = segment
            rendered.append(sample)

        first = results[0]
        out: SamplePage = {
            "available": True,
            "total": len(entries),
            "start": start_i,
            "count": len(page),
            "next_start": next_start if next_start < len(entries) else None,
            "radix": radix,
            "sample_width": first.get("sample_width"),
            # Index of the trigger sample, or null when it cannot be trusted.
            # Meaningless once segments are concatenated, so withheld there.
            "trigger_index": (
                None if multi else self._trigger_index(first, len(entries))
            ),
            "samples": rendered,
            "reason": None,
            "segments": len(results) if multi else None,
            "fields": [name for name, _, _ in probes] if probes is not None else None,
            "run_length_capture": self._is_run_length(results),
        }
        return out

    _FIND_MAX_PAGE = 512

    def find_in_capture(
        self,
        *,
        op: FindOp,
        field: str | None = None,
        value: int | str | None = None,
        mask: int | str | None = None,
        bit: int = 0,
        min_length: int = 1,
        start: int = 0,
        count: int = 64,
        radix: SampleRadix = "hex",
    ) -> CaptureMatches:
        """Search the cached capture instead of paging through it.

        Scans one signal (a probe-map field, or the packed sample) segment by
        segment, so nothing is reported across a segment boundary, and pages
        the matches. `position` in each match is the flattened index that
        fcapz_get_capture_samples(start=...) takes, so a hit can be read in
        context with one more call.
        """
        if op not in ("edges", "rising", "falling", "match", "bursts"):
            raise ValueError(
                f"op must be one of edges, rising, falling, match, bursts; got {op!r}"
            )
        if radix not in ("hex", "int"):
            raise ValueError(f"radix must be 'hex' or 'int'; got {radix!r}")
        start_i, count_i = int(start), int(count)
        if start_i < 0:
            raise ValueError("start must be >= 0")
        if count_i <= 0:
            raise ValueError("count must be > 0")
        count_i = min(count_i, self._FIND_MAX_PAGE)
        min_len = int(min_length)
        if min_len < 1:
            raise ValueError("min_length must be >= 1")
        bit_i = int(bit)
        if op in ("rising", "falling"):
            if value is not None or mask is not None:
                raise ValueError(f"op={op!r} takes bit, not value/mask")
        elif bit_i != 0:
            raise ValueError("bit applies to op='rising'/'falling' only")
        if min_len != 1 and op != "bursts":
            raise ValueError("min_length applies to op='bursts' only")
        if op == "match" and value is None:
            raise ValueError("op='match' needs a value")
        value_i = self._bits_arg(value, "value") if value is not None else None
        mask_arg = self._bits_arg(mask, "mask") if mask is not None else None

        cache = self._capture_cache  # one consistent snapshot for this call
        if cache is None:
            return self._empty_matches(op, field, radix, None)
        results = self._capture_results(cache.payload)
        if not results:
            return self._empty_matches(
                op, field, radix,
                "the cached capture has no JSON sample list; capture with "
                'format="json" to search samples',
            )

        lsb, width = self._signal_slice(cache.payload, results[0], field)
        full = (1 << width) - 1 if width else None
        if full is not None:
            # A value with bits the signal does not have can never match; say
            # so rather than report zero hits for what is a wrong argument.
            for name, arg in (("value", value_i), ("mask", mask_arg)):
                if arg is not None and arg & ~full:
                    raise ValueError(
                        f"{name} {_hex_int(arg)} is wider than the "
                        f"{width}-bit signal {field or 'sample'!r}"
                    )
        mask_i = mask_arg if mask_arg is not None else full
        if op in ("rising", "falling") and (
            bit_i < 0 or (width is not None and bit_i >= width)
        ):
            limit = f"0..{width - 1}" if width is not None else ">= 0"
            raise ValueError(f"bit must be in {limit} for this signal, got {bit_i}")

        def masked(v: int) -> int:
            return v if mask_i is None else v & mask_i

        multi = len(results) > 1
        trigger = None if multi else self._trigger_index(
            results[0], len(results[0]["samples"])
        )
        found: list[JsonDict] = []
        base = 0  # flattened position of the segment's first sample
        for seg_pos, result in enumerate(results):
            entries = result["samples"]
            seg = result.get("segment", seg_pos) if multi else None
            runs = self._run_lengths(result)
            clocks = self._start_clocks(runs)
            values = []
            for entry in entries:
                raw = self._as_int(entry.get("value")) if isinstance(entry, dict) else None
                if raw is None:
                    raise ValueError("the cached capture has a non-integer sample value")
                raw >>= lsb
                values.append(raw & full if full is not None else raw)

            def hit(i: int, extra: JsonDict) -> None:
                entry = entries[i]
                rec: JsonDict = {"position": base + i, "index": entry.get("index", i)}
                if seg is not None:
                    rec["segment"] = seg
                if trigger is not None:
                    rec["trigger_offset"] = base + i - trigger
                if clocks is not None:
                    rec["clock"] = clocks[i]
                rec.update(extra)
                found.append(rec)

            if op == "match":
                want = masked(value_i)  # type: ignore[arg-type]
                for i, v in enumerate(values):
                    if masked(v) == want:
                        hit(i, {"value": self._fmt(v, radix)})
            elif op == "edges":
                want_to = None if value_i is None else masked(value_i)
                for i in range(1, len(values)):
                    old, new = masked(values[i - 1]), masked(values[i])
                    if old != new and (want_to is None or new == want_to):
                        hit(i, {"from": self._fmt(old, radix), "to": self._fmt(new, radix)})
            elif op in ("rising", "falling"):
                want_new = 1 if op == "rising" else 0
                for i in range(1, len(values)):
                    old = (values[i - 1] >> bit_i) & 1
                    new = (values[i] >> bit_i) & 1
                    if old != new and new == want_new:
                        hit(i, {})
            else:  # bursts: maximal runs of one (masked) value
                want_run = None if value_i is None else masked(value_i)
                run_start = 0
                for i in range(1, len(values) + 1):
                    if i < len(values) and masked(values[i]) == masked(values[run_start]):
                        continue
                    run_value = masked(values[run_start])
                    # In sample clocks: one per entry, or the entries' runs.
                    length = i - run_start if runs is None else sum(runs[run_start:i])
                    if length >= min_len and (want_run is None or run_value == want_run):
                        hit(run_start, {"length": length, "value": self._fmt(run_value, radix)})
                    run_start = i
            base += len(values)

        page = found[start_i : start_i + count_i]
        next_start = start_i + len(page)
        return {
            "available": True,
            "reason": None,
            "op": op,
            "field": field,
            "radix": radix,
            "total": len(found),
            "first_position": found[0]["position"] if found else None,
            "last_position": found[-1]["position"] if found else None,
            "start": start_i,
            "count": len(page),
            "next_start": next_start if next_start < len(found) else None,
            "trigger_index": trigger,
            "matches": page,
            "run_length_capture": self._is_run_length(results),
        }

    def _signal_slice(
        self, payload: JsonDict, first: JsonDict, field: str | None
    ) -> tuple[int, int | None]:
        """(lsb, width) of the searched signal; width None when unknown."""
        if field is not None:
            selected = self._selected_probes(payload, [field]) or []
            _, lsb, width = selected[0]
            return lsb, width
        width = first.get("sample_width")
        if isinstance(width, int) and not isinstance(width, bool) and width > 0:
            return 0, width
        return 0, None

    @staticmethod
    def _bits_arg(value: int | str, name: str) -> int:
        """A compare value or mask: an int, or a base-prefixed string when wide."""
        if isinstance(value, bool):
            raise ValueError(f"{name} must be an integer, got {value!r}")
        if isinstance(value, str):
            try:
                out = int(value, 0)
            except ValueError as exc:
                raise ValueError(
                    f"{name} must be an integer or a base-prefixed string "
                    f"(e.g. \"0x1f\"), got {value!r}"
                ) from exc
        else:
            out = int(value)
        if out < 0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
        return out

    @staticmethod
    def _empty_matches(
        op: FindOp, field: str | None, radix: SampleRadix, reason: str | None
    ) -> CaptureMatches:
        """No matches to give, in the same shape as a page that has some."""
        return {
            "available": False,
            "reason": reason,
            "op": op,
            "field": field,
            "radix": radix,
            "total": 0,
            "first_position": None,
            "last_position": None,
            "start": 0,
            "count": 0,
            "next_start": None,
            "trigger_index": None,
            "matches": [],
            "run_length_capture": False,
        }

    @staticmethod
    def _empty_sample_page(radix: SampleRadix, reason: str | None) -> SamplePage:
        """A page with nothing in it, in the same shape as a full one."""
        return {
            "available": False,
            "reason": reason,
            "total": 0,
            "start": 0,
            "count": 0,
            "next_start": None,
            "radix": radix,
            "sample_width": None,
            "trigger_index": None,
            "samples": [],
            "segments": None,
            "fields": None,
            "run_length_capture": False,
        }

    @classmethod
    def _run_lengths(cls, result: JsonDict) -> list[int] | None:
        """Sample clocks each entry held, or None when not run-length.

        `run_lengths` parallels `samples` entry for entry; a list that does
        not cannot say which entry held for how long, so it is not used.
        """
        raw = result.get("run_lengths")
        if not isinstance(raw, list) or len(raw) != len(result["samples"]):
            return None
        runs = [cls._as_int(e.get("value")) if isinstance(e, dict) else None for e in raw]
        if any(run is None or run < 1 for run in runs):
            return None
        return runs  # type: ignore[return-value]

    @staticmethod
    def _start_clocks(runs: list[int] | None) -> list[int] | None:
        """Clock, from the first entry, at which each entry starts."""
        if runs is None:
            return None
        out, clock = [], 0
        for run in runs:
            out.append(clock)
            clock += run
        return out

    @classmethod
    def _is_run_length(cls, results: list[JsonDict]) -> bool:
        return any(cls._run_lengths(result) is not None for result in results)

    @staticmethod
    def _trigger_index(result: JsonDict, sample_count: int) -> int | None:
        """Index of the trigger sample, or None when the layout is unknown.

        The trigger sits after the pretrigger samples — but only in a
        full-length capture. The analyzer takes the real length from the
        hardware CAPTURE_LEN register, which can come back short (a truncated
        capture, storage qualification dropping samples), and then the
        pretrigger count no longer locates the trigger. Return None rather
        than a number that points at the wrong sample.
        """
        pre = result.get("pretrigger")
        post = result.get("posttrigger")
        if not isinstance(pre, int) or not isinstance(post, int):
            return None
        if sample_count != pre + post + 1:
            return None
        return pre

    @staticmethod
    def _capture_probe_map(payload: JsonDict) -> list[Any]:
        """The capture's probe map, plain or segmented.

        A segmented capture has no top-level `probes`: RPC attaches one map
        per segment (they all come from the same config). Reading only the
        top level made named fields vanish on exactly the captures that need
        paging most.
        """
        probes = payload.get("probes")
        if isinstance(probes, list) and probes:
            return probes
        for segment in payload.get("segments") or []:
            if isinstance(segment, dict):
                probes = segment.get("probes")
                if isinstance(probes, list) and probes:
                    return probes
        return []

    def _selected_probes(
        self, payload: JsonDict, fields: list[str] | None
    ) -> list[tuple[str, int, int]] | None:
        """Resolve requested field names against the capture's probe map."""
        if fields is not None and not fields:
            # Explicitly empty: the caller wants the packed value, not fields.
            return None
        available = self._capture_probe_map(payload)
        if not available:
            if fields:
                raise ValueError(
                    "this capture carries no probe map, so named fields are "
                    "unavailable; omit `fields` to read raw sample values"
                )
            return None
        specs = {
            str(p["name"]): (int(p["lsb"]), int(p["width"]))
            for p in available
            if isinstance(p, dict) and {"name", "lsb", "width"} <= set(p)
        }
        names = list(fields) if fields else list(specs)
        unknown = [n for n in names if n not in specs]
        if unknown:
            raise ValueError(
                f"unknown field(s): {', '.join(sorted(unknown))}; "
                f"this capture has {', '.join(sorted(specs))}"
            )
        return [(n, specs[n][0], specs[n][1]) for n in names]

    def _render_sample(
        self, entry: Any, probes: list[tuple[str, int, int]] | None, radix: str
    ) -> JsonDict:
        if not isinstance(entry, dict):
            return {"value": entry}
        value = self._as_int(entry.get("value"))
        out: JsonDict = {"index": entry.get("index")}
        if value is None:
            out["value"] = entry.get("value")
            return out
        if probes is None:
            out["value"] = self._fmt(value, radix)
            return out
        for name, lsb, width in probes:
            out[name] = self._fmt((value >> lsb) & ((1 << width) - 1), radix)
        return out

    @staticmethod
    def _fmt(value: int, radix: str) -> Any:
        # Wide values always go out as hex: a JSON number would round.
        if radix == "int" and not _is_wide_int(value):
            return value
        return _hex_int(value)

    def axi_transactions(
        self,
        *,
        start: int = 0,
        count: int = 64,
        only_anomalies: bool = False,
        kind: TransactionKind | None = None,
    ) -> AxiTransactionPage:
        """Page the decoded AXI transactions of the cached capture.

        Returns whole transactions, so every page is valid on its own — unlike
        the byte-chunked raw payload, which has to be concatenated before it
        parses.

        Read `pairing` on every page before trusting an address. AXI4-Lite has
        no transaction IDs, so responses are matched to requests in order;
        that is only right if nothing was already outstanding when the window
        opened, which a finite trace cannot prove. `only_anomalies` keeps the
        transactions the bus got wrong (an error response, a misaligned
        address) -- not the ones clipped by the window's edges, which are
        flagged but legal.
        """
        cache = self._capture_cache  # one consistent snapshot for this call
        if cache is None:
            return self._empty_axi_page(None)
        sections = self._axi_sections(cache.payload)
        if not sections:
            return self._empty_axi_page(
                "the cached capture carries no AXI decode; capture with an "
                "AXI monitor probe map (fcapz_list_cores shows the monitor)"
            )
        if kind not in (None, "read", "write"):
            raise ValueError(f"kind must be 'read' or 'write'; got {kind!r}")
        start_i, count_i = int(start), int(count)
        if start_i < 0:
            raise ValueError("start must be >= 0")
        if count_i <= 0:
            raise ValueError("count must be > 0")
        count_i = min(count_i, self._AXI_MAX_PAGE)

        selected: list[JsonDict] = []
        for segment, section in sections:
            for txn in section.get("transactions") or []:
                if only_anomalies and not FAULT_FLAGS.intersection(
                    txn.get("flags") or ()
                ):
                    continue
                if kind is not None and txn.get("kind") != kind:
                    continue
                if segment is not None:
                    txn = {**txn, "segment": segment}
                selected.append(txn)

        page = selected[start_i : start_i + count_i]
        next_start = start_i + len(page)
        return {
            "available": True,
            "reason": None,
            "total": len(selected),
            "start": start_i,
            "count": len(page),
            "next_start": next_start if next_start < len(selected) else None,
            "filters": {"only_anomalies": only_anomalies, "kind": kind},
            "pairing": self._merged_pairing(sections),
            "sampling": self._merged_sampling(sections),
            "transactions": page,
        }

    @staticmethod
    def _merged_pairing(
        sections: list[tuple[int | None, JsonDict]],
    ) -> dict[str, Any]:
        """The pairing caveat for a page, across every segment it drew from."""
        observed: set[str] = set()
        for _, section in sections:
            pairing = section.get("pairing")
            if isinstance(pairing, dict):
                observed.update(pairing.get("pre_window_traffic_observed") or ())
        return {
            "method": "in-order",
            "assumes": PAIRING_ASSUMPTION,
            "pre_window_traffic_observed": sorted(observed),
            "pre_window_traffic_proven": bool(observed),
        }

    @staticmethod
    def _merged_sampling(
        sections: list[tuple[int | None, JsonDict]],
    ) -> dict[str, Any] | None:
        for _, section in sections:
            sampling = section.get("sampling")
            if isinstance(sampling, dict):
                return dict(sampling)
        return None

    @staticmethod
    def _empty_axi_page(reason: str | None) -> AxiTransactionPage:
        """A page with nothing in it, in the same shape as a full one."""
        return {
            "available": False,
            "reason": reason,
            "total": 0,
            "start": 0,
            "count": 0,
            "next_start": None,
            "filters": None,
            "pairing": None,
            "sampling": None,
            "transactions": [],
        }

    def get_last_capture_chunk(
        self,
        *,
        offset: int = 0,
        max_bytes: int = _DEFAULT_CAPTURE_CHUNK_BYTES,
    ) -> CaptureChunk:
        cache = self._capture_cache  # one consistent snapshot for this call
        if cache is None:
            return {
                "available": False,
                "reason": "no capture is cached",
                "encoding": None,
                "offset": 0,
                "max_bytes": None,
                "size_bytes": 0,
                "chunk": "",
                "next_offset": None,
                # True so a paging loop stops rather than retrying forever.
                "eof": True,
            }
        offset_i = int(offset)
        max_bytes_i = int(max_bytes)
        if offset_i < 0:
            raise ValueError("offset must be >= 0")
        if max_bytes_i <= 0:
            raise ValueError("max_bytes must be > 0")
        payload_bytes = cache.json_bytes
        size_bytes = cache.size_bytes
        start = min(offset_i, size_bytes)
        if start < size_bytes and not self._is_utf8_start_byte(payload_bytes[start]):
            raise ValueError("offset must point to a UTF-8 character boundary")
        end = min(size_bytes, start + max_bytes_i)
        while end > start:
            try:
                chunk = payload_bytes[start:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                end -= 1
        else:
            # No whole character fit in the window. Returning an empty chunk
            # with next_offset == offset would loop a caller forever, so name
            # the real requirement instead (a UTF-8 character is <= 4 bytes).
            raise ValueError(
                f"max_bytes={max_bytes_i} is too small for the character at "
                f"offset {start}; use max_bytes >= 4"
            )
        return {
            "available": True,
            "reason": None,
            "encoding": "json-utf8",
            "offset": start,
            "max_bytes": max_bytes_i,
            "size_bytes": size_bytes,
            "chunk": chunk,
            "next_offset": None if end >= size_bytes else end,
            "eof": end >= size_bytes,
        }

    def probe(self) -> JsonDict:
        return self._rpc_call({"cmd": "probe"}, commit=self._commit_probe)

    @staticmethod
    def _validated_capture_format(fmt: str) -> str:
        if fmt not in ("json", "csv", "vcd"):
            raise ValueError(f"format must be one of json, csv, vcd; got {fmt!r}")
        return fmt

    @staticmethod
    def _validated_wait_timeout(timeout: float) -> float:
        # The RPC layer clamps waits at _MAX_WAIT_SEC and would otherwise raise a
        # generic "did not complete" long before a large caller value elapsed.
        # Reject up front so the failure names the real ceiling.
        seconds = float(timeout)
        # NaN slips past every comparison below and then makes Queue.get()
        # busy-wait forever instead of expiring, so reject it explicitly.
        if not math.isfinite(seconds):
            raise ValueError(f"timeout must be a finite number, got {timeout!r}")
        if seconds < 0:
            raise ValueError(f"timeout must be >= 0, got {seconds:g}")
        if seconds > _MAX_WAIT_SEC:
            raise ValueError(
                f"timeout must be <= {_MAX_WAIT_SEC:g}s (the RPC layer's cap), "
                f"got {seconds:g}"
            )
        return seconds

    @classmethod
    def _prepare_capture(cls, response: JsonDict) -> _CaptureCache:
        """Build the capture snapshot. Expensive, and needs no lock.

        Runs on the owner thread before the hardware lock is taken, so a
        multi-megabyte capture does not serialize with everyone else's status
        polls or delay a concurrent caller's "busy" reply.
        """
        # Make wide sample values survive a JS client's JSON.parse before the
        # payload is serialized or cached (see _encode_wide_ints).
        response, encoded = _encode_wide_ints(response)
        if encoded:
            response["value_encoding"] = "hex"
        json_text = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        json_bytes = json_text.encode("utf-8")
        return _CaptureCache(
            payload=response,
            json_text=json_text,
            json_bytes=json_bytes,
            size_bytes=len(json_bytes),
            summary=cls._capture_summary(response),
        )

    def _commit_capture(self, _response: JsonDict, cache: _CaptureCache) -> JsonDict:
        """Publish a prepared snapshot with one assignment (see _CaptureCache)."""
        self._capture_cache = cache
        return dict(cache.summary)

    def _store_capture(self, response: JsonDict) -> JsonDict:
        """Prepare and publish in one step, for callers outside the owner."""
        return self._commit_capture(response, self._prepare_capture(response))

    def capture(
        self,
        *,
        config: CaptureConfigDict | None = None,
        timeout: float = 10.0,
        fmt: str = "json",
        include_event_summary: bool = False,
        immediate: bool = False,
        segments: bool = False,
    ) -> JsonDict:
        if not self.capabilities.allow_capture:
            raise PermissionError("capture tools are disabled for this MCP server")
        req: JsonDict = {
            "cmd": "capture",
            "timeout": self._validated_wait_timeout(timeout),
            # Harmless when the capture is not an AXI monitor's.
            "decode_axi": True,
            "format": self._validated_capture_format(fmt),
            # MCP names this by intent; RPC still uses its historical field.
            "summarize": bool(include_event_summary),
        }
        if immediate:
            # RPC rewrites the config to an always-true trigger and fires now.
            req["immediate"] = True
        if segments:
            # Without this RPC reads segment 0 only, so a segmented core
            # silently loses every other segment's samples.
            req["segments"] = True
        config = self._validated_capture_config(config)
        if config:
            req = {**config, **req}
        return self._rpc_call(
            req, commit=self._commit_capture, prepare=self._prepare_capture
        )

    def capture_wait(
        self,
        *,
        timeout: float = 10.0,
        fmt: str = "json",
        include_event_summary: bool = False,
        segments: bool = False,
    ) -> JsonDict:
        if not self.capabilities.allow_capture:
            raise PermissionError("capture tools are disabled for this MCP server")
        req: JsonDict = {
            "cmd": "capture_wait",
            "timeout": self._validated_wait_timeout(timeout),
            # Harmless when the capture is not an AXI monitor's.
            "decode_axi": True,
            "format": self._validated_capture_format(fmt),
            "summarize": bool(include_event_summary),
        }
        if segments:
            req["segments"] = True
        try:
            return self._rpc_call(
                req, commit=self._commit_capture, prepare=self._prepare_capture
            )
        except McpWatchdogTimeout:
            # The watchdog abandoned the worker — a real fault, not "still
            # waiting". Let it propagate so the caller stops polling.
            raise
        except CaptureNotReady:
            # The one expected timeout: the trigger has not fired and the core
            # is still armed. The documented poll loop treats this as normal,
            # so report it as data, not an error.
            #
            # Deliberately NOT `except TimeoutError`. A timeout raised by the
            # transport while reading status or sample data means the link may
            # be wedged; calling that "still armed" sends the agent into a
            # poll loop against a session that will never answer.
            return {"ok": True, "triggered": False, "still_armed": True}

    def capture_status(self) -> JsonDict:
        return self._rpc_call({"cmd": "capture_status"})

    def configure(self, config: JsonDict | None = None) -> JsonDict:
        if not self.capabilities.allow_capture:
            raise PermissionError("configure tools are disabled for this MCP server")
        req: JsonDict = {"cmd": "configure"}
        config = self._validated_capture_config(config)
        if config:
            req.update(config)
        return self._rpc_call(req)

    def arm(self) -> JsonDict:
        if not self.capabilities.allow_capture:
            raise PermissionError("arm tools are disabled for this MCP server")
        return self._rpc_call({"cmd": "arm"})

    def disarm(self) -> JsonDict:
        if not self.capabilities.allow_capture:
            raise PermissionError("disarm tools are disabled for this MCP server")
        return self._rpc_call({"cmd": "disarm"})

    def list_cores(self) -> JsonDict:
        return self._rpc_call({"cmd": "list_cores"})

    def _check_serial_side(self, core: str, req: JsonDict) -> None:
        """Refuse a side connect the serial backend cannot serve, before the
        one it would replace is closed.

        A serial bridge owns its port, so the only side core it carries is an
        EIO on the ELA session's own port and chain, in a manager slot or
        behind a register mux, sharing the session's transport.
        """
        if req.get("backend") == "udp":
            if core != "eio":
                raise ValueError(
                    f"core={core!r} drives a JTAG bridge with raw DR scans, which "
                    "the UDP register link does not carry"
                )
            if self._udp_session != (req["host"], req["port"]):
                raise ValueError(
                    "a UDP EIO shares the ELA session's board: connect the ELA "
                    f"with backend='udp', host={req['host']!r} first"
                )
            if req["chain"] != 1:
                raise ValueError(f"the UDP link has one register bus: chain 1, got {req['chain']}")
            return
        if req.get("backend") != "serial":
            return
        if core != "eio":
            raise ValueError(f"core={core!r} is not available on the serial backend")
        session = self._serial_session
        if session is None or session[0] != req["serial_port"]:
            raise ValueError(
                "a serial EIO shares the ELA session's port: connect the ELA "
                f"with backend='serial', serial_port={req['serial_port']!r} first"
            )
        if req["chain"] != session[1]:
            raise ValueError(
                f"a serial EIO must be on the ELA's chain {session[1]}, "
                f"got chain {req['chain']}"
            )

    def _bridge_connect_req(
        self,
        *,
        cmd: str,
        backend: str,
        host: str | None,
        port: int | None,
        tap: str | None,
        chain: int | None,
        hardware: str | None,
        quartus_stp: str | None,
        ir_table: IrTable | None,
        serial_port: str | None,
        baudrate: int | None,
        tck_mhz: float | None,
    ) -> JsonDict:
        if backend == "udp":
            raise ValueError(
                f"{cmd} drives a JTAG bridge with raw DR scans, which the UDP "
                "register link does not carry"
            )
        req: JsonDict = {
            "cmd": cmd,
            "backend": backend,
            "chain": 4 if chain is None else int(chain),
        }
        self._add_connection_fields(
            req,
            backend=backend,
            host=host,
            port=port,
            tap=tap,
            hardware=hardware,
            quartus_stp=quartus_stp,
            ir_table=ir_table,
            serial_port=serial_port,
            baudrate=baudrate,
            tck_mhz=tck_mhz,
        )
        return req

    def eio_connect(
        self,
        *,
        backend: Backend = "hw_server",
        host: str | None = None,
        port: int | None = None,
        tap: str | None = None,
        chain: int | None = None,
        hardware: str | None = None,
        quartus_stp: str | None = None,
        ir_table: IrTable | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        tck_mhz: float | None = None,
        base_addr: int | str | None = None,
    ) -> JsonDict:
        if chain is None:
            chain = (
                self._serial_session[1]
                if backend == "serial" and self._serial_session is not None
                else self._default_eio_chain(backend)
            )
        req: JsonDict = {
            "cmd": "eio_connect",
            "backend": backend,
            "chain": int(chain),
        }
        if base_addr is not None:
            base = self._word_arg(base_addr, "base_addr")
            if base > 0xFFFF:
                raise ValueError(
                    f"base_addr must be a 16-bit register address, got 0x{base:X}"
                )
            req["base_addr"] = base
        self._add_connection_fields(
            req,
            backend=backend,
            host=host,
            port=port,
            tap=tap,
            hardware=hardware,
            quartus_stp=quartus_stp,
            ir_table=ir_table,
            serial_port=serial_port,
            baudrate=baudrate,
            tck_mhz=tck_mhz,
        )
        self._check_serial_side("eio", req)
        if self.eio_connected and not self._eio_addressed:
            self.eio_close()
        return self._rpc_call(req, commit=self._commit_eio_connected)

    def eio_close(self) -> JsonDict:
        def _forget() -> None:
            self.last_eio_read = None

        if self._closed_locally("eio_connected", reset=_forget):
            return {"ok": True}
        return self._rpc_call({"cmd": "eio_close"}, commit=self._commit_eio_closed)

    def eio_read(self) -> JsonDict:
        return self._rpc_call({"cmd": "eio_read"}, commit=self._commit_eio_read)

    def eio_write(self, value: int | str) -> JsonDict:
        if not self.capabilities.allow_eio_write:
            raise PermissionError(
                "EIO writes are disabled; restart with --allow-eio-write to enable them"
            )
        return self._rpc_call({"cmd": "eio_write", "value": self._eio_value(value)})

    @staticmethod
    def _eio_value(value: int | str) -> int | str:
        """Keep an output vector exact on the way down as well as up.

        RPC already parses base-prefixed strings; typing this `int` only meant
        a JS client could not express an output wider than 53 bits at all.
        """
        if isinstance(value, str):
            try:
                int(value, 0)
            except ValueError as exc:
                raise ValueError(
                    f"value must be an integer or a base-prefixed string "
                    f"(e.g. \"0xdeadbeef\"), got {value!r}"
                ) from exc
            return value
        return int(value)

    def axi_connect(
        self,
        *,
        backend: Backend = "hw_server",
        host: str | None = None,
        port: int | None = None,
        tap: str | None = None,
        chain: int | None = None,
        hardware: str | None = None,
        quartus_stp: str | None = None,
        ir_table: IrTable | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        tck_mhz: float | None = None,
    ) -> JsonDict:
        req = self._bridge_connect_req(
            cmd="axi_connect",
            backend=backend,
            host=host,
            port=port,
            tap=tap,
            chain=chain,
            hardware=hardware,
            quartus_stp=quartus_stp,
            ir_table=ir_table,
            serial_port=serial_port,
            baudrate=baudrate,
            tck_mhz=tck_mhz,
        )
        self._check_serial_side("axi", req)
        if self.axi_connected:  # after validation, as in connect()
            self.axi_close()
        return self._rpc_call(req, commit=self._commit_axi_connected)

    def axi_close(self) -> JsonDict:
        if self._closed_locally("axi_connected", reset=lambda: None):
            return {"ok": True}
        return self._rpc_call({"cmd": "axi_close"}, commit=self._commit_axi_closed)

    def axi_read(self, addr: int) -> JsonDict:
        return self._rpc_call({"cmd": "axi_read", "addr": int(addr)})

    def axi_write(self, addr: int, data: int, wstrb: int = 0xF) -> JsonDict:
        if not self.capabilities.allow_axi_write:
            raise PermissionError(
                "AXI writes are disabled; restart with --allow-axi-write to enable them"
            )
        self._check_axi_write_span(int(addr), 1)
        return self._rpc_call(
            {"cmd": "axi_write", "addr": int(addr), "data": int(data), "wstrb": int(wstrb)}
        )

    def axi_write_block(
        self,
        addr: int,
        data: list[int],
        *,
        burst: bool = False,
    ) -> JsonDict:
        if not self.capabilities.allow_axi_write:
            raise PermissionError(
                "AXI writes are disabled; restart with --allow-axi-write to enable them"
            )
        words = [int(word) for word in data]
        if len(words) > _MAX_AXI_WORDS:
            raise ValueError(
                f"data has {len(words)} words; the per-call limit is "
                f"{_MAX_AXI_WORDS} — split the write into smaller blocks"
            )
        self._check_axi_write_span(int(addr), len(words))
        return self._rpc_call(
            {
                "cmd": "axi_write_block",
                "addr": int(addr),
                "data": words,
                "burst": bool(burst),
            }
        )

    def _check_axi_core_write(self, addr: int) -> None:
        if not self.capabilities.allow_axi_write:
            raise PermissionError(
                "AXI writes are disabled; restart with --allow-axi-write to enable them"
            )
        self._check_axi_write_span(addr, 1)

    def _check_axi_write_span(self, addr: int, words: int) -> None:
        """Refuse a write any of whose bytes fall outside the allowed ranges.

        Checked word by word, so two adjacent ranges admit a block that
        straddles them, and the whole call is refused rather than clipped: a
        block half written is worse than one not written at all.
        """
        ranges = self.capabilities.axi_write_ranges
        if not ranges:
            return
        # The bridge's address counter is addr_w bits wide and wraps: a span
        # running past its top would land its last words at address 0.
        if self._axi_addr_w is not None:
            top = (1 << self._axi_addr_w) - 1
            if addr < 0 or addr + 4 * words - 1 > top:
                raise PermissionError(
                    f"AXI write of {words} word(s) at 0x{addr:X} runs past the "
                    f"bridge's {self._axi_addr_w}-bit address space (top 0x{top:X}), "
                    "where it would wrap"
                )
        for word in range(words):
            lo = addr + 4 * word
            hi = lo + 3
            if not any(r_lo <= lo and hi <= r_hi for r_lo, r_hi in ranges):
                raise PermissionError(
                    f"AXI write to 0x{lo:08X}..0x{hi:08X} is outside the "
                    f"allowed range(s) {', '.join(_format_ranges(ranges))}; "
                    "the operator sets them with --axi-write-range"
                )

    def axi_dump(self, addr: int, count: int, *, burst: bool = False) -> JsonDict:
        count_i = int(count)
        if count_i < 0:
            raise ValueError(f"count must be >= 0, got {count_i}")
        if count_i > _MAX_AXI_WORDS:
            raise ValueError(
                f"count is {count_i}; the per-call limit is {_MAX_AXI_WORDS} "
                "words — dump in smaller chunks with successive addresses"
            )
        return self._rpc_call(
            {"cmd": "axi_dump", "addr": int(addr), "count": count_i, "burst": bool(burst)}
        )

    def uart_connect(
        self,
        *,
        backend: Backend = "hw_server",
        host: str | None = None,
        port: int | None = None,
        tap: str | None = None,
        chain: int | None = None,
        hardware: str | None = None,
        quartus_stp: str | None = None,
        ir_table: IrTable | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        tck_mhz: float | None = None,
    ) -> JsonDict:
        req = self._bridge_connect_req(
            cmd="uart_connect",
            backend=backend,
            host=host,
            port=port,
            tap=tap,
            chain=chain,
            hardware=hardware,
            quartus_stp=quartus_stp,
            ir_table=ir_table,
            serial_port=serial_port,
            baudrate=baudrate,
            tck_mhz=tck_mhz,
        )
        self._check_serial_side("uart", req)
        if self.uart_connected:  # after validation, as in connect()
            self.uart_close()
        return self._rpc_call(req, commit=self._commit_uart_connected)

    def uart_close(self) -> JsonDict:
        if self._closed_locally("uart_connected", reset=lambda: None):
            return {"ok": True}
        return self._rpc_call({"cmd": "uart_close"}, commit=self._commit_uart_closed)

    def uart_send(self, data_base64: str | None = None, text: str | None = None) -> JsonDict:
        if not self.capabilities.allow_uart_send:
            raise PermissionError(
                "UART sends are disabled; restart with --allow-uart-send to enable them"
            )
        if data_base64 is not None and text is not None:
            raise ValueError("provide only one of data_base64 or text")
        if data_base64 is None:
            if text is None:
                raise ValueError("provide either data_base64 or text")
            data_base64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        else:
            # RPC decodes with validate=False, which silently DROPS non-alphabet
            # characters and transmits whatever garbage remains. Reject it here
            # instead of mangling the payload onto the wire.
            try:
                base64.b64decode(data_base64, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ValueError(f"data_base64 is not valid base64: {exc}") from exc
        return self._rpc_call({"cmd": "uart_send", "data": data_base64})

    def uart_recv(self, count: int, timeout: float = 1.0) -> JsonDict:
        count_i = int(count)
        if count_i < 0:
            raise ValueError(f"count must be >= 0, got {count_i}")
        return self._rpc_call(
            {
                "cmd": "uart_recv",
                "count": count_i,
                "timeout": self._validated_wait_timeout(timeout),
            }
        )

    def uart_status(self) -> JsonDict:
        return self._rpc_call({"cmd": "uart_status"})

    def _connect_addressed(
        self, core: Core, *, axi_base: int | str, sample_base: int | str | None,
        backend: Backend | None, chain: int | None, program: str | None,
        single_chain_burst: bool, **link: Any,
    ) -> JsonDict:
        if core not in ("ela", "eio"):
            raise ValueError("axi_base applies only to an ELA or EIO")
        if sample_base is not None and core != "ela":
            raise ValueError("sample_base applies only to an AXI ELA")
        if not single_chain_burst:
            raise ValueError("single_chain_burst applies only to a JTAG ELA")
        if program is not None and core != "ela":
            raise ValueError("program= applies to core='ela' only")
        base = RpcServer._axi_core_base(axi_base)  # noqa: SLF001 - shared validation
        sample = (
            None if sample_base is None
            else RpcServer._axi_core_base(sample_base)  # noqa: SLF001
        )
        if sample == base:
            raise ValueError("omit sample_base for a combined AXI ELA aperture")

        req: JsonDict = {"cmd": "connect" if core == "ela" else "eio_connect", "axi_base": base}
        if sample is not None:
            req["sample_base"] = sample
        if chain is not None:
            req["chain"] = int(chain)
        # An EIO with no backend and no locator fields inherits the open
        # bridge's (or board's) target. Anything named must match it.
        if (
            core == "ela" or backend is not None
            or any(v is not None for v in link.values())
        ):
            backend = backend or "hw_server"
            if backend in ("serial", "udp"):
                raise ValueError(f"AXI cores are not available on the {backend} backend")
            req["backend"] = backend
            self._add_connection_fields(req, backend=backend, **link)
            program_path = self._validated_program_path(program, backend=backend)
            if program_path is not None:
                req["program"] = str(program_path)
        if core == "eio":
            return self._rpc_call(req, commit=self._commit_eio_connected)
        self.close()
        return self._rpc_call(req, commit=lambda response: self._commit_connected(response, req))

    def connect_core(
        self,
        core: Core = "ela",
        *,
        backend: Backend | None = None,
        host: str | None = None,
        port: int | None = None,
        tap: str | None = None,
        chain: int | None = None,
        program: str | None = None,
        single_chain_burst: bool = True,
        hardware: str | None = None,
        quartus_stp: str | None = None,
        ir_table: IrTable | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        tck_mhz: float | None = None,
        axi_base: int | str | None = None,
        sample_base: int | str | None = None,
        base_addr: int | str | None = None,
        takeover: bool = False,
    ) -> JsonDict:
        """Open one debug core; the MCP surface has a single connect tool."""
        if takeover and (core != "ela" or axi_base is not None):
            raise ValueError("takeover applies to core='ela' on backend 'udp' only")
        fields: JsonDict = {
            "backend": backend,
            "host": host,
            "port": port,
            "tap": tap,
            "chain": chain,
            "hardware": hardware,
            "quartus_stp": quartus_stp,
            "ir_table": ir_table,
            "serial_port": serial_port,
            "baudrate": baudrate,
            "tck_mhz": tck_mhz,
        }
        if base_addr is not None and core in ("ela", "axi", "uart"):
            raise ValueError("base_addr applies to core='eio' only")
        if axi_base is not None:
            if base_addr is not None:
                raise ValueError(
                    "base_addr applies to a JTAG EIO; axi_base alone locates an AXI one"
                )
            return self._connect_addressed(
                core, axi_base=axi_base, sample_base=sample_base, program=program,
                single_chain_burst=single_chain_burst, **fields,
            )
        if sample_base is not None:
            raise ValueError("sample_base requires an AXI ELA address")
        fields["backend"] = backend or "hw_server"
        if core == "ela":
            return self.connect(
                program=program, single_chain_burst=single_chain_burst,
                takeover=takeover, **fields
            )
        if core not in ("eio", "axi", "uart"):
            raise ValueError(
                f"core must be one of ela, eio, axi, uart; got {core!r}"
            )
        # Silently ignoring these would program nothing, or burst nothing,
        # and report success.
        if program:
            raise ValueError("program= applies to core='ela' only")
        if single_chain_burst is not True:
            raise ValueError("single_chain_burst applies to core='ela' only")
        if not self.connected:
            # RPC refuses every side connect without an ELA session, with a
            # bare "not connected" that an agent which just called connect
            # cannot act on.
            raise NotConnectedError(
                f"core={core!r} rides on the ELA session; call "
                "fcapz_connect(core='ela') first"
            )
        if core == "eio":
            return self.eio_connect(base_addr=base_addr, **fields)
        opener = {
            "axi": self.axi_connect,
            "uart": self.uart_connect,
        }[core]
        return opener(**fields)

    def close_core(self, core: CloseTarget = "all") -> JsonDict:
        if core == "all":
            return self.close()
        if core == "ela":
            raise ValueError(
                "the ELA cannot be closed on its own: RPC close tears down the "
                "whole board session; use core='all'"
            )
        closer = {
            "eio": self.eio_close,
            "axi": self.axi_close,
            "uart": self.uart_close,
        }.get(core)
        if closer is None:
            raise ValueError(
                f"core must be one of all, eio, axi, uart; got {core!r}"
            )
        return closer()

    def axi_read_words(
        self, addr: int | str, count: int = 1, *, burst: bool = False
    ) -> JsonDict:
        """One read tool for a word or a block, always shaped the same."""
        addr_i = self._word_arg(addr, "addr")
        count_i = int(count)
        if count_i < 1:
            raise ValueError(f"count must be >= 1, got {count_i}")
        if count_i == 1 and not burst:
            value = self.axi_read(addr_i).get("value")
            return {"ok": True, "addr": f"0x{addr_i:08X}", "count": 1,
                    "value": value, "words": [value]}
        response = self.axi_dump(addr_i, count_i, burst=burst)
        words = list(response.get("words") or [])
        out: JsonDict = {"ok": True, "addr": f"0x{addr_i:08X}",
                         "count": len(words), "words": words}
        if len(words) == 1:
            out["value"] = words[0]
        return out

    def axi_write_words(
        self,
        addr: int | str,
        data: int | str | list[int | str],
        *,
        wstrb: int = 0xF,
        burst: bool = False,
    ) -> JsonDict:
        """One write tool: a single word (with byte strobes) or a block."""
        addr_i = self._word_arg(addr, "addr")
        if isinstance(data, list):
            if int(wstrb) != 0xF:
                raise ValueError(
                    "wstrb applies to a single-word write only; a block "
                    "writes whole words"
                )
            words = [self._word_arg(word, "data") for word in data]
            if not words:
                raise ValueError("data is an empty list; nothing to write")
            return self.axi_write_block(addr_i, words, burst=burst)
        if burst:
            raise ValueError("burst applies to a block write (data as a list)")
        return self.axi_write(addr_i, self._word_arg(data, "data"), wstrb)

    @staticmethod
    def _word_arg(value: int | str, name: str) -> int:
        """An address or data word, as an int or a base-prefixed string.

        Agents read register maps in hex; making them convert to decimal
        first is where a digit gets lost.
        """
        if isinstance(value, bool):
            raise ValueError(f"{name} must be an integer, got {value!r}")
        if isinstance(value, str):
            try:
                out = int(value, 0)
            except ValueError as exc:
                raise ValueError(
                    f"{name} must be an integer or a base-prefixed string "
                    f"(e.g. \"0x40000000\"), got {value!r}"
                ) from exc
        else:
            out = int(value)
        if not 0 <= out <= 0xFFFFFFFF:
            raise ValueError(f"{name} must fit in 32 bits, got {value!r}")
        return out

    def status(self) -> SessionStatus:
        # Everything is read under one hold of the lock. Commits run under it
        # too, so this cannot straddle one and report a busy slot alongside
        # the connection flags from after that command landed -- a state the
        # session was never actually in.
        with self._rpc_lock:
            active_rpc_cmd = self._active_rpc_cmd
            rpc_busy = active_rpc_cmd is not None
            if self._poisoned:
                session_state = "poisoned"
            elif rpc_busy:
                session_state = "busy"
            else:
                session_state = "ready"
            return self._status_snapshot(session_state, rpc_busy, active_rpc_cmd)

    def _status_snapshot(
        self, session_state: str, rpc_busy: bool, active_rpc_cmd: str | None
    ) -> SessionStatus:
        """Render the status body. Caller holds ``_rpc_lock``."""
        cache = self._capture_cache
        return {
            "mcp_server_version": self._server_version(),
            "rpc_schema_version": self.last_rpc_schema_version,
            "session_state": session_state,
            "rpc_busy": rpc_busy,
            "active_rpc_cmd": active_rpc_cmd,
            "connected": self.connected,
            "eio_connected": self.eio_connected,
            "axi_connected": self.axi_connected,
            "uart_connected": self.uart_connected,
            "capabilities": {
                "allow_capture": self.capabilities.allow_capture,
                "allow_eio_write": self.capabilities.allow_eio_write,
                "allow_axi_write": self.capabilities.allow_axi_write,
                # null when writes, if enabled, may go anywhere on the bus.
                "axi_write_ranges": (
                    _format_ranges(self.capabilities.axi_write_ranges)
                    if self.capabilities.axi_write_ranges
                    else None
                ),
                "allow_uart_send": self.capabilities.allow_uart_send,
                "allow_program": self.capabilities.allow_program,
                "rpc_timeout_sec": self.capabilities.rpc_timeout_sec,
                "rpc_cancel_grace_sec": self.capabilities.rpc_cancel_grace_sec,
                "probe_root": (
                    str(self.capabilities.probe_root)
                    if self.capabilities.probe_root is not None
                    else None
                ),
                "allowed_hosts": list(self.capabilities.allowed_hosts),
                "bitfile_root": (
                    str(self.capabilities.bitfile_root)
                    if self.capabilities.bitfile_root is not None
                    else None
                ),
            },
            "last_probe": dict(self.last_probe) if self.last_probe is not None else None,
            "last_capture_summary": (
                dict(cache.summary) if cache is not None else None
            ),
            "last_capture_size_bytes": (
                cache.size_bytes if cache is not None else None
            ),
            "last_eio_read": (
                dict(self.last_eio_read) if self.last_eio_read is not None else None
            ),
        }

    def last_capture_json_text(self) -> str:
        cache = self._capture_cache
        if cache is None:
            return json.dumps(
                {"available": False},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return cache.json_text

    @staticmethod
    def _is_utf8_start_byte(byte: int) -> bool:
        return byte < 0x80 or 0xC2 <= byte <= 0xF4

    @staticmethod
    def _capture_summary(payload: JsonDict) -> JsonDict:
        # Keep tool results compact while allowing newly added top-level metadata
        # to surface automatically. Update this set when RPC adds bulky payloads.
        bulky_keys = {
            "content",
            "csv",
            "data",
            "raw_dump",
            "result",
            "samples",
            "segments",
            "timestamps",
            "vcd",
            "words",
            "axi",
        }
        summary: JsonDict = {
            key: value for key, value in payload.items() if key not in bulky_keys
        }
        axi = FcapzMcpSession._axi_headline(payload)
        if axi is not None:
            summary["axi"] = axi
        summary.setdefault("ok", True)
        return summary

    @staticmethod
    def _axi_sections(payload: JsonDict) -> list[tuple[int | None, JsonDict]]:
        """Every decoded AXI section in a capture, with its segment index.

        A plain capture carries one at the top level; a segmented capture
        carries one per segment.
        """
        section = payload.get("axi")
        if isinstance(section, dict):
            return [(None, section)]
        out: list[tuple[int | None, JsonDict]] = []
        for index, segment in enumerate(payload.get("segments") or []):
            if isinstance(segment, dict) and isinstance(segment.get("axi"), dict):
                out.append((segment.get("segment", index), segment["axi"]))
        return out

    @staticmethod
    def _axi_headline(payload: JsonDict) -> JsonDict | None:
        """Counts only — the transactions themselves are paged separately."""
        sections = FcapzMcpSession._axi_sections(payload)
        if not sections:
            return None
        totals: JsonDict = {"protocol": sections[0][1].get("protocol")}
        for key in (
            "transaction_count",
            "write_count",
            "read_count",
            "error_count",
            "anomaly_count",
        ):
            totals[key] = sum(int(sec.get(key) or 0) for _, sec in sections)
        latencies = [
            sec.get("max_latency") for _, sec in sections if sec.get("max_latency") is not None
        ]
        totals["max_latency"] = max(latencies) if latencies else None
        totals["flagged_count"] = sum(
            int(sec.get("flagged_count") or 0) for _, sec in sections
        )
        # The counts above are the first thing an agent reads about a
        # capture, so the caveat travels with them rather than waiting for
        # the first page of transactions.
        totals["pairing"] = FcapzMcpSession._merged_pairing(sections)
        totals["sampling"] = FcapzMcpSession._merged_sampling(sections)
        undecodable = [
            sec.get("unavailable_reason")
            for _, sec in sections
            if sec.get("decoded") is False and sec.get("unavailable_reason")
        ]
        if undecodable:
            totals["unavailable_reason"] = undecodable[0]
        totals["hint"] = (
            "decoded AXI transactions are available via fcapz_axi_transactions"
        )
        return totals

    def _bounded_capture_summary(self, summary: JsonDict, max_bytes: int = 8192) -> JsonDict:
        summary = dict(summary)
        payload = json.dumps(summary, separators=(",", ":")).encode("utf-8")
        if len(payload) <= max_bytes:
            return summary
        return {
            "summary_status": {
                "truncated": True,
                "size_bytes": len(payload),
                "max_bytes": max_bytes,
            },
        }

    def shutdown(self) -> None:
        include_trace = os.environ.get("FCAPZ_MCP_DEBUG_SHUTDOWN", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        errors: list[JsonDict] = []
        for name, close in (
            ("close", self.close),
            ("eio_close", self.eio_close),
            ("axi_close", self.axi_close),
            ("uart_close", self.uart_close),
        ):
            try:
                close()
            except Exception as exc:
                error: JsonDict = {
                    "step": name,
                    "type": exc.__class__.__name__,
                    "message": str(exc),
                }
                if include_trace:
                    error["traceback"] = traceback.format_exc()
                errors.append(error)
        if errors:
            print(
                json.dumps(
                    {
                        "event": "shutdown_errors",
                        "errors": errors,
                    },
                    separators=(",", ":"),
                ),
                file=sys.stderr,
            )
        self._stop_owner()

    def _stop_owner(self) -> None:
        """Retire the hardware owner thread after the closes above."""
        with self._rpc_lock:
            owner = self._owner
            self._owner = None
        if owner is None or not owner.is_alive():
            return
        self._command_q.put(None)
        # Bounded: an abandoned command may still hold the transport, and the
        # thread is a daemon, so never block process exit on it.
        owner.join(timeout=self.capabilities.rpc_cancel_grace_sec)


def build_mcp_server(
    session: FcapzMcpSession, *, host: str = "127.0.0.1", port: int = 8000
):
    """Build and return a FastMCP app.

    Kept separate so unit tests can cover :class:`FcapzMcpSession` without the
    optional MCP SDK installed. `host`/`port` only matter for HTTP, but they
    have to be known here: FastMCP derives its DNS-rebinding policy from the
    host at construction (loopback gets a Host-header allowlist; any other
    bind gets none, and relies on the bearer token).
    """

    try:
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError as exc:
        raise RuntimeError(
            "The MCP SDK is required for `fcapz-mcp`. Install with "
            "`pip install fpgacapzero[mcp]` or `pip install mcp`."
        ) from exc

    class _CodedFastMCP(FastMCP):
        """FastMCP whose every tool failure is one machine-readable object.

        Each tool body is already wrapped in :func:`_coded`, but two things
        happen outside it. Argument validation runs *before* the body, so a
        wrong enum or an unknown config field failed as pydantic prose with
        no code and no remedy. And FastMCP prefixes whatever the body raised
        with "Error executing tool <name>: ", so even a coded failure did not
        arrive as parseable JSON. Overriding the one seam above validation
        and below the protocol fixes both, and adds the tool's name to the
        body where it is a field rather than a prefix.

        The handler is bound at construction, so this has to be a subclass;
        rebinding `call_tool` on the instance afterwards would not be seen.
        """

        # Accepted argument names per tool, read once from the published
        # schema. Registration is done before the first call, so this never
        # goes stale.
        _accepted: dict[str, frozenset[str]] = {}

        def _reject_unknown_arguments(
            self, name: str, arguments: dict[str, Any] | None
        ) -> None:
            """Fail a misspelled argument instead of running without it.

            Pydantic ignores unknown keys when validating a tool's argument
            model, so `fcapz_capture(formatt="csv")` used to run a default
            capture and report success. The nested config has
            `extra="forbid"`, but the model FastMCP generates from the
            function signature is not ours to configure, so the check lives
            here.
            """
            known = self._accepted.get(name)
            if known is None:
                tool = self._tool_manager.get_tool(name)
                if tool is None:
                    raise UnknownToolError(f"unknown tool: {name}")
                known = frozenset(tool.parameters.get("properties") or ())
                self._accepted[name] = known
            unknown = sorted(set(arguments or ()) - known)
            if unknown:
                raise ValueError(
                    f"{name} has no argument(s) {', '.join(unknown)}; "
                    f"it accepts: {', '.join(sorted(known)) or '(none)'}"
                )

        async def call_tool(self, name, arguments):  # type: ignore[override]
            try:
                self._reject_unknown_arguments(name, arguments)
                return await super().call_tool(name, arguments)
            except Exception as exc:
                body = _coded_call_failure(name, exc)
                raise ToolError(
                    json.dumps(body, ensure_ascii=False, sort_keys=True)
                ) from exc

    mcp = _CodedFastMCP("fpgacapZero", host=host, port=port)

    def tool(*, requires: bool = True, **annotations: Any):
        """Register a tool, unless its capability is switched off.

        A tool that can only ever answer PermissionError is worse than absent:
        the agent plans around it, spends a call discovering the refusal, and
        pays for its schema in every request's context. Gate registration on
        the capability so the advertised surface is what this server can
        actually do. The session-level checks stay as the real enforcement.
        """

        def decorate(fn: Callable[..., Any]):
            if not requires:
                return fn
            return mcp.tool(annotations=annotations)(_offloaded(_coded(fn)))

        return decorate

    caps = session.capabilities

    # `program=` can reflash the FPGA, but only when the server was started
    # with --allow-program. Annotations are static per registration, and the
    # capability is known here, so advertise the truth for this server rather
    # than a blanket hint either way.
    @tool(
        destructiveHint=session.capabilities.allow_program,
        idempotentHint=False,
        readOnlyHint=False,
    )
    def fcapz_connect(
        core: Core = "ela",
        backend: Backend | None = None,
        host: str | None = None,
        port: int | None = None,
        tap: str | None = None,
        chain: int | None = None,
        program: str | None = None,
        single_chain_burst: bool = True,
        hardware: str | None = None,
        quartus_stp: str | None = None,
        ir_table: IrTable | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        tck_mhz: float | None = None,
        axi_base: int | str | None = None,
        sample_base: int | str | None = None,
        base_addr: int | str | None = None,
        takeover: bool = False,
    ) -> JsonDict:
        """Connect to a debug core: the ELA (default), EIO, AXI or UART bridge.

        Pass axi_base for an AXI-attached ELA or EIO. The address is the
        64 KiB-aligned control aperture base, as an integer or hex string.
        For a separately mapped ELA sample port, pass sample_base as well.
        Omit sample_base for the Arty boards' combined control and DMA window.
        An addressed core can connect first and opens the AXI bridge.
        Omit the backend and link settings on an addressed EIO to reuse the
        open bridge; a backend named there must be the open bridge's.
        In this mode chain selects the bridge and defaults to USER4.
        Capture and EIO writes also require the server's AXI write permission.

        For JTAG attachment, EIO, AXI and UART side sessions need the ELA
        session open. Reconnecting the ELA starts a new board session.
        `chain` is the JTAG USER chain the core sits on:
        omit it for the ELA to probe the default and autodetect; it defaults
        to 3 (0 on usb_blaster, 1 on udp) for "eio" and to 4 for "axi"/"uart".
        `base_addr` (EIO only) is the register offset of an EIO that shares
        another core's chain behind a register mux, an int or a string such
        as "0x8000" (what the ELA wrappers use); pass that core's `chain`
        with it. Omit it for an EIO on its own chain or in a manager slot.

        Backends: "hw_server" (AMD/Xilinx hw_server, the default), "openocd"
        (any OpenOCD-supported adapter), "usb_blaster" (Intel/Altera via
        Quartus), "ftdi" (an FTDI MPSSE adapter such as the PolarFire kits'
        FlashPro5, driven directly with no daemon), "serial" (the
        byte-stream TAP bridge over a serial port, e.g. Efinix Trion) and
        "udp" (the board's register bus over Ethernet). host/port/tap apply
        to hw_server/openocd; host and port (default 64672) also to udp,
        where host is the board's address and, like any non-loopback host,
        must be allowed with --allow-host. A UDP board serves one session:
        another client's makes connect fail with BUSY; `takeover` (ELA,
        udp only) takes it over. On udp the EIO shares the ELA session
        (chain 1, its default), and AXI/UART and `program` are not
        available. For usb_blaster,
        `hardware` selects the Quartus cable and `quartus_stp` names the
        quartus_stp executable — the latter spawns a host process, so it is
        rejected unless fcapz-mcp was started with --allow-program (omit it to
        use the server's configured toolchain). For ftdi, `hardware` names
        the adapter by description or serial, optionally prefixed with
        `usb:` for libusb (omit it only when exactly one recognised
        FlashPro, Digilent or KV260 adapter is attached; any other FTDI
        adapter must be named) and `tck_mhz` sets TCK (default 6). For serial,
        `serial_port` (required) names a port this machine lists, e.g. "COM5"
        or "/dev/ttyACM0", and `baudrate` defaults to 1000000. The ELA
        session holds a serial port exclusively, so on serial an EIO works
        only on the ELA's own port and chain, in a core-manager slot or at a
        `base_addr` (its `chain` defaults to the ELA's), and AXI/UART are not
        available. A field that does not apply to the backend is rejected.
        `ir_table` picks the JTAG IR codes for hw_server/openocd/ftdi; omit it
        to infer them from the tap name (gw* is Gowin, xcku/xcvu/xcau
        UltraScale, else 7-series) or, on ftdi, from the IDCODE. `program` (ELA
        only; hw_server, or ftdi for AMD/Xilinx 7-series) is disabled unless
        started with --allow-program and must be an existing .bit file;
        `single_chain_burst` is ELA only.
        """

        return session.connect_core(
            core,
            backend=backend,
            host=host,
            port=port,
            tap=tap,
            chain=chain,
            program=program,
            single_chain_burst=single_chain_burst,
            hardware=hardware,
            quartus_stp=quartus_stp,
            ir_table=ir_table,
            serial_port=serial_port,
            baudrate=baudrate,
            tck_mhz=tck_mhz,
            axi_base=axi_base,
            sample_base=sample_base,
            base_addr=base_addr,
            takeover=takeover,
        )

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=False)
    def fcapz_close(core: CloseTarget = "all") -> JsonDict:
        """Close a debug-core session.

        "all" (the default) ends the whole board session: the ELA plus any
        open EIO/AXI/UART core. "eio", "axi" or "uart" closes that one core
        and leaves the rest open. The ELA has no close of its own.
        """

        return session.close_core(core)

    @tool(destructiveHint=False, idempotentHint=False, readOnlyHint=True)
    def fcapz_probe() -> JsonDict:
        """Read ELA identity, dimensions, and feature registers."""

        return session.probe()

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_list_cores() -> JsonDict:
        """List debug cores discovered on the connected board.

        Read-only orientation: reports each core's type, JTAG USER `chain`, and
        identity. Covers the connected ELA and the EIO if one is discoverable;
        AXI/UART bridges are not auto-scanned yet, so their `chain` still has
        to be supplied. Requires an active connection.
        """

        return session.list_cores()

    @tool(
        requires=caps.allow_capture,
        destructiveHint=False,
        idempotentHint=False,
        readOnlyHint=False,
    )
    async def fcapz_capture(
        config: CaptureConfigDict | None = None,
        timeout: float = 10.0,
        format: CaptureFormat = "json",
        include_event_summary: bool = False,
        immediate: bool = False,
        segments: bool = False,
    ) -> JsonDict:
        """Configure, arm, and capture samples from the ELA.

        timeout is in seconds and may exceed the server's --rpc-timeout (up to a
        300 s server cap) — the watchdog waits out the capture.
        immediate=true rewrites the trigger to fire now (no waiting), for a
        snapshot of current state. include_event_summary asks the RPC layer to
        add decoded event metadata to the capture result.
        segments=true reads back every segment of a segmented core instead of
        segment 0 alone (fcapz_probe reports num_segments).
        config.rle=true stores each sample once with the clocks it held (needs
        rle_width > 0 in fcapz_probe; not with decimation or stor_qual_mode);
        post_clocks also ends such a capture that many clocks after the
        trigger. stor_qual_mode stores only matching (1) or only non-matching
        (2) samples. trigger_sequence programs a multi-stage trigger on a core
        with trig_stages > 1 (compare modes 0-8: EQ, NEQ, LT, GT, LEQ, GEQ,
        RISING, FALLING, CHANGED; combine 0-3: A, B, A and B, A or B).
        The tool returns summary metadata only; page the samples with
        fcapz_get_capture_samples, or read fcapz://last-capture /
        fcapz_get_last_capture for the payload.
        """

        return await _with_progress(
            mcp.get_context(),
            "capture",
            lambda: session.capture(
                config=config,
                timeout=timeout,
                fmt=format,
                include_event_summary=include_event_summary,
                immediate=immediate,
                segments=segments,
            ),
            timeout,
        )

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=False)
    def fcapz_drop_last_capture() -> JsonDict:
        """Forget the cached full capture payload exposed by fcapz://last-capture."""

        return session.drop_last_capture()

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_get_last_capture(
        max_bytes: int | None = _DEFAULT_FULL_CAPTURE_MAX_BYTES,
    ) -> JsonDict:
        """Return the cached full capture payload for clients without resource support.

        max_bytes defaults to 1 MiB and is capped at 8 MiB: larger captures
        return a compact truncated marker plus summary metadata instead of
        flooding model context and stalling the server. max_bytes=null means
        that 8 MiB ceiling, not "unlimited". For a capture above it, read the
        fcapz://last-capture resource for the whole payload in one go, or
        fcapz_get_last_capture_chunk to page through it.
        """

        return session.get_last_capture(max_bytes=max_bytes)


    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_get_capture_samples(
        start: int = 0,
        count: int = 128,
        fields: list[str] | None = None,
        radix: SampleRadix = "hex",
        around_trigger: int | None = None,
    ) -> SamplePage:
        """Page the cached capture's samples as whole records.

        Prefer this over fcapz_get_last_capture_chunk for inspecting sample
        data: each page is valid JSON on its own and carries `total` and
        `trigger_index` (the index of the trigger sample), so a page can be
        read without reassembling anything. The chunk tool remains for
        exporting a whole payload verbatim, or for csv/vcd captures.

        `fields` selects named signals from the capture's probe map (all of
        them by default when the capture has one); omit the probe map and you
        get the packed `value` instead. `radix` is "hex" (default) or "int" —
        values too wide for an exact JSON number are always hex regardless.
        Page with the returned `next_start` until it is null; `count` is
        capped at 512. `around_trigger=N` (N <= 255) returns the N samples
        either side of the trigger instead of start/count (an empty page with
        a `reason` when the trigger cannot be located). On a run-length
        capture (`run_length_capture`) each record is one stored value that
        held for `run_length` sample clocks from `clock`. To find something
        rather than read everything, use fcapz_find_in_capture. For an AXI monitor
        capture, prefer fcapz_axi_transactions — transactions beat cycles for
        bus debugging.
        """

        return session.capture_samples(
            start=start,
            count=count,
            fields=fields,
            radix=radix,
            around_trigger=around_trigger,
        )

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_find_in_capture(
        op: FindOp,
        field: str | None = None,
        value: int | str | None = None,
        mask: int | str | None = None,
        bit: int = 0,
        min_length: int = 1,
        start: int = 0,
        count: int = 64,
        radix: SampleRadix = "hex",
    ) -> CaptureMatches:
        """Search the cached capture for edges, values or runs of one signal.

        `field` names a probe-map signal (omit it to search the packed
        sample). `op`:
        - "edges": every change; entries carry `from`/`to`. With `value`,
          only changes *to* that value.
        - "rising" / "falling": 0->1 / 1->0 of bit `bit` (default 0).
        - "match": every sample where (signal & mask) == (value & mask);
          entries carry `value`.
        - "bursts": maximal runs of one value, at least `min_length` sample
          clocks long (optionally only runs of `value`); entries carry
          `length` (in clocks) and `value`.
        `mask` (default: the whole signal) applies to edges, match and bursts.
        value/mask accept a hex string for signals wider than 53 bits.

        Every entry has `position` — pass it to fcapz_get_capture_samples
        (start=position) to read the hit in context — plus the sample's own
        `index`, `segment` on a segmented capture, `trigger_offset` when
        the trigger is located, and `clock` on a run-length capture. `total`,
        `first_position` and `last_position` cover every match, so
        "first/last sample where X == v" needs no paging. Page with
        `next_start`; `count` is capped at 512.
        """

        return session.find_in_capture(
            op=op,
            field=field,
            value=value,
            mask=mask,
            bit=bit,
            min_length=min_length,
            start=start,
            count=count,
            radix=radix,
        )

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_axi_transactions(
        start: int = 0,
        count: int = 64,
        only_anomalies: bool = False,
        kind: TransactionKind | None = None,
    ) -> AxiTransactionPage:
        """Read the cached capture as AXI transactions instead of raw samples.

        Reassembles the per-cycle AXI4-Lite bus trace into whole transactions:
        address, data, byte strobes, response, the cycle each beat landed on,
        latency, stall counts, and protocol anomaly `flags`. Available
        whenever the capture used an AXI monitor probe map.

        Prefer this over paging raw samples when debugging bus behaviour: it
        is orders of magnitude smaller and each page is valid JSON on its own.
        `only_anomalies=true` returns just the flagged transactions — start
        there. `kind` filters to "read" or "write". Page with the returned
        `next_start` until it is null; `count` is capped at 256.

        Flags worth knowing: `error_response` (SLVERR/DECERR), `partial_write`
        / `write_strobe_zero` (byte strobes), `data_before_address`,
        `write_missing_data` / `write_missing_address` (a half-formed write —
        the shape a dropped or scrambled command leaves), `unaligned_address`,
        and the benign window-edge cases `request_before_window` /
        `no_response_in_window`, which mean the transaction straddled the
        start or end of the capture rather than that anything went wrong.
        """

        return session.axi_transactions(
            start=start, count=count, only_anomalies=only_anomalies, kind=kind
        )

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_get_last_capture_chunk(
        offset: int = 0,
        max_bytes: int = _DEFAULT_CAPTURE_CHUNK_BYTES,
    ) -> CaptureChunk:
        """Return a bounded JSON text chunk of the cached capture payload.

        Use this for large captures when the client has no MCP resource support.
        The returned next_offset is null when the chunk reaches EOF.
        """

        return session.get_last_capture_chunk(offset=offset, max_bytes=max_bytes)

    @tool(
        requires=caps.allow_capture,
        destructiveHint=False,
        idempotentHint=False,
        readOnlyHint=False,
    )
    def fcapz_configure(config: CaptureConfigDict | None = None) -> JsonDict:
        """Configure the connected ELA without arming it.

        config accepts the same capture fields as fcapz_capture. Use this to
        stage a trigger, then fcapz_arm to arm once and fcapz_capture_wait to
        poll and read the result out (status_only=true to peek) — the manual flow
        that holds one hardware arm across many polls (fcapz_capture instead
        reconfigures and re-arms on every call). fcapz_disarm stops an arm.
        """

        return session.configure(config=config)

    @tool(
        requires=caps.allow_capture,
        destructiveHint=False,
        idempotentHint=False,
        readOnlyHint=False,
    )
    def fcapz_arm() -> JsonDict:
        """Arm the connected ELA using the current hardware configuration.

        Pairs with fcapz_configure; read the result out with fcapz_capture_wait.
        It arms whatever configuration the core holds, so a fcapz_configure
        that was rejected leaves the previous one in force — check that the
        configure succeeded first.
        """

        return session.arm()

    # Registered under --read-only too: its status-only mode is a pure read,
    # and is the only way to watch a core someone else armed. So the hint is
    # read-only exactly when the readout path is switched off.
    @tool(
        destructiveHint=False,
        idempotentHint=False,
        readOnlyHint=not caps.allow_capture,
    )
    async def fcapz_capture_wait(
        timeout: float = 10.0,
        format: CaptureFormat = "json",
        include_event_summary: bool = False,
        segments: bool = False,
        status_only: bool = False,
    ) -> JsonDict:
        """Wait for an armed capture and read it out, or just poll its state.

        Pairs with fcapz_configure + fcapz_arm: arm once, then poll here.
        timeout is in seconds (it may exceed --rpc-timeout, up to a 300 s server
        cap). If the trigger has not fired the tool returns
        {"triggered": false, "still_armed": true} rather than erroring, so it is
        safe to call in a poll loop; the core stays armed. On a hit it returns
        summary metadata only — page the data with fcapz_get_capture_samples.

        status_only=true reads the capture state machine (armed / triggered /
        done) without waiting or transferring samples; the other arguments
        are then ignored. It is the one mode available under --read-only.
        """

        if status_only:
            import anyio.to_thread

            return await anyio.to_thread.run_sync(session.capture_status)
        return await _with_progress(
            mcp.get_context(),
            "capture_wait",
            lambda: session.capture_wait(
                timeout=timeout,
                fmt=format,
                include_event_summary=include_event_summary,
                segments=segments,
            ),
            timeout,
        )

    @tool(
        requires=caps.allow_capture,
        destructiveHint=True,
        idempotentHint=True,
        readOnlyHint=False,
    )
    def fcapz_disarm() -> JsonDict:
        """Soft-reset the ELA capture FSM to idle, discarding any in-flight arm.

        The clean way to stop an armed capture that is still waiting for a
        trigger. Requires capture access (disabled under --read-only).
        """

        return session.disarm()

    @tool(destructiveHint=False, idempotentHint=False, readOnlyHint=True)
    def fcapz_eio_read() -> JsonDict:
        """Read the current EIO input vector.

        `value` is a hex string instead of a number when the vector is wider
        than 53 bits; `value_encoding` says which, and `value_hex` is always
        exact.
        """

        return session.eio_read()

    @tool(
        requires=caps.allow_eio_write,
        destructiveHint=True,
        idempotentHint=False,
        readOnlyHint=False,
    )
    def fcapz_eio_write(value: int | str) -> JsonDict:
        """Write the EIO output vector when write access is enabled.

        Pass a hex string (`"0x1122334455667788"`) for vectors wider than 53
        bits — a JSON number cannot carry them exactly.
        """

        return session.eio_write(value)

    @tool(destructiveHint=False, idempotentHint=False, readOnlyHint=True)
    def fcapz_axi_read(
        addr: int | str, count: int = 1, burst: bool = False
    ) -> JsonDict:
        """Read 32-bit words over the AXI bridge, starting at a byte address.

        addr is a byte address (not a word index), as an integer or a hex
        string such as "0x40000000". count is in 32-bit words (default 1,
        capped at 4096 per call — read larger regions in chunks at successive
        addresses). burst=true uses the bridge's burst read path. The result
        always carries `words` (hex strings); a one-word read adds `value`.
        """

        return session.axi_read_words(addr, count, burst=burst)

    @tool(
        requires=caps.allow_axi_write,
        destructiveHint=True,
        idempotentHint=False,
        readOnlyHint=False,
    )
    def fcapz_axi_write(
        addr: int | str,
        data: int | str | list[int | str],
        wstrb: int = 0xF,
        burst: bool = False,
    ) -> JsonDict:
        """Write 32-bit words over the AXI bridge, starting at a byte address.

        addr is a byte address; data is one word or a list of words (at most
        4096 per call), each an integer or a hex string. For a single word,
        wstrb is the 4-bit byte-lane mask (bit 0 controls addr[7:0]); a list
        writes whole words, sequentially or, with burst=true, through the
        bridge's burst write path.
        """

        return session.axi_write_words(addr, data, wstrb=wstrb, burst=burst)

    @tool(
        requires=caps.allow_uart_send,
        destructiveHint=True,
        idempotentHint=False,
        readOnlyHint=False,
    )
    def fcapz_uart_send(
        data_base64: str | None = None,
        text: str | None = None,
    ) -> JsonDict:
        """Send bytes over eJTAG-UART when UART send access is enabled.

        Pass data_base64 for arbitrary bytes or text for UTF-8 text.
        """

        return session.uart_send(data_base64=data_base64, text=text)

    # Not read-only: receiving consumes bytes from the UART RX FIFO.
    @tool(destructiveHint=False, idempotentHint=False, readOnlyHint=False)
    def fcapz_uart_recv(count: int, timeout: float = 1.0) -> JsonDict:
        """Receive up to count bytes from eJTAG-UART; timeout is in seconds."""

        return session.uart_recv(count, timeout)

    @tool(destructiveHint=False, idempotentHint=False, readOnlyHint=True)
    def fcapz_uart_status() -> JsonDict:
        """Return eJTAG-UART status counters and FIFO state."""

        return session.uart_status()

    @tool(destructiveHint=False, idempotentHint=True, readOnlyHint=True)
    def fcapz_status() -> SessionStatus:
        """Return current MCP server session status."""

        return session.status()

    @mcp.resource("fcapz://status")
    def fcapz_status_resource() -> str:
        """Current MCP server session status."""

        return json.dumps(session.status(), separators=(",", ":"))

    @mcp.resource("fcapz://last-probe")
    def fcapz_last_probe() -> str:
        """Last ELA probe response."""

        payload = session.last_probe if session.last_probe is not None else {"available": False}
        return json.dumps(payload, separators=(",", ":"))

    @mcp.resource("fcapz://last-capture")
    def fcapz_last_capture() -> str:
        """Last capture response."""

        return session.last_capture_json_text()

    @mcp.resource("fcapz://last-eio-read")
    def fcapz_last_eio_read() -> str:
        """Last EIO read response."""

        payload = (
            session.last_eio_read
            if session.last_eio_read is not None
            else {"available": False}
        )
        return json.dumps(payload, separators=(",", ":"))

    return mcp


# Name of the environment variable that may carry the HTTP bearer token. A
# command-line flag would put the secret in every process listing.
_TOKEN_ENV = "FCAPZ_MCP_TOKEN"
_MIN_TOKEN_CHARS = 16


class _BearerAuth:
    """ASGI middleware: every HTTP request must carry the server's token.

    Streamable HTTP uses GET (the event stream), POST and DELETE on one path,
    so this checks every method rather than one route. Lifespan events pass
    through untouched -- the MCP session manager starts there -- and anything
    else (a websocket) is closed: nothing on this server speaks it.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    async def __call__(self, scope: JsonDict, receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        if self._authorized(scope):
            await self.app(scope, receive, send)
            return
        body = json.dumps(
            {"error": "unauthorized", "message": "missing or wrong bearer token"}
        ).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b'Bearer realm="fcapz-mcp"'),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    def _authorized(self, scope: JsonDict) -> bool:
        values = [v for k, v in scope.get("headers") or () if k.lower() == b"authorization"]
        if len(values) != 1:
            # Two Authorization headers is a request trying something.
            return False
        scheme, _, presented = values[0].strip().partition(b" ")
        if scheme.lower() != b"bearer":
            return False
        # Constant time, so the comparison does not leak the token a byte at
        # a time to anyone who can time the 401.
        return hmac.compare_digest(presented.strip(), self._token)


async def _serve_http(
    server: Any,
    *,
    host: str,
    port: int,
    token: str,
    ssl_certfile: Path | None = None,
    ssl_keyfile: Path | None = None,
) -> None:
    """Serve MCP over streamable HTTP until interrupted.

    FastMCP's own HTTP runner has no TLS options and no middleware hook, and
    its built-in auth is OAuth resource-server plumbing that wants an issuer.
    A shared bearer token over TLS is what a bench server needs, so the app
    is wrapped and served here.
    """
    import uvicorn

    app = _BearerAuth(server.streamable_http_app(), token)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        ssl_certfile=str(ssl_certfile) if ssl_certfile else None,
        ssl_keyfile=str(ssl_keyfile) if ssl_keyfile else None,
        log_level="warning",
    )
    scheme = "https" if ssl_certfile else "http"
    shown = f"[{host}]" if ":" in host else host
    print(
        f"fcapz-mcp: serving MCP at {scheme}://{shown}:{port}/mcp",
        file=sys.stderr,
        flush=True,
    )
    await uvicorn.Server(config).serve()


def _http_token(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    if args.http_token_file is not None:
        try:
            token = args.http_token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            parser.error(f"--http-token-file: {exc}")
        source = "--http-token-file"
    else:
        token = os.environ.get(_TOKEN_ENV, "").strip()
        source = _TOKEN_ENV
    if not token:
        parser.error(
            f"--transport http needs a bearer token: set {_TOKEN_ENV} or pass "
            "--http-token-file FILE"
        )
    if len(token) < _MIN_TOKEN_CHARS or any(c.isspace() for c in token):
        parser.error(
            f"the token from {source} must be at least {_MIN_TOKEN_CHARS} "
            "characters with no whitespace (e.g. python -c \"import secrets; "
            "print(secrets.token_urlsafe(32))\")"
        )
    return token


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fcapz-mcp",
        description="Run an MCP server for fpgacapZero lab automation",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help=(
            "Disable capture/configure/arm and write/send tools; "
            "probe/read/status tools remain available"
        ),
    )
    parser.add_argument(
        "--allow-eio-write",
        action="store_true",
        help="Allow fcapz_eio_write to drive fabric outputs",
    )
    parser.add_argument(
        "--allow-axi-write",
        action="store_true",
        help=(
            "Allow fcapz_axi_write to modify AXI memory/registers anywhere on "
            "the bus (use --axi-write-range to confine it)"
        ),
    )
    parser.add_argument(
        "--axi-write-range",
        action="append",
        default=[],
        type=_axi_write_range,
        metavar="LO:HI",
        dest="axi_write_range",
        help=(
            "Allow fcapz_axi_write only inside this inclusive byte-address "
            "range, e.g. 0x40000000:0x4000FFFF. Repeatable; implies "
            "--allow-axi-write"
        ),
    )
    parser.add_argument(
        "--allow-uart-send",
        action="store_true",
        help="Allow fcapz_uart_send to transmit bytes into the target",
    )
    parser.add_argument(
        "--allow-program",
        action="store_true",
        help=(
            "Allow fcapz_connect(program=...) to program a .bit file (any path "
            "unless --bitfile-root is set) and allow a caller-supplied "
            "quartus_stp executable path for the usb_blaster backend"
        ),
    )
    parser.add_argument(
        "--probe-root",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "Allow capture config `probe_file` to read probe maps under this "
            "directory. Without it probe_file is rejected: it would read an "
            "arbitrary file on this machine (pass `probes` inline instead)"
        ),
    )
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="HOST",
        dest="allow_host",
        help=(
            "Permit connecting a backend to this host as well as loopback. "
            "Repeatable; without it only 127.0.0.1/localhost/::1 are allowed"
        ),
    )
    parser.add_argument(
        "--bitfile-root",
        type=Path,
        default=None,
        metavar="DIR",
        help="Only allow programming .bit files under this directory",
    )
    parser.add_argument(
        "--rpc-timeout",
        type=float,
        default=30.0,
        metavar="SEC",
        help=(
            "Watchdog window for one RPC call before attempting backend "
            "cancellation. Wait-bearing commands (capture/capture_wait/"
            "uart_recv) extend it to outlast their own timeout plus this much "
            "readback headroom"
        ),
    )
    parser.add_argument(
        "--rpc-cancel-grace",
        type=float,
        default=_RPC_CANCEL_GRACE_SEC,
        metavar="SEC",
        help="Seconds to wait for an RPC worker to unwind after backend cancellation",
    )
    http = parser.add_argument_group(
        "HTTP transport",
        "Serve MCP over streamable HTTP for a remote bench. Every request must "
        f"carry 'Authorization: Bearer <token>'; the token comes from "
        f"${_TOKEN_ENV} or --http-token-file, never the command line",
    )
    http.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="MCP transport (default: stdio)",
    )
    http.add_argument(
        "--http-host",
        default=None,
        metavar="ADDR",
        help=(
            "Address the HTTP server listens on (default 127.0.0.1). Not to be "
            "confused with --allow-host, which is about backend daemons. A "
            "non-loopback address needs TLS or --http-insecure"
        ),
    )
    http.add_argument(
        "--http-port",
        type=int,
        default=None,
        metavar="PORT",
        help="TCP port for the HTTP server (default 8765)",
    )
    http.add_argument(
        "--http-token-file",
        type=Path,
        default=None,
        metavar="FILE",
        help=f"Read the bearer token from FILE instead of ${_TOKEN_ENV}",
    )
    http.add_argument(
        "--http-tls-cert",
        type=Path,
        default=None,
        metavar="PEM",
        help="Serve HTTPS with this certificate (needs --http-tls-key)",
    )
    http.add_argument(
        "--http-tls-key",
        type=Path,
        default=None,
        metavar="PEM",
        help="Private key for --http-tls-cert",
    )
    http.add_argument(
        "--http-insecure",
        action="store_true",
        help=(
            "Allow plain HTTP on a non-loopback address. The token then "
            "crosses the network in clear text; prefer TLS or an SSH tunnel"
        ),
    )
    return parser


_HTTP_ONLY_FLAGS = (
    ("http_host", "--http-host"),
    ("http_port", "--http-port"),
    ("http_token_file", "--http-token-file"),
    ("http_tls_cert", "--http-tls-cert"),
    ("http_tls_key", "--http-tls-key"),
    ("http_insecure", "--http-insecure"),
)


def _validated_http(parser: argparse.ArgumentParser, args: argparse.Namespace) -> JsonDict:
    """Check the HTTP flags together; returns the _serve_http keywords."""
    if args.transport != "http":
        stray = [flag for dest, flag in _HTTP_ONLY_FLAGS if getattr(args, dest)]
        if stray:
            parser.error(f"{', '.join(stray)} need(s) --transport http")
        return {}
    host = args.http_host or "127.0.0.1"
    port = 8765 if args.http_port is None else args.http_port
    if not 0 < port < 65536:
        parser.error(f"--http-port must be 1..65535, got {port}")
    if (args.http_tls_cert is None) != (args.http_tls_key is None):
        parser.error("--http-tls-cert and --http-tls-key go together")
    for path in (args.http_tls_cert, args.http_tls_key):
        if path is not None and not path.is_file():
            parser.error(f"TLS file not found: {path}")
    loopback = host in FcapzMcpSession._LOOPBACK_HOSTS
    if not loopback and args.http_tls_cert is None and not args.http_insecure:
        parser.error(
            f"--http-host {host} is reachable from the network; serve TLS "
            "(--http-tls-cert/--http-tls-key) or pass --http-insecure"
        )
    return {
        "host": host,
        "port": port,
        "token": _http_token(parser, args),
        "ssl_certfile": args.http_tls_cert,
        "ssl_keyfile": args.http_tls_key,
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.read_only and (
        args.allow_eio_write
        or args.allow_axi_write
        or args.axi_write_range
        or args.allow_uart_send
        or args.allow_program
    ):
        parser.error(
            "--read-only cannot be combined with write/program enable flags"
        )
    if args.bitfile_root is not None and not args.allow_program:
        parser.error("--bitfile-root requires --allow-program")
    # `not > 0` rather than `<= 0`: NaN compares false both ways, and a NaN
    # watchdog disables the watchdog and spins a core doing it.
    if not args.rpc_timeout > 0 or not math.isfinite(args.rpc_timeout):
        parser.error("--rpc-timeout must be a finite number > 0")
    if not args.rpc_cancel_grace > 0 or not math.isfinite(args.rpc_cancel_grace):
        parser.error("--rpc-cancel-grace must be a finite number > 0")
    http = _validated_http(parser, args)
    capabilities = McpCapabilities(
        allow_capture=not args.read_only,
        probe_root=args.probe_root,
        allowed_hosts=tuple(args.allow_host),
        allow_eio_write=bool(args.allow_eio_write),
        # A range is an enable: naming where writes may go and then having
        # them refused everywhere would be a trap, not a safety.
        allow_axi_write=bool(args.allow_axi_write or args.axi_write_range),
        axi_write_ranges=tuple(args.axi_write_range),
        allow_uart_send=bool(args.allow_uart_send),
        allow_program=bool(args.allow_program),
        bitfile_root=args.bitfile_root,
        rpc_timeout_sec=float(args.rpc_timeout),
        rpc_cancel_grace_sec=float(args.rpc_cancel_grace),
    )
    session = FcapzMcpSession(capabilities=capabilities)
    try:
        if http:
            import anyio

            server = build_mcp_server(session, host=http["host"], port=http["port"])
            anyio.run(functools.partial(_serve_http, server, **http))
        else:
            server = build_mcp_server(session)
            run: Callable[..., Any] = server.run
            run(transport="stdio")
    except Exception as exc:
        print(f"fcapz-mcp: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        session.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
