# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side controller for the fcapz_ejtagaxi JTAG-to-AXI4 bridge core.

Uses a 72-bit pipelined streaming DR — each scan shifts in a command and
shifts out the previous result. One AXI transaction per scan.

Bridges that report FEATURES[24] also have a streaming read
(:meth:`EjtagAxiController.stream_read`): after CMD_STREAM_RSTART the DR
turns into a chain of 33-bit slots, ``{data[31:0], valid}`` LSB first, so
one long scan carries thousands of words.  Slot 0 of every stream scan is a
header with ``valid=0`` and ``data`` = words not yet delivered.

DR format (72 bits, LSB first):
  Shift-in:  [31:0]=addr, [63:32]=payload, [67:64]=wstrb, [71:68]=cmd
  Shift-out: [31:0]=rdata, [63:32]=info, [65:64]=resp, [67:66]=rsvd, [71:68]=status
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

import functools
import logging
import threading
import time
import warnings

from .transport import REG_ADDR_SPACE_END, Transport, check_data_window

_log = logging.getLogger(__name__)

# Command codes
CMD_NOP          = 0x0
CMD_WRITE        = 0x1
CMD_READ         = 0x2
CMD_WRITE_INC    = 0x3
CMD_READ_INC     = 0x4
CMD_SET_ADDR     = 0x5
CMD_BURST_SETUP  = 0x6
CMD_BURST_WDATA  = 0x7
CMD_BURST_RDATA  = 0x8
CMD_BURST_RSTART = 0x9
CMD_STREAM_RSTART = 0xA
CMD_CONFIG       = 0xE
CMD_RESET        = 0xF

DR_WIDTH = 72
STREAM_SLOT_W = 33  # streaming-read slot: {data[31:0], valid}, LSB first

_CFG_AXI_STATUS = 0x0030
# CFG_AXI_STATUS bits (bridges with FEATURES[25]).
AXI_ST_WE_BUSY = 0x01      # write engine owns AW/W/B
AXI_ST_WE_DETACHED = 0x02  # ...finishing a write nobody waits for
AXI_ST_AR_HELD = 0x04      # ARVALID held after a timeout or RESET
AXI_ST_R_DRAIN = 0x08      # discarding beats of an abandoned read
AXI_ST_COLLECTING = 0x10   # burst write being collected (not on the bus yet)
AXI_ST_OWED = 0x20         # anything on the bus: write engine, any read, held AR, drain

_BRIDGE_CORE_ID = 0x4A58  # ASCII "JX"
_BRIDGE_ID = _BRIDGE_CORE_ID  # compatibility alias for older tests/imports
_LEGACY_BRIDGE_ID = 0x454A4158  # ASCII "EJAX"
_legacy_bridge_id_warned = False


class AXIError(Exception):
    """Raised when an AXI transaction fails."""


class _StreamLost(RuntimeError):
    """A stream scan did not show what the host expected; restart the stream."""


# Eight 33-bit slots are exactly 33 bytes.
_STREAM_GROUP_BYTES = STREAM_SLOT_W
_STREAM_GROUP_SHIFTS = tuple(range(0, 8 * STREAM_SLOT_W, STREAM_SLOT_W))


def _stream_words(raw: int, nslots: int) -> list[int]:
    """The data of every slot of a stream scan whose valid bit is set.

    The scan is cut into 33-byte groups of eight slots and each group's slots
    are taken by shift and mask on a small int: about twice as fast as
    slicing a bit string, and on a fast cable parsing is most of the host's
    time per scan.  Slot 0, the header, has its valid bit clear.
    """
    ngroups = -(-nslots // 8)
    data = raw.to_bytes(ngroups * _STREAM_GROUP_BYTES, "little")
    from_bytes = int.from_bytes
    words: list[int] = []
    extend = words.extend
    for off in range(0, len(data), _STREAM_GROUP_BYTES):
        group = from_bytes(data[off:off + _STREAM_GROUP_BYTES], "little")
        extend([
            (group >> (s + 1)) & 0xFFFFFFFF
            for s in _STREAM_GROUP_SHIFTS if (group >> s) & 1
        ])
    return words


class _BridgeBusy(AXIError, RuntimeError):
    """The bridge was still busy after a CMD_RESET and its NOP polls."""


def _bridge_command(method):
    """One bridge command, or several that belong together.

    A command cut short (a transport error, Ctrl-C) leaves its response or its
    burst's words in the bridge, and the next command would return them as its
    own.  Every scan therefore marks the bridge unsettled, only a command that
    returns clears the mark, and a command that finds it set recovers the
    bridge first.  Clearing up in an exception handler instead could itself be
    cut short.

    This recovers the bridge, not the transport: one that could not tell where
    an interrupted command's reply ends has dropped its session, and the caller
    reconnects.
    """
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self.transaction_lock():
            if self._unsettled:
                self._recover()
            result = method(self, *args, **kwargs)
            self._unsettled = False
            return result
    return run


class EjtagAxiController:
    """Controller for the fcapz_ejtagaxi JTAG-to-AXI4 bridge."""

    # Set by every scan, cleared by the command that made it: see
    # _bridge_command.
    _unsettled = False

    def transaction_lock(self) -> threading.RLock:
        """Share the physical transport's lock across adapters on this bridge."""
        return self._transport.transaction_lock()

    # Status bit masks
    _PREV_VALID    = 0x1
    _BUSY          = 0x2
    _ERROR         = 0x4
    _FIFO_NOTEMPTY = 0x8

    _MAX_BUSY_RETRIES = 16
    # How long _recover() waits for an AXI access that was cut short; the
    # bridge gives up on its slave long before.
    _RECOVER_S = 1.0

    # Streaming read: slots per DR scan (header included; 16384 slots = 540 kbit,
    # about 18 ms of TCK at 30 MHz, the fastest size on the Arty A7), extra
    # slots on the last scan for words the AXI side has not delivered yet,
    # and how many scans in a row may come back empty before the stream
    # counts as stalled.
    _STREAM_SLOTS = 16384
    _STREAM_SLACK = 64
    _STREAM_MAX_EMPTY = 64

    def __init__(self, transport: Transport, chain: int = 4):
        self._transport = transport
        self._chain = chain
        #: Address width of the bridge, 0 until it has been probed.
        self.addr_w = 0
        self._fifo_depth: int = 0  # populated by connect() from FEATURES
        self._stream: bool = False  # FEATURES[24], populated by connect()
        self._safe_writes: bool = False  # FEATURES[25], populated by connect()

    def _encode(self, cmd: int, addr: int = 0, payload: int = 0,
                wstrb: int = 0x0) -> int:
        """Build a 72-bit shift-in value."""
        return (
            (addr & 0xFFFFFFFF)
            | ((payload & 0xFFFFFFFF) << 32)
            | ((wstrb & 0xF) << 64)
            | ((cmd & 0xF) << 68)
        )

    @staticmethod
    def _decode(bits_out: int) -> tuple[int, int, int, int]:
        """Parse a 72-bit shift-out into (status, resp, rdata, info)."""
        rdata  = bits_out & 0xFFFFFFFF
        info   = (bits_out >> 32) & 0xFFFFFFFF
        resp   = (bits_out >> 64) & 0x3
        status = (bits_out >> 68) & 0xF
        return status, resp, rdata, info

    def _scan(self, cmd: int, addr: int = 0, payload: int = 0,
              wstrb: int = 0x0) -> tuple[int, int, int, int]:
        """Single 72-bit DR scan. Returns (status, resp, rdata, info)."""
        self._unsettled = True
        bits_out = self._transport.raw_dr_scan(
            self._encode(cmd, addr, payload, wstrb),
            DR_WIDTH, chain=self._chain,
        )
        return self._decode(bits_out)

    def _scan_batch(
        self,
        scans: list[tuple[int, int, int, int]],
    ) -> list[tuple[int, int, int, int]]:
        """Run multiple DR scans in one transport batch."""
        if not scans:
            return []
        self._unsettled = True
        raw = self._transport.raw_dr_scan_batch(
            [
                (self._encode(cmd, addr, payload, wstrb), DR_WIDTH)
                for cmd, addr, payload, wstrb in scans
            ],
            chain=self._chain,
        )
        return [self._decode(bits_out) for bits_out in raw]

    def _wait_for_valid_from_batch(
        self,
        initial: list[tuple[int, int, int, int]],
        *,
        wait_cmd: int,
        context: str,
    ) -> tuple[int, int, int, int]:
        """Run *initial* followed by wait scans; return the first valid result."""
        decoded = self._scan_batch(
            initial + [(wait_cmd, 0, 0, 0)] * self._MAX_BUSY_RETRIES
        )
        for status, resp, rdata, info in decoded[1:]:
            self._check_error(status, resp, context)
            if status & self._PREV_VALID:
                return status, resp, rdata, info
            if status == 0:
                continue
            if status & self._FIFO_NOTEMPTY:
                continue
            if not (status & self._BUSY):
                raise AXIError(
                    f"{context}: bridge returned status=0x{status:X} "
                    f"(not valid, not busy, not error)"
                )
        raise AXIError(
            f"{context}: bridge still busy/unresolved after "
            f"{self._MAX_BUSY_RETRIES} polls"
        )

    def _collect_valids_from_batch(
        self,
        initial: list[tuple[int, int, int, int]],
        *,
        wait_cmd: int,
        needed: int,
        context: str,
    ) -> list[tuple[int, int, int, int]]:
        """Collect *needed* valid responses from a single batched transfer."""
        if needed <= 0:
            return []
        decoded = self._scan_batch(
            initial + [(wait_cmd, 0, 0, 0)] * (needed + self._MAX_BUSY_RETRIES)
        )
        out: list[tuple[int, int, int, int]] = []
        for status, resp, rdata, info in decoded[1:]:
            self._check_error(status, resp, context)
            if status & self._PREV_VALID:
                out.append((status, resp, rdata, info))
                if len(out) == needed:
                    return out
                continue
            if status == 0:
                continue
            if status & self._FIFO_NOTEMPTY:
                continue
            if not (status & self._BUSY):
                raise AXIError(
                    f"{context}: stalled after {len(out)}/{needed} "
                    f"responses: status=0x{status:X}"
                )
        raise AXIError(
            f"{context}: still unresolved after {len(out)}/{needed} responses"
        )

    def _check_error(self, status: int, resp: int, context: str) -> None:
        if status & self._ERROR:
            # The bridge's error flag is sticky until CMD_RESET: left set, every
            # later command would fail with this same error.
            try:
                self._prime_cdc()
            except Exception:
                pass  # the error being reported matters more
            raise AXIError(f"{context}: resp={resp}")

    def _wait_valid(self, context: str) -> tuple[int, int, int, int]:
        """Send NOPs until prev_valid=1 or error.

        Hardware traces show that the bridge can occasionally report
        status=0x0 for one or more scans even though recent read responses are
        still flowing through the AXI->respq->TCK path. Treat that state as an
        indeterminate presentation gap and keep polling until either prev_valid
        arrives, an error appears, or the retry budget is exhausted.
        """
        last_status = 0
        for _ in range(self._MAX_BUSY_RETRIES):
            status, resp, rdata, info = self._scan(CMD_NOP)
            last_status = status
            self._check_error(status, resp, context)
            if status & self._PREV_VALID:
                return status, resp, rdata, info
            # status=0x0 has been observed transiently on hardware even when
            # surrounding scans show valid bridge activity. Keep polling.
            if status == 0:
                continue
            if not (status & self._BUSY):
                raise AXIError(
                    f"{context}: bridge returned status=0x{status:X} "
                    f"(not valid, not busy, not error)"
                )
        raise AXIError(f"{context}: bridge still unresolved after "
                       f"{self._MAX_BUSY_RETRIES} polls (last_status=0x{last_status:X})")

    def _wait_fifo_data(self, context: str) -> tuple[int, int, int, int]:
        """Send BURST_RDATA scans until prev_valid=1 (data captured from FIFO)."""
        for _ in range(self._MAX_BUSY_RETRIES):
            status, resp, rdata, info = self._scan(CMD_BURST_RDATA)
            self._check_error(status, resp, context)
            if status & self._PREV_VALID:
                return status, resp, rdata, info
        raise AXIError(f"{context}: read FIFO empty after "
                       f"{self._MAX_BUSY_RETRIES} polls")

    def _prime_cdc(self) -> None:
        """Issue CMD_RESET + drain so the first real command starts from idle.

        Even with the async FIFO RTL in place, hardware has shown that the
        first post-connect command can still behave differently from steady
        state. Priming with RESET forces one known-good round trip through the
        bridge before user traffic begins.
        """
        decoded = self._scan_batch(
            [(CMD_RESET, 0, 0, 0)] + [(CMD_NOP, 0, 0, 0)] * self._MAX_BUSY_RETRIES
        )
        for status, _, _, _ in decoded[1:]:
            if not (status & self._BUSY):
                return
        raise _BridgeBusy(
            "EjtagAxiController._prime_cdc: bridge still busy after "
            f"RESET + {self._MAX_BUSY_RETRIES} NOP polls"
        )

    def _recover(self) -> None:
        """Drop what a command that was cut short left in the bridge.

        As :meth:`close`: a RESET sent while an AXI access is in flight may
        clear the TCK side only, so wait for idle and send it again.
        """
        deadline = time.monotonic() + self._RECOVER_S
        while True:
            try:
                self._prime_cdc()
                break
            except _BridgeBusy:
                if time.monotonic() >= deadline:
                    raise
        self._prime_cdc()
        self._unsettled = False

    @staticmethod
    def _decode_config(
        identity_or_version: int,
        legacy_version: int,
        features: int,
    ) -> dict:
        core_id = identity_or_version & 0xFFFF
        legacy = identity_or_version == _LEGACY_BRIDGE_ID
        if legacy:
            global _legacy_bridge_id_warned
            if not _legacy_bridge_id_warned:
                warnings.warn(
                    "EJTAG-AXI bridge reports legacy BRIDGE_ID 0x454A4158 "
                    "('EJAX'); rebuild the bitstream to expose VERSION[15:0] "
                    "as 0x4A58 ('JX'). Legacy IDs are accepted for now.",
                    RuntimeWarning,
                    stacklevel=3,
                )
                _legacy_bridge_id_warned = True
            version = legacy_version
            return {
                "bridge_id": _BRIDGE_CORE_ID,
                "core_id": _BRIDGE_CORE_ID,
                "legacy_id": True,
                "legacy_raw_id": identity_or_version,
                "version": version,
                "version_major": version >> 16,
                "version_minor": version & 0xFFFF,
                "addr_w": features & 0xFF,
                "data_w": (features >> 8) & 0xFF,
                "fifo_depth": ((features >> 16) & 0xFF) + 1,
            }
        if core_id != _BRIDGE_CORE_ID:
            raise RuntimeError(f"Bad EJTAG-AXI VERSION[15:0]: 0x{core_id:04X}")
        version = identity_or_version
        return {
            "bridge_id": core_id,
            "core_id": core_id,
            "legacy_id": False,
            "legacy_raw_id": None,
            "version": version,
            "version_major": (version >> 24) & 0xFF,
            "version_minor": (version >> 16) & 0xFF,
            "addr_w": features & 0xFF,
            "data_w": (features >> 8) & 0xFF,
            "fifo_depth": ((features >> 16) & 0xFF) + 1,
            "stream": bool((features >> 24) & 1),
            "safe_writes": bool((features >> 25) & 1),
        }

    @property
    def has_stream(self) -> bool:
        """True when the bridge reports the streaming read (FEATURES[24])."""
        return self._stream

    @property
    def has_safe_writes(self) -> bool:
        """True when the bridge reports the bus-safe write model (FEATURES[25]).

        Such a bridge buffers a whole burst before AW, never drops a VALID
        before its READY, always takes the B, refuses illegal bursts with
        SLVERR before touching the bus, and has CFG_AXI_STATUS.
        """
        return self._safe_writes

    def axi_status(self) -> dict:
        """Read CFG_AXI_STATUS: what the bridge still owes the AXI slave.

        After a timeout (SLVERR) the bridge keeps any VALID it raised until the
        slave takes it and drains any read it started; this shows whether that
        is still going on.  Needs FEATURES[25].

        Sends no RESET after a command that failed, as the next bus access
        does: a RESET changes what is shown here.  A CONFIG scan does not
        show the responses still queued.
        """
        if not self._safe_writes:
            raise RuntimeError(
                "axi_status: bridge has no CFG_AXI_STATUS (FEATURES[25]=0)"
            )
        with self.transaction_lock():
            unsettled = self._unsettled
            decoded = self._scan_batch(
                [(CMD_CONFIG, _CFG_AXI_STATUS, 0, 0), (CMD_NOP, 0, 0, 0)]
            )
            self._unsettled = unsettled
        raw = decoded[1][2] & 0x3F
        return {
            "raw": raw,
            "write_busy": bool(raw & AXI_ST_WE_BUSY),
            "write_detached": bool(raw & AXI_ST_WE_DETACHED),
            "ar_held": bool(raw & AXI_ST_AR_HELD),
            "r_drain": bool(raw & AXI_ST_R_DRAIN),
            "collecting": bool(raw & AXI_ST_COLLECTING),
            # Bit 5 is one flop on the AXI side: unlike [0], [2] and [3],
            # which cross the clock domain independently, it cannot show a
            # gap while an obligation passes from one flag to another.  It
            # also covers a read still in flight, so idle means nothing at
            # all is on the bus.
            "idle": not (raw & AXI_ST_OWED),
        }

    @staticmethod
    def _check_4k(name: str, base_addr: int, count: int) -> None:
        """An INCR burst must not cross a 4 KiB boundary (AXI4)."""
        if (base_addr & 0xFFC) + 4 * count > 0x1000:
            raise ValueError(
                f"{name}: {count} words from 0x{base_addr:X} cross a 4 KiB "
                f"boundary (AXI4 forbids it); use {name}_range"
            )

    def connect(self) -> dict:
        """Open transport, select chain, and probe bridge identity.

        Owns the transport lifecycle (matching Analyzer.connect and
        EioController.connect): connect() opens, close() closes.

        4 scans (3 CONFIG + 1 NOP drain) to read identity, then prime the
        bridge with RESET + NOP drain so the first real command starts from a
        fully-idle state.
        """
        unsettled = self._unsettled
        self._transport.select_chain(self._chain)
        old_ready_probe_addr = getattr(self._transport, "ready_probe_addr", None)
        if hasattr(self._transport, "ready_probe_addr"):
            # The generic hw_server ready probe uses the 49-bit ELA/EIO
            # register protocol. EJTAG-AXI uses a 72-bit streaming DR, so
            # readiness must be checked with CMD_CONFIG after connect().
            self._transport.ready_probe_addr = None
        try:
            self._transport.connect()
        finally:
            if hasattr(self._transport, "ready_probe_addr"):
                self._transport.ready_probe_addr = old_ready_probe_addr
        self._transport.select_chain(self._chain)
        deadline = time.monotonic() + float(
            getattr(self._transport, "ready_probe_timeout", 2.0)
        )
        decoded = []
        reread = False
        while True:
            decoded = self._scan_batch(
                [
                    (CMD_CONFIG, 0x0000, 0, 0),
                    (CMD_CONFIG, 0x0004, 0, 0),
                    (CMD_CONFIG, 0x002C, 0, 0),
                    (CMD_NOP, 0, 0, 0),
                ]
            )
            _, _, identity_or_version, _ = decoded[1]
            core_id = identity_or_version & 0xFFFF
            if core_id == _BRIDGE_CORE_ID or identity_or_version == _LEGACY_BRIDGE_ID:
                break
            if not reread:
                # A session that dropped mid-command (a timeout, a cancel)
                # could not send the RESET its close() would have: the
                # bridge may still be in a streaming read, answering with
                # stream slots.  The first CONFIG scan above carries TDI
                # ones, which abort the stream like CMD_RESET, so asking
                # again is enough -- even past the deadline, which the
                # first read can use up waiting behind the dropped
                # session's last scan.  No explicit RESET: if the chain
                # holds another core (an EJTAG-UART answers CMD_RESET by
                # flushing its FIFOs), the probe must stay harmless.
                reread = True
                time.sleep(0.02)
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        _, _, identity_or_version, _ = decoded[1]
        _, _, legacy_version, _ = decoded[2]
        _, _, features, _ = decoded[3]
        # Until the ID says this is a bridge, no command of ours is pending on
        # it, so a failed probe must not make the next one send a RESET.
        self._unsettled = unsettled
        info = self._decode_config(identity_or_version, legacy_version, features)
        # FEATURES[23:16] = (FIFO_DEPTH - 1), AXI4 awlen convention.
        # Add 1 back to recover the true depth (max supported burst beats).
        self._fifo_depth = int(info["fifo_depth"])
        self.addr_w = int(info["addr_w"])
        self._stream = bool(info.get("stream", False))
        self._safe_writes = bool(info.get("safe_writes", False))
        if unsettled:
            self._recover()
        else:
            self._prime_cdc()
        self._unsettled = False
        return info

    def attach(self) -> dict:
        """Like :meth:`connect` but assume the transport is already open.

        Restores JTAG chain 1 (ELA) before returning so a shared
        session can continue using USER1 register access. Also primes the
        bridge before any subsequent command traffic.  Holds the transport's
        transaction lock: switching its chain must not land between another
        controller's register accesses.
        """
        with self._transport.transaction_lock():
            self._transport.select_chain(self._chain)
            try:
                if self._unsettled:
                    self._recover()
                decoded = self._scan_batch(
                    [
                        (CMD_CONFIG, 0x0000, 0, 0),
                        (CMD_CONFIG, 0x0004, 0, 0),
                        (CMD_CONFIG, 0x002C, 0, 0),
                        (CMD_NOP, 0, 0, 0),
                    ]
                )
                _, _, identity_or_version, _ = decoded[1]
                _, _, legacy_version, _ = decoded[2]
                _, _, features, _ = decoded[3]
                self._unsettled = False  # as in connect()
                info = self._decode_config(identity_or_version, legacy_version, features)
                self._fifo_depth = int(info["fifo_depth"])
                self.addr_w = int(info["addr_w"])
                self._stream = bool(info.get("stream", False))
                self._safe_writes = bool(info.get("safe_writes", False))
                self._prime_cdc()
                self._unsettled = False
                return info
            finally:
                self._transport.select_chain(1)

    @_bridge_command
    def axi_write(self, addr: int, data: int, wstrb: int = 0xF) -> int:
        """Single AXI write. 2 scans. Returns resp code."""
        status, resp, _, _ = self._wait_for_valid_from_batch(
            [(CMD_WRITE, addr, data, wstrb)],
            wait_cmd=CMD_NOP,
            context=f"Write to 0x{addr:08X}",
        )
        return resp

    @_bridge_command
    def axi_read(self, addr: int) -> int:
        """Single AXI read. 2 scans. Returns 32-bit data."""
        _, _, rdata, _ = self._wait_for_valid_from_batch(
            [(CMD_READ, addr, 0, 0)],
            wait_cmd=CMD_NOP,
            context=f"Read from 0x{addr:08X}",
        )
        return rdata

    @_bridge_command
    def write_block(self, base_addr: int, data: list[int],
                    wstrb: int = 0xF) -> None:
        """Sequential writes using auto-increment.

        Uses raw_dr_scan_batch to combine SET_ADDR + N×WRITE_INC + NOP
        into a single JTAG sequence for maximum throughput, then drains
        completion responses.  The RTL command FIFO can queue writes faster
        than AXI completes them, so one trailing NOP is not enough to prove
        the whole block committed.
        """
        scans = [(CMD_SET_ADDR, base_addr, 0, 0)]
        for word in data:
            scans.append((CMD_WRITE_INC, 0, word, wstrb))
        self._collect_valids_from_batch(
            scans,
            wait_cmd=CMD_NOP,
            needed=len(data),
            context="Block write",
        )

    @_bridge_command
    def read_block(self, base_addr: int, count: int) -> list[int]:
        """Sequential reads using auto-increment.

        Uses raw_dr_scan_batch to combine SET_ADDR + prime READ_INC +
        (N-1)×READ_INC + NOP drain into a single JTAG sequence, then
        drains until all queued read completions have arrived.
        """
        scans = [
            (CMD_SET_ADDR, base_addr, 0, 0),
            (CMD_READ_INC, 0, 0, 0),
        ]
        for _ in range(count - 1):
            scans.append((CMD_READ_INC, 0, 0, 0))
        results = self._collect_valids_from_batch(
            scans,
            wait_cmd=CMD_NOP,
            needed=count,
            context="Block read",
        )
        return [rdata for _, _, rdata, _ in results]

    @_bridge_command
    def burst_write(self, base_addr: int, data: list[int],
                    wstrb: int = 0xF) -> None:
        """AXI4 burst write. N+2 scans.

        Raises:
            ValueError: If ``len(data)`` is 0, exceeds 256 (AXI4 max burst),
                exceeds the bridge's FIFO_DEPTH reported in FEATURES, or the
                burst crosses a 4 KiB boundary (see :meth:`burst_write_range`).
        """
        n = len(data)
        if n == 0:
            raise ValueError("burst_write: data must not be empty")
        if n > 256:
            raise ValueError(f"burst_write: count {n} exceeds AXI4 max burst (256)")
        if self._fifo_depth and n > self._fifo_depth:
            raise ValueError(
                f"burst_write: count {n} exceeds bridge FIFO_DEPTH "
                f"({self._fifo_depth}); rebuild bitstream with larger FIFO_DEPTH"
            )
        self._check_4k("burst_write", base_addr, n)
        burst_len = n - 1
        config = (burst_len & 0xFF) | (0b010 << 8) | (0b01 << 12)
        scans = [(CMD_BURST_SETUP, base_addr, config, 0)]
        scans.extend((CMD_BURST_WDATA, 0, word, wstrb) for word in data)
        decoded = self._scan_batch(
            scans + [(CMD_NOP, 0, 0, 0)] * (len(data) + self._MAX_BUSY_RETRIES)
        )
        valid_positions: list[int] = []
        for idx, (status, resp, _, _) in enumerate(decoded[1:], start=1):
            self._check_error(status, resp, "Burst write")
            if status & self._PREV_VALID:
                valid_positions.append(idx)
                continue
            if status == 0 or (status & self._FIFO_NOTEMPTY):
                continue
            if valid_positions and not (status & self._BUSY):
                raise AXIError(
                    f"Burst write stalled after {len(valid_positions)}/{len(data)} beats: "
                    f"status=0x{status:X}"
                )
        setup_responded = bool(valid_positions and valid_positions[0] == 1)
        expected = len(data) + (1 if setup_responded else 0)
        if len(valid_positions) < expected:
            raise AXIError(
                f"Burst write still unresolved after "
                f"{len(valid_positions)}/{expected} responses"
            )

    @_bridge_command
    def burst_read(self, base_addr: int, count: int) -> list[int]:
        """AXI4 burst read. N+3 scans.

        The FIFO read has a 1-scan pipeline delay: the first BURST_RDATA
        scan sets last_cmd but doesn't capture FIFO data (because last_cmd
        was still BURST_RSTART at CAPTURE time). The second scan captures
        fifo[0]. So we need a priming scan before the data scans.

        Raises:
            ValueError: If ``count`` is <=0, exceeds 256 (AXI4 max burst),
                exceeds the bridge's FIFO_DEPTH reported in FEATURES, or the
                burst crosses a 4 KiB boundary (see :meth:`burst_read_range`).
                The bridge cannot buffer more beats than its FIFO holds —
                rebuild the bitstream with a larger FIFO_DEPTH parameter
                if longer bursts are required.
        """
        if count <= 0:
            raise ValueError(f"burst_read: count must be > 0, got {count}")
        if count > 256:
            raise ValueError(f"burst_read: count {count} exceeds AXI4 max burst (256)")
        if self._fifo_depth and count > self._fifo_depth:
            raise ValueError(
                f"burst_read: count {count} exceeds bridge FIFO_DEPTH "
                f"({self._fifo_depth}); rebuild bitstream with larger FIFO_DEPTH"
            )
        self._check_4k("burst_read", base_addr, count)
        burst_len = count - 1
        config = (burst_len & 0xFF) | (0b010 << 8) | (0b01 << 12)
        scans = [
            (CMD_BURST_SETUP, base_addr, config, 0),
            (CMD_BURST_RSTART, 0, 0, 0),
        ]
        scans.extend((CMD_BURST_RDATA, 0, 0, 0) for _ in range(count + 2 + self._MAX_BUSY_RETRIES))
        decoded = self._scan_batch(scans)
        out: list[int] = []
        # The burst's response (its first non-OKAY RRESP, if any) comes on
        # the scan after RSTART when the burst finished by then; otherwise
        # the words come first and the response after the last one.  Wait
        # for it, so an error raises here and not on the next command.
        resp_seen = False
        for idx, (status, resp, rdata, _) in enumerate(decoded[1:], start=1):
            self._check_error(status, resp, "Burst read")
            if status & self._PREV_VALID:
                if idx <= 2:
                    resp_seen = resp_seen or idx == 2
                    continue
                if len(out) == count:
                    return out  # the late response, already checked
                out.append(rdata)
                if len(out) == count and resp_seen:
                    return out
                continue
            if len(out) == count or status == 0 or (status & self._FIFO_NOTEMPTY):
                continue
            if out and not (status & self._BUSY):
                raise AXIError(
                    f"Burst read stalled after {len(out)}/{count} beats: "
                    f"status=0x{status:X}"
                )
        if len(out) == count:
            self._wait_valid("Burst read response")
            return out
        raise AXIError(
            f"Burst read still unresolved after {len(out)}/{count} beats"
        )

    def _burst_chunks(self, base_addr: int, count: int) -> list[tuple[int, int, int]]:
        """``(offset, addr, n)`` pieces of a *count*-word transfer from
        *base_addr*: each at most 256 beats (AXI4) and ``FIFO_DEPTH``, and
        none crossing a 4 KiB boundary (AXI4 forbids it for INCR bursts).
        *base_addr* must be word-aligned and the range must end within the
        32-bit address space."""
        if base_addr % 4:
            raise ValueError(f"burst range: base_addr 0x{base_addr:X} is not word-aligned")
        if base_addr < 0 or base_addr + 4 * count > 1 << 32:
            raise ValueError(
                f"burst range: {count} words from 0x{base_addr:X} "
                "run past the 32-bit address space"
            )
        limit = min(256, self._fifo_depth or 256)
        chunks: list[tuple[int, int, int]] = []
        done = 0
        while done < count:
            addr = base_addr + 4 * done
            to_boundary = (0x1000 - (addr & 0xFFF)) // 4 or 1
            n = min(limit, count - done, to_boundary)
            chunks.append((done, addr, n))
            done += n
        return chunks

    def burst_read_range(self, base_addr: int, count: int) -> list[int]:
        """Read *count* consecutive words with as many :meth:`burst_read`
        calls as it takes: bursts of at most 256 beats and ``FIFO_DEPTH``,
        none crossing a 4 KiB boundary.  *base_addr* must be word-aligned
        and the range must not wrap past 0xFFFFFFFF."""
        if count <= 0:
            raise ValueError(f"burst_read_range: count must be > 0, got {count}")
        out: list[int] = []
        for _, addr, n in self._burst_chunks(base_addr, count):
            out.extend(self.burst_read(addr, n))
        return out

    def burst_write_range(self, base_addr: int, data: list[int],
                          wstrb: int = 0xF) -> None:
        """Write *data* to consecutive words with as many
        :meth:`burst_write` calls as it takes (split as
        :meth:`burst_read_range`)."""
        if not data:
            raise ValueError("burst_write_range: data must not be empty")
        for offset, addr, n in self._burst_chunks(base_addr, len(data)):
            self.burst_write(addr, data[offset:offset + n], wstrb=wstrb)

    @_bridge_command
    def stream_read(self, base_addr: int, count: int, *,
                    slots_per_scan: int | None = None,
                    retries: int = 2) -> list[int]:
        """Read *count* consecutive words from *base_addr* with the streaming read.

        CMD_RESET (the burst FIFO must start empty), CMD_STREAM_RSTART, then
        long DR scans of 33-bit slots until every word is in; the AXI side
        keeps the burst FIFO filled with bursts that never cross 4 KiB.  Each
        scan's header must equal the words still owed, so a lost or repeated
        word cannot go unnoticed: on a mismatch, a stall or a transport error
        the stream is aborted (any TDI 1 in stream mode is a CMD_RESET) and
        the whole range is read again, up to *retries* times.  The whole
        range, because the AXI response of a stream (first non-OKAY resp) is
        only reported once the stream completes: an aborted stream's words
        were never checked.  Words are returned only after that response
        reads OKAY.  A slot cut short by the end of a scan is re-sent by the
        bridge.  Before an error is raised the stream is aborted, so the
        bridge is back in normal mode for the next command.

        Raises:
            ValueError: unaligned address, ``count <= 0`` or a range past the
                32-bit address space.
            RuntimeError: the bridge has no streaming read (FEATURES[24]=0).
            AXIError: an AXI read in the range returned a non-OKAY response,
                or the stream failed more than *retries* times.
        """
        if count <= 0:
            raise ValueError(f"stream_read: count must be > 0, got {count}")
        if base_addr & 3:
            raise ValueError(f"stream_read: address 0x{base_addr:X} is not word aligned")
        if base_addr + 4 * count > 1 << 32:
            raise ValueError("stream_read: range runs past the 32-bit address space")
        if not self._stream:
            raise RuntimeError(
                "stream_read: bridge has no streaming read (FEATURES[24]=0); "
                "rebuild the bitstream with STREAM_EN=1"
            )
        slots = slots_per_scan or self._STREAM_SLOTS
        if slots < 2:
            raise ValueError("stream_read: slots_per_scan must be >= 2")
        failures = 0
        # The stream's state lives in the bridge across many jtag sequences,
        # and any other client's scan of this chain with a TDI 1 in it aborts
        # it (on the bench: hw_server / debugger polls every few tens of ms).
        # Transports that can lock the chain hold the lock for each attempt,
        # including the abort after the last one.
        lock = getattr(self._transport, "jtag_lock", None)
        unlock = getattr(self._transport, "jtag_unlock", None)
        while True:
            words = None
            try:
                # Inside: an interrupt can come once the lock is granted.
                if lock is not None:
                    lock()
                try:
                    words = self._stream_run(base_addr, count, slots)
                except AXIError:
                    # The range's own response: the stream has already ended.
                    raise
                except BaseException as exc:  # _StreamLost, transport I/O
                    # Abort while the lock is still held: if the next lock()
                    # or anything else fails, the bridge must not be left in
                    # stream mode, where the next SET_ADDR would be an abort.
                    self._abort_stream()
                    if not isinstance(exc, Exception):
                        raise
                    failures += 1
                    if failures > retries:
                        raise AXIError(
                            f"Stream read 0x{base_addr:08X}: {failures} "
                            f"attempt(s) failed, last: {exc}"
                        ) from exc
            except BaseException:
                if unlock is not None:
                    try:
                        unlock()
                    except Exception as exc:  # noqa: BLE001 - the first error is raised
                        # The session is gone, and its lock with it.
                        _log.debug("JTAG lock not released: %s", exc)
                raise
            if unlock is not None:
                unlock()
            if words is not None:
                return words

    def _abort_stream(self) -> None:
        """Best effort: take the bridge out of stream mode (RESET's scan
        carries TDI ones), so a later SET_ADDR is not read as an abort."""
        try:
            self._prime_cdc()
        except Exception:  # noqa: BLE001 - the original error is what matters
            pass

    def _stream_run(self, addr: int, count: int, slots: int) -> list[int]:
        """One stream of *count* words from *addr*.

        A scan's words are only kept once the next scan's header confirms
        how many the bridge delivered; the stream ends with a header-only
        scan that must read 0, which is also what takes the bridge out of
        stream mode.  The words are returned only after the range's AXI
        response has been read and is OKAY.
        """
        context = f"Stream read 0x{addr:08X}"
        # RESET also aborts a stream left running: its scan carries TDI ones.
        self._prime_cdc()
        self._scan(CMD_STREAM_RSTART, addr, count)
        out: list[int] = []
        left = count          # words the bridge still owes, once confirmed
        pending: list[int] = []
        empty = 0
        while True:
            owed = left - len(pending)
            nslots = 1 if owed == 0 else min(slots, owed + 1 + self._STREAM_SLACK)
            nbits = nslots * STREAM_SLOT_W
            raw = self._transport.raw_dr_capture(nbits, chain=self._chain)
            # Slot k is bit 33k (valid) and bits 33k+1 .. 33k+32 (data).
            header = (raw >> 1) & 0xFFFFFFFF
            if raw & 1 or header != owed:
                raise _StreamLost(
                    f"{context}: header valid={raw & 1} left={header}, "
                    f"expected {owed} (word {count - owed} of {count})"
                )
            out.extend(pending)
            left = owed
            if left == 0:
                break
            pending = _stream_words(raw, nslots)
            if len(pending) > left:
                raise _StreamLost(
                    f"{context}: {len(pending)} words in a scan, {left} owed"
                )
            if pending:
                empty = 0
            else:
                empty += 1
                if empty > self._STREAM_MAX_EMPTY:
                    raise _StreamLost(
                        f"{context}: no data for {empty} scans "
                        f"(word {count - left} of {count})"
                    )
        # Stream mode ended at that header-only scan's UPDATE; the range's
        # response (first non-OKAY resp) follows on a normal NOP, and
        # _wait_valid raises AXIError on an error response.
        self._wait_valid(context)
        return out

    def close(self) -> None:
        """Wait for idle, send CMD_RESET to bridge, then close transport.

        If the bridge is busy (AXI transaction in flight), RESET only
        clears tck-side state but does not propagate to the AXI domain.
        We poll until busy clears, then re-issue RESET so it reaches
        the AXI FSM and clears fifo_wptr / resp state.
        """
        try:
            # First attempt — may not propagate if bridge is busy
            self._scan(CMD_RESET)
            # Poll until not busy (in-flight AXI op completes)
            for _ in range(self._MAX_BUSY_RETRIES):
                status, _, _, _ = self._scan(CMD_NOP)
                if not (status & self._BUSY):
                    break
            # Re-issue RESET now that we're idle — this one propagates
            self._scan(CMD_RESET)
            self._unsettled = False
        except Exception as exc:
            warnings.warn(
                f"EjtagAxiController.close(): reset failed ({exc}); "
                "transport may be in an unknown state",
                RuntimeWarning,
                stacklevel=2,
            )
        self._transport.close()


class AxiAnalyzerTransport(Transport):
    """`Transport` for an ELA attached as an AXI4-Lite slave.

    Presents the `read_reg`/`write_reg`/`read_block` register interface an
    unmodified :class:`~fcapz.analyzer.Analyzer` expects, mapping each access
    onto an AXI transaction through an :class:`EjtagAxiController` at the ELA
    slave's AXI *base* address. The ELA register map is byte-address 1:1 with
    the AXI slave, so reading core offset ``addr`` is an AXI read at
    ``base + addr`` (see docs/specs/axi_slave_attach.md, "Python
    access"). Same register map, different path underneath.

    ``base`` must be word aligned, and both 64 KiB apertures must lie within
    32 bits and, once the bridge has been probed, within its address width.

    Scope: control plane + sample readback. :meth:`read_block` reads consecutive
    32-bit words (byte stride 4, matching the JTAG data-window semantics) over
    the AXI-Full read aperture with AXI4 read bursts (``burst_read``, split
    at the 4 KB boundary and the bridge FIFO / 256-beat limits). A read longer
    than one burst uses :meth:`EjtagAxiController.stream_read` instead when the
    bridge has the streaming read (FEATURES[24], ``STREAM_EN=1``). Without a
    burst engine it falls back to one AXI read per word.

    For a split-port ELA, set ``sample_base`` to the 64 KiB-aligned start of
    the sample aperture. Register operations use ``base`` and single-beat
    accesses. Capture readback uses the same window offsets at ``sample_base``.

    Lifecycle mirrors :class:`~fcapz.analyzer.Analyzer`/:class:`EioController`:
    ``connect`` opens, ``close`` closes. Pass ``owns_controller=False`` to share
    an already-open bridge session (JTAG→AXI transport shared with, e.g., an
    ELA-over-JTAG controller); then :meth:`connect` primes via
    :meth:`EjtagAxiController.attach` and :meth:`close` leaves the shared
    transport open.
    """

    #: An AXI slave holds one core; the AXI address, not a manager, selects it.
    standalone_core = True

    def __init__(
        self,
        axi: EjtagAxiController,
        base: int = 0,
        *,
        owns_controller: bool = True,
        sample_base: int | None = None,
        write_guard: Callable[[int], None] | None = None,
    ) -> None:
        top = (1 << 32) - REG_ADDR_SPACE_END  # the bridge sends 32 address bits
        if not 0 <= base <= top or base % 4:
            raise ValueError(
                f"base must be >= 0, word aligned and at most {top:#x}, got {base:#x}"
            )
        self.axi = axi
        self.base = int(base)
        if sample_base is not None and (
            not 0 <= sample_base <= top or sample_base % REG_ADDR_SPACE_END
        ):
            raise ValueError(
                f"sample_base must be a nonnegative 64 KiB-aligned address up to {top:#x}"
            )
        self.sample_base = int(sample_base) if sample_base is not None else None
        self._owns_controller = bool(owns_controller)
        self._write_guard = write_guard

    def connect(self) -> None:
        # Owned: open the JTAG transport + probe/prime the bridge. Shared: the
        # transport is already open; just prime the bridge and restore chain 1.
        if self._owns_controller:
            self.axi.connect()
        else:
            self.axi.attach()
        try:
            self._check_bridge_width()
        except ValueError:
            self.close()
            raise

    def _check_bridge_width(self) -> None:
        """Refuse a base the bridge would truncate to another core's address."""
        addr_w = getattr(self.axi, "addr_w", 0)  # 0: not probed, or a duck-typed one
        if not isinstance(addr_w, int) or not 0 < addr_w < 32:
            return
        for base in (self.base, self.sample_base):
            if base is not None and base + REG_ADDR_SPACE_END > 1 << addr_w:
                raise ValueError(
                    f"AXI core aperture at {base:#x} exceeds the bridge's "
                    f"{addr_w}-bit address space"
                )

    def close(self) -> None:
        # Only tear down the bridge/transport if we opened it (idempotent).
        if self._owns_controller:
            self.axi.close()

    # Older duck-typed controllers may not expose the physical transport lock.
    _fallback_transaction_lock = threading.RLock()

    def transaction_lock(self) -> threading.RLock:
        bridge_lock = getattr(self.axi, "transaction_lock", None)
        return bridge_lock() if bridge_lock is not None else self._fallback_transaction_lock

    def select_chain(self, chain: int) -> None:
        """No-op: a core on the bus has no JTAG user chains to choose between.

        The AXI address selects the core. Accepting any chain lets a
        controller whose default chain is not 1 (``EioController`` uses 3) run
        unchanged over AXI.
        """

    def read_reg(self, addr: int) -> int:
        self._check_aperture(addr, 1)
        return self.axi.axi_read(self.base + addr) & 0xFFFFFFFF

    def write_reg(self, addr: int, value: int) -> None:
        self.check_reg_writes((addr,))
        self.axi.axi_write(self.base + addr, value & 0xFFFFFFFF)

    def check_reg_writes(self, addresses: Iterable[int]) -> None:
        """Validate a group of register writes before the first bus write."""
        for addr in addresses:
            self._check_aperture(addr, 1)
            if self._write_guard is not None:
                self._write_guard(self.base + addr)

    def _check_aperture(self, addr: int, words: int) -> None:
        # Here as well as in connect(): a controller's attach() skips that.
        self._check_bridge_width()
        if addr < 0 or addr + words * 4 > REG_ADDR_SPACE_END:
            raise ValueError("AXI register access exceeds the core's 64 KiB aperture")
        if addr % 4:
            raise ValueError("AXI register access requires a word-aligned address")

    #: AXI4 caps a burst at 256 beats; a burst also may not cross a 4 KB boundary.
    _AXI_MAX_BURST = 256

    def read_window_block(self, addr: int, words: int) -> list[int]:
        """Read the memory-mapped sample window within its advertised bounds.

        AXI read bursts still access the same window and obey the same bounds.
        """
        check_data_window(addr, words, self.data_window_end)
        if self.sample_base is None:
            try:
                return self.read_block(addr, words)
            except AXIError as exc:
                raise AXIError(
                    f"{exc}. If this ELA has a separate sample port, give its "
                    "address as sample_base"
                ) from exc
        return self._read_block(self.sample_base, addr, words)

    def read_block(self, addr: int, words: int) -> list[int]:
        return self._read_block(self.base, addr, words, bursts=self.sample_base is None)

    def _read_block(self, base: int, addr: int, words: int, *, bursts: bool = True) -> list[int]:
        if words <= 0:
            return []
        self._check_aperture(addr, words)
        start = base + addr
        if start % 4:
            raise ValueError("read_block requires a word-aligned base address")
        burst = getattr(self.axi, "burst_read", None) if bursts else None
        if burst is None:
            # No burst engine: one AXI read per word (byte stride 4).
            return [
                self.axi.axi_read(start + i * 4) & 0xFFFFFFFF
                for i in range(words)
            ]
        max_beats = self._AXI_MAX_BURST
        fifo = getattr(self.axi, "_fifo_depth", 0) or 0
        if fifo:
            max_beats = min(max_beats, fifo)
        if words > max_beats and getattr(self.axi, "has_stream", False) is True:
            # More than one burst: the streaming read moves the whole range in
            # a few long scans. A single burst is one batch, cheaper than the
            # stream's RESET / RSTART / response round trips.
            return [v & 0xFFFFFFFF
                    for v in self.axi.stream_read(start, words)]
        # Chunk to <= min(FIFO depth, 256 beats) and never cross a 4 KB boundary,
        # then stitch. The regbus walks base+i*4 for each burst, so the stitched
        # result is the same ordered sample sequence as the JTAG data window.
        out: list[int] = []
        offset = 0
        while offset < words:
            byte_addr = start + offset * 4
            to_boundary = (0x1000 - (byte_addr & 0xFFF)) // 4
            chunk = min(words - offset, max_beats, to_boundary)
            out.extend(int(v) & 0xFFFFFFFF for v in burst(byte_addr, chunk))
            offset += chunk
        return out
