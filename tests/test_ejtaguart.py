# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import unittest
from typing import List

from fcapz.ejtaguart import (
    CMD_CONFIG,
    CMD_NOP,
    CMD_RESET,
    CMD_RX_POP,
    CMD_TX_PUSH,
    CMD_TXRX,
    DR_WIDTH,
    EjtagUartController,
    _LEGACY_UART_ID,
    _UART_ID,
)
from fcapz.transport import Transport


# Config register byte map (matches RTL)
_VERSION = (0x01 << 24) | (0x02 << 16) | _UART_ID
_VERSION_BYTES = [
    (_VERSION >>  0) & 0xFF,
    (_VERSION >>  8) & 0xFF,
    (_VERSION >> 16) & 0xFF,
    (_VERSION >> 24) & 0xFF,
]
_LEGACY_VERSION = 0x0001_0002
_LEGACY_UART_ID_BYTES = [
    (_LEGACY_UART_ID >>  0) & 0xFF,
    (_LEGACY_UART_ID >>  8) & 0xFF,
    (_LEGACY_UART_ID >> 16) & 0xFF,
    (_LEGACY_UART_ID >> 24) & 0xFF,
]
_LEGACY_VERSION_BYTES = [
    (_LEGACY_VERSION >>  0) & 0xFF,
    (_LEGACY_VERSION >>  8) & 0xFF,
    (_LEGACY_VERSION >> 16) & 0xFF,
    (_LEGACY_VERSION >> 24) & 0xFF,
]


class FakeUartTransport(Transport):
    """Simulates the 32-bit pipelined protocol used by fcapz_ejtaguart.

    Internal TX/RX byte buffers simulate UART loopback: bytes pushed via
    TX_PUSH go into tx_buf (visible to external inspection). Bytes placed
    in rx_buf simulate external UART data arriving at RX.
    """

    TX_FIFO_DEPTH = 16

    def __init__(self, *, stale_id_reads: int = 0):
        self.tx_buf: bytearray = bytearray()  # bytes sent via TX_PUSH
        self.rx_buf: bytearray = bytearray()  # bytes available for RX_POP
        self._active_chain: int = 1
        self.connect_chain: int | None = None
        self.ready_probe_addr: int | None = 0x0000
        self.ready_probe_timeout: float = 0.1
        self.connect_ready_probe_addr: int | None = None
        self._prev_rx_byte: int = 0
        self._prev_rx_valid: bool = False
        self._prev_config_byte: int = 0
        self._prev_config_valid: bool = False
        self.stale_id_reads = stale_id_reads
        self._stale_id_active = False
        self._rx_overflow: bool = False
        self._frame_err: bool = False

    # --- Config register map ---
    _CONFIG_MAP: dict[int, int] = {}

    @classmethod
    def _init_config(cls):
        if cls._CONFIG_MAP:
            return
        # VERSION at 0x00..0x03
        for i in range(4):
            cls._CONFIG_MAP[i] = _VERSION_BYTES[i]
        for i in range(4):
            cls._CONFIG_MAP[4 + i] = 0

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

    # --- Transport ABC implementation ---

    def connect(self) -> None:
        self.connect_chain = self._active_chain
        self.connect_ready_probe_addr = self.ready_probe_addr
        self._init_config()

    def close(self) -> None:
        pass

    def read_reg(self, addr: int) -> int:
        raise NotImplementedError("not used by UART controller")

    def write_reg(self, addr: int, value: int) -> None:
        raise NotImplementedError("not used by UART controller")

    def read_block(self, addr: int, words: int) -> List[int]:
        raise NotImplementedError("not used by UART controller")

    def select_chain(self, chain: int) -> None:
        self._active_chain = chain

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        assert width == DR_WIDTH

        # Decode shift-in
        tx_byte = bits & 0xFF
        cmd     = (bits >> 28) & 0xF

        # Build output from PREVIOUS result (pipelined)
        rx_byte_out = 0
        rx_valid_out = False

        if self._prev_config_valid:
            rx_byte_out = self._prev_config_byte
            rx_valid_out = True
        elif self._prev_rx_valid:
            rx_byte_out = self._prev_rx_byte
            rx_valid_out = True

        tx_free = max(0, self.TX_FIFO_DEPTH - len(self.tx_buf))
        if tx_free > 255:
            tx_free = 255

        rx_ready = len(self.rx_buf) > 0

        status_byte = (
            (int(rx_ready) << 0) |        # bit 24: RX_READY
            (int(rx_valid_out) << 4) |      # bit 28: RX_VALID
            (int(tx_free == 0) << 5) |      # bit 29: TX_FULL
            (int(self._rx_overflow) << 6) | # bit 30: RX_OVERFLOW
            (int(self._frame_err) << 7)     # bit 31: FRAME_ERR
        )

        out = (rx_byte_out & 0xFF) | ((tx_free & 0xFF) << 8) | ((status_byte & 0xFF) << 24)

        # Execute current command
        self._prev_rx_valid = False
        self._prev_config_valid = False

        if cmd == CMD_NOP:
            pass

        elif cmd == CMD_TX_PUSH:
            if len(self.tx_buf) < self.TX_FIFO_DEPTH:
                self.tx_buf.append(tx_byte)

        elif cmd == CMD_RX_POP:
            if self.rx_buf:
                self._prev_rx_byte = self.rx_buf.pop(0)
                self._prev_rx_valid = True

        elif cmd == CMD_TXRX:
            if len(self.tx_buf) < self.TX_FIFO_DEPTH:
                self.tx_buf.append(tx_byte)
            if self.rx_buf:
                self._prev_rx_byte = self.rx_buf.pop(0)
                self._prev_rx_valid = True

        elif cmd == CMD_CONFIG:
            self._init_config()
            addr = tx_byte & 0xFF
            if addr == 0 and self.stale_id_reads > 0:
                self.stale_id_reads -= 1
                self._stale_id_active = True
            if self._stale_id_active and addr < 4:
                self._prev_config_byte = 0
                if addr == 3:
                    self._stale_id_active = False
            else:
                self._prev_config_byte = self._CONFIG_MAP.get(addr, 0)
            self._prev_config_valid = True

        elif cmd == CMD_RESET:
            self.tx_buf.clear()
            self.rx_buf.clear()
            self._rx_overflow = False
            self._frame_err = False
            self._prev_rx_valid = False
            self._prev_config_valid = False

        return out

    def raw_dr_scan_batch(
        self, scans: list[tuple[int, int]], *, chain: int | None = None
    ) -> list[int]:
        return [self.raw_dr_scan(bits, width, chain=chain) for bits, width in scans]


class EjtagUartTests(unittest.TestCase):

    def _make_ctrl(
        self, transport: FakeUartTransport | None = None
    ) -> tuple[EjtagUartController, FakeUartTransport]:
        t = transport or FakeUartTransport()
        ctrl = EjtagUartController(t, chain=4)
        ctrl.connect()
        return ctrl, t

    def test_close_closes_the_transport_when_a_reset_scan_fails(self):
        ctrl, t = self._make_ctrl()
        closed: list[bool] = []
        t.close = lambda: closed.append(True)

        def failing_scan(*args, **kwargs):
            raise OSError("JTAG error")

        ctrl._scan = failing_scan
        with self.assertRaises(OSError):
            ctrl.close()
        self.assertEqual(closed, [True])

    def test_attach_switches_chain_under_the_transaction_lock(self):
        class _LockChecked(FakeUartTransport):
            def select_chain(self, chain):
                if not self.transaction_lock()._is_owned():
                    raise AssertionError("chain switched without the transaction lock")
                super().select_chain(chain)

        t = _LockChecked()
        EjtagUartController(t, chain=4).attach()

    def test_probe_identity(self):
        t = FakeUartTransport()
        ctrl = EjtagUartController(t, chain=4)
        info = ctrl.connect()
        self.assertEqual(info["id"], _UART_ID)
        self.assertEqual(info["core_id"], _UART_ID)
        self.assertFalse(info["legacy_id"])
        self.assertIsNone(info["legacy_raw_id"])
        self.assertEqual(info["version"], _VERSION)

    def test_probe_accepts_legacy_uart_id_with_warning(self):
        t = FakeUartTransport()
        t._CONFIG_MAP = dict(t._CONFIG_MAP)
        for i in range(4):
            t._CONFIG_MAP[i] = _LEGACY_UART_ID_BYTES[i]
            t._CONFIG_MAP[4 + i] = _LEGACY_VERSION_BYTES[i]
        ctrl = EjtagUartController(t, chain=4)
        with self.assertWarnsRegex(RuntimeWarning, "legacy UART_ID"):
            info = ctrl.connect()
        self.assertEqual(info["id"], _UART_ID)
        self.assertEqual(info["core_id"], _UART_ID)
        self.assertTrue(info["legacy_id"])
        self.assertEqual(info["legacy_raw_id"], _LEGACY_UART_ID)
        self.assertEqual(info["version"], _LEGACY_VERSION)
        self.assertEqual(info["version_major"], 1)
        self.assertEqual(info["version_minor"], 2)

    def test_probe_bad_id_raises(self):
        t = FakeUartTransport()
        t._CONFIG_MAP = dict(t._CONFIG_MAP)
        # Corrupt byte 0
        t._CONFIG_MAP[0] = 0xFF
        t._CONFIG_MAP[1] = 0xFF
        t._CONFIG_MAP[2] = 0xFF
        t._CONFIG_MAP[3] = 0xFF
        ctrl = EjtagUartController(t, chain=4)
        with self.assertRaises(RuntimeError):
            ctrl.connect()

    def test_probe_retries_once_on_stale_uart_id(self):
        t = FakeUartTransport()
        ctrl = EjtagUartController(t, chain=4)
        vals = iter([0x0000_0000, _VERSION])
        ctrl._config_read_u32 = lambda addr: next(vals)
        info = ctrl.connect()
        self.assertEqual(info["id"], _UART_ID)
        self.assertEqual(info["version"], _VERSION)


    def test_send_single_byte(self):
        ctrl, t = self._make_ctrl()
        ctrl.send(b"\x42")
        self.assertIn(0x42, t.tx_buf)

    def test_recv_single_byte(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"\x99")
        data = ctrl.recv(count=1, timeout=0.1)
        self.assertEqual(data, b"\x99")

    def test_nop_does_not_consume_rx(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"\xAA\xBB")
        # Status poll (NOP) should not consume RX
        st = ctrl.status()
        self.assertTrue(st["rx_ready"])
        # RX buffer still has data
        self.assertEqual(len(t.rx_buf), 2)

    def test_tx_full_rejection(self):
        ctrl, t = self._make_ctrl()
        # Fill beyond capacity
        t.tx_buf.extend(bytes(t.TX_FIFO_DEPTH))
        st = ctrl.status()
        self.assertTrue(st["tx_full"])

    def test_tx_free_count(self):
        ctrl, t = self._make_ctrl()
        st = ctrl.status()
        self.assertEqual(st["tx_free"], t.TX_FIFO_DEPTH)
        # Push some bytes
        ctrl.send(b"\x01\x02\x03")
        st = ctrl.status()
        self.assertEqual(st["tx_free"], t.TX_FIFO_DEPTH - 3)

    def test_send_batch_respects_credit(self):
        ctrl, t = self._make_ctrl()
        data = bytes(range(10))
        ctrl.send(data)
        # All bytes should have been pushed
        self.assertEqual(len(t.tx_buf), 10)
        for i in range(10):
            self.assertEqual(t.tx_buf[i], i)

    def test_recv_line(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"Hello\n")
        line = ctrl.recv_line(timeout=0.1)
        self.assertEqual(line, "Hello\n")

    def test_recv_timeout(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"partial")
        data = ctrl.recv(count=100, timeout=0.05)
        self.assertEqual(data, b"partial")

    def test_reset_clears_errors(self):
        ctrl, t = self._make_ctrl()
        t._rx_overflow = True
        t._frame_err = True
        st = ctrl.status()
        self.assertTrue(st["rx_overflow"])
        self.assertTrue(st["frame_error"])
        # Close sends RESET
        ctrl.close()
        # Reconnect and check
        ctrl2 = EjtagUartController(t, chain=4)
        ctrl2.connect()
        st = ctrl2.status()
        self.assertFalse(st["rx_overflow"])
        self.assertFalse(st["frame_error"])

    def test_pipelined_rx_pop(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"\xD1\xD2\xD3")
        # Pipelined: RX_POP, RX_POP, RX_POP, NOP
        ctrl._scan(cmd=CMD_RX_POP)
        _, _, b0 = ctrl._scan(cmd=CMD_RX_POP)
        _, _, b1 = ctrl._scan(cmd=CMD_RX_POP)
        _, _, b2 = ctrl._scan(cmd=CMD_NOP)
        self.assertEqual(b0, 0xD1)
        self.assertEqual(b1, 0xD2)
        self.assertEqual(b2, 0xD3)

    def test_chain_selection(self):
        t = FakeUartTransport()
        ctrl = EjtagUartController(t, chain=4)
        ctrl.connect()
        self.assertEqual(t._active_chain, 4)
        self.assertEqual(t.connect_chain, 4)
        self.assertIsNone(t.connect_ready_probe_addr)
        self.assertEqual(t.ready_probe_addr, 0x0000)

    def test_connect_retries_until_uart_id_is_ready(self):
        t = FakeUartTransport(stale_id_reads=2)
        ctrl = EjtagUartController(t, chain=4)
        info = ctrl.connect()
        self.assertEqual(info["id"], _UART_ID)
        self.assertEqual(t.stale_id_reads, 0)

    def test_connect_timeout_with_stale_uart_id_raises(self):
        t = FakeUartTransport(stale_id_reads=100)
        t.ready_probe_timeout = 0.0
        ctrl = EjtagUartController(t, chain=4)
        with self.assertRaisesRegex(RuntimeError, r"Bad EJTAG-UART VERSION\[15:0\]: 0x0000"):
            ctrl.connect()

    def test_connect_failure_closes_transport(self):
        """connect() must close the transport if ID check fails."""
        t = FakeUartTransport()
        # Corrupt the config map so ID check fails
        orig = dict(FakeUartTransport._CONFIG_MAP)
        FakeUartTransport._CONFIG_MAP[0] = 0xFF  # bad byte
        closed = []
        real_close = t.close
        t.close = lambda: (closed.append(True), real_close())
        try:
            ctrl = EjtagUartController(t, chain=4)
            with self.assertRaises(RuntimeError):
                ctrl.connect()
            self.assertTrue(closed, "transport.close() not called on probe failure")
        finally:
            FakeUartTransport._CONFIG_MAP.update(orig)

    def test_send_timeout_raises(self):
        """send() raises TimeoutError when TX FIFO stays full."""
        ctrl, t = self._make_ctrl()
        # Fill the TX FIFO
        t.tx_buf = bytearray(b'\x00' * FakeUartTransport.TX_FIFO_DEPTH)
        with self.assertRaises(TimeoutError):
            ctrl.send(b"X", timeout=0.05)

    def test_send_raises_on_uart_error(self):
        """send() raises RuntimeError on sticky UART errors."""
        ctrl, t = self._make_ctrl()
        t._frame_err = True
        with self.assertRaises(RuntimeError):
            ctrl.send(b"X")

    def test_recv_raises_on_uart_error(self):
        """recv() raises RuntimeError on sticky UART errors."""
        ctrl, t = self._make_ctrl()
        t.rx_buf = bytearray(b"A")
        t._rx_overflow = True
        with self.assertRaises(RuntimeError):
            ctrl.recv(count=1, timeout=0.1)

    def test_recv_idle_timeout_resets_on_progress(self):
        """recv() idle timeout resets on each received byte.

        Fake clock advances 0.006 per call, timeout=0.01.
        Original deadline = 0.016.  A arrives at ~0.012, resetting
        deadline to 0.022.  B is injected at fake_time >= 0.018
        (past 0.016 but before 0.022).  Without idle-reset the
        original deadline would expire before B; with it, B arrives
        in time.
        """
        from unittest.mock import patch

        ctrl, t = self._make_ctrl()
        t.rx_buf = bytearray(b"A")

        fake_time = [0.0]
        def fake_monotonic():
            fake_time[0] += 0.006
            return fake_time[0]

        # Inject B when fake clock passes 0.018 (after original
        # deadline 0.016 but before reset deadline 0.022)
        orig_scan = t.raw_dr_scan
        def injecting_scan(bits, width, *, chain=None):
            if fake_time[0] >= 0.018 and not t.rx_buf:
                t.rx_buf.extend(b"B")
            return orig_scan(bits, width, chain=chain)
        t.raw_dr_scan = injecting_scan

        with patch("fcapz.ejtaguart.time.monotonic", fake_monotonic), \
             patch("fcapz.ejtaguart.time.sleep"):
            data = ctrl.recv(count=2, timeout=0.01)

        self.assertEqual(data, b"AB")

    def test_recv_idle_timeout_holds_on_a_slow_transport(self):
        """With 10 ms per scan, recv gives up about one idle timeout after
        the FIFO runs empty instead of finishing a long blind batch, and a
        byte arriving later is left for the next call."""
        from unittest.mock import patch

        ctrl, t = self._make_ctrl()
        t.rx_buf = bytearray(b"A")
        clock = [0.0]
        orig_scan = t.raw_dr_scan

        def slow_scan(bits, width, *, chain=None):
            clock[0] += 0.010
            if clock[0] >= 0.5 and b"B" not in t.rx_buf:
                t.rx_buf.extend(b"B")
            return orig_scan(bits, width, chain=chain)

        def sleep(seconds):
            clock[0] += seconds

        t.raw_dr_scan = slow_scan
        with patch("fcapz.ejtaguart.time.monotonic", lambda: clock[0]), \
             patch("fcapz.ejtaguart.time.sleep", sleep):
            data = ctrl.recv(count=64, timeout=0.1)
            self.assertEqual(data, b"A")
            self.assertLess(clock[0], 0.2)
            self.assertEqual(t.rx_buf, b"")  # B has not arrived yet
            clock[0] = 0.5
            self.assertEqual(ctrl.recv(count=1, timeout=0.1), b"B")

    def _close_scan_log(self, features: int | None) -> list[int]:
        scan_log: list[int] = []

        class _Features(FakeUartTransport):
            _CONFIG_MAP: dict[int, int] = {}

        t = _Features()
        t._init_config()
        if features is not None:
            for i in range(4):
                t._CONFIG_MAP[0x08 + i] = (features >> (8 * i)) & 0xFF
        ctrl, t = self._make_ctrl(t)
        t.rx_buf = bytearray(b"leftover")

        orig_scan = t.raw_dr_scan
        def logging_scan(bits, width, *, chain=None):
            scan_log.append((bits >> 28) & 0xF)
            return orig_scan(bits, width, chain=chain)
        t.raw_dr_scan = logging_scan
        ctrl.close()
        return scan_log

    def test_close_drains_the_whole_rx_fifo(self):
        """close() sends RESET, reads FEATURES, then enough NOP scans (32
        TCK edges each) to drain a full RX FIFO plus the reset holds."""
        for rx_depth, nops in ((256, 9), (1024, 33), (16, 4)):
            with self.subTest(rx_depth=rx_depth):
                log = self._close_scan_log(rx_depth << 2)
                self.assertEqual(log[0], CMD_RESET)
                self.assertEqual(log[1:5], [CMD_CONFIG] * 4)
                self.assertEqual(log[5:], [CMD_NOP] * (1 + nops))

    def test_close_assumes_the_default_depth_if_features_reads_zero(self):
        log = self._close_scan_log(None)
        self.assertEqual(log[5:], [CMD_NOP] * (1 + 9))

    def test_close_drains_reset(self):
        """close() starts with RESET and ends in NOP drain scans."""
        scan_log: list[int] = []
        ctrl, t = self._make_ctrl()
        t.rx_buf = bytearray(b"leftover")

        # Spy on raw_dr_scan to count commands
        orig_scan = t.raw_dr_scan
        def logging_scan(bits, width, *, chain=None):
            cmd = (bits >> 28) & 0xF
            scan_log.append(cmd)
            return orig_scan(bits, width, chain=chain)
        t.raw_dr_scan = logging_scan

        ctrl.close()
        self.assertEqual(scan_log[0], CMD_RESET)
        self.assertEqual(scan_log[-4:], [CMD_NOP] * 4)


class PhantomUartTransport(FakeUartTransport):
    """Clocks a foreign Update-DR before every separate transport call.

    Models hw_server on Zynq UltraScale+ MPSoC, whose own JTAG accesses
    update the core's chain between host scans and so clear a pending pop
    or config result.  A batch runs uninterrupted.
    """

    def _phantom_update(self) -> None:
        self._prev_rx_valid = False
        self._prev_config_valid = False

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        self._phantom_update()
        return super().raw_dr_scan(bits, width, chain=chain)

    def raw_dr_scan_batch(
        self, scans: list[tuple[int, int]], *, chain: int | None = None
    ) -> list[int]:
        self._phantom_update()
        return [
            FakeUartTransport.raw_dr_scan(self, bits, width, chain=chain)
            for bits, width in scans
        ]


class EjtagUartForeignUpdateTests(unittest.TestCase):
    """A result is read in the same batch as the scan that produced it."""

    def _make_ctrl(self) -> tuple[EjtagUartController, PhantomUartTransport]:
        t = PhantomUartTransport()
        ctrl = EjtagUartController(t, chain=4)
        ctrl.connect()
        return ctrl, t

    def test_fake_loses_a_pop_split_across_calls(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"Z")
        ctrl._scan(cmd=CMD_RX_POP)
        status, _, _ = ctrl._scan(cmd=CMD_NOP)
        self.assertFalse(status & 0x10)
        self.assertEqual(t.rx_buf, b"")

    def test_connect_reads_identity(self):
        ctrl, _ = self._make_ctrl()
        self.assertEqual(ctrl.attach()["version"], _VERSION)

    def test_recv_count(self):
        ctrl, t = self._make_ctrl()
        payload = bytes(range(200))
        t.rx_buf.extend(payload)
        self.assertEqual(ctrl.recv(count=len(payload), timeout=0.05), payload)

    def test_recv_all_available(self):
        ctrl, t = self._make_ctrl()
        payload = bytes(range(32, 127)) * 2
        t.rx_buf.extend(payload)
        self.assertEqual(ctrl.recv(timeout=0.05), payload)

    def test_recv_count_leaves_the_rest(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"abcdef")
        self.assertEqual(ctrl.recv(count=4, timeout=0.05), b"abcd")
        self.assertEqual(t.rx_buf, b"ef")

    def test_recv_line(self):
        ctrl, t = self._make_ctrl()
        t.rx_buf.extend(b"KV260\nnext")
        self.assertEqual(ctrl.recv_line(timeout=0.05), "KV260\n")
        self.assertEqual(t.rx_buf, b"next")


if __name__ == "__main__":
    unittest.main()
