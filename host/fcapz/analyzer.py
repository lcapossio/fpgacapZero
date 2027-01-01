# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import json
import logging
import operator
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence

from ._version import _version_tuple
from .registers import (
    ADDR_MGR_ACTIVE,
    ADDR_MGR_EPOCH,
    ADDR_MGR_SELECT_COUNT,
    ADDR_MGR_SLOT_EPOCH,
    ADDR_MGR_TLR_COUNT,
    AXI_MON_MAGIC,
    MGR_CAP_BURST_HEADER,
    MGR_CAP_EPOCH_OWNER,
    MGR_CAP_SELECT_COUNT,
    MGR_CAP_TLR_RESET,
)
from .transport import (
    SlotSelection,
    REG_ADDR_SPACE_END,
    REGISTER_PIPE_CORE_IDS,
    BurstExpectation,
    BurstHeader,
    BurstIntegrityError,
    BurstUnavailableError,
    ManagerResetError,
    OpenOcdTransport,
    Transport,
    check_data_window,
    list_openocd_taps,
)

_log = logging.getLogger(__name__)


class ProbeLayoutMismatch(ValueError):
    """The connected analyzer does not match the stamped probe map."""


class CaptureNotReady(TimeoutError):
    """The armed capture has not completed yet.

    A ``TimeoutError`` subclass so every existing ``except TimeoutError``
    still catches it, but a distinct type because it is the one timeout that
    is *expected*: the trigger simply has not fired, the core is still armed,
    and the right response is to wait longer. A timeout from the transport
    while reading status or sample data means something else entirely -- the
    link may be wedged -- and must not be mistaken for it.
    """


_ADDR_VERSION = 0x0000
# ASCII "LA" (Logic Analyzer) packed into VERSION[15:0] as the ELA core
# identity magic.  Hosts must reject any bitstream that does not present
# this magic before touching any other ELA register on the same chain.
ELA_CORE_ID = 0x4C41
_ELA_CORE_ID = ELA_CORE_ID  # in-module alias
CAPTURE_CORE_IDS = (ELA_CORE_ID, AXI_MON_MAGIC)
CORE_MANAGER_CORE_ID = 0x434D  # ASCII "CM" (mixed core manager)
_CORE_MANAGER_CORE_ID = CORE_MANAGER_CORE_ID
_EIO_CORE_ID = 0x494F  # fcapz.eio.EIO_CORE_ID ("IO"); eio imports this module


def expected_ela_version_reg() -> int:
    """Compute the VERSION register value the bitstream should report.

    Layout:  {major[7:0], minor[7:0], core_id[15:0]}, derived from
    ``fcapz.__version__`` (which itself reads the canonical VERSION
    file at the repo root via setuptools' dynamic version mechanism).
    Used by tests so nobody hardcodes the constant in multiple files;
    bumping VERSION + re-running ``tools/sync_version.py`` is the only
    place a release version lives.
    """
    major, minor, _patch = _version_tuple()
    return (
        ((major & 0xFF) << 24)
        | ((minor & 0xFF) << 16)
        | (ELA_CORE_ID & 0xFFFF)
    )


_ADDR_CTRL = 0x0004
_ADDR_STATUS = 0x0008
_ADDR_SAMPLE_W = 0x000C
_ADDR_DEPTH = 0x0010
_ADDR_PRETRIG = 0x0014
_ADDR_POSTTRIG = 0x0018
_ADDR_CAPTURE_LEN = 0x001C
_ADDR_TRIG_MODE = 0x0020
_ADDR_TRIG_VALUE = 0x0024
_ADDR_TRIG_MASK = 0x0028
_ADDR_CHAN_SEL = 0x00A0
_ADDR_NUM_CHAN = 0x00A4
_ADDR_DECIM = 0x00B0
_ADDR_TRIG_EXT = 0x00B4
_ADDR_NUM_SEGMENTS = 0x00B8
_ADDR_SEG_STATUS = 0x00BC
_ADDR_SEG_SEL = 0x00C0
_ADDR_SEG_START = 0x00C8
_ADDR_TIMESTAMP_W = 0x00C4
_ADDR_FEATURES = 0x003C
_FEATURE_STOR_QUAL = 1 << 4  # FEATURES[4]: built with STOR_QUAL
_FEATURE_DECIM = 1 << 5  # FEATURES[5]: built with DECIM_EN
_FEATURE_EXT_TRIG = 1 << 6  # FEATURES[6]: built with EXT_TRIG_EN
_ADDR_SEQ_BASE = 0x0040
_SEQ_STRIDE = 20
_ADDR_PROBE_SEL = 0x00AC
_ADDR_PROBE_MUX_W = 0x00D0
_ADDR_TRIG_DELAY = 0x00D4

_ADDR_MGR_VERSION = 0xF000
_ADDR_MGR_COUNT = 0xF004
_ADDR_MGR_ACTIVE = ADDR_MGR_ACTIVE
_ADDR_MGR_STRIDE = 0xF00C
_ADDR_MGR_CAPS = 0xF010
_ADDR_MGR_DESC_INDEX = 0xF014
_ADDR_MGR_DESC_CORE = 0xF018
_ADDR_MGR_DESC_CAPS = 0xF01C
# MGR_CAPS bit 2: the manager raises the burst start on every BURST_PTR write.
# Older multi-slot managers passed on the owner slot's own start toggle, which
# a slot switch can hide, so a burst could read the new slot from the old
# slot's pointer; on those the transport syncs the start first
# (Transport.burst_start_sync).
_MGR_CAP_BURST_START = 0x4
# Most slots a core manager can report: MGR_COUNT is 16 bits wide, and
# NUM_SLOTS has no smaller bound.  Anything above is garbage.
_MGR_MAX_SLOTS = 0xFFFF
_ADDR_STARTUP_ARM = 0x00D8
_ADDR_TRIG_HOLDOFF = 0x00DC
_ADDR_COMPARE_CAPS = 0x00E0
_ADDR_AXI_MON_ID = 0x00E8  # fcapz.axi_monitor.ADDR_AXI_MON_ID; 0 on a plain ELA
# Run-length capture (RLE_W cores).  RLE_W reads 0 on cores without it.
_ADDR_RLE_CTRL = 0x00A8
_ADDR_RLE_W = 0x00CC
# Post-trigger clock limit, RLE only (0 = none).  min(32, LEN_W + RLE_W) bits.
_ADDR_RLE_POST_CLKS = 0x0090
_RLE_CTRL_ENABLE = 1 << 0         # taken on arm
_RLE_CTRL_WINDOW_COUNTS = 1 << 1  # timestamp DATA window returns run counts
# BURST_PTR[31:30] = 0b11 bursts run counts on the timestamp lane.
_RLE_MAX_W = 16

_COMPARE_CAPS_LEGACY_FULL = 0x1FF
_COMPARE_CAPS_LIGHTWEIGHT = 0x1C3
_COMPARE_CAP_DUAL = 1 << 16
_COMPARE_CAP_SCHEMA = 1 << 17

# Order matches :meth:`Analyzer.probe` field extraction (hw_server pipelined read).
_ELA_PROBE_ADDRS: tuple[int, ...] = (
    _ADDR_VERSION,
    _ADDR_SAMPLE_W,
    _ADDR_DEPTH,
    _ADDR_NUM_CHAN,
    _ADDR_FEATURES,
    _ADDR_TIMESTAMP_W,
    _ADDR_NUM_SEGMENTS,
    _ADDR_PROBE_MUX_W,
    _ADDR_COMPARE_CAPS,
    _ADDR_RLE_W,
)
_ADDR_SQ_MODE = 0x0030
_ADDR_SQ_VALUE = 0x0034
_ADDR_SQ_MASK = 0x0038
# Wide-trigger indexed-word window (comparator A value/mask beyond the low 32
# bits); present when COMPARE_CAPS bit 18 is set (WIDE_TRIG cores).
_ADDR_WIDE_SEL = 0x00E4
# Reads report the probe layout ID. Writes at this address are WIDE_DATA.
_ADDR_BUILD_ID = 0x00F0
ADDR_BUILD_ID = _ADDR_BUILD_ID
_ADDR_WIDE_DATA = 0x00F0
_COMPARE_CAPS_WIDE_TRIG = 1 << 18
# COMPARE_CAPS bit 19: the timestamp window base is decoded at full width.
# Cores without it decode a base past 0x10000 at its low 16 bits.
_COMPARE_CAPS_TS_BASE_FULL = 1 << 19
# COMPARE_CAPS bit 20: DATA_OFFSET, a word offset added to every DATA /
# timestamp window read, pages the windows past the 16-bit address space.
_COMPARE_CAPS_DATA_OFFSET = 1 << 20
# COMPARE_CAPS bit 21: CAPTURE_GEN counts the CTRL writes that arm or reset
# the core and the releases of its register-side reset.
_COMPARE_CAPS_CAPTURE_GEN = 1 << 21
_ADDR_CAPTURE_GEN = 0x00F8
_ADDR_DATA_OFFSET = 0x00F4
# COMPARE_CAPS bit 22: SQ_MODE holds the compare mode plus one (1 = EQ,
# 2 = NEQ).  Cores without it take the raw compare mode, so EQ (0) means off.
_COMPARE_CAPS_SQ_MODE_PLUS1 = 1 << 22
# COMPARE_CAPS bit 23: continuous capture, a ring of segments the host
# releases as it reads them (STREAM_* registers; segmented cores only).
_COMPARE_CAPS_STREAM = 1 << 23
_ADDR_STREAM_CTRL = 0x0094     # [0] ring, [1] raw blocks (taken on arm), [5:4] STREAM_DATA field
_ADDR_STREAM_RELEASE = 0x0098  # {session[7:0], release-through seq[23:0]}
_ADDR_STREAM_DATA = 0x009C     # field 0 {session, completed}, 1 released, 2 lost
_ADDR_STREAM_STATUS = 0x00FC
_STREAM_CTRL_RING = 1 << 0
_STREAM_CTRL_RAW = 1 << 1
_STREAM_FIELD_COMPLETED = 0
_STREAM_FIELD_RELEASED = 1
_STREAM_FIELD_LOST = 2
_STREAM_STATUS_REL_BUSY = 1 << 0
_STREAM_STATUS_ON = 1 << 1
_STREAM_STATUS_REL_ERR = 1 << 4
_STREAM_STATUS_GAP = 1 << 5
_STREAM_STATUS_CURRENT = 1 << 6  # the state shown is from after the latest arm / reset
_STREAM_SEQ_MASK = 0xFF_FFFF
_ADDR_DATA_BASE = 0x0100
# Wrappers built with EIO_EN=1 (fcapz_regbus_mux) send every address with bit
# 15 set to the EIO, so the ELA's windows end here.
_ADDR_SHARED_EIO = 0x8000
# Register reads per batch of Analyzer._read_settled.
_SETTLED_READ_CHUNK = 512

# Advisory seam lock (rtl/fcapz_seam_lock.v). Present only when the
# bitstream was built with LOCK_EN=1, which sets COMPARE_CAPS bit 31: that is
# how a driver tells "not implemented" from "free". Its registers are the last
# three words of the 16-bit aperture (every address below the DATA window is
# taken), so a lock build ends the DATA window at _ADDR_LOCK_CAPS; without the
# lock those words are ordinary window words and CAPS can read anything.
_COMPARE_CAPS_SEAM_LOCK = 1 << 31
_ADDR_LOCK_CAPS = 0xFFF4
_ADDR_LOCK = 0xFFF8
_ADDR_LOCK_REL = 0xFFFC
_LOCK_CAPS_MAGIC = 0x4C4B0001
_LOCK_FORCE_KEY = 0x464F5243

_STATUS_ARMED = 1 << 0
_STATUS_TRIGGERED = 1 << 1
_STATUS_DONE = 1 << 2
_STATUS_OVERFLOW = 1 << 3
# The last CTRL ARM / RESET has not reached the sample clock yet (reads 0 on
# cores without it).  The next ARM or RESET waits for it to clear.
_STATUS_CMD_BUSY = 1 << 4
# Capture FSM is "busy" (i.e. not idle) if any of armed/triggered/done is set.
_STATUS_BUSY = _STATUS_ARMED | _STATUS_TRIGGERED | _STATUS_DONE

_CTRL_ARM = 1 << 0
_CTRL_RESET = 1 << 1

# force_idle(): per-reset settle window. A re-armed core (startup-arm CDC race)
# reveals itself within a couple of sample clocks of reset deassert, so a short
# bounded wait suffices before spending another reset.
_FORCE_IDLE_SETTLE_S = 0.05

# How long an ARM / RESET waits for the previous one to reach the sample
# clock (STATUS[4]) before raising CommandPendingError.  It never writes over
# a pending command: a second ARM toggle would cancel the first, and either
# would replace the settings snapshot the first still needs.
_CTRL_CMD_SETTLE_S = 0.5
_CTRL_CMD_POLL_S = 0.001

_TRIG_VALUE_MATCH = 1 << 0
_TRIG_EDGE_DETECT = 1 << 1


@dataclass
class SequencerStage:
    """One stage of the hardware trigger sequencer."""

    cmp_mode_a: int = 0       # compare mode A (0-8)
    cmp_mode_b: int = 0       # compare mode B (0-8)
    combine: int = 0          # 0=A_only, 1=B_only, 2=AND, 3=OR
    next_state: int = 0       # next sequencer state index
    is_final: bool = False    # True = trigger fires on match
    count_target: int = 1     # match-count before advancing/firing
    value_a: int = 0          # comparator A reference value
    mask_a: int = 0xFFFFFFFF  # comparator A mask
    value_b: int = 0          # comparator B reference value
    mask_b: int = 0xFFFFFFFF  # comparator B mask

    def pack_cfg(self) -> int:
        """Pack into the SEQ_CFG 32-bit register layout."""
        cfg = (self.cmp_mode_a & 0xF)
        cfg |= (self.cmp_mode_b & 0xF) << 4
        cfg |= (self.combine & 0x3) << 8
        cfg |= (self.next_state & 0x3) << 10
        cfg |= (int(self.is_final) & 0x1) << 12
        cfg |= (self.count_target & 0xFFFF) << 16
        return cfg


def _validate_stage_fields(stage: SequencerStage, label: str) -> None:
    """Refuse a field SEQ_CFG would truncate rather than program it changed.

    `pack_cfg` masks each field to its width, so a count_target of 65536
    would program 0, which the sequencer reads as already reached.
    """
    for name, top in (("combine", 3), ("next_state", 3), ("count_target", 0xFFFF)):
        value = getattr(stage, name)
        if not 0 <= value <= top:
            raise ValueError(f"{label} {name} must be 0..{top}, got {value}")


def _compare_mode_available(caps: int, mode: int) -> bool:
    """Return True when a 4-bit compare mode is implemented by the bitstream."""
    return 0 <= mode <= 8 and bool(caps & (1 << mode))


def _validate_compare_mode(caps: int, mode: int, context: str) -> None:
    if not _compare_mode_available(caps, mode):
        raise ValueError(
            f"{context} compare mode {mode} is not available in this bitstream "
            f"(COMPARE_CAPS=0x{caps:03X}); rebuild with REL_COMPARE=1 for modes 2-5"
        )


def _sq_mode_register(caps: int, mode: int) -> int:
    """SQ_MODE register value for ``stor_qual_mode`` 0 (off), 1 (match), 2 (no match)."""
    if mode not in (0, 1, 2):
        raise ValueError(f"stor_qual_mode must be 0, 1, or 2, got {mode}")
    if mode == 0 or caps & _COMPARE_CAPS_SQ_MODE_PLUS1:
        return mode
    if mode == 2:
        return 1  # NEQ in the raw encoding
    raise ValueError(
        "store-when-match (stor_qual_mode=1) needs COMPARE_CAPS bit 22; "
        "this bitstream's storage qualifier cannot select EQ. Rebuild the core."
    )


def _dual_compare_available(caps: int) -> bool:
    """Legacy bitstreams omitted this flag but always had comparator B."""
    return not (caps & _COMPARE_CAP_SCHEMA) or bool(caps & _COMPARE_CAP_DUAL)


def _simple_trigger_stage(trigger: TriggerConfig) -> SequencerStage:
    """The one final sequencer stage equivalent to a plain *trigger*.

    A core built with TRIG_STAGES > 1 triggers only from its sequencer;
    TRIG_MODE/VALUE/MASK feed the single-stage path those builds bypass.

    ``count_target=0`` skips the count check.  The default of 1 means the
    same on current RTL, whose hit counter saturates; bitstreams from fcapz
    0.4.9 and earlier wrap the 16-bit counter, so after 65535 matches the
    external trigger gate held back, a target of 1 read as not reached for
    one sample.
    """
    if (trigger.value >> 32) or (trigger.mask >> 32):
        raise ValueError(
            "trigger value/mask exceed 32 bits; a multi-stage sequencer stage "
            "compares only the low 32 bits"
        )
    value, mask = trigger.value & 0xFFFF_FFFF, trigger.mask & 0xFFFF_FFFF
    eq, changed = 0, 8
    if trigger.mode == "value_match":
        return SequencerStage(cmp_mode_a=eq, value_a=value, mask_a=mask,
                              is_final=True, count_target=0)
    if trigger.mode == "edge_detect":
        return SequencerStage(cmp_mode_a=changed, value_a=value, mask_a=mask,
                              is_final=True, count_target=0)
    if trigger.mode == "both":
        return SequencerStage(cmp_mode_a=eq, value_a=value, mask_a=mask,
                              cmp_mode_b=changed, value_b=value, mask_b=mask,
                              combine=3, is_final=True, count_target=0)
    raise ValueError("invalid trigger mode")


def _validate_dual_compare(caps: int, stage: SequencerStage, context: str) -> None:
    if stage.combine != 0 and not _dual_compare_available(caps):
        raise ValueError(
            f"{context} uses comparator B but this bitstream was built with "
            f"DUAL_COMPARE=0 (COMPARE_CAPS=0x{caps:05X})"
        )


@dataclass
class TriggerConfig:
    """Comparator trigger: ``mode`` is ``value_match``, ``edge_detect`` or ``both``."""
    mode: str
    value: int
    mask: int


@dataclass
class ProbeSpec:
    """Named sub-signal within the packed sample word."""

    name: str
    width: int
    lsb: int = 0


@dataclass
class CaptureConfig:
    """Everything `Analyzer.configure` writes to the ELA before a capture."""
    pretrigger: int
    posttrigger: int
    trigger: TriggerConfig
    sample_width: int = 8
    depth: int = 1024
    sample_clock_hz: int = 100_000_000
    probes: List[ProbeSpec] = field(default_factory=list)
    channel: int = 0  # probe mux channel (0..NUM_CHANNELS-1)
    decimation: int = 0  # 0=every cycle, N=every N+1 cycles
    ext_trigger_mode: int = 0  # 0=disabled, 1=OR, 2=AND
    sequence: list[SequencerStage] | None = None  # trigger sequencer stages
    probe_sel: int = 0  # runtime probe mux slice index
    stor_qual_mode: int = 0    # 0=disabled; 1=store when match, 2=store when no match
    stor_qual_value: int = 0   # storage qualification comparison value
    stor_qual_mask: int = 0    # storage qualification mask
    startup_arm: bool = False  # runtime STARTUP_ARM register (0xD8): if True a
                               # soft reset re-arms the core. Distinct from the
                               # compile-time STARTUP_ARM RTL parameter, which
                               # sets the power-up (boot-armed) value.
    trigger_holdoff: int = 0   # sample-clock cycles to ignore triggers after arm/re-arm
    trigger_delay: int = 0     # post-trigger delay in sample-clock cycles
                               # (0..65535) — shifts the committed trigger
                               # sample N cycles after the trigger event,
                               # compensating for upstream pipeline latency
    rle: bool = False          # run-length capture (cores built with RLE_W):
                               # each stored entry is a sample plus how many
                               # sample clocks it held.  Pre/post-trigger
                               # lengths then count entries, not clocks.
    post_clocks: int = 0       # run-length only: also end the post-trigger
                               # window this many sample clocks after the
                               # trigger, if posttrigger entries have not
                               # ended it first (0 = no clock limit)

    probe_layout_id: int | None = None
    allow_probe_layout_mismatch: bool = False


@dataclass
class CaptureResult:
    """One capture read back by `Analyzer.capture`, with the config that made it."""
    config: CaptureConfig
    samples: List[int] = field(default_factory=list)
    overflow: bool = False
    timestamps: List[int] = field(default_factory=list)
    segment: int = 0  # which segment this result is from
    # Run-length capture: sample clocks each entry in ``samples`` held (empty
    # when the capture was not run-length).  The last entry is cut where the
    # capture ends: on the clock it starts (length 1) when posttrigger
    # entries end it, or on the post_clocks stop clock.  The signal may have
    # held longer.
    run_lengths: List[int] = field(default_factory=list)
    # Continuous capture (:meth:`Analyzer.stream_segments`) only: the
    # window's sequence number (modulo 2**24) since the arm, whether the
    # ring waited for the host before this window (so it does not follow
    # the previous one without a gap), and what the ring had lost to such
    # waits when it was read: stored samples with ``raw=True``, sample
    # clocks otherwise (saturating at 2**32 - 1).
    seq: int | None = None
    after_gap: bool = False
    lost: int = 0


def entry_start_clocks(result: CaptureResult) -> list[int]:
    """Sample clock, from the first entry, at which each entry starts.

    ``0 .. n-1`` when the capture is not run-length.
    """
    n = len(result.samples)
    if len(result.run_lengths) != n:
        return list(range(n))
    out: list[int] = []
    clock = 0
    for length in result.run_lengths:
        out.append(clock)
        clock += int(length)
    return out


def expand_run_lengths(result: CaptureResult, max_samples: int = 1 << 24) -> list[int]:
    """One sample per sample clock: each entry repeated for its run length.

    Returns ``result.samples`` unchanged when the capture is not run-length.
    Raises `ValueError` when the expansion would exceed ``max_samples``.
    """
    if len(result.run_lengths) != len(result.samples):
        return list(result.samples)
    total = sum(int(n) for n in result.run_lengths)
    if total > max_samples:
        raise ValueError(
            f"expanding the run lengths gives {total} samples, over max_samples={max_samples}"
        )
    out: list[int] = []
    for value, length in zip(result.samples, result.run_lengths):
        out.extend([value] * int(length))
    return out


def _vcd_id(code: int) -> str:
    # Keep existing single-character IDs until the last printable ASCII
    # character. VCD also allows multi-character identifier codes.
    return chr(code) if code <= ord("~") else f"v{code}"


def vcd_simulation_times(result: CaptureResult) -> list[int]:
    """Per-sample times for VCD ``#`` lines (``len(result.samples)`` entries).

    Without hardware timestamps this is ``0 .. n-1`` (one time unit per stored
    sample, matching the historical behaviour), or for a run-length capture
    each entry's start clock (:func:`entry_start_clocks`).

    With timestamps, values are **shifted by the first sample** so each dump
    starts at 0 while preserving relative spacing. Raw counters often jump
    between successive captures (continuous mode / live VCD reload); using
    absolute values as ``#`` time made the viewer timeline and timescale look
    broken. The ``timestamp`` wire in the VCD still carries raw hardware values.

    Times are forced **non-decreasing** so the file stays valid if the buffer
    has duplicate or slightly regressed counter values.
    """
    n = len(result.samples)
    ts = result.timestamps
    if ts and len(ts) == n:
        base = int(ts[0])
        out: list[int] = []
        last = -1
        for i in range(n):
            rel = int(ts[i]) - base
            t = max(rel, last + 1, 0)
            out.append(t)
            last = t
        return out
    return entry_start_clocks(result)


def _last_entry_clocks(result: CaptureResult) -> int:
    """Clocks the last entry stands for: its run length on a run-length
    capture, else one."""
    runs = result.run_lengths
    if runs and len(runs) == len(result.samples):
        return int(runs[-1])
    return 1


class CommandPendingError(RuntimeError):
    """The previous ARM or RESET has not reached the sample clock domain
    (``STATUS[4]`` still set), so the next one is not written: usually the
    sample clock is stopped or held in reset.  Retry once it runs."""


class CaptureChangedError(RuntimeError):
    """The capture under a readout changed while it was read: it was re-armed,
    or another session selected another segment (``SEG_START`` moved), so the
    samples and timestamps read may come from different captures."""


class LockLostError(RuntimeError):
    """The seam lock that :meth:`Analyzer.claim` took is no longer this
    client's: a hardware reset of the core cleared it, or another client broke
    it with a force release.  The core can be another client's by now, so
    nothing more is written; claim the lock and configure again."""


def _readable_settings(
    writes: list[tuple[int, int]], sample_width: int, features: int, caps: int
) -> list[tuple[int, int, int]]:
    """(address, value, bits to compare) of the :meth:`Analyzer.configure`
    writes that a core with ``CAPTURE_GEN`` reads back as written."""
    lane = (1 << min(32, sample_width)) - 1  # some cores drop the bits above
    bits = {
        _ADDR_PRETRIG: 0xFFFF_FFFF, _ADDR_POSTTRIG: 0xFFFF_FFFF, _ADDR_TRIG_MODE: 0x3,
        _ADDR_TRIG_VALUE: lane, _ADDR_TRIG_MASK: lane, _ADDR_CHAN_SEL: 0xFF,
        _ADDR_DECIM: 0xFF_FFFF, _ADDR_TRIG_EXT: 0x3, _ADDR_PROBE_SEL: 0xFF,
        _ADDR_STARTUP_ARM: 1, _ADDR_TRIG_HOLDOFF: 0xFFFF, _ADDR_TRIG_DELAY: 0xFFFF,
        _ADDR_RLE_CTRL: _RLE_CTRL_ENABLE, _ADDR_RLE_POST_CLKS: 0xFFFF_FFFF,
        _ADDR_STREAM_CTRL: _STREAM_CTRL_RING | _STREAM_CTRL_RAW,
        _ADDR_WIDE_SEL: 0xFF,
    }
    if features & _FEATURE_STOR_QUAL:
        bits.update({_ADDR_SQ_MODE: 0xF, _ADDR_SQ_VALUE: lane, _ADDR_SQ_MASK: lane})
    dual = bool(caps & _COMPARE_CAP_DUAL)
    stages = features & 0xF
    for stage in range(stages if stages > 1 else 0):
        base = _ADDR_SEQ_BASE + stage * _SEQ_STRIDE
        bits[base] = 0xFFFF_FFFF if dual else 0xFFFF_FC0F  # no comparator B fields
        bits.update({base + 4: lane, base + 8: lane})
        if dual:
            bits.update({base + 12: lane, base + 16: lane})
    # The last write to each address: WIDE_SEL is written several times.
    return [(addr, value, bits[addr]) for addr, value in dict(writes).items() if addr in bits]


class _SlotState(NamedTuple):
    """The core-manager slot an analyzer reads, with ``MGR_SLOT_EPOCH`` of
    that slot, ``MGR_EPOCH`` and the other controllers' ``MGR_ACTIVE``
    writes (``None`` without ``MGR_SELECT_COUNT``).  The last one changes
    whenever another controller selects a slot, so it is compared only
    across one operation, never from :meth:`Analyzer.configure` to a later
    one."""

    slot: int
    slot_epoch: int
    hub_epoch: int
    foreign_selects: int | None


class _Readout(NamedTuple):
    """What :meth:`Analyzer._readout_end` compares with at the end of a
    readout."""

    state: _SlotState | None
    tlr_count: int | None
    start_ptr: int | None
    capture_gen: int | None
    segment: int | None


def _selected_transaction(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._selected():
            return method(self, *args, **kwargs)

    return wrapper


def _burst_epoch_checked(method):
    """Check the epochs of a header-checked burst after it (see
    :meth:`Analyzer._check_burst_epochs`), then drop the header expectation so
    no later burst on this transport inherits it."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        transport = self.transport
        transport.last_burst_header = None
        try:
            result = method(self, *args, **kwargs)
            header = transport.last_burst_header
            if header is not None:
                self._check_burst_epochs(header, transport.burst_expect)
            return result
        finally:
            transport.burst_expect = None
            transport.last_burst_header = None

    return wrapper


def _window_limited(method):
    """Run *method* inside :meth:`Analyzer._window_limit`."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._window_limit():
            return method(self, *args, **kwargs)

    return wrapper


def _join_timestamp_words(raw: list[int], words_per: int, mask: int) -> list[int]:
    """Assemble little-endian 32-bit window words into timestamp values."""
    if words_per == 1:
        return [v & mask for v in raw]
    values = []
    for i in range(0, len(raw), words_per):
        val = 0
        for j in range(min(words_per, len(raw) - i)):
            val |= (raw[i + j] & 0xFFFFFFFF) << (j * 32)
        values.append(val & mask)
    return values


class Analyzer:
    """Host controller for one ELA core.

    ``chain`` is the BSCAN USER chain of its control interface and ``instance``
    the core-manager slot to select before every access (``None`` for a
    bitstream without a manager).
    """
    def __init__(
        self,
        transport: Transport,
        *,
        chain: int = 1,
        instance: int | None = None,
        manager: bool | None = None,
    ):
        """``manager`` states whether the core sits behind a core manager;
        ``None`` (the default) detects it from the hardware."""
        self.transport = transport
        self._chain = int(chain)
        self._instance = None if instance is None else int(instance)
        # The slot was bound by core type, not given: a new connection, which
        # may hold another image, binds it again.
        self._slot_bound_by_type = False
        self._manager_override = None if manager is None else bool(manager)
        self._config: CaptureConfig | None = None
        self._hw_timestamp_w: int = 0
        self._hw_rle_w: int = 0
        self._hw_num_segments: int = 1
        self._hw_compare_caps: int = 0
        self._window_unproven = False  # see _window_limit
        # Lanes of this capture that an unproven window returned as zeros,
        # and whether it returned anything else (see _read_window).
        self._window_zero_lanes: list[str] = []
        self._window_seen = False
        # What the core was when last armed: "idle", "done" (it held a finished
        # capture), or None when not known; "reset" or "startup" (STARTUP_ARM
        # may be set, see _reset_origin) while nothing but a reset has armed
        # it since.  For v0.4.x cores (see _warn_old_capture).
        self._armed_from: str | None = None
        # The STARTUP_ARM value the last configure() wrote (see _reset_origin).
        self._startup_arm_written: bool | None = None
        # Registers a window read changes for its own duration, with the value
        # they go back to: those not known to be back (see _read_window).
        self._window_dirty: dict[int, int] = {}
        # (MGR_CAPS, MGR_COUNT), read once per session.
        self._manager_caps: tuple[int, int] | None = None
        # MGR_DESC_CAPS per slot index.
        self._manager_slot_caps: dict[int, int] = {}
        self._manager_found: bool | None = None
        # Slot state when configure() finished; None without epochs.
        self._config_state: _SlotState | None = None
        # SEG_START of the readout in progress, for its burst headers.
        self._readout_start_ptr: int | None = None
        # CAPTURE_GEN right after this analyzer's arm; None when it did not
        # arm the capture there is now, or the core has no CAPTURE_GEN.
        self._armed_gen: int | None = None
        # (address, value, compared bits) of those settings, and whether the
        # trigger has some that cannot be read back (see _check_settings_held).
        self._config_readback: list[tuple[int, int, int]] = []
        self._config_write_only = False
        # CAPTURE_GEN this analyzer's own arms and resets account for.
        self._expected_gen: int | None = None
        # Its ARM and RESET writes that may have counted on top of that: the
        # transport failed before a read, or the write itself, showed it.
        self._uncertain_commands = 0
        # STREAM_CTRL ring bits this analyzer's stream has set, whether it is
        # this analyzer's to turn off, and CAPTURE_GEN then (see _end_own_ring).
        self._ring_ctrl = 0
        self._ring_armed = False
        self._ring_gen: int | None = None
        # Counts moves to another core (select_instance): a stream armed
        # before a move is not this analyzer's to poll, release or stop, even
        # where the new slot's session and CAPTURE_GEN match its own.
        self._core_moves = 0
        # CAPTURE_GEN at the start of the readout in progress (_read_window).
        self._readout_gen: int | None = None
        # The segment the readout in progress selected (None: no segments).
        self._readout_segment: int | None = None
        # Token of the seam lock this analyzer holds (_check_lock_held).
        self._lock_token: int | None = None

    @property
    def bscan_chain(self) -> int:
        """BSCAN USER chain used for this ELA control interface."""
        return self._chain

    @property
    def instance(self) -> int | None:
        """Core-manager slot selected before accesses, or ``None`` for legacy direct mode."""
        return self._instance

    def _select_chain(self) -> None:
        try:
            self.transport.select_chain(self._chain)
        except NotImplementedError:
            if self._chain != 1:
                raise

    def _slot_selection(self) -> SlotSelection | None:
        if self._instance is None:
            return None
        return SlotSelection(self._chain, _ADDR_MGR_ACTIVE, self._instance)

    @contextmanager
    def _selected(self) -> Iterator[None]:
        """Hold the transport, on this core's chain, with every access in the
        body reaching this core's slot (see :meth:`Transport.slot_scope`).

        A slot-less analyzer runs with no selection, never with the slot of
        a controller that called it.
        """
        with self.transport.slot_scope(self._slot_selection(), chain=self._chain):
            yield

    def pin_active_slot(self) -> None:
        """Deprecated: use :meth:`bind_manager_slot`, which this calls.

        It used to bind the slot the manager had active, which another session
        or tool may have moved to an EIO. It now binds the first capture slot."""
        self.bind_manager_slot()

    def select_instance(self, instance: int | None) -> None:
        """Select a core-manager slot for subsequent analyzer operations.

        ``None`` leaves the active slot untouched and preserves legacy direct-ELA
        behavior for bitstreams without a manager.  Moving to another slot
        drops the capture configuration: call :meth:`configure` again.  It also
        ends the checks of a lock claimed there: :meth:`release` it first.  If
        the slot is refused, this analyzer keeps the old one and its
        configuration.  The hub is left on the slot, so raw transport accesses
        that follow reach it until another controller selects another one.
        """
        with self.transport.transaction_lock():
            new_instance = None if instance is None else int(instance)
            old_instance, self._instance = self._instance, new_instance
            try:
                self._enter_slot()
            except BaseException:
                self._instance = old_instance
                raise
            self._slot_bound_by_type = False
            if not self._same_core(new_instance, old_instance):
                # The configuration and geometry belong to the old slot; a
                # capture read with them would misread the new slot's data.
                self._config = None
                self._config_state = None
                self._armed_gen = None
                self._armed_from = None
                self._ring_ctrl = 0
                self._ring_armed = False
                self._core_moves += 1
                self._hw_timestamp_w = 0
                self._hw_num_segments = 1
                self._hw_compare_caps = 0
                self._lock_token = None  # the old slot's
            self._manager_caps = None
            self._manager_slot_caps = {}
            self._manager_found = None

    def _same_core(self, a: int | None, b: int | None) -> bool:
        """Whether two ``instance`` values name one core.  A transport that
        reaches a single core has it at slot 0, with or without the number."""
        if getattr(self.transport, "standalone_core", False):
            return (a or 0) == (b or 0)
        return a == b

    def _enter_slot(self) -> None:
        """Leave the hub on this analyzer's slot; raises if it is refused."""
        with self._selected():
            sel = self._slot_selection()
            if sel is not None and self.transport.atomic_slot_select:
                # An atomic backend selects inside each access only: write
                # the slot once more, as a backend that selects on entry
                # does.  Nothing is written on an unidentified chain.
                self.transport.select_manager_instance_cached(
                    sel.chain, sel.active_addr, sel.slot
                )

    def speaks_register_protocol(self, base_addr: int = 0) -> bool:
        """Whether VERSION at *base_addr* answers with an ELA or EIO identity.

        Gate any manager probe on this.  A ``0xF000`` read puts a
        manager-address frame into whatever DR the chain has, and on an
        EJTAG-AXI chain that frame decodes as burst write data; a VERSION read
        is the frame every identity check already sends first.  Behind a
        manager address 0 reaches the active slot, an ELA or an EIO.
        """
        with self._selected():
            core_id = int(self.transport.read_reg(base_addr | _ADDR_VERSION)) & 0xFFFF
        return core_id in (_ELA_CORE_ID, _EIO_CORE_ID)

    def check_probe_layout(self, expected: int, *, allow_mismatch: bool = False) -> int:
        """Check a stamped map against this ELA, including unstamped hardware."""
        if type(expected) is not int or not 0 < expected <= 0xFFFFFFFF:
            raise ValueError("probe layout ID must be a nonzero unsigned 32-bit integer")
        with self._selected():
            actual = int(self.transport.read_reg(_ADDR_BUILD_ID)) & 0xFFFFFFFF
        if actual != expected:
            message = (
                f"probe map expects layout 0x{expected:08X}, "
                f"but FPGA reports 0x{actual:08X}"
                + (" (unstamped)" if actual == 0 else "")
            )
            if not allow_mismatch:
                raise ProbeLayoutMismatch(message)
            _log.warning("%s; continuing with the override", message)
        return actual

    def bind_manager_slot(self) -> None:
        """Bind to the first ELA slot, or the first AXI monitor if there is no ELA.

        Without a slot every access reaches whichever slot the manager has
        active, which another session or tool may have moved to an EIO.  An
        analyzer that already has a slot, or a chain without a manager, is
        left as it is.  Slot 0 is used if there is no capture slot.
        """
        with self.transport.transaction_lock():
            if self._instance is not None:
                return
            slot = self._manager_ela_slot()
            if slot is not None:
                self.select_instance(slot)
                self._slot_bound_by_type = True

    def _manager_ela_slot(self) -> int | None:
        """The slot :meth:`bind_manager_slot` binds, or ``None`` for a chain
        without a manager."""
        if not self.speaks_register_protocol() or not self._behind_manager():
            return None
        slot = CoreManager(self.transport, chain=self._chain)._first_capture_slot()
        return 0 if slot is None else slot

    def connect(self) -> None:
        """Connect the transport and select this analyzer's chain and slot.

        An analyzer with no slot on a chain with a core manager is bound to
        the manager's first capture slot (see :meth:`bind_manager_slot`), never
        left on whichever slot the manager has active.  A slot bound that way
        is looked up again: the new connection may hold another image.  The
        configuration is kept only when the slot is the same.

        This opens the transport, replacing a session it already holds: a
        second Analyzer on a shared transport uses :meth:`attach` instead.
        """
        self._open(connect_transport=True)

    def attach(self) -> None:
        """Use an already-connected transport (shared with another Analyzer or
        controller): as :meth:`connect`, without :meth:`Transport.connect`,
        so the transport's session (and its xsdb, OpenOCD socket or serial
        port) stays as it is."""
        self._open(connect_transport=False)

    def _open(self, *, connect_transport: bool) -> None:
        with self.transport.transaction_lock():
            self._select_chain()
            if connect_transport:
                self.transport.connect()
                self.transport.forget_manager_chains()
            self._manager_caps = None
            self._manager_slot_caps = {}
            self._manager_found = None
            self._armed_from = None  # another session may have armed it since
            # Or reconfigured it, or the connect reprogrammed it to its build
            # default: STARTUP_ARM is not known until configure() writes it.
            self._startup_arm_written = None
            if self._slot_bound_by_type:
                bound, self._instance = self._instance, None
                try:
                    slot = self._manager_ela_slot()
                finally:
                    self._instance = bound
                self.select_instance(slot)
                self._slot_bound_by_type = slot is not None
            else:
                self.bind_manager_slot()
            with self._selected():
                pass

    def close(self, *, fast: bool = False) -> None:
        """Close the JTAG transport. ``fast=True`` skips long waits (e.g. Ctrl+C)."""
        if fast:
            closer = getattr(self.transport, "close_fast", None)
            if callable(closer):
                closer()
                return
        self.transport.close()

    def _wait_ctrl_cmd_idle(self, deadline: float | None = None) -> int:
        """Wait until the core has taken the last CTRL ARM / RESET, and return
        the STATUS that shows it.

        The core snapshots the settings on each ARM / RESET write, and the
        sample side reads that snapshot when the command reaches it; a second
        ARM / RESET before then would replace settings the first still needs
        (STATUS[4] is set meanwhile), and a second toggle of the same kind
        would cancel the first.  Raises :class:`CommandPendingError` after
        ``_CTRL_CMD_SETTLE_S``, or at the monotonic *deadline* if that comes
        first, as with a stopped sample clock, without writing.
        """
        start = limit = None
        while (status := int(self.transport.read_reg(_ADDR_STATUS))) & _STATUS_CMD_BUSY:
            now = time.monotonic()
            if start is None:
                start = now
                limit = now + _CTRL_CMD_SETTLE_S
                if deadline is not None:
                    limit = min(limit, deadline)
            if now >= limit:
                raise CommandPendingError(
                    f"the previous ARM/RESET has not reached the sample clock "
                    f"after {now - start:.2f} s (STATUS[4] still set): "
                    "is the sample clock running and out of reset?"
                )
            time.sleep(_CTRL_CMD_POLL_S)
        return status

    def _reset_origin(self) -> str:
        """What a reset leaves for :meth:`arm` to classify: ``"reset"``, or
        ``"startup"`` when STARTUP_ARM may be set (configure() wrote it on,
        or the analyzer is not configured).  The core then arms itself, and a
        STATUS of 0 read later can be that arm still on its way, so the next
        arm is not known to start from idle.  Taken from the value written,
        not from the config object, which the caller can change later."""
        if self._config is not None and self._startup_arm_written is False:
            return "reset"
        return "startup"

    def _reset_arms(self) -> bool:
        """Whether a reset arms a core with ``CAPTURE_GEN``: STARTUP_ARM as
        :meth:`configure` wrote it, or as the core has it if this session did
        not write it (see :meth:`_open`)."""
        if self._startup_arm_written is None and self._capture_gen() is not None:
            return bool(self.transport.read_reg_stable(_ADDR_STARTUP_ARM) & 1)
        return bool(self._startup_arm_written)

    @_selected_transaction
    def reset(self) -> None:
        """Soft-reset the ELA capture state (CTRL reset bit).

        The core re-arms at once if the runtime STARTUP_ARM register is set
        (``CaptureConfig.startup_arm=True``); use :meth:`force_idle` when the
        next step needs a verified idle core.  Raises
        :class:`CommandPendingError` if the previous ARM or RESET never
        reaches the sample clock.  Ends a :meth:`stream_segments` of this
        analyzer.  With ``startup_arm=True`` this arms, so it raises
        :class:`CaptureChangedError` as :meth:`arm` does if the core no longer
        holds the settings or another controller arms or resets it at the same
        time, and the capture read later must be this one.  Raises
        :class:`LockLostError` if a lock this analyzer claimed is gone.
        """
        self._check_lock_held()
        state = self._slot_state()
        self._end_own_ring()
        before = None
        if self._config is not None and self._reset_arms():
            before = self._capture_gen()
            self._check_settings_held(before)
        self._wait_ctrl_cmd_idle()
        self._check_lock_held()  # again: it can go during the wait
        self._armed_gen = None
        self._armed_from = None
        self._write_own_reset()
        self._armed_from = self._reset_origin()
        after = None if before is None else self._capture_gen()
        if state is not None:
            after_state = self._slot_state()
            if after_state != state:
                raise ManagerResetError(
                    "the core manager changed during reset() (slot, slot epoch, "
                    f"hub epoch, other controllers' selects {tuple(state)} "
                    f"before, {tuple(after_state)} after): the reset may have gone to "
                    "another slot"
                )
        if before is not None:
            self._armed_gen = self._own_generation("reset", before, after)

    def force_idle(
        self,
        timeout: float = 1.0,
        poll_interval: float = 0.01,
        max_resets: int = 3,
    ) -> None:
        """Drive the core to a *verified* idle state before arming.

        A bitstream built with ``STARTUP_ARM=1`` (e.g. the Arty example) comes
        up already armed -- it may even be triggered/done -- before the host
        issues a single command. Arming and capturing on top of that yields a
        valid but *unexpected* window. ``force_idle`` issues a soft reset and
        confirms the core actually settled to idle (armed=0, triggered=0,
        done=0) so the next capture is deterministic.

        This is a *soft* reset only: it clears the sample-domain capture FSM
        (armed/triggered/done and the buffer pointers). It does **not** touch
        configuration registers, so the canonical sequence is::

            a.configure(cfg)   # cfg.startup_arm defaults False, clearing the
                               # runtime STARTUP_ARM register (addr 0xD8)
            a.force_idle()
            a.arm()
            result = a.capture()

        Note the boot-armed behavior comes from the *compile-time* ``STARTUP_ARM``
        RTL parameter, which seeds the auto-arm flag at configuration time and
        cannot be changed from the host. :meth:`configure` instead clears the
        *runtime* STARTUP_ARM register (addr 0xD8), which overrides that flag for
        subsequent resets.

        A startup-armed core re-loads its auto-arm flag from that register on
        every soft reset. Current cores take the register with the reset write,
        but on older ones a single reset can race the configuration
        clock-domain crossing and come back still armed. ``force_idle`` polls
        STATUS after the reset and, if the core re-armed, resets again -- by which
        point the runtime STARTUP_ARM register cleared by :meth:`configure` has
        crossed into the sample domain -- up to ``max_resets`` times.

        Timing assumption: a STATUS read round-trips over JTAG far slower than
        the core's reset-to-re-arm latency (a few sample clocks), so the
        first post-reset STATUS read reliably observes the settled state. This
        holds for any practical sample clock; only a sample clock so slow that a
        full JTAG access spans fewer than ~5 sample cycles could read a
        transient idle before a pending re-arm propagates.

        Note this is intentionally lossy: it discards any in-flight or
        startup-armed capture. Workflows that *want* the from-boot capture
        (including tests that validate ``STARTUP_ARM`` behavior) should not call
        it and should use :meth:`reset`/:meth:`arm` directly.

        Args:
            timeout: overall budget, in seconds, to reach idle across all resets.
            poll_interval: STATUS poll spacing in seconds.
            max_resets: maximum soft resets to attempt.

        Raises:
            RuntimeError: if the core is still busy after ``max_resets`` resets
                (e.g. ``STARTUP_ARM`` is still enabled because :meth:`configure`
                was not called first).
            CommandPendingError: (a ``RuntimeError``) if a previous ARM /
                RESET has not reached the sample clock within ``timeout`` (at
                most ``_CTRL_CMD_SETTLE_S``); no further reset is written.
            LockLostError: if a lock this analyzer claimed is gone.
        """
        read_status = self.transport.read_reg_stable
        deadline = time.monotonic() + timeout
        last_status = -1
        attempt = 0
        for attempt in range(max(1, max_resets)):
            with self._selected():
                self._check_lock_held()
                self._end_own_ring()
                self._wait_ctrl_cmd_idle(deadline)
                self._check_lock_held()  # again: it can go during the wait
                self._armed_gen = None
                self._armed_from = None
                self._write_own_reset()
                self._armed_from = self._reset_origin()
            # A re-armed core (startup-arm CDC race) will not clear on its own,
            # so cap each attempt's wait and fall through to another reset.
            attempt_deadline = time.monotonic() + _FORCE_IDLE_SETTLE_S
            while True:
                with self._selected():
                    last_status = read_status(_ADDR_STATUS)
                # STATUS[4] too: a RESET (or its startup arm) still on its
                # way would change the state after this read.
                if (last_status & (_STATUS_BUSY | _STATUS_CMD_BUSY)) == 0:
                    return
                now = time.monotonic()
                if now >= deadline:
                    break
                # Only a core that took the RESET and re-armed gets another;
                # one sent while STATUS[4] is set would cancel this one.
                if now >= attempt_deadline and not last_status & _STATUS_CMD_BUSY:
                    break
                time.sleep(poll_interval)
            if time.monotonic() >= deadline:
                break
        raise RuntimeError(
            f"force_idle: core still busy after {attempt + 1} reset(s); "
            f"last STATUS=0x{last_status & 0xFFFFFFFF:08x} "
            f"(armed={bool(last_status & _STATUS_ARMED)}, "
            f"triggered={bool(last_status & _STATUS_TRIGGERED)}, "
            f"done={bool(last_status & _STATUS_DONE)}, "
            f"cmd_busy={bool(last_status & _STATUS_CMD_BUSY)}). "
            f"If the core keeps re-arming, the runtime STARTUP_ARM register is "
            f"still set -- call configure() (startup_arm=False) before force_idle()."
        )

    # ---- Advisory ownership lock (rtl/fcapz_seam_lock.v) ----------------
    #
    # The lock is ADVISORY. It serializes *cooperating* clients -- a host and an
    # on-chip CPU that both call these methods -- and nothing else. The seam
    # carries no master identity and AMD PG247 states SmartConnect IDs cannot
    # supply one, so an uncooperative driver is not excluded. See
    # rtl/fcapz_seam_lock.v for the full contract.

    def _lock_read(self, addr: int) -> int:
        """Read a lock register with the stale-tolerant accessor.

        JTAG reads are stale-first, and the claim readback is the one read where
        a stale value is actively dangerous: if we held this token earlier, a
        stale read after a *lost* re-claim shows our own token and we conclude we
        won -- then write configuration over another owner’s capture. That is
        precisely the race the lock exists to prevent, so use the transport's
        stable accessor here, as in force_idle().
        """
        return self.transport.read_reg_stable(addr) & 0xFFFFFFFF

    def lock_supported(self) -> bool:
        """True if this bitstream was built with ``LOCK_EN=1``.

        COMPARE_CAPS bit 31 exists precisely so "lock not implemented" is
        distinguishable from "lock free": without it a claimant could read a
        free lock as a win. CAPS must read the lock's magic too; on a
        ``LOCK_EN=0`` build that address is a DATA-window word, so it is never
        trusted alone.
        """
        with self._selected():
            if not self._lock_read(_ADDR_COMPARE_CAPS) & _COMPARE_CAPS_SEAM_LOCK:
                return False
            return self._lock_read(_ADDR_LOCK_CAPS) == _LOCK_CAPS_MAGIC

    def lock_owner(self) -> int:
        """Current owner token, or 0 if free. Meaningless unless :meth:`lock_supported`."""
        with self._selected():
            return self._lock_read(_ADDR_LOCK)

    def claim(
        self,
        token: int,
        *,
        timeout: float = 1.0,
        poll_interval: float = 0.01,
    ) -> None:
        """Take the advisory lock, or raise.

        The claim is a test-and-set write followed by a readback, and the
        readback is where the subtlety lives:

        * an exact match on ``token`` means we own it;
        * a **different non-zero** token means we lost -- another client holds it;
        * **zero** does NOT mean we lost. It means the claim has not landed yet
          (the read overtook the write, or the write is still in the adapter).
          Treating 0 as a loss leaks the lock, so this retries until the timeout.

        Raises:
            ValueError: if ``token`` does not fit 32 bits, or is reserved for
                "free" or force release.
            RuntimeError: if the lock is absent (``LOCK_EN=0``) or held by
                another client when the timeout expires.

        A claim that fails without seeing another owner, such as a readback
        that raises, may still have landed. It is released before raising,
        unless this analyzer held the lock already.

        A hardware reset of the core frees the lock without telling its owner.
        Until :meth:`release`, :meth:`configure`, :meth:`force_idle`,
        :meth:`reset`, :meth:`arm` and :meth:`stream_segments` therefore check
        that ``token`` still owns it, and raise :class:`LockLostError` before
        writing anything if not.
        """
        token = self._check_lock_token("claim", token)
        if token == 0:
            raise ValueError("claim: token 0 is reserved for 'lock free'")
        if token == _LOCK_FORCE_KEY:
            raise ValueError("claim: token 0x464f5243 is reserved for force release")
        if not self.lock_supported():
            raise RuntimeError(
                "claim: this bitstream has no seam lock. Build with LOCK_EN=1 to enable it."
            )
        held = self._lock_token == token
        deadline = time.monotonic() + timeout
        owner = 0
        try:
            while True:
                with self._selected():
                    self.transport.write_reg(_ADDR_LOCK, token)
                    owner = self._lock_read(_ADDR_LOCK)
                if owner == token:
                    self._lock_token = token
                    return
                if not time.monotonic() < deadline:  # also for a NaN timeout
                    break
                time.sleep(poll_interval)
        except BaseException:
            if not held:
                self._release_after_error(token)
            raise
        if owner == 0:
            if not held:
                self._release_after_error(token)
            raise RuntimeError(
                f"claim: token 0x{token:08x} never landed within {timeout}s "
                f"(LOCK still reads 0). The write path may be stalled."
            )
        raise RuntimeError(
            f"claim: lock is held by 0x{owner:08x}, not 0x{token:08x}. "
            f"Another client owns this core; do not touch its registers."
        )

    def _check_lock_held(self) -> None:
        """Raise :class:`LockLostError` if this analyzer claimed the lock and no
        longer owns it.  Costs nothing without a claim."""
        if self._lock_token is None:
            return
        owner = self.lock_owner()
        if owner != self._lock_token:
            raise LockLostError(
                f"the lock claimed with token 0x{self._lock_token:08x} is gone "
                f"(LOCK reads 0x{owner:08x}): the core was reset, or another client "
                "broke the lock. Claim it and configure() again"
            )

    @staticmethod
    def _check_lock_token(action: str, token: int) -> int:
        """Refuse a token the 32-bit register would cut short: what is left
        could be another client's token."""
        token = operator.index(token)  # int() would round 1.9 to another token
        if not 0 <= token <= 0xFFFFFFFF:
            raise ValueError(f"{action}: token {token:#x} does not fit 32 bits")
        return token

    def _release_after_error(self, token: int) -> None:
        """Release a claim, which may not have landed, keeping the caller's
        error.  The RTL ignores the release if another client owns the lock."""
        try:
            self.release(token)
        except Exception as exc:  # noqa: BLE001 - the caller's own error is the one to report
            _log.warning(
                "could not release lock token 0x%08x after an error: %s", token, exc
            )

    def release(self, token: int) -> None:
        """Release a lock we hold. A non-owner token is ignored by the RTL.

        The claim is over for this analyzer even if the write raises; the core
        may then still hold the lock, so release it again.
        """
        token = self._check_lock_token("release", token)
        if token == _LOCK_FORCE_KEY:
            raise ValueError("release: token 0x464f5243 is reserved for force release")
        try:
            with self._selected():
                self.transport.write_reg(_ADDR_LOCK_REL, token)
        finally:
            if token == self._lock_token:
                self._lock_token = None

    def force_release(self) -> None:
        """Break the lock regardless of owner.

        This is REVOCATION, not safe takeover: the evicted owner may still have
        writes in flight and is not told; an analyzer finds out at its next
        checked step (:class:`LockLostError`). Any client can do it, so it is not a
        privilege. Quiesce the previous owner before calling this.
        """
        with self._selected():
            self.transport.write_reg(_ADDR_LOCK_REL, _LOCK_FORCE_KEY)
        self._lock_token = None

    @contextmanager
    def owned(self, token: int, **claim_kwargs):
        """Hold the lock for a whole capture operation.

        The unit of exclusion is the *operation*, not the register access:
        configure, force_idle, arm, wait and sample readback must all happen
        under one claim, or another client can arm between our configure and our
        arm and we read back its window::

            with a.owned(0x4A544147):
                a.configure(cfg)
                a.force_idle()
                a.arm()
                result = a.capture()

        With ``token`` held already, by an outer :meth:`owned` or a
        :meth:`claim`, this only checks that it still is, and leaves the
        release to whoever claimed it.
        """
        if self._lock_token == self._check_lock_token("owned", token):
            self._check_lock_held()
            yield self
            return
        self.claim(token, **claim_kwargs)
        try:
            yield self
        except BaseException:
            self._release_after_error(token)
            raise
        self.release(token)

    def claim_and_idle(self, token: int, config: CaptureConfig, **claim_kwargs) -> None:
        """Claim the lock, apply ``config``, and bring the core to verified idle.

        Use a configuration with ``startup_arm=False`` so the core can settle
        in idle. Configuration or idle failures, and a lock lost on the way
        (:class:`LockLostError`), release the claim, unless this analyzer held
        ``token`` before. On success
        the caller holds the lock until :meth:`release`. Use :meth:`owned` to
        manage ownership for a whole capture with a context manager.
        """
        if config.startup_arm:
            raise ValueError("claim_and_idle requires startup_arm=False")
        held = self._lock_token == self._check_lock_token("claim", token)
        self.claim(token, **claim_kwargs)
        try:
            self.configure(config)
            self.force_idle()
            self._check_lock_held()
        except BaseException:
            if not held:
                self._release_after_error(token)
            raise

    @staticmethod
    def _validate_probes(probes: List[ProbeSpec], sample_width: int) -> None:
        occupied: set[int] = set()
        for probe in probes:
            if not probe.name:
                raise ValueError("probe name must be non-empty")
            if probe.width <= 0:
                raise ValueError(f"probe '{probe.name}' width must be > 0")
            if probe.lsb < 0:
                raise ValueError(f"probe '{probe.name}' lsb must be >= 0")
            msb = probe.lsb + probe.width
            if msb > sample_width:
                raise ValueError(
                    f"probe '{probe.name}' exceeds sample width {sample_width}"
                )
            for bit in range(probe.lsb, msb):
                if bit in occupied:
                    raise ValueError(f"probe '{probe.name}' overlaps another probe")
                occupied.add(bit)

    @_selected_transaction
    def configure(self, config: CaptureConfig) -> None:
        """Validate ``config`` and write it to the core; does not arm.

        Raises `ValueError` if the window does not fit ``depth`` or a field is
        out of range for the core (a nonzero ``trigger_delay`` or
        ``trigger_holdoff`` that does not read back, as on
        ``fcapz_ela_tiny``), and :class:`ManagerResetError` if the
        core's core-manager slot is held in reset, or was reset (or, with no
        ``instance``, the hub's active slot moved) while it was written,
        including a reset that cleared one of those two settings.  A
        configure that raises leaves the analyzer unconfigured: the core may
        hold part of the new configuration.  Raises :class:`LockLostError` if a
        lock this analyzer claimed is gone.
        """
        self._config = None
        self._config_state = None
        self._armed_gen = None
        self._expected_gen = None
        self._uncertain_commands = 0
        self._startup_arm_written = None
        if config.pretrigger < 0 or config.posttrigger < 0:
            raise ValueError("pretrigger/posttrigger must be >= 0")
        if config.pretrigger + config.posttrigger + 1 > config.depth:
            raise ValueError("pre+post+1 exceeds configured depth")
        if config.sample_clock_hz <= 0:
            raise ValueError("sample_clock_hz must be > 0")
        if not (0 <= config.trigger_delay <= 0xFFFF):
            raise ValueError(
                f"trigger_delay must be 0..65535, got {config.trigger_delay}"
            )
        if not (0 <= config.trigger_holdoff <= 0xFFFF):
            raise ValueError(
                f"trigger_holdoff must be 0..65535, got {config.trigger_holdoff}"
            )
        if config.post_clocks < 0:
            raise ValueError(f"post_clocks must be >= 0, got {config.post_clocks}")
        if config.post_clocks and not config.rle:
            raise ValueError("post_clocks needs run-length capture (rle=True)")

        self._validate_probes(config.probes, config.sample_width)
        if config.probe_layout_id is not None:
            self.check_probe_layout(
                config.probe_layout_id,
                allow_mismatch=config.allow_probe_layout_mismatch,
            )

        self._check_lock_held()

        # Writes to a slot held in reset are lost; a reset during them loses
        # some, and a hub reset sends the rest to slot 0.  The slot state
        # before and after says which (BUG-234/235/240).
        state_before = self._slot_state()
        if state_before is not None and state_before.slot_epoch & 1:
            raise ManagerResetError(
                f"the ELA's core-manager slot {state_before.slot} is held in reset "
                f"(MGR_SLOT_EPOCH {state_before.slot_epoch} is odd): a "
                "configuration written now is lost"
            )

        # Validate host config against the synthesized core to avoid silent
        # mismatch between CLI defaults and FPGA bitstream parameters.
        _read = self.transport.read_reg_stable
        hw_sample_w = int(_read(_ADDR_SAMPLE_W))
        hw_depth = int(_read(_ADDR_DEPTH))
        hw_num_chan = max(1, int(_read(_ADDR_NUM_CHAN)))
        if config.sample_width != hw_sample_w:
            raise ValueError(
                f"sample_width mismatch: config={config.sample_width}, hw={hw_sample_w}"
            )
        if config.depth != hw_depth:
            raise ValueError(f"depth mismatch: config={config.depth}, hw={hw_depth}")
        if not (0 <= config.channel < hw_num_chan):
            raise ValueError(
                f"channel out of range: config={config.channel}, hw_num_channels={hw_num_chan}"
            )

        # Auto-detect hw capabilities
        hw_features = int(_read(_ADDR_FEATURES))
        hw_trig_stages = hw_features & 0xF  # bits[3:0]
        raw_compare_caps = int(_read(_ADDR_COMPARE_CAPS))
        self._hw_compare_caps = raw_compare_caps
        hw_compare_caps = raw_compare_caps or _COMPARE_CAPS_LEGACY_FULL
        # Without the qualifier SQ_MODE is not decoded, and the capture would
        # store every sample while the caller believes it was filtered.
        if config.stor_qual_mode and not hw_features & _FEATURE_STOR_QUAL:
            raise ValueError(
                "storage qualification not present in this bitstream (STOR_QUAL=0)"
            )
        # Likewise for these: a core built without one drops the write and
        # keeps every sample, ignores trigger_in or keeps the fixed probe.
        if config.decimation and not hw_features & _FEATURE_DECIM:
            raise ValueError("decimation not present in this bitstream (DECIM_EN=0)")
        if config.ext_trigger_mode and not hw_features & _FEATURE_EXT_TRIG:
            raise ValueError(
                "external trigger not present in this bitstream (EXT_TRIG_EN=0)"
            )
        if config.probe_sel and not int(_read(_ADDR_PROBE_MUX_W)):
            raise ValueError("probe mux not present in this bitstream (PROBE_MUX_W=0)")
        sq_mode = _sq_mode_register(raw_compare_caps, config.stor_qual_mode)
        self._hw_timestamp_w = int(_read(_ADDR_TIMESTAMP_W))
        self._hw_num_segments = max(1, int(_read(_ADDR_NUM_SEGMENTS)))
        hw_rle_w = int(_read(_ADDR_RLE_W))
        self._hw_rle_w = hw_rle_w if 0 < hw_rle_w <= _RLE_MAX_W else 0
        if config.rle:
            # Checked before any write, like the SQ mode above.
            if not self._hw_rle_w:
                raise ValueError(
                    "run-length capture not present in this bitstream (RLE_W=0)"
                )
            if config.decimation:
                raise ValueError("run-length capture cannot be combined with decimation")
            if config.stor_qual_mode:
                raise ValueError(
                    "run-length capture cannot be combined with storage qualification"
                )

        # Segment depth check
        if self._hw_num_segments > 1:
            seg_depth = config.depth // self._hw_num_segments
            if config.pretrigger + config.posttrigger + 1 > seg_depth:
                raise ValueError(
                    f"pre+post+1 exceeds segment depth {seg_depth}"
                )

        sequence = config.sequence
        if sequence is None and hw_trig_stages > 1:
            # A multi-stage core ignores TRIG_MODE/VALUE/MASK, so a plain
            # trigger left in them would arm whatever sequence the core last
            # held (after reset, one that never fires).  Program it as stage 0.
            sequence = [_simple_trigger_stage(config.trigger)]

        if sequence is not None:
            # All of it before any write: a sequence refused halfway would
            # leave the core holding settings this Analyzer does not know.
            # TRIG_STAGES=1 is the simple trigger: the core drops the stage
            # writes and fires on TRIG_VALUE/MASK instead.
            if hw_trig_stages < 2:
                raise ValueError(
                    "trigger sequencer not present in this bitstream "
                    f"(TRIG_STAGES={hw_trig_stages})"
                )
            if len(sequence) > hw_trig_stages:
                raise ValueError(
                    f"sequence has {len(sequence)} stages but hw supports "
                    f"only {hw_trig_stages}"
                )
            for idx, stage in enumerate(sequence):
                _validate_stage_fields(stage, f"stage {idx}")
                _validate_compare_mode(hw_compare_caps, stage.cmp_mode_a, f"stage {idx} A")
                _validate_compare_mode(hw_compare_caps, stage.cmp_mode_b, f"stage {idx} B")
                _validate_dual_compare(hw_compare_caps, stage, f"stage {idx}")

        mode_bits = 0
        if config.trigger.mode in ("value_match", "both"):
            mode_bits |= _TRIG_VALUE_MATCH
        if config.trigger.mode in ("edge_detect", "both"):
            mode_bits |= _TRIG_EDGE_DETECT
        if mode_bits == 0:
            raise ValueError("invalid trigger mode")
        wide = bool(hw_compare_caps & _COMPARE_CAPS_WIDE_TRIG)
        if not wide and ((config.trigger.value >> 32) or (config.trigger.mask >> 32)):
            raise ValueError(
                "trigger value/mask exceed 32 bits but this core lacks "
                "WIDE_TRIG (COMPARE_CAPS bit 18); only the low 32 bits of "
                "comparator A are programmable"
            )

        writes: list[tuple[int, int]] = []
        writes.append((_ADDR_PRETRIG, config.pretrigger))
        writes.append((_ADDR_POSTTRIG, config.posttrigger))
        writes.append((_ADDR_TRIG_MODE, mode_bits))
        writes.append((_ADDR_TRIG_VALUE, config.trigger.value & 0xFFFF_FFFF))
        writes.append((_ADDR_TRIG_MASK, config.trigger.mask & 0xFFFF_FFFF))
        # Comparator A above the low 32 bits.  On a WIDE_TRIG core the comparator
        # is full SAMPLE_W-wide in silicon and takes its value/mask from the wide
        # window (word 0 mirrors TRIG_VALUE/MASK, written above).  We must program
        # EVERY high word on every configure -- not only when value/mask exceed
        # 32 bits -- so the upper comparator bits reflect the requested trigger
        # instead of a stale/reset value.  Otherwise an all-zero mask (immediate /
        # always-true) trigger leaves the upper mask bits set, so the trigger is
        # not actually always-true and never fires (the capture never completes).
        if wide:
            words = (config.sample_width + 31) // 32
            for k in range(1, words):
                writes.append((_ADDR_WIDE_SEL, (k << 4) | 0))  # value word k
                writes.append((
                    _ADDR_WIDE_DATA, (config.trigger.value >> (32 * k)) & 0xFFFF_FFFF
                ))
                writes.append((_ADDR_WIDE_SEL, (k << 4) | 1))  # mask word k
                writes.append((
                    _ADDR_WIDE_DATA, (config.trigger.mask >> (32 * k)) & 0xFFFF_FFFF
                ))
        writes.append((_ADDR_CHAN_SEL, config.channel))
        writes.append((_ADDR_DECIM, config.decimation))
        writes.append((_ADDR_TRIG_EXT, config.ext_trigger_mode))
        writes.append((_ADDR_PROBE_SEL, config.probe_sel))
        startup_arm = bool(config.startup_arm)
        writes.append((_ADDR_STARTUP_ARM, int(startup_arm)))
        writes.append((_ADDR_TRIG_HOLDOFF, config.trigger_holdoff))
        writes.append((_ADDR_TRIG_DELAY, config.trigger_delay))
        if raw_compare_caps & _COMPARE_CAPS_DATA_OFFSET:
            # A paged read puts it back to 0, but not one cut short.
            writes.append((_ADDR_DATA_OFFSET, 0))
        if raw_compare_caps & _COMPARE_CAPS_STREAM:
            # Taken on arm: a ring left on by an earlier stream would turn
            # the next segmented capture into one that never ends.
            writes.append((_ADDR_STREAM_CTRL, 0))
        # Always written, so mode 0 turns off a qualifier left by an earlier
        # capture.
        writes.append((_ADDR_SQ_MODE, sq_mode))
        writes.append((_ADDR_SQ_VALUE, config.stor_qual_value & 0xFFFF_FFFF))
        writes.append((_ADDR_SQ_MASK, config.stor_qual_mask & 0xFFFF_FFFF))
        if self._hw_rle_w:
            # Always written on RLE cores, so rle=False turns off a run-length
            # capture left by an earlier configure().
            writes.append((
                _ADDR_RLE_CTRL, _RLE_CTRL_ENABLE if config.rle else 0
            ))
            # Clamped to the register: a larger limit would never be reached
            # (a window of DEPTH entries spans fewer clocks).
            post_clk_max = (1 << min(32, hw_depth.bit_length() + self._hw_rle_w)) - 1
            writes.append((
                _ADDR_RLE_POST_CLKS,
                min(config.post_clocks, post_clk_max) if config.rle else 0,
            ))

        if sequence is not None:
            for idx, stage in enumerate(sequence):
                base = _ADDR_SEQ_BASE + idx * _SEQ_STRIDE
                writes.append((base + 0, stage.pack_cfg()))
                writes.append((base + 4, stage.value_a))
                writes.append((base + 8, stage.mask_a))
                writes.append((base + 12, stage.value_b))
                writes.append((base + 16, stage.mask_b))

        preflight = getattr(self.transport, "check_reg_writes", None)
        if preflight is not None:
            # A readout's too: an address range that leaves one out must not
            # leave the core armed with a capture that cannot be read.
            select = [_ADDR_SEG_SEL] if self._hw_num_segments > 1 else []
            preflight([addr for addr, _ in writes] + select)
        # Before the writes: arm() then also notices a reset between two of them.
        config_gen = self._capture_gen()
        self._check_lock_held()  # again: many reads since the first check
        for addr, value in writes:
            self.transport.write_reg(addr, value)
        self._startup_arm_written = startup_arm

        # No capability bit says a core has them: fcapz_ela reads both back,
        # a core without them (fcapz_ela_tiny) reads 0 and would capture at
        # the undelayed trigger.
        for name, addr, value in (
            ("trigger_holdoff", _ADDR_TRIG_HOLDOFF, config.trigger_holdoff),
            ("trigger_delay", _ADDR_TRIG_DELAY, config.trigger_delay),
        ):
            if value and (int(_read(addr)) & 0xFFFF) != value:
                # A slot reset between the write and the read clears it too.
                self._raise_if_slot_moved(state_before)
                raise ValueError(f"{name}={value} not supported: this core has no {name}")

        self._config_state = self._raise_if_slot_moved(state_before)
        self._config = config
        self._expected_gen = config_gen
        self._ring_ctrl = 0  # written above
        self._ring_armed = False
        self._config_readback = _readable_settings(
            writes, config.sample_width, hw_features, raw_compare_caps
        )
        # The sequencer compares the low 32 bits only, which read back.
        self._config_write_only = (
            wide and config.sample_width > 32 and hw_trig_stages < 2
        )
        self._window_dirty.clear()  # written above

    def _raise_if_slot_moved(self, state_before):
        """Return the slot state; raise if it differs from ``state_before``."""
        state_after = self._slot_state()
        if state_after != state_before:
            raise ManagerResetError(
                "the ELA's core manager changed while it was configured (slot, "
                "slot epoch, hub epoch, other controllers' selects "
                f"{tuple(state_before)} before, {tuple(state_after)} after): a "
                "reset, or another controller's slot select, sent some writes "
                "elsewhere"
            )
        return state_after

    @_selected_transaction
    def immediate_variant(self, base: CaptureConfig) -> CaptureConfig:
        """Return a config that commits the trigger as soon as pretrigger is ready.

        Uses value-match with **mask 0** (``(probe & 0) == (value & 0)`` is always
        true).  When the bitstream has a multi-stage trigger sequencer, programs a
        single always-true final stage so the sequencer path also fires immediately.

        External trigger gating is disabled (``ext_trigger_mode=0``) so AND/OR modes
        cannot block an immediate run.
        """
        _read = self.transport.read_reg_stable
        hw_features = int(_read(_ADDR_FEATURES))
        hw_trig_stages = int(hw_features & 0xF)
        trig = TriggerConfig(mode="value_match", value=0, mask=0)
        # An immediate trigger fires on the very first sample, so there is no
        # fresh pre-trigger history to capture: the pretrigger slots would keep
        # stale data from a prior arm (garbage samples + a backwards timestamp
        # jump at the boundary). Force pretrigger=0 so the window is all-fresh,
        # post-trigger only, with a monotonic timestamp.
        if hw_trig_stages <= 1:
            return replace(
                base, trigger=trig, sequence=None, ext_trigger_mode=0, pretrigger=0
            )
        imm_stage = SequencerStage(
            cmp_mode_a=0,
            cmp_mode_b=0,
            combine=0,
            next_state=0,
            is_final=True,
            count_target=1,
            value_a=0,
            mask_a=0,
            value_b=0,
            mask_b=0,
        )
        return replace(
            base, trigger=trig, sequence=[imm_stage], ext_trigger_mode=0, pretrigger=0
        )

    @_selected_transaction
    def arm(self) -> None:
        """Arm the core with the configuration it holds.

        Raises :class:`ManagerResetError` if the core's slot was reset since
        :meth:`configure`: it would arm its build defaults.  On a core with
        ``CAPTURE_GEN`` (``COMPARE_CAPS`` bit 21), raises
        :class:`CaptureChangedError` if another controller armed or reset the
        core at the same time; the capture read later must be this arm's.  It
        raises that too, without arming, if the core was reset since
        :meth:`configure` and no longer holds its settings.
        Raises :class:`CommandPendingError` if the previous ARM or RESET never
        reaches the sample clock, and :class:`LockLostError` if a lock this
        analyzer claimed is gone.
        """
        self._check_lock_held()
        state = self._check_configured_state("at arm")
        self._end_own_ring()
        before = self._capture_gen()
        self._check_settings_held(before)
        # No further access before the ARM write: on a v0.4.x core the time
        # between a RESET and the ARM decides which samples are overwritten.
        # (The lock is read only if it was claimed, and v0.4.x has none.)
        status = self._wait_ctrl_cmd_idle()
        self._check_lock_held()  # again: it can go during the wait
        previous = self._armed_from
        self._armed_gen = None
        self._armed_from = None
        self._uncertain_commands += 1
        self.transport.write_reg(_ADDR_CTRL, _CTRL_ARM)
        if previous == "startup":
            # The reset may have armed the core after the STATUS read: not known.
            pass
        elif not status & (_STATUS_ARMED | _STATUS_TRIGGERED | _STATUS_DONE):
            self._armed_from = "idle"
        elif status & _STATUS_DONE and not status & _STATUS_ARMED and previous != "reset":
            # After a reset, DONE is a STATUS from before the reset: not known.
            self._armed_from = "done"
        if self._hw_rle_w and self._config is not None:
            # Another client's run-count read writes RLE_CTRL with the bit 0
            # it read; one between the readback above and the ARM is taken.
            ctrl = int(self.transport.read_reg_stable(_ADDR_RLE_CTRL))
            if bool(ctrl & _RLE_CTRL_ENABLE) != bool(self._config.rle):
                # Unconfigured: a capture() read with this configuration
                # would misread the capture taken.
                configured = self._config.rle
                self._config = None
                self._config_state = None
                self._armed_from = None
                raise CaptureChangedError(
                    f"RLE_CTRL is 0x{ctrl:X} after the arm, and run-length capture "
                    f"was configured {'on' if configured else 'off'}: "
                    "another client wrote it, and the capture may not be the one "
                    "configured. Call configure() and arm() again"
                )
        # Read before the slot check, so it covers this read too.
        after = None
        if before is not None:
            after = self._capture_gen()
            self._uncertain_commands = 0
            if after == (before + 1) & 0xFFFF:
                self._expected_gen = after
        if state is not None:
            after_state = self._slot_state()
            if after_state != state:
                raise ManagerResetError(
                    "the core manager changed during arm() (slot, slot epoch, hub "
                    f"epoch, other controllers' selects {tuple(state)} before, "
                    f"{tuple(after_state)} after): the arm may have gone to "
                    "another slot"
                )
        if before is None:
            return
        self._armed_gen = self._own_generation("arm", before, after)

    @staticmethod
    def _own_generation(what: str, before: int, after: int | None) -> int:
        """*after*, the ``CAPTURE_GEN`` of the capture that this analyzer's
        *what* started, if it moved by that command alone."""
        if after is None or after != (before + 1) & 0xFFFF:
            raise CaptureChangedError(
                f"CAPTURE_GEN went from {before} to {after} across this {what}, not "
                "by one: another controller armed or reset the core at the same "
                "time"
            )
        return after

    def wait_done(self, timeout: float = 10.0, poll_interval: float = 0.05) -> bool:
        """Poll STATUS until the capture is done; ``False`` if ``timeout`` expires first.

        Reads STATUS at least once, so ``timeout=0`` asks whether it is done now.

        A slot reset clears DONE, so a configured analyzer checks for one
        before it reports the timeout, and raises :class:`ManagerResetError`
        instead.
        """
        deadline = time.monotonic() + timeout
        read_status = self.transport.read_reg_stable
        while True:
            with self._selected():
                status = read_status(_ADDR_STATUS)
            if status & _STATUS_DONE:
                return True
            left = deadline - time.monotonic()
            if not left > 0:  # also for a NaN timeout
                break
            time.sleep(min(poll_interval, left))
        if self._config_state is not None:
            with self._selected():
                self._check_configured_state("while waiting for the capture")
        return False

    def status(self) -> dict[str, bool]:
        """Read the capture status bits without transferring any sample data.

        A cheap single register read, so a client can poll for the trigger
        cheaply and only pay the (potentially long) sample readback once the
        trigger has actually fired -- distinguishing "waiting for trigger" from
        "reading back" instead of blanketing both under one blocking capture.
        """
        read_status = self.transport.read_reg_stable
        with self._selected():
            s = int(read_status(_ADDR_STATUS))
        return {
            "armed": bool(s & _STATUS_ARMED),
            "triggered": bool(s & _STATUS_TRIGGERED),
            "done": bool(s & _STATUS_DONE),
            "overflow": bool(s & _STATUS_OVERFLOW),
        }

    def _no_data_window(self) -> bool:
        """Return whether the core was built without the DATA / timestamp
        register window (``USER1_DATA_EN=0``): COMPARE_CAPS has bit 21, so it
        reports bit 20, and bit 20 is clear.  v0.4.x cores have neither bit;
        there :meth:`_window_answers` looks at the last capture."""
        caps = self._hw_compare_caps
        return bool(caps & _COMPARE_CAPS_CAPTURE_GEN) and not caps & _COMPARE_CAPS_DATA_OFFSET

    def _window_unreported(self) -> bool:
        """Whether the core may lack the window and cannot say so (v0.4.x).
        Cores without COMPARE_CAPS are older than ``USER1_DATA_EN``, and the
        tiny ELA, the only core with bit 22 and not bit 21, always has it."""
        caps = self._hw_compare_caps
        return bool(caps) and not caps & (
            _COMPARE_CAPS_CAPTURE_GEN
            | _COMPARE_CAPS_DATA_OFFSET
            | _COMPARE_CAPS_SQ_MODE_PLUS1
        )

    def _window_answers(self, end: int) -> bool | None:
        """Whether the register window of the finished capture returns its
        data: ``None`` when nothing proves it either way.

        A v0.4.x core built without the window reads as zeros and does not say
        so.  Two timestamps tell: their counter is at least 32 bits wide and
        advances every sample clock, so two samples share one only a whole
        counter period apart.  (An undocumented narrower counter is not used as
        proof.)  The trigger sample and the next one are never
        that far apart, unless storage qualification skips the samples between
        them.  Samples before the trigger can be, because a core with one
        segment keeps those of the previous capture."""
        if not self._window_unreported():
            return True
        if not self._hw_timestamp_w or self._config is None:
            return None
        words_per_sample = (self._config.sample_width + 31) // 32
        ts_words = (self._hw_timestamp_w + 31) // 32
        read = self.transport.read_reg_stable
        length = int(read(_ADDR_CAPTURE_LEN))
        trigger = self._config.pretrigger
        pair = trigger + 1 < length
        first = trigger if pair else 0
        n = 2 if pair else min(2, length)
        ts_base = _ADDR_DATA_BASE + 4 * (
            self._config.depth * words_per_sample + first * ts_words
        )
        if n < 1 or ts_base + 4 * n * ts_words > end:
            return None
        if any([int(read(ts_base + 4 * i)) for i in range(n * ts_words)]):
            return True
        if not pair or self._config.stor_qual_mode or self._hw_timestamp_w < 32:
            return None
        return False

    def _has_first_burst_engine(self) -> bool:
        """Whether the core predates COMPARE_CAPS (v0.3.0).  Its burst engine
        returns samples from the first scan on, which every later one uses for
        priming, and has no timestamp lane.  Such a core always has the
        register window, so it is read there (:meth:`_read_settled`).  Core
        managers came later, so this holds whatever :meth:`_behind_manager`
        makes of the samples it finds at ``0xF000``."""
        return self._config is not None and not self._hw_compare_caps

    def _read_settled(self, addrs: list[int]) -> list[int]:
        """Read window words of a v0.3.0 core, each twice, and keep the second
        value.  Its window reads cross into the sample clock and back, so with
        a sample clock much slower than JTAG the first read of an address
        returns the previous one's word."""
        twice = [a for a in addrs for _ in range(2)]
        piped = getattr(self.transport, "read_regs_pipelined_user1", None)
        if callable(piped):
            out: list[int] = []
            for i in range(0, len(twice), _SETTLED_READ_CHUNK):
                out.extend(piped(twice[i:i + _SETTLED_READ_CHUNK]))
        else:
            read = self.transport.read_reg_stable
            out = [read(a) for a in twice]
        return [int(v) for v in out[1::2]]

    def _core_window_end(self) -> int:
        """Where DATA / timestamp window reads must stop, from what the core
        and its core manager report.

        Register addresses are 16 bits.  Behind a core manager the window also
        ends at the manager block.  A core without COMPARE_CAPS bit 19 decodes
        a timestamp window base past 0x10000 at its low 16 bits, which turns
        every DATA read from there on into a timestamp read, so the window
        stops there on such cores.

        A core built with ``USER1_DATA_EN=0`` has no window at all and answers
        it with zeros, so the window ends at its base and any read of it
        raises :class:`DataWindowError` (a burst is not limited by it).  Such
        a core reports COMPARE_CAPS bit 21 without bit 20.
        """
        if self._no_data_window():
            return _ADDR_DATA_BASE
        end = _ADDR_MGR_VERSION if self._behind_manager() else REG_ADDR_SPACE_END
        if self._hw_compare_caps & _COMPARE_CAPS_SEAM_LOCK:
            # The seam lock shadows the last three aperture words.
            end = min(end, _ADDR_LOCK_CAPS)
        if (
            self._hw_timestamp_w
            and self._config is not None
            and not self._hw_compare_caps & _COMPARE_CAPS_TS_BASE_FULL
        ):
            words_per_sample = (self._config.sample_width + 31) // 32
            ts_base = _ADDR_DATA_BASE + self._config.depth * words_per_sample * 4
            if ts_base >= REG_ADDR_SPACE_END:
                end = min(end, max(_ADDR_DATA_BASE, ts_base & 0xFFFF))
        return end

    @contextmanager
    def _run_counts_in_window(self):
        """Have the timestamp window return run counts (``RLE_CTRL[1]``) in
        the block.  Bit 0 is written as read: it is taken on arm, and a
        re-arm without :meth:`configure` (continuous capture) must still
        capture run-length, while another client that configured the core
        without it since must not get it back on its own arm.  (Its arm reads
        the bit back after the ARM, for a configure() that lands between
        this read and the write.)
        """
        enable = int(self.transport.read_reg_stable(_ADDR_RLE_CTRL)) & _RLE_CTRL_ENABLE
        self._window_dirty[_ADDR_RLE_CTRL] = enable
        try:
            self.transport.write_reg(_ADDR_RLE_CTRL, enable | _RLE_CTRL_WINDOW_COUNTS)
            yield
        except BaseException:
            self._try_restore_window_register(_ADDR_RLE_CTRL)
            raise
        self._restore_window_register(_ADDR_RLE_CTRL)

    def _restore_window_registers(self) -> None:
        """Write back what a readout that failed left changed: a short read
        that needs no page would otherwise return another page's words."""
        for addr in list(self._window_dirty):
            self._restore_window_register(addr)

    def _restore_window_register(self, addr: int) -> None:
        """Write *addr* back.  Until that succeeds it counts as changed, and
        the next readout writes it first."""
        if (
            addr != _ADDR_RLE_CTRL
            # Clear: another client has armed or configured the core since.
            # The write would turn run-length capture on for its next arm.
            or int(self.transport.read_reg_stable(addr)) & _RLE_CTRL_WINDOW_COUNTS
        ):
            # Kept as changed if the lock is gone: then each readout raises
            # LockLostError here, until configure() starts over.
            self._check_lock_held()
            self.transport.write_reg(addr, self._window_dirty[addr])
        del self._window_dirty[addr]

    def _try_restore_window_register(self, addr: int) -> None:
        """:meth:`_restore_window_register` after an error, which a failure
        here must not replace: the next readout tries again."""
        try:
            self._restore_window_register(addr)
        except Exception as exc:  # noqa: BLE001 - the first error is raised
            _log.debug("register 0x%04X not written back yet: %s", addr, exc)

    @contextmanager
    def _window_limit(self):
        """Tell the transport where the window reads of one readout must stop.

        That is :meth:`_core_window_end`, or less for what no register says:

        - A standalone core may share its register bus with an EIO at
          ``0x8000`` (``EIO_EN=1``), which answers there instead of the window
          (:meth:`_eio_ends_window`).
        - A v0.4.x core may have no window (:meth:`_window_answers`).

        These two hold for this readout only.  After it the transport is also
        used for other registers, the EIO's own among them.
        """
        self._restore_window_registers()
        core_end = end = self._core_window_end()
        self._window_unproven = False
        if end > _ADDR_DATA_BASE:
            if not self._behind_manager() and self._eio_ends_window():
                end = min(end, _ADDR_SHARED_EIO)
            answers = self._window_answers(end)
            self._window_unproven = answers is None
            if answers is False:
                end = _ADDR_DATA_BASE
        self.transport.data_window_end = end
        try:
            yield
        finally:
            self.transport.data_window_end = core_end

    def _eio_ends_window(self) -> bool:
        """Whether the configured windows reach ``0x8000`` and an EIO answers
        there.

        An ELA window decodes ``(addr - 0x0100) / 4``, so ``0x8001`` reads the
        same word as ``0x8000``.  An EIO has its ID at ``0x8000`` and nothing,
        so 0, at ``0x8001``.  A transport whose cores stand alone
        (``standalone_core``) shares no bus, and nothing is read.
        """
        if self._config is None or getattr(self.transport, "standalone_core", False):
            return False
        aux_w = self._hw_timestamp_w or self._hw_rle_w
        words = (self._config.sample_width + 31) // 32 + (aux_w + 31) // 32
        if _ADDR_DATA_BASE + 4 * self._config.depth * words <= _ADDR_SHARED_EIO:
            return False
        addrs = [_ADDR_SHARED_EIO, _ADDR_SHARED_EIO + 1]
        if self._has_first_burst_engine():
            core_id, after = self._read_settled(addrs)
        else:
            core_id, after = (int(self.transport.read_reg_stable(a)) for a in addrs)
        return core_id != 0 and after == 0

    @_selected_transaction
    @_burst_epoch_checked
    @_window_limited
    def _read_timestamps(self, total: int) -> list[int]:
        """Read timestamp values for captured samples."""
        if self._hw_timestamp_w == 0:
            return []
        sw = self._config.sample_width if self._config else 8
        words_per_sample = (sw + 31) // 32
        ts_base = _ADDR_DATA_BASE + self._config.depth * words_per_sample * 4
        ts_words_per = (self._hw_timestamp_w + 31) // 32
        ts_word_count = total * ts_words_per
        mask = (1 << self._hw_timestamp_w) - 1
        window_read = self._packed_window_reader(self._hw_timestamp_w)

        # Read the timestamps the way the samples were (see _read_data_words):
        # whole, for a core with wide samples, and on the control chain for one
        # that a two-chain burst cannot reach.
        has_burst = self._selected_slot_has_burst()
        on_control = self._burst_off_data_chain(has_burst)
        if (sw > 32 and has_burst) or on_control:
            ts_single = getattr(
                self.transport, "read_timestamp_block_single_chain", None
            )
            if callable(ts_single):
                kwargs = self._burst_chain_kwargs(on_control)
                try:
                    raw = self._segment_held(
                        ts_single, ts_base, total, self._hw_timestamp_w, **kwargs
                    )
                except BurstUnavailableError as exc:
                    _log.info("timestamp burst unavailable (%s); reading the window", exc)
                else:
                    _log.info(
                        "whole-sample path's timestamp burst: %d timestamps (%d-bit)",
                        total,
                        self._hw_timestamp_w,
                    )
                    return [v & mask for v in raw]
            # No such burst: read the timestamp words directly (just slower).
            raw = self._read_window(
                ts_base, ts_word_count, window_read, window_read, align=ts_words_per
            )
            return _join_timestamp_words(raw, ts_words_per, mask)

        # read_timestamp_block returns whole timestamps.  Wider than one word
        # they come from the window unless the transport declares a
        # timestamp_burst_max_width (the byte-stream TAP bridge): cores up to
        # v0.3.0 burst no timestamps, and the window reads any core that has it.
        timestamp_burst = getattr(self.transport, "read_timestamp_block", None)
        burst_max_w = getattr(self.transport, "timestamp_burst_max_width", None)
        if not isinstance(burst_max_w, int) or isinstance(burst_max_w, bool):
            burst_max_w = 32
            if self._no_data_window() and self._hw_timestamp_w > burst_max_w:
                # Only a burst reads these, and a core that reports no window
                # is recent enough to burst them.  A transport that declares
                # no limit of its own unpacks any width up to its burst DR.
                dr_bits = getattr(self.transport, "BURST_DR_BITS", None)
                if isinstance(dr_bits, int) and not isinstance(dr_bits, bool):
                    burst_max_w = max(burst_max_w, dr_bits)
        if (
            self._hw_timestamp_w <= burst_max_w
            and callable(timestamp_burst)
            and has_burst
            and self.transport.bursts_data_window(timestamp=True)
        ):
            raw = self._segment_held(
                timestamp_burst, ts_base, total, self._hw_timestamp_w
            )
            return [v & mask for v in raw]
        raw = self._read_window(
            ts_base, ts_word_count, window_read, window_read, align=ts_words_per
        )
        return _join_timestamp_words(raw, ts_words_per, mask)

    def _read_window(
        self, addr: int, words: int, read, page_read, *, counts: bool = False,
        align: int = 1,
    ) -> list[int]:
        """Read *words* DATA / timestamp window words from window address *addr*.

        *read(addr, words)* reads them where the 16-bit address reaches, which
        ends at ``transport.data_window_end``.  Past it, a core with
        DATA_OFFSET (COMPARE_CAPS bit 20) is read in pages: each page sets
        DATA_OFFSET to its first word and reads ``0x0100`` on with
        *page_read*, a reader that never bursts (``read_block(0x0100)`` may),
        and DATA_OFFSET goes back to 0 after.  A core without it is left to
        *read*, which raises :class:`DataWindowError`.  *counts* says that
        these are run counts (:meth:`_run_counts_in_window`).  Pages hold a
        multiple of *align* words, so each starts on a sample of that many.

        Before and after each read the registers that move the window are
        read back (:meth:`_check_window_held`): another client's page may
        have been selected when the read began and gone when it ended.
        """
        end = min(self.transport.data_window_end, REG_ADDR_SPACE_END)
        if addr + 4 * words <= end or not self._hw_compare_caps & _COMPARE_CAPS_DATA_OFFSET:
            check_data_window(addr, words, self.transport.data_window_end)
            if self._has_first_burst_engine():
                # No DATA_OFFSET or run counts there, but segments.
                return self._segment_held(
                    self._read_settled, [addr + 4 * i for i in range(words)]
                )
            self._check_window_held(0, addr, counts)
            out = read(addr, words)
            if any(out):
                self._window_seen = True
            elif self._window_unproven:
                self._window_zero_lanes.append(
                    "sample" if addr == _ADDR_DATA_BASE else "timestamp"
                )
            self._check_window_held(0, addr, counts)
            return out
        page = (end - _ADDR_DATA_BASE) // 4
        page -= page % align
        first = (addr - _ADDR_DATA_BASE) // 4
        out: list[int] = []
        # Once another client has moved DATA_OFFSET or armed the core, it is
        # not written, not even back to 0: that client may be reading its own
        # pages by then.
        self._window_dirty[_ADDR_DATA_OFFSET] = 0
        try:
            held = self._window_held_ops(addr)
            for start in range(0, words, page):
                self._check_readout_gen()
                # The page write, once CAPTURE_GEN is checked, and its checks.
                self._prefetch([("w", _ADDR_DATA_OFFSET, first + start)], held)
                self.transport.write_reg(_ADDR_DATA_OFFSET, first + start)
                self._check_window_held(first + start, addr, counts)
                out.extend(page_read(_ADDR_DATA_BASE, min(page, words - start)))
                self._prefetch(held, self._readout_gen_ops())
                self._check_window_held(first + start, addr, counts)
            self._check_readout_gen()
        except CaptureChangedError:
            self._window_dirty.pop(_ADDR_DATA_OFFSET, None)
            raise
        except BaseException:
            try:
                self._check_readout_gen()
            except Exception as exc:  # noqa: BLE001 - the first error is raised
                _log.debug("DATA_OFFSET not written back: %s", exc)
            else:
                self._try_restore_window_register(_ADDR_DATA_OFFSET)
            raise
        self._restore_window_register(_ADDR_DATA_OFFSET)
        return out

    def _check_window_held(self, offset: int, addr: int, counts: bool) -> None:
        """Raise :class:`CaptureChangedError` unless a window read at window
        address *addr* goes where it is meant to: ``DATA_OFFSET`` is
        *offset*, for the timestamp lane ``RLE_CTRL[1]`` is *counts*, and
        on a segmented core ``SEG_SEL`` is the readout's segment.

        Another client that configures the core, or reads it, moves them
        without moving ``CAPTURE_GEN``.  One that moves and puts back the
        value within a single read goes unseen: only the lock keeps it out.
        """
        read = self.transport.read_reg_stable
        self._check_segment_held()
        if self._hw_compare_caps & _COMPARE_CAPS_DATA_OFFSET:
            now = int(read(_ADDR_DATA_OFFSET))
            if now != offset:
                self._check_readout_gen()  # an arm clears it, and says more
                raise CaptureChangedError(
                    f"DATA_OFFSET moved from {offset} to {now} during the "
                    "readout: another client is using this core"
                )
        if addr != _ADDR_DATA_BASE and self._hw_rle_w:
            ctrl = int(read(_ADDR_RLE_CTRL))
            if bool(ctrl & _RLE_CTRL_WINDOW_COUNTS) != counts:
                self._check_readout_gen()
                if _ADDR_DATA_OFFSET in self._window_dirty:  # and still ours
                    self._try_restore_window_register(_ADDR_DATA_OFFSET)
                raise CaptureChangedError(
                    f"RLE_CTRL is 0x{ctrl:X} during the readout, which selects "
                    f"{'timestamps' if counts else 'run counts'} instead of "
                    f"{'run counts' if counts else 'timestamps'}: another "
                    "client is using this core"
                    + ("" if counts else ", or stopped with run counts "
                       "selected (configure() clears that)")
                )

    def _check_segment_held(self) -> None:
        """Raise :class:`CaptureChangedError` unless ``SEG_SEL`` still
        selects the readout's segment (none to check on a core with one).

        A window read, a burst (at its ``BURST_PTR`` write) and on some cores
        ``CAPTURE_LEN`` follow it, so it is read before and after each: a
        switch that is put back before the readout ends would otherwise mix
        two segments' data unseen."""
        segment = self._readout_segment
        if segment is None:
            return
        (now,) = self._read_late([_ADDR_SEG_SEL])
        if now != segment:
            self._check_readout_gen()
            raise CaptureChangedError(
                f"SEG_SEL moved from {segment} to {now} during the readout: "
                "another client selected another segment"
            )

    def _segment_held(self, read, *args, **kwargs):
        """Burst *read* with ``SEG_SEL`` checked before and after it
        (:meth:`_check_segment_held`)."""
        self._check_segment_held()
        out = read(*args, **kwargs)
        self._check_segment_held()
        return out

    def _check_readout_gen(self) -> None:
        """Raise :class:`CaptureChangedError` if ``CAPTURE_GEN`` moved since
        the readout in progress began."""
        begin = self._readout_gen
        if begin is None:
            return
        gen = self._capture_gen()
        if gen != begin:
            raise CaptureChangedError(
                f"CAPTURE_GEN moved from {begin} to {gen} during the readout: "
                "the core was armed or reset again"
            )

    def _burst_chain_kwargs(self, on_control: bool) -> dict[str, bool]:
        """Arguments that pick the chain of a whole-sample burst.  A transport
        with a separate data chain is always told, whatever its default."""
        if on_control or getattr(self.transport, "burst_on_data_chain", False):
            return {"on_control_chain": on_control}
        return {}

    def _burst_off_data_chain(self, has_burst: bool) -> bool:
        """Return whether the transport's two-chain burst would miss this core.

        A core manager and a standalone AXI monitor burst on their own control
        chain (jtag_pipe_iface).  A transport that bursts on a separate data
        chain (:attr:`Transport.burst_on_data_chain`, the USB-Blaster) never
        reaches them, so they take the control-chain burst at every sample
        width.  A standalone ELA behind such a transport has its burst engine
        on the data chain, also at every width: the width says nothing about
        the chain.
        """
        return (
            has_burst
            and getattr(self.transport, "burst_on_data_chain", False)
            and (self._behind_manager() or self._is_axi_monitor())
        )

    def _is_axi_monitor(self) -> bool:
        """Whether the selected core is an AXI monitor: its embedded ELA
        reports the ELA's own VERSION, and an ELA reads 0 at AXI_MON_ID."""
        raw = int(self.transport.read_reg_stable(_ADDR_AXI_MON_ID))
        return (raw >> 16) & 0xFFFF == AXI_MON_MAGIC

    @_selected_transaction
    @_burst_epoch_checked
    def _read_run_lengths(self, total: int) -> list[int]:
        """Read the run length (sample clocks) of each captured entry.

        Empty unless the configured capture is run-length.  Counts travel on
        the timestamp lane: a burst with ``BURST_PTR[31:30] = 0b11`` when the
        transport has one, else the timestamp DATA window with
        ``RLE_CTRL[1]`` set.
        """
        if not (self._config is not None and self._config.rle and self._hw_rle_w):
            return []
        if total <= 0:
            return []
        # The lane is as wide as the timestamps, or the counts without them.
        lane_w = self._hw_timestamp_w or self._hw_rle_w
        mask = (1 << self._hw_rle_w) - 1

        burst = getattr(self.transport, "read_run_length_block", None)
        has_burst = self._selected_slot_has_burst()
        if callable(burst) and has_burst:
            # A two-chain burst never reaches a managed slot or a monitor (see
            # _burst_off_data_chain): burst on the control chain there.
            kwargs = (
                {"on_control_chain": True}
                if self._burst_off_data_chain(has_burst)
                else {}
            )
            try:
                raw = self._segment_held(burst, total, lane_w, **kwargs)
            except BurstUnavailableError as exc:
                _log.info("run-length burst unavailable (%s); reading the window", exc)
            else:
                return [(v & mask) + 1 for v in raw]

        words_per_sample = (self._config.sample_width + 31) // 32
        base = _ADDR_DATA_BASE + self._config.depth * words_per_sample * 4
        words_per = (lane_w + 31) // 32
        window_read = self.transport.read_window_block
        with self._window_limit(), self._run_counts_in_window():
            raw = self._read_window(
                base, total * words_per, window_read, window_read, counts=True
            )
        return [c + 1 for c in _join_timestamp_words(raw, words_per, mask)]

    def _behind_manager(self) -> bool:
        """Return whether this core sits behind a core manager.

        ``manager=`` given to the constructor is authoritative.  Otherwise the
        hardware decides, with or without a selected slot: ``instance=None``
        (the CLI default) still reads whichever slot the manager has active,
        and a slot selected on a design without a manager (the GUI selects
        slot 0 on some paths) must not disable burst readout.

        A manager always answers ``0xF000`` with its ID, so any other value
        means no manager.  The ID alone is conclusive when a standalone core
        of this geometry cannot alias ``0xF000``: a standalone ELA decodes
        every address from ``0x0100`` up as its DATA/timestamp window and
        reads 0 past its capture, so ``0xF000`` returns sample data only when
        those windows reach it (very deep cores).  Such a core ignores the low
        two address bits and returns the same sample at ``0xF001``, where a
        manager returns 0.  The rest of the manager block must match too, and
        on a manager with several slots ``MGR_DESC_INDEX`` must take a write,
        which a standalone core ignores.

        A transport whose cores stand alone (``standalone_core``) has no
        manager, and nothing is read.
        """
        if self._manager_override is not None:
            return self._manager_override
        if getattr(self.transport, "standalone_core", False):
            return False
        if self._manager_found is None:
            with self._selected():
                read = self.transport.read_reg_stable
                version = int(read(_ADDR_MGR_VERSION))
                if (version & 0xFFFF) != _CORE_MANAGER_CORE_ID:
                    found = False
                elif not self._standalone_windows_reach(_ADDR_MGR_VERSION, read):
                    found = True
                else:
                    found = (
                        int(read(_ADDR_MGR_VERSION + 1)) == 0
                        and self._manager_block_matches(read)
                        and self._desc_index_writable(
                            read,
                            self.transport.write_reg,
                            self.transport.read_regs_after_write,
                        )
                    )
            self._manager_found = found
        return self._manager_found

    @staticmethod
    def _standalone_windows_reach(addr: int, read) -> bool:
        """Whether a standalone ELA with the geometry read here decodes *addr*
        inside its DATA + timestamp windows (``DEPTH`` bounds the capture)."""
        sample_w = max(1, int(read(_ADDR_SAMPLE_W)))
        depth = int(read(_ADDR_DEPTH))
        # The aux window holds timestamps, or run counts on a core without them.
        aux_w = int(read(_ADDR_TIMESTAMP_W)) or int(read(_ADDR_RLE_W))
        words_per_sample = (sample_w + 31) // 32 + (aux_w + 31) // 32
        return addr < _ADDR_DATA_BASE + depth * words_per_sample * 4

    @staticmethod
    def _manager_block_matches(read) -> bool:
        """Whether the registers after the manager ID hold a manager's values
        (slot count, an active slot below it, zero stride, the active-slot
        capability)."""
        count = int(read(_ADDR_MGR_COUNT))
        active = int(read(_ADDR_MGR_ACTIVE))
        stride = int(read(_ADDR_MGR_STRIDE))
        caps = int(read(_ADDR_MGR_CAPS))
        return (1 <= count <= _MGR_MAX_SLOTS and active < count and stride == 0
                and bool(caps & 0x1))

    @staticmethod
    def _desc_index_writable(read, write, write_then_read) -> bool:
        """Whether ``MGR_DESC_INDEX`` latches a write of another valid slot.

        A manager with descriptors (``MGR_CAPS`` bit 1) latches any index
        below its slot count; a standalone ELA ignores writes from ``0x0100``
        up, so the word it returns there stays put.  The original index is
        restored, even when a read fails.  Without descriptors, or with one
        slot and so no other valid index, the register match alone decides.

        The probe write and its readback are one backend operation
        (``write_then_read``, :meth:`Transport.read_regs_after_write`), so
        another client moving ``MGR_DESC_INDEX`` in between cannot make a
        manager read as a standalone core.

        A failed read or write propagates, so nothing is cached for the
        session and the next call decides afresh.
        """
        count = int(read(_ADDR_MGR_COUNT))
        if count < 2 or not int(read(_ADDR_MGR_CAPS)) & 0x2:
            return True

        def latches() -> bool:
            original = int(read(_ADDR_MGR_DESC_INDEX))
            if original >= count:
                return False
            probe = (original + 1) % count
            try:
                (latched,) = write_then_read(
                    _ADDR_MGR_DESC_INDEX, probe, [_ADDR_MGR_DESC_INDEX]
                )
                return int(latched) == probe
            finally:
                write(_ADDR_MGR_DESC_INDEX, original)

        return latches()

    def _selected_slot_has_burst(self) -> bool:
        """Return whether the active managed slot participates in fast burst readback.

        Also sets ``transport.burst_start_sync`` for the burst that follows:
        a manager with two or more slots that does not advertise ``MGR_CAPS``
        bit 2 can hide the burst start after a slot switch, and the
        transport then syncs the start first (see
        :attr:`Transport.burst_start_sync`).

        Slot capabilities are cached per slot.  With no slot selected, the
        active slot is read from ``MGR_ACTIVE`` on every call: another
        controller, or :meth:`CoreManager.select_raw`, may have moved it.
        """
        with self._selected():
            self.transport.burst_start_sync = False
            self.transport.burst_expect = None
            if self._has_first_burst_engine():
                return False
            if not self._behind_manager():
                return True
            read = self.transport.read_reg
            if self._manager_caps is None:
                self._manager_caps = (int(read(_ADDR_MGR_CAPS)), int(read(_ADDR_MGR_COUNT)))
            mgr_caps, count = self._manager_caps
            self.transport.burst_start_sync = (
                count >= 2 and not mgr_caps & _MGR_CAP_BURST_START
            )
            # Without descriptors (MGR_CAPS bit 1) no slot's burst wiring can
            # be read; keep the direct-mode default.
            if not mgr_caps & 0x2:
                return True
            slot = self._instance
            if slot is None:
                slot = int(read(_ADDR_MGR_ACTIVE))
            # The hub then loads a header into the burst's priming scan; the
            # transport checks it (Transport.burst_expect).  SEG_START reads
            # the pointer the BURST_PTR write latches.
            if mgr_caps & MGR_CAP_BURST_HEADER:
                stable = self.transport.read_reg_stable
                self.transport.burst_expect = BurstExpectation(
                    slot=slot,
                    start_ptr=(
                        self._readout_start_ptr
                        if self._readout_start_ptr is not None
                        else int(stable(_ADDR_SEG_START))
                    ),
                    sample_w=int(stable(_ADDR_SAMPLE_W)) & 0xFFFF,
                    tlr_count=self._tlr_count(),
                )
            caps = self._manager_slot_caps.get(slot)
            if caps is None:
                # One backend operation: another client moving DESC_INDEX in
                # between would hand this slot another slot's capabilities.
                (caps,) = self.transport.read_regs_after_write(
                    _ADDR_MGR_DESC_INDEX, slot, [_ADDR_MGR_DESC_CAPS]
                )
                self._manager_slot_caps[slot] = int(caps)
            return bool(caps & 0x1)

    def _check_burst_epochs(
        self, header: BurstHeader, expect: BurstExpectation | None = None
    ) -> None:
        """Raise when the hub or the burst's slot was reset during the burst,
        or (``expect.tlr_count``) a Test-Logic-Reset cancelled it.

        The header holds both epochs as the burst started.  A reset after that
        changes the capture under the burst, which the scans cannot show.  A
        cancel after the priming scan turns the remaining scans into register
        data, which the scans cannot show either.
        """
        read = self.transport.read_reg
        if expect is not None and expect.tlr_count is not None:
            tlr = int(read(ADDR_MGR_TLR_COUNT)) & 0xFFFF
            if tlr != expect.tlr_count:
                raise BurstIntegrityError(
                    f"the TAP passed through Test-Logic-Reset during the burst "
                    f"from slot {header.slot} (MGR_TLR_COUNT {expect.tlr_count} "
                    f"before, {tlr} after), which cancels a burst on this hub"
                )
        epoch = int(read(ADDR_MGR_EPOCH)) & 0xFFFF
        # One backend operation: another client moving DESC_INDEX in between
        # would hand this burst another slot's epoch.
        (slot_epoch,) = self.transport.read_regs_after_write(
            _ADDR_MGR_DESC_INDEX, header.slot, [ADDR_MGR_SLOT_EPOCH]
        )
        slot_epoch = int(slot_epoch) & 0xFFFF
        if (epoch, slot_epoch) != (header.mgr_epoch, header.slot_epoch):
            raise BurstIntegrityError(
                f"slot {header.slot} or its core manager was reset during the "
                f"burst: epochs {header.mgr_epoch}/{header.slot_epoch} "
                f"(hub/slot) at its start, {epoch}/{slot_epoch} after"
            )

    def _slot_state(self) -> _SlotState | None:
        """The hub's active slot, that slot's ``MGR_SLOT_EPOCH`` (odd while
        it is held in reset), ``MGR_EPOCH`` and the other controllers'
        selects (``MGR_SELECT_COUNT`` less this transport's own); ``None``
        without a core manager that has epochs (``MGR_CAPS`` bit 3).  Call
        with this analyzer selected.

        Raises :class:`ManagerResetError` if an analyzer with an ``instance``
        finds another slot active: another controller selected it after this
        analyzer did, and the accesses since went there.

        A hub reset resets no slot but moves ``MGR_ACTIVE`` to 0, which sends
        the reads that follow, until the next select, to slot 0: the hub
        epoch says one happened.  Another controller's select and its select
        back leave ``MGR_ACTIVE`` as it was: the select count says one
        happened.  It is read before ``MGR_ACTIVE``, so an unchanged count
        later means the slot read here stayed active in between.

        Where the transport proves every access reaches this analyzer's slot
        whatever other controllers select
        (:meth:`Transport.slot_routing_isolated`), neither ``MGR_ACTIVE`` nor
        the select count is evidence of a misrouted access, and neither is
        checked: the slot is the analyzer's own, and the select count
        ``None``."""
        if not self._behind_manager():
            return None
        read = self.transport.read_reg
        if self._manager_caps is None:
            self._manager_caps = (int(read(_ADDR_MGR_CAPS)), int(read(_ADDR_MGR_COUNT)))
        caps = self._manager_caps[0]
        if not caps & MGR_CAP_EPOCH_OWNER:
            return None
        if self._instance is not None and self.transport.slot_routing_isolated(
            self._chain, self._instance
        ):
            hub_epoch = int(read(ADDR_MGR_EPOCH)) & 0xFFFF
            return _SlotState(
                self._instance, self._slot_epoch(self._instance), hub_epoch, None
            )
        foreign = None
        if caps & MGR_CAP_SELECT_COUNT:
            own = self.transport.manager_select_writes(self._chain)
            foreign = (int(read(ADDR_MGR_SELECT_COUNT)) - own) & 0xFFFF
        hub_epoch = int(read(ADDR_MGR_EPOCH)) & 0xFFFF
        slot = int(read(_ADDR_MGR_ACTIVE))
        if self._instance is not None and slot != self._instance:
            raise ManagerResetError(
                f"the core manager's active slot is {slot}, not this analyzer's "
                f"slot {self._instance}: another controller selected it, or the "
                f"hub was reset (MGR_EPOCH {hub_epoch}), after this analyzer "
                "selected its slot"
            )
        return _SlotState(slot, self._slot_epoch(slot), hub_epoch, foreign)

    def _slot_epoch(self, slot: int) -> int:
        """``MGR_SLOT_EPOCH`` of *slot*, selected through ``MGR_DESC_INDEX``
        in the same backend operation as the read, so another client moving
        ``DESC_INDEX`` in between cannot hand back another slot's epoch."""
        (epoch,) = self.transport.read_regs_after_write(
            _ADDR_MGR_DESC_INDEX, slot, [ADDR_MGR_SLOT_EPOCH]
        )
        return int(epoch) & 0xFFFF

    def _tlr_count(self) -> int | None:
        """``MGR_TLR_COUNT`` on a hub whose Test-Logic-Reset resets the JTAG
        protocol (``MGR_CAPS`` bit 6), else ``None``: elsewhere a
        Test-Logic-Reset (hw_server issues them all the time) disturbs nothing."""
        if not self._behind_manager():
            return None
        read = self.transport.read_reg
        if self._manager_caps is None:
            self._manager_caps = (int(read(_ADDR_MGR_CAPS)), int(read(_ADDR_MGR_COUNT)))
        if not self._manager_caps[0] & MGR_CAP_TLR_RESET:
            return None
        return int(read(ADDR_MGR_TLR_COUNT)) & 0xFFFF

    def _capture_gen(self) -> int | None:
        """``CAPTURE_GEN`` on a core that has it (``COMPARE_CAPS`` bit 21,
        read by :meth:`configure`), else ``None``."""
        if not self._hw_compare_caps & _COMPARE_CAPS_CAPTURE_GEN:
            return None
        return int(self.transport.read_reg_stable(_ADDR_CAPTURE_GEN)) & 0xFFFF

    # ---- accesses known ahead, for Transport.prefetch ----
    #
    # Each *_ops helper lists the accesses a step is about to make, as
    # Transport.prefetch takes them, or returns None when they depend on
    # something not read yet.  A wrong list costs one wasted request (the
    # transport drops it at the first access that differs), never a wrong
    # value: every access still runs, in order.

    def _prefetch(self, *parts: list[tuple] | None) -> None:
        """Let the transport run the accesses of *parts*, up to the first
        one not known (``None``), as one operation."""
        ops: list[tuple] = []
        for part in parts:
            if part is None:
                break
            ops += part
        prefetch = getattr(self.transport, "prefetch", None)
        if len(ops) > 1 and prefetch is not None:
            prefetch(ops)

    def _scope_ops(self) -> list[tuple] | None:
        """The accesses of entering :meth:`_selected`."""
        selection = self._slot_selection()
        if selection is None:
            return []
        check = getattr(self.transport, "scope_check_ops", None)
        ops = check(selection) if check is not None else []
        return ops or None

    def _manager_known(self) -> bool | None:
        """:meth:`_behind_manager` if known without reading, else None."""
        if self._manager_override is not None:
            return self._manager_override
        if getattr(self.transport, "standalone_core", False):
            return False
        return self._manager_found

    def _slot_state_ops(self) -> list[tuple] | None:
        """The accesses of :meth:`_slot_state`."""
        behind = self._manager_known()
        if behind is None:
            return None
        if not behind:
            return []
        if self._manager_caps is None:
            return None
        caps = self._manager_caps[0]
        if not caps & MGR_CAP_EPOCH_OWNER:
            return []
        if self._instance is None:
            return None  # the slot epoch read depends on MGR_ACTIVE
        epoch = [("w", _ADDR_MGR_DESC_INDEX, self._instance), ("r", ADDR_MGR_SLOT_EPOCH)]
        if self.transport.slot_routing_isolated(self._chain, self._instance):
            return [("r", ADDR_MGR_EPOCH), *epoch]
        ops = [("r", ADDR_MGR_SELECT_COUNT)] if caps & MGR_CAP_SELECT_COUNT else []
        return ops + [("r", ADDR_MGR_EPOCH), ("r", _ADDR_MGR_ACTIVE), *epoch]

    def _tlr_ops(self) -> list[tuple] | None:
        """The accesses of :meth:`_tlr_count`."""
        behind = self._manager_known()
        if not behind:
            return None if behind is None else []
        if self._manager_caps is None:
            return None
        return [("r", ADDR_MGR_TLR_COUNT)] if self._manager_caps[0] & MGR_CAP_TLR_RESET else []

    def _gen_ops(self) -> list[tuple]:
        """The accesses of :meth:`_capture_gen`."""
        return ([("r", _ADDR_CAPTURE_GEN)]
                if self._hw_compare_caps & _COMPARE_CAPS_CAPTURE_GEN else [])

    def _readout_begin_ops(self, seg_idx: int | None, finished: bool) -> list[tuple]:
        """The accesses of :meth:`_read_capture` up to its window reads:
        :meth:`_readout_begin`, ``STATUS`` and ``CAPTURE_LEN``."""
        state = self._slot_state_ops()
        if state is None or seg_idx is not None or self._has_first_burst_engine():
            return []
        ops = state + self._gen_ops()
        if self._hw_compare_caps & _COMPARE_CAPS_DATA_OFFSET:
            ops.append(("r", _ADDR_DATA_OFFSET))  # a write after it drops the rest
        if state:
            ops.append(("r", _ADDR_SEG_START))
        tlr = self._tlr_ops()
        if tlr is None:
            return ops
        ops += tlr + [("r", _ADDR_STATUS)]
        if finished and not self._gen_ops():
            return ops  # then _capture_marks
        return ops + [("r", _ADDR_CAPTURE_LEN)]

    def _data_words_ops(self, words: int) -> list[tuple] | None:
        """The accesses of :meth:`_read_data_words` of *words* up to its
        first window read: the slot's burst wiring
        (:meth:`_selected_slot_has_burst`), then the first page's
        ``CAPTURE_GEN`` check, or without pages the window checks."""
        scope = self._scope_ops()
        if scope is None or self._has_first_burst_engine():
            return None
        ops = scope + scope
        behind = self._manager_known()
        if behind is None or (behind and self._manager_caps is None):
            return ops
        if behind and self._manager_caps[0] & 0x2:
            if self._instance is None or self._manager_caps[0] & MGR_CAP_BURST_HEADER:
                return ops
            if self._manager_slot_caps.get(self._instance) is None:
                ops += [("w", _ADDR_MGR_DESC_INDEX, self._instance),
                        ("r", _ADDR_MGR_DESC_CAPS)]
        end = min(self.transport.data_window_end, REG_ADDR_SPACE_END)
        if (_ADDR_DATA_BASE + 4 * words > end
                and self._hw_compare_caps & _COMPARE_CAPS_DATA_OFFSET):
            return ops + self._readout_gen_ops()
        return ops + self._window_held_ops(_ADDR_DATA_BASE)

    def _window_held_ops(self, addr: int) -> list[tuple]:
        """The accesses of :meth:`_check_window_held` for window *addr*."""
        ops = [("r", _ADDR_SEG_SEL)] if self._readout_segment is not None else []
        if self._hw_compare_caps & _COMPARE_CAPS_DATA_OFFSET:
            ops.append(("r", _ADDR_DATA_OFFSET))
        if addr != _ADDR_DATA_BASE and self._hw_rle_w:
            ops.append(("r", _ADDR_RLE_CTRL))
        return ops

    def _readout_gen_ops(self) -> list[tuple]:
        """The accesses of :meth:`_check_readout_gen`."""
        return self._gen_ops() if self._readout_gen is not None else []

    def _readout_end_ops(self, readout: _Readout, finished: bool,
                         marks: tuple | None) -> list[tuple] | None:
        """The accesses of :meth:`_read_capture` after its sample reads,
        when it reads no timestamps or run counts: through
        :meth:`_readout_end`."""
        if self._hw_timestamp_w or (self._config is not None and self._config.rle
                                    and self._hw_rle_w):
            return None
        scope = self._scope_ops()
        if scope is None or marks is not None or self._has_first_burst_engine():
            return None
        ops = scope + scope
        if finished and readout.capture_gen is not None:
            ops.append(("r", _ADDR_STATUS))
        if not finished:
            ops.append(("r", _ADDR_STREAM_STATUS))
        tlr = self._tlr_ops()
        if tlr is None:
            return ops
        ops += tlr
        if readout.state is not None:
            ops.append(("r", _ADDR_SEG_START))
        ops += self._gen_ops()
        if readout.segment is not None:
            ops.append(("r", _ADDR_SEG_SEL))
        if readout.state is not None:
            state = self._slot_state_ops()
            if state is None:
                return ops
            ops += state
        return ops

    def _write_own_reset(self) -> None:
        """Write the CTRL reset and count it in the expected ``CAPTURE_GEN``."""
        self._uncertain_commands += 1
        self.transport.write_reg(_ADDR_CTRL, _CTRL_RESET)
        self._uncertain_commands -= 1
        if self._expected_gen is not None:
            self._expected_gen = (self._expected_gen + 1) & 0xFFFF

    def _end_own_ring(self) -> None:
        """Turn off the ring that a :meth:`stream_segments` of this analyzer
        left on, before another arm or reset.  Not if someone else armed or
        reset the core since: the ring may be theirs, and :meth:`arm` then
        finds it on and raises."""
        if not self._ring_armed:
            return
        gen = self._capture_gen()
        if gen is None or gen == self._ring_gen:
            self.transport.write_reg(_ADDR_STREAM_CTRL, 0)
        self._ring_ctrl = 0
        self._ring_armed = False

    def _check_settings_held(self, gen: int | None) -> None:
        """Raise :class:`CaptureChangedError` if the core lost the settings
        :meth:`configure` wrote.

        Always reads them back.  *gen*, ``CAPTURE_GEN`` now, cannot show that
        they held: a core reset can come and go between two scans (UART), swallow
        a write that would have counted the same one, or follow a reprogram
        that starts the count over.  It only adds a refusal.  A trigger
        comparator wider than 32 bits is write-only: its select register shows a
        reset, but not that another controller wrote other bits, so there a
        move this analyzer did not make raises.  An ARM or RESET of its own that
        a transport failure left uncertain may have counted or not: both pass."""
        if gen is None:
            return
        read = self.transport.read_reg_stable
        moved = self._expected_gen is None or (
            (gen - self._expected_gen) & 0xFFFF > self._uncertain_commands
        )
        if (self._config_write_only and moved) or any(
            (int(read(addr)) ^ (self._ring_ctrl if addr == _ADDR_STREAM_CTRL else value)) & bits
            for addr, value, bits in self._config_readback
        ):
            raise CaptureChangedError(
                f"the core was reset or configured again since configure() (CAPTURE_GEN "
                f"{gen}, expected {self._expected_gen}), and may not hold its settings: "
                "call configure() again"
            )
        self._expected_gen = gen
        self._uncertain_commands = 0

    def _check_configured_state(self, when: str) -> _SlotState | None:
        """Raise :class:`ManagerResetError` unless this analyzer still reads
        the slot :meth:`configure` wrote, not reset since.  A hub reset alone
        leaves the slot's configuration, and every select reads ``MGR_ACTIVE``
        back, so the baseline follows it.  Returns the state now."""
        now = self._slot_state()
        base = self._config_state
        if base is None or now is None:
            return now
        if now.slot != base.slot:
            raise ManagerResetError(
                f"the core manager's active slot is {now.slot} {when}, not slot "
                f"{base.slot} that configure() wrote: another controller "
                "selected it, or the hub was reset.  Give the analyzer its slot "
                "(instance=) and call configure() again"
            )
        if now.slot_epoch != base.slot_epoch:
            raise ManagerResetError(
                f"the ELA's core-manager slot {base.slot} was reset since "
                f"configure() (MGR_SLOT_EPOCH {base.slot_epoch} then, "
                f"{now.slot_epoch} {when}): it is back at its build defaults; "
                "call configure() again"
            )
        self._config_state = now
        return now

    def _readout_begin(self, seg_idx: int | None = None) -> _Readout:
        """Start of a readout: check the slot (:meth:`_check_configured_state`)
        and that the capture is the one this analyzer armed (``CAPTURE_GEN``),
        select segment *seg_idx* and the window's first page, and record what
        :meth:`_readout_end`
        compares: the slot state, ``MGR_TLR_COUNT``, ``SEG_START`` (which the
        readout's burst headers must also carry), ``CAPTURE_GEN`` and the
        segment."""
        state = self._check_configured_state("before the readout")
        gen = self._capture_gen()
        if self._armed_gen is not None and gen != self._armed_gen:
            raise CaptureChangedError(
                f"the core was armed or reset again since arm() (CAPTURE_GEN "
                f"{self._armed_gen} then, {gen} now): the capture there is not "
                "the one this analyzer armed"
            )
        if seg_idx is not None:
            self._check_lock_held()  # the segment is its owner's to select
            self.transport.write_reg(_ADDR_SEG_SEL, seg_idx)
        self._reset_window_selectors()
        start = None
        if state is not None:
            start = int(self.transport.read_reg_stable(_ADDR_SEG_START))
        self._readout_start_ptr = start
        self._readout_gen = gen
        segment = seg_idx if self._hw_num_segments > 1 else None
        self._readout_segment = segment
        return _Readout(state, self._tlr_count(), start, gen, segment)

    def _reset_window_selectors(self) -> None:
        """Put ``DATA_OFFSET`` back to 0 if another client left it moved: one
        that died in a page, or whose page write an arm overtook.  An arm
        clears it, but nothing would before the next one.  A client still at
        it reads it back itself.

        Not ``RLE_CTRL[1]``: the register also holds run-length enable, and
        a write from what was read here would undo another client's
        configure() made in between.  A run-count select left by another
        client fails the timestamp read instead (:meth:`_check_window_held`);
        this analyzer's own is put back from ``_window_dirty``."""
        read = self.transport.read_reg_stable
        if self._hw_compare_caps & _COMPARE_CAPS_DATA_OFFSET and int(read(_ADDR_DATA_OFFSET)):
            self._check_lock_held()
            self.transport.write_reg(_ADDR_DATA_OFFSET, 0)

    def _readout_end(self, begin: _Readout) -> None:
        """End of a readout: raise when anything recorded at its start
        changed.  The samples and timestamps may then come from different
        captures or slots, or from the build defaults, and a window read may
        have lost a command."""
        self._readout_start_ptr = None
        self._readout_gen = None
        self._readout_segment = None
        tlr = self._tlr_count()
        if tlr != begin.tlr_count:
            raise ManagerResetError(
                f"the TAP passed through Test-Logic-Reset during the readout "
                f"(MGR_TLR_COUNT {begin.tlr_count} before, {tlr} after), which "
                "resets this hub's JTAG protocol"
            )
        # Read SEG_START and CAPTURE_GEN before the slot check, so it covers
        # them, and compare them after it: a slot reset also moves them, and
        # ManagerResetError says more.
        start = None
        if begin.state is not None:
            start = int(self.transport.read_reg_stable(_ADDR_SEG_START))
        gen = self._capture_gen()
        segment = None
        if begin.segment is not None:
            (segment,) = self._read_late([_ADDR_SEG_SEL])
        if begin.state is not None:
            now = self._slot_state()
            if now != begin.state:
                raise ManagerResetError(
                    "the core manager changed during the readout (slot, slot "
                    f"epoch, hub epoch, other controllers' selects "
                    f"{tuple(begin.state)} before, {tuple(now)} after): a reset, "
                    "or another controller's slot select, may have mixed in "
                    "another slot's data or the build defaults"
                )
            if start != begin.start_ptr:
                raise CaptureChangedError(
                    f"SEG_START moved from {begin.start_ptr} to {start} during "
                    "the readout: the core was re-armed, or another session "
                    "selected another segment"
                )
        if gen != begin.capture_gen:
            raise CaptureChangedError(
                f"CAPTURE_GEN moved from {begin.capture_gen} to {gen} during the "
                "readout: the core was armed or reset again, and the samples "
                "read may mix two captures"
            )
        if segment != begin.segment:
            raise CaptureChangedError(
                f"SEG_SEL moved from {begin.segment} to {segment} during the "
                "readout: another client selected another segment"
            )

    def _read_late(self, addrs: list[int]) -> list[int]:
        """Registers read after window reads, which leave the first read of a
        v0.3.0 core one behind."""
        if self._has_first_burst_engine():
            return self._read_settled(addrs)
        return [int(self.transport.read_reg_stable(a)) for a in addrs]

    def _capture_marks(self) -> tuple[bool, int, int]:
        """What another arm moves on a core without ``CAPTURE_GEN``: whether
        the capture is finished, its length and its start pointer.  The same
        three can also come from another capture, so equal proves nothing."""
        status, length, start = self._read_late(
            [_ADDR_STATUS, _ADDR_CAPTURE_LEN, _ADDR_SEG_START]
        )
        finished = status & (_STATUS_DONE | _STATUS_CMD_BUSY) == _STATUS_DONE
        return finished, length, start

    def _read_data_block(self, total_words: int, sample_width: int = 32) -> list[int]:
        """DATA words from a slot with burst wiring: ``read_block`` when the
        transport bursts it, else the register window (packed where the
        transport can, as whole *sample_width*-bit samples), paged past its
        end."""
        if self.transport.bursts_data_window():
            return self._segment_held(
                self.transport.read_block, _ADDR_DATA_BASE, total_words
            )
        window_block = self._packed_window_reader(sample_width)
        return self._read_window(_ADDR_DATA_BASE, total_words, window_block, window_block,
                                 align=(sample_width + 31) // 32)

    @_selected_transaction
    @_burst_epoch_checked
    @_window_limited
    def _read_data_words(self, total_words: int) -> list[int]:
        sw = self._config.sample_width if self._config else 8
        # read_block returns 32-bit words, so samples wider than that (e.g. the
        # 152-bit AXI monitor) come whole from read_sample_block: one 256-bit
        # scan per sample, ~1/15th the quartus_stp commands of a per-word read
        # (~20s -> ~1-2s for 1024 samples).  The transport bursts them on its
        # usual chain, or with on_control_chain on the core's own one.
        has_burst = self._selected_slot_has_burst()
        on_control = self._burst_off_data_chain(has_burst)
        if sw > 32 or on_control:
            # A manager slot without burst wiring reads zeros from the shared
            # burst engine, so only the window path is safe there.
            sample_burst = getattr(self.transport, "read_sample_block", None)
            if sample_burst is not None and has_burst:
                words_per_sample = (sw + 31) // 32
                n_samples = total_words // words_per_sample
                kwargs = self._burst_chain_kwargs(on_control)
                try:
                    words = self._segment_held(
                        sample_burst, _ADDR_DATA_BASE, n_samples, sw, **kwargs
                    )
                except BurstUnavailableError as exc:
                    # Raised before any scan: this session has no burst for
                    # the request.  A burst that ran and failed propagates.
                    _log.info("sample burst unavailable (%s); reading the window", exc)
                else:
                    _log.info(
                        "whole-sample burst: %d samples (%d-bit)",
                        n_samples,
                        sw,
                    )
                    return words
            # The pipelined word path (fast on hw_server; slow per-word on
            # quartus_stp).
            if not has_burst or on_control:
                window_block = self._packed_window_reader(sw)
                return self._read_window(
                    _ADDR_DATA_BASE, total_words, window_block, window_block,
                    align=(sw + 31) // 32,
                )
            return self._read_data_block(total_words, sw)
        if has_burst:
            return self._read_data_block(total_words, sw)
        # Narrow, non-burst slot: per-word reads (avoids a burst the slot
        # lacks), or blocks where the transport reads those words the same way.
        read = self._read_window_words
        if getattr(self.transport, "stable_window_blocks", False) is True:
            read = self._packed_window_reader(sw)
        return self._read_window(_ADDR_DATA_BASE, total_words, read, read)

    def _packed_window_reader(self, width: int):
        """A ``read(addr, words)`` of window words holding whole *width*-bit
        values: the transport's ``read_window_packed``, which may send only
        the values' bytes (the UDP link's ``READ_PACKED``)."""
        if getattr(self.transport, "packed_window_reads", False) is not True:
            return self.transport.read_window_block
        packed = self.transport.read_window_packed
        return lambda addr, words: packed(addr, words, width)

    def _read_window_words(self, addr: int, words: int) -> list[int]:
        """Read window words one register read each."""
        check_data_window(addr, words, self.transport.data_window_end)
        read = self.transport.read_reg_stable
        return [int(read(addr + i * 4)) for i in range(words)]

    def capture(self, timeout: float = 10.0) -> CaptureResult:
        """Wait for the armed capture to finish and read it back: on a
        segmented core segment 0 (:meth:`capture_segment` reads the others).

        Call `configure` and `arm` first.  Raises `TimeoutError` if the core
        is not done within ``timeout`` seconds.  Behind a core manager with
        epochs, raises :class:`ManagerResetError` if the slot was reset (or,
        with no ``instance``, the hub's active slot moved) since
        :meth:`configure` or during the readout, and
        :class:`CaptureChangedError` if the capture changed under it.  On a
        segmented core, raises :class:`LockLostError` before selecting the
        segment if a lock this analyzer claimed is gone.
        """
        if self._config is None:
            raise RuntimeError("call configure() before capture()")
        scope = self._scope_ops()
        self._prefetch(scope, [("r", _ADDR_STATUS)], scope, self._readout_begin_ops(
            0 if self._hw_num_segments > 1 else None, True))
        if not self.wait_done(timeout):
            raise CaptureNotReady("capture did not complete within timeout")

        with self._selected():
            # SEG_SEL keeps the last segment anyone read, through configure()
            # and arm() too.
            segment = 0 if self._hw_num_segments > 1 else None
            return self._read_capture(segment, finished=True)

    def wait_all_segments_done(
        self, timeout: float = 10.0, poll_interval: float = 0.05
    ) -> bool:
        """Wait until all segments have completed capture."""
        return self.wait_done(timeout, poll_interval)

    def capture_segment(self, seg_idx: int, timeout: float = 10.0) -> CaptureResult:
        """Wait until all segments are done and read one of them back.

        Raises `ValueError` for a segment the core does not have, and like
        :meth:`capture` otherwise."""
        if self._config is None:
            raise RuntimeError("call configure() before capture_segment()")
        seg_idx = operator.index(seg_idx)
        if not 0 <= seg_idx < self._hw_num_segments:
            raise ValueError(
                f"segment must be 0..{self._hw_num_segments - 1}, got {seg_idx}"
            )
        if not self.wait_done(timeout):
            raise CaptureNotReady("capture did not complete within timeout")
        with self._selected():
            return self._read_capture(seg_idx, finished=True)

    def _warn_old_capture(self, seg_idx: int | None) -> None:
        """Warn when a v0.4.x core may have put old samples in this capture.

        Two faults, fixed in v0.5.0, which the samples do not show:

        - One segment: the core stops storing while it holds a finished
          capture, yet still counts the samples from before as pre-trigger
          history of the next one.  A reset clears that count.
        - Several segments: the write pointer of an idle or unfinished core
          overrides the one the arm sets, so segment 0 starts elsewhere.
          (The Verilog core of v0.4.9 is fixed for an idle core, but reports
          nothing to tell it by.)

        A capture that this analyzer did not arm can have either.
        """
        if not self._window_unreported():
            return
        if self._hw_num_segments > 1:
            if self._armed_from != "done" and not seg_idx:
                _log.warning(
                    "segment 0 can hold old samples: this v0.4.x core can start "
                    "it at the wrong address unless it is armed while it holds "
                    "a finished capture. Arm it again after this one to avoid "
                    "that, or rebuild the design with a current release"
                )
        elif self._config.pretrigger and self._armed_from not in (
            "idle", "reset", "startup"
        ):
            _log.warning(
                "samples before the trigger can be old: this v0.4.x core can "
                "keep them from before its previous capture. Call reset() "
                "before arm(), with startup_arm off, to avoid that, or rebuild "
                "the design with a current release"
            )

    def _read_capture(self, seg_idx: int | None, *, finished: bool = False) -> CaptureResult:
        """Read the finished capture: segment *seg_idx* (selected through
        SEG_SEL; the burst engine reads seg_start_ptr[seg_sel], stable after
        all_seg_done), or with ``None`` the only one there is.  Call with
        this analyzer selected, in a transaction.  With *finished* the whole
        capture must still be done; a ring's windows are read while it runs,
        and carry the segment's ``after_gap``."""
        self._prefetch(self._readout_begin_ops(seg_idx, finished))
        readout = self._readout_begin(seg_idx)
        read_reg = self.transport.read_reg_stable
        status = int(read_reg(_ADDR_STATUS))
        if finished and status & (_STATUS_DONE | _STATUS_CMD_BUSY) != _STATUS_DONE:
            # Armed or reset after the caller saw DONE, before _readout_begin
            # read CAPTURE_GEN; a slot reset explains it better.
            self._readout_end(readout)
            raise CaptureChangedError(
                f"the capture is no longer finished (STATUS 0x{status:X}): another "
                "controller armed or reset the core"
            )
        # A ring's windows come with CAPTURE_GEN.
        marks = self._capture_marks() if finished and readout.capture_gen is None else None
        if marks is not None and not marks[0]:  # armed since the read of STATUS
            self._readout_end(readout)
            raise CaptureChangedError(
                "the capture is no longer finished: another controller armed or "
                "reset the core"
            )
        fallback_total = self._config.pretrigger + self._config.posttrigger + 1
        # The length the marks compare, if there are any: one read apart
        # from them could come from another capture.
        if marks is not None:
            reported_total = marks[1]
        else:
            # On a segmented clock-limited run-length core it is SEG_SEL's.
            self._check_segment_held()
            reported_total = int(read_reg(_ADDR_CAPTURE_LEN))
            self._check_segment_held()
            if finished and readout.capture_gen is not None and reported_total == 0:
                # A finished capture has a length: a reset of the sample side
                # alone, which CAPTURE_GEN does not count, cleared it.
                self._readout_end(readout)
                raise CaptureChangedError(
                    "CAPTURE_LEN reads 0 for a finished capture: the core's sample "
                    "side was reset, and its buffer no longer holds the capture"
                )
        if 0 < reported_total <= self._config.depth:
            total = reported_total
        else:
            total = fallback_total
        if self._has_first_burst_engine():
            _log.warning(
                "this core is v0.3.0 or older, and its captures can be wrong "
                "where the host cannot tell: the first sample (or the trigger, with "
                "storage qualification) can be missing, and a sample clock that is "
                "stopped or far slower than JTAG returns old values%s. See "
                "docs/14_transports.md; rebuild the design with a current release",
                "; its timestamps wrap every 2**32 sample clocks"
                if self._hw_timestamp_w > 32
                else "",
            )
        self._warn_old_capture(seg_idx)
        self._window_zero_lanes = []
        self._window_seen = False
        sw = self._config.sample_width
        words_per_sample = (sw + 31) // 32
        self._prefetch(self._data_words_ops(total * words_per_sample))
        raw = self._read_data_words(total * words_per_sample)
        mask = (1 << sw) - 1
        if words_per_sample == 1:
            samples = [v & mask for v in raw]
        else:
            # Wide samples: reassemble from 32-bit chunks.
            samples = []
            for i in range(0, len(raw), words_per_sample):
                val = 0
                for j in range(min(words_per_sample, len(raw) - i)):
                    val |= (raw[i + j] & 0xFFFFFFFF) << (j * 32)
                samples.append(val & mask)

        self._prefetch(self._readout_end_ops(readout, finished, marks))
        timestamps = self._read_timestamps(total)
        run_lengths = self._read_run_lengths(total)
        marks_after = None if marks is None else self._capture_marks()
        status_after = None
        if finished and marks is None and readout.capture_gen is not None:
            # A reset of the sample side alone does not move CAPTURE_GEN.
            (status_after,) = self._read_late([_ADDR_STATUS])
        gap = False
        if not finished:
            # Also selected by SEG_SEL, so before _readout_end() checks it.
            gap = bool(self._read_late([_ADDR_STREAM_STATUS])[0] & _STREAM_STATUS_GAP)
        self._readout_end(readout)
        if status_after is not None and (
            status_after & (_STATUS_DONE | _STATUS_CMD_BUSY) != _STATUS_DONE
        ):
            raise CaptureChangedError(
                f"the capture is no longer finished after the readout (STATUS "
                f"0x{status_after:X}): the core's sample side was reset, and the "
                "samples read may not be the capture's"
            )
        if marks_after != marks:
            raise CaptureChangedError(
                "the capture (finished, CAPTURE_LEN, SEG_START) went from "
                f"{marks} to {marks_after} during the readout: the core was armed "
                "or reset again, and the samples read may mix two captures"
            )
        if self._window_zero_lanes and not self._window_seen:
            _log.warning(
                "every %s reads 0: either that is what was captured, or this "
                "v0.4.x core was built with USER1_DATA_EN=0, which it cannot "
                "report, and must be read with burst readout",
                " and ".join(self._window_zero_lanes),
            )

        return CaptureResult(
            config=self._config,
            samples=samples,
            overflow=bool(status & _STATUS_OVERFLOW),
            timestamps=timestamps,
            segment=0 if seg_idx is None else seg_idx,
            run_lengths=run_lengths,
            after_gap=gap,
        )

    def export_json(self, result: CaptureResult) -> Dict:
        """Return ``result`` as the JSON export dictionary (see chapter 15)."""
        cfg = result.config
        d: Dict = {
            "version": "1.0",
            "sample_clock_hz": cfg.sample_clock_hz,
            "sample_width": cfg.sample_width,
            "depth": cfg.depth,
            "pretrigger": cfg.pretrigger,
            "posttrigger": cfg.posttrigger,
            "channel": cfg.channel,
            "decimation": cfg.decimation,
            # Recorded so an offline reader knows whether the samples are
            # consecutive cycles. AXI reassembly, for one, is only sound when
            # they are (see axi_decode.decode_axi).
            "stor_qual_mode": cfg.stor_qual_mode,
            "ext_trigger_mode": cfg.ext_trigger_mode,
            "trigger": {
                "mode": cfg.trigger.mode,
                "value": cfg.trigger.value,
                "mask": cfg.trigger.mask,
            },
            "overflow": result.overflow,
            "segment": result.segment,
            "samples": [{"index": i, "value": v} for i, v in enumerate(result.samples)],
        }
        if cfg.probes:
            # The field map, so a reader does not have to guess it back from
            # the flattened width -- several geometries share one width.
            d["probes"] = [
                {"name": pr.name, "width": pr.width, "lsb": pr.lsb}
                for pr in cfg.probes
            ]
        if result.timestamps:
            d["timestamps"] = [
                {"index": i, "value": v} for i, v in enumerate(result.timestamps)
            ]
        if result.run_lengths:
            # Sample clocks per entry; the last one is cut where the capture
            # ended (see CaptureResult.run_lengths).
            d["run_lengths"] = [
                {"index": i, "value": v} for i, v in enumerate(result.run_lengths)
            ]
        if result.seq is not None:
            # Continuous capture (Analyzer.stream_segments).
            d["stream"] = {
                "seq": result.seq,
                "after_gap": result.after_gap,
                "lost": result.lost,
            }
        return d

    def write_json(self, result: CaptureResult, out_path: str) -> None:
        """Write ``result`` to ``out_path`` as JSON."""
        Path(out_path).write_text(
            json.dumps(self.export_json(result), indent=2), encoding="utf-8"
        )

    def export_csv_text(self, result: CaptureResult) -> str:
        """Return ``result`` as CSV text: ``index,value``, plus ``timestamp`` and
        ``run_length`` columns when the capture has them."""
        n = len(result.samples)
        columns: list[tuple[str, list[int]]] = []
        if result.timestamps:
            columns.append(("timestamp", result.timestamps))
        if len(result.run_lengths) == n and n:
            columns.append(("run_length", result.run_lengths))
        if result.timestamps:
            # Rows stop at the shorter of samples and timestamps, as before.
            n = min(n, len(result.timestamps))
        lines = [",".join(["index", "value", *(name for name, _ in columns)])]
        for i in range(n):
            row = [str(i), str(result.samples[i]), *(str(col[i]) for _, col in columns)]
            lines.append(",".join(row))
        return "\n".join(lines) + "\n"

    def write_csv(self, result: CaptureResult, out_path: str) -> None:
        """Write ``result`` to ``out_path`` as CSV."""
        Path(out_path).write_text(self.export_csv_text(result), encoding="ascii")

    def export_vcd_text(self, result: CaptureResult) -> str:
        """Return ``result`` as VCD text: one signal per probe (a single ``sample``
        signal without probes), plus ``timestamp`` when the core has one.
        """
        cfg = result.config
        sig_w = cfg.sample_width
        # One time unit per stored sample: the viewer's x-axis then reads sample
        # indices (each `#` line is a sample), not real nanoseconds. Surfer has no
        # "samples" time unit, so the axis is still labelled "ns" — but the number
        # equals the sample number. The real sample rate stays in the JSON metadata
        # (sample_clock_hz) for anyone who needs to convert back to time.
        timescale_ns = 1

        # Build signal list: use probe definitions if available, else one raw signal.
        signals: list[tuple[str, str, int, int]] = []  # (var_id, name, width, lsb)
        next_id = ord("a")
        if cfg.probes:
            for probe in cfg.probes:
                signals.append((_vcd_id(next_id), probe.name, probe.width, probe.lsb))
                next_id += 1
        else:
            signals.append(("s", "sample", sig_w, 0))
            next_id = ord("t")

        # Add timestamp signal if available
        ts_var_id = ""
        if result.timestamps:
            ts_var_id = _vcd_id(next_id)

        lines = [
            "$date",
            "  generated by fcapz",
            "$end",
            "$version",
            "  fcapz-mvp",
            "$end",
            "$timescale",
            f"  {timescale_ns} ns",
            "$end",
            "$scope module logic $end",
        ]
        for var_id, name, width, _ in signals:
            lines.append(f"$var wire {width} {var_id} {name} $end")
        if ts_var_id:
            ts_w = self._hw_timestamp_w if self._hw_timestamp_w else 32
            lines.append(f"$var wire {ts_w} {ts_var_id} timestamp $end")
        lines.extend([
            "$upscope $end",
            "$enddefinitions $end",
            "$dumpvars",
        ])
        for var_id, _, width, _ in signals:
            lines.append(f"b{'0' * width} {var_id}")
        if ts_var_id:
            lines.append(f"b{'0' * ts_w} {ts_var_id}")
        lines.append("$end")

        sim_times = vcd_simulation_times(result)
        for i, sample in enumerate(result.samples):
            lines.append(f"#{sim_times[i]}")
            for var_id, _, width, lsb in signals:
                val = (sample >> lsb) & ((1 << width) - 1)
                bits = format(val, f"0{width}b")
                lines.append(f"b{bits} {var_id}")
            if ts_var_id and i < len(result.timestamps):
                ts_bits = format(result.timestamps[i], f"0{ts_w}b")
                lines.append(f"b{ts_bits} {ts_var_id}")
        if sim_times and _last_entry_clocks(result) > 1:
            # Close the dump where the last run ends, so its length survives.
            lines.append(f"#{sim_times[-1] + _last_entry_clocks(result)}")
        return "\n".join(lines) + "\n"

    def write_vcd(self, result: CaptureResult, out_path: str) -> None:
        """Write ``result`` to ``out_path`` as VCD."""
        Path(out_path).write_text(self.export_vcd_text(result), encoding="ascii")

    def export_vcd_text_segments(self, results: List[CaptureResult]) -> str:
        """All segments in one VCD, concatenated on the time axis.

        Segments are separate trigger windows with no shared timebase, so each
        segment is placed right after the previous one and a ``segment`` wire
        marks which window a sample came from.  Same single ``logic`` scope as
        :meth:`export_vcd_text`, so viewers treat both shapes identically.
        """
        if len(results) == 1:
            return self.export_vcd_text(results[0])
        cfg = results[0].config
        sig_w = cfg.sample_width
        # One time unit per sample — x-axis reads sample indices (see export_vcd_text).
        timescale_ns = 1

        signals: list[tuple[str, str, int, int]] = []  # (var_id, name, width, lsb)
        next_id = ord("a")
        if cfg.probes:
            for probe in cfg.probes:
                signals.append((_vcd_id(next_id), probe.name, probe.width, probe.lsb))
                next_id += 1
        else:
            signals.append(("s", "sample", sig_w, 0))
            next_id = ord("t")
        seg_var_id = _vcd_id(next_id)
        seg_w = max(1, max(int(r.segment) for r in results).bit_length())

        lines = [
            "$date",
            "  generated by fcapz",
            "$end",
            "$version",
            "  fcapz-mvp",
            "$end",
            "$timescale",
            f"  {timescale_ns} ns",
            "$end",
            "$scope module logic $end",
        ]
        for var_id, name, width, _ in signals:
            lines.append(f"$var wire {width} {var_id} {name} $end")
        lines.append(f"$var wire {seg_w} {seg_var_id} segment $end")
        lines.extend([
            "$upscope $end",
            "$enddefinitions $end",
            "$dumpvars",
        ])
        for var_id, _, width, _ in signals:
            lines.append(f"b{'0' * width} {var_id}")
        lines.append(f"b{'0' * seg_w} {seg_var_id}")
        lines.append("$end")

        offset = 0
        for result in results:
            sim_times = vcd_simulation_times(result)
            for i, sample in enumerate(result.samples):
                lines.append(f"#{offset + sim_times[i]}")
                if i == 0:
                    lines.append(f"b{int(result.segment):0{seg_w}b} {seg_var_id}")
                for var_id, _, width, lsb in signals:
                    val = (sample >> lsb) & ((1 << width) - 1)
                    lines.append(f"b{val:0{width}b} {var_id}")
            if sim_times:
                # The next segment starts where this one's last entry ends.
                offset += sim_times[-1] + _last_entry_clocks(result)
        if results[-1].samples and _last_entry_clocks(results[-1]) > 1:
            lines.append(f"#{offset}")
        return "\n".join(lines) + "\n"

    def capture_continuous(
        self,
        count: int = 0,
        timeout_per: float = 10.0,
        force_idle: bool = False,
    ):
        """Generator that yields successive ``CaptureResult`` objects.

        After each capture completes, the core is **automatically re-armed**
        (same idea as “continuous” / auto re-arm in many vendor ILAs): each
        iteration calls :meth:`arm`, then :meth:`capture` to wait for the next
        trigger and read back. Yields *count* results, or runs indefinitely if
        *count* is 0.

        On a bitstream that boots with ``STARTUP_ARM=1`` the first iteration
        would otherwise inherit the power-up capture window. Pass
        ``force_idle=True`` to call :meth:`force_idle` once before the first
        arm so the stream starts from a known-idle state. Defaults to ``False``
        to preserve the original behavior (and leave the from-boot window
        observable for callers that want it).
        """
        if self._config is None:
            raise RuntimeError("call configure() before capture_continuous()")
        if force_idle:
            self.force_idle()
        yielded = 0
        while count == 0 or yielded < count:
            self.arm()
            result = self.capture(timeout=timeout_per)
            yield result
            yielded += 1

    def stream_segments(
        self,
        count: int = 0,
        *,
        raw: bool = False,
        timeout: float = 10.0,
        poll_interval: float = 0.005,
    ) -> Iterator[CaptureResult]:
        """Generator: continuous capture on a segmented core, one
        ``CaptureResult`` per window, in order, for as long as it runs.

        The core does not stop after its last segment: it wraps to segment 0
        and keeps capturing, one window per segment, into every segment the
        host has read and released.  This generator reads each completed
        window, releases its segment, and yields it; ``result.seq`` numbers
        the windows.  When the host falls behind and every segment holds an
        unread window the core waits, writing nothing; the first window after
        the wait has ``after_gap`` set, and ``lost`` counts what the waits cost.

        With ``raw=False`` each window is a triggered capture as configured.
        With ``raw=True`` every stored sample is a trigger and the windows
        are consecutive blocks: with no wait in between, the last sample of
        one window and the first of the next are consecutive stored samples
        (after decimation).  Raw blocks need ``pretrigger=0``,
        ``posttrigger >= 1`` and no trigger delay or holdoff; use
        ``posttrigger = segment depth - 1`` for the fewest windows.

        Call :meth:`configure` first; this arms the core itself.  Yields
        *count* windows, or runs until closed if *count* is 0, and leaves the
        core reset (:meth:`reset`).  Needs ``COMPARE_CAPS`` bit 23 (a core with
        NUM_SEGMENTS > 1); not with run-length capture or, with ``raw=True``,
        storage qualification.  Raises :class:`CaptureNotReady` if no window
        completes within *timeout* seconds, and :class:`CaptureChangedError`
        if another controller arms the core or touches the ring meanwhile.
        Raises :class:`LockLostError`, and leaves the core as it is, if a lock
        this analyzer claimed is gone, also while the caller held a window.
        """
        config = self._config
        if config is None:
            raise RuntimeError("call configure() before stream_segments()")
        if not (self._hw_compare_caps & _COMPARE_CAPS_STREAM and self._hw_num_segments > 1):
            raise RuntimeError(
                "continuous capture needs a segmented core (NUM_SEGMENTS > 1) "
                "that reports COMPARE_CAPS bit 23"
            )
        if count < 0:
            raise ValueError("count must be >= 0")
        if config.rle:
            raise ValueError("continuous capture does not support run-length capture")
        if raw and config.pretrigger:
            raise ValueError("raw blocks need pretrigger=0")
        if raw and config.stor_qual_mode:
            raise ValueError("raw blocks do not support storage qualification")
        if raw and (config.trigger_delay or config.trigger_holdoff):
            # Both hold off the next window's trigger, which leaves a gap
            # the core does not mark.
            raise ValueError("raw blocks need trigger_delay=0 and trigger_holdoff=0")
        if raw and config.posttrigger < 1:
            # A one-sample window completes on the clock after its trigger
            # without storing it, so every other sample would be lost.
            raise ValueError("raw blocks need posttrigger >= 1")
        nseg = self._hw_num_segments
        ctrl = _STREAM_CTRL_RING | (_STREAM_CTRL_RAW if raw else 0)
        owned = False
        session: int | None = None
        stream_gen: int | None = None
        slot_epoch = self._core_moves  # the core this stream is armed on
        try:
            with self._selected():
                # Refuse before turning the ring on, and arm in the same
                # selection, so no other command comes between them.  The
                # slot check comes first, so the ring write cannot go to
                # another slot.  If the arm finds a command still pending,
                # turn the ring back off rather than leave it on for a later
                # arm; after a ManagerResetError the slot is someone else's.
                self._check_lock_held()
                self._check_configured_state("before streaming")
                self._wait_ctrl_cmd_idle()
                # arm() checks this too, but would then leave the ring on.
                self._end_own_ring()
                self._check_settings_held(self._capture_gen())
                self._check_lock_held()  # again: it can go during the wait
                self.transport.write_reg(_ADDR_STREAM_CTRL, ctrl)
                self._ring_ctrl = ctrl
                self._ring_gen = self._expected_gen
                try:
                    self.arm()
                except CommandPendingError:
                    try:
                        self._check_lock_held()
                    except LockLostError:
                        self._ring_ctrl = 0  # someone else's now
                        raise
                    self.transport.write_reg(_ADDR_STREAM_CTRL, 0)
                    self._ring_ctrl = 0
                    raise
                except (CaptureChangedError, LockLostError, ManagerResetError):
                    self._ring_ctrl = 0  # someone else's now
                    raise
                except BaseException:
                    self._ring_armed = True  # the next arm turns it off
                    raise
                self._ring_armed = True
                self._ring_gen = self._armed_gen
            owned = True
            # This stream's arm, kept: a later arm() on this analyzer moves
            # _armed_gen, and that capture is not this stream's to stop.
            stream_gen = self._armed_gen
            session = self._stream_wait_session(stream_gen, timeout)
            next_seq = 0
            yielded = 0
            while count == 0 or yielded < count:
                completed = self._stream_wait_window(
                    ctrl, session, stream_gen, next_seq, timeout, poll_interval,
                    slot_epoch,
                )
                ready = (completed - next_seq) & _STREAM_SEQ_MASK
                if ready > nseg:
                    raise CaptureChangedError(
                        f"the ring reports {ready} unread windows with {nseg} "
                        "segments: another controller released windows this "
                        "host had not read"
                    )
                if count:
                    ready = min(ready, count - yielded)
                batch = []
                with self._selected():
                    self._check_stream_slot(slot_epoch)
                    for _ in range(ready):
                        result = self._read_capture(next_seq % nseg)
                        result.seq = next_seq
                        batch.append(result)
                        next_seq = (next_seq + 1) & _STREAM_SEQ_MASK
                    lost = self._stream_field(ctrl, _STREAM_FIELD_LOST)
                    # Released before the windows are handed out, so the
                    # core keeps capturing while the caller works on them.
                    self._stream_release(ctrl, session, next_seq, timeout)
                for result in batch:
                    result.lost = lost
                    yield result
                    yielded += 1
        except KeyboardInterrupt:
            if owned:
                owned = False
                try:
                    self._stream_stop(session, stream_gen, slot_epoch)
                except Exception as exc:  # noqa: BLE001 - the interrupt is raised
                    _log.warning(
                        "could not stop the continuous capture (%s): it runs "
                        "until the core is configured or reset again", exc
                    )
            raise
        except (CaptureChangedError, ManagerResetError):
            owned = False  # someone else holds the core now; leave it alone
            raise
        except LockLostError:
            owned = False
            self._ring_ctrl = 0
            self._ring_armed = False
            raise
        except Exception:
            # Stop the ring, but never let that replace the error: after a
            # write of unknown outcome the link is often gone, and the
            # cleanup's own "not connected" would hide what happened.
            if owned:
                owned = False
                try:
                    self._stream_stop(session, stream_gen, slot_epoch)
                except Exception as exc:  # noqa: BLE001 - the stream's error is raised
                    # _ring_armed is left as it is: still set for a ring this
                    # analyzer owns, cleared if it moved to another slot.
                    _log.warning(
                        "could not stop the continuous capture (%s): it runs "
                        "until the core is configured or reset again", exc
                    )
            raise
        finally:
            if owned:
                self._stream_stop(session, stream_gen, slot_epoch)

    def _stream_field(self, ctrl: int, index: int) -> int:
        """STREAM_DATA field *index*, selected in the same operation as the
        read.  Call with this analyzer selected.  Raises
        :class:`LockLostError` before the write if a claimed lock is gone."""
        self._check_lock_held()
        (value,) = self.transport.read_regs_after_write(
            _ADDR_STREAM_CTRL, ctrl | (index << 4), [_ADDR_STREAM_DATA]
        )
        return int(value) & 0xFFFF_FFFF

    def _stream_completed(self, ctrl: int) -> tuple[int, int]:
        """(session, completed windows).  Call with this analyzer selected."""
        word = self._stream_field(ctrl, _STREAM_FIELD_COMPLETED)
        return word >> 24, word & _STREAM_SEQ_MASK

    def _stream_wait_session(self, stream_gen: int | None, timeout: float) -> int:
        """Wait until the ring state published to JTAG is from after this
        arm (``STREAM_STATUS[6]``); return its session.  Session and flag
        come from one read, so they describe the same snapshot."""
        deadline = time.monotonic() + timeout
        while True:
            with self._selected():
                status = int(self.transport.read_reg(_ADDR_STREAM_STATUS))
                gen = self._capture_gen()
            if stream_gen is not None and gen != stream_gen:
                raise CaptureChangedError(
                    f"CAPTURE_GEN moved from {stream_gen} to {gen} after "
                    "this arm: another controller armed or reset the core"
                )
            if status & _STREAM_STATUS_CURRENT:
                if not status & _STREAM_STATUS_ON:
                    raise RuntimeError(
                        "the ring did not start on arm (run-length capture "
                        "left on, or a core without continuous capture)"
                    )
                return (status >> 8) & 0xFF
            if time.monotonic() >= deadline:
                raise CaptureNotReady("the ring's state after the arm never reached JTAG")

    def _check_stream_slot(self, slot_epoch: int | None) -> None:
        """Raise :class:`CaptureChangedError` if this analyzer moved to
        another core since the stream with *slot_epoch* was armed."""
        if slot_epoch is not None and slot_epoch != self._core_moves:
            raise CaptureChangedError(
                "the analyzer moved to another slot since this stream's arm")

    def _stream_stop(self, session: int | None, stream_gen: int | None,
                     slot_epoch: int | None = None) -> None:
        """Turn the ring off and reset the core, unless another controller
        has armed or reset it since this stream did (the session in
        ``STREAM_STATUS`` or ``CAPTURE_GEN`` moved) or took the seam lock:
        that capture is theirs.
        The check reads only, and the check, the write and the reset run in
        one scope, so no other client of this transport comes in between."""
        try:
            self._stream_stop_own(session, stream_gen, slot_epoch)
        except LockLostError:
            # Not raised: it would replace the error the stream ended with.
            self._ring_ctrl = 0
            self._ring_armed = False

    def _stream_stop_own(self, session: int | None, stream_gen: int | None,
                         slot_epoch: int | None = None) -> None:
        """:meth:`_stream_stop`, raising :class:`LockLostError`."""
        with self._selected():
            if slot_epoch is not None and slot_epoch != self._core_moves:
                return  # the analyzer is on another core now: not this ring
            self._check_lock_held()
            status = int(self.transport.read_reg(_ADDR_STREAM_STATUS))
            gen = self._capture_gen()
            if (session is not None and (status >> 8) & 0xFF != session) or (
                stream_gen is not None and gen != stream_gen
            ):
                return
            self.transport.write_reg(_ADDR_STREAM_CTRL, 0)
            self._ring_ctrl = 0
            self._ring_armed = False
            self.reset()

    def _stream_wait_window(
        self, ctrl: int, session: int, stream_gen: int | None, next_seq: int,
        timeout: float, poll_interval: float, slot_epoch: int | None = None,
    ) -> int:
        """Poll until window *next_seq* has completed; return the count.
        Polling writes ``STREAM_CTRL``, so not once the core was armed or
        reset again, also by this analyzer while the caller held a window."""
        deadline = time.monotonic() + timeout
        while True:
            with self._selected():
                self._check_stream_slot(slot_epoch)
                gen = self._capture_gen() if stream_gen is not None else None
                if gen != stream_gen:
                    raise CaptureChangedError(
                        f"CAPTURE_GEN moved from {stream_gen} to {gen} since this "
                        "stream's arm: the core was armed or reset again"
                    )
                got, completed = self._stream_completed(ctrl)
            if got != session:
                raise CaptureChangedError(
                    f"the ring's session moved from {session} to {got}: another "
                    "controller armed or reset the core"
                )
            if completed != next_seq:
                return completed
            if time.monotonic() >= deadline:
                if self._config_state is not None:
                    with self._selected():
                        self._check_configured_state("while streaming")
                raise CaptureNotReady(
                    f"no window completed within {timeout} s (window {next_seq})"
                )
            time.sleep(poll_interval)

    def _stream_release(self, ctrl: int, session: int, through: int, timeout: float) -> None:
        """Release every window before *through* and check the core took it.
        Call with this analyzer selected."""
        read = self.transport.read_reg
        deadline = time.monotonic() + timeout
        while read(_ADDR_STREAM_STATUS) & _STREAM_STATUS_REL_BUSY:
            # Another release in flight: a write now would be dropped.
            if time.monotonic() >= deadline:
                raise CaptureChangedError("the ring's release mailbox stayed busy")
        self._check_lock_held()
        self.transport.write_reg(_ADDR_STREAM_RELEASE, ((session & 0xFF) << 24) | through)
        while True:
            status = int(read(_ADDR_STREAM_STATUS))
            if not status & _STREAM_STATUS_REL_BUSY:
                released = self._stream_field(ctrl, _STREAM_FIELD_RELEASED)
                if released == through:
                    return
                if status & _STREAM_STATUS_REL_ERR:
                    raise CaptureChangedError(
                        f"the core refused the release through window {through} "
                        f"(session {session}): another controller armed or "
                        "reset the core, or released windows itself"
                    )
            if time.monotonic() >= deadline:
                raise CaptureChangedError(
                    f"the release through window {through} never showed "
                    "(another controller may hold the ring)"
                )

    @_selected_transaction
    def _read_ela_probe_registers_raw(
        self,
    ) -> tuple[int, int, int, int, int, int, int, int, int, int]:
        """Read ELA identity / feature registers on this analyzer's chain."""
        piped = getattr(self.transport, "read_regs_pipelined_user1", None)
        if callable(piped):
            vals = piped(list(_ELA_PROBE_ADDRS))
            version = int(vals[0])
            sample_w = int(vals[1])
            depth = int(vals[2])
            num_chan = int(vals[3])
            features = int(vals[4])
            timestamp_w = int(vals[5])
            num_segments = max(1, int(vals[6]))
            probe_mux_w = int(vals[7])
            compare_caps = int(vals[8])
            rle_w = int(vals[9])
        else:
            _vread = self.transport.read_reg_stable
            version = int(_vread(_ADDR_VERSION))
            sample_w = int(_vread(_ADDR_SAMPLE_W))
            depth = int(_vread(_ADDR_DEPTH))
            num_chan = int(_vread(_ADDR_NUM_CHAN))
            features = int(_vread(_ADDR_FEATURES))
            timestamp_w = int(_vread(_ADDR_TIMESTAMP_W))
            num_segments = max(1, int(_vread(_ADDR_NUM_SEGMENTS)))
            probe_mux_w = int(_vread(_ADDR_PROBE_MUX_W))
            compare_caps = int(_vread(_ADDR_COMPARE_CAPS))
            rle_w = int(_vread(_ADDR_RLE_W))
        if not 0 <= rle_w <= _RLE_MAX_W:
            rle_w = 0
        if compare_caps == 0:
            compare_caps = _COMPARE_CAPS_LEGACY_FULL
        return (
            version,
            sample_w,
            depth,
            num_chan,
            features,
            timestamp_w,
            num_segments,
            probe_mux_w,
            compare_caps,
            rle_w,
        )

    @staticmethod
    def _probe_dict_from_raw(
        version: int,
        sample_w: int,
        depth: int,
        num_chan: int,
        features: int,
        timestamp_w: int,
        num_segments: int,
        probe_mux_w: int,
        compare_caps: int,
        rle_w: int = 0,
    ) -> Dict:
        core_id = version & 0xFFFF
        return {
            "version_major": (version >> 24) & 0xFF,
            "version_minor": (version >> 16) & 0xFF,
            "core_id": core_id,
            "sample_width": sample_w,
            "depth": depth,
            "num_channels": num_chan if num_chan >= 1 else 1,
            "trig_stages": int(features & 0xF),
            "has_storage_qualification": bool(features & _FEATURE_STOR_QUAL),
            "has_decimation": bool(features & (1 << 5)),
            "has_ext_trigger": bool(features & (1 << 6)),
            "has_timestamp": bool(features & (1 << 7)),
            "timestamp_width": timestamp_w,
            "num_segments": num_segments,
            "probe_mux_w": probe_mux_w,
            "compare_caps": compare_caps,
            "compare_modes": [m for m in range(9) if _compare_mode_available(compare_caps, m)],
            "has_dual_compare": _dual_compare_available(compare_caps),
            # WIDE_TRIG cores (e.g. the 160-bit AXI monitor) can trigger across
            # their full sample width, not just comparator A's low 32 bits, via
            # the wide-comparator window that configure() programs.
            "has_wide_trigger": bool(compare_caps & _COMPARE_CAPS_WIDE_TRIG),
            # Run-count width of a run-length capture core (0 = not built).
            "rle_width": rle_w,
        }

    def probe_optional(self) -> Optional[Dict]:
        """Like :meth:`probe` but returns ``None`` if this chain has no fcapz ELA.

        Use this when the host should stay connected for subsidiary BSCAN cores
        (EIO, EJTAG-AXI, UART, …) even if the primary ELA register window does
        not present the ``'LA'`` core id.  JTAG/transport errors still propagate.

        Unlike :meth:`probe`, this can switch a core manager's slot.  When the
        analyzer has no slot of its own (``instance`` is ``None``) and the chain
        is a manager whose active slot is not an ELA, for instance an EIO left
        selected, it selects the manager's first capture slot and keeps it, so
        ``instance`` is set afterwards.
        """
        raw = self._read_ela_probe_registers_raw()
        if (raw[0] & 0xFFFF) != _ELA_CORE_ID:
            slot = self._first_capture_slot_behind_manager(raw[0])
            if slot is None:
                return None
            self.select_instance(slot)
            self._slot_bound_by_type = True
            raw = self._read_ela_probe_registers_raw()
            if (raw[0] & 0xFFFF) != _ELA_CORE_ID:
                return None
        return self._probe_dict_from_raw(*raw)

    def _first_capture_slot_behind_manager(self, version: int) -> Optional[int]:
        """First ELA or AXI monitor slot of a manager on this chain, or ``None``.

        *version* is what ``0x0000`` read.  Only a chain that answered as an
        fcapz register core is asked for the manager block (see
        :func:`~fcapz.transport.register_pipe_identity`).
        """
        if self._instance is not None or (version & 0xFFFF) not in REGISTER_PIPE_CORE_IDS:
            return None
        if getattr(self.transport, "standalone_core", False):
            return None
        try:
            return CoreManager(self.transport, chain=self._chain)._first_capture_slot()
        except RuntimeError:
            return None

    def probe(self) -> Dict:
        """Read the ELA identity and feature registers.

        Verifies the VERSION register's low-16 magic equals the ASCII
        "LA" core identifier (0x4C41, Logic Analyzer).  Raises
        RuntimeError on mismatch so the caller cannot accidentally
        drive a non-fcapz bitstream.

        When the transport exposes
        :meth:`~fcapz.transport.XilinxHwServerTransport.read_regs_pipelined_user1`
        (hw_server), all probe registers share **one** XSDB ``_send`` plus
        a pipeline flush read.
        Otherwise uses :meth:`~fcapz.transport.Transport.read_reg_stable`
        for VERSION, identity, and feature registers.

        Returns a dict with `version_major`, `version_minor`, `core_id`
        (always 0x4C41 on success),         `trig_stages` (FEATURES[3:0]: hardware
        trigger sequencer depth, 0 if absent), `has_storage_qualification`
        (FEATURES[4]), and the rest of the feature flags.
        """
        version, sw, dep, nch, feat, tsw, nseg, pmw, ccaps, rlew = (
            self._read_ela_probe_registers_raw()
        )
        core_id = version & 0xFFFF
        if core_id != _ELA_CORE_ID:
            raise RuntimeError(
                f"ELA core identity check failed at VERSION[15:0]: "
                f"expected 0x{_ELA_CORE_ID:04X} ('LA'), got 0x{core_id:04X}. "
                f"Wrong JTAG chain, wrong bitstream, or core not loaded?"
            )
        return self._probe_dict_from_raw(
            version, sw, dep, nch, feat, tsw, nseg, pmw, ccaps, rlew
        )


def _infer_ir_table_name(tap: str) -> str:
    """Guess the IR-table preset from a tap name (mirrors the web inferIrTable)."""
    t = tap.strip().lower()
    if t.startswith("gw"):
        return "gowin"
    if t.startswith("mpf"):
        return "polarfire"
    if t.startswith(("xcku", "xcvu", "xcau")):
        return "ultrascale"
    if t.startswith(("trion", "titanium", "efinix")):
        return "efinix"
    if t.startswith(("ecp5", "lfe5")):
        return "ecp5"
    return "xilinx7"


# IR-table presets discover_boards probes with, keyed by preset name.  The
# preset inferred from the tap name is tried first, then the rest as a fallback
# so an oddly-named tap is still matched.  ``None`` = the OpenOcdTransport
# default (Xilinx 7-series).
_DISCOVERY_IR_TABLES: Dict[str, Optional[Dict[int, int]]] = {
    "xilinx7": None,
    "ultrascale": OpenOcdTransport.IR_TABLE_US,
    "gowin": OpenOcdTransport.IR_TABLE_GOWIN,
    "polarfire": OpenOcdTransport.IR_TABLE_POLARFIRE,
    "efinix": OpenOcdTransport.IR_TABLE_EFINIX,
    "ecp5": OpenOcdTransport.IR_TABLE_ECP5,
}


def _board_label(tap: str, port: int, identity: Dict) -> str:
    # ASCII only: this string flows through JSON, logs, and possibly a CLI, so
    # avoid non-ASCII typography that some consoles mangle.
    return (
        f"{tap} @ :{port} - {identity['sample_width']}-bit"
        f"x{identity['depth']}x{identity['num_channels']}ch "
        f"v{identity['version_major']}.{identity['version_minor']}"
    )


def _probe_openocd_board(
    *,
    host: str,
    port: int,
    tap: str,
    chain: int,
    timeout_sec: float,
    register: Optional[Callable[[Any], None]] = None,
) -> Optional[Dict]:
    """Probe one OpenOCD tap for an fcapz ELA, trying each IR-table preset.

    Opens a single transport and re-probes under each candidate IR table
    (inferred preset first).  Returns the board entry on the first match, or
    ``None`` if the tap presents no fcapz ELA under any preset — a wrong IR
    table simply yields no identity magic, so mismatches are harmless.
    """
    order = [_infer_ir_table_name(tap)]
    order += [name for name in _DISCOVERY_IR_TABLES if name not in order]

    transport = OpenOcdTransport(
        host=host, port=port, tap=tap, connect_timeout_sec=timeout_sec
    )
    if register is not None:
        register(transport)
    try:
        transport.connect()
    except OSError:
        return None
    try:
        for ir_name in order:
            table = _DISCOVERY_IR_TABLES[ir_name]
            transport.ir_table = (
                dict(table)
                if table is not None
                else dict(OpenOcdTransport.DEFAULT_IR_TABLE)
            )
            transport.forget_manager_chains()
            try:
                candidate = Analyzer(transport, chain=chain)
                candidate.bind_manager_slot()
                identity = candidate.probe_optional()
            except (OSError, RuntimeError, KeyError, ValueError):
                identity = None
            if identity:
                return {
                    "backend": "openocd",
                    "host": host,
                    "port": port,
                    "tap": tap,
                    "ir_table": ir_name,
                    "identity": identity,
                    "label": _board_label(tap, port, identity),
                }
        return None
    finally:
        try:
            transport.close()
        except Exception:
            pass


def discover_boards(
    *,
    host: str = "127.0.0.1",
    ports: Sequence[int] = (6666,),
    chain: int = 1,
    timeout_sec: float = 5.0,
    budget_sec: Optional[float] = None,
    register: Optional[Callable[[Any], None]] = None,
) -> List[Dict]:
    """Find fpgacapZero-compatible boards across running OpenOCD instances.

    For every TCL *port* that has an OpenOCD listening, enumerate its taps
    (``jtag names``) and probe each for the ELA identity magic
    (:data:`ELA_CORE_ID`).  Returns one entry per **compatible** ``(port, tap)``
    with its identity; ports with no OpenOCD and taps with no fcapz ELA are
    silently skipped, so the result is exactly the compatible set — empty only
    when nothing compatible is reachable.  Never raises for an unreachable
    port, so a caller can treat an empty list as "nothing to connect to" and
    fail only then.

    Each entry is ``{backend, host, port, tap, ir_table, identity, label}``
    where ``ir_table`` is the preset name that matched and ``identity`` is the
    :meth:`Analyzer.probe` dict.  A single physical board is one OpenOCD
    instance on its own port; sweep several ports to find several boards.

    *budget_sec* caps the **overall** wall-clock time: per-step timeouts are
    clamped to the remaining budget and the sweep stops once it is spent.
    Without it a multi-port sweep against filtered ports can take
    ``len(ports) * timeout_sec`` and outlive the caller's own deadline (the web
    client aborts its request, but that cannot cancel this work server-side).
    *register*, if given, receives each transport before it connects, so a
    caller on another thread can ``cancel()`` the sweep.
    """
    deadline = None if budget_sec is None else time.monotonic() + float(budget_sec)

    def _step_timeout() -> float:
        if deadline is None:
            return timeout_sec
        return min(timeout_sec, deadline - time.monotonic())

    boards: List[Dict] = []
    for port in ports:
        port = int(port)
        step = _step_timeout()
        if step <= 0:
            break  # budget spent — return what we have
        try:
            taps = list_openocd_taps(
                host=host, port=port, timeout_sec=step, register=register
            )
        except OSError:
            continue  # nothing listening on this port — skip, don't fail
        for tap in taps:
            step = _step_timeout()
            if step <= 0:
                break
            entry = _probe_openocd_board(
                host=host, port=port, tap=tap, chain=chain, timeout_sec=step,
                register=register,
            )
            if entry is not None:
                boards.append(entry)
    return boards


class CoreManager:
    """Host helper for active-slot debug-core managers on one USER chain."""

    def __init__(self, transport: Transport, *, chain: int = 1):
        self.transport = transport
        self._chain = int(chain)

    @property
    def bscan_chain(self) -> int:
        return self._chain

    def _select_chain(self) -> None:
        try:
            self.transport.select_chain(self._chain)
        except NotImplementedError:
            if self._chain != 1:
                raise

    @contextmanager
    def _unselected(self) -> Iterator[None]:
        """Hold the transport on the manager's chain with no slot selected:
        the manager's own registers answer for any slot."""
        with self.transport.slot_scope(None, chain=self._chain):
            yield

    def probe(self) -> Dict:
        """Read manager identity and slot count."""
        with self._unselected():
            read = self.transport.read_reg_stable
            version = int(read(_ADDR_MGR_VERSION))
            core_id = version & 0xFFFF
            if core_id != _CORE_MANAGER_CORE_ID:
                raise RuntimeError(
                    f"core manager identity check failed at VERSION[15:0]: "
                    f"expected 0x{_CORE_MANAGER_CORE_ID:04X} ('CM'), got 0x{core_id:04X}. "
                    f"Wrong JTAG chain, old single-core bitstream, or manager not loaded?"
                )
            # A manager has nothing at 0xF001.  A deep standalone ELA answers
            # there with the same sample again.
            following = int(read(_ADDR_MGR_VERSION + 1))
            if following == version:
                raise RuntimeError(
                    "core manager identity check failed: 0xF001 repeats 0xF000, so "
                    "these are captured samples of a standalone core, not a manager"
                )
            if following != 0:
                raise RuntimeError(
                    "core manager identity check failed: 0xF001 reads "
                    f"0x{following:08X}, a manager reads 0 there"
                )
            caps = int(self.transport.read_reg(_ADDR_MGR_CAPS))
            info = {
                "version_major": (version >> 24) & 0xFF,
                "version_minor": (version >> 16) & 0xFF,
                "core_id": core_id,
                "num_slots": int(self.transport.read_reg(_ADDR_MGR_COUNT)),
                "active": int(self.transport.read_reg(_ADDR_MGR_ACTIVE)),
                "window_stride": int(self.transport.read_reg(_ADDR_MGR_STRIDE)),
                "capabilities": caps,
            }
            return info

    def slot_info(self, instance: int) -> Dict:
        """Return descriptor info for one slot.

        Raises ``ValueError`` for a slot outside the manager's count and
        ``RuntimeError`` when the descriptor index does not take the slot.  A
        manager without descriptors (``MGR_CAPS`` bit 1 clear) reports core ID
        and capabilities 0.
        """
        instance = int(instance)
        with self._unselected():
            read = self.transport.read_reg
            count = int(read(_ADDR_MGR_COUNT))
            if not 0 <= instance < count:
                raise ValueError(
                    f"slot {instance} is out of range: the manager on chain "
                    f"{self._chain} has {count} slot(s)"
                )
            if not int(read(_ADDR_MGR_CAPS)) & 0x2:
                return {"instance": instance, "core_id": 0, "capabilities": 0}
            # One backend operation, so another client cannot move
            # DESC_INDEX between the write and the reads.
            selected, core, caps = self.transport.read_regs_after_write(
                _ADDR_MGR_DESC_INDEX,
                instance,
                [_ADDR_MGR_DESC_INDEX, _ADDR_MGR_DESC_CORE, _ADDR_MGR_DESC_CAPS],
            )
            if int(selected) != instance:
                raise RuntimeError(
                    f"core manager on chain {self._chain} did not select "
                    f"descriptor {instance} (DESC_INDEX reads {int(selected)})"
                )
            return {
                "instance": instance,
                "core_id": int(core) & 0xFFFF,
                "capabilities": int(caps),
            }

    def slot_core_ids(self) -> list[int]:
        """Descriptor core ID of each slot, falling back to ``VERSION[15:0]``.

        Read from the descriptors when the manager has them (``MGR_CAPS``
        bit 1).  Without them each slot is selected in turn, its VERSION read,
        and the slot that was active is selected again.  Raises
        ``RuntimeError`` if no manager answers on this chain.  Each VERSION read
        carries its own slot (see :meth:`Transport.slot_scope`).  The
        transport's slot cache is dropped: the next pinned access re-selects
        its own slot.
        """
        with self._unselected():
            info = self.probe()
            if info["capabilities"] & 0x2:
                return [int(self.slot_info(i)["core_id"]) for i in range(info["num_slots"])]
            read = self.transport.read_reg_stable
            count = int(read(_ADDR_MGR_COUNT))
            original = int(read(_ADDR_MGR_ACTIVE))
            if not (1 <= count <= _MGR_MAX_SLOTS and original < count):
                raise RuntimeError(
                    f"core manager on chain {self._chain} reports {count} slots "
                    f"with slot {original} active; refusing to walk them"
                )
            ids: list[int] = []
            # Drop the cache before the first raw select: if a select or the
            # restore fails, no controller may trust a slot it cached earlier.
            self.transport.invalidate_manager_instance_cache()
            try:
                for slot in range(count):
                    selection = SlotSelection(self._chain, _ADDR_MGR_ACTIVE, slot)
                    with self.transport.slot_scope(selection):
                        ids.append(int(read(_ADDR_VERSION)) & 0xFFFF)
            finally:
                # A counted, verified select (MGR_SELECT_COUNT tells this
                # host's selects from other controllers').
                self.transport.invalidate_manager_instance_cache()
                self.transport.select_manager_instance_cached(
                    self._chain, _ADDR_MGR_ACTIVE, original
                )
            return ids

    def first_slot(self, core_id: int) -> int | None:
        """Lowest slot holding *core_id*, or ``None`` if no slot does."""
        for slot, cid in enumerate(self.slot_core_ids()):
            if cid == core_id:
                return slot
        return None

    def _first_capture_slot(self) -> int | None:
        ids = self.slot_core_ids()
        for core_id in CAPTURE_CORE_IDS:
            if core_id in ids:
                return ids.index(core_id)
        return None

    def select_raw(self, instance: int) -> None:
        """Write *instance* to ``MGR_ACTIVE`` now, whatever was cached."""
        with self._unselected():
            self.transport.invalidate_manager_instance_cache()
            self.transport.select_manager_instance_cached(
                self._chain,
                _ADDR_MGR_ACTIVE,
                int(instance),
            )

    def select(self, instance: int) -> Analyzer:
        """Select *instance* and return an Analyzer bound to that slot."""
        analyzer = Analyzer(self.transport, chain=self._chain, instance=instance)
        analyzer.select_instance(instance)
        return analyzer

    def analyzers(self) -> list[Analyzer]:
        """Return one Analyzer per manager slot.

        For a mixed core manager, this returns all slots; callers can use
        :meth:`slot_info` or :meth:`probe_all` to filter by core type.
        """
        info = self.probe()
        return [
            Analyzer(self.transport, chain=self._chain, instance=i)
            for i in range(max(0, int(info["num_slots"])))
        ]

    def probe_all(self) -> list[Dict]:
        """Probe every ELA and AXI monitor slot and include its slot index.

        With descriptors the slot type decides, and a failed probe of a capture
        slot is raised, not skipped.  A manager without descriptors gives no
        type, so a slot whose probe fails is taken to be another core.
        """
        info = self.probe()
        has_descriptors = bool(info["capabilities"] & 0x2)
        out: list[Dict] = []
        for idx in range(max(0, int(info["num_slots"]))):
            if has_descriptors and self.slot_info(idx)["core_id"] not in CAPTURE_CORE_IDS:
                continue
            analyzer = Analyzer(self.transport, chain=self._chain, instance=idx)
            try:
                slot = analyzer.probe()
            except RuntimeError:
                if has_descriptors:
                    raise
                continue
            slot["instance"] = idx
            slot["chain"] = self._chain
            out.append(slot)
        return out


class ElaManager(CoreManager):
    """Compatibility name for manager helpers used by multi-ELA designs."""
