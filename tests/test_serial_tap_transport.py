# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Unit tests for SerialTapTransport (UART virtual-JTAG TAP).

The fake port below emulates ``rtl/fcapz_uart_tap.v`` closely enough to
exercise the host framing: identity probe, DR scan payload packing, and the
two-scan read shape that ``jtag_reg_iface`` imposes.  The RTL side of the same
protocol is covered by ``tb/fcapz_uart_tap_tb.sv``.
"""

from __future__ import annotations

import sys
import types
from unittest import mock

import pytest

from fcapz.transport import (
    BurstExpectation,
    BurstIntegrityError,
    BurstUnavailableError,
    DataWindowError,
    SerialTapTransport,
    TapBridgeTransport,
    list_serial_ports,
)

ADDR_SAMPLE_W = TapBridgeTransport.ADDR_SAMPLE_W
ADDR_BURST_PTR = TapBridgeTransport.ADDR_BURST_PTR
ADDR_DATA_BASE = TapBridgeTransport.ADDR_DATA_BASE


class FakeTapPort:
    """Minimal stand-in for ``serial.Serial`` speaking the bridge protocol."""

    def __init__(self, *, num_chains=4, max_dr_bits=256, magic=b"FCZU",
                 version=2, extra=0, burst_chain=2):
        self.num_chains = num_chains
        self.burst_chain = burst_chain
        self.max_dr_bits = max_dr_bits
        self.magic = magic
        self.version = version
        self.extra = extra

        self._rx = bytearray()      # bytes the host has written
        self._tx = bytearray()      # bytes waiting to be read back
        self.closed = False

        # Modelled register file behind jtag_reg_iface.
        self.mem: dict[int, int] = {ADDR_SAMPLE_W: 8}
        self._cur_addr = 0
        self._sr = 0
        self.idle_calls: list[int] = []
        self.scans: list[tuple[int, int]] = []   # (chain, width)

        # Modelled burst chain behind jtag_burst_read: capture RAM plus the
        # queue of wide scan values a BURST_PTR write leaves behind.
        self.samples: list[int] = []
        self.timestamps: list[int] = []
        self.timestamp_width = 32
        self._burst_queue: list[int] = []
        self._armed: list[int] = []
        self._start, self._start_seen = 0, 0     # start toggle, engine's copy
        self._burst_sr = 0                        # burst chain shift register
        self.breads: list[tuple[int, int, int]] = []   # (chain, width, count)

    # -- serial.Serial surface ---------------------------------------------
    def write(self, data):
        self._rx.extend(data)
        self._drain()
        return len(data)

    def read(self, n):
        out = bytes(self._tx[:n])
        del self._tx[:n]
        return out

    @property
    def in_waiting(self):
        return len(self._tx)

    def flush(self):
        pass

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        self._tx.clear()

    def reset_output_buffer(self):
        self._rx.clear()

    # -- protocol ----------------------------------------------------------
    def _reply(self, status, payload=b""):
        self._tx.extend(bytes([0xA5, status]) + payload)

    def _drain(self):
        while self._rx:
            if self._rx[0] != 0x5A:          # hunt for SOF, as the RTL does
                del self._rx[0]
                continue
            if len(self._rx) < 2:
                return
            cmd = self._rx[1]

            if cmd == 0x03:                  # INFO
                del self._rx[:2]
                self._reply(0x00, self.magic
                            + bytes([self.version, self.num_chains])
                            + self.max_dr_bits.to_bytes(2, "little")
                            + bytes([self.extra]))
            elif cmd == 0x02:                # IDLE
                if len(self._rx) < 4:
                    return
                self.idle_calls.append(int.from_bytes(self._rx[2:4], "little"))
                del self._rx[:4]
                self._reply(0x00)
            elif cmd == 0x04:                # BREAD
                if self.version < 2:
                    del self._rx[:2]
                    self._reply(0x01)            # BAD_FRAME on a v1 bridge
                    continue
                if len(self._rx) < 7:
                    return
                chain = self._rx[2]
                width = int.from_bytes(self._rx[3:5], "little")
                count = int.from_bytes(self._rx[5:7], "little")
                del self._rx[:7]
                if width == 0 or width > self.max_dr_bits:
                    self._reply(0x03)
                    continue
                if chain == 0 or chain > self.num_chains:
                    self._reply(0x02)
                    continue
                nb = (width + 7) // 8
                out = bytearray()
                for _ in range(count):
                    self.scans.append((chain, width))
                    out += self._do_scan(chain, width, bytes(nb), nb)
                self.breads.append((chain, width, count))
                self._reply(0x00, bytes(out))
            elif cmd == 0x01:                # SCAN
                if len(self._rx) < 5:
                    return
                chain = self._rx[2]
                width = int.from_bytes(self._rx[3:5], "little")
                if width == 0 or width > self.max_dr_bits:
                    del self._rx[:5]
                    self._reply(0x03)        # BAD_WIDTH, payload not consumed
                    continue
                nb = (width + 7) // 8
                if len(self._rx) < 5 + nb:
                    return
                payload = bytes(self._rx[5:5 + nb])
                del self._rx[:5 + nb]
                if chain == 0 or chain > self.num_chains:
                    self._reply(0x02)        # BAD_CHAIN, payload consumed
                    continue
                self.scans.append((chain, width))
                self._reply(0x00, self._do_scan(chain, width, payload, nb))
            else:
                del self._rx[:2]
                self._reply(0x01)

    def _arm_burst(self, timestamp):
        """Pack the capture RAM into wide scan values, as jtag_burst_read does.

        The priming scan comes first (see _do_scan): staging has not been
        loaded when the host's first wide CAPTURE happens, so the RTL returns
        its shift register as the scan before left it, and the host must
        discard it.
        """
        if timestamp:
            source, elem = self.timestamps, self.timestamp_width
        else:
            source, elem = self.samples, max(1, self.mem.get(ADDR_SAMPLE_W, 8))
        per_scan = max(1, self.max_dr_bits // elem)
        mask = (1 << elem) - 1

        self._start ^= 1
        self._armed = []
        for base in range(0, len(source), per_scan):
            word = 0
            for i, value in enumerate(source[base:base + per_scan]):
                word |= (value & mask) << (i * elem)
            self._armed.append(word)

    def _do_scan(self, chain, width, payload, nb):
        shifted_in = int.from_bytes(payload, "little") & ((1 << width) - 1)
        if chain == self.burst_chain and width == self.max_dr_bits:
            previous, self._burst_sr = self._burst_sr, shifted_in
            if self._start != self._start_seen:
                # The engine compares the toggle only here, in a data-chain
                # capture: two BURST_PTR writes with no scan between cancel
                # out.  This priming capture leaves the shift register as the
                # scan before left it.
                self._start_seen = self._start
                self._burst_queue = list(self._armed)
                return previous.to_bytes(nb, "little")
        if (
            chain == self.burst_chain
            and width == self.max_dr_bits
            and self._burst_queue
        ):
            # Armed: hand back staged capture data.  Unarmed, the burst chain
            # is just a shift register, which is what the raw-scan tests use.
            return self._burst_queue.pop(0).to_bytes(nb, "little")
        if chain != 1 or width != 49:
            # Non-register chains just echo, like a plain shift register.
            return shifted_in.to_bytes(nb, "little")

        # CAPTURE replaces sr[31:0] with the addressed register's value; the
        # scan then shifts that captured word out while the new frame shifts in.
        captured = (self._sr & ~0xFFFFFFFF) | self.mem.get(self._cur_addr, 0)
        self._sr = shifted_in

        # UPDATE latches the new frame.
        rnw = (shifted_in >> 48) & 1
        addr = (shifted_in >> 32) & 0xFFFF
        data = shifted_in & 0xFFFFFFFF
        self._cur_addr = addr
        if rnw:
            self.mem[addr] = data
            if addr == ADDR_BURST_PTR:
                self._arm_burst(bool(data & 0x80000000))

        return (captured & ((1 << width) - 1)).to_bytes(nb, "little")


@pytest.fixture(autouse=True)
def _no_resync_wait(monkeypatch):
    """Resync waits on wall-clock silence; the fake port is silent at once."""
    monkeypatch.setattr(TapBridgeTransport, "RESYNC_QUIET_S", 0.0)


@pytest.fixture
def fake_serial(monkeypatch):
    """Install a fake ``serial`` module whose Serial() returns our port."""
    created = {}

    def _serial_factory(port, baudrate, timeout=None):
        created["port"] = port
        created["baudrate"] = baudrate
        created["timeout"] = timeout
        return created.setdefault("obj", FakeTapPort())

    module = types.ModuleType("serial")
    module.Serial = _serial_factory
    monkeypatch.setitem(sys.modules, "serial", module)
    return created


def _connect(fake_serial, **kwargs):
    t = SerialTapTransport("COM_TEST", **kwargs)
    t.connect()
    return t, fake_serial["obj"]


def test_connect_again_closes_the_open_port_first(fake_serial):
    """A second connect() (two Analyzers sharing the transport) releases the
    port it holds before opening it again; the OS lets only one handle in."""
    t, port = _connect(fake_serial)
    with mock.patch.object(t, "_close", wraps=t._close) as close:
        t.connect()
    close.assert_called_once()
    assert t.proto_version == 2


def test_connect_forgets_the_old_sessions_managers(fake_serial):
    """A new session may reach another image: a chain cached as having no
    manager would otherwise skip slot selection there."""
    t, _ = _connect(fake_serial)
    with mock.patch.object(t, "forget_manager_chains") as forget:
        t.connect()
    forget.assert_called_once()


# -- identity ---------------------------------------------------------------

def test_connect_reads_identity(fake_serial):
    t, _ = _connect(fake_serial)
    assert t.proto_version == 2
    assert t.num_chains == 4
    assert t.max_dr_bits == 256
    assert fake_serial["port"] == "COM_TEST"
    assert fake_serial["baudrate"] == 1_000_000


def test_connect_rejects_wrong_magic(fake_serial):
    fake_serial["obj"] = FakeTapPort(magic=b"XXXX")
    t = SerialTapTransport("COM_TEST")
    with pytest.raises(RuntimeError, match="no fcapz TAP bridge"):
        t.connect()
    # A wrong port is exactly the case that fails here, and on Windows it is an
    # exclusive handle -- holding it would block the user's next attempt.
    assert fake_serial["obj"].closed


def test_connect_rejects_future_protocol(fake_serial):
    fake_serial["obj"] = FakeTapPort(version=99)
    t = SerialTapTransport("COM_TEST")
    with pytest.raises(RuntimeError, match="unsupported fcapz TAP bridge protocol version"):
        t.connect()
    assert fake_serial["obj"].closed


def test_burst_chain_is_excluded_from_generic_probing(fake_serial):
    t = SerialTapTransport("COM_TEST", burst_data_chain=2)
    assert t.unprobeable_chains == (2,)


def test_no_burst_leaves_every_chain_probeable(fake_serial):
    t = SerialTapTransport("COM_TEST", burst=False)
    assert t.unprobeable_chains == ()


def test_missing_pyserial_is_actionable(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", None)
    t = SerialTapTransport("COM_TEST")
    with pytest.raises(RuntimeError, match="pyserial"):
        t.connect()


# -- register access --------------------------------------------------------

def test_write_then_read_roundtrip(fake_serial):
    t, port = _connect(fake_serial)
    t.write_reg(0x0010, 0xDEADBEEF)
    assert port.mem[0x0010] == 0xDEADBEEF
    assert t.read_reg(0x0010) == 0xDEADBEEF


def test_read_uses_two_scans_with_idle_between(fake_serial):
    """The read shape must match the JTAG transports, or CAPTURE races UPDATE."""
    t, port = _connect(fake_serial)
    port.mem[0x0020] = 0x12345678
    port.scans.clear()
    port.idle_calls.clear()

    assert t.read_reg(0x0020) == 0x12345678
    assert port.scans == [(1, 49), (1, 49)]
    assert port.idle_calls == [SerialTapTransport.READ_IDLE_CYCLES]


def test_write_reg_masks_to_32_bits(fake_serial):
    t, port = _connect(fake_serial)
    t.write_reg(0x0004, 0x1_FFFF_FFFF)
    assert port.mem[0x0004] == 0xFFFFFFFF


def test_read_block_reads_consecutive_word_addresses(fake_serial):
    """Outside the DATA window read_block is still plain per-word reads."""
    t, port = _connect(fake_serial)
    for i in range(4):
        port.mem[0x0200 + i * 4] = 0xA0 + i
    assert t.read_block(0x0200, 4) == [0xA0, 0xA1, 0xA2, 0xA3]
    assert all(width == 49 for _chain, width in port.scans)


# -- burst readback ---------------------------------------------------------

def test_read_block_uses_the_burst_chain_for_the_data_window(fake_serial):
    t, port = _connect(fake_serial)
    port.samples = [(i * 7) & 0xFF for i in range(100)]
    port.scans.clear()

    assert t.read_block(ADDR_DATA_BASE, 100) == port.samples

    # Control scans arm BURST_PTR; the rest are wide scans on chain 2.
    # 100 samples at 8 bits is 32 per 256-bit scan -> 4 scans, plus the
    # start-sync scan and the priming scan the host must discard.
    wide = [s for s in port.scans if s == (2, 256)]
    assert len(wide) == 6
    assert port.mem[ADDR_BURST_PTR] == 0


def test_burst_takes_all_its_scans_in_one_command(fake_serial):
    """One round trip for the whole readback, not one per scan."""
    t, port = _connect(fake_serial)
    port.samples = [(i * 3) & 0xFF for i in range(100)]
    port.breads.clear()

    assert t.read_block(ADDR_DATA_BASE, 100) == port.samples
    # 4 data scans + 1 priming scan, asked for together.
    assert port.breads == [(2, 256, 5)]


def test_batched_scans_match_one_at_a_time_scans(fake_serial):
    """CMD_BREAD must be exactly N zero-payload CMD_SCANs, nothing subtler."""
    t, port = _connect(fake_serial)
    batched = t.batched_dr_scans(3, 256, chain=3)
    one_at_a_time = [t.raw_dr_scan(0, 256, chain=3) for _ in range(3)]
    assert batched == one_at_a_time


def test_batched_scans_reject_an_impossible_count(fake_serial):
    t, _ = _connect(fake_serial)
    with pytest.raises(ValueError, match="exceeds the 16-bit field"):
        t.batched_dr_scans(0x10000, 256)
    assert t.batched_dr_scans(0, 256) == []


def test_a_version_1_bridge_still_bursts_one_scan_at_a_time(fake_serial):
    """Older bridges predate CMD_BREAD; the readback must still work."""
    fake_serial["obj"] = FakeTapPort(version=1)
    t, port = _connect(fake_serial)
    assert t.proto_version == 1
    port.samples = [(i * 5) & 0xFF for i in range(64)]
    port.breads.clear()
    port.scans.clear()

    assert t.read_block(ADDR_DATA_BASE, 64) == port.samples
    assert port.breads == []
    assert len([s for s in port.scans if s == (2, 256)]) == 4  # sync, prime, 2 data


def test_burst_moves_far_fewer_bytes_than_per_word_reads(fake_serial):
    """The whole point: a wide scan carries 32 samples, a read_reg pair one."""
    t, port = _connect(fake_serial)
    port.samples = list(range(64))
    port.scans.clear()
    t.read_block(ADDR_DATA_BASE, 64)
    burst_scans = len(port.scans)

    port.scans.clear()
    t.read_block(0x0200, 64)
    assert len(port.scans) > 10 * burst_scans


def test_burst_discards_the_priming_scan(fake_serial):
    """The first wide CAPTURE happens before staging is loaded."""
    t, port = _connect(fake_serial)
    port.samples = [0x11] * 32
    assert t.read_block(ADDR_DATA_BASE, 32) == [0x11] * 32


def test_burst_respects_the_hardware_sample_width(fake_serial):
    t, port = _connect(fake_serial)
    port.mem[ADDR_SAMPLE_W] = 16          # 16 samples per 256-bit scan
    port.samples = [(i * 1234) & 0xFFFF for i in range(48)]
    assert t.read_block(ADDR_DATA_BASE, 48) == port.samples


def _connect_narrow(fake_serial, max_dr_bits=64):
    """A bridge with a BURST_W-sized DR, as fcapz_ela_uart builds it."""
    fake_serial["obj"] = FakeTapPort(max_dr_bits=max_dr_bits)
    return _connect(fake_serial)


def test_a_burst_too_narrow_for_the_control_chain_is_not_used(fake_serial):
    """A pipe takes a scan of 49 bits up to BURST_W as a command: a 49-bit
    burst there returns register replies, the first one the BURST_PTR write
    that passes the priming check.  The bridge reads the window instead."""
    fake_serial["obj"] = FakeTapPort(max_dr_bits=49, burst_chain=1)
    t, port = _connect(fake_serial, burst_data_chain=1)
    port.mem[ADDR_SAMPLE_W] = 8
    assert not t._burst_available
    window = [port.mem.get(ADDR_DATA_BASE + 4 * i, 0) for i in range(4)]
    assert t.read_block(ADDR_DATA_BASE, 4) == window
    with pytest.raises(BurstUnavailableError, match="wider than 49 bits"):
        t._read_block_burst(4, element_width=8)


@pytest.mark.parametrize("dr_bits", [128, 256])
def test_a_control_chain_pipe_bursts_at_its_own_width(fake_serial, dr_bits):
    """A standalone pipe whose BURST_W equals the bridge's DR bursts on the
    control chain, as on main: its priming scan holds the pointer write."""
    t, _port = _control_chain_burst(
        fake_serial, ((1 << 48) | (0x2C << 32)) << (dr_bits - 49), dr_bits=dr_bits
    )
    assert t._burst_available
    t._read_block_burst(4, element_width=8)


@pytest.mark.parametrize("dr_bits", [192, 320])
def test_a_hub_header_at_another_width_is_refused(fake_serial, dr_bits):
    """The 160-bit header fits these scans whole, but a hub's pipe is 256
    bits: it takes a narrower scan as a command and pads a wider one."""
    t, _port = _control_chain_burst(
        fake_serial, 0x4248 | (1 << 16) | (8 << 144), dr_bits=dr_bits
    )
    with pytest.raises(BurstIntegrityError, match="BURST_PTR"):
        t._read_block_burst(4, element_width=8)


def test_wide_timestamps_from_the_window_come_back_whole(fake_serial):
    """With no burst, read_timestamp_block still returns one value per
    timestamp: two window words, low first, for a 48-bit one."""
    fake_serial["obj"] = FakeTapPort(max_dr_bits=49, burst_chain=1)
    t, port = _connect(fake_serial, burst_data_chain=1)
    stamps = [0x1234_5678_9ABC, 0x1234_5678_9ABD]
    for i, ts in enumerate(stamps):
        port.mem[0x0500 + 8 * i] = ts & 0xFFFF_FFFF
        port.mem[0x0504 + 8 * i] = ts >> 32
    assert t.read_timestamp_block(0x0500, 2, 48) == stamps


def _control_chain_burst(fake_serial, prime, expect=None, dr_bits=256):
    """A burst on the control chain whose priming scan returns *prime*."""
    fake_serial["obj"] = FakeTapPort(max_dr_bits=dr_bits, burst_chain=1)
    t, port = _connect(fake_serial, burst_data_chain=1)
    port.mem[ADDR_SAMPLE_W] = 8
    port.samples = list(range(40))
    port._burst_sr = prime  # the pipe's priming scan, see _do_scan
    t.burst_expect = expect
    return t, port


def test_a_control_chain_burst_checks_the_pointer_write(fake_serial):
    t, port = _control_chain_burst(fake_serial, ((1 << 48) | (0x2C << 32)) << 207)
    assert t._read_block_burst(40, element_width=8) == port.samples
    t, port = _control_chain_burst(fake_serial, (1 << 48) | (0x2C << 32) | 8)
    with pytest.raises(BurstIntegrityError, match="--two-chain-burst"):
        t._read_block_burst(40, element_width=8)


def test_a_hub_burst_checks_its_header(fake_serial):
    """A scan narrower than the hub's pipe is a command, and returns a
    register reply where the header belongs."""
    expect = BurstExpectation(slot=1, start_ptr=0, sample_w=8)
    header = 0x4248 | (1 << 16) | (8 << 144)
    t, port = _control_chain_burst(fake_serial, header, expect)
    assert t._read_block_burst(40, element_width=8) == port.samples
    assert t.last_burst_header is not None and t.last_burst_header.slot == 1
    t, port = _control_chain_burst(fake_serial, 0x1_0000_0001_4C41, expect)
    with pytest.raises(BurstIntegrityError, match="not a burst header"):
        t._read_block_burst(40, element_width=8)


@pytest.mark.parametrize("sample_w", [20, 24, 30, 31])
def test_burst_unpacks_at_the_sample_width(fake_serial, sample_w):
    """The stride is SAMPLE_W, even when it does not divide the DR.

    A 64-bit DR holds two 24-bit samples, at bits 0 and 24.  Deriving the
    stride as 64 // 2 = 32 decodes the second at bit 32 instead.
    """
    t, port = _connect_narrow(fake_serial)
    port.mem[ADDR_SAMPLE_W] = sample_w
    mask = (1 << sample_w) - 1
    port.samples = [(0x5A5A5A5A + i * 0x1F1F1F) & mask for i in range(7)]
    assert t.read_block(ADDR_DATA_BASE, 7) == port.samples


def test_wide_samples_come_back_as_32_bit_words(fake_serial):
    """read_block() returns words, low word first, whatever SAMPLE_W is."""
    t, port = _connect_narrow(fake_serial)
    port.mem[ADDR_SAMPLE_W] = 64
    port.samples = [0x1111_1111_2222_2222, 0x3333_3333_4444_4444]
    words = [0x2222_2222, 0x1111_1111, 0x4444_4444, 0x3333_3333]
    assert t.read_block(ADDR_DATA_BASE, 4) == words
    assert t.read_sample_block(ADDR_DATA_BASE, 2, 64) == words


def test_wide_sample_word_count_need_not_be_whole_samples(fake_serial):
    t, port = _connect_narrow(fake_serial)
    port.mem[ADDR_SAMPLE_W] = 48
    port.samples = [0xAAAA_BBBB_CCCC, 0x1111_2222_3333]
    assert t.read_block(ADDR_DATA_BASE, 3) == [0xBBBB_CCCC, 0xAAAA, 0x2222_3333]


def test_read_sample_block_refuses_what_it_cannot_burst(fake_serial):
    t, _ = _connect_narrow(fake_serial)
    with pytest.raises(BurstUnavailableError):
        t.read_sample_block(0x0200, 2, 64)
    with pytest.raises(BurstUnavailableError):
        t.read_sample_block(ADDR_DATA_BASE, 2, 65)     # wider than the DR


def test_sample_width_is_read_for_every_burst(fake_serial):
    """A cached SAMPLE_W would unpack the next core at the old stride."""
    t, port = _connect_narrow(fake_serial)
    port.mem[ADDR_SAMPLE_W] = 8
    port.samples = [1, 2, 3, 4]
    assert t.read_block(ADDR_DATA_BASE, 4) == [1, 2, 3, 4]

    port.mem[ADDR_SAMPLE_W] = 16                       # another core selected
    port.samples = [0x1001, 0x2002, 0x3003, 0x4004]
    assert t.read_block(ADDR_DATA_BASE, 4) == port.samples


@pytest.mark.parametrize("sync", [False, True])
def test_burst_start_sync_rewrites_the_pointer(fake_serial, sync):
    """burst_start_sync: BURST_PTR, one burst scan, BURST_PTR again, then the
    prime and the real scans.  A burst on a separate data chain always syncs:
    a BURST_PTR write that no burst followed hides the next start."""
    t, port = _connect_narrow(fake_serial)
    port.samples = list(range(16))
    t.burst_start_sync = sync
    port.scans.clear()
    assert t.read_block(ADDR_DATA_BASE, 16) == port.samples

    # port.scans records every scan, the batched ones included.
    assert len(port.breads) == 1                     # the real scans, batched
    batched = port.breads[0][2]
    wide = [i for i, scan in enumerate(port.scans) if scan == (2, 64)]
    assert len(wide) == batched + 1
    ptr_writes = [i for i, scan in enumerate(port.scans) if scan == (1, 49)]
    before = [i for i in ptr_writes if i < wide[0]]
    after = [i for i in ptr_writes if wide[0] < i < wide[1]]
    assert before and len(after) == 1                # PTR, sync scan, PTR


def test_a_burst_starts_after_an_abandoned_pointer_write(fake_serial):
    """A session that stopped between its BURST_PTR write and the first scan
    leaves the start toggle flipped (BUG-354)."""
    t, port = _connect_narrow(fake_serial)
    port.samples = list(range(16))
    for _ in range(2):
        t.write_reg(ADDR_BURST_PTR, 0)
        assert t.read_block(ADDR_DATA_BASE, 16) == port.samples


def test_wide_timestamps_burst_whole(fake_serial):
    """A 48-bit timestamp is one burst element, not two window words."""
    t, port = _connect_narrow(fake_serial)
    port.timestamp_width = 48
    port.timestamps = [0x1234_5678_9ABC + i for i in range(5)]
    assert t.timestamp_burst_max_width == 64
    assert t.read_timestamp_block(0x0500, 5, 48) == port.timestamps
    assert t.read_timestamp_block_single_chain(0x0500, 5, 48) == port.timestamps
    assert port.breads


def test_no_burst_means_no_wide_timestamp_burst(fake_serial):
    t, _ = _connect(fake_serial, burst=False)
    assert t.timestamp_burst_max_width == 0
    with pytest.raises(BurstUnavailableError):
        t.read_timestamp_block_single_chain(0x0500, 2, 48)


def test_bursts_data_window_follows_the_burst_chain(fake_serial):
    """The analyzer reads the DATA window through read_block only when this
    says it bursts; otherwise the burst would never run."""
    t, _ = _connect(fake_serial)
    assert t.burst_on_data_chain
    assert t.bursts_data_window() and t.bursts_data_window(timestamp=True)
    t, _ = _connect(fake_serial, burst=False)
    assert not t.bursts_data_window()
    assert not t.bursts_data_window(timestamp=True)


def test_samples_wider_than_the_burst_dr_do_not_burst(fake_serial):
    """read_block reads them through the window, so the analyzer must hear
    that and page the window (DATA_OFFSET)."""
    t, port = _connect_narrow(fake_serial)
    port.mem[ADDR_SAMPLE_W] = 64
    assert t.bursts_data_window()
    port.mem[ADDR_SAMPLE_W] = 160
    assert not t.bursts_data_window()


def test_control_chain_bursts_are_refused_before_any_scan(fake_serial):
    """A core manager answers only its own chain; the bridge bursts on the
    data chain, so a managed slot falls back to the window."""
    t, port = _connect_narrow(fake_serial)
    port.timestamp_width = 48
    with pytest.raises(BurstUnavailableError):
        t.read_sample_block(ADDR_DATA_BASE, 2, 48, on_control_chain=True)
    with pytest.raises(BurstUnavailableError):
        t.read_timestamp_block_single_chain(0x0500, 2, 48, on_control_chain=True)
    assert not port.breads


def test_read_timestamp_block_uses_the_burst_chain(fake_serial):
    t, port = _connect(fake_serial)
    port.timestamp_width = 32
    port.timestamps = [i * 3 for i in range(24)]
    port.scans.clear()

    assert t.read_timestamp_block(0x0180, 24, 32) == port.timestamps
    assert port.mem[ADDR_BURST_PTR] == 0x80000000       # timestamp select
    assert any(s == (2, 256) for s in port.scans)


def test_no_burst_chain_falls_back_to_per_word_reads(fake_serial):
    """A single-chain bridge has no chain 2 to shift on."""
    fake_serial["obj"] = FakeTapPort(num_chains=1)
    t, port = _connect(fake_serial)
    for i in range(4):
        port.mem[ADDR_DATA_BASE + i * 4] = 0xB0 + i
    assert t.read_block(ADDR_DATA_BASE, 4) == [0xB0, 0xB1, 0xB2, 0xB3]
    assert all(chain == 1 for chain, _width in port.scans)


def test_burst_can_be_disabled(fake_serial):
    t = SerialTapTransport("COM_TEST", burst=False)
    t.connect()
    port = fake_serial["obj"]
    for i in range(4):
        port.mem[ADDR_DATA_BASE + i * 4] = 0xC0 + i
    assert t.read_block(ADDR_DATA_BASE, 4) == [0xC0, 0xC1, 0xC2, 0xC3]


def test_a_failed_burst_raises_instead_of_reading_the_window(fake_serial):
    """A burst that runs and fails is an error, not a cue to read the window.

    The window is not a safe second try: a core built with USER1_DATA_EN=0
    answers it with zeros, so a fallback would turn a link fault into a
    capture of zeros.  Same policy as the JTAG transports.
    """
    t, port = _connect(fake_serial)
    port.samples = list(range(32))

    # The bridge now refuses chain 2 -- e.g. a bitstream whose ELA was built
    # without the burst chain, behind a bridge that still advertises it.
    port.num_chains = 1
    with pytest.raises(RuntimeError, match="chain out of range"):
        t.read_block(ADDR_DATA_BASE, 2)

    # Not latched off: once the chain answers again, the next read bursts.
    port.num_chains = 4
    port.breads.clear()
    assert t.read_block(ADDR_DATA_BASE, 2) == [0, 1]
    assert port.breads


def test_a_failed_timestamp_burst_raises(fake_serial):
    t, port = _connect(fake_serial)
    port.timestamps = list(range(4))
    port.num_chains = 1
    with pytest.raises(RuntimeError, match="chain out of range"):
        t.read_timestamp_block(0x0200, 4, 32)


def test_read_window_block_never_bursts(fake_serial):
    t, port = _connect(fake_serial)
    port.samples = list(range(32))
    for i in range(2):
        port.mem[ADDR_DATA_BASE + i * 4] = 0xD0 + i
    assert t.read_window_block(ADDR_DATA_BASE, 2) == [0xD0, 0xD1]
    assert port.breads == []
    assert all(chain == 1 for chain, _width in port.scans)


def test_read_window_block_stops_at_the_window_end(fake_serial):
    t, _ = _connect(fake_serial)
    t.data_window_end = ADDR_DATA_BASE + 8
    with pytest.raises(DataWindowError):
        t.read_window_block(ADDR_DATA_BASE, 3)


# -- raw scans --------------------------------------------------------------

def test_raw_dr_scan_roundtrips_256_bit_burst(fake_serial):
    t, port = _connect(fake_serial)
    value = (0xA5 << 248) | (0x3C << 120) | 0xC5
    assert t.raw_dr_scan(value, 256, chain=2) == value
    assert port.scans[-1] == (2, 256)


def test_raw_dr_scan_rejects_width_over_bridge_max(fake_serial):
    t, _ = _connect(fake_serial)
    with pytest.raises(ValueError, match="exceeds the bridge"):
        t.raw_dr_scan(0, 257)


def test_raw_dr_scan_rejects_zero_width(fake_serial):
    t, _ = _connect(fake_serial)
    with pytest.raises(ValueError, match="width must be >= 1"):
        t.raw_dr_scan(0, 0)


def test_scan_payload_is_byte_packed_little_endian(fake_serial):
    """A 49-bit frame travels as 7 bytes, LSB first -- the RTL indexes them."""
    t, port = _connect(fake_serial)
    port._rx.clear()
    t.write_reg(0xBEEF, 0x11223344)
    # Re-derive what the register file saw; a packing slip would corrupt it.
    assert port.mem[0xBEEF] == 0x11223344


# -- chain selection --------------------------------------------------------

def test_select_chain_changes_target(fake_serial):
    t, port = _connect(fake_serial)
    t.select_chain(3)
    t.raw_dr_scan(0x5A, 8)
    assert port.scans[-1][0] == 3


def test_select_chain_rejects_out_of_range(fake_serial):
    t, _ = _connect(fake_serial)
    with pytest.raises(ValueError, match="out of range"):
        t.select_chain(9)
    with pytest.raises(ValueError, match="out of range"):
        t.select_chain(0)


def test_bridge_error_status_is_reported(fake_serial):
    t, _ = _connect(fake_serial)
    # Bypass the host-side guard to prove the bridge's status is surfaced.
    with pytest.raises(RuntimeError, match="chain out of range"):
        t.raw_dr_scan(0, 8, chain=9)


# -- connection handling ----------------------------------------------------

def test_calls_before_connect_raise(fake_serial):
    t = SerialTapTransport("COM_TEST")
    with pytest.raises(RuntimeError, match="not connected"):
        t.read_reg(0)


def test_close_is_idempotent(fake_serial):
    t, port = _connect(fake_serial)
    t.close()
    t.close()
    assert port.closed


def test_short_reply_raises(fake_serial):
    t, port = _connect(fake_serial)

    def _silent(_data):
        return 0

    port.write = _silent          # bridge stops answering
    with pytest.raises(RuntimeError, match="did not reply"):
        t.read_reg(0)


def test_bad_framing_drains_the_stale_reply(fake_serial):
    """Bytes left over from a failed transaction must not answer the next.

    Two junk bytes ahead of a good reply: the host reads the junk as a header
    and gives up.  Without a resync the good reply would still be queued, and
    the next read would take it as its own -- the wrong register's value, with
    clean framing, so nothing would notice.
    """
    t, port = _connect(fake_serial)
    port.mem[0x0040] = 0x11111111
    port.mem[0x0044] = 0x22222222

    port._tx.extend(b"\x00\x00")
    with pytest.raises(RuntimeError, match="bad reply framing"):
        t.read_reg(0x0040)
    assert port.in_waiting == 0

    assert t.read_reg(0x0044) == 0x22222222


def test_a_bridge_error_status_does_not_resync(fake_serial, monkeypatch):
    """An error reply is complete and well framed: the link is in step."""
    t, _ = _connect(fake_serial)
    calls = []
    monkeypatch.setattr(t, "_resync", lambda *_: calls.append(1))
    with pytest.raises(RuntimeError, match="chain out of range"):
        t.raw_dr_scan(0, 8, chain=9)
    assert calls == []


def test_resync_waits_until_the_link_is_quiet(fake_serial, monkeypatch):
    """A reply still arriving is drained in full, then one quiet period."""
    t, port = _connect(fake_serial)
    trickle = [b"\xA5\x00", b"\x01\x02\x03", b""]
    sleeps = []

    def _sleep(seconds):
        sleeps.append(seconds)
        port._tx.extend(trickle.pop(0))

    monkeypatch.setattr(TapBridgeTransport, "RESYNC_QUIET_S", 0.05)
    monkeypatch.setattr("fcapz.transport.time.sleep", _sleep)
    t._resync()
    assert sleeps == [0.05, 0.05, 0.05]
    assert port.in_waiting == 0


def test_resync_gives_up_on_a_link_that_never_goes_quiet(fake_serial, monkeypatch):
    t, port = _connect(fake_serial)
    monkeypatch.setattr(TapBridgeTransport, "RESYNC_MAX_ROUNDS", 3)
    monkeypatch.setattr(
        "fcapz.transport.time.sleep", lambda _s: port._tx.extend(b"\x55")
    )
    t._resync()                   # returns rather than spinning forever
    assert port.in_waiting == 0


def test_a_link_that_never_goes_quiet_refuses_further_commands(
    fake_serial, monkeypatch
):
    """Past a failed resync, any reply could be the old command's tail."""
    t, port = _connect(fake_serial)
    monkeypatch.setattr(TapBridgeTransport, "RESYNC_MAX_ROUNDS", 3)
    monkeypatch.setattr(
        "fcapz.transport.time.sleep", lambda _s: port._tx.extend(b"\x55")
    )
    port._tx.extend(b"\x00\x00")
    with pytest.raises(RuntimeError, match="bad reply framing"):
        t.read_reg(0x0040)

    sent = len(port._rx)
    with pytest.raises(ConnectionError, match="out of step"):
        t.read_reg(0x0040)
    assert len(port._rx) == sent              # nothing went out

    monkeypatch.setattr("fcapz.transport.time.sleep", lambda _s: None)
    t.close()
    t.connect()                               # reopening recovers
    port.mem[0x0040] = 0x1234
    assert t.read_reg(0x0040) == 0x1234


def test_resync_allows_for_a_long_reply_still_on_the_wire(
    fake_serial, monkeypatch
):
    """A burst reply on a slow link outlasts the fixed drain budget.

    1,000 bytes at 9,600 baud take ~1 s to arrive; three 50 ms quiet periods
    would give up a tenth of the way through and leave the link out of step.
    """
    t, port = _connect(fake_serial, baudrate=9_600)
    monkeypatch.setattr(TapBridgeTransport, "RESYNC_QUIET_S", 0.05)
    monkeypatch.setattr(TapBridgeTransport, "RESYNC_MAX_ROUNDS", 3)
    trickle = [b"\x55" * 48] * 20 + [b""]
    sleeps = []

    def _sleep(seconds):
        sleeps.append(seconds)
        port._tx.extend(trickle.pop(0))

    monkeypatch.setattr("fcapz.transport.time.sleep", _sleep)
    t._resync(1_000)
    assert len(sleeps) == 21
    assert not t._out_of_step
    port.mem[0x0040] = 0x5678
    assert t.read_reg(0x0040) == 0x5678


class _TricklingPort(FakeTapPort):
    """Hands back at most *chunk* bytes per read, as a slow link does when
    pyserial's whole-read timeout expires part way through a reply."""

    def __init__(self, chunk, **kwargs):
        super().__init__(**kwargs)
        self.chunk = chunk

    def read(self, n):
        return super().read(min(n, self.chunk))


def test_a_reply_longer_than_one_read_timeout_is_still_read(fake_serial):
    fake_serial["obj"] = _TricklingPort(chunk=3, max_dr_bits=64)
    t, port = _connect(fake_serial)
    port.mem[ADDR_SAMPLE_W] = 8
    port.samples = list(range(200))
    assert t.read_block(ADDR_DATA_BASE, 200) == port.samples


def test_a_reply_is_read_while_it_keeps_arriving(fake_serial, monkeypatch):
    """No wall-clock cap on a reply that is still arriving.

    The bridge streams a burst reply scan by scan, at a pace set by the fabric
    clock: 1 MHz with 64-bit samples takes ~16 s for 262 kB that need only
    ~10.5 s on a 250 kbaud wire.  A deadline sized from the wire time would cut
    that short; the clock here jumps a minute between chunks, and the read
    still completes.  Only a read that brings nothing ends it.
    """
    fake_serial["obj"] = _TricklingPort(chunk=1_000)
    t, port = _connect(fake_serial, baudrate=250_000, timeout=2.0)
    minutes = iter(range(0, 6_000, 60))
    monkeypatch.setattr(
        "fcapz.transport.time.monotonic", lambda: float(next(minutes))
    )
    port._tx.extend(b"\x5A" * 4_104)
    assert len(t._read_bytes(4_104)) == 4_104

    port._tx.extend(b"\x5A" * 1_500)          # the link goes silent part way
    assert len(t._read_bytes(4_104)) == 1_500


# -- the protocol engine is PHY-agnostic ------------------------------------

class MemoryTapTransport(TapBridgeTransport):
    """A TapBridgeTransport over a plain in-memory byte channel.

    Stands in for any non-serial PHY (SPI, USB-FIFO, TCP). It exists to pin the
    split: if protocol logic ever leaks back into the serial subclass, this
    stops working.
    """

    def __init__(self, device, **kwargs):
        super().__init__(**kwargs)
        self.device = device

    def _open(self):
        pass

    def _close(self):
        pass

    def _write_bytes(self, data):
        self.device.write(data)

    def _read_bytes(self, count):
        return self.device.read(count)


def test_non_serial_phy_drives_the_same_engine():
    """No pyserial, no port, no serial module -- same protocol and semantics."""
    device = FakeTapPort()
    t = MemoryTapTransport(device)
    t.connect()

    assert t.num_chains == 4
    assert t.max_dr_bits == 256

    t.write_reg(0x0030, 0xFEEDFACE)
    assert device.mem[0x0030] == 0xFEEDFACE
    assert t.read_reg(0x0030) == 0xFEEDFACE

    value = (0xA5 << 248) | 0x5A
    assert t.raw_dr_scan(value, 256, chain=2) == value


def test_base_class_reports_its_own_channel_name():
    device = FakeTapPort(magic=b"NOPE")
    t = MemoryTapTransport(device)
    with pytest.raises(RuntimeError, match="MemoryTapTransport"):
        t.connect()


# -- port enumeration -------------------------------------------------------


class _FakePort:
    def __init__(self, device, description, hwid):
        self.device = device
        self.description = description
        self.hwid = hwid


def _install_fake_comports(monkeypatch, ports):
    """Plant a fake serial.tools.list_ports that list_serial_ports will import."""
    tools = types.ModuleType("serial.tools")
    mod = types.ModuleType("serial.tools.list_ports")
    mod.comports = lambda: ports  # type: ignore[attr-defined]
    tools.list_ports = mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial.tools", tools)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", mod)


def test_list_serial_ports_reports_and_sorts_without_opening(monkeypatch):
    opened = []

    ports = [
        _FakePort("COM7", "USB Serial Port (COM7)", "USB VID:PID=0403:6011"),
        _FakePort("COM16", "USB Serial Device (COM16)", "USB VID:PID=2E8A:0009"),
    ]
    _install_fake_comports(monkeypatch, ports)
    # If enumeration ever opened a port it would reset an RP2350 board, so make
    # any attempt to do so loud rather than silent.
    fake_serial = types.ModuleType("serial")
    fake_serial.Serial = lambda *a, **k: opened.append(a)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", fake_serial)

    got = list_serial_ports()

    # Natural order: COM7 before COM16, not the lexicographic reverse.
    assert [p["device"] for p in got] == ["COM7", "COM16"]
    assert got[1]["description"] == "USB Serial Device (COM16)"
    assert got[1]["hwid"] == "USB VID:PID=2E8A:0009"
    assert opened == []


def test_list_serial_ports_is_empty_without_pyserial(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial.tools", None)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", None)
    # A missing pyserial must not raise: the caller is populating a UI list.
    assert list_serial_ports() == []


# --- RPC-level serial wiring -------------------------------------------------
#
# The transport is only half the story: the RPC layer chooses it, validates its
# parameters, and decides which commands may use it at all.


def _rpc_server():
    from fcapz.rpc import RpcServer

    return RpcServer()


def test_rpc_builds_a_serial_transport_without_an_ir_table():
    t = _rpc_server()._new_transport(
        {"backend": "serial", "serial_port": "COM16", "baudrate": 2_000_000}
    )
    assert isinstance(t, SerialTapTransport)
    assert t.baudrate == 2_000_000


def test_rpc_requires_a_serial_port():
    with pytest.raises(ValueError, match="needs a serial_port"):
        _rpc_server()._new_transport({"backend": "serial", "serial_port": "  "})


@pytest.mark.parametrize("bad", [0, -1, 1.5, "abc", float("nan"), 99_000_000])
def test_rpc_rejects_an_impossible_baudrate(bad):
    with pytest.raises(ValueError, match="baudrate"):
        _rpc_server()._new_transport(
            {"backend": "serial", "serial_port": "COM16", "baudrate": bad}
        )


def test_rpc_defaults_the_baudrate_when_blank():
    # A cleared number field arrives as "" (or null), which must mean "default",
    # not "0 baud".
    for blank in ("", None):
        t = _rpc_server()._new_transport(
            {"backend": "serial", "serial_port": "COM16", "baudrate": blank}
        )
        assert t.baudrate == 1_000_000


def test_serial_session_has_no_ir_table_and_is_labelled_bytestream():
    # "serial" was a sentinel in an IR-preset field, which is not a preset and
    # could not be validated.  The field is null now, and the kind says why.
    srv = _rpc_server()
    assert srv._resolved_ir_name({"backend": "serial", "serial_port": "COM16"}) is None
    # An explicit value cannot smuggle itself back out through the echo either.
    assert srv._resolved_ir_name({"backend": "serial", "ir_table": "nonsense"}) is None
    assert SerialTapTransport("COM_TEST").transport_kind == "bytestream"


def test_link_info_reports_the_negotiated_bridge(fake_serial):
    t = SerialTapTransport("COM_TEST", baudrate=2_000_000)
    assert t.link_info() is None  # nothing negotiated before connect
    t.connect()
    info = t.link_info()
    assert info == {
        "kind": "bytestream",
        "channel": "COM_TEST",
        "baudrate": 2_000_000,
        "proto_version": t.proto_version,
        "num_chains": t.num_chains,
        "max_dr_bits": t.max_dr_bits,
    }


def test_rpc_refuses_serial_side_connections():
    # EIO/AXI/UART each build a SECOND transport; the analyzer already owns the
    # port exclusively, so this must fail with our message, not the OS's.
    with pytest.raises(ValueError, match="side connections"):
        _rpc_server()._new_transport(
            {"backend": "serial", "serial_port": "COM16"}, side=True
        )


def test_rpc_serial_target_is_its_port():
    """An EIO on the session's port shares its transport; another port is
    another board."""
    srv = _rpc_server()
    srv._analyzer_target = {"backend": "serial", "serial_port": "COM16"}
    assert srv._same_target({})
    assert srv._same_target({"serial_port": " COM16 "})
    assert not srv._same_target({"serial_port": "COM17"})
    assert not srv._same_target({"backend": "hw_server"})


def test_rpc_ftdi_target_is_its_adapter():
    """An FTDI board is its adapter (``hardware``), not a host and port: an
    EIO naming another adapter is another board."""
    srv = _rpc_server()
    srv._analyzer_target = {"backend": "ftdi", "hardware": "Embedded FlashPro5 A"}
    assert srv._same_target({})
    assert srv._same_target({"hardware": "Embedded FlashPro5 A"})
    assert not srv._same_target({"hardware": "Digilent USB Device A"})
    srv._analyzer_target = {"backend": "ftdi"}
    assert srv._same_target({"backend": "ftdi"})
    assert not srv._same_target({"hardware": "Digilent USB Device A"})


def test_rpc_eio_needing_its_own_serial_transport_is_refused_plainly():
    """An EIO on another chain, no slot named, would open the port a second
    time: refuse it with our message, not the OS's."""
    srv = _rpc_server()
    srv._analyzer = types.SimpleNamespace(bscan_chain=1, transport=None)
    srv._analyzer_target = {"backend": "serial", "serial_port": "COM16"}
    with pytest.raises(ValueError, match="side connections"):
        srv.handle(
            {"cmd": "eio_connect", "backend": "serial", "serial_port": "COM16", "chain": 3}
        )


def test_rpc_refused_serial_side_connect_keeps_the_old_one():
    """The refusal comes before the controller it would replace is dropped:
    a bad reconnect must not cost the working session."""
    srv = _rpc_server()
    srv._analyzer = types.SimpleNamespace(bscan_chain=1, transport=None)
    srv._analyzer_target = {"backend": "serial", "serial_port": "COM16"}
    eio, axi, uart = (mock.MagicMock() for _ in range(3))
    srv._eio, srv._eio_shared = eio, False
    srv._axi, srv._uart = axi, uart
    for cmd, chain in (("eio_connect", 3), ("axi_connect", 4), ("uart_connect", 4)):
        with pytest.raises(ValueError, match="side connections"):
            srv.handle(
                {"cmd": cmd, "backend": "serial", "serial_port": "COM16", "chain": chain}
            )
    assert (srv._eio, srv._axi, srv._uart) == (eio, axi, uart)
    for ctrl in (eio, axi, uart):
        ctrl.close.assert_not_called()


def test_discovery_never_probes_the_burst_chain(fake_serial, monkeypatch):
    """Not even when the caller names it: a scan there is the wrong
    protocol, and burst data can look like a core."""
    from fcapz import discovery

    t, _ = _connect(fake_serial)
    probed = []
    monkeypatch.setattr(
        discovery, "register_pipe_identity", lambda tr, chain: probed.append(chain)
    )
    monkeypatch.setattr(
        discovery, "_bridge_entry", lambda tr, chain: probed.append(("bridge", chain))
    )
    discovery.discover_cores(t, chains=(1, 2))
    assert probed == [1, ("bridge", 1)]


def test_close_releases_manager_ownership(fake_serial, monkeypatch):
    t, _ = _connect(fake_serial)
    released = []
    monkeypatch.setattr(t, "_release_ownership_on_close", lambda: released.append(1))
    t.close()
    t.close()
    assert released == [1]


def test_cancel_closes_the_port_without_scanning(fake_serial, monkeypatch):
    # BUG-294: cancel() runs on another thread while a call is in flight.
    # close()'s MGR_OWNER release would scan between that call's
    # transactions, so cancel() only closes the channel.
    t, port = _connect(fake_serial)
    released = []
    monkeypatch.setattr(t, "_release_ownership_on_close", lambda: released.append(1))
    t.cancel()
    assert port.closed
    assert released == []
    t.close()  # the owner's close after a cancel: nothing left to release
    assert released == []
    with pytest.raises(RuntimeError, match="not connected"):
        t.read_reg(0)


def test_call_in_flight_sees_a_cancel_as_a_lost_link(fake_serial, monkeypatch):
    # The port may vanish between two uses inside one transaction: that is
    # a ConnectionError, not an AttributeError on None.
    t, _ = _connect(fake_serial)
    real_read = t._read_bytes

    def cancel_then_read(count):
        t.cancel()
        return real_read(count)

    monkeypatch.setattr(t, "_read_bytes", cancel_then_read)
    with pytest.raises(ConnectionError, match="failed mid-transaction"):
        t.read_reg(0)


def test_a_cancel_while_the_port_opens_fails_the_connect(fake_serial, monkeypatch):
    # cancel() found nothing open to close; connect() honours it once the
    # port is open instead of going on to the handshake.
    t = SerialTapTransport("COM_TEST")
    real_open = t._open

    def open_then_cancel():
        real_open()
        t.cancel()

    monkeypatch.setattr(t, "_open", open_then_cancel)
    with pytest.raises(ConnectionError, match="cancelled while opening"):
        t.connect()
    assert fake_serial.pop("obj").closed
    monkeypatch.setattr(t, "_open", real_open)
    t.connect()  # a later connect starts a new session
    assert t.proto_version == 2


def test_a_payload_read_cut_short_by_cancel_is_a_lost_link(fake_serial, monkeypatch):
    t, _ = _connect(fake_serial)
    real_read = t._read_bytes
    reads = []

    def cancel_on_payload(count):
        reads.append(count)
        if len(reads) == 2:  # the header is in; the payload is not
            t.cancel()
        return real_read(count)

    monkeypatch.setattr(t, "_read_bytes", cancel_on_payload)
    with pytest.raises(ConnectionError):
        t.read_reg(0)
