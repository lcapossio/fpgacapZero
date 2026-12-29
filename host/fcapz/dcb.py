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
  0x04 CTRL [0] ARM [1] ABORT [2] TRIGGER (for whatever run the core holds)
  0x08 STATUS                         0x0C SAMPLE_W
  0x10 GEOMETRY [15:0] AXI_DATA_W [24:16] BURST_LEN [31:28] MAX_OUTSTANDING
  0x14 FIFO_DEPTH  0x18/0x1C BUF_BASE  0x20/0x24 BUF_SIZE  0x28 POSTTRIG
  0x2C ALIGN [7:0] delay, [23:16] ALIGN_MAX   0x30 TRIG_CFG [0] trigger_in
  0x34 AXI_ADDR_W
  0x40/0x44 TRIG_IDX  0x48/0x4C END_IDX  0x50 BERR_COUNT  0x54 BERR_FIRST
  0x58 RUN_COUNT  0x5C FEATURES [1] SEQ and conditional commands
  The last ARM launched: 0x60 RUN_GEN  0x64/0x68 RUN_BASE  0x6C/0x70 RUN_SIZE
  0x74 RUN_POST  0x78 RUN_CFG [7:0] align [8] trigger_in  0x84 RUN_OWNER
  0x7C SEQ  0x80 OWNER  0x88 ARM_IF  0x8C ABORT_IF  0x90 TRIGGER_IF

SEQ is a 32-bit count of events (a settings or OWNER write, a launched
command, its answer, a run's results, a reset edge), never reset.  ARM_IF
launches only if its data is SEQ (nothing changed since the controller
read it), and the run is named RUN_GEN = SEQ + 1, unique to that ARM, with
the OWNER the controller wrote kept as RUN_OWNER; ABORT_IF and TRIGGER_IF
act only on the run whose RUN_GEN is their data.  So this module arms only
with the settings it read back, acts only on its own run, and takes
results as its run's only while RUN_GEN names it, whatever other
controllers do.  Registers read between two equal SEQ values describe one
state.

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
import threading
import time
import warnings
from contextlib import contextmanager, nullcontext
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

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
_ADDR_RUN_GEN = 0x60
_ADDR_RUN_BASE_LO = 0x64
_ADDR_RUN_SIZE_LO = 0x6C
_ADDR_RUN_POST = 0x74
_ADDR_RUN_CFG = 0x78
_ADDR_SEQ = 0x7C
_ADDR_OWNER = 0x80
_ADDR_RUN_OWNER = 0x84
_ADDR_ARM_IF = 0x88       # ARM if data == SEQ
_ADDR_ABORT_IF = 0x8C     # ABORT if data == RUN_GEN
_ADDR_TRIGGER_IF = 0x90   # TRIGGER if data == RUN_GEN

CMD_ARM = 1 << 0
CMD_ABORT = 1 << 1
CMD_TRIGGER = 1 << 2

FEATURE_SEQ = 1 << 1      # SEQ, OWNER, RUN_GEN and the conditional commands

_SNAPSHOT_TRIES = 8       # reads of a register group while SEQ keeps moving
_ARM_TRIES = 4            # ARM_IF refused while SEQ moved for other reasons
_SEEN_READS = 4           # STATUS reads for a command's effect after its answer

_T = TypeVar("_T")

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
    armed_with: dict[str, Any] = field(default_factory=dict)
    """What the hardware cannot tell, for a run this session armed: ``ela``,
    the ELA paired with it by :meth:`DeepCapture.arm_with_ela`.  Empty for a
    run armed elsewhere."""
    run: dict[str, int] = field(default_factory=dict)
    """The run's name and the settings it was launched with
    (:meth:`DeepCapture.run_settings`: ``gen``, ``owner``, ``base``,
    ``size``, ``posttrigger``, ``align``, ``trigger_in``)."""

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
        """``<path>.json`` (:func:`sidecar_path`): the metadata of samples
        saved to *path*."""
        side = sidecar_path(path)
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


def sidecar_path(path: str | Path) -> Path:
    """Where :meth:`DeepCaptureResult.write_bin` puts the metadata of
    *path*: beside it, its name + ``.json``."""
    path = Path(path)
    return path.with_name(path.name + ".json")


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


@dataclass(frozen=True)
class DeepCaptureRun:
    """A run this session armed, as the recorder names it.

    ``gen`` is its RUN_GEN (unique to that ARM, never reused) and ``owner``
    the nonce this session wrote to OWNER for it (RUN_OWNER); ``arm_time``
    is when its ARM was written (:func:`time.monotonic`), where the waits
    count from; ``status`` is STATUS once it was established.  Returned by
    :meth:`DeepCapture.arm`, :meth:`~DeepCapture.start` and
    :meth:`~DeepCapture.arm_with_ela`; :meth:`~DeepCapture.wait_run`,
    :meth:`~DeepCapture.force_trigger`, :meth:`~DeepCapture.abort`,
    :meth:`~DeepCapture.trigger` and :meth:`~DeepCapture.read_result` take
    it and then act on that run only.
    """
    gen: int
    owner: int
    arm_time: float
    status: int = 0
    armed_with: dict[str, Any] = field(default_factory=dict, compare=False)
    """What the hardware cannot tell: ``ela``, the ELA paired with it by
    :meth:`DeepCapture.arm_with_ela`."""


def _note(exc: BaseException, text: str) -> None:
    """Attach *text* to *exc* (a warning where exceptions take no notes)."""
    add = getattr(exc, "add_note", None)
    if add is not None:
        add(text)
    else:  # Python 3.10
        warnings.warn(text, RuntimeWarning, stacklevel=3)


class DeepCapture:
    """Drive an fcapz_dcb recorder and read its ring back.

    *transport* reaches the recorder's register chain (*chain*); *axi* is an
    attached :class:`~fcapz.ejtagaxi.EjtagAxiController` (or anything with
    ``stream_read`` / ``burst_read_range``) that reads the memory the ring
    lives in.  It is needed only by :meth:`read_samples` and
    :meth:`read_result`.  The bridge must see the ring at the addresses the
    recorder writes; *axi_offset* is added to every ring address when the
    two masters see the memory at different addresses.

    Other controllers (other processes, other hosts) may drive the same
    recorder: this class arms only with settings it has read back at the
    SEQ value its ARM_IF names, so a setting written by anyone else
    before the ARM refuses the ARM; it acts with ABORT_IF / TRIGGER_IF
    on its own run only, and takes results as a run's only while RUN_GEN
    names it.  Threads may share one instance: each passes the
    :class:`DeepCaptureRun` it armed.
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
        self._mu = threading.RLock()
        self._run: DeepCaptureRun | None = None

    def _forget_run(self) -> None:
        with self._mu:
            self._run = None

    @property
    def run(self) -> DeepCaptureRun | None:
        """The last run this session armed, or ``None``."""
        return self._run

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

    def _snapshot(self, read: Callable[[], _T],
                  what: str = "the recorder's registers") -> tuple[int, _T]:
        """``(SEQ, read())`` with no event between: SEQ steps on every
        settings write, launched command, answer, result and reset edge,
        so registers read between two equal SEQ values describe one
        state.  Read again while SEQ moves."""
        for _ in range(_SNAPSHOT_TRIES):
            seq = self._rd(_ADDR_SEQ)
            value = read()
            if self._rd(_ADDR_SEQ) == seq:
                return seq, value
        raise DeepCaptureError(f"{what} kept changing while being read (another "
                               "controller is using the recorder): try again")

    def _gen_now(self) -> int:
        return self._rd(_ADDR_RUN_GEN)

    def _status_gen(self) -> tuple[int, int]:
        """STATUS, then RUN_GEN.  In that order, a done STATUS and a
        RUN_GEN read after it belong together: every ARM changes RUN_GEN
        when it clears done."""
        st = self.status()
        return st, self._gen_now()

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
        recorder, or one built before SEQ and the conditional commands.
        Forgets the run armed before (a new session may follow another
        tool's)."""
        self._forget_run()
        ver = self._rd(_ADDR_VERSION)
        if ver & 0xFFFF != DCB_CORE_ID:
            raise RuntimeError(
                f"no fcapz_dcb on chain {self._chain}: VERSION reads "
                f"0x{ver:08X} (expected core id 0x{DCB_CORE_ID:04X} 'DC')")
        features = self._rd(_ADDR_FEATURES)
        if not features & FEATURE_SEQ:
            raise RuntimeError(
                f"the fcapz_dcb on chain {self._chain} has no SEQ and conditional "
                f"commands (FEATURES 0x{features:08X}): rebuild its bitstream "
                "from this release")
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

    def _read_settings(self) -> dict[str, int]:
        return {
            "base": self._rd64(_ADDR_BASE_LO),
            "size": self._rd64(_ADDR_SIZE_LO),
            "posttrigger": self._rd(_ADDR_POSTTRIG),
            "align": self._rd(_ADDR_ALIGN) & 0xFF,
            "trigger_in": self._rd(_ADDR_TRIG_CFG) & 1,
        }

    def settings(self) -> dict[str, int]:
        """Settings currently in the register file (for the next ARM;
        another controller may have written them), read at one SEQ."""
        return self._snapshot(self._read_settings)[1]

    def _read_run(self) -> dict[str, int]:
        cfg = self._rd(_ADDR_RUN_CFG)
        return {
            "gen": self._rd(_ADDR_RUN_GEN),
            "owner": self._rd(_ADDR_RUN_OWNER),
            "base": self._rd64(_ADDR_RUN_BASE_LO),
            "size": self._rd64(_ADDR_RUN_SIZE_LO),
            "posttrigger": self._rd(_ADDR_RUN_POST),
            "align": cfg & 0xFF,
            "trigger_in": (cfg >> 8) & 1,
        }

    def run_settings(self) -> dict[str, int]:
        """RUN_GEN, RUN_OWNER and the settings of the last ARM the core
        launched: the run in progress, or the one the results describe
        while STATUS.done (all zero before the first ARM), read at one
        SEQ."""
        return self._snapshot(self._read_run)[1]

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

    def _answer(self, name: str, timeout: float) -> int:
        """Wait for the command just written to be answered; STATUS."""
        deadline = time.monotonic() + timeout
        while True:
            st = self.status()
            if not st & _ST["cmd_pending"]:
                return st
            if time.monotonic() >= deadline:
                raise DeepCaptureError(f"{name}: the capture side never answered "
                                       f"(STATUS 0x{st:X}); is sample_clk running?")

    @staticmethod
    def _refusal(name: str, st: int) -> str:
        why = []
        if st & _ST["cfg_err"]:
            why.append("bad settings")
        if st & _ST["resetting"]:
            why.append("the capture side is in reset")
        if name == "ARM" and st & _ST["busy"]:
            why.append("a run is in progress (abort it first)")
        reason = "; ".join(why) or "wrong state for this command"
        return f"{name} refused: {reason} (STATUS 0x{st:X})"

    def _command(self, cmd: int, name: str, timeout: float) -> int:
        """A plain CTRL command, for whatever run the core holds, and its
        answer.  Its refusal is read from STATUS.cmd_rejected, which the
        next command from any controller changes."""
        self._wr(_ADDR_CTRL, cmd)
        st = self._answer(name, timeout)
        if st & _ST["cmd_rejected"]:
            raise DeepCaptureError(self._refusal(name, st))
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

    @staticmethod
    def _other_run(gen: int, run: DeepCaptureRun) -> str:
        return (f"the recorder holds another run (RUN_GEN 0x{gen:08X}, not "
                f"0x{run.gen:08X}): another controller re-armed it")

    def _wait_end(self, gen: int, timeout: float) -> str:
        """Wait for run *gen* to publish its end: ``"done"``,
        ``"replaced"`` (RUN_GEN moved on) or ``"timeout"``."""
        deadline = time.monotonic() + timeout
        while True:
            st, now = self._status_gen()
            if now != gen:
                return "replaced"
            if st & _ST["done"]:
                return "done"
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset during the run")
            if time.monotonic() >= deadline:
                return "timeout"
            time.sleep(0.002)

    @contextmanager
    def _chain_locked(self) -> Iterator[None]:
        """The scan chain locked against every other hw_server client,
        where the transport can (a dead session's lock dies with it)."""
        lock = getattr(self._t, "jtag_lock", None)
        unlock = getattr(self._t, "jtag_unlock", None)
        if not callable(lock) or not callable(unlock):
            yield
            return
        try:
            try:
                lock()
            except RuntimeError as exc:
                raise DeepCaptureError(f"another JTAG client holds the chain ({exc}): "
                                       "try again") from exc
            yield
        finally:
            unlock()

    def _lock(self) -> Any:
        lock = getattr(self._t, "transaction_lock", None)
        return lock() if lock is not None else nullcontext()

    @staticmethod
    def _wanted(cfg: DeepCaptureConfig) -> dict[str, int]:
        want = {"base": int(cfg.base), "size": int(cfg.size),
                "posttrigger": int(cfg.posttrigger),
                "trigger_in": int(bool(cfg.trigger_in))}
        if cfg.align is not None:
            want["align"] = int(cfg.align)
        return want

    def _arm_run(self, cfg: DeepCaptureConfig | None, *, abort_running: bool,
                 timeout: float) -> DeepCaptureRun:
        """Write *cfg* (``None``: keep the register file's) and a fresh
        OWNER nonce, read them back at one SEQ value, and ARM_IF at that
        value: the core launches only if nothing changed since, so the run
        has exactly the settings read.  The run is this session's once
        RUN_GEN is that SEQ + 1 and RUN_OWNER the nonce.  The scan chain is
        locked meanwhile, where the transport can."""
        if cfg is not None:
            self.check_config(cfg)
        want = None if cfg is None else self._wanted(cfg)
        with self._mu, self._lock():
            # The abort's wait (up to seconds) runs before the chain is
            # locked; under the lock a run armed since is refused, not aborted.
            if abort_running:
                self._make_room(True, timeout)
            with self._chain_locked():
                self._make_room(False, timeout)
                owner = secrets.randbits(32) or 1
                if cfg is not None:
                    self.configure(cfg)
                self._wr(_ADDR_OWNER, owner)
                for _ in range(_ARM_TRIES):
                    seq, (now, now_owner, st) = self._snapshot(
                        lambda: (self._read_settings(), self._rd(_ADDR_OWNER), self.status()),
                        "the recorder's settings")
                    wrong = [f"{k} 0x{now[k]:X} (not 0x{v:X})"
                             for k, v in (want or {}).items() if now[k] != v]
                    if now_owner != owner:
                        wrong.append("OWNER")
                    if wrong:
                        raise DeepCaptureError(
                            f"another controller wrote the settings before the ARM "
                            f"({', '.join(wrong)}): nothing was armed")
                    if st & _ST["busy"]:
                        raise DeepCaptureError(
                            f"another controller armed the recorder before this ARM "
                            f"(STATUS 0x{st:X}): nothing was armed")
                    if st & (_ST["cmd_pending"] | _ST["resetting"]):
                        self._settle(timeout)
                        continue
                    gen = (seq + 1) & 0xFFFF_FFFF
                    arm_time = time.monotonic()
                    self._wr(_ADDR_ARM_IF, seq)
                    provisional = DeepCaptureRun(gen=gen, owner=owner, arm_time=arm_time)
                    try:
                        self._answer("ARM", timeout)
                        _, (now_gen, run_owner, st) = self._snapshot(
                            lambda: (self._gen_now(), self._rd(_ADDR_RUN_OWNER), self.status()))
                    except Exception as exc:
                        raise DeepCaptureError(
                            f"{exc}; {self._abandon(provisional)}") from exc
                    except BaseException as exc:  # Ctrl-C: don't leave the run going
                        _note(exc, self._abandon(provisional))
                        raise
                    if now_gen == gen and run_owner == owner:
                        run = DeepCaptureRun(gen=gen, owner=owner, arm_time=arm_time,
                                             status=st)
                        self._run = run
                        return run
                    if st & (_ST["cfg_err"] | _ST["resetting"]):
                        raise DeepCaptureError(self._refusal("ARM", st))
                    # SEQ moved between the look and the ARM (an answer, a result
                    # or a reset edge, or another controller): look again.
                raise DeepCaptureError(
                    f"ARM was refused {_ARM_TRIES} times: the recorder kept changing "
                    "(another controller is using it): try again")

    def arm(self, *, abort_running: bool = False, timeout: float = 1.0) -> DeepCaptureRun:
        """Start a run with the settings in the register file (whoever
        wrote them); returns the run (:class:`DeepCaptureRun`).

        A run still in progress makes the core refuse ARM; with
        *abort_running* it is aborted (and waited for) first.  Raises
        :class:`DeepCaptureError` if the core refuses ARM.
        """
        return self._arm_run(None, abort_running=abort_running, timeout=timeout)

    def _make_room(self, abort_running: bool, timeout: float = 1.0, *,
                   check_only: bool = False) -> None:
        """Before touching any setting: abort a run in progress if asked
        to, else refuse, so a refused ARM cannot leave that run with the
        settings meant for the next.  The abort names the run seen
        (ABORT_IF), so it cannot end one started after that look.  With
        *check_only*, only the refusal."""
        self._settle(timeout)
        _, (gen, st) = self._snapshot(lambda: (self._gen_now(), self.status()))
        if not st & _ST["busy"]:
            return
        if not abort_running:
            raise DeepCaptureError(
                f"a run is in progress (STATUS 0x{st:X}): abort it first "
                "(abort_running, or --abort-running)")
        if check_only:
            return
        self._wr(_ADDR_ABORT_IF, gen)   # ignored once it ends by itself
        self._answer("ABORT", timeout)
        end = self._wait_end(gen, max(timeout, 5.0))
        if end == "replaced":
            raise DeepCaptureError("another controller armed a new run while the "
                                   "last one was aborted: it was left alone")
        if end != "done":
            raise DeepCaptureError("the aborted run did not end "
                                   f"(STATUS 0x{self.status():X})")

    def start(self, cfg: DeepCaptureConfig, *, abort_running: bool = False
              ) -> DeepCaptureRun:
        """:meth:`configure` and :meth:`arm`, refusing (or with
        *abort_running*, aborting) a run in progress before writing any
        setting.  The core launches the run only with *cfg* (a setting
        written by another controller meanwhile refuses the ARM).  Returns
        the run."""
        return self._arm_run(cfg, abort_running=abort_running, timeout=1.0)

    def run_ring(self) -> tuple[int, int]:
        """``(base, size)`` of the run the core launched last (RUN_BASE,
        RUN_SIZE), whoever armed it."""
        rs = self.run_settings()
        return rs["base"], rs["size"]

    def _target(self, run: DeepCaptureRun | None, any_run: bool) -> DeepCaptureRun | None:
        return None if any_run else (run if run is not None else self._run)

    def _trigger_if(self, run: DeepCaptureRun, timeout: float) -> tuple[bool, int]:
        """TRIGGER_IF for *run*, judged by what the run does after it:
        ``(forced, STATUS)``, *forced* ``False`` if the run had triggered
        or ended before.  Raises :class:`DeepCaptureError` if the recorder
        holds another run, or *run* never triggers."""
        deadline = time.monotonic() + timeout
        settled = _ST["triggered"] | _ST["done"]
        st, gen = self._status_gen()
        if gen != run.gen:
            raise DeepCaptureError(self._other_run(gen, run))
        if st & settled:
            return False, st
        # A hint only: any controller's command changes cmd_rejected, and a
        # TRIGGER_IF dropped while another command is in flight is refused.
        forced = False
        while True:
            if st & _ST["resetting"]:
                raise DeepCaptureError(self._refusal("TRIGGER", st))
            if st & _ST["busy"]:
                self._wr(_ADDR_TRIGGER_IF, run.gen)
                ans = self._answer("TRIGGER", max(0.0, deadline - time.monotonic()))
                forced = forced or not ans & _ST["cmd_rejected"]
            # else: busy fell a moment before done is published; wait for it
            for _ in range(_SEEN_READS):
                st, gen = self._status_gen()
                if gen != run.gen:
                    raise DeepCaptureError(self._other_run(gen, run))
                if st & settled:
                    return forced, st
            if time.monotonic() >= deadline:
                raise DeepCaptureError(f"TRIGGER refused: the run did not trigger "
                                       f"(STATUS 0x{st:X})")
            time.sleep(0.002)

    def trigger(self, *, run: DeepCaptureRun | None = None, timeout: float = 1.0,
                any_run: bool = False) -> int:
        """Force the trigger on the next sample; returns STATUS.

        Acts on *run* (by default this session's last, :attr:`run`) only
        (TRIGGER_IF), and raises :class:`DeepCaptureError` if it has
        triggered or ended already, or the recorder holds another run.
        With *any_run*, or a session that armed nothing, a plain TRIGGER
        for whatever run is armed."""
        target = self._target(run, any_run)
        if target is None:
            return self._command(CMD_TRIGGER, "TRIGGER", timeout)
        forced, st = self._trigger_if(target, timeout)
        if not forced:
            raise DeepCaptureError(f"TRIGGER refused: the run has triggered or ended "
                                   f"(STATUS 0x{st:X})")
        return st

    def force_trigger(self, *, run: DeepCaptureRun | None = None,
                      timeout: float = 1.0) -> bool:
        """Force the trigger unless the run already has one.

        For a forced trigger that races ``trigger_in``: if the run has
        already triggered, or has ended, the run is good as it is.  Returns
        ``True`` if this call forced the trigger, ``False`` if the run had
        already triggered or ended (when ``trigger_in`` comes in the moment
        of the TRIGGER, which one won is read from STATUS.cmd_rejected, a
        hint another controller's command can change).  Acts on *run* (by
        default :attr:`run`) only; raises :class:`DeepCaptureError` if the
        recorder holds another run, or the run cannot be triggered (no run
        armed, capture side in reset).
        """
        target = run if run is not None else self._run
        if target is not None:
            return self._trigger_if(target, timeout)[0]
        settled = _ST["triggered"] | _ST["done"]
        if self.status() & settled:
            return False
        try:
            self._command(CMD_TRIGGER, "TRIGGER", timeout)
        except DeepCaptureError:
            st = self.status()
            if st & settled and not st & _ST["resetting"]:
                return False
            raise
        return True

    def _abort_if(self, run: DeepCaptureRun, timeout: float) -> int:
        """ABORT_IF for *run* until it shows aborted or ended; STATUS.
        Raises :class:`DeepCaptureError` if the recorder holds another run
        or the run does not stop."""
        deadline = time.monotonic() + timeout
        stopped = _ST["aborted"] | _ST["done"]
        while True:
            st, gen = self._status_gen()
            if gen != run.gen:
                raise DeepCaptureError(self._other_run(gen, run))
            if st & stopped:
                return st
            if st & _ST["resetting"]:
                raise DeepCaptureError(self._refusal("ABORT", st))
            if not st & _ST["busy"] and time.monotonic() >= deadline:
                raise DeepCaptureError(f"ABORT refused: no run in progress "
                                       f"(STATUS 0x{st:X})")
            self._wr(_ADDR_ABORT_IF, run.gen)
            self._answer("ABORT", max(0.0, deadline - time.monotonic()))
            for _ in range(_SEEN_READS):
                st, gen = self._status_gen()
                if gen != run.gen:
                    raise DeepCaptureError(self._other_run(gen, run))
                if st & stopped:
                    return st
            if time.monotonic() >= deadline:
                raise DeepCaptureError(f"ABORT refused: the run did not stop "
                                       f"(STATUS 0x{st:X})")
            time.sleep(0.002)

    def abort(self, *, run: DeepCaptureRun | None = None, timeout: float = 1.0,
              any_run: bool = False) -> int:
        """End the run now; what it recorded is flushed to memory.  Returns
        STATUS.

        Acts on *run* (by default this session's last, :attr:`run`) only
        (ABORT_IF): a run that has ended already is left as it is.  With
        *any_run*, or a session that armed nothing, a plain ABORT for
        whatever run is going."""
        target = self._target(run, any_run)
        if target is None:
            return self._command(CMD_ABORT, "ABORT", timeout)
        return self._abort_if(target, timeout)

    def wait_done(self, timeout: float = 10.0, poll_interval: float = 0.01) -> bool:
        """Wait for STATUS.done (of whatever run); ``False`` on timeout."""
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

    def _read_results(self) -> tuple[int, dict[str, int], int, int, int, int, int]:
        st = self.status()
        return (st, self._read_run(), self._rd64(_ADDR_END_IDX_LO),
                self._rd64(_ADDR_TRIG_IDX_LO), self._rd(_ADDR_BERR_COUNT),
                self._rd(_ADDR_BERR_FIRST), self._rd(_ADDR_RUN_COUNT))

    def results(self, *, run: DeepCaptureRun | None = None) -> DeepCaptureResult:
        """Result registers of the last completed run (no samples), all
        read at one SEQ value.

        Raises :class:`DeepCaptureError` if no completed run is reported, or
        if *run* is given and the completed run is not that one (another
        controller re-armed the recorder since).
        """
        _, (st, rs, end, trig, berr, bfirst, count) = self._snapshot(
            self._read_results, "the run's results")
        if not st & _ST["done"]:
            raise DeepCaptureError(f"no completed run (STATUS 0x{st:X})")
        if run is not None and rs["gen"] != run.gen:
            raise DeepCaptureError(
                f"the recorder holds another run (RUN_GEN 0x{rs['gen']:08X}, not "
                f"0x{run.gen:08X}): it was re-armed since, and this run's "
                "results are gone")
        res = DeepCaptureResult(
            status=st,
            sample_width=self.sample_width,
            end_idx=end,
            trig_idx=trig if st & _ST["triggered"] else None,
            capacity=rs["size"] // (self.sample_width // 8),
            berr_count=berr,
            berr_first=_BRESP[bfirst & 3],
            run_count=count & 0xFFFF,
            run=rs,
        )
        res.first = res.end_idx
        mine = run if run is not None else self._run
        if mine is not None and mine.gen == rs["gen"] and mine.owner == rs["owner"]:
            res.armed_with = copy.deepcopy(mine.armed_with)
        return res

    def check_unchanged(self, res: DeepCaptureResult) -> None:
        """After reading *res*'s samples: raise :class:`DeepCaptureError`
        unless the recorder still reports that same completed run (an ARM
        clears STATUS.done and names a new RUN_GEN, so a run started
        meanwhile, which may have overwritten the ring, shows here)."""
        st, gen = self._status_gen()
        if not st & _ST["done"] or gen != res.run.get("gen"):
            raise DeepCaptureError(
                f"the recorder was re-armed or reset while the run was read back "
                f"(STATUS 0x{st:X}, RUN_GEN 0x{gen:08X}): the samples read may be "
                "another run's")

    def run_state(self, run: DeepCaptureRun) -> str:
        """What became of *run*, for a message; never raises."""
        try:
            st, gen = self._status_gen()
        except Exception:
            return "the recorder's state is unknown"
        if gen != run.gen:
            return (f"the recorder holds another run now (RUN_GEN 0x{gen:08X}): "
                    "another controller re-armed it")
        if st & _ST["done"]:
            return "it has ended since (read it back as usual)"
        if st & _ST["busy"]:
            return "it is still going (abort(), or fcapz dcb-abort, ends it)"
        return f"it is gone (STATUS 0x{st:X}; reset?)"

    def _check_waits(self, timeout: float, force_trigger_after: float | None) -> None:
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError(f"timeout {timeout} is not a positive number of seconds")
        if force_trigger_after is not None and not (
                math.isfinite(force_trigger_after)
                and 0 <= force_trigger_after < timeout):
            raise ValueError(f"force_trigger_after {force_trigger_after} is not "
                             f"0 or more and shorter than the timeout ({timeout} s)")

    def wait_run(self, timeout: float, *, run: DeepCaptureRun | None = None,
                 force_trigger_after: float | None = None,
                 poll_interval: float = 0.01) -> tuple[bool, bool | None]:
        """Wait until *timeout* seconds after the arm for the run to end,
        forcing the trigger *force_trigger_after* seconds after it unless
        the run has triggered or ended by then (:meth:`force_trigger`).

        Waits for *run* (by default this session's last, :attr:`run`; with
        neither, whatever run, the delays counted from this call).  Both
        delays count from its ARM; a run seen ended wins over the deadline,
        and no TRIGGER is written once the deadline has passed.  Returns
        ``(ended, forced)``: *forced* is ``None`` if the force was not
        reached, else what :meth:`force_trigger` returned.  Raises
        :class:`ValueError` for a delay that is negative, not finite, or (the
        force) not shorter than *timeout*, and :class:`DeepCaptureError` if
        the recorder holds another run than *run* (another controller
        aborted and re-armed it).
        """
        self._check_waits(timeout, force_trigger_after)
        run = run if run is not None else self._run
        start = run.arm_time if run is not None else time.monotonic()
        deadline = start + timeout
        force_at = None if force_trigger_after is None else start + force_trigger_after
        forced = None
        while True:
            st, gen = self._status_gen()
            if run is not None and gen != run.gen:
                raise DeepCaptureError(self._other_run(gen, run))
            if st & _ST["done"]:
                return True, forced
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset during the run")
            now = time.monotonic()
            if now >= deadline:
                return False, forced
            if force_at is not None and forced is None and now >= force_at:
                # The TRIGGER's answer may take at most what is left.
                forced = self.force_trigger(run=run, timeout=min(1.0, deadline - now))
                continue
            nxt = deadline if force_at is None or forced is not None else min(deadline,
                                                                              force_at)
            time.sleep(max(0.0, min(poll_interval, nxt - now)))

    # ---- Paired with an ELA -------------------------------------------
    def _abandon(self, run: DeepCaptureRun | None) -> str:
        """After a failure once this session wrote ARM: end *run* (which
        nothing would trigger now) unless it has ended, never touching
        another controller's (ABORT_IF).  Returns what became of it, for
        the error message; never raises."""
        if run is None:
            return "no run was armed"
        try:
            self._settle()
            _, (st, gen, owner) = self._snapshot(
                lambda: (self.status(), self._gen_now(), self._rd(_ADDR_RUN_OWNER)))
            if gen != run.gen or owner != run.owner:
                return ("the recorder's ARM did not start this session's run, so "
                        "nothing was aborted")
            if st & _ST["done"]:
                return "the recorder's run has ended (read it back as usual)"
            if not st & _ST["busy"]:
                return "the recorder refused this session's ARM: no run to abort"
            try:
                self._abort_if(run, 1.0)
            except DeepCaptureError:
                st, gen = self._status_gen()
                if gen != run.gen:
                    return ("the recorder's run ended and another controller "
                            "re-armed it: that run was left alone")
                if st & _ST["done"]:
                    return "the recorder's run has ended (read it back as usual)"
                raise
            end = self._wait_end(run.gen, 5.0)
            if end == "done":
                return ("the recorder's run was aborted (what it recorded "
                        "stays in the ring)")
            if end == "replaced":
                return ("the recorder's run was aborted, and another controller "
                        "re-armed it since")
        except Exception:
            pass
        return ("the recorder's run may still be going: abort it "
                "(abort(), or fcapz dcb-abort)")

    def arm_with_ela(self, cfg: DeepCaptureConfig, ela: Any, ela_config: Any, *,
                     wait_full: bool = False, timeout: float = 10.0,
                     abort_running: bool = False) -> DeepCaptureRun:
        """Arm this recorder and the ELA whose ``trigger_out`` drives its
        ``trigger_in``, in the order that makes the ELA's trigger count;
        returns the recorder's run.

        *ela* is an attached :class:`~fcapz.analyzer.Analyzer` on the same
        transport (use its ``attach()``, not ``connect()``), built with
        ``EXT_TRIG_EN=1``; *ela_config* is the
        :class:`~fcapz.analyzer.CaptureConfig` that sets its trigger.  The
        ELA is configured and driven to a verified idle first, so an ELA
        left armed by an earlier session cannot trigger the run early; then
        the recorder is armed (:meth:`start`); then, with *wait_full*, this
        waits for the ring to fill until *timeout* seconds after the
        recorder's ARM (so the run keeps a whole ring of history before the
        trigger); then the ELA is armed, if the run is still waiting for
        its trigger.  The transport's transaction lock is held throughout,
        so another thread on this transport cannot change either core
        between the steps; the scan chain is locked against other JTAG
        clients from the recorder's settings to its ARM (not through the
        ring fill), and the run's RUN_GEN keeps every other controller's
        commands off it.  Nothing keeps another controller off the ELA.

        Checks everything it can before touching either core: raises
        :class:`DeepCaptureError` if the ELA has no ``trigger_out`` (built
        without ``EXT_TRIG_EN``, or ``fcapz_ela_tiny``), if *cfg* ignores
        ``trigger_in``, if *ela_config* asks for ``startup_arm``, or if a
        run is in progress (unless *abort_running*, which aborts it once
        the ELA has taken *ela_config*, so a configuration the ELA refuses
        leaves that run alone).

        If a step fails once the recorder's ARM is written (including a lost
        answer to it, or Ctrl-C), this session's run is aborted, since
        nothing would trigger it, and the error says so (after Ctrl-C, in a
        note on it):
        :class:`TimeoutError` if the ring did not fill in time,
        :class:`DeepCaptureError` (chained to the cause) otherwise.  A run
        that ends before the ELA's arm (an overflow) is left as it is, to
        read back, the ELA is not armed, and :class:`RunEndedError` is
        raised.  The run's end is seen through STATUS, so a run that ends in
        the moment between that check and the ELA's arm is not caught here:
        it ends without the ELA's trigger, as :meth:`wait_run` then shows.
        The ELA's own trigger delay does not move the recorder's trigger
        sample: the recorder marks the sample that caused the trigger.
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
        with self._mu, self._lock():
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
            ela.force_idle()
            run = self._arm_run(cfg, abort_running=abort_running, timeout=1.0)
            try:
                self._ready_for_ela(run, wait_full, run.arm_time + timeout, timeout)
                ela.arm()
                st = self.status()
            except _RingFillTimeout as exc:
                raise TimeoutError(f"{exc}; the ELA is not armed and "
                                   f"{self._abandon(run)}") from exc
            except RunEndedError:
                raise
            except DeepCaptureError as exc:
                raise DeepCaptureError(f"{exc}; {self._abandon(run)}") from exc
            except Exception as exc:
                raise DeepCaptureError(
                    f"arming the ELA failed ({type(exc).__name__}: {exc}); "
                    f"{self._abandon(run)}") from exc
            except BaseException as exc:  # Ctrl-C: don't leave the run going
                _note(exc, self._abandon(run))
                raise
            run = replace(run, status=st, armed_with={"ela": ela_meta})
            if self._run is not None and self._run.gen == run.gen:
                self._run = run
            return run

    def _ready_for_ela(self, run: DeepCaptureRun, wait_full: bool, deadline: float,
                       timeout: float) -> None:
        """Between the recorder's ARM and the ELA's: wait for the ring to
        fill if asked to (seen full before *deadline*), and check the run
        is still *run* and waiting for its trigger."""
        while True:
            st, gen = self._status_gen()
            t = time.monotonic()
            if gen != run.gen:
                raise DeepCaptureError(self._other_run(gen, run))
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset before the ELA "
                                       "could be armed")
            if not st & _ST["armed"]:     # triggered, ending or ended
                self._run_ended_early(run, st)
            if not wait_full:
                return
            if t >= deadline:
                raise _RingFillTimeout(f"the ring did not fill in {timeout} s "
                                       f"(STATUS 0x{st:X})")
            if st & _ST["ring_full"]:
                return
            time.sleep(max(0.0, min(0.005, deadline - time.monotonic())))

    def _run_ended_early(self, run: DeepCaptureRun, st: int) -> None:
        """The run stopped waiting for its trigger before the ELA's arm:
        raise :class:`RunEndedError` once it publishes its end (an overflow
        is flushed to memory first; the end flags show a moment before
        done), else :class:`DeepCaptureError`."""
        if st & _ST["triggered"] and not st & _ST["done"]:
            raise DeepCaptureError(
                f"the recorder triggered before the ELA was armed (STATUS 0x{st:X})")
        end = self._wait_end(run.gen, 1.0)
        st = self.status()
        if end != "done":
            raise DeepCaptureError(
                f"the recorder stopped waiting for its trigger before the ELA "
                f"could be armed (STATUS 0x{st:X})")
        if st & _ST["triggered"]:
            raise DeepCaptureError(
                f"the recorder triggered before the ELA was armed (STATUS 0x{st:X})")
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
        comes).  The recorder's run is read back first; then, with
        *read_ela*, the ELA's own capture, if it completes within
        *ela_timeout* seconds more; else ``ela_result`` is ``None``.
        *timeout* bounds the ring fill (with *wait_full*) and the run
        together, counted from the recorder's ARM.  Raises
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
        run = self.arm_with_ela(cfg, ela, ela_config, wait_full=wait_full,
                                timeout=timeout, abort_running=abort_running)
        ended, _ = self.wait_run(timeout, run=run,
                                 force_trigger_after=force_trigger_after)
        if not ended:
            raise TimeoutError(f"run did not end in {timeout} s "
                               f"(STATUS 0x{self.status():X}); {self.run_state(run)} "
                               f"and {self.ela_state(ela)}")
        res = self.read_result(run=run, **window)
        ela_res = None
        if read_ela:
            try:
                if ela.wait_done(timeout=ela_timeout):
                    ela_res = ela.capture(timeout=max(ela_timeout, 0.1))
            except Exception as exc:
                raise ElaCaptureError(
                    f"the recorder's run was read back, but the ELA's capture could "
                    f"not be ({type(exc).__name__}: {exc})", res) from exc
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
                    run: DeepCaptureRun | None = None) -> DeepCaptureResult:
        """Results of the last run, with the samples of a :meth:`window`
        (by default all the ring holds: mind its size).

        Raises :class:`DeepCaptureError` if the recorder is re-armed or reset
        before the samples are read (:meth:`check_unchanged`), or (with
        *run*) holds another run than that one."""
        res = self.results(run=run)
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
        run = self.start(cfg, abort_running=abort_running)
        ended, _ = self.wait_run(timeout, run=run,
                                 force_trigger_after=force_trigger_after)
        if not ended:
            raise TimeoutError(f"run did not end in {timeout} s "
                               f"(STATUS 0x{self.status():X}); {self.run_state(run)}")
        return self.read_result(run=run, **window)


def check_counter(samples: Sequence[int], width: int) -> int | None:
    """Index of the first sample that does not follow the one before it as
    a free-running counter would, or ``None``.  A test helper."""
    mask = (1 << width) - 1
    for i in range(1, len(samples)):
        if samples[i] != (samples[i - 1] + 1) & mask:
            return i
    return None
