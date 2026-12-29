# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side controller for fcapz_dcb, the deep capture buffer.

The recorder streams every sample of its probe bus into a ring buffer in
external memory through its own AXI4 write master; an ELA built with
``EXT_TRIG_EN=1`` triggers it through ``trigger_in``.  Its registers sit
on a register chain of their own (USER2 in the KV260 bring-up design), and
the ring is read straight from memory with the EJTAG-AXI bridge.

Register map (byte addresses, see rtl/fcapz_dcb.v for the contract):
  0x00 VERSION {major, minor, "DC"}
  0x04 CTRL [0] ARM [1] ABORT [2] TRIGGER [3] IF_TAG [31:16] TAG
  0x08 STATUS                         0x0C SAMPLE_W
  0x10 GEOMETRY [15:0] AXI_DATA_W [24:16] BURST_LEN [31:28] MAX_OUTSTANDING
  0x14 FIFO_DEPTH  0x18/0x1C BUF_BASE  0x20/0x24 BUF_SIZE  0x28 POSTTRIG
  0x2C ALIGN [7:0] delay, [23:16] ALIGN_MAX   0x30 TRIG_CFG [0] trigger_in
  0x34 AXI_ADDR_W
  0x40/0x44 TRIG_IDX  0x48/0x4C END_IDX  0x50 BERR_COUNT  0x54 BERR_FIRST
  0x58 RUN_COUNT  0x5C FEATURES [0] run tags
  Settings of the last ARM launched: 0x60 RUN_TAG  0x64/0x68 RUN_BASE
  0x6C/0x70 RUN_SIZE  0x74 RUN_POST  0x78 RUN_CFG [7:0] align [8] trigger_in

Every ARM from this module carries a fresh nonzero 16-bit tag, which the
core keeps as RUN_TAG with the ring and settings that ARM launched; ABORT
and TRIGGER carry it with IF_TAG, so this session can end or trigger only
its own run, and results are taken as its run's only while RUN_TAG is its
tag.  Another controller may write the settings registers at any time: the
RUN_* registers say what a run really uses.

Sample ``k`` of a run is stored at byte offset ``(k * SAMPLE_W/8) mod
RUN_SIZE`` from ``RUN_BASE``, little-endian; when a run is done the ring
holds samples ``max(0, END_IDX - capacity) .. END_IDX - 1``.

Typical use, with an ELA (built with ``EXT_TRIG_EN=1``) picking the
trigger::

    rec = DeepCapture(transport, axi=EjtagAxiController(transport))
    rec.connect()
    ela = Analyzer(transport, chain=1)
    ela.attach()                       # shares the transport
    result, _ = rec.capture_with_ela(
        DeepCaptureConfig(base=0x8000_0000, size=64 << 20, posttrigger=1_000_000),
        ela, CaptureConfig(pretrigger=0, posttrigger=0, sample_width=16, depth=1024,
                           trigger=TriggerConfig("value_match", 0x1234, 0xFFFF)),
        pre=4096, post=4096)
"""

from __future__ import annotations

import copy
import json
import math
import secrets
import struct
import time
from contextlib import nullcontext
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .transport import Transport

DCB_CORE_ID = 0x4443  # "DC"

_ADDR_VERSION = 0x00
_ADDR_CTRL = 0x04
_ADDR_STATUS = 0x08
_ADDR_SAMPLE_W = 0x0C
_ADDR_GEOMETRY = 0x10
_ADDR_FIFO_DEPTH = 0x14
_ADDR_BASE_LO = 0x18
_ADDR_BASE_HI = 0x1C
_ADDR_SIZE_LO = 0x20
_ADDR_SIZE_HI = 0x24
_ADDR_POSTTRIG = 0x28
_ADDR_ALIGN = 0x2C
_ADDR_TRIG_CFG = 0x30
_ADDR_AXI_ADDR_W = 0x34
_ADDR_TRIG_IDX_LO = 0x40
_ADDR_END_IDX_LO = 0x48
_ADDR_BERR_COUNT = 0x50
_ADDR_BERR_FIRST = 0x54
_ADDR_RUN_COUNT = 0x58
_ADDR_FEATURES = 0x5C
_ADDR_RUN_TAG = 0x60
_ADDR_RUN_BASE_LO = 0x64
_ADDR_RUN_SIZE_LO = 0x6C
_ADDR_RUN_POST = 0x74
_ADDR_RUN_CFG = 0x78

CMD_ARM = 1 << 0
CMD_ABORT = 1 << 1
CMD_TRIGGER = 1 << 2
CMD_IF_TAG = 1 << 3  # ABORT / TRIGGER only if CTRL[31:16] is RUN_TAG

FEATURE_RUN_TAGS = 1 << 0

# STATUS bits, by name, in bit order.
STATUS_BITS = (
    "busy", "armed", "triggered", "done", "cmd_pending", "ring_full",
    "overflow", "axi_err", "aborted", "cfg_err", "cmd_rejected",
    "resetting", "limit",
)
_ST = {name: 1 << i for i, name in enumerate(STATUS_BITS)}

_BRESP = {0: "OKAY", 1: "EXOKAY", 2: "SLVERR", 3: "DECERR"}


class DeepCaptureError(RuntimeError):
    """The recorder refused a command, or a run did not end as asked."""


class _RingFillTimeout(TimeoutError):
    """The ring did not fill in time, before the ELA's arm."""


class RunEndedError(DeepCaptureError):
    """The run ended (an overflow, say) before the ELA paired with it could
    be armed: the ELA is not armed, and the ring keeps what the run
    recorded."""


class ElaCaptureError(DeepCaptureError):
    """The recorder's run was read back, but the paired ELA's capture
    could not be: :attr:`result` holds the recorder's
    :class:`DeepCaptureResult`."""

    def __init__(self, message: str, result: DeepCaptureResult) -> None:
        super().__init__(message)
        self.result = result


def decode_status(value: int) -> dict[str, bool]:
    """STATUS register as ``{flag: bool}``."""
    return {name: bool(value & bit) for name, bit in _ST.items()}


@dataclass
class DeepCaptureConfig:
    """Settings that :meth:`DeepCapture.arm` copies into a run.

    ``base`` and ``size`` are byte addresses of the ring in the recorder's
    AXI address space: ``size`` a power of two of at least one burst, and
    ``base`` aligned to ``size``.  ``align`` is the probe delay that lines
    the samples up with ``trigger_in`` (``None`` keeps the core's value,
    whose reset value matches an fcapz_ela on the same probes).
    """
    base: int
    size: int
    posttrigger: int
    align: int | None = None
    trigger_in: bool = True


@dataclass
class DeepCaptureResult:
    """Results of a completed run, and the samples read back.

    ``samples[i]`` is run sample ``first + i``.  ``trig_idx`` is ``None``
    when the run did not trigger (aborted, overflowed or hit the limit
    before the trigger).
    """
    status: int
    sample_width: int
    end_idx: int
    trig_idx: int | None
    capacity: int
    first: int = 0
    samples: list[int] = field(default_factory=list)
    berr_count: int = 0
    berr_first: str = "OKAY"
    run_count: int = 0
    run: dict[str, int] = field(default_factory=dict)
    """The settings the run was launched with (:meth:`DeepCapture.run_settings`:
    ``tag``, ``base``, ``size``, ``posttrigger``, ``align``, ``trigger_in``)."""
    armed_with: dict[str, Any] = field(default_factory=dict)
    """What the hardware cannot tell, for a run this session armed: ``ela``,
    the ELA paired with it by :meth:`DeepCapture.arm_with_ela`.  Empty for a
    run armed elsewhere."""

    @property
    def flags(self) -> dict[str, bool]:
        return decode_status(self.status)

    @property
    def stored_first(self) -> int:
        """Oldest sample index the ring still holds."""
        return max(0, self.end_idx - self.capacity)

    @property
    def overflow(self) -> bool:
        return bool(self.status & _ST["overflow"])

    @property
    def axi_err(self) -> bool:
        return bool(self.status & _ST["axi_err"])

    @property
    def aborted(self) -> bool:
        return bool(self.status & _ST["aborted"])

    @property
    def problems(self) -> list[str]:
        """What makes this run's data incomplete or doubtful, in words."""
        out = []
        if self.axi_err:
            out.append(f"AXI write error: {self.berr_count} non-OKAY responses, "
                       f"first {self.berr_first}; the ring may hold stale data")
        if self.overflow:
            out.append("FIFO overflow: the run stopped where the memory fell behind")
        if self.status & _ST["limit"]:
            out.append("run ended at the sample-count limit")
        if self.aborted:
            out.append("run was aborted")
        return out

    def metadata(self, count: int | None = None) -> dict[str, Any]:
        """Everything but the samples, as JSON-ready values (*count*
        overrides the sample count, for samples saved apart)."""
        return {
            "sample_width": self.sample_width,
            "status": self.status,
            "flags": [k for k, v in self.flags.items() if v],
            "trig_idx": self.trig_idx,
            "end_idx": self.end_idx,
            "capacity": self.capacity,
            "stored_first": self.stored_first,
            "first": self.first,
            "count": len(self.samples) if count is None else count,
            "berr_count": self.berr_count,
            "berr_first": self.berr_first,
            "run_count": self.run_count,
            "run": dict(self.run),
            **({"armed_with": self.armed_with} if self.armed_with else {}),
        }

    # ---- Export ------------------------------------------------------
    def write_bin(self, path: str | Path) -> Path:
        """Samples as stored in memory (little-endian, SAMPLE_W/8 bytes
        each), plus ``<path>.json`` with the metadata.  Returns the sidecar
        path."""
        sb = self.sample_width // 8
        path = Path(path)
        with path.open("wb") as f:
            for i in range(0, len(self.samples), 65536):
                f.write(b"".join(s.to_bytes(sb, "little")
                                 for s in self.samples[i:i + 65536]))
        return self.write_sidecar(path)

    def write_sidecar(self, path: str | Path, count: int | None = None) -> Path:
        """``<path>.json``: the metadata of samples saved to *path*."""
        path = Path(path)
        side = path.with_name(path.name + ".json")
        side.write_text(json.dumps(self.metadata(count), indent=2) + "\n",
                        encoding="utf-8")
        return side

    def write_csv(self, path: str | Path) -> None:
        """``index,sample[,trigger]`` rows, index counted from the run start."""
        with Path(path).open("w", encoding="ascii", newline="\n") as f:
            f.write("index,sample,trigger\n")
            for i, s in enumerate(self.samples):
                k = self.first + i
                f.write(f"{k},{s},{int(k == self.trig_idx)}\n")

    def write_json(self, path: str | Path) -> None:
        doc = dict(self.metadata(), samples=self.samples)
        Path(path).write_text(json.dumps(doc) + "\n", encoding="utf-8")

    def write_vcd(self, path: str | Path, *, timescale: str = "1 ns") -> None:
        """One time unit per sample, from the run's sample ``first``;
        ``sample`` holds the probe bus and ``trigger`` marks TRIG_IDX."""
        w = self.sample_width
        lines = [
            "$date", "  generated by fcapz", "$end",
            "$version", "  fcapz dcb", "$end",
            "$timescale", f"  {timescale}", "$end",
            "$scope module dcb $end",
            f"$var wire {w} s sample $end",
            "$var wire 1 t trigger $end",
            "$upscope $end", "$enddefinitions $end",
        ]
        with Path(path).open("w", encoding="ascii", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
            prev = None
            for i, s in enumerate(self.samples):
                k = self.first + i
                out = []
                if s != prev:
                    out.append(f"b{s:b} s")
                    prev = s
                if i == 0:
                    out.append(f"{int(k == self.trig_idx)}t")
                elif k == self.trig_idx:
                    out.append("1t")
                elif k - 1 == self.trig_idx:
                    out.append("0t")
                if out:
                    f.write(f"#{k}\n" + "\n".join(out) + "\n")
            f.write(f"#{self.first + len(self.samples)}\n")


# Words per bridge read: a stream that fails is read again whole, so a deep
# ring is read in pieces of this size.
READ_CHUNK_WORDS = 1 << 16


def _read_mem(axi: Any, addr: int, words: int) -> list[int]:
    """Read *words* 32-bit words, streaming where the bridge can."""
    if getattr(axi, "has_stream", False) is True:
        return axi.stream_read(addr, words)
    return axi.burst_read_range(addr, words)


_FMT = {1: "B", 2: "H", 4: "I", 8: "Q"}


def _unpack(data: bytes, sample_width: int) -> list[int]:
    """Little-endian samples of *sample_width* bits from *data*."""
    sb = sample_width // 8
    n = len(data) // sb
    if sb in _FMT:
        return list(struct.unpack(f"<{n}{_FMT[sb]}", data[:n * sb]))
    return [int.from_bytes(data[i:i + sb], "little") for i in range(0, n * sb, sb)]


class DeepCapture:
    """Drive an fcapz_dcb recorder and read its ring back.

    *transport* reaches the recorder's register chain (*chain*); *axi* is an
    attached :class:`~fcapz.ejtagaxi.EjtagAxiController` (or anything with
    ``stream_read`` / ``burst_read_range``) that reads the memory the ring
    lives in.  It is needed only by :meth:`read_samples` and
    :meth:`read_result`.  The bridge must see the ring at the addresses the
    recorder writes; *axi_offset* is added to every ring address when the
    two masters see the memory at different addresses.
    """

    def __init__(self, transport: Transport, chain: int = 2, *,
                 axi: Any = None, axi_offset: int = 0) -> None:
        self._t = transport
        self._chain = int(chain)
        self.axi = axi
        self.axi_offset = int(axi_offset)
        self.version_major = 0
        self.version_minor = 0
        self.sample_width = 0
        self.axi_data_w = 0
        self.burst_len = 0
        self.max_outstanding = 0
        self.fifo_depth = 0
        self.axi_addr_w = 0
        self.align_max = 0
        self._forget_run()

    def _forget_run(self) -> None:
        # The tag of the last ARM written here (accepted or not), what the
        # hardware cannot tell about that run, and when the ARM was written.
        self._tag: int | None = None
        self._armed_with: dict[str, Any] = {}
        self._arm_time: float | None = None

    @property
    def run_tag(self) -> int | None:
        """Tag of the last ARM this session wrote, or ``None``."""
        return self._tag

    # ---- Register access -----------------------------------------------
    @property
    def chain(self) -> int:
        return self._chain

    def _rd(self, addr: int) -> int:
        with self._t.slot_scope(None, chain=self._chain):
            return int(self._t.read_reg(addr)) & 0xFFFF_FFFF

    def _wr(self, addr: int, value: int) -> None:
        with self._t.slot_scope(None, chain=self._chain):
            self._t.write_reg(addr, int(value) & 0xFFFF_FFFF)

    def _rd64(self, lo: int) -> int:
        return self._rd(lo) | (self._rd(lo + 4) << 32)

    # ---- Connection ------------------------------------------------------
    def connect(self) -> dict[str, int]:
        """Open the transport, attach the AXI reader if there is one, then
        :meth:`attach`.  :meth:`close` undoes it."""
        self._t.connect()
        try:
            if self.axi is not None:
                self.axi.attach()
            return self.attach()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Close the transport, through the AXI reader when there is one
        (its close returns the bridge to idle first)."""
        if self.axi is not None and hasattr(self.axi, "close"):
            self.axi.close()
        else:
            self._t.close()

    def attach(self) -> dict[str, int]:
        """Check the recorder's identity on an open transport and read its
        geometry.  Raises :class:`RuntimeError` if the chain holds no
        recorder, or one built before run tags.  Forgets the run armed
        before (a new session may follow another tool's)."""
        self._forget_run()
        ver = self._rd(_ADDR_VERSION)
        if ver & 0xFFFF != DCB_CORE_ID:
            raise RuntimeError(
                f"no fcapz_dcb on chain {self._chain}: VERSION reads "
                f"0x{ver:08X} (expected core id 0x{DCB_CORE_ID:04X} 'DC')")
        features = self._rd(_ADDR_FEATURES)
        if not features & FEATURE_RUN_TAGS:
            raise RuntimeError(
                f"the fcapz_dcb on chain {self._chain} has no run tags (FEATURES "
                f"0x{features:08X}): rebuild its bitstream from this release")
        self.version_major = (ver >> 24) & 0xFF
        self.version_minor = (ver >> 16) & 0xFF
        self.sample_width = self._rd(_ADDR_SAMPLE_W)
        geo = self._rd(_ADDR_GEOMETRY)
        self.axi_data_w = geo & 0xFFFF
        self.burst_len = (geo >> 16) & 0x1FF
        self.max_outstanding = (geo >> 28) & 0xF
        self.fifo_depth = self._rd(_ADDR_FIFO_DEPTH)
        self.axi_addr_w = self._rd(_ADDR_AXI_ADDR_W)
        self.align_max = (self._rd(_ADDR_ALIGN) >> 16) & 0xFF
        if (self.sample_width < 8 or self.sample_width & (self.sample_width - 1)
                or not self.axi_data_w or not self.burst_len):
            raise RuntimeError(f"recorder reports an unusable geometry: {self.probe()}")
        return self.probe()

    def probe(self) -> dict[str, int]:
        """Identity and geometry read by :meth:`attach`."""
        return {
            "version_major": self.version_major,
            "version_minor": self.version_minor,
            "sample_width": self.sample_width,
            "axi_data_w": self.axi_data_w,
            "axi_addr_w": self.axi_addr_w,
            "burst_len": self.burst_len,
            "burst_bytes": self.burst_bytes,
            "max_outstanding": self.max_outstanding,
            "fifo_depth": self.fifo_depth,
            "align_max": self.align_max,
            "chain": self._chain,
        }

    @property
    def burst_bytes(self) -> int:
        return self.burst_len * self.axi_data_w // 8

    # ---- Status ----------------------------------------------------------
    def status(self) -> int:
        return self._rd(_ADDR_STATUS)

    def settings(self) -> dict[str, int]:
        """Settings currently in the register file (for the next ARM;
        another controller may have written them)."""
        return {
            "base": self._rd64(_ADDR_BASE_LO),
            "size": self._rd64(_ADDR_SIZE_LO),
            "posttrigger": self._rd(_ADDR_POSTTRIG),
            "align": self._rd(_ADDR_ALIGN) & 0xFF,
            "trigger_in": self._rd(_ADDR_TRIG_CFG) & 1,
        }

    def run_settings(self) -> dict[str, int]:
        """Tag and settings of the last ARM the core launched: the run in
        progress, or the one the results describe while STATUS.done."""
        cfg = self._rd(_ADDR_RUN_CFG)
        return {
            "tag": self._rd(_ADDR_RUN_TAG) & 0xFFFF,
            "base": self._rd64(_ADDR_RUN_BASE_LO),
            "size": self._rd64(_ADDR_RUN_SIZE_LO),
            "posttrigger": self._rd(_ADDR_RUN_POST),
            "align": cfg & 0xFF,
            "trigger_in": (cfg >> 8) & 1,
        }

    def _run_tag_now(self) -> int:
        return self._rd(_ADDR_RUN_TAG) & 0xFFFF

    # ---- Run control -----------------------------------------------------
    def check_config(self, cfg: DeepCaptureConfig) -> None:
        """Raise :class:`ValueError` for settings the core would refuse
        (STATUS.cfg_err) or that are out of register range."""
        size, base = int(cfg.size), int(cfg.base)
        span = 1 << self.axi_addr_w if self.axi_addr_w else 1 << 64
        if size <= 0 or size & (size - 1):
            raise ValueError(f"size 0x{size:X} is not a power of two")
        if size < self.burst_bytes:
            raise ValueError(f"size 0x{size:X} is smaller than one burst "
                             f"({self.burst_bytes} bytes)")
        if size > span or not 0 <= base < span:
            raise ValueError(f"ring 0x{base:X}+0x{size:X} is outside the "
                             f"{self.axi_addr_w}-bit AXI address space")
        if base & (size - 1):
            raise ValueError(f"base 0x{base:X} is not aligned to size 0x{size:X}")
        if not 0 <= int(cfg.posttrigger) <= 0xFFFF_FFFF:
            raise ValueError(f"posttrigger {cfg.posttrigger} is not a 32-bit count")
        if cfg.align is not None and not 0 <= int(cfg.align) <= self.align_max:
            raise ValueError(f"align {cfg.align} is outside 0..{self.align_max}")

    def configure(self, cfg: DeepCaptureConfig) -> None:
        """Write *cfg*; it takes effect at the next :meth:`arm`."""
        self.check_config(cfg)
        self._wr(_ADDR_BASE_LO, cfg.base)
        self._wr(_ADDR_BASE_HI, cfg.base >> 32)
        self._wr(_ADDR_SIZE_LO, cfg.size)
        self._wr(_ADDR_SIZE_HI, cfg.size >> 32)
        self._wr(_ADDR_POSTTRIG, cfg.posttrigger)
        if cfg.align is not None:
            self._wr(_ADDR_ALIGN, cfg.align)
        self._wr(_ADDR_TRIG_CFG, 1 if cfg.trigger_in else 0)

    def _command(self, cmd: int, name: str, timeout: float, *,
                 tag: int | None = None) -> int:
        """Write a CTRL command and wait for its answer; with *tag* the core
        carries it out only for the run of that RUN_TAG (ARM: the new run's
        tag)."""
        bits = cmd
        if tag is not None:
            bits |= (tag & 0xFFFF) << 16 | (0 if cmd == CMD_ARM else CMD_IF_TAG)
        self._wr(_ADDR_CTRL, bits)
        deadline = time.monotonic() + timeout
        while True:
            st = self.status()
            if not st & _ST["cmd_pending"]:
                break
            if time.monotonic() > deadline:
                raise DeepCaptureError(f"{name}: the capture side never answered "
                                       f"(STATUS 0x{st:X}); is sample_clk running?")
        if st & _ST["cmd_rejected"]:
            why = []
            if st & _ST["cfg_err"]:
                why.append("bad settings")
            if st & _ST["resetting"]:
                why.append("the capture side is in reset")
            if name == "ARM" and st & _ST["busy"]:
                why.append("a run is in progress (abort it first)")
            if tag is not None and cmd != CMD_ARM:
                now = self._run_tag_now()
                if now != tag:
                    why.append(f"the recorder holds another run (RUN_TAG 0x{now:04X}, "
                               f"not 0x{tag:04X})")
            reason = "; ".join(why) or "wrong state for this command"
            raise DeepCaptureError(f"{name} refused: {reason} (STATUS 0x{st:X})")
        return st

    def _settle(self, timeout: float = 1.0) -> int:
        """Wait for no command in flight and no reset in progress (another
        controller's ARM may be on its way); returns STATUS."""
        deadline = time.monotonic() + timeout
        while True:
            st = self.status()
            if not st & (_ST["cmd_pending"] | _ST["resetting"]):
                return st
            if time.monotonic() >= deadline:
                raise DeepCaptureError(
                    "the recorder is busy with a command or a reset "
                    f"(STATUS 0x{st:X}): try again")
            time.sleep(0.002)

    def _new_tag(self) -> int:
        """A nonzero tag unlike the RUN_TAG the core holds now."""
        now = self._run_tag_now()
        while True:
            tag = secrets.randbelow(0xFFFF) + 1
            if tag != now:
                return tag

    def arm(self, *, abort_running: bool = False, timeout: float = 1.0) -> int:
        """Start a run with the settings in the register file, under a new
        tag (:attr:`run_tag`); returns STATUS.

        A run still in progress makes the core refuse ARM; with
        *abort_running* it is aborted (and waited for) first.  Raises
        :class:`DeepCaptureError` if the core refuses ARM, or if the run it
        launched is not this ARM's.
        """
        if abort_running:
            self._make_room(True, timeout)
        tag = self._new_tag()
        self._tag, self._armed_with = tag, {}
        self._arm_time = time.monotonic()
        st = self._command(CMD_ARM, "ARM", timeout, tag=tag)
        now = self._run_tag_now()
        if now != tag:
            raise DeepCaptureError(
                f"ARM was taken, but the recorder holds another run (RUN_TAG "
                f"0x{now:04X}, not 0x{tag:04X}): another controller re-armed it")
        return st

    def _make_room(self, abort_running: bool, timeout: float = 1.0, *,
                   check_only: bool = False) -> None:
        """Before touching any setting: abort a run in progress if asked
        to, else refuse, so a refused ARM cannot leave that run with the
        settings meant for the next.  The abort names the run seen
        (IF_TAG), so it cannot end one started after that look.  With
        *check_only*, only the refusal."""
        st = self._settle(timeout)
        if not st & _ST["busy"]:
            return
        if not abort_running:
            raise DeepCaptureError(
                f"a run is in progress (STATUS 0x{st:X}): abort it first "
                "(abort_running, or --abort-running)")
        if check_only:
            return
        self._command(CMD_ABORT, "ABORT", timeout, tag=self._run_tag_now())
        if not self.wait_done(timeout=max(timeout, 5.0)):
            raise DeepCaptureError("the aborted run did not end "
                                   f"(STATUS 0x{self.status():X})")

    def _launch_mismatch(self, cfg: DeepCaptureConfig) -> str | None:
        """After an ARM of *cfg*: why the core launched other settings
        (another controller can write the registers between configure and
        ARM), or ``None``."""
        rs = self.run_settings()
        want = {"base": int(cfg.base), "size": int(cfg.size),
                "posttrigger": int(cfg.posttrigger), "trigger_in": int(bool(cfg.trigger_in))}
        if cfg.align is not None:
            want["align"] = int(cfg.align)
        wrong = [f"{k} 0x{rs[k]:X} (not 0x{v:X})" for k, v in want.items() if rs[k] != v]
        if not wrong:
            return None
        return ("the run was launched with other settings than written: "
                f"{', '.join(wrong)}; another controller wrote them")

    def start(self, cfg: DeepCaptureConfig, *, abort_running: bool = False) -> int:
        """:meth:`configure` and :meth:`arm`, refusing (or with
        *abort_running*, aborting) a run in progress before writing any
        setting, then checking the run was launched with *cfg*; the
        transport's transaction lock is held throughout.  Returns STATUS."""
        self.check_config(cfg)
        with self._lock():
            self._make_room(abort_running)
            self.configure(cfg)
            st = self.arm()
            wrong = self._launch_mismatch(cfg)
            if wrong:
                raise DeepCaptureError(f"{wrong}; {self._abandon()}")
            return st

    def _own_run(self, tag: int | None = None) -> bool:
        """Whether the core's RUN_TAG is this session's last ARM's."""
        return self._tag is not None and (
            self._run_tag_now() if tag is None else tag) == self._tag

    def run_ring(self) -> tuple[int, int]:
        """``(base, size)`` of the run the core launched last (RUN_BASE,
        RUN_SIZE), whoever armed it."""
        rs = self.run_settings()
        return rs["base"], rs["size"]

    def _cmd_tag(self, any_run: bool) -> int | None:
        return None if any_run else self._tag

    def trigger(self, *, timeout: float = 1.0, any_run: bool = False) -> int:
        """Force the trigger on the next sample (refused unless armed).

        After an :meth:`arm` here, only this session's run is triggered
        (IF_TAG); *any_run*, or a session that armed nothing, triggers
        whatever run is armed."""
        return self._command(CMD_TRIGGER, "TRIGGER", timeout,
                             tag=self._cmd_tag(any_run))

    def force_trigger(self, *, timeout: float = 1.0) -> bool:
        """Force the trigger unless the run already has one.

        For a forced trigger that races ``trigger_in``: if the run has
        already triggered, or has ended, the core would refuse TRIGGER,
        yet the run is good.  Returns ``True`` if this call forced the
        trigger, ``False`` if the run had already triggered or ended.
        Raises :class:`DeepCaptureError` if the core refuses TRIGGER for
        any other reason (no run armed, capture side in reset, or, after an
        :meth:`arm` here, the recorder holding another run).
        """
        settled = _ST["triggered"] | _ST["done"]

        def ours() -> bool:
            return self._tag is None or self._own_run()

        st = self.status()
        if st & settled and ours():
            return False
        try:
            self.trigger(timeout=timeout)
        except DeepCaptureError:
            st = self.status()
            if st & settled and not st & _ST["resetting"] and ours():
                return False
            raise
        return True

    def abort(self, *, timeout: float = 1.0, any_run: bool = False) -> int:
        """End the run now; what it recorded is flushed to memory.

        After an :meth:`arm` here, only this session's run is aborted
        (IF_TAG); *any_run*, or a session that armed nothing, aborts
        whatever run is going."""
        return self._command(CMD_ABORT, "ABORT", timeout, tag=self._cmd_tag(any_run))

    def wait_done(self, timeout: float = 10.0, poll_interval: float = 0.01) -> bool:
        """Wait for STATUS.done; ``False`` on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            st = self.status()
            if st & _ST["done"]:
                return True
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset during the run")
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_interval)

    def results(self, *, expect_tag: int | None = None) -> DeepCaptureResult:
        """Result registers of the last completed run (no samples).

        Raises :class:`DeepCaptureError` if no completed run is reported, or
        if *expect_tag* is given and the completed run is not that ARM's
        (another controller re-armed the recorder since).
        """
        st = self.status()
        if not st & _ST["done"]:
            raise DeepCaptureError(f"no completed run (STATUS 0x{st:X})")
        run = self.run_settings()
        if expect_tag is not None and run["tag"] != expect_tag:
            raise DeepCaptureError(
                f"the recorder holds another run (RUN_TAG 0x{run['tag']:04X}, not "
                f"0x{expect_tag:04X}): it was re-armed since, and this run's "
                "results are gone")
        res = DeepCaptureResult(
            status=st,
            sample_width=self.sample_width,
            end_idx=self._rd64(_ADDR_END_IDX_LO),
            trig_idx=self._rd64(_ADDR_TRIG_IDX_LO) if st & _ST["triggered"] else None,
            capacity=run["size"] // (self.sample_width // 8),
            berr_count=self._rd(_ADDR_BERR_COUNT),
            berr_first=_BRESP[self._rd(_ADDR_BERR_FIRST) & 3],
            run_count=self._rd(_ADDR_RUN_COUNT) & 0xFFFF,
            run=run,
        )
        res.first = res.end_idx
        if self._own_run(run["tag"]):
            res.armed_with = copy.deepcopy(self._armed_with)
        return res

    def check_unchanged(self, res: DeepCaptureResult) -> None:
        """After reading *res*'s samples: raise :class:`DeepCaptureError`
        unless the recorder still reports that same completed run (an ARM
        clears STATUS.done, so a run started meanwhile, which may have
        overwritten the ring, shows here)."""
        st = self.status()
        tag = self._run_tag_now()
        count = self._rd(_ADDR_RUN_COUNT) & 0xFFFF
        if not st & _ST["done"] or tag != res.run.get("tag") or count != res.run_count:
            raise DeepCaptureError(
                f"the recorder was re-armed or reset while the run was read back "
                f"(STATUS 0x{st:X}, RUN_TAG 0x{tag:04X}): the samples read may be "
                "another run's")

    def _check_waits(self, timeout: float, force_trigger_after: float | None) -> None:
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError(f"timeout {timeout} is not a positive number of seconds")
        if force_trigger_after is not None and not (
                math.isfinite(force_trigger_after)
                and 0 <= force_trigger_after < timeout):
            raise ValueError(f"force_trigger_after {force_trigger_after} is not "
                             f"0 or more and shorter than the timeout ({timeout} s)")

    def _since_arm(self) -> float:
        """When the clocks of the waits start: this session's last ARM."""
        return self._arm_time if self._arm_time is not None else time.monotonic()

    def wait_run(self, timeout: float, *, force_trigger_after: float | None = None,
                 poll_interval: float = 0.01) -> tuple[bool, bool | None]:
        """Wait until *timeout* seconds after the arm for the run to end,
        forcing the trigger *force_trigger_after* seconds after it unless
        the run has triggered or ended by then (:meth:`force_trigger`).

        Both delays count from this session's last :meth:`arm` (from this
        call if it armed nothing); a run seen ended wins over the deadline,
        and no TRIGGER is written once the deadline has passed.  Returns
        ``(ended, forced)``: *forced* is ``None`` if the force was not
        reached, else what :meth:`force_trigger` returned.  Raises
        :class:`ValueError` for a delay that is negative, not finite, or (the
        force) not shorter than *timeout*, and :class:`DeepCaptureError` if
        the run that ended is not this session's (another controller aborted
        and re-armed the recorder).
        """
        self._check_waits(timeout, force_trigger_after)
        start = self._since_arm()
        deadline = start + timeout
        force_at = None if force_trigger_after is None else start + force_trigger_after
        forced = None
        while True:
            st = self.status()
            if st & _ST["done"]:
                if self._tag is not None and not self._own_run():
                    raise DeepCaptureError(
                        "the run that ended is not this session's: the recorder "
                        f"was re-armed (RUN_TAG 0x{self._run_tag_now():04X})")
                return True, forced
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset during the run")
            now = time.monotonic()
            if now >= deadline:
                return False, forced
            if force_at is not None and forced is None and now >= force_at:
                # The TRIGGER's answer may take at most what is left.
                forced = self.force_trigger(timeout=max(0.05, min(1.0, deadline - now)))
                continue
            nxt = deadline if force_at is None or forced is not None else min(deadline,
                                                                              force_at)
            time.sleep(max(0.0, min(poll_interval, nxt - now)))

    # ---- Paired with an ELA -------------------------------------------
    def _lock(self) -> Any:
        lock = getattr(self._t, "transaction_lock", None)
        return lock() if lock is not None else nullcontext()

    def _abandon(self, exc: BaseException | None = None) -> str:
        """After a failure once this session wrote ARM: end its run (which
        nothing would trigger now) unless it has ended, never touching
        another controller's (IF_TAG).  Returns what became of it, for the
        error message; never raises."""
        tag = self._tag
        if tag is None:
            return "no run was armed"
        try:
            st = self._settle()
            if not self._own_run():
                return ("the recorder's ARM did not start this session's run, so "
                        "nothing was aborted")
            if st & _ST["done"]:
                return "the recorder's run has ended (read it back as usual)"
            if not st & _ST["busy"]:
                return "the recorder refused this session's ARM: no run to abort"
            try:
                self._command(CMD_ABORT, "ABORT", 1.0, tag=tag)
            except DeepCaptureError:
                st = self.status()
                if not self._own_run():
                    return ("the recorder's run ended and another controller "
                            "re-armed it: that run was left alone")
                if st & _ST["done"]:
                    return "the recorder's run has ended (read it back as usual)"
                raise
            if self.wait_done(timeout=5.0):
                return ("the recorder's run was aborted (what it recorded "
                        "stays in the ring)")
        except Exception:
            pass
        return ("the recorder's run may still be going: abort it "
                "(abort(), or fcapz dcb-abort)")

    def arm_with_ela(self, cfg: DeepCaptureConfig, ela: Any, ela_config: Any, *,
                     wait_full: bool = False, timeout: float = 10.0,
                     abort_running: bool = False) -> int:
        """Arm this recorder and the ELA whose ``trigger_out`` drives its
        ``trigger_in``, in the order that makes the ELA's trigger count.

        *ela* is an attached :class:`~fcapz.analyzer.Analyzer` on the same
        transport (use its ``attach()``, not ``connect()``), built with
        ``EXT_TRIG_EN=1``; *ela_config* is the
        :class:`~fcapz.analyzer.CaptureConfig` that sets its trigger.  The
        ELA is configured and driven to a verified idle first, so an ELA
        left armed by an earlier session cannot trigger the run early; then
        the recorder is armed; then, with *wait_full*, this waits for the
        ring to fill until *timeout* seconds after the recorder's ARM (so
        the run keeps a whole ring of history before the trigger); then the
        ELA is armed, if the run is still waiting for its trigger.  The
        transport's transaction lock is held throughout, so another thread
        on this transport cannot change either core between the steps;
        another controller is kept off by the run's tag.

        Checks everything it can before touching either core: raises
        :class:`DeepCaptureError` if the ELA has no ``trigger_out`` (built
        without ``EXT_TRIG_EN``, or ``fcapz_ela_tiny``), if *cfg* ignores
        ``trigger_in``, if *ela_config* asks for ``startup_arm``, or if a
        run is in progress (unless *abort_running*, which aborts it once
        the ELA has taken *ela_config*, so a configuration the ELA refuses
        leaves that run alone).

        If a step fails once the recorder's ARM is written (including a lost
        answer to it, or Ctrl-C), this session's run is aborted, since
        nothing would trigger it, and the error says so:
        :class:`TimeoutError` if the ring did not fill in time,
        :class:`DeepCaptureError` (chained to the cause) otherwise.  A run
        that ends before the ELA's arm (an overflow) is left as it is, to
        read back, the ELA is not armed, and :class:`RunEndedError` is
        raised.  The run's end is seen through STATUS, so a run that ends in
        the moment between that check and the ELA's arm is not caught here:
        it ends without the ELA's trigger, as :meth:`wait_run` then shows.
        Returns the recorder's STATUS after the ELA's arm.  The ELA's own
        trigger delay does not move the recorder's trigger sample: the
        recorder marks the sample that caused the trigger.
        """
        if not cfg.trigger_in:
            raise DeepCaptureError("an ELA trigger needs trigger_in enabled")
        if getattr(ela_config, "startup_arm", False):
            raise DeepCaptureError("the ELA configuration asks for startup_arm, "
                                   "which would arm it before the recorder")
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError(f"timeout {timeout} is not a positive number of seconds")
        self.check_config(cfg)
        from .capture_profile import capture_profile_from_config
        profile = capture_profile_from_config(ela_config)
        with self._lock():
            ela_meta = {
                "chain": getattr(ela, "bscan_chain", None),
                "instance": getattr(ela, "instance", None),
                "config": profile,
            }
            info = ela.probe()
            if not info.get("has_ext_trigger"):
                raise DeepCaptureError(
                    "the ELA has no trigger_out (build it with EXT_TRIG_EN=1; "
                    "fcapz_ela_tiny has none)")
            self._make_room(abort_running, check_only=True)
            ela.configure(ela_config)   # validates before it writes
            self._make_room(abort_running)
            ela.force_idle()
            self.configure(cfg)
            try:
                self.arm()
                wrong = self._launch_mismatch(cfg)
                if wrong:
                    raise DeepCaptureError(wrong)
                self._ready_for_ela(wait_full, self._since_arm() + timeout, timeout)
                ela.arm()
            except _RingFillTimeout as exc:
                raise TimeoutError(f"{exc}; the ELA is not armed and "
                                   f"{self._abandon(exc)}") from exc
            except RunEndedError:
                raise
            except DeepCaptureError as exc:
                raise DeepCaptureError(f"{exc}; {self._abandon(exc)}") from exc
            except Exception as exc:
                raise DeepCaptureError(
                    f"arming the ELA failed ({type(exc).__name__}: {exc}); "
                    f"{self._abandon(exc)}") from exc
            except BaseException as exc:  # Ctrl-C: don't leave the run going
                self._abandon(exc)
                raise
            self._armed_with["ela"] = ela_meta
            return self.status()

    def _ready_for_ela(self, wait_full: bool, deadline: float, timeout: float) -> None:
        """Between the recorder's ARM and the ELA's: wait for the ring to
        fill if asked to (until *deadline*), and check the run is still
        this session's and waiting for its trigger."""
        while True:
            t = time.monotonic()
            st = self.status()
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset before the ELA "
                                       "could be armed")
            if st & _ST["done"] or (st & _ST["busy"] and not st & _ST["armed"]):
                self._run_ended_early(st)
            if not st & _ST["busy"]:
                raise DeepCaptureError(
                    f"the recorder's run is gone before the ELA could be armed "
                    f"(STATUS 0x{st:X}; reset?)")
            if not wait_full or st & _ST["ring_full"]:
                if not self._own_run():
                    raise DeepCaptureError(
                        "the recorder holds another run (RUN_TAG "
                        f"0x{self._run_tag_now():04X}): another controller re-armed it")
                return
            if t >= deadline:
                raise _RingFillTimeout(f"the ring did not fill in {timeout} s "
                                       f"(STATUS 0x{st:X})")
            time.sleep(max(0.0, min(0.005, deadline - time.monotonic())))

    def _run_ended_early(self, st: int) -> None:
        """The run stopped waiting for its trigger before the ELA's arm:
        raise :class:`RunEndedError` once it publishes its end (an overflow
        is flushed to memory first), else :class:`DeepCaptureError`."""
        if st & _ST["triggered"] and not st & _ST["done"]:
            raise DeepCaptureError(
                f"the recorder triggered before the ELA was armed (STATUS 0x{st:X})")
        end = time.monotonic() + 1.0
        while not st & _ST["done"] and time.monotonic() < end:
            time.sleep(0.002)
            st = self.status()
        if not st & _ST["done"] or not self._own_run():
            raise DeepCaptureError(
                f"the recorder stopped waiting for its trigger before the ELA "
                f"could be armed (STATUS 0x{st:X})")
        why = [n for n in ("overflow", "axi_err", "limit", "aborted") if st & _ST[n]]
        raise RunEndedError(
            f"the run ended before the ELA could be armed "
            f"({', '.join(why) or 'ended'}, STATUS 0x{st:X}); the ELA is "
            "not armed, and the ring keeps what the run recorded")

    @staticmethod
    def ela_state(ela: Any) -> str:
        """What the ELA is doing, for a message; never raises."""
        try:
            st = ela.status()
        except Exception:
            return "the ELA's state is unknown"
        if st.get("armed"):
            return "the ELA is armed"
        if st.get("done"):
            return "the ELA has finished its capture"
        return "the ELA is idle"

    def capture_with_ela(self, cfg: DeepCaptureConfig, ela: Any, ela_config: Any, *,
                         timeout: float = 10.0, wait_full: bool = False,
                         force_trigger_after: float | None = None,
                         read_ela: bool = False, ela_timeout: float = 2.0,
                         abort_running: bool = False, **window: int
                         ) -> tuple[DeepCaptureResult, Any]:
        """:meth:`arm_with_ela`, wait for the recorder's run to end, and
        read it back; returns ``(result, ela_result)``.

        The recorder's run decides: it can end without the ELA (overflow,
        or a forced TRIGGER *force_trigger_after* seconds after the
        recorder's ARM, as a fallback for a trigger condition that never
        comes).  With *read_ela* the ELA's own capture is read too, if it
        completes within *ela_timeout* seconds of the run's end (checked
        before the recorder's samples are read); else ``ela_result`` is
        ``None``.  *timeout* bounds the ring fill (with *wait_full*) and the
        run together, counted from the recorder's ARM.  Raises
        :class:`TimeoutError` if the run does not end in time: the run is
        left going.  Raises :class:`DeepCaptureError` if the recorder was
        re-armed by another controller before its run was read back, and
        :class:`ElaCaptureError`, holding the recorder's result, if the
        ELA's capture could not be read.  *window* goes to
        :meth:`read_result`.
        """
        self._check_waits(timeout, force_trigger_after)
        if not (math.isfinite(ela_timeout) and ela_timeout >= 0):
            raise ValueError(f"ela_timeout {ela_timeout} is not 0 or more seconds")
        self.arm_with_ela(cfg, ela, ela_config, wait_full=wait_full,
                          timeout=timeout, abort_running=abort_running)
        tag = self._tag
        ended, _ = self.wait_run(timeout, force_trigger_after=force_trigger_after)
        if not ended:
            raise TimeoutError(f"run did not end in {timeout} s "
                               f"(STATUS 0x{self.status():X}); it is still going "
                               f"and {self.ela_state(ela)}")
        ela_done, ela_exc = False, None
        if read_ela:
            try:
                ela_done = bool(ela.wait_done(timeout=ela_timeout))
            except Exception as exc:
                ela_exc = exc
        res = self.read_result(expect_tag=tag, **window)
        ela_res = None
        if ela_done:
            try:
                ela_res = ela.capture(timeout=max(ela_timeout, 0.1))
            except Exception as exc:
                ela_exc = exc
        if ela_exc is not None:
            raise ElaCaptureError(
                f"the recorder's run was read back, but the ELA's capture could not "
                f"be ({type(ela_exc).__name__}: {ela_exc})", res) from ela_exc
        return res, ela_res

    # ---- Readback --------------------------------------------------------
    def iter_raw(self, first: int, count: int, *,
                 base: int | None = None, size: int | None = None,
                 progress: Callable[[int, int], None] | None = None
                 ) -> Iterator[bytes]:
        """Run samples ``first .. first + count - 1`` as stored (little-endian,
        SAMPLE_W/8 bytes each), in pieces, so a deep ring need not be held
        in memory.

        *base* and *size* default to the ring of the run the core launched
        last (:meth:`run_ring`).  The caller keeps the range inside what the ring
        holds (:attr:`DeepCaptureResult.stored_first` .. ``end_idx - 1``).
        *progress* gets ``(bytes_done, bytes_total)`` after each piece.
        """
        if self.axi is None:
            raise RuntimeError("no AXI reader: pass axi= to DeepCapture")
        if count <= 0:
            return
        if base is None or size is None:
            rb, rs = self.run_ring()
            base = rb if base is None else base
            size = rs if size is None else size
        sb = self.sample_width // 8
        total = count * sb
        if total > size:
            raise ValueError(f"{count} samples do not fit in a 0x{size:X}-byte ring")
        start = (first * sb) % size     # ring offset of the next byte
        done = 0
        chunk = 4 * READ_CHUNK_WORDS
        while done < total:
            # Never past the ring's end, and word-aligned at the ring offset.
            lo = start & ~3
            n = min(total - done, size - start, chunk - (start - lo))
            hi = (start + n + 3) & ~3
            words = _read_mem(self.axi, base + self.axi_offset + lo, (hi - lo) // 4)
            raw = struct.pack(f"<{len(words)}I", *words)
            yield raw[start - lo:start - lo + n]
            done += n
            start = (start + n) % size
            if progress is not None:
                progress(done, total)

    def read_samples(self, first: int, count: int, **kw: Any) -> list[int]:
        """Run samples ``first .. first + count - 1`` as integers
        (:meth:`iter_raw` takes the same keywords)."""
        return _unpack(b"".join(self.iter_raw(first, count, **kw)), self.sample_width)

    def save_raw(self, path: str | Path, first: int, count: int, **kw: Any) -> int:
        """Write samples ``first .. first + count - 1`` to *path* as stored,
        streaming; returns the bytes written."""
        n = 0
        with Path(path).open("wb") as f:
            for piece in self.iter_raw(first, count, **kw):
                f.write(piece)
                n += len(piece)
        return n

    def window(self, res: DeepCaptureResult, *, pre: int | None = None,
               post: int | None = None, first: int | None = None,
               count: int | None = None) -> tuple[int, int]:
        """``(first, count)`` of a window of run *res*, clipped to what the
        ring holds.

        With no arguments, everything the ring holds.  *pre* / *post* pick
        samples around the trigger (``pre`` before TRIG_IDX, ``post`` after
        it); without a trigger, *pre* counts back from the last sample and
        *post* is ignored.  *first* / *count* pick an absolute range instead.
        """
        lo, hi = res.stored_first, res.end_idx          # held: lo .. hi-1
        if first is not None or count is not None:
            a = lo if first is None else int(first)
            b = hi if count is None else a + int(count)
        else:
            anchor = res.trig_idx if res.trig_idx is not None else hi - 1
            a = lo if pre is None else anchor - int(pre)
            b = hi if post is None or res.trig_idx is None else anchor + int(post) + 1
        a, b = max(a, lo), min(b, hi)
        return a, max(0, b - a)

    def read_result(self, *, pre: int | None = None, post: int | None = None,
                    first: int | None = None, count: int | None = None,
                    progress: Callable[[int, int], None] | None = None,
                    expect_tag: int | None = None) -> DeepCaptureResult:
        """Results of the last run, with the samples of a :meth:`window`
        (by default all the ring holds: mind its size).

        Raises :class:`DeepCaptureError` if the recorder is re-armed or reset
        before the samples are read (:meth:`check_unchanged`), or (with
        *expect_tag*) holds another run than that ARM's."""
        res = self.results(expect_tag=expect_tag)
        a, n = self.window(res, pre=pre, post=post, first=first, count=count)
        res.first = a
        res.samples = self.read_samples(a, n, progress=progress,
                                        base=res.run["base"], size=res.run["size"])
        self.check_unchanged(res)
        return res

    def capture(self, cfg: DeepCaptureConfig, *, timeout: float = 10.0,
                force_trigger_after: float | None = None,
                abort_running: bool = False, **window: int) -> DeepCaptureResult:
        """Configure, arm, wait for the run to end and read it back.

        The trigger comes from ``trigger_in`` (for an ELA trigger use
        :meth:`capture_with_ela`, which arms the ELA too), or from a forced
        TRIGGER *force_trigger_after* seconds after the arm; if
        ``trigger_in`` got there first, the force is skipped
        (:meth:`force_trigger`).  *window* goes to :meth:`read_result`.
        Raises :class:`TimeoutError` if the run does not end in *timeout*
        seconds from the arm (the force must come before that); the run is
        left going.  A run in progress is refused before any setting is
        written, unless *abort_running*.  Raises :class:`DeepCaptureError` if
        another controller re-arms the recorder before the run is read back.
        """
        self._check_waits(timeout, force_trigger_after)
        self.start(cfg, abort_running=abort_running)
        tag = self._tag
        ended, _ = self.wait_run(timeout, force_trigger_after=force_trigger_after)
        if not ended:
            raise TimeoutError(f"run did not end in {timeout} s "
                               f"(STATUS 0x{self.status():X})")
        return self.read_result(expect_tag=tag, **window)


def check_counter(samples: Sequence[int], width: int) -> int | None:
    """Index of the first sample that does not follow the one before it as
    a free-running counter would, or ``None``.  A test helper."""
    mask = (1 << width) - 1
    for i in range(1, len(samples)):
        if samples[i] != (samples[i - 1] + 1) & mask:
            return i
    return None
