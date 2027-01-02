# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Scoreboard test of the portable async FIFO, Verilog and VHDL.

The FIFO is checked against a reference kept here, not against another
copy of itself: every word carries its sequence number, and the test
records when each one was written and read.  It runs random traffic at
several clock ratios, stops either clock in the middle of it, and resets
either side alone or both, then checks that:

  * words come out in order, unchanged, and never twice;
  * a word is dropped only by a reset that came after it was written, or
    by a read reset whose release had no read clock edge since;
  * a reset really flushes: a word written well before it is not read
    well after it;
  * every word written after the last reset comes out;
  * full / empty and both counts agree with the reference, and a side
    busy with a reset reads full (wr_count = DEPTH) or empty;
  * the RAM is never read at an entry the writer had not written two
    read clock edges before, the margin of the two synchronizer flops (the
    simulator's RAM would hide a read that comes too early).
"""

import os
import random

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb.utils import get_sim_time


def _now():
    return get_sim_time(unit="ps")


class Clock:
    """A clock whose period can change and which can stop (low)."""

    def __init__(self, sig, period_ps):
        self.sig = sig
        self.history = []       # (time, period) at each change
        self.period = period_ps
        self.run = True

    @property
    def period(self):
        return self._period

    @period.setter
    def period(self, value):
        self._period = value
        self.history.append((_now(), value))

    def slowest(self, t0, t1):
        """The longest period in effect at any time from t0 to t1."""
        before = [p for t, p in self.history if t <= t0]
        during = [p for t, p in self.history if t0 < t <= t1]
        return max(before[-1:] + during)

    async def drive(self):
        self.sig.value = 0
        while True:
            if not self.run:
                await Timer(1000, unit="ps")
                continue
            period = self.period
            self.sig.value = 1
            await Timer(period // 2, unit="ps")
            self.sig.value = 0
            await Timer(period - period // 2, unit="ps")


def _probe(dut, name):
    for block in ("gen_behavioral", "g_behavioral"):
        try:
            return getattr(getattr(dut, block), name)
        except AttributeError:
            continue
    return None


class Bench:
    def __init__(self, dut, seed, clocks=None):
        self.dut = dut
        self.rng = random.Random(seed)
        self.data_w = len(dut.wr_data)
        self.aw = len(dut.wr_count) - 1
        self.depth = 1 << self.aw
        self.mask = (1 << self.data_w) - 1
        self.wclk, self.rclk = clocks or (Clock(dut.wr_clk, 10_000),
                                          Clock(dut.rd_clk, 14_000))

        self.writes = []         # (data, time) per sequence number - 1
        self.delivered = []      # (seq, time)
        self.last_seq = 0
        self.resets = []         # dicts: kind, assert_t, release_t, periods, check
        self.errors = []

        self.p_write = 0.5
        self.p_read = 0.5
        self.writing = True
        self.reading = True
        self.counts_exact = True  # no reset so far: no word was dropped
        self.wr_rst_left = 0
        self.rd_rst_left = 0
        self.wr_rst_rec = None
        self.rd_rst_rec = None

        self.issue = _probe(dut, "rd_issue")
        self.fetch = _probe(dut, "fetch_bin")
        self.snap = _probe(dut, "rd_snap")
        self.head = _probe(dut, "head_valid")
        self.next_fetch = 0      # sequence index (0-based) of the next RAM read
        self.ram_reads = 0
        self.rd_edges = [-1, -1, -1]
        if os.environ.get("FCAPZ_FIFO_PROBE", "1") == "1":
            assert None not in (self.issue, self.fetch, self.snap, self.head), \
                "rd_issue / fetch_bin / rd_snap / head_valid not found in the FIFO"
        # The FIFO need not start at pointer 0 (see async_fifo_random_powerup).
        self.fetch_base = int(self.fetch.value) if self.fetch is not None else 0

    def error(self, msg):
        if len(self.errors) < 20:
            self.dut._log.error(msg)
        self.errors.append(msg)

    def word(self, seq):
        tag = (seq * 0x9E37) & 0xFF
        return ((seq << 8) | tag) & self.mask

    def seq_of(self, data):
        return data >> 8

    def clocks_running(self):
        return self.wclk.run and self.rclk.run

    # ---- Write domain -----------------------------------------------
    async def writer(self):
        dut = self.dut
        while True:
            await FallingEdge(dut.wr_clk)
            asserting = False
            if self.wr_rst_left > 0:
                if int(dut.wr_rst.value) == 0:
                    asserting = True
                    self.wr_rst_rec = {
                        "kind": "wr", "assert_t": _now(),
                        "wr": self.wclk.period, "rd": self.rclk.period,
                        "check": self.clocks_running(),
                    }
                self.wr_rst_left -= 1
            elif int(dut.wr_rst.value):
                dut.wr_rst.value = 0
                self.wr_rst_rec["release_t"] = _now()
                self.wr_rst_rec["check"] &= self.clocks_running()
                self.resets.append(self.wr_rst_rec)
                self.wr_rst_rec = None

            full = int(dut.wr_full.value)
            busy = int(dut.wr_rst_busy.value)
            count = int(dut.wr_count.value)
            if count > self.depth:
                self.error(f"wr_count {count} above DEPTH")
            if busy and not full:
                self.error("wr_rst_busy without wr_full")
            if busy and count != self.depth:
                self.error(f"wr_count {count} while wr_rst_busy, expected DEPTH")
            if self.counts_exact:
                occ = len(self.writes) - len(self.delivered)
                if count < occ:
                    self.error(f"wr_count {count} below the {occ} words in the FIFO")
                if occ >= self.depth and not full:
                    self.error(f"wr_full low with {occ} words in the FIFO")

            if asserting:
                dut.wr_rst.value = 1
            want = (self.writing and not asserting and not int(dut.wr_rst.value)
                    and self.rng.random() < self.p_write)
            seq = len(self.writes) + 1
            dut.wr_data.value = self.word(seq) if want else self.rng.getrandbits(self.data_w)
            dut.wr_en.value = int(want)
            await RisingEdge(dut.wr_clk)
            if want and not full:
                self.writes.append((self.word(seq), _now()))

    # ---- Read domain ------------------------------------------------
    async def reader(self):
        dut = self.dut
        while True:
            await FallingEdge(dut.rd_clk)
            asserting = False
            if self.rd_rst_left > 0:
                if int(dut.rd_rst.value) == 0:
                    asserting = True
                    self.rd_rst_rec = {
                        "kind": "rd", "assert_t": _now(),
                        "wr": self.wclk.period, "rd": self.rclk.period,
                        "check": self.clocks_running(),
                    }
                self.rd_rst_left -= 1
            elif int(dut.rd_rst.value):
                dut.rd_rst.value = 0
                self.rd_rst_rec["release_t"] = _now()
                self.rd_rst_rec["check"] &= self.clocks_running()
                self.resets.append(self.rd_rst_rec)
                self.rd_rst_rec = None

            empty = int(dut.rd_empty.value)
            busy = int(dut.rd_rst_busy.value)
            count = int(dut.rd_count.value)
            data = int(dut.rd_data.value) if not empty else None
            if busy and not empty:
                self.error("rd_rst_busy without rd_empty")
            if empty and count:
                self.error(f"rd_count {count} while empty")
            if not empty:
                occ = len(self.writes) - len(self.delivered)
                if count < 1 or count > self.depth:
                    self.error(f"rd_count {count} while not empty")
                if self.counts_exact and count > occ:
                    self.error(f"rd_count {count} above the {occ} words in the FIFO")
                if self.counts_exact and self.seq_of(data) != self.last_seq + 1:
                    self.error(f"head is word {self.seq_of(data)}, expected {self.last_seq + 1}")

            if asserting:
                dut.rd_rst.value = 1
            want = (self.reading and not asserting and not int(dut.rd_rst.value)
                    and self.rng.random() < self.p_read)
            dut.rd_en.value = int(want)

            issue = None
            rewind = 0
            if self.issue is not None:
                await Timer(1, unit="ps")
                issue = int(self.issue.value)
                if int(self.snap.value):
                    # rd_snap: the reader drops its head and refetches it.
                    rewind = int(self.head.value)
                    if issue:
                        self.error("RAM read while rd_snap is set")
                if issue:
                    fetch = int(self.fetch.value)
                    want_fetch = (self.fetch_base + self.next_fetch) % (2 << self.aw)
                    if fetch != want_fetch:
                        self.error(f"fetch_bin {fetch}, expected {want_fetch}")

            await RisingEdge(dut.rd_clk)
            now = _now()
            self.rd_edges = (self.rd_edges + [now])[-3:]
            self.next_fetch -= rewind
            if issue:
                pos = self.next_fetch
                self.next_fetch += 1
                self.ram_reads += 1
                # The write pointer crosses through two flops, so a RAM
                # read at read edge N may use only an entry written before
                # read edge N-2.
                wt = self.writes[pos][1] if pos < len(self.writes) else None
                if wt is None or wt >= self.rd_edges[0]:
                    self.error(f"RAM read of entry {pos} at {now} ps (written at {wt} ps), "
                               "not written two read clock edges before")
            if want and not empty:
                self.pop(data, now)

    def pop(self, data, now):
        seq = self.seq_of(data)
        if seq < 1 or seq > len(self.writes):
            self.error(f"read word {data:#x}, never written")
            return
        if data != self.writes[seq - 1][0]:
            self.error(f"word {seq} read as {data:#x}, written {self.writes[seq - 1][0]:#x}")
        if seq <= self.last_seq:
            self.error(f"word {seq} read after word {self.last_seq}")
            return
        self.delivered.append((seq, now))
        self.last_seq = seq

    # ---- Traffic control --------------------------------------------
    def shuffle_rates(self):
        self.p_write = self.rng.choice((0.1, 0.5, 0.9, 1.0))
        self.p_read = self.rng.choice((0.1, 0.5, 0.9, 1.0))

    async def traffic(self, duration_ps, step_ps=None):
        step = step_ps or 40 * max(self.wclk.period, self.rclk.period)
        end = _now() + duration_ps
        while _now() < end:
            self.shuffle_rates()
            await Timer(min(step, max(end - _now(), 1)), unit="ps")

    async def settle(self, cycles=40):
        await Timer(cycles * max(self.wclk.period, self.rclk.period), unit="ps")

    async def drain_all(self):
        """Stop writing, read everything, and wait until nothing is left."""
        self.writing = False
        self.reading = True
        self.p_read = 1.0
        await self.settle(2 * self.depth + 40)
        self.writing = True

    # ---- Final checks -----------------------------------------------
    def check_history(self, final):
        delivered = {seq: t for seq, t in self.delivered}
        order = [seq for seq, _ in self.delivered]
        nxt = {}
        for a, b in zip(order, order[1:]):
            for s in range(a + 1, b):
                nxt[s] = delivered[b]
        first = order[0] if order else len(self.writes) + 1
        for s in range(1, first):
            nxt[s] = delivered[first] if order else float("inf")
        if final:
            for s in range(order[-1] + 1 if order else 1, len(self.writes) + 1):
                nxt[s] = float("inf")

        for s, t_next in sorted(nxt.items()):
            w = self.writes[s - 1][1]
            # rd_rst drops the words written before the first read edge
            # after its release (drain_to is the write pointer as of that
            # edge); wr_rst keeps the writer busy, so it drops only words
            # written before it.
            def drops(r):
                window = 0 if r["kind"] == "wr" else \
                    self.rclk.slowest(r["assert_t"], r["release_t"] + r["rd"])
                return w <= r["release_t"] + window and t_next > r["assert_t"]

            if not any(drops(r) for r in self.resets):
                self.error(f"word {s} (written at {w} ps) lost with no reset to drop it")

        for r in self.resets:
            if not r["check"]:
                continue
            # The bound is in clock periods: use the slowest period in
            # effect from the reset to the end of the bound (the test
            # changes the clock ratio between phases).
            wp, rp = r["wr"], r["rd"]
            for _ in range(3):
                end = r["release_t"] + 4 * wp + 4 * rp
                wp = self.wclk.slowest(r["assert_t"], end)
                rp = self.rclk.slowest(r["assert_t"], end)
            for seq, d in self.delivered:
                w = self.writes[seq - 1][1]
                if r["kind"] == "rd":
                    stale = w < r["release_t"] - (3 * rp + wp) and d > r["assert_t"]
                else:
                    # flush_req rises on the third write edge after release
                    stale = w < r["assert_t"] and d > r["release_t"] + 4 * wp + 4 * rp
                if stale:
                    self.error(f"word {seq} (written {w} ps, read {d} ps) survived "
                               f"the {r['kind']}_rst at {r['assert_t']}-{r['release_t']} ps "
                               f"(wr_clk {wp} ps, rd_clk {rp} ps)")

    def finish(self):
        self.check_history(final=True)
        dut = self.dut
        if not int(dut.rd_empty.value) or int(dut.wr_count.value):
            self.error("FIFO not empty at the end")
        if int(dut.wr_rst_busy.value) or int(dut.rd_rst_busy.value):
            self.error("reset busy at the end")
        self.dut._log.info(
            f"DEPTH={self.depth}: {len(self.writes)} written, {len(self.delivered)} read, "
            f"{len(self.resets)} resets, {self.ram_reads} RAM reads")
        assert not self.errors, f"{len(self.errors)} errors, first: {self.errors[0]}"


RATIOS = ((10_000, 10_000), (10_000, 37_000), (37_000, 10_000),
          (7_000, 100_000), (100_000, 7_000), (13_000, 17_000))


@cocotb.test()
async def async_fifo_scoreboard(dut):
    seed = int(os.environ.get("FCAPZ_FIFO_SEED", "20270101"))
    tb = Bench(dut, seed)
    dut._log.info(f"seed {seed}")
    dut.wr_rst.value = 0
    dut.rd_rst.value = 0
    dut.wr_en.value = 0
    dut.rd_en.value = 0
    dut.wr_data.value = 0
    cocotb.start_soon(tb.wclk.drive())
    cocotb.start_soon(tb.rclk.drive())
    # Registers start at their initial values: no reset needed to begin.
    cocotb.start_soon(tb.writer())
    cocotb.start_soon(tb.reader())

    # 1. Random traffic at several clock ratios, no reset.
    for wp, rp in RATIOS:
        tb.wclk.period, tb.rclk.period = wp, rp
        await tb.traffic(150 * max(wp, rp))
    await tb.drain_all()

    # 2. Stop either clock, then both, in the middle of traffic.
    tb.wclk.period, tb.rclk.period = 10_000, 23_000
    for stop in ("wr", "rd", "both"):
        tb.p_write, tb.p_read = 0.9, 0.9
        await tb.settle(10)
        if stop in ("wr", "both"):
            tb.wclk.run = False
        if stop in ("rd", "both"):
            tb.rclk.run = False
        await Timer(3_000_000, unit="ps")
        tb.wclk.run = tb.rclk.run = True
        await tb.traffic(60 * 23_000)
    await tb.drain_all()
    tb.check_history(final=False)

    # 3. Resets with both clocks running: one side, the other, both.
    tb.counts_exact = False
    for i in range(36):
        wp, rp = RATIOS[i % len(RATIOS)]
        tb.wclk.period, tb.rclk.period = wp, rp
        tb.shuffle_rates()
        await Timer(tb.rng.randint(5, 60) * max(wp, rp), unit="ps")
        kind = ("wr", "rd", "both", "stagger")[i % 4]
        cycles = tb.rng.randint(1, 4)
        if kind in ("wr", "both"):
            tb.wr_rst_left = cycles
        if kind in ("rd", "both"):
            tb.rd_rst_left = cycles
        if kind == "stagger":
            tb.rd_rst_left = cycles
            await Timer(2 * rp, unit="ps")
            tb.wr_rst_left = cycles
        await Timer(tb.rng.randint(5, 40) * max(wp, rp), unit="ps")
    await tb.drain_all()

    # 4. A reset while the other side's clock is stopped.
    tb.wclk.period, tb.rclk.period = 10_000, 31_000
    # 4a. wr_rst, FIFO not empty, rd_clk stopped: the writer waits.
    tb.p_write, tb.reading = 1.0, False
    await tb.settle(10)
    tb.rclk.run = False
    tb.wr_rst_left = 2
    await Timer(1_000_000, unit="ps")
    if not int(dut.wr_rst_busy.value):
        tb.error("wr_rst with words in the FIFO and rd_clk stopped finished early")
    tb.rclk.run = True
    tb.reading = True
    await tb.drain_all()
    # 4b. wr_rst, FIFO empty, rd_clk stopped: done at once.
    tb.rclk.run = False
    tb.wr_rst_left = 2
    await Timer(200_000, unit="ps")
    if int(dut.wr_rst_busy.value):
        tb.error("wr_rst on an empty FIFO waited for rd_clk")
    tb.p_write = 1.0
    await Timer(200_000, unit="ps")
    tb.rclk.run = True
    await tb.drain_all()
    # 4c. rd_rst with wr_clk stopped: the reader drains on its own.
    tb.p_write, tb.reading = 1.0, False
    await tb.settle(10)
    tb.wclk.run = False
    await Timer(50_000, unit="ps")
    tb.rd_rst_left = 2
    await Timer(40 * 31_000 + tb.depth * 31_000, unit="ps")
    if int(dut.rd_rst_busy.value):
        tb.error("rd_rst with wr_clk stopped did not finish")
    tb.wclk.run = True
    tb.reading = True
    await tb.drain_all()

    # 5. Quiet end: everything written after the last reset came out.
    await tb.traffic(100 * 31_000)
    await tb.drain_all()
    tb.finish()


# Every register of the behavioural FIFO except the memory.
STATE = ("wptr_bin", "wptr_gray", "wr_snap", "wr_hold", "flush_req", "fetch_bin",
         "rptr_gray", "head_valid", "rd_q", "rd_snap", "rd_hold", "rd_drain", "drain_to",
         "flush_ack", "rptr_sync1_w", "rptr_sync2_w", "fack_sync1_w",
         "fack_sync2_w", "wptr_sync1_r", "wptr_sync2_r", "freq_sync1_r",
         "freq_sync2_r")


@cocotb.test()
async def async_fifo_random_powerup(dut):
    """Both resets bring the FIFO back to empty from any register state.

    Libero drops register initial values, so there the FIFO powers up with
    whatever its flip-flops hold.  Each trial loads random values into every
    register, then resets both sides one of these ways: held over several
    cycles; a pulse shorter than a cycle; with the read or the write clock
    stopped until after the reset; or one side after the other.  It waits
    for the busy flags to fall, checks the FIFO is empty, then runs
    scoreboarded traffic.
    """
    seed = int(os.environ.get("FCAPZ_FIFO_SEED", "20270101")) + 1
    rng = random.Random(seed)
    dut._log.info(f"seed {seed}")
    for name in ("wr_rst", "rd_rst", "wr_en", "rd_en", "wr_data"):
        getattr(dut, name).value = 0
    wclk, rclk = Clock(dut.wr_clk, 10_000), Clock(dut.rd_clk, 14_000)
    cocotb.start_soon(wclk.drive())
    cocotb.start_soon(rclk.drive())
    regs = {name: _probe(dut, name) for name in STATE}
    assert None not in regs.values(), "FIFO registers not found"

    modes = ("held", "short", "rd_clk_stopped", "wr_clk_stopped",
             "wr_then_rd", "rd_then_wr")

    async def pulse(names, short):
        for name in names:
            getattr(dut, name).value = 1
        await Timer(rng.randint(300, 3000) if short else 2 * slow + rng.randint(0, slow),
                    unit="ps")
        for name in names:
            getattr(dut, name).value = 0

    errors = []
    for trial in range(4 * len(modes)):
        mode = modes[trial % len(modes)]
        wclk.period, rclk.period = RATIOS[(trial + trial // len(modes)) % len(RATIOS)]
        slow = max(wclk.period, rclk.period)
        await FallingEdge(dut.wr_clk)
        for sig in regs.values():
            sig.value = rng.getrandbits(len(sig))
        if mode == "held":
            dut.wr_rst.value = 1
            dut.rd_rst.value = 1
            await Timer(2 * slow + rng.randint(0, slow), unit="ps")
            order = [("wr_rst", dut.wr_clk), ("rd_rst", dut.rd_clk)]
            rng.shuffle(order)
            for name, clk in order:
                await FallingEdge(clk)
                getattr(dut, name).value = 0
        elif mode == "short":
            await pulse(("wr_rst", "rd_rst"), short=True)
        elif mode.endswith("clk_stopped"):
            clk = rclk if mode.startswith("rd") else wclk
            clk.run = False
            await Timer(2 * clk.period, unit="ps")
            await pulse(("wr_rst", "rd_rst"), short=rng.random() < 0.5)
            await Timer(rng.randint(0, 5) * slow + rng.randint(1, 999), unit="ps")
            clk.run = True
        else:
            first, second = ("wr_rst", "rd_rst") if mode == "wr_then_rd" else ("rd_rst", "wr_rst")
            await pulse((first,), short=rng.random() < 0.5)
            await Timer(rng.randint(0, 20) * slow + 1, unit="ps")
            await pulse((second,), short=rng.random() < 0.5)
        limit = _now() + (4 * (2 << (len(dut.wr_count) - 1)) + 40) * slow
        while int(dut.wr_rst_busy.value) or int(dut.rd_rst_busy.value):
            if _now() > limit:
                errors.append(f"trial {trial}: reset still busy")
                break
            await Timer(slow, unit="ps")
        await Timer(8 * slow, unit="ps")
        if not int(dut.rd_empty.value) or int(dut.wr_count.value) \
                or int(dut.rd_count.value) or int(dut.wr_full.value):
            errors.append(f"trial {trial}: not empty after the reset: "
                          f"rd_empty={dut.rd_empty.value} wr_full={dut.wr_full.value} "
                          f"wr_count={int(dut.wr_count.value)}")

        tb = Bench(dut, rng.getrandbits(32), clocks=(wclk, rclk))
        # The reader first, so it has seen the read edges the RAM-read check
        # looks back at before the first word is written.
        tasks = [cocotb.start_soon(tb.reader())]
        await Timer(3 * rclk.period, unit="ps")
        tasks.append(cocotb.start_soon(tb.writer()))
        await tb.traffic(80 * slow)
        await tb.drain_all()
        tb.check_history(final=True)
        for task in tasks:
            task.cancel()
        dut.wr_en.value = 0
        dut.rd_en.value = 0
        errors += [f"trial {trial}: {e}" for e in tb.errors]
        dut._log.info(f"trial {trial} ({mode}): {len(tb.writes)} written, "
                      f"{len(tb.delivered)} read, {len(tb.errors)} errors")
    for e in errors[:20]:
        dut._log.error(e)
    assert not errors, f"{len(errors)} errors, first: {errors[0]}"


class Edges:
    """Clocks stepped by hand, so a test can stop one at an exact point."""

    def __init__(self, dut, wr_half=5_000, rd_half=7_000):
        self.dut = dut
        self.wr_half = wr_half
        self.rd_half = rd_half
        dut.wr_clk.value = 0
        dut.rd_clk.value = 0

    async def wr(self, n=1):
        for _ in range(n):
            await Timer(self.wr_half, unit="ps")
            self.dut.wr_clk.value = 1
            await Timer(self.wr_half, unit="ps")
            self.dut.wr_clk.value = 0

    async def rd(self, n=1):
        for _ in range(n):
            await Timer(self.rd_half, unit="ps")
            self.dut.rd_clk.value = 1
            await Timer(self.rd_half, unit="ps")
            self.dut.rd_clk.value = 0

    async def pulse(self, *names):
        for name in names:
            getattr(self.dut, name).value = 1
        await Timer(1_000, unit="ps")
        for name in names:
            getattr(self.dut, name).value = 0


@cocotb.test()
async def async_fifo_empty_rearm(dut):
    """A wr_rst on an empty FIFO needs no read clock (BUG-512).

    After a flush, the reader's flush_ack falls only on read-clock edges.
    If the read clock stops before it does (a gated TCK) and the FIFO is
    empty, a second wr_rst must still finish on write-clock edges alone.
    """
    for name in ("wr_rst", "rd_rst", "wr_en", "rd_en", "wr_data"):
        getattr(dut, name).value = 0
    clk = Edges(dut)
    ack, fack = _probe(dut, "flush_ack"), _probe(dut, "fack_sync2_w")
    head = _probe(dut, "head_valid")
    assert None not in (ack, fack, head), "FIFO registers not found"

    await clk.pulse("wr_rst", "rd_rst")
    for _ in range(12):
        await clk.wr()
        await clk.rd()
    assert not int(dut.wr_rst_busy.value) and not int(dut.rd_rst_busy.value)

    # One word, prefetched by the reader, then a flush that drops it.
    dut.wr_data.value = 0xA5
    dut.wr_en.value = 1
    await clk.wr()
    dut.wr_en.value = 0
    for _ in range(6):
        await clk.wr()
        await clk.rd()
    assert int(head.value) == 1, "the reader did not prefetch the word"
    await clk.pulse("wr_rst")
    await clk.wr(3)
    await clk.rd(5)
    await clk.wr(10)        # rd_clk stopped from here
    state = (f"wr_count={int(dut.wr_count.value)} wr_rst_busy={dut.wr_rst_busy.value} "
             f"rd_rst_busy={dut.rd_rst_busy.value} flush_ack={ack.value} "
             f"fack_sync2_w={fack.value}")
    dut._log.info(f"after the flush, read clock stopped: {state}")
    assert int(dut.wr_count.value) == 0 and not int(dut.wr_rst_busy.value) \
        and int(ack.value) == 1 and int(fack.value) == 1, \
        f"the test no longer reaches the state it checks: {state}"

    await clk.pulse("wr_rst")
    await clk.wr(20)
    assert not int(dut.wr_rst_busy.value), \
        "wr_rst on an empty FIFO waited for the read clock"

    # The FIFO still works once the read clock runs again.
    dut.wr_data.value = 0x3C
    dut.wr_en.value = 1
    await clk.wr()
    dut.wr_en.value = 0
    for _ in range(8):
        await clk.wr()
        await clk.rd()
    assert not int(dut.rd_empty.value) and int(dut.rd_data.value) == 0x3C, \
        f"word after the reset lost: rd_empty={dut.rd_empty.value}"
    assert not int(dut.wr_rst_busy.value) and not int(dut.rd_rst_busy.value)


@cocotb.test()
async def async_fifo_overfull_powerup(dut):
    """Both resets recover pointers that power up more than DEPTH apart.

    Such a state cannot arise in operation, but a flow that drops initial
    values (Libero) can power up in it.  The writer must not write while
    the reader drains the impossible occupancy, or its pointer passes the
    drain target and the reader never leaves the drain (BUG-511).  Unlike
    async_fifo_random_powerup, the writer starts as soon as wr_rst_busy
    falls, without waiting for the reader.
    """
    seed = int(os.environ.get("FCAPZ_FIFO_SEED", "20270101")) + 2
    rng = random.Random(seed)
    dut._log.info(f"seed {seed}")
    for name in ("wr_rst", "rd_rst", "wr_en", "rd_en", "wr_data"):
        getattr(dut, name).value = 0
    regs = {name: _probe(dut, name) for name in STATE}
    assert None not in regs.values(), "FIFO registers not found"
    aw = len(dut.wr_count) - 1
    depth = 1 << aw
    ptr_mask = (1 << (aw + 1)) - 1
    data_mask = (1 << len(dut.wr_data)) - 1

    def gray(b):
        return b ^ (b >> 1)

    errors = []
    halves = ((5_000, 7_000), (5_000, 23_000), (23_000, 5_000), (3_000, 50_000))
    trials = [(d, halves[i % len(halves)])
              for i, d in enumerate(list(range(depth + 1, 2 * depth)) * 2)]
    for trial, (dist, (wh, rh)) in enumerate(trials):
        clk = Edges(dut, wh, rh)
        for sig in regs.values():
            sig.value = rng.getrandbits(len(sig))
        rbase = rng.getrandbits(aw + 1)
        regs["rptr_gray"].value = gray(rbase)
        regs["wptr_gray"].value = gray((rbase + dist) & ptr_mask)
        dut.wr_rst.value = 1
        dut.rd_rst.value = 1
        await Timer(1_000, unit="ps")
        dut.wr_rst.value = 0
        dut.rd_rst.value = 0

        written, read = [], []
        want = 3 * depth
        next_wr, next_rd = wh, rh
        wr_free_seen = False
        dut.rd_en.value = 1
        for _ in range(4000):
            # Step whichever clock edge comes first.
            if next_wr <= next_rd:
                wr_free_seen |= not int(dut.wr_rst_busy.value)
                push = wr_free_seen and len(written) < want and not int(dut.wr_full.value)
                if wr_free_seen and int(dut.wr_count.value) > depth:
                    errors.append(f"trial {trial}: wr_count {int(dut.wr_count.value)} > DEPTH")
                if push:
                    value = rng.getrandbits(len(dut.wr_data)) & data_mask
                    dut.wr_data.value = value
                    written.append(value)
                dut.wr_en.value = int(push)
                await clk.wr()
                dut.wr_en.value = 0
                next_wr += 2 * wh
            else:
                if not int(dut.rd_empty.value):
                    read.append(int(dut.rd_data.value))
                await clk.rd()
                next_rd += 2 * rh
            if len(read) == want:
                break
        dut.rd_en.value = 0
        busy = (int(dut.wr_rst_busy.value), int(dut.rd_rst_busy.value))
        dut._log.info(f"trial {trial}: distance {dist}, halves {wh}/{rh} ps: "
                      f"{len(written)} written, {len(read)} read, busy {busy}")
        if read != written:
            first = next((i for i, (a, b) in enumerate(zip(read, written)) if a != b),
                         min(len(read), len(written)))
            errors.append(f"trial {trial} (distance {dist}): read {len(read)} of "
                          f"{len(written)} written, first difference at {first}, "
                          f"rd_rst_busy={busy[1]}")
        elif busy != (0, 0):
            errors.append(f"trial {trial}: still busy {busy} after the traffic")
    for e in errors[:20]:
        dut._log.error(e)
    assert not errors, f"{len(errors)} errors, first: {errors[0]}"
