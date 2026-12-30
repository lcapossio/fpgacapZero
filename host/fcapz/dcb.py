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
  0x2C ALIGN [7:0] delay, [23:16] ALIGN_MAX
  0x30 TRIG_CFG [0] trigger_in [1] take trigger_in only once the ring is full
  0x34 AXI_ADDR_W
  0x40/0x44 TRIG_IDX  0x48/0x4C END_IDX  0x50 BERR_COUNT  0x54 BERR_FIRST
  0x58 RUN_COUNT  0x5C FEATURES [1] SEQ and conditional commands [2] TRIG_CFG[1]
  The last ARM launched: 0x60 RUN_GEN  0x64/0x68 RUN_BASE  0x6C/0x70 RUN_SIZE
  0x74 RUN_POST  0x78 RUN_CFG [7:0] align [8] trigger_in [9] wait for full
  0x84 RUN_OWNER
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

In ``fcapz_ela_deep`` (an ELA whose samples go only to the recorder) the
same registers sit at 0x7F00 + offset on the ELA's chain: build the
controller with ``reg_base=DEEP_ELA_REG_BASE`` and use
:meth:`DeepCapture.capture_embedded`.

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
FEATURE_WAIT_FULL = 1 << 2  # TRIG_CFG[1]: trigger_in waits for a full ring

# Where fcapz_ela_deep puts the recorder's registers on the ELA's chain.
DEEP_ELA_REG_BASE = 0x7F00
# COMPARE_CAPS bit 24 of an ELA: it is an fcapz_ela_deep.
ELA_CAPS_DEEP = 1 << 24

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


def _trig_cfg(bits: int) -> dict[str, int]:
    """TRIG_CFG (or RUN_CFG >> 8) as settings."""
    return {"trigger_in": bits & 1, "wait_full": (bits >> 1) & 1}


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
    wait_full: bool = False
    """Ignore ``trigger_in`` until the ring has filled, so the trigger has a
    whole ring of history before it (TRIG_CFG[1], FEATURES bit 2).  In an
    ``fcapz_ela_deep`` the ELA is armed only then, so its sequencer and
    holdoff start after the fill too."""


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
    ``size``, ``posttrigger``, ``align``, ``trigger_in``, ``wait_full``)."""
    session: int = field(default=0, repr=False, compare=False)
    """The connection these results were read through."""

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

    ``gen`` is its RUN_GEN (unique to that ARM until SEQ wraps, never 0)
    and ``owner`` the nonce this session wrote to OWNER for it
    (RUN_OWNER); ``arm_time`` is when its ARM was written
    (:func:`time.monotonic`), where the waits count from; ``status`` is
    STATUS once it was established; ``settings`` the settings it was
    launched with, as read back before its ARM.  A run belongs to the
    connection that armed it: after :meth:`DeepCapture.attach` (a
    reconnect, maybe to a reloaded bitstream whose RUN_GEN starts over) it
    is refused.  Returned by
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
    settings: dict[str, int] = field(default_factory=dict, compare=False)
    session: int = 0


class _OtherRun(DeepCaptureError):
    """The recorder holds another run than the one a call was for."""


class _Expired(DeepCaptureError):
    """The recorder may still hold the run a call was for, but SEQ has come
    so far round that a new run could soon take its RUN_GEN, so it is no
    longer acted on by name."""


class _ArmSettled(DeepCaptureError):
    """This session's ARM_IF was written, and what became of it is known:
    nothing of it is left running, so there is nothing to abort."""




def _new_session() -> int:
    """A connection's identity: random, so it repeats neither across
    instances nor across Python processes (a handle passed to another
    process is refused there); never 0, a handle's default."""
    return secrets.randbits(64) or 1


def _check_seconds(name: str, value: float, *, positive: bool = False) -> None:
    """Raise :class:`ValueError` unless *value* is a finite number of
    seconds, 0 or more (more than 0 with *positive*)."""
    ok = (isinstance(value, (int, float)) and math.isfinite(value)
          and (value > 0 if positive else value >= 0))
    if not ok:
        raise ValueError(f"{name} {value!r} is not a finite number of seconds "
                         f"{'> 0' if positive else '>= 0'}")


def _note(exc: BaseException, text: str) -> None:
    """Attach *text* to *exc* (a warning where exceptions take no notes)."""
    add = getattr(exc, "add_note", None)
    if add is not None:
        add(text)
    else:  # Python 3.10
        try:
            warnings.warn(text, RuntimeWarning, stacklevel=3)
        except Exception:  # noqa: BLE001 - warnings as errors: keep exc
            pass


class DeepCapture:
    """Drive an fcapz_dcb recorder and read its ring back.

    *transport* reaches the recorder's register chain (*chain*); *axi* is an
    attached :class:`~fcapz.ejtagaxi.EjtagAxiController` (or anything with
    ``stream_read`` / ``burst_read_range``) that reads the memory the ring
    lives in.  It is needed only by :meth:`read_samples` and
    :meth:`read_result`.  The bridge must see the ring at the addresses the
    recorder writes; *axi_offset* is added to every ring address when the
    two masters see the memory at different addresses.  *reg_base* is
    added to every register address: :data:`DEEP_ELA_REG_BASE` for the
    recorder inside an ``fcapz_ela_deep`` (on the ELA's chain).

    Other controllers (other processes, other hosts) may drive the same
    recorder: this class arms only with settings it has read back at the
    SEQ value its ARM_IF names, so a setting written by anyone else
    before the ARM refuses the ARM; it acts with ABORT_IF / TRIGGER_IF
    on its own run only, and takes results as a run's only while RUN_GEN
    and RUN_OWNER name it.  That holds between controllers that use the
    recorder this way: a plain ABORT or TRIGGER (:meth:`abort` /
    :meth:`trigger` with *any_run*), and *abort_running*, act on whatever
    run is going.  Threads may share one instance: each passes the
    :class:`DeepCaptureRun` it armed.
    """

    def __init__(self, transport: Transport, chain: int = 2, *,
                 axi: Any = None, axi_offset: int = 0, reg_base: int = 0) -> None:
        self._t = transport
        self._chain = int(chain)
        self._reg_base = int(reg_base)
        self.features = 0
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
        self._connecting = 0       # connect() calls between open and attach
        self._run: DeepCaptureRun | None = None
        # Unique per instance and per attach, across processes too; a
        # handle's default (0) is no instance's.
        self._session = _new_session()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        """The transport's transaction lock, then this instance's, always in
        that order: a caller already holding the transaction lock (another
        core's multi-register sequence) can call any method."""
        with self._lock(), self._mu:
            yield

    def _forget_run(self) -> None:
        with self._guard():
            self._run = None

    @property
    def run(self) -> DeepCaptureRun | None:
        """The last run this session armed, or ``None``."""
        return self._run

    # ---- Register access -----------------------------------------------
    @property
    def chain(self) -> int:
        return self._chain

    @property
    def reg_base(self) -> int:
        return self._reg_base

    def _where(self) -> str:
        return (f"chain {self._chain}" if not self._reg_base
                else f"chain {self._chain} at 0x{self._reg_base:04X}")

    def _rd(self, addr: int) -> int:
        with self._t.slot_scope(None, chain=self._chain):
            return int(self._t.read_reg(self._reg_base + addr)) & 0xFFFF_FFFF

    def _wr(self, addr: int, value: int) -> None:
        with self._t.slot_scope(None, chain=self._chain):
            self._t.write_reg(self._reg_base + addr, int(value) & 0xFFFF_FFFF)

    def _rd64(self, lo: int) -> int:
        return self._rd(lo) | (self._rd(lo + 4) << 32)

    def _snapshot(self, read: Callable[[], _T],
                  what: str = "the recorder's registers") -> tuple[int, _T]:
        """``(SEQ, read())`` with no event between: SEQ steps on every
        settings write, launched command, answer, result and reset edge
        (not on the live flags of a run: triggered, ring full), so the
        settings, run and result registers read between two equal SEQ
        values describe one state.  Read again while SEQ moves."""
        for _ in range(_SNAPSHOT_TRIES):
            seq = self._rd(_ADDR_SEQ)
            value = read()
            if self._rd(_ADDR_SEQ) == seq:
                return seq, value
        raise DeepCaptureError(f"{what} kept changing while being read (another "
                               "controller is using the recorder): try again")

    def _gen_now(self) -> int:
        return self._rd(_ADDR_RUN_GEN)

    def _check_open(self) -> None:
        """Refuse while :meth:`connect` is between opening the transport and
        attaching: a run armed or acted on then would belong to the
        connection that attach is about to end."""
        if self._connecting:
            raise DeepCaptureError("the recorder is being connected again: try "
                                   "once connect() has returned")

    def _own(self, run: DeepCaptureRun) -> None:
        """Refuse a run armed through an earlier connection."""
        self._check_open()
        if run.session != self._session:
            raise DeepCaptureError(
                "this run was armed through an earlier connection to the recorder "
                "(it was attached again since, maybe to a reloaded bitstream "
                "whose RUN_GEN started over): it cannot be told from a new run")

    def _ident(self) -> tuple[int, int, int]:
        """``(STATUS, RUN_GEN, RUN_OWNER)`` of one run.  RUN_GEN and
        RUN_OWNER change together, only at an ARM's launch, which also
        clears done and hides the earlier run's live flags, so what is read
        between two equal RUN_GEN values is that run's.  Unlike
        :meth:`_snapshot`, other controllers' settings writes do not make
        this read again (only their ARMs do)."""
        for _ in range(_SNAPSHOT_TRIES):
            gen = self._gen_now()
            owner = self._rd(_ADDR_RUN_OWNER)
            st = self.status()
            if self._gen_now() == gen:
                return st, gen, owner
        raise DeepCaptureError("RUN_GEN kept changing while being read (another "
                               "controller keeps arming the recorder): try again")

    def _held(self, run: DeepCaptureRun) -> int:
        """STATUS, if the recorder holds *run*: armed through this
        connection, and its RUN_GEN and RUN_OWNER (:meth:`_ident`).  Else
        raises :class:`_OtherRun` (another run) or
        :class:`DeepCaptureError` (an earlier connection's handle)."""
        self._own(run)
        st, gen, owner, came_round = self._ident_of(run.gen)
        if gen != run.gen:
            raise self._other_run(gen, run)
        if owner != run.owner:
            raise _OtherRun(
                f"the recorder's run 0x{gen:08X} has RUN_OWNER 0x{owner:08X}, not "
                f"0x{run.owner:08X}: it is another controller's")
        if came_round:
            raise _Expired(
                f"run 0x{run.gen:08X} is too old to act on by name: SEQ has moved "
                "2^31 events or more since it was armed, so a new run could soon "
                "take its RUN_GEN.  If it is still going, end it with a plain abort "
                "(abort(any_run=True), or fcapz dcb-abort); once it has ended, "
                "read it without a handle (read_result(), or fcapz dcb-read)")
        return st

    def _ident_of(self, gen0: int) -> tuple[int, int, int, bool]:
        """:meth:`_ident`, and whether a run named *gen0* can no longer be
        told from a later one of that name: true once SEQ, read first, is
        2^31 events or more past *gen0*.  While it is within that (it is
        *gen0* the moment the run launches), no later ARM can be named *gen0*
        before that many more events, so the run read is that one or
        another, never one that reuses its name.  A guarded write that
        follows relies on fewer than 2^31 recorder events happening between
        this read and the write reaching the core (a few register accesses,
        milliseconds at the most)."""
        seq = self._rd(_ADDR_SEQ)
        st, gen, owner = self._ident()
        came_round = gen == gen0 and (seq - gen0) & 0xFFFF_FFFF >= 1 << 31
        return st, gen, owner, came_round

    def _check_run(self, run: DeepCaptureRun) -> int:
        """Raise unless the recorder holds *run* (:meth:`_held`)."""
        return self._held(run)

    def run_status(self, run: DeepCaptureRun) -> int:
        """STATUS of *run*: raises :class:`DeepCaptureError` if the
        recorder holds another run, or *run* was armed through an earlier
        connection."""
        return self._held(run)

    def _status_gen(self) -> tuple[int, int]:
        """STATUS, then RUN_GEN.  In that order, a done STATUS and a
        RUN_GEN read after it belong together: every ARM changes RUN_GEN
        when it clears done."""
        st = self.status()
        return st, self._gen_now()

    # ---- Connection ------------------------------------------------------
    def connect(self) -> dict[str, int]:
        """Open the transport, attach the AXI reader if there is one, then
        :meth:`attach`.  :meth:`close` undoes it.  Both wait for a guarded
        write in progress on another thread."""
        with self._guard():
            self._t.connect()
            # Until attach: no run is armed or acted on through the old
            # session on the new link (attach would strand it).  A count:
            # with two connect() calls at once, the first to return must
            # not reopen the gap while the other has yet to attach.
            self._connecting += 1
        try:
            if self.axi is not None:
                if self._axi_independent():
                    # Its own transport's lock, never taken under ours.
                    self.axi.attach()
                else:
                    with self._guard():
                        self.axi.attach()
            return self.attach()
        except BaseException:
            self.close()
            raise
        finally:
            with self._mu:
                self._connecting -= 1

    def close(self) -> None:
        """Close the transport, through the AXI reader when there is one
        (its close returns the bridge to idle first)."""
        if self.axi is None or not hasattr(self.axi, "close"):
            with self._guard():
                self._t.close()
        elif self._axi_independent():
            # Its own lock, never taken under ours (no lock-order cycle).
            self.axi.close()
        else:
            with self._guard():
                self.axi.close()

    def _axi_independent(self) -> bool:
        """Whether the AXI reader is on a transport of its own: only when it
        names a transaction lock that is not this transport's.  A reader
        that names none, or whose lock is ``None``, may wrap this
        transport, so it is treated as sharing it (its close then waits for
        a guarded write)."""
        if getattr(self.axi, "_transport", None) is self._t:
            return False
        get = getattr(self.axi, "transaction_lock", None)
        if get is None:
            return False
        try:
            lock = get()
        except Exception:  # noqa: BLE001 - unknown reader: assume shared
            return False
        return lock is not None and lock is not self._lock()

    def attach(self) -> dict[str, int]:
        """Check the recorder's identity on an open transport and read its
        geometry.  Raises :class:`RuntimeError` if the chain holds no
        recorder, or one built before SEQ and the conditional commands.
        Forgets the run armed before (a new session may follow another
        tool's), and refuses every :class:`DeepCaptureRun` armed through it
        from then on (the bitstream may have been reloaded, and RUN_GEN
        started over).  Waits for a guarded write in progress on another
        thread (each checks the connection under the same lock)."""
        with self._guard():
            return self._attach()

    def _attach(self) -> dict[str, int]:
        self._forget_run()
        self._session = _new_session()
        ver = self._rd(_ADDR_VERSION)
        if ver & 0xFFFF != DCB_CORE_ID:
            raise RuntimeError(
                f"no fcapz_dcb on {self._where()}: VERSION reads "
                f"0x{ver:08X} (expected core id 0x{DCB_CORE_ID:04X} 'DC')")
        features = self._rd(_ADDR_FEATURES)
        if not features & FEATURE_SEQ:
            raise RuntimeError(
                f"the fcapz_dcb on {self._where()} has no SEQ and conditional "
                f"commands (FEATURES 0x{features:08X}): rebuild its bitstream "
                "from this release")
        self.features = features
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
            "has_wait_full": int(bool(self.features & FEATURE_WAIT_FULL)),
            "chain": self._chain,
            "reg_base": self._reg_base,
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
            **_trig_cfg(self._rd(_ADDR_TRIG_CFG)),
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
            **_trig_cfg(cfg >> 8),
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
        if cfg.wait_full and not self.features & FEATURE_WAIT_FULL:
            raise ValueError("this recorder cannot wait for a full ring (FEATURES "
                             f"0x{self.features:08X} lacks bit 2): rebuild its "
                             "bitstream from this release")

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
        self._wr(_ADDR_TRIG_CFG, (1 if cfg.trigger_in else 0)
                 | (2 if cfg.wait_full else 0))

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
    def _other_run(gen: int, run: DeepCaptureRun) -> _OtherRun:
        return _OtherRun(f"the recorder holds another run (RUN_GEN 0x{gen:08X}, not "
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
        where the transport can (a dead session's lock dies with it).  An
        unlock that fails after an error is noted on that error, not
        raised in its place."""
        lock = getattr(self._t, "jtag_lock", None)
        unlock = getattr(self._t, "jtag_unlock", None)
        if not callable(lock) or not callable(unlock):
            yield
            return

        def release(exc: BaseException) -> None:
            try:
                unlock()
            except BaseException as uexc:  # noqa: BLE001 - keep the first error
                _note(exc, f"unlocking the scan chain failed too: "
                           f"{type(uexc).__name__}: {uexc}")

        try:
            lock()
        except BaseException as exc:
            # Refused, or interrupted (Ctrl-C, a lost link) once hw_server
            # may have granted it: release it (harmless if not held), or no
            # other client could scan.
            release(exc)
            if isinstance(exc, RuntimeError):
                raise DeepCaptureError(f"another JTAG client holds the chain, or "
                                       f"its lock was lost ({exc}): try again") from exc
            raise
        try:
            yield
        except BaseException as exc:
            release(exc)
            raise
        unlock()

    def _lock(self) -> Any:
        lock = getattr(self._t, "transaction_lock", None)
        return lock() if lock is not None else nullcontext()

    @staticmethod
    def _wanted(cfg: DeepCaptureConfig) -> dict[str, int]:
        want = {"base": int(cfg.base), "size": int(cfg.size),
                "posttrigger": int(cfg.posttrigger),
                "trigger_in": int(bool(cfg.trigger_in)),
                "wait_full": int(bool(cfg.wait_full))}
        if cfg.align is not None:
            want["align"] = int(cfg.align)
        return want

    def _arm_run(self, cfg: DeepCaptureConfig | None, *, abort_running: bool,
                 timeout: float) -> DeepCaptureRun:
        """Write *cfg* (``None``: keep the register file's), then a fresh
        OWNER nonce, and read them back at one SEQ value, which must be the
        one that OWNER write made (so no other controller's OWNER can be
        taken for this one's, even an equal nonce); then ARM_IF at that
        value: the core launches only if nothing changed since, so the run
        has exactly the settings read.  The run is this session's once
        RUN_GEN is that SEQ + 1, RUN_OWNER the nonce and the capture side
        has taken it.  The scan chain is locked from the settings to the
        ARM's confirmation, where the transport can; an abort the ARM's
        failure calls for comes after the unlock."""
        _check_seconds("timeout", timeout)
        if cfg is not None:
            self.check_config(cfg)
        want = None if cfg is None else self._wanted(cfg)
        mask = 0xFFFF_FFFF
        with self._guard():
            self._check_open()
            # The abort's wait (up to seconds) runs before the chain is
            # locked; under the lock a run armed since is refused, not aborted.
            if abort_running:
                self._make_room(True, timeout)
            written: DeepCaptureRun | None = None   # its ARM_IF was written
            run: DeepCaptureRun | None = None
            try:
                with self._chain_locked():
                    self._make_room(False, timeout)
                    if cfg is not None:
                        self.configure(cfg)
                    for _ in range(_ARM_TRIES):
                        written = None
                        owner = secrets.randbits(32) or 1
                        before = self._rd(_ADDR_SEQ)
                        self._wr(_ADDR_OWNER, owner)
                        seq, (now, now_owner, st, gen0) = self._snapshot(
                            lambda: (self._read_settings(), self._rd(_ADDR_OWNER),
                                     self.status(), self._gen_now()),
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
                                f"another controller armed the recorder before this "
                                f"ARM (STATUS 0x{st:X}): nothing was armed")
                        if st & (_ST["cmd_pending"] | _ST["resetting"]):
                            self._settle(timeout)
                            continue
                        if (seq != (before + 1) & mask or seq == mask
                                or (seq + 1) & mask == gen0):
                            # Something besides this OWNER write came between,
                            # SEQ is about to wrap, or (after a wrap) this run
                            # would be named like the last, so its launch could
                            # not be seen: write OWNER again.
                            continue
                        written = DeepCaptureRun(
                            gen=(seq + 1) & mask, owner=owner, arm_time=time.monotonic(),
                            settings=dict(now), session=self._session)
                        self._wr(_ADDR_ARM_IF, seq)
                        self._answer("ARM", timeout)
                        # By run identity: other controllers' settings writes
                        # may go on now that the ARM is in.
                        st, gen, run_owner = self._ident()
                        if gen == gen0:
                            # No ARM launched since the look (this run's RUN_GEN
                            # differs from gen0): this one was refused.  cfg_err
                            # is the last ARM's, this one's or a later one's.
                            written = None
                            if st & (_ST["cfg_err"] | _ST["resetting"]):
                                raise DeepCaptureError(self._refusal("ARM", st))
                            continue   # SEQ moved after the look: look again
                        if gen != written.gen or run_owner != owner:
                            raise _ArmSettled(self._replaced_arm(gen, written))
                        run = replace(written, status=self._accepted(written, st))
                        break
                    else:
                        raise DeepCaptureError(
                            f"could not arm in {_ARM_TRIES} tries: the recorder kept "
                            "changing (another controller is using it): try again")
            except _ArmSettled:
                raise
            except Exception as exc:
                if written is None:
                    raise
                raise DeepCaptureError(f"{exc}; {self._abandon(run or written)}") from exc
            except BaseException as exc:  # Ctrl-C: don't leave the run going
                if written is not None:
                    _note(exc, self._abandon(run or written))
                raise
            self._run = run
            return run

    @staticmethod
    def _replaced_arm(gen: int, run: DeepCaptureRun) -> str:
        return (f"another controller armed the recorder right after this ARM "
                f"(RUN_GEN 0x{gen:08X}, not 0x{run.gen:08X}): this session's run, if "
                "it started, was replaced, so nothing of it is left running, and the "
                "ring may hold either run's samples")

    def _accepted(self, run: DeepCaptureRun, st: int) -> int:
        """After this session's ARM launched (RUN_GEN and RUN_OWNER name
        it): STATUS once the capture side is seen to have taken it (busy,
        or its end published; busy falls a moment before done).  The seam
        names a run before the capture side answers, so an ARM it refuses
        (a reset, or too few samples since one for the ALIGN delay) also
        shows RUN_GEN: raises :class:`_ArmSettled` for that."""
        deadline = time.monotonic() + 0.1
        reads = 0
        reset = False
        while True:
            # A reset wins: busy can outlive its start by a sample clock.
            reset = reset or bool(st & _ST["resetting"])
            if not reset and st & (_ST["busy"] | _ST["done"]):
                return st
            if reset or (reads >= _SEEN_READS and time.monotonic() >= deadline):
                if st & _ST["cmd_rejected"] and not reset:
                    raise _ArmSettled(
                        f"ARM refused by the capture side (STATUS 0x{st:X}): it has "
                        "not seen enough samples since a reset for the ALIGN delay; "
                        "nothing was armed")
                raise _ArmSettled(
                    f"the capture side was reset around this ARM (STATUS 0x{st:X}): "
                    "the run, if it started, is over, and may have written to the "
                    "ring before the reset")
            reads += 1
            st, gen, owner = self._ident()
            if gen != run.gen or owner != run.owner:
                raise _ArmSettled(self._replaced_arm(gen, run))

    def arm(self, *, abort_running: bool = False, timeout: float = 1.0) -> DeepCaptureRun:
        """Start a run with the settings in the register file (whoever
        wrote them); returns the run (:class:`DeepCaptureRun`).

        A run still in progress makes the core refuse ARM; with
        *abort_running* it is aborted (and waited for) first.  Raises
        :class:`DeepCaptureError` if the core refuses ARM, and
        :class:`ValueError` for a *timeout* that is not a finite number of
        seconds.
        """
        return self._arm_run(None, abort_running=abort_running, timeout=timeout)

    def _make_room(self, abort_running: bool, timeout: float = 1.0, *,
                   check_only: bool = False) -> None:
        """Before touching any setting: abort a run in progress if asked
        to, else refuse, so a refused ARM cannot leave that run with the
        settings meant for the next.  The abort names the run seen
        (ABORT_IF, written again while it is dropped), so it cannot end one
        started after that look.  With *check_only*, only the refusal."""
        self._settle(timeout)
        st, gen, owner = self._ident()
        if not st & _ST["busy"]:
            return
        if not abort_running:
            raise DeepCaptureError(
                f"a run is in progress (STATUS 0x{st:X}): abort it first "
                "(abort_running, or --abort-running)")
        if check_only:
            return
        seen = DeepCaptureRun(gen=gen, owner=owner, arm_time=0.0, session=self._session)
        try:
            # A run already ending (flushing its last samples) refuses ABORT
            # but ends by itself: the abort's budget covers that too.
            self._abort_if(seen, max(timeout, 1.0) + max(timeout, 5.0), check=False)
            end = self._wait_end(gen, max(timeout, 5.0))
        except _OtherRun:
            end = "replaced"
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

    def _trigger_if(self, run: DeepCaptureRun, deadline: float, *,
                    late_ok: bool = False) -> tuple[bool | None, int]:
        """TRIGGER_IF for *run*, judged by what the run does after it:
        ``(forced, STATUS)``, *forced* ``False`` if the run had triggered
        or ended before.  Each write is checked against the run first
        (:meth:`_held`), and against *deadline* (:func:`time.monotonic`),
        under the instance and transport locks, so none is written at or
        after it.  At the deadline, with *late_ok*: ``(None, STATUS)`` if
        none was written, ``(True, STATUS)`` if one was taken but its
        trigger not yet seen; else raises.  Raises
        :class:`DeepCaptureError` if the recorder holds another run, or
        *run* never triggers."""
        settled = _ST["triggered"] | _ST["done"]
        wrote = False
        st = self._held(run)
        if st & settled:
            return False, st
        # A hint only: any controller's command changes cmd_rejected, and a
        # TRIGGER_IF dropped while another command is in flight is refused.
        forced = False
        while True:
            # Under the instance and transport locks: no attach and no other
            # thread's transaction between the run's check, the deadline's
            # and the write.
            with self._guard():
                st = self._held(run)
                if st & settled:
                    # Ended untriggered (an overflow, another controller's
                    # abort): whatever was written did not trigger it.
                    return forced and bool(st & _ST["triggered"]), st
                if st & _ST["resetting"]:
                    raise DeepCaptureError(self._refusal("TRIGGER", st))
                if time.monotonic() >= deadline:
                    if late_ok and not wrote:
                        return None, st
                    # Written, but no trigger seen: a write lost on the way
                    # is never reported as a forced trigger.
                    if forced:
                        raise DeepCaptureError(
                            f"TRIGGER written and not refused, but the run did not "
                            f"trigger by the deadline (STATUS 0x{st:X}): it may have "
                            "been lost on the way")
                    raise DeepCaptureError(f"TRIGGER refused: the run did not "
                                           f"trigger (STATUS 0x{st:X})")
                now = st & _ST["busy"]
                if now:
                    self._wr(_ADDR_TRIGGER_IF, run.gen)
                    wrote = True
            if now:
                ans = self._answer("TRIGGER", max(0.0, deadline - time.monotonic()))
                forced = forced or not ans & _ST["cmd_rejected"]
            # else: busy fell a moment before done is published; wait for it
            for _ in range(_SEEN_READS):
                st = self._held(run)
                if st & settled:
                    return forced and bool(st & _ST["triggered"]), st
            time.sleep(max(0.0, min(0.002, deadline - time.monotonic())))

    def trigger(self, *, run: DeepCaptureRun | None = None, timeout: float = 1.0,
                any_run: bool = False) -> int:
        """Force the trigger on the next sample; returns STATUS.

        Acts on *run* (by default this session's last, :attr:`run`) only
        (TRIGGER_IF), and raises :class:`DeepCaptureError` if it has
        triggered or ended already, or the recorder holds another run.
        With *any_run*, or a session that armed nothing, a plain TRIGGER
        for whatever run is armed."""
        _check_seconds("timeout", timeout)
        target = self._target(run, any_run)
        if target is None:
            return self._command(CMD_TRIGGER, "TRIGGER", timeout)
        forced, st = self._trigger_if(target, time.monotonic() + timeout)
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
        armed, capture side in reset), or *timeout* seconds pass before the
        TRIGGER could be written (it is never written after them).
        """
        _check_seconds("timeout", timeout)
        target = run if run is not None else self._run
        deadline = time.monotonic() + timeout
        if target is not None:
            return bool(self._trigger_if(target, deadline)[0])
        forced = self._force_plain(deadline)
        if forced is None:
            raise DeepCaptureError(f"TRIGGER not written: {timeout} s passed first")
        return forced

    def _force_plain(self, deadline: float) -> bool | None:
        """A plain TRIGGER unless the run going has triggered or ended
        (``False``); ``None`` if *deadline* passed before it was written
        (checked under the transport lock, right before the write)."""
        settled = _ST["triggered"] | _ST["done"]
        with self._guard():
            if self.status() & settled:
                return False
            if time.monotonic() >= deadline:
                return None
            self._wr(_ADDR_CTRL, CMD_TRIGGER)
        st = self._answer("TRIGGER", max(0.0, deadline - time.monotonic()))
        if st & _ST["cmd_rejected"]:
            st = self.status()
            if st & settled and not st & _ST["resetting"]:
                return False
            raise DeepCaptureError(self._refusal("TRIGGER", st))
        return True

    def _abort_if(self, run: DeepCaptureRun, timeout: float, *, check: bool = True) -> int:
        """ABORT_IF for *run* until it shows aborted or ended; STATUS.
        Each write is checked against the run first (:meth:`_held`: its
        RUN_GEN, RUN_OWNER and this connection), under the instance and
        transport locks.  Raises :class:`DeepCaptureError` if the recorder
        holds another run or the run does not stop.  *check* is kept for
        callers; every write is checked."""
        deadline = time.monotonic() + timeout
        stopped = _ST["aborted"] | _ST["done"]
        del check   # every write is checked against the run (see below)
        while True:
            # As for TRIGGER_IF: the run's check and the write under the locks.
            with self._guard():
                st = self._held(run)
                if st & stopped:
                    return st
                if st & _ST["resetting"]:
                    raise DeepCaptureError(self._refusal("ABORT", st))
                if time.monotonic() >= deadline:
                    raise DeepCaptureError(f"ABORT refused: the run did not stop "
                                           f"(STATUS 0x{st:X})")
                now = st & _ST["busy"]
                if now:
                    self._wr(_ADDR_ABORT_IF, run.gen)
            if now:
                self._answer("ABORT", max(0.0, deadline - time.monotonic()))
            # else: busy fell a moment before done is published; wait for it
            for _ in range(_SEEN_READS):
                st = self._held(run)
                if st & stopped:
                    return st
            time.sleep(max(0.0, min(0.002, deadline - time.monotonic())))

    def abort(self, *, run: DeepCaptureRun | None = None, timeout: float = 1.0,
              any_run: bool = False) -> int:
        """End the run now; what it recorded is flushed to memory.  Returns
        STATUS.

        Acts on *run* (by default this session's last, :attr:`run`) only
        (ABORT_IF): a run that has ended already is left as it is.  With
        *any_run*, or a session that armed nothing, a plain ABORT for
        whatever run is going."""
        _check_seconds("timeout", timeout)
        target = self._target(run, any_run)
        if target is None:
            return self._command(CMD_ABORT, "ABORT", timeout)
        return self._abort_if(target, timeout)

    def wait_done(self, timeout: float = 10.0, poll_interval: float = 0.01) -> bool:
        """Wait for STATUS.done (of whatever run); ``False`` on timeout.
        Raises :class:`ValueError` for a delay that is not a finite number
        of seconds."""
        _check_seconds("timeout", timeout)
        _check_seconds("poll_interval", poll_interval)
        deadline = time.monotonic() + timeout
        while True:
            st = self.status()
            if st & _ST["done"]:
                return True
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset during the run")
            now = time.monotonic()
            if now >= deadline:
                return False
            time.sleep(max(0.0, min(poll_interval, deadline - now)))

    def _read_results(self) -> tuple[int, dict[str, int], int, int, int, int, int]:
        st = self.status()
        return (st, self._read_run(), self._rd64(_ADDR_END_IDX_LO),
                self._rd64(_ADDR_TRIG_IDX_LO), self._rd(_ADDR_BERR_COUNT),
                self._rd(_ADDR_BERR_FIRST), self._rd(_ADDR_RUN_COUNT))

    def _result(self, st: int, rs: dict[str, int], end: int, trig: int, berr: int,
                bfirst: int, count: int, run: DeepCaptureRun | None,
                session: int | None = None) -> DeepCaptureResult:
        session = self._session if session is None else session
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
            session=session,
        )
        res.first = res.end_idx
        mine = run if run is not None else self._run
        if (mine is not None and mine.session == session
                and mine.gen == rs["gen"] and mine.owner == rs["owner"]):
            res.armed_with = copy.deepcopy(mine.armed_with)
        return res

    def results(self, *, run: DeepCaptureRun | None = None) -> DeepCaptureResult:
        """Result registers of the last completed run (no samples), all
        read at one SEQ value.

        Raises :class:`DeepCaptureError` if no completed run is reported, or
        if *run* is given and the completed run is not that one (another
        controller re-armed the recorder since, or *run* was armed through
        an earlier connection).
        """
        with self._guard():
            if run is not None:
                self._own(run)
            session = self._session
            _, (st, rs, end, trig, berr, bfirst, count) = self._snapshot(
                self._read_results, "the run's results")
            if self._session != session:
                raise DeepCaptureError("the recorder was attached again while its "
                                       "results were read")
        if not st & _ST["done"]:
            raise DeepCaptureError(f"no completed run (STATUS 0x{st:X})")
        if run is not None and (rs["gen"] != run.gen or rs["owner"] != run.owner):
            raise DeepCaptureError(
                f"the recorder holds another run (RUN_GEN 0x{rs['gen']:08X}, RUN_OWNER "
                f"0x{rs['owner']:08X}; not 0x{run.gen:08X}, 0x{run.owner:08X}): it "
                "was re-armed since, and this run's results are gone")
        return self._result(st, rs, end, trig, berr, bfirst, count, run, session)

    def status_report(self) -> dict[str, Any]:
        """STATUS, the settings, the launched run's settings and (while
        STATUS.done) its results, all read at one SEQ value: ``status``,
        ``settings``, ``run`` and ``result`` (a :class:`DeepCaptureResult`
        without samples, or ``None``)."""
        _, (cfg, (st, rs, end, trig, berr, bfirst, count)) = self._snapshot(
            lambda: (self._read_settings(), self._read_results()), "the recorder's state")
        res = (self._result(st, rs, end, trig, berr, bfirst, count, None)
               if st & _ST["done"] else None)
        return {"status": st, "settings": cfg, "run": rs, "result": res}

    def check_unchanged(self, res: DeepCaptureResult) -> None:
        """After reading *res*'s samples: raise :class:`DeepCaptureError`
        unless the recorder still reports that same completed run (an ARM
        clears STATUS.done and names a new RUN_GEN and RUN_OWNER, so a run
        started meanwhile, which may have overwritten the ring, shows here,
        as does an attach since the results were read, and refuses while
        :meth:`connect` is attaching).  RUN_COUNT must not have moved
        either: no other run has ended since, even one that, after SEQ came
        all the way round, took this run's RUN_GEN."""
        self._check_open()
        if res.session != self._session:
            raise DeepCaptureError(
                "the recorder was attached again while the run was read back (maybe "
                "to a reloaded bitstream): the samples read may be another run's")
        gen0 = res.run.get("gen", -1)
        st, gen, owner, came_round = self._ident_of(gen0)
        if came_round:
            # Long after the run, SEQ may near its RUN_GEN again; then
            # RUN_COUNT (latched as each run ends) tells whether another run
            # of that name has ended since.  Read with STATUS and the run's
            # identity at one SEQ value: one state, so a reset and a later
            # namesake cannot be read half each.
            seq, (st, gen, owner, count) = self._snapshot(
                lambda: (self.status(), self._gen_now(), self._rd(_ADDR_RUN_OWNER),
                         self._rd(_ADDR_RUN_COUNT) & 0xFFFF), "the run's identity")
            came_round = gen == gen0 and (seq - gen0) & 0xFFFF_FFFF >= 1 << 31
        else:
            # Read after the identity: a run that ended before the identity
            # was read has stepped it by now.
            count = self._rd(_ADDR_RUN_COUNT) & 0xFFFF
        if (not st & _ST["done"] or gen != res.run.get("gen")
                or owner != res.run.get("owner")):
            raise DeepCaptureError(
                f"the recorder was re-armed or reset while the run was read back "
                f"(STATUS 0x{st:X}, RUN_GEN 0x{gen:08X}): the samples read may be "
                "another run's")
        if count != res.run_count:
            raise DeepCaptureError(
                f"another run has ended since this one (RUN_COUNT {res.run_count} -> "
                f"{count}) and, SEQ having come round, took its RUN_GEN: the "
                "samples read may be another run's")

    def run_state(self, run: DeepCaptureRun) -> str:
        """What became of *run*, for a message; never raises."""
        try:
            st, gen, owner, came_round = self._ident_of(run.gen)
        except Exception:
            return "the recorder's state is unknown"
        if run.session != self._session:
            return "it was armed through an earlier connection: its state is unknown"
        if came_round:
            return ("SEQ has come round towards its RUN_GEN, so it cannot be told "
                    "from a newer run of that name: its state is unknown")
        if gen != run.gen or owner != run.owner:
            return (f"the recorder holds another run now (RUN_GEN 0x{gen:08X}): "
                    "another controller re-armed it")
        if st & _ST["done"]:
            return f"it has ended since (STATUS 0x{st:X}; read it back as usual)"
        if st & _ST["busy"]:
            return (f"it is still going (STATUS 0x{st:X}; abort(), or fcapz "
                    "dcb-abort, ends it)")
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
        _check_seconds("poll_interval", poll_interval)
        run = run if run is not None else self._run
        if run is not None:
            self._held(run)
        start = run.arm_time if run is not None else time.monotonic()
        deadline = start + timeout
        force_at = None if force_trigger_after is None else start + force_trigger_after
        forced = None
        tried = False
        while True:
            st = self._held(run) if run is not None else self.status()
            if st & _ST["done"]:
                return True, forced
            if st & _ST["resetting"]:
                raise DeepCaptureError("the recorder was reset during the run")
            now = time.monotonic()
            if now >= deadline:
                return False, forced
            if force_at is not None and forced is None and not tried and now >= force_at:
                # No TRIGGER (_IF) at or after the deadline, checked right
                # before the write; None if it passed first.
                tried = True
                if run is not None:
                    forced = self._trigger_if(run, deadline, late_ok=True)[0]
                else:
                    forced = self._force_plain(deadline)
                continue
            nxt = deadline if force_at is None or tried else min(deadline, force_at)
            time.sleep(max(0.0, min(poll_interval, nxt - now)))

    # ---- Paired with an ELA -------------------------------------------
    def abandon(self, run: DeepCaptureRun) -> str:
        """End *run* after a failure that leaves nothing to trigger or read
        it (ABORT_IF: never another controller's run), unless it has
        ended; returns what became of it, for a message.  Never raises."""
        try:
            self._own(run)
        except DeepCaptureError as exc:
            return f"{exc}: nothing was aborted"
        with self._guard():
            return self._abandon(run)

    def _abandon(self, run: DeepCaptureRun | None) -> str:
        """After a failure once this session wrote ARM: end *run* (which
        nothing would trigger now) unless it has ended, never touching
        another controller's (ABORT_IF).  Returns what became of it, for
        the error message; never raises."""
        if run is None:
            return "no run was armed"
        try:
            self._settle()
            st, gen, owner = self._ident()
            if gen != run.gen or owner != run.owner:
                return (f"the recorder holds another run (RUN_GEN 0x{gen:08X}, not "
                        f"0x{run.gen:08X}): it was left alone, and this session's run, "
                        "if it started, is over")
            if st & _ST["done"]:
                return "the recorder's run has ended (read it back as usual)"
            if not st & _ST["busy"]:
                return "the recorder refused this session's ARM: no run to abort"
            try:
                st = self._abort_if(run, 1.0, check=False)
            except DeepCaptureError:
                st, gen, owner = self._ident()
                if gen != run.gen or owner != run.owner:
                    return ("the recorder's run ended and another controller "
                            "re-armed it: that run was left alone")
                if st & _ST["done"]:
                    return "the recorder's run has ended (read it back as usual)"
                raise
            end = self._wait_end(run.gen, 5.0)
            if end == "done" and not st & _ST["aborted"]:
                return ("the recorder's run ended by itself before the abort "
                        "(read it back as usual)")
            if end == "done":
                return ("the recorder's run was aborted (what it recorded "
                        "stays in the ring)")
            if end == "replaced" and st & _ST["aborted"]:
                return ("the recorder's run was aborted, and another controller "
                        "re-armed it since")
            if end == "replaced":
                return ("the recorder's run ended (by itself or aborted), and "
                        "another controller re-armed it since")
        except Exception:
            pass
        return ("the recorder's run may still be going: abort it "
                "(abort(any_run=True), or fcapz dcb-abort)")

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
        clients from the recorder's settings to its ARM's confirmation (not
        through the ring fill), and the run's RUN_GEN keeps other
        controllers' guarded commands (ABORT_IF, TRIGGER_IF) off it; a
        plain ABORT or TRIGGER, or another controller's *abort_running*,
        still ends or triggers whatever run is going.  Nothing keeps
        another controller off the ELA.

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
        # A recorder that ignores trigger_in until the ring is full would
        # drop an ELA trigger that came before: arm the ELA after the fill.
        wait_full = wait_full or cfg.wait_full
        from .capture_profile import capture_profile_from_config
        profile = capture_profile_from_config(ela_config)
        with self._guard():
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
                st = self._still_going(run)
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

    def _still_going(self, run: DeepCaptureRun) -> int:
        """After the ELA's arm: STATUS, once *run* is seen going or ended
        (busy falls a moment before done is published, so a run ending
        right then is read again).  Raises :class:`DeepCaptureError` for a
        capture reset (which keeps RUN_GEN but clears busy and done)."""
        deadline = time.monotonic() + 0.1
        reads = 0
        while True:
            st = self._held(run)
            if not st & _ST["resetting"] and st & (_ST["busy"] | _ST["done"]):
                return st
            reads += 1
            if st & _ST["resetting"] or (reads >= _SEEN_READS
                                         and time.monotonic() >= deadline):
                raise DeepCaptureError(
                    f"the recorder was reset while the ELA was armed (STATUS "
                    f"0x{st:X}): the run is over")

    def _ready_for_ela(self, run: DeepCaptureRun, wait_full: bool, deadline: float,
                       timeout: float) -> None:
        """Between the recorder's ARM and the ELA's: wait for the ring to
        fill if asked to (seen full before *deadline*), and check the run
        is still *run* and waiting for its trigger."""
        while True:
            st = self._held(run)
            t = time.monotonic()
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
        if end == "replaced":
            raise self._other_run(self._gen_now(), run)
        st = self._held(run)
        if end == "done" and not st & _ST["done"]:
            raise DeepCaptureError(
                f"the recorder was reset as the run ended (STATUS 0x{st:X}): its "
                "results are gone")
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

    # ---- fcapz_ela_deep ----------------------------------------------------
    def is_deep_ela(self) -> bool:
        """Whether the chain holds an ``fcapz_ela_deep`` (its ELA's
        COMPARE_CAPS has bit 24)."""
        with self._t.slot_scope(None, chain=self._chain):
            return bool(int(self._t.read_reg(0x00E0)) & ELA_CAPS_DEEP)

    def arm_embedded(self, cfg: DeepCaptureConfig, ela: Any, ela_config: Any, *,
                     abort_running: bool = False) -> DeepCaptureRun:
        """Arm an ``fcapz_ela_deep``: write *ela_config* (its trigger) to the
        ELA, then start the recorder's run with *cfg*; returns the run.

        The recorder owns the run: its ARM arms the ELA too, with the
        settings the ELA holds at that ARM, once the run can take a trigger
        (at once, or with ``cfg.wait_full`` once the ring is full), and
        only a trigger of the ELA that run armed reaches it.  ELA writes
        step the recorder's SEQ, so another controller's write to either
        core after the recorder's settings are read back refuses the ARM.
        The ELA settings are written before that point and are not read
        back: another controller's ELA write during this call, before the
        recorder's settings, goes unnoticed.  The wrapper drops writes to
        the ELA's CTRL, so nothing arms the ELA but the recorder.

        This controller must be built with ``reg_base=DEEP_ELA_REG_BASE``
        on the ELA's chain; *ela* is an attached
        :class:`~fcapz.analyzer.Analyzer` on that chain and *ela_config*
        a :class:`~fcapz.analyzer.CaptureConfig` for its 16-sample stub
        window (``depth=16``; ``pretrigger`` and ``posttrigger`` 0 are
        best: a pretrigger count delays the first trigger the ELA takes).
        The recorder marks the sample the ELA's trigger fired on (after
        ``trigger_delay``).  Raises :class:`DeepCaptureError` if the chain
        holds no ``fcapz_ela_deep``, if *cfg* ignores ``trigger_in``, if
        *ela_config* asks for ``startup_arm``, or if a run is in progress
        (unless *abort_running*).
        """
        if not cfg.trigger_in:
            raise DeepCaptureError("an ELA trigger needs trigger_in enabled")
        if getattr(ela_config, "startup_arm", False):
            raise DeepCaptureError("an fcapz_ela_deep arms its ELA only from the "
                                   "recorder: startup_arm does not apply")
        ela_chain = getattr(ela, "bscan_chain", None)
        if ela_chain is not None and int(ela_chain) != self._chain:
            raise DeepCaptureError(f"the ELA is on chain {ela_chain}, the "
                                   f"recorder on chain {self._chain}")
        self.check_config(cfg)
        from .capture_profile import capture_profile_from_config
        profile = capture_profile_from_config(ela_config)
        with self._guard():
            if self._reg_base != DEEP_ELA_REG_BASE or not self.is_deep_ela():
                raise DeepCaptureError(
                    f"no fcapz_ela_deep on {self._where()}: build the controller "
                    "with reg_base=DEEP_ELA_REG_BASE on the deep ELA's chain")
            self._make_room(abort_running, check_only=True)
            ela.configure(ela_config)   # validates before it writes
            run = self._arm_run(cfg, abort_running=abort_running, timeout=1.0)
            meta = {"chain": self._chain, "instance": getattr(ela, "instance", None),
                    "config": profile, "embedded": True}
            run = replace(run, armed_with={"ela": meta})
            if self._run is not None and self._run.gen == run.gen:
                self._run = run
            return run

    def capture_embedded(self, cfg: DeepCaptureConfig, ela: Any, ela_config: Any, *,
                         timeout: float = 10.0,
                         force_trigger_after: float | None = None,
                         abort_running: bool = False, **window: int
                         ) -> DeepCaptureResult:
        """:meth:`arm_embedded`, wait for the run to end, and read it back.

        *timeout* bounds the ring fill (with ``cfg.wait_full``) and the run
        together, from the ARM; *force_trigger_after* forces the trigger
        that many seconds after the ARM, as a fallback for a condition that
        never comes.  Raises :class:`TimeoutError` if the run does not end
        in time: the run is left going.  *window* goes to
        :meth:`read_result`.
        """
        self._check_waits(timeout, force_trigger_after)
        run = self.arm_embedded(cfg, ela, ela_config, abort_running=abort_running)
        ended, _ = self.wait_run(timeout, run=run,
                                 force_trigger_after=force_trigger_after)
        if not ended:
            raise TimeoutError(f"run did not end in {timeout} s "
                               f"(STATUS 0x{self.status():X}); {self.run_state(run)}")
        return self.read_result(run=run, **window)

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
