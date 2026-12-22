# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-side controller for the fcapz_eio JTAG Embedded I/O core.

Register map (USER3, same 49-bit DR protocol as ELA):
  0x0000  VERSION   (R)  {major[7:0], minor[7:0], core_id[15:0]="IO"=0x494F}
  0x0004  EIO_IN_W  (R)  input probe width
  0x0008  EIO_OUT_W (R)  output probe width
  0x0010  IN[0]     (R)  probe_in[31:0]   (synchronised to jtag_clk)
  0x0014  IN[1]     (R)  probe_in[63:32]
  ...
  0x0100  OUT[0]    (RW) probe_out[31:0]
  0x0104  OUT[1]    (RW) probe_out[63:32]
  ...

The VERSION register is the EIO core's identity.  ``connect()`` reads it
and raises ``RuntimeError`` if the low-16 magic does not equal 0x494F
('IO').  This rejects an unprogrammed FPGA, a wrong JTAG chain, or a
non-fcapz bitstream before any other EIO register is touched — the same
contract as ``Analyzer.probe()``.  The decoded major/minor are exposed
on the ``EioController`` instance as ``version_major`` /
``version_minor`` and should match ``fcapz.__version__``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from itertools import groupby

from .registers import ADDR_MGR_ACTIVE as _ADDR_MGR_ACTIVE
from .transport import SlotSelection, Transport, register_pipe_identity, two_agree

_log = logging.getLogger(__name__)

# What a probe raises where there is no EIO, or no such chain.
_SKIP = (OSError, RuntimeError, ValueError, NotImplementedError)

# ASCII "IO" packed into VERSION[15:0]; constant per-core, never zero on
# a valid bitstream.  Same encoding scheme as the ELA core's "LA" magic.
EIO_CORE_ID = 0x494F

_ADDR_VERSION  = 0x0000
_ADDR_IN_W     = 0x0004
_ADDR_OUT_W    = 0x0008
_ADDR_IN_BASE  = 0x0010
_ADDR_OUT_BASE = 0x0100


class EioController:
    """Read input probes and write output probes via JTAG USER3.

    When the EIO core is multiplexed onto another core's USER chain via
    :mod:`fcapz_regbus_mux` (e.g. ``EIO_EN=1`` on the ELA wrapper so ELA
    control and EIO share USER1), pass ``base_addr`` equal to the address
    offset the mux assigns to EIO — typically ``0x8000``.  Every register
    access gets ``base_addr`` OR'd in before hitting the transport, so
    the on-chip mux routes to the EIO core while the core still sees its
    own 0x0000-based address space.  With a nonzero ``base_addr``,
    :meth:`attach` also checks that ``base_addr + 1`` reads 0, as an EIO's
    does and a deep ELA's DATA window (which repeats the identity word
    there) does not.
    """

    def __init__(
        self,
        transport: Transport,
        chain: int | None = None,
        base_addr: int = 0,
        instance: int | None = None,
        *,
        manager: bool | None = None,
    ) -> None:
        self._t = transport
        self._chain = (1 if instance is not None else 3) if chain is None else int(chain)
        self._base_addr = int(base_addr) & 0xFFFF
        self._instance = None if instance is None else int(instance)
        self._manager = manager
        self.in_w: int = 0
        self.out_w: int = 0
        self.version_major: int = 0
        self.version_minor: int = 0
        self.core_id: int = 0

    @property
    def bscan_chain(self) -> int:
        """BSCANE2 USER chain index used for this core (default 3 = USER3)."""
        return self._chain

    @property
    def instance(self) -> int | None:
        """Managed core slot selected before accesses, or ``None`` for direct EIO."""
        return self._instance

    # ------------------------------------------------------------------
    def _select_chain(self) -> None:
        try:
            self._t.select_chain(self._chain)
        except NotImplementedError:
            if self._chain != 1:
                raise

    @contextmanager
    def _selected(self) -> Iterator[None]:
        """Hold the transport, on the EIO's chain, with every access in the
        body reaching the EIO's slot (see :meth:`Transport.slot_scope`)."""
        selection = None
        if self._instance is not None:
            selection = SlotSelection(self._chain, _ADDR_MGR_ACTIVE, self._instance)
        with self._t.slot_scope(selection, chain=self._chain):
            yield

    @contextmanager
    def _access(self) -> Iterator[None]:
        """:meth:`_selected`, checked: behind a core manager, raises
        :class:`~fcapz.transport.ManagerResetError` after the block if another
        controller's select, or a hub reset, sent some of it to another slot
        (see :meth:`Transport.held_manager_instance`): a read may have
        returned another core's value, and a write may have reached another
        core or been lost.  Nothing to check where the transport routes every
        access to the slot itself (:meth:`Transport.slot_routing_isolated`).
        """
        with self._selected():
            if self._instance is None:
                yield
                return
            with self._t.held_manager_instance(
                self._chain, _ADDR_MGR_ACTIVE, self._instance
            ):
                yield

    def _resolve_instance(self) -> None:
        """Bind a slot-less controller to its manager's first EIO slot.

        Without a slot every access reaches whichever slot the manager has
        active, which another session or tool may have moved to an ELA: EIO
        writes would then land in the ELA.  A chain without a manager keeps
        the direct, slot-less access.
        """
        if self._instance is not None:
            return
        from .analyzer import Analyzer, CoreManager  # analyzer imports nothing from here

        if self._manager is False:
            return
        probe = Analyzer(self._t, chain=self._chain, manager=self._manager)
        if (
            not probe.speaks_register_protocol(self._base_addr)
            or not probe._behind_manager()  # noqa: SLF001 - detection lives there
        ):
            return
        if self._base_addr:
            raise RuntimeError(
                f"chain {self._chain} has a core manager: select the EIO by "
                f"instance, not base_addr 0x{self._base_addr:04X}"
            )
        slot = CoreManager(self._t, chain=self._chain).first_slot(EIO_CORE_ID)
        if slot is None:
            raise RuntimeError(f"the core manager on chain {self._chain} has no EIO slot")
        self._instance = slot

    def connect(self) -> None:
        """Connect transport, verify EIO core identity, read parameters.

        Reads VERSION at 0x0000 and asserts that the low-16 magic equals
        ``EIO_CORE_ID`` (ASCII "IO" = 0x494F).  Raises ``RuntimeError``
        on mismatch with a remediation hint that covers the three common
        failure modes (wrong chain, wrong bitstream / unprogrammed FPGA,
        wrong core).  Decoded ``version_major`` / ``version_minor`` are
        cached on the instance for the caller; they should match
        ``fcapz.__version__``.
        """
        # XilinxHwServerTransport may run a 49-bit VERSION ready probe during
        # connect(), so select EIO's USER chain before opening the session.
        with self._t.transaction_lock():
            self._select_chain()
            self._t.connect()
            self._t.forget_manager_chains()
            self._resolve_instance()
            self._read_identity()

    def attach(self) -> None:
        """Use an already-connected transport (e.g. shared with the ELA analyzer).

        Selects the EIO USER chain, verifies identity, reads widths, then restores
        chain 1 (ELA / USER1) before returning. Does not call :meth:`Transport.connect`
        or :meth:`Transport.close`.
        """
        with self._t.transaction_lock(), _ChainOne(self._t, NotImplementedError):
            self._resolve_instance()
            self._read_identity()

    def _read_identity(self) -> None:
        """Check VERSION and read the probe widths, as one access."""
        with self._access():
            version = int(self._t.read_reg(self._abs(_ADDR_VERSION)))
            if self._base_addr:
                # Each address read here may be in an ELA's DATA window (see
                # below).  With a slow sample clock, a v0.3.0 core answers the
                # first window read of an address with the word of the read
                # before it, so read each twice and keep the second.
                version = int(self._t.read_reg(self._abs(_ADDR_VERSION)))
            core_id = version & 0xFFFF
            if core_id != EIO_CORE_ID:
                raise RuntimeError(
                    f"EIO core identity check failed at VERSION[15:0]: "
                    f"expected 0x{EIO_CORE_ID:04X} ('IO'), got 0x{core_id:04X}. "
                    f"Wrong JTAG chain, wrong bitstream, or core not loaded?"
                )
            if self._base_addr and not getattr(self._t, "standalone_core", False):
                # Behind a register core, base_addr may be a deep ELA's DATA
                # window, where captured samples can read as this identity.
                # The window decodes (addr - 0x0100) / 4, so base_addr + 1
                # repeats that word; an EIO decodes whole addresses and reads
                # 0 there.  A read, so nothing is left changed.
                self._t.read_reg(self._abs(_ADDR_VERSION + 1))
                after = int(self._t.read_reg(self._abs(_ADDR_VERSION + 1)))
                if after != 0:
                    raise RuntimeError(
                        f"no EIO at base_addr 0x{self._base_addr:04X}: "
                        f"0x{self._base_addr + 1:04X} reads 0x{after:08X} "
                        f"where an EIO reads 0 (an ELA's DATA window?)"
                    )
            version_major = (version >> 24) & 0xFF
            version_minor = (version >> 16) & 0xFF
            in_w = self._t.read_reg(self._abs(_ADDR_IN_W))
            out_w = self._t.read_reg(self._abs(_ADDR_OUT_W))
        self.version_major = version_major
        self.version_minor = version_minor
        self.core_id = core_id
        self.in_w = in_w
        self.out_w = out_w

    def _abs(self, offset: int) -> int:
        """Prepend ``base_addr`` so the on-chip regbus mux routes to EIO."""
        return (self._base_addr | offset) & 0xFFFF

    def close(self) -> None:
        """Close the JTAG transport."""
        self._t.close()

    # ------------------------------------------------------------------
    def read_inputs(self) -> int:
        """Return current probe_in value as a single integer (LSB = bit 0)."""
        with self._access():
            words = (self.in_w + 31) // 32
            value = 0
            for i in range(words):
                word = self._t.read_reg(self._abs(_ADDR_IN_BASE + i * 4))
                value |= word << (i * 32)
        mask = (1 << self.in_w) - 1
        return value & mask

    def write_outputs(self, value: int) -> None:
        """Write probe_out as a single integer (LSB = bit 0)."""
        with self._access():
            mask = (1 << self.out_w) - 1
            value = value & mask
            words = (self.out_w + 31) // 32
            for i in range(words):
                word = (value >> (i * 32)) & 0xFFFF_FFFF
                self._t.write_reg(self._abs(_ADDR_OUT_BASE + i * 4), word)

    def read_outputs(self) -> int:
        """Read back the currently programmed probe_out value.

        Returns the full OUT_W-bit value that was last written to the output
        registers via write_outputs() or set_bit().  Reads live hardware
        registers rather than a local cache, so the value reflects any
        external reset or JTAG-level reset that may have cleared the outputs.

        Returns:
            Current output register value as an unsigned integer, zero-padded
            to OUT_W bits (bits above OUT_W are masked off).
        """
        with self._access():
            words = (self.out_w + 31) // 32
            value = 0
            for i in range(words):
                word = self._t.read_reg(self._abs(_ADDR_OUT_BASE + i * 4))
                value |= word << (i * 32)
        mask = (1 << self.out_w) - 1
        return value & mask

    # ------------------------------------------------------------------
    def set_bit(self, bit: int, level: int) -> None:
        """Set or clear a single output bit without disturbing other bits.

        Performs a read-modify-write: reads the current output register,
        updates the requested bit, and writes the result back.  This is not
        atomic — concurrent accesses from another host session can race.

        Args:
            bit:   Bit index to modify (0 = LSB).  Must be in [0, OUT_W).
            level: 1 to set the bit, 0 to clear it.  Any non-zero value sets.

        Raises:
            ValueError: If *bit* is outside [0, OUT_W).
        """
        if not (0 <= bit < self.out_w):
            raise ValueError(f"bit {bit} out of range (OUT_W={self.out_w})")
        with self._t.transaction_lock():
            current = self.read_outputs()
            if level:
                current |= (1 << bit)
            else:
                current &= ~(1 << bit)
            self.write_outputs(current)

    def get_bit(self, bit: int) -> int:
        """Read a single input bit from probe_in.

        Args:
            bit: Bit index to read (0 = LSB).  Must be in [0, IN_W).

        Returns:
            0 or 1.

        Raises:
            ValueError: If *bit* is outside [0, IN_W).
        """
        if not (0 <= bit < self.in_w):
            raise ValueError(f"bit {bit} out of range (IN_W={self.in_w})")
        with self._t.transaction_lock():
            return (self.read_inputs() >> bit) & 1

    # ------------------------------------------------------------------
    def __repr__(self) -> str:
        return f"EioController(in_w={self.in_w}, out_w={self.out_w})"


# Transports without an IR table address Intel virtual-JTAG instances. The
# fcapz Intel wrappers put the ELA/EIO on 1-3 and the EJTAG bridges on 4
# (AXI) and 5 (UART), whose different DR protocol must not see stray scans.
_INSTANCE_SCAN = (1, 2, 3)


def default_eio_chains(transport: Transport) -> list[int]:
    """The chains to probe for an EIO when the caller names none: the
    transport's IR-table chains, else the Intel wrappers' ELA/EIO instances."""
    table = getattr(transport, "ir_table", None)
    return sorted(table) if table else list(_INSTANCE_SCAN)


def discover_eio(
    transport: Transport,
    *,
    chains: Iterable[int] = (1,),
    bases: Iterable[int] = (0x0000, 0x8000),
    instances: Iterable[int] | None = None,
) -> EioController | None:
    """Find and attach the EIO core by probing candidate JTAG locations.

    The host should not need to know which USER chain or mux offset a core
    sits behind.  This tries, in order: core-manager slots (``instances`` on
    chain 1), then every ``chains`` x ``bases`` combination, attaching the
    first location whose identity register reads the EIO magic (``0x494F``).
    A chain with a core manager binds to its first EIO slot, so the returned
    controller always carries its slot (:attr:`EioController.instance`).

    Non-matches (wrong chain, ELA magic, unprogrammed FPGA) are skipped.  The
    transport is held for the whole search; afterwards chain 1 is selected and
    each core manager is back on the slot it had active, or a warning is logged
    if it refuses (the returned controller selects its own slot for each
    access).  Called inside a :meth:`~fcapz.transport.Transport.slot_scope`
    whose own slot or chain does not come back, it raises: the caller's next
    access would reach another core.  The transport's ``unprobeable_chains``
    are skipped, even when named in *chains*.
    A base other than ``0x0000`` is read only on a chain whose
    ``0x0000`` answered as an fcapz register core: on an EJTAG-AXI bridge a
    read of ``0x8000`` is an AXI read command (see
    :func:`~fcapz.transport.register_pipe_identity`).  There, captured
    samples in a deep ELA's DATA window that read as the EIO identity are
    skipped (see :class:`EioController`).  Returns the attached controller,
    or ``None`` if no EIO core responds anywhere.
    """
    blocked = getattr(transport, "unprobeable_chains", ())
    bases = tuple(int(b) for b in bases)
    # (chain, base_addr, instance)
    candidates: list[tuple[int, int, int | None]] = [
        (1, 0, int(i)) for i in instances or ()
    ]
    candidates.extend((int(c), b, None) for c in chains for b in bases)
    # Unselected, and one lock for the sweep: no other thread sees the chain or
    # the slot moved, and a caller's slot does not prefix these probes.
    with transport.slot_scope(None):
        return _search_eio(
            transport, [c for c in dict.fromkeys(candidates) if c[0] not in blocked]
        )


def _search_eio(
    transport: Transport, candidates: list[tuple[int, int, int | None]]
) -> EioController | None:
    """:func:`discover_eio` over *candidates*, with the transport held."""
    # Each step runs even if another is interrupted; chain 1 comes last.
    with ExitStack() as leave:
        leave.push(_ChainOne(transport, NotImplementedError, ValueError))
        for chain, group in groupby(candidates, key=lambda c: c[0]):
            # Put back before the next chain is searched: a select another
            # session makes here meanwhile must not be undone at the end.
            with ExitStack() as restore:
                eio = _search_chain(transport, chain, [c[1:] for c in group], restore)
            if eio is not None:
                return eio
    return None


def _search_chain(
    transport: Transport,
    chain: int,
    candidates: list[tuple[int, int | None]],
    restore: ExitStack,
) -> EioController | None:
    """The first EIO among the ``(base_addr, instance)`` *candidates* on *chain*.

    *restore* gets the step that puts a manager's slot back."""
    from .analyzer import CoreManager  # analyzer imports nothing from here

    asked = False
    managed: bool | None = None
    for base_addr, instance in candidates:
        try:
            if not asked:
                # Kept only once complete: after an error the next candidate
                # asks again.
                managed = _chain_has_manager(transport, chain)
                if managed is not None:
                    # Before any probe can select a slot, and without a
                    # manager too: a probe may find one missed here.
                    writes = transport.manager_select_writes(chain)
                    active = _active_slot(transport, chain)
                    if managed and active is None:
                        raise RuntimeError(f"chain {chain}: no steady active slot")
                    restore.callback(_put_back_slot, transport, chain, active, writes)
                asked = True
            if managed is None:
                return None
            if transport.manager_chain_known(chain):
                managed = True  # an earlier candidate's probe found it
            if managed and instance is None:
                # Bound here, not by attach(), which would take the chain
                # for a standalone EIO if its own detection misread.
                if base_addr:
                    continue
                instance = CoreManager(transport, chain=chain).first_slot(EIO_CORE_ID)
                if instance is None:
                    continue
            eio = EioController(
                transport, chain=chain, base_addr=base_addr, instance=instance
            )
            eio.attach()
            if managed and not transport.manager_chain_known(chain):
                continue  # the transport misread the manager: no slot is selected
        except _SKIP:
            continue
        return eio
    return None


def _chain_has_manager(transport: Transport, chain: int) -> bool | None:
    """Whether *chain* has a core manager; ``None`` if no register core answers.

    Each answer needs two reads that agree.  Until VERSION has, only ``0x0000``
    is read: on an EJTAG-AXI bridge a higher address can be a command."""
    from .analyzer import Analyzer  # analyzer imports nothing from here

    if transport.manager_chain_known(chain):
        return True
    if not two_agree(lambda: register_pipe_identity(transport, chain) is not None):
        return None
    # A new Analyzer each time: it remembers its answer.
    return two_agree(lambda: Analyzer(transport, chain=chain)._behind_manager())  # noqa: SLF001


def _active_slot(transport: Transport, chain: int) -> int | None:
    """``MGR_ACTIVE`` on *chain*, once two of up to three reads agree on it,
    else ``None``: a slot put back from one bad read would be the wrong one."""
    seen: list[int] = []
    with transport.slot_scope(None, chain=chain):
        for _ in range(3):
            try:
                value = int(transport.read_reg_stable(_ADDR_MGR_ACTIVE))
            except _SKIP:
                continue
            if value in seen:
                return value
            seen.append(value)
    return None


def _put_back_slot(
    transport: Transport, chain: int, active: int | None, writes: int
) -> None:
    """Select *active* again on *chain* if this transport wrote the slot since
    its write count was *writes*; otherwise any move is another session's.

    A failure is only logged: it must not lose the EIO that was found."""
    if transport.manager_select_writes(chain) == writes:
        return
    if active is None:
        _log.warning("EIO discovery moved chain %d off a slot it could not read", chain)
        return
    try:
        with transport.slot_scope(None, chain=chain):
            # Skipped only if two reads say the slot never moved.
            try:
                moved = any(
                    int(transport.read_reg(_ADDR_MGR_ACTIVE)) != active for _ in range(2)
                )
            except _SKIP:
                moved = True
            if moved:
                transport.invalidate_manager_instance_cache()
                transport.select_manager_instance_cached(chain, _ADDR_MGR_ACTIVE, active)
    except _SKIP as exc:
        transport.invalidate_manager_instance_cache()
        _log.warning(
            "EIO discovery could not put chain %d back on slot %d: %s", chain, active, exc
        )


class _ChainOne:
    """Selects chain 1 on exit, ignoring *ignored* errors.  An exception on its
    way out, such as an interrupt, wins over a failed select."""

    def __init__(self, transport: Transport, *ignored: type[Exception]) -> None:
        self._transport = transport
        self._ignored = ignored

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._transport.select_chain(1)
        except Exception as error:
            if exc_type is None and not isinstance(error, self._ignored):
                raise
