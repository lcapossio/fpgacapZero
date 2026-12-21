# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Timestamps wider than 32 bits on a core with no register window
(``USER1_DATA_EN=0``): only a burst reads them (BUG-348).

Each transport here is the real class with its lowest scan layer replaced by
packed burst scans; its registers answer as an ELA's would.
"""

from __future__ import annotations

import pytest

from fcapz import _version_tuple
from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz.transport import (
    BurstIntegrityError,
    DataWindowError,
    OpenOcdTransport,
    QuartusStpTransport,
    XilinxHwServerTransport,
    check_data_window,
)

_DEPTH = 64
_CAPS = 0x3_01FF | (1 << 19) | (1 << 21)  # CAPTURE_GEN
_CAP_WINDOW = 1 << 20  # DATA_OFFSET, only on a core with the window


class _Ela:
    """An ELA seen from above the scan layer: registers, and burst lanes
    packed ``256 // width`` elements per scan after one priming scan."""

    def model(self, *, timestamp_w, window=False):
        major, minor = _version_tuple()[:2]
        self.ts_w = timestamp_w
        self.samples = [(i * 7) & 0xFF for i in range(_DEPTH)]
        # Straddles a carry into the second word.
        self.stamps = [(0xFFFF_FFF0 + 3 * i) & ((1 << timestamp_w) - 1) for i in range(_DEPTH)]
        self.regs = {
            0x0000: (major & 0xFF) << 24 | (minor & 0xFF) << 16 | 0x4C41,
            0x0008: 0x4, 0x000C: 8, 0x0010: _DEPTH, 0x001C: _DEPTH,
            0x003C: 0x0001_0164, 0x00A4: 1, 0x00B8: 1, 0x00C4: timestamp_w,
            0x00E0: _CAPS | (_CAP_WINDOW if window else 0),
        }
        self.window = window
        self.bursts: list[bool] = []
        self.wrong_chain = False
        return self

    def connect(self):
        pass

    def close(self):
        pass

    def read_reg(self, addr):
        if addr >= 0x0100:
            if not self.window:
                return 0
            k = (addr - 0x0100) // 4
            words = list(self.samples)
            for s in self.stamps:
                words += [(s >> (32 * w)) & 0xFFFF_FFFF for w in range((self.ts_w + 31) // 32)]
            return words[k] if k < len(words) else 0
        return self.regs.get(addr, 0)

    def write_reg(self, addr, value):
        if addr < 0x0100:
            self.regs[addr] = value

    def lane(self, timestamp):
        """The burst's scans: the priming one, then the packed elements.

        The pipe leaves the BURST_PTR write it decoded in the top 49 bits of
        the priming scan.  A core built with SINGLE_CHAIN_BURST=0 answers on
        that chain with its 49-bit register interface: every scan is a
        register reply (here the write, echoed with VERSION read data)."""
        self.bursts.append(timestamp)
        data, width = (self.stamps, self.ts_w) if timestamp else (self.samples, 8)
        per = 256 // width
        frame = (1 << 48) | (0x002C << 32) | (0x8000_0000 if timestamp else 0)
        scans = [
            sum(v << (width * i) for i, v in enumerate(data[start:start + per]))
            for start in range(0, len(data), per)
        ]
        if self.wrong_chain:
            reply = (frame & ~0xFFFF_FFFF) | self.regs[0x0000]
            return [reply] * (len(scans) + 1)
        return [frame << (256 - 49)] + scans


class _OpenOcd(_Ela, OpenOcdTransport):
    """Also the FTDI path: both use _ScanBurstMixin."""

    def __init__(self, burst=True):  # off by default on this transport
        super().__init__(burst=burst)

    def _run_scans(self, ops):
        ptr = [op[1] for op in ops if op[0] == "dr" and op[1] >> 32 == 0x1_002C]
        return self.lane(bool(ptr[0] & 0x8000_0000))


class _Quartus(_Ela, QuartusStpTransport):
    def _read_block_burst(self, words, *, timestamp=False, **kwargs):
        self.asked = timestamp
        return super()._read_block_burst(words, timestamp=timestamp, **kwargs)

    def read_window_block(self, addr, words):  # no quartus_stp to batch them
        check_data_window(addr, words, self.data_window_end)
        return [self.read_reg(addr + 4 * i) for i in range(words)]

    def _send(self, tcl, *args, **kwargs):
        return " ".join(f"{scan:0256b}" for scan in self.lane(self.asked))


class _HwServer(_Ela, XilinxHwServerTransport):
    def _read_block_burst(self, words, *, timestamp=False, **kwargs):
        self.asked = timestamp
        return super()._read_block_burst(words, timestamp=timestamp, **kwargs)

    def read_window_block(self, addr, words):  # no xsdb to batch them
        check_data_window(addr, words, self.data_window_end)
        return [self.read_reg(addr + 4 * i) for i in range(words)]

    _read_block_user1 = read_window_block

    def _send(self, tcl, *args, **kwargs):
        return " ".join(f"{scan:0256b}"[::-1] for scan in self.lane(self.asked))


_TRANSPORTS = [_OpenOcd, _Quartus, _HwServer]


def _capture(transport):
    analyzer = Analyzer(transport)
    analyzer.connect()
    analyzer.configure(CaptureConfig(
        pretrigger=8, posttrigger=_DEPTH - 9,
        trigger=TriggerConfig(mode="value_match", value=1, mask=0xFF),
        sample_width=8, depth=_DEPTH,
    ))
    return analyzer.capture(timeout=0.01)


@pytest.mark.parametrize("timestamp_w", [32, 33, 40, 48, 64])
@pytest.mark.parametrize("cls", _TRANSPORTS)
def test_burst_only_core_bursts_its_timestamps(cls, timestamp_w):
    t = cls().model(timestamp_w=timestamp_w)
    result = _capture(t)
    assert result.samples == t.samples
    assert result.timestamps == t.stamps
    assert t.bursts == [False, True]


@pytest.mark.parametrize("cls", _TRANSPORTS)
def test_a_core_with_a_window_still_reads_wide_timestamps_there(cls):
    """Cores up to v0.3.0 burst no timestamps and do not say so, so a wide
    timestamp is burst only where nothing else can read it."""
    t = cls().model(timestamp_w=48, window=True)
    result = _capture(t)
    assert result.timestamps == t.stamps
    assert t.bursts == [False]


def test_burst_off_still_raises():
    t = _OpenOcd(burst=False).model(timestamp_w=48)
    with pytest.raises(DataWindowError, match="USER1_DATA_EN=0"):
        _capture(t)


@pytest.mark.parametrize("cls", _TRANSPORTS)
def test_a_burst_on_the_register_interface_is_refused(cls):
    """A single-chain session on a core built with SINGLE_CHAIN_BURST=0
    (BUG-355): its scans return register replies, never samples."""
    # Quartus bursts on the control chain only with burst_data_chain=1.
    t = (cls(burst_data_chain=1) if cls is _Quartus else cls()).model(timestamp_w=48)
    t.wrong_chain = True
    with pytest.raises(BurstIntegrityError, match="--two-chain-burst"):
        _capture(t)


def test_a_transport_keeps_the_timestamp_width_it_declares():
    """An explicit timestamp_burst_max_width is the limit, even on a core
    with no window: the analyzer does not widen it to the burst DR."""

    class Narrow(_OpenOcd):
        timestamp_burst_max_width = 32

    t = Narrow().model(timestamp_w=48)
    with pytest.raises(DataWindowError, match="USER1_DATA_EN=0"):
        _capture(t)
    assert t.bursts == [False]


def test_a_v04_core_without_a_window_is_not_burst():
    """A v0.4.x core cannot report it has no window, so a wide timestamp is
    not burst there (it may lack the burst lane); the docs say it fails."""
    t = _OpenOcd().model(timestamp_w=48)
    t.regs[0x0000] = 0x0004_4C41
    t.regs[0x00E0] &= ~(1 << 21)
    with pytest.raises(DataWindowError):
        _capture(t)
    assert t.bursts == [False]
