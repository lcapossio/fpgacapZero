# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side controller for the fcapz_ejtaguart JTAG-to-UART bridge core.

The bridge has **no** ELA-style word-indexed register file: one **32-bit DR**
per scan carries a command and optional data.  Identity and build parameters
are read with ``CMD_CONFIG`` over byte addresses ``0x0``–``0xF`` (see
``docs/specs/register_map.md``, section **EJTAG-UART**).

Uses a 32-bit pipelined DR — each scan shifts in a command + tx_byte and
shifts out status + rx_byte + tx_free.

A ``RX_POP`` or ``CMD_CONFIG`` result appears in the *next* scan's capture,
and the core clears it on every Update-DR of its chain.  Updates the host does
not issue can land between two separate scans: on a Zynq UltraScale+ MPSoC
under hw_server they arrive many times a second.  So every scan that returns
a result runs in one batch with the scan that reads it
(:meth:`~fcapz.transport.Transport.raw_dr_scan_batch`, a single uninterrupted
``jtag sequence`` on hw_server), and each batch ends in a NOP that drains the
last result.

DR format (32 bits, LSB first):
  Shift-in:  [7:0]=tx_byte, [27:8]=reserved, [31:28]=cmd
  Shift-out: [7:0]=rx_byte, [15:8]=tx_free, [23:16]=rsvd,
             [24]=RX_READY, [28]=RX_VALID, [29]=TX_FULL,
             [30]=RX_OVERFLOW, [31]=FRAME_ERR
"""

from __future__ import annotations

import time
import warnings

from .transport import Transport

# Command codes
CMD_NOP     = 0x0
CMD_TX_PUSH = 0x1
CMD_RX_POP  = 0x2
CMD_TXRX    = 0x3
CMD_CONFIG  = 0xE
CMD_RESET   = 0xF

DR_WIDTH = 32

_UART_CORE_ID = 0x4A55  # ASCII "JU"
_UART_ID = _UART_CORE_ID  # compatibility alias for older tests/imports
_LEGACY_UART_ID = 0x454A5552  # ASCII "EJUR"
_ADDR_FEATURES = 0x08  # {PARITY[1:0], TX_DEPTH[13:0], RX_DEPTH[13:0], 2'b00}
_DEFAULT_RX_DEPTH = 256  # RX_FIFO_DEPTH default, if FEATURES reads 0
# TCK edges past the RESET scan before the RX FIFO drain starts: the
# 4-cycle fifo_rst hold, the FIFO's 3-edge reset hold and its
# synchronizers, with margin.
_DRAIN_SLACK = 32
_legacy_uart_id_warned = False


class EjtagUartController:
    """Controller for the fcapz_ejtaguart JTAG-to-UART bridge."""

    UART_ID     = _UART_ID
    CMD_NOP     = CMD_NOP
    CMD_TX_PUSH = CMD_TX_PUSH
    CMD_RX_POP  = CMD_RX_POP
    CMD_TXRX    = CMD_TXRX
    CMD_CONFIG  = CMD_CONFIG
    CMD_RESET   = CMD_RESET

    # Most RX_POPs per batch; one more scan drains the last result.
    RX_BATCH = 64

    def __init__(self, transport: Transport, chain: int = 4):
        self._transport = transport
        self._chain = chain

    @staticmethod
    def _decode_identity(identity_or_version: int, legacy_version: int | None) -> dict:
        uid = identity_or_version & 0xFFFF
        if identity_or_version == _LEGACY_UART_ID:
            global _legacy_uart_id_warned
            if not _legacy_uart_id_warned:
                warnings.warn(
                    "EJTAG-UART bridge reports legacy UART_ID 0x454A5552 "
                    "('EJUR'); rebuild the bitstream to expose VERSION[15:0] "
                    "as 0x4A55 ('JU'). Legacy IDs are accepted for now.",
                    RuntimeWarning,
                    stacklevel=3,
                )
                _legacy_uart_id_warned = True
            version = int(legacy_version or 0)
            return {
                "id": _UART_CORE_ID,
                "core_id": _UART_CORE_ID,
                "legacy_id": True,
                "legacy_raw_id": identity_or_version,
                "version": version,
                "version_major": version >> 16,
                "version_minor": version & 0xFFFF,
            }
        if uid != _UART_CORE_ID:
            raise RuntimeError(f"Bad EJTAG-UART VERSION[15:0]: 0x{uid:04X}")
        version = identity_or_version
        return {
            "id": uid,
            "core_id": uid,
            "legacy_id": False,
            "legacy_raw_id": None,
            "version": version,
            "version_major": (version >> 24) & 0xFF,
            "version_minor": (version >> 16) & 0xFF,
        }

    def connect(self) -> dict:
        """Open transport, select chain, probe identity.

        Probe reads the packed VERSION word at config byte address 0.

        Returns:
            dict with keys:

            * ``"id"`` / ``"core_id"`` (int) — low-16 bridge identity word;
              always ``0x4A55`` (ASCII ``"JU"``) for a valid core.
            * ``"version"`` (int) — packed version register
              ``{major[7:0], minor[7:0], core_id[15:0]}``.

        Raises:
            RuntimeError: If the identity word does not match (wrong chain,
                wrong bitstream, or core not loaded).
            RuntimeError: If the transport cannot connect.
        """
        self._transport.select_chain(self._chain)
        old_ready_probe_addr = getattr(self._transport, "ready_probe_addr", None)
        if hasattr(self._transport, "ready_probe_addr"):
            # The generic hw_server ready probe uses the 49-bit ELA/EIO
            # register protocol. EJTAG-UART uses a 32-bit streaming DR, so
            # readiness must be checked with CMD_CONFIG after connect().
            self._transport.ready_probe_addr = None
        try:
            self._transport.connect()
        finally:
            if hasattr(self._transport, "ready_probe_addr"):
                self._transport.ready_probe_addr = old_ready_probe_addr
        self._transport.select_chain(self._chain)
        try:
            deadline = time.monotonic() + float(
                getattr(self._transport, "ready_probe_timeout", 2.0)
            )
            while True:
                identity_or_version = self._config_read_u32(0x00)
                uid = identity_or_version & 0xFFFF
                if (
                    uid == self.UART_ID
                    or identity_or_version == _LEGACY_UART_ID
                    or time.monotonic() >= deadline
                ):
                    break
                time.sleep(0.02)
            if uid != self.UART_ID and identity_or_version != _LEGACY_UART_ID:
                # XSDB can occasionally return one stale DR result right
                # after a fresh session/chain selection. Flush a couple of
                # harmless NOP scans and retry the identity probe once.
                self._scan(cmd=self.CMD_NOP)
                self._scan(cmd=self.CMD_NOP)
                identity_or_version = self._config_read_u32(0x00)
            legacy_version = (
                self._config_read_u32(0x04)
                if identity_or_version == _LEGACY_UART_ID
                else None
            )
            return self._decode_identity(identity_or_version, legacy_version)
        except Exception:
            self._transport.close()
            raise

    def attach(self) -> dict:
        """Like :meth:`connect` but assume the transport is already open.

        Restores JTAG chain 1 before returning. Does not close the transport on
        failure.  Holds the transport's transaction lock: switching its chain
        must not land between another controller's register accesses.
        """
        with self._transport.transaction_lock():
            self._transport.select_chain(self._chain)
            try:
                identity_or_version = self._config_read_u32(0x00)
                uid = identity_or_version & 0xFFFF
                if uid != self.UART_ID and identity_or_version != _LEGACY_UART_ID:
                    self._scan(cmd=self.CMD_NOP)
                    self._scan(cmd=self.CMD_NOP)
                    identity_or_version = self._config_read_u32(0x00)
                legacy_version = (
                    self._config_read_u32(0x04)
                    if identity_or_version == _LEGACY_UART_ID
                    else None
                )
                return self._decode_identity(identity_or_version, legacy_version)
            finally:
                self._transport.select_chain(1)

    def close(self) -> None:
        """Reset bridge, drain to ensure reset completes, close transport.

        The FIFO reset counter and the FIFO flushes run on TCK, so we must
        send follow-up scans to clock them.  The RX FIFO drains one stored
        byte per TCK edge, and each scan gives at least ``DR_WIDTH`` edges,
        so after reading the RX depth from FEATURES this sends enough NOP
        scans (at least 4) to drain a full RX FIFO: all of it is free for
        bytes that arrive once TCK stops.  The transport is closed even if
        a reset scan fails.
        """
        try:
            self._scan(cmd=self.CMD_RESET)
            features = self._config_read_u32(_ADDR_FEATURES)
            rx_depth = (features >> 2) & 0x3FFF or _DEFAULT_RX_DEPTH
            nops = max(4, -(-(rx_depth + _DRAIN_SLACK) // DR_WIDTH))
            self._transport.raw_dr_scan_batch(
                [(self.CMD_NOP << 28, DR_WIDTH)] * nops, chain=self._chain
            )
        finally:
            self._transport.close()

    def send(self, data: bytes, timeout: float = 30.0) -> None:
        """Send bytes to UART TX. Blocks until all accepted or timeout.

        Uses tx_free (conservative lower bound of TX FIFO free space)
        to batch scans safely.  tx_free may undercount by a few entries
        due to CDC synchronizer delay, so this never overflows the FIFO.

        Raises TimeoutError if the TX FIFO stays full for longer than
        *timeout* seconds (default 30s).
        """
        offset = 0
        deadline = time.monotonic() + timeout
        while offset < len(data):
            status, tx_free, _ = self._scan(cmd=self.CMD_NOP)
            self._check_errors(status)
            if tx_free == 0:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"UART TX stalled: {offset}/{len(data)} bytes sent"
                    )
                time.sleep(0.001)
                continue
            # Reset deadline on progress
            deadline = time.monotonic() + timeout
            # Send up to tx_free bytes, one per scan
            batch_size = min(tx_free, len(data) - offset)
            scans = []
            for i in range(batch_size):
                bits = (self.CMD_TX_PUSH << 28) | data[offset + i]
                scans.append((bits, DR_WIDTH))
            self._transport.raw_dr_scan_batch(scans, chain=self._chain)
            offset += batch_size

    def recv(self, count: int = 0, timeout: float = 1.0) -> bytes:
        """Receive bytes from UART RX.

        count=0 means return all currently available bytes.
        Raises RuntimeError on RX_OVERFLOW or FRAME_ERR.

        Timeout is an idle timeout: the deadline resets each time a
        byte is successfully received.  A slow-but-steady stream will
        not time out mid-message.

        Pops run back to back in batches, each scan reading the result
        of the previous pop, so a byte costs about one scan.  A batch
        starts at one pop and doubles (up to ``RX_BATCH``) only while
        every pop returns a byte; once the FIFO runs empty it polls
        one pop at a time, so the deadline is checked between polls.
        A batch never pops more than *count* bytes.
        """
        result = bytearray()
        deadline = time.monotonic() + timeout
        batch = 1
        while True:
            want = batch
            if count > 0:
                want = min(want, count - len(result))
            got = 0
            drained = False
            for status, rx_byte in self._pop_batch(want):
                self._check_errors(status)
                if status & 0x10:  # RX_VALID
                    result.append(rx_byte)
                    got += 1
                else:
                    drained = True  # FIFO was empty at that pop
            if count > 0 and len(result) >= count:
                return bytes(result)
            if got:
                deadline = time.monotonic() + timeout  # reset on progress
            if drained:
                if count == 0 or time.monotonic() >= deadline:
                    return bytes(result)
                batch = 1
                time.sleep(0.001)
            else:
                batch = min(batch * 2, self.RX_BATCH)

    def recv_line(self, timeout: float = 1.0) -> str:
        """Receive until newline or timeout (idle timeout).

        Pops one byte per batch (RX_POP + NOP) to avoid consuming the
        byte after the newline.  Deadline resets on each successful
        byte.

        Raises RuntimeError on RX_OVERFLOW or FRAME_ERR.
        """
        result = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ((status, rx_byte),) = self._pop_batch(1)
            self._check_errors(status)
            if status & 0x10:  # RX_VALID
                result.append(rx_byte)
                deadline = time.monotonic() + timeout  # reset on progress
                if rx_byte == ord('\n'):
                    return result.decode("utf-8", errors="replace")
            else:
                time.sleep(0.001)
        return result.decode("utf-8", errors="replace")

    def status(self) -> dict:
        """Non-destructive status poll. Does not consume RX data.

        rx_ready: True if RX FIFO has data waiting (use this for polling).
        tx_free:  conservative lower bound of TX FIFO free space.
        """
        st, tx_free, _ = self._scan(cmd=self.CMD_NOP)
        return {
            "rx_ready":    bool(st & 0x01),        # bit 24: FIFO has data
            "tx_full":     bool(st & 0x20),         # bit 29
            "rx_overflow": bool(st & 0x40),         # bit 30: sticky
            "frame_error": bool(st & 0x80),         # bit 31: sticky
            "tx_free":     tx_free,
        }

    # -- internal --

    @staticmethod
    def _check_errors(status: int) -> None:
        """Raise if sticky UART errors are set in status byte."""
        if status & 0x40:
            raise RuntimeError("UART RX FIFO overflow (data lost)")
        if status & 0x80:
            raise RuntimeError("UART framing/parity error")

    def _scan(self, cmd: int = 0, tx_byte: int = 0) -> tuple[int, int, int]:
        """One 32-bit DR scan. Returns (status_8bit, tx_free, rx_byte)."""
        bits = ((cmd & 0xF) << 28) | (tx_byte & 0xFF)
        out = self._transport.raw_dr_scan(bits, DR_WIDTH, chain=self._chain)
        rx_byte = out & 0xFF
        tx_free = (out >> 8) & 0xFF
        status  = (out >> 24) & 0xFF
        return status, tx_free, rx_byte

    def _pop_batch(self, pops: int) -> list[tuple[int, int]]:
        """Issue *pops* RX_POPs and a NOP drain as one batch.

        Returns ``(status_8bit, rx_byte)`` for each pop, in order.
        """
        scans = [(self.CMD_RX_POP << 28, DR_WIDTH)] * pops
        scans.append((self.CMD_NOP << 28, DR_WIDTH))
        outs = self._transport.raw_dr_scan_batch(scans, chain=self._chain)
        return [((out >> 24) & 0xFF, out & 0xFF) for out in outs[1:]]

    def _config_read_u32(self, base_addr: int) -> int:
        """Read 32-bit config register (4 CONFIG scans + 1 NOP drain).

        Pipelined, as one batch: CONFIG[i] returns byte from CONFIG[i-1].
        Scan 1: CONFIG addr+0 -> no result
        Scan 2: CONFIG addr+1 -> byte 0
        Scan 3: CONFIG addr+2 -> byte 1
        Scan 4: CONFIG addr+3 -> byte 2
        Scan 5: NOP            -> byte 3
        """
        scans = [
            ((self.CMD_CONFIG << 28) | ((base_addr + i) & 0xFF), DR_WIDTH)
            for i in range(4)
        ]
        scans.append((self.CMD_NOP << 28, DR_WIDTH))
        outs = self._transport.raw_dr_scan_batch(scans, chain=self._chain)
        b0, b1, b2, b3 = (out & 0xFF for out in outs[1:])
        return b0 | (b1 << 8) | (b2 << 16) | (b3 << 24)
