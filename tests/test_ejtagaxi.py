# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import unittest
from typing import List

from fcapz.ejtagaxi import (
    AXI_ST_COLLECTING,
    AXI_ST_OWED,
    AXI_ST_R_DRAIN,
    AXI_ST_WE_BUSY,
    AXI_ST_WE_DETACHED,
    AXIError,
    CMD_BURST_RDATA,
    CMD_BURST_RSTART,
    CMD_BURST_SETUP,
    CMD_BURST_WDATA,
    CMD_CONFIG,
    CMD_NOP,
    CMD_READ,
    CMD_READ_INC,
    CMD_RESET,
    CMD_SET_ADDR,
    CMD_WRITE,
    CMD_WRITE_INC,
    DR_WIDTH,
    EjtagAxiController,
    _BRIDGE_ID,
    _LEGACY_BRIDGE_ID,
)
from fcapz.transport import Transport


# AXI response codes
RESP_OKAY   = 0b00
RESP_SLVERR = 0b10


class FakeBridgeTransport(Transport):
    """Simulates the 72-bit pipelined DR protocol used by fcapz_ejtagaxi."""

    # Config register map (read via CMD_CONFIG)
    _CONFIG_REGS = {
        0x0000: (0x01 << 24) | (0x02 << 16) | _BRIDGE_ID,  # VERSION
        # features: addr_w=32, data_w=32, fifo_depth=16 (encoded as 15 in [23:16])
        0x002C: (0x0F << 16) | 0x2020,
    }

    def __init__(self, *, stale_config_id_reads: int = 0):
        self.regs: list[int] = [0] * 16
        self.auto_inc_addr: int = 0
        self.prev_valid: bool = False
        self.prev_rdata: int = 0
        self.prev_resp: int = RESP_OKAY
        self.error_sticky: bool = False
        self.error_addr: int = 0xFFFFFFFC
        self.fifo: list[int] = []
        self.burst_config: dict = {}
        self.busy_count: int = 0
        self.fifo_stall_count: int = 0
        self._active_chain: int = 1
        self.connect_chain: int | None = None
        self.ready_probe_addr: int | None = 0x0000
        self.ready_probe_timeout: float = 0.1
        self.connect_ready_probe_addr: int | None = None
        self._config_regs: dict[int, int] = dict(self._CONFIG_REGS)
        self.stale_config_id_reads = stale_config_id_reads
        self._last_cmd: int = CMD_NOP  # track last command for FIFO priming
        self.scan_log: list[int] = []

    # --- Transport ABC implementation ---

    def connect(self) -> None:
        self.connect_chain = self._active_chain
        self.connect_ready_probe_addr = self.ready_probe_addr
        pass

    def close(self) -> None:
        pass

    def read_reg(self, addr: int) -> int:
        raise NotImplementedError("not used by bridge")

    def write_reg(self, addr: int, value: int) -> None:
        raise NotImplementedError("not used by bridge")

    def read_block(self, addr: int, words: int) -> List[int]:
        raise NotImplementedError("not used by bridge")

    def select_chain(self, chain: int) -> None:
        self._active_chain = chain

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        assert width == DR_WIDTH

        # Decode shift-in
        addr    = bits & 0xFFFFFFFF
        payload = (bits >> 32) & 0xFFFFFFFF
        wstrb   = (bits >> 64) & 0xF
        cmd     = (bits >> 68) & 0xF
        self.scan_log.append(cmd)

        # All commands are pipelined — build output from *previous* result,
        # then execute current command.
        #
        # BURST_RDATA pipeline: the first BURST_RDATA after BURST_RSTART
        # is a priming scan (last_cmd != BURST_RDATA), so no FIFO pop.
        # Subsequent BURST_RDATA scans pop the FIFO.

        status = 0
        if self.busy_count > 0:
            self.busy_count -= 1
            status |= 0x2  # BUSY
        else:
            if self.prev_valid:
                status |= 0x1  # PREV_VALID
        if self.error_sticky:
            status |= 0x4  # ERROR
        if self.fifo:
            status |= 0x8  # FIFO_NOTEMPTY

        out = self._encode_out(self.prev_rdata, 0, self.prev_resp, status)

        # Execute current command (always accepted by bridge).
        # For NOP during busy: skip exec to preserve prev_valid from
        # the real command that is still being processed.
        if cmd != CMD_NOP or not (status & 0x2):
            self._exec(cmd, addr, payload, wstrb)

        self._last_cmd = cmd
        return out

    # --- Internals ---

    def _encode_out(self, rdata: int, info: int, resp: int, status: int) -> int:
        return (
            (rdata & 0xFFFFFFFF)
            | ((info & 0xFFFFFFFF) << 32)
            | ((resp & 0x3) << 64)
            | ((status & 0xF) << 68)
        )

    def _addr_to_idx(self, addr: int) -> int:
        return (addr >> 2) & 0xF

    def _is_error_addr(self, addr: int) -> bool:
        return (addr & 0xFFFFFFFF) == (self.error_addr & 0xFFFFFFFF)

    def _exec(self, cmd: int, addr: int, payload: int, wstrb: int) -> None:
        if cmd == CMD_NOP:
            # After returning previous result, clear prev_valid
            self.prev_valid = False

        elif cmd == CMD_WRITE:
            if self._is_error_addr(addr):
                self.error_sticky = True
                self.prev_resp = RESP_SLVERR
            else:
                idx = self._addr_to_idx(addr)
                self.regs[idx] = payload & 0xFFFFFFFF
                self.prev_resp = RESP_OKAY
            self.prev_valid = True
            self.prev_rdata = 0

        elif cmd == CMD_READ:
            if self._is_error_addr(addr):
                self.error_sticky = True
                self.prev_resp = RESP_SLVERR
                self.prev_rdata = 0xDEADDEAD
            else:
                idx = self._addr_to_idx(addr)
                self.prev_rdata = self.regs[idx]
                self.prev_resp = RESP_OKAY
            self.prev_valid = True

        elif cmd == CMD_WRITE_INC:
            a = self.auto_inc_addr
            if self._is_error_addr(a):
                self.error_sticky = True
                self.prev_resp = RESP_SLVERR
            else:
                idx = self._addr_to_idx(a)
                self.regs[idx] = payload & 0xFFFFFFFF
                self.prev_resp = RESP_OKAY
            self.auto_inc_addr = (a + 4) & 0xFFFFFFFF
            self.prev_valid = True
            self.prev_rdata = 0

        elif cmd == CMD_READ_INC:
            a = self.auto_inc_addr
            if self._is_error_addr(a):
                self.error_sticky = True
                self.prev_resp = RESP_SLVERR
                self.prev_rdata = 0xDEADDEAD
            else:
                idx = self._addr_to_idx(a)
                self.prev_rdata = self.regs[idx]
                self.prev_resp = RESP_OKAY
            self.auto_inc_addr = (a + 4) & 0xFFFFFFFF
            self.prev_valid = True

        elif cmd == CMD_SET_ADDR:
            self.auto_inc_addr = addr & 0xFFFFFFFF
            self.prev_valid = False

        elif cmd == CMD_CONFIG:
            # Return config register value; pipelined so sets prev_rdata
            if addr == 0x0000 and self.stale_config_id_reads > 0:
                self.stale_config_id_reads -= 1
                self.prev_rdata = 0
            else:
                self.prev_rdata = self._config_regs.get(addr, 0)
            self.prev_valid = True
            self.prev_resp = RESP_OKAY

        elif cmd == CMD_BURST_SETUP:
            burst_len = payload & 0xFF
            size = (payload >> 8) & 0x7
            burst = (payload >> 12) & 0x3
            self.burst_config = {
                "addr": addr,
                "len": burst_len,
                "size": size,
                "burst": burst,
            }
            self.prev_valid = True
            self.prev_rdata = 0
            self.prev_resp = RESP_OKAY

        elif cmd == CMD_BURST_RSTART:
            cfg = self.burst_config
            base = cfg.get("addr", 0)
            count = cfg.get("len", 0) + 1
            # As the RTL: only CMD_RESET empties the FIFO.
            for i in range(count):
                a = base + i * 4
                idx = self._addr_to_idx(a)
                self.fifo.append(self.regs[idx])
            self.prev_valid = True
            self.prev_rdata = 0
            self.prev_resp = RESP_OKAY

        elif cmd == CMD_BURST_RDATA:
            if self.fifo_stall_count > 0:
                self.fifo_stall_count -= 1
                self.prev_valid = False
                self.prev_rdata = 0
                return
            # FIFO read pipeline: only pop if last_cmd was BURST_RDATA
            # (primed). First BURST_RDATA after anything else is a prime.
            if self._last_cmd == CMD_BURST_RDATA:
                if self.fifo:
                    self.prev_rdata = self.fifo.pop(0)
                    self.prev_valid = True
                    self.prev_resp = RESP_OKAY
                else:
                    self.prev_valid = False
                    self.prev_rdata = 0
            else:
                # Priming scan — no pop, just mark valid for status
                self.prev_valid = False
                self.prev_rdata = 0

        elif cmd == CMD_BURST_WDATA:
            cfg = self.burst_config
            base = cfg.get("addr", 0)
            beat = cfg.get("_wbeat", 0)
            a = base + beat * 4
            if self._is_error_addr(a):
                self.error_sticky = True
                self.prev_resp = RESP_SLVERR
            else:
                idx = self._addr_to_idx(a)
                self.regs[idx] = payload & 0xFFFFFFFF
                self.prev_resp = RESP_OKAY
            cfg["_wbeat"] = beat + 1
            self.prev_valid = True
            self.prev_rdata = 0

        elif cmd == CMD_RESET:
            self.error_sticky = False
            self.fifo = []
            self.prev_valid = False
            self.prev_rdata = 0
            self.prev_resp = RESP_OKAY

    # --- Helper for fifo stall ---
    # Override raw_dr_scan to handle fifo stall at the output level
    # (fifo_stall_count is handled inside _exec for BURST_RDATA)


class BatchOnlyBridgeTransport(FakeBridgeTransport):
    """Simulate hardware where isolated USER4 scans return zeros.

    This matches the Arty/hw_server behavior we observed on chain 4:
    a single raw USER4 DR scan comes back as all zeros, but the same scans
    work correctly when kept inside one batched raw_dr_scan_batch sequence.
    """

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        assert width == DR_WIDTH
        cmd = (bits >> 68) & 0xF
        self.scan_log.append(cmd)
        return 0

    def raw_dr_scan_batch(
        self, scans: list[tuple[int, int]], *, chain: int | None = None
    ) -> list[int]:
        out: list[int] = []
        for bits, width in scans:
            out.append(FakeBridgeTransport.raw_dr_scan(self, bits, width, chain=chain))
        return out


class _CutShort(FakeBridgeTransport):
    """Raises *cut* once the bridge has taken a batch's commands, before the
    polls that would collect the answers.  As the RTL, it then shows the
    uncollected responses first, from the second scan of the next batch on."""

    cut: type[BaseException] | None = None
    cut_before = False  # raise before the first scan instead

    def __init__(self) -> None:
        super().__init__()
        self.stale: list[int] = []

    def raw_dr_scan_batch(
        self, scans: list[tuple[int, int]], *, chain: int | None = None
    ) -> list[int]:
        cut, self.cut = self.cut, None
        if cut is not None and self.cut_before:
            raise cut
        out: list[int] = []
        for idx, (bits, width) in enumerate(scans):
            cmd = (bits >> 68) & 0xF
            if cut is not None and cmd in (CMD_NOP, CMD_BURST_RDATA):
                raise cut
            if cmd == CMD_RESET:
                self.stale.clear()
            word = self.raw_dr_scan(bits, width, chain=chain)
            if cut is not None and cmd in (CMD_READ, CMD_READ_INC):
                self.stale.append(self.prev_rdata)
            elif self.stale and idx:
                word = self._encode_out(self.stale.pop(0), 0, RESP_OKAY, 0x1)
            out.append(word)
        return out


class _LateBurstResponse(FakeBridgeTransport):
    """A slow slave: the burst's response is not ready on the scan after
    RSTART, so it comes after the last word, carrying *late_resp*."""

    def __init__(self, late_resp: int):
        super().__init__()
        self.late_resp = late_resp
        self.owed = False

    def _exec(self, cmd: int, addr: int, payload: int, wstrb: int) -> None:
        if cmd == CMD_BURST_RSTART:
            super()._exec(cmd, addr, payload, wstrb)
            self.prev_valid = False  # no response yet
            self.owed = True
            return
        if (cmd == CMD_BURST_RDATA and self.owed and not self.fifo
                and self._last_cmd == CMD_BURST_RDATA):
            self.owed = False
            self.prev_valid = True
            self.prev_rdata = 0
            self.prev_resp = self.late_resp
            if self.late_resp != RESP_OKAY:
                self.error_sticky = True
            return
        super()._exec(cmd, addr, payload, wstrb)


class EjtagAxiTests(unittest.TestCase):

    def _make_ctrl(
        self, transport: FakeBridgeTransport | None = None
    ) -> tuple[EjtagAxiController, FakeBridgeTransport]:
        t = transport or FakeBridgeTransport()
        ctrl = EjtagAxiController(t, chain=4)
        ctrl.connect()
        return ctrl, t

    def test_attach_switches_chain_under_the_transaction_lock(self):
        class _LockChecked(FakeBridgeTransport):
            def select_chain(self, chain):
                if not self.transaction_lock()._is_owned():
                    raise AssertionError("chain switched without the transaction lock")
                super().select_chain(chain)

        t = _LockChecked()
        EjtagAxiController(t, chain=4).attach()

    def test_connect_reads_bridge_id(self):
        ctrl, t = self._make_ctrl()
        # connect() already called by _make_ctrl — call again to check return
        t2 = FakeBridgeTransport()
        ctrl2 = EjtagAxiController(t2, chain=4)
        info = ctrl2.connect()
        self.assertEqual(info["bridge_id"], _BRIDGE_ID)
        self.assertEqual(info["core_id"], _BRIDGE_ID)
        self.assertFalse(info["legacy_id"])
        self.assertIsNone(info["legacy_raw_id"])
        self.assertEqual(info["version_major"], 1)
        self.assertEqual(info["version_minor"], 2)
        self.assertEqual(info["addr_w"], 0x20)
        self.assertEqual(info["data_w"], 0x20)

    def test_connect_primes_bridge_with_reset(self):
        t = FakeBridgeTransport()
        ctrl = EjtagAxiController(t, chain=4)
        ctrl.connect()
        self.assertGreaterEqual(len(t.scan_log), 6)
        self.assertEqual(t.scan_log[:4], [CMD_CONFIG, CMD_CONFIG, CMD_CONFIG, CMD_NOP])
        self.assertEqual(t.scan_log[4], CMD_RESET)
        self.assertEqual(t.scan_log[5], CMD_NOP)

    def test_connect_accepts_legacy_bridge_id_with_warning(self):
        t = FakeBridgeTransport()
        t._config_regs[0x0000] = _LEGACY_BRIDGE_ID
        t._config_regs[0x0004] = 0x0001_0002
        ctrl = EjtagAxiController(t, chain=4)
        with self.assertWarnsRegex(RuntimeWarning, "legacy BRIDGE_ID"):
            info = ctrl.connect()
        self.assertEqual(info["bridge_id"], _BRIDGE_ID)
        self.assertEqual(info["core_id"], _BRIDGE_ID)
        self.assertTrue(info["legacy_id"])
        self.assertEqual(info["legacy_raw_id"], _LEGACY_BRIDGE_ID)
        self.assertEqual(info["version_major"], 1)
        self.assertEqual(info["version_minor"], 2)

    def test_connect_bad_id_raises(self):
        t = FakeBridgeTransport()
        t._config_regs[0x0000] = 0xDEADBEEF
        ctrl = EjtagAxiController(t, chain=4)
        with self.assertRaises(RuntimeError):
            ctrl.connect()

    def test_axi_write_single(self):
        ctrl, t = self._make_ctrl()
        ctrl.axi_write(0x0008, 0xCAFEBABE)
        self.assertEqual(t.regs[2], 0xCAFEBABE)

    def test_axi_read_single(self):
        ctrl, t = self._make_ctrl()
        t.regs[3] = 0x12345678
        val = ctrl.axi_read(0x000C)
        self.assertEqual(val, 0x12345678)

    def test_write_read_roundtrip(self):
        ctrl, t = self._make_ctrl()
        ctrl.axi_write(0x0010, 0xA5A5A5A5)
        val = ctrl.axi_read(0x0010)
        self.assertEqual(val, 0xA5A5A5A5)

    def test_write_block(self):
        ctrl, t = self._make_ctrl()
        data = [0x100 + i for i in range(8)]
        ctrl.write_block(0x0000, data)
        for i in range(8):
            self.assertEqual(t.regs[i], 0x100 + i)

    def test_read_block(self):
        ctrl, t = self._make_ctrl()
        for i in range(8):
            t.regs[i] = 0x200 + i
        result = ctrl.read_block(0x0000, 8)
        self.assertEqual(result, [0x200 + i for i in range(8)])

    def test_burst_write(self):
        ctrl, t = self._make_ctrl()
        data = [0xAA00 + i for i in range(4)]
        ctrl.burst_write(0x0000, data)
        for i in range(4):
            self.assertEqual(t.regs[i], 0xAA00 + i)

    def test_burst_read(self):
        ctrl, t = self._make_ctrl()
        for i in range(4):
            t.regs[i] = 0xBB00 + i
        result = ctrl.burst_read(0x0000, 4)
        self.assertEqual(result, [0xBB00 + i for i in range(4)])

    def test_burst_read_raises_an_error_that_comes_after_the_words(self):
        # BUG-309/BUG-325: the first non-OKAY RRESP arrives after the last
        # word when the burst outlasts the RSTART scan; burst_read must wait
        # for it rather than return and leave it to the next command.
        ctrl, t = self._make_ctrl(_LateBurstResponse(RESP_SLVERR))
        with self.assertRaises(AXIError):
            ctrl.burst_read(0x0000, 4)

    def test_burst_read_with_a_late_okay_response_returns_the_words(self):
        ctrl, t = self._make_ctrl(_LateBurstResponse(RESP_OKAY))
        for i in range(4):
            t.regs[i] = 0xCC00 + i
        self.assertEqual(ctrl.burst_read(0x0000, 4), [0xCC00 + i for i in range(4)])
        self.assertFalse(t.owed)
        self.assertEqual(ctrl.axi_read(0x0004), 0xCC01)

    def test_a_command_cut_short_leaves_nothing_for_the_next_one(self):
        reads = {
            "axi_read": (lambda c, a: [c.axi_read(a)], 1),
            "read_block": (lambda c, a: c.read_block(a, 4), 4),
            "burst_read": (lambda c, a: c.burst_read(a, 4), 4),
        }
        for error in (KeyboardInterrupt, RuntimeError):
            for cut, (first, _) in reads.items():
                for then, (second, words) in reads.items():
                    with self.subTest(error=error.__name__, cut=cut, then=then):
                        ctrl, t = self._make_ctrl(_CutShort())
                        t.regs[:8] = [0xAAAA_0000 + i for i in range(4)] + [
                            0xBBBB_0000 + i for i in range(4)
                        ]
                        t.cut = error
                        with self.assertRaises(error):
                            first(ctrl, 0x00)
                        self.assertEqual(
                            second(ctrl, 0x10), [0xBBBB_0000 + i for i in range(words)]
                        )
                        # Recovered once, not before every later command.
                        t.scan_log.clear()
                        second(ctrl, 0x10)
                        self.assertNotIn(CMD_RESET, t.scan_log)

    def test_a_recovery_cut_short_is_done_again(self):
        ctrl, t = self._make_ctrl(_CutShort())
        t.regs[:2] = [0xAAAA_0000, 0xBBBB_0000]
        t.cut = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            ctrl.axi_read(0x0)
        t.cut, t.cut_before = KeyboardInterrupt, True
        with self.assertRaises(KeyboardInterrupt):  # in the recovery
            ctrl.axi_read(0x4)
        t.cut_before = False
        self.assertEqual(ctrl.axi_read(0x4), 0xBBBB_0000)

    def test_a_bridge_that_stays_busy_fails_the_recovery_and_not_silently(self):
        ctrl, t = self._make_ctrl(_CutShort())
        ctrl._RECOVER_S = 0.0
        t.cut = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            ctrl.axi_read(0x0)
        t.busy_count = 1000
        with self.assertRaisesRegex(AXIError, "still busy"):
            ctrl.axi_read(0x4)
        t.busy_count = 20  # longer than one round of polls
        t.regs[1] = 0x1234
        ctrl._RECOVER_S = 1.0
        self.assertEqual(ctrl.axi_read(0x4), 0x1234)

    def test_axi_status_after_a_failure_sends_no_reset(self):
        # A RESET changes what the status shows, such as a burst being collected.
        ctrl, t = self._make_ctrl(_CutShort())
        ctrl._safe_writes = True
        t._config_regs[0x0030] = AXI_ST_COLLECTING
        t.regs[:2] = [0xAAAA_0000, 0xBBBB_0000]
        t.cut = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            ctrl.axi_read(0x0)
        t.stale.clear()  # a CONFIG scan does not show it
        t.scan_log.clear()
        self.assertTrue(ctrl.axi_status()["collecting"])
        self.assertNotIn(CMD_RESET, t.scan_log)
        self.assertEqual(ctrl.axi_read(0x4), 0xBBBB_0000)
        self.assertIn(CMD_RESET, t.scan_log)  # still owed to the next access

    def test_commands_that_succeed_send_no_reset(self):
        ctrl, t = self._make_ctrl()
        ctrl._safe_writes = True
        t.scan_log.clear()
        for command in (
            lambda: ctrl.axi_status(),
            lambda: ctrl.axi_write(0x0, 1),
            lambda: ctrl.axi_read(0x0),
            lambda: ctrl.write_block(0x0, [1, 2]),
            lambda: ctrl.read_block(0x0, 2),
            lambda: ctrl.burst_write(0x0, [1, 2]),
            lambda: ctrl.burst_read(0x0, 2),
            lambda: ctrl.burst_write_range(0x0, [1] * 20),
            lambda: ctrl.burst_read_range(0x0, 20),
            lambda: ctrl.axi_status(),
        ):
            command()
        ctrl.axi_read(0x0)
        self.assertNotIn(CMD_RESET, t.scan_log)

    def test_a_refused_argument_does_not_reset_the_bridge(self):
        ctrl, t = self._make_ctrl()
        with self.assertRaises(ValueError):
            ctrl.burst_read(0x0, 0)
        t.scan_log.clear()
        ctrl.axi_read(0x0)
        self.assertNotIn(CMD_RESET, t.scan_log)

    def test_burst_chunks_respect_fifo_depth_and_4k(self):
        ctrl, _ = self._make_ctrl()  # FIFO_DEPTH=16
        self.assertEqual(
            ctrl._burst_chunks(0x0000, 40), [(0, 0x0, 16), (16, 0x40, 16), (32, 0x80, 8)]
        )
        # 0xFF8: two words left before the 4 KiB boundary.
        self.assertEqual(
            ctrl._burst_chunks(0x0FF8, 5), [(0, 0x0FF8, 2), (2, 0x1000, 3)]
        )
        ctrl._fifo_depth = 512  # the AXI4 256-beat limit still applies
        self.assertEqual(
            [n for _, _, n in ctrl._burst_chunks(0x0000, 600)], [256, 256, 88]
        )

    def test_burst_range_read_and_write(self):
        class _BigMemory(FakeBridgeTransport):  # 64 words, no wrap at 16
            def __init__(self):
                super().__init__()
                self.regs = [0] * 64

            def _addr_to_idx(self, addr):
                return (addr >> 2) & 0x3F

        ctrl, t = self._make_ctrl(_BigMemory())
        data = [0xC000 + i for i in range(40)]
        calls = []
        real = ctrl.burst_write
        ctrl.burst_write = lambda a, d, wstrb=0xF: (calls.append((a, len(d))), real(a, d, wstrb))
        ctrl.burst_write_range(0x0000, data)
        self.assertEqual(calls, [(0x0, 16), (0x40, 16), (0x80, 8)])
        self.assertEqual([t.regs[i] for i in range(40)], data)
        self.assertEqual(ctrl.burst_read_range(0x0000, 40), data)
        with self.assertRaises(ValueError):
            ctrl.burst_read_range(0x0000, 0)
        with self.assertRaises(ValueError):
            ctrl.burst_write_range(0x0000, [])

    def test_burst_range_rejects_unaligned_and_wrapping(self):
        ctrl, t = self._make_ctrl()
        with self.assertRaises(ValueError):
            ctrl.burst_read_range(0x0001, 4)
        with self.assertRaises(ValueError):
            ctrl.burst_write_range(0xFFFF_FFFC, [1, 2])
        with self.assertRaises(ValueError):
            ctrl.burst_read_range(-4, 1)
        # The last word of the address space is fine.
        self.assertEqual(ctrl._burst_chunks(0xFFFF_FFFC, 1), [(0, 0xFFFF_FFFC, 1)])

    def test_connect_caches_fifo_depth(self):
        ctrl, _ = self._make_ctrl()
        self.assertEqual(ctrl._fifo_depth, 16)

    def test_burst_read_rejects_count_exceeding_fifo_depth(self):
        ctrl, _ = self._make_ctrl()
        with self.assertRaisesRegex(ValueError, "FIFO_DEPTH"):
            ctrl.burst_read(0x0000, 17)  # FIFO_DEPTH=16

    def test_burst_read_rejects_count_exceeding_axi_max(self):
        ctrl, _ = self._make_ctrl()
        # Even if we patch fifo_depth, AXI4 max is 256 — but the FIFO check
        # fires first.  Patch fifo_depth high to test the AXI4 check.
        ctrl._fifo_depth = 512
        with self.assertRaisesRegex(ValueError, "AXI4 max burst"):
            ctrl.burst_read(0x0000, 257)

    def test_burst_read_rejects_zero_count(self):
        ctrl, _ = self._make_ctrl()
        with self.assertRaisesRegex(ValueError, "count must be > 0"):
            ctrl.burst_read(0x0000, 0)

    def test_burst_write_rejects_empty_data(self):
        ctrl, _ = self._make_ctrl()
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            ctrl.burst_write(0x0000, [])

    def test_burst_write_rejects_count_exceeding_fifo_depth(self):
        ctrl, _ = self._make_ctrl()
        with self.assertRaisesRegex(ValueError, "FIFO_DEPTH"):
            ctrl.burst_write(0x0000, [0] * 17)

    def test_single_bursts_reject_4k_crossing(self):
        ctrl, t = self._make_ctrl()
        with self.assertRaisesRegex(ValueError, "4 KiB"):
            ctrl.burst_write(0x0FF8, [1, 2, 3])
        with self.assertRaisesRegex(ValueError, "4 KiB"):
            ctrl.burst_read(0x1FFC, 2)
        self.assertNotIn(CMD_BURST_SETUP, t.scan_log[5:])  # nothing sent
        # Ending exactly on the boundary is legal.
        ctrl.burst_write(0x0FF8, [1, 2])
        self.assertEqual(ctrl.burst_read(0x0FF8, 2), [1, 2])

    def test_safe_writes_feature_and_axi_status(self):
        ctrl, _ = self._make_ctrl()
        self.assertFalse(ctrl.has_safe_writes)
        with self.assertRaisesRegex(RuntimeError, "FEATURES\\[25\\]"):
            ctrl.axi_status()

        t = FakeBridgeTransport()
        t._config_regs[0x002C] |= 1 << 25
        t._config_regs[0x0030] = (AXI_ST_WE_BUSY | AXI_ST_WE_DETACHED | AXI_ST_R_DRAIN
                                  | AXI_ST_OWED)
        ctrl, _ = self._make_ctrl(t)
        self.assertTrue(ctrl.has_safe_writes)
        st = ctrl.axi_status()
        self.assertEqual(st["raw"], 0x2B)
        self.assertTrue(st["write_busy"] and st["write_detached"] and st["r_drain"])
        self.assertFalse(st["ar_held"] or st["collecting"] or st["idle"])
        t._config_regs[0x0030] = AXI_ST_COLLECTING
        self.assertTrue(ctrl.axi_status()["idle"])
        # Mid hand-over the per-flag bits may all read 0; bit 5 decides.
        t._config_regs[0x0030] = AXI_ST_OWED
        self.assertFalse(ctrl.axi_status()["idle"])

    def test_error_raises_axi_error(self):
        ctrl, t = self._make_ctrl()
        with self.assertRaises(AXIError):
            ctrl.axi_write(t.error_addr, 0x1234)

    def test_read_error_raises(self):
        ctrl, t = self._make_ctrl()
        with self.assertRaises(AXIError):
            ctrl.axi_read(t.error_addr)

    def test_the_bridge_is_usable_after_an_error_response(self):
        # The bridge's error flag is sticky until CMD_RESET; left set, every
        # later command reported the old error (with resp=0) until a reconnect.
        for name, fail in (
            ("write", lambda c, t: c.axi_write(t.error_addr, 0x1234)),
            ("read", lambda c, t: c.axi_read(t.error_addr)),
        ):
            with self.subTest(name):
                ctrl, t = self._make_ctrl()
                ctrl.axi_write(0x0004, 0xBEEF)
                with self.assertRaises(AXIError):
                    fail(ctrl, t)
                self.assertFalse(t.error_sticky)
                self.assertEqual(ctrl.axi_read(0x0004), 0xBEEF)

    def test_busy_retries_then_succeeds(self):
        ctrl, t = self._make_ctrl()
        t.busy_count = 3
        ctrl.axi_write(0x0004, 0xDEAD)
        self.assertEqual(t.regs[1], 0xDEAD)

    def test_busy_exceeded_raises(self):
        ctrl, t = self._make_ctrl()
        t.busy_count = 20  # > MAX_BUSY_RETRIES (16)
        with self.assertRaises(AXIError) as cm:
            ctrl.axi_write(0x0004, 0x1111)
        self.assertIn("busy", str(cm.exception).lower())

    def test_fifo_stall_retries(self):
        ctrl, t = self._make_ctrl()
        for i in range(4):
            t.regs[i] = 0xCC00 + i
        t.fifo_stall_count = 2
        result = ctrl.burst_read(0x0000, 4)
        self.assertEqual(result, [0xCC00 + i for i in range(4)])

    def test_reset_clears_error(self):
        ctrl, t = self._make_ctrl()
        # Trigger error
        t.error_sticky = True
        # close() sends CMD_RESET
        ctrl.close()
        self.assertFalse(t.error_sticky)

    def test_chain_selection(self):
        t = FakeBridgeTransport()
        ctrl = EjtagAxiController(t, chain=4)
        ctrl.connect()
        self.assertEqual(t._active_chain, 4)
        self.assertEqual(t.connect_chain, 4)
        self.assertIsNone(t.connect_ready_probe_addr)
        self.assertEqual(t.ready_probe_addr, 0x0000)

    def test_connect_retries_until_bridge_id_is_ready(self):
        t = FakeBridgeTransport(stale_config_id_reads=2)
        ctrl = EjtagAxiController(t, chain=4)
        info = ctrl.connect()
        self.assertEqual(info["bridge_id"], _BRIDGE_ID)
        self.assertEqual(t.stale_config_id_reads, 0)

    def test_connect_recovers_a_bridge_left_mid_stream(self):
        """A session that dropped mid-stream sent no RESET; the bridge
        answers the first identity scan with stream slots, and that scan's
        TDI ones abort the stream (RTL: like CMD_RESET).  Connect must ask
        again, even with the deadline used up.  Seen on the Arty over
        OpenOCD after a stream read timed out."""

        class _StuckStreaming(FakeBridgeTransport):
            stuck = True

            def _exec(self, cmd, addr, payload, wstrb):
                if self.stuck:
                    if cmd or addr or payload or wstrb:
                        self.stuck = False  # TDI ones: the stream aborts
                    self.prev_rdata = 0
                    self.prev_valid = True
                    return
                super()._exec(cmd, addr, payload, wstrb)

        t = _StuckStreaming()
        t.ready_probe_timeout = 0.0  # used up, as behind a long scan
        info = EjtagAxiController(t, chain=4).connect()
        self.assertEqual(info["bridge_id"], _BRIDGE_ID)
        # Recovered by the re-read alone: no RESET before the identity.
        self.assertEqual(
            t.scan_log[:8], [CMD_CONFIG, CMD_CONFIG, CMD_CONFIG, CMD_NOP] * 2
        )

    def test_connect_sends_no_reset_to_a_core_that_is_not_a_bridge(self):
        """Another core on the chain (an EJTAG-UART, also chain 4 by
        default) takes a 72-bit RESET frame as its own CMD_RESET and
        flushes its FIFOs: a failed probe must not send one."""
        t = FakeBridgeTransport(stale_config_id_reads=100)
        t.ready_probe_timeout = 0.0
        with self.assertRaises(RuntimeError):
            EjtagAxiController(t, chain=4).connect()
        self.assertNotIn(CMD_RESET, t.scan_log)

    def test_connect_timeout_with_stale_bridge_id_raises(self):
        t = FakeBridgeTransport(stale_config_id_reads=100)
        t.ready_probe_timeout = 0.0
        ctrl = EjtagAxiController(t, chain=4)
        with self.assertRaisesRegex(RuntimeError, r"Bad EJTAG-AXI VERSION\[15:0\]: 0x0000"):
            ctrl.connect()

    def test_batch_only_transport_still_connects_and_moves_data(self):
        ctrl, t = self._make_ctrl(BatchOnlyBridgeTransport())
        ctrl.axi_write(0x0000, 0xCAFEBABE)
        self.assertEqual(ctrl.axi_read(0x0000), 0xCAFEBABE)
        ctrl.write_block(0x0004, [0x11, 0x22, 0x33, 0x44])
        self.assertEqual(ctrl.read_block(0x0004, 4), [0x11, 0x22, 0x33, 0x44])


if __name__ == "__main__":
    unittest.main()
