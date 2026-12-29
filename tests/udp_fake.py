# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The Arty Ethernet example's register bus as a software responder backend.

A core manager holds an ELA in slot 0 and an EIO in slot 1, as in
``examples/arty_a7/eth``.  The ELA's samples are a counter: window word ``k``
reads ``(k + 0x40) & 0xFF``.  An ARM completes at once.  The EIO's inputs read
its outputs XOR ``0xA5``.  Serve it with :func:`serve`, which returns a
started :class:`~fcapz.udp_responder.UdpResponderServer`.
"""

from __future__ import annotations

import threading

from fcapz import _version_tuple
from fcapz.analyzer import CORE_MANAGER_CORE_ID, expected_ela_version_reg
from fcapz.eio import EIO_CORE_ID
from fcapz.udp_responder import UdpRegisterResponder, UdpResponderServer

EIO_XOR = 0xA5
DEPTH = 1024
_CTRL, _STATUS, _MGR_ACTIVE = 0x0004, 0x0008, 0xF008


def _version(core_id: int) -> int:
    major, minor = _version_tuple()[:2]
    return ((major & 0xFF) << 24) | ((minor & 0xFF) << 16) | core_id


class ArtyRegisters:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.arms = 0
        self.ela = {
            0x0000: expected_ela_version_reg(),
            0x0008: 0x0,          # STATUS idle
            0x000C: 8,            # SAMPLE_W
            0x0010: DEPTH,        # DEPTH
            0x001C: DEPTH,        # CAPTURE_LEN
            0x003C: 0x0001_0164,  # FEATURES
            0x00A4: 1,            # NUM_CHAN
            0x00B8: 1,            # NUM_SEGMENTS
            0x00C4: 0,            # TIMESTAMP_W
            0x00E0: 0x3_01FF,     # COMPARE_CAPS
        }
        self.eio = {0x0000: _version(EIO_CORE_ID), 0x0004: 8, 0x0008: 8, 0x0100: 0}
        self.manager = {0xF000: _version(CORE_MANAGER_CORE_ID), 0xF004: 2, 0xF010: 1}
        self.window_reads = 0

    def read(self, addr: int) -> int:
        with self.lock:
            if addr == _MGR_ACTIVE:
                return self.active
            if addr >= 0xF000:
                return self.manager.get(addr, 0)
            if self.active == 1:
                if addr == 0x0010:
                    return self.eio[0x0100] ^ EIO_XOR
                return self.eio.get(addr, 0)
            if 0x0100 <= addr < 0x0100 + 4 * DEPTH:
                self.window_reads += 1
                return ((addr - 0x0100) // 4 + 0x40) & 0xFF
            return self.ela.get(addr, 0)

    def write(self, addr: int, value: int) -> None:
        with self.lock:
            if addr == _MGR_ACTIVE:
                self.active = value
            elif addr >= 0xF000:
                self.manager[addr] = value
            elif self.active == 1:
                if addr == 0x0100:
                    self.eio[addr] = value & 0xFF
            elif addr == _CTRL:
                if value & 0x2:
                    self.ela[_STATUS] = 0
                if value & 0x1:
                    self.ela[_STATUS] = 0x4  # done at once
                    self.arms += 1
            else:
                self.ela[addr] = value


def serve(regs: ArtyRegisters | None = None, **responder_kw) -> UdpResponderServer:
    """A started responder for *regs* (a fresh :class:`ArtyRegisters` if
    None); stop it with ``.stop()`` or use it as a context manager."""
    responder = UdpRegisterResponder(regs or ArtyRegisters(), **responder_kw)
    return UdpResponderServer(responder).start()
