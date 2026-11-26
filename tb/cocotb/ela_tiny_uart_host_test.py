# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""End to end: the fcapz host, unchanged, against fcapz_ela_tiny_uart.

The host's own Analyzer and SerialTapTransport run in a thread and talk to
the RTL through a stand-in for pyserial whose bytes the test puts on the
wrapper's UART pins, bit by bit, and reads back off them.  So this covers the
whole path a board would use: the host's register protocol, the bridge's
framing, the single-chain TAP, jtag_reg_iface and the tiny core's register
map.  Every register the host writes or reads is recorded, and writes may
only go to registers the tiny core builds or to ones it can safely ignore.

The simulator only runs while the host has bytes in flight or a reply is
coming back; while the host thinks, the test blocks in a queue (the host
thread then has the interpreter), so simulated time tracks traffic, not the
host's wall-clock pace.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import types
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer

ROOT = Path(__file__).resolve().parents[2]
# Ahead of any installed fcapz, which may be stale.
sys.path.insert(0, str(ROOT / "host"))


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)), 0)


SAMPLE_W = env_int("ELA_PARAM_SAMPLE_W", 8)
DEPTH = env_int("ELA_PARAM_DEPTH", 32)
CLK_HZ = env_int("ELA_PARAM_CLK_HZ", 4_000_000)
BAUD = env_int("ELA_PARAM_BAUD_RATE", 1_000_000)
CLK_NS = 1e9 / CLK_HZ
BIT_CLKS = CLK_HZ // BAUD
SAMPLE_MASK = (1 << SAMPLE_W) - 1

# Registers the tiny core builds and the host may write.
TINY_WRITABLE = {
    0x0004,  # CTRL
    0x0014, 0x0018,  # PRETRIG, POSTTRIG
    0x0020, 0x0024, 0x0028,  # TRIG_MODE, TRIG_VALUE, TRIG_MASK
    0x002C,  # BURST_PTR
    0x00D8,  # STARTUP_ARM
}
# Registers the full core's options own, which the host writes with their
# "off" value on every configure.  The tiny core ignores the write and reads
# 0, i.e. it behaves as a core built without the option.
IGNORED_OFF_WRITES = {
    0x00A0,  # CHAN_SEL     (NUM_CHANNELS=1)
    0x00B0,  # DECIM        (DECIM_EN=0)
    0x00B4,  # TRIG_EXT     (EXT_TRIG_EN=0)
    0x00AC,  # PROBE_SEL    (PROBE_MUX_W=0)
    0x00D4,  # TRIG_DELAY
    0x00DC,  # TRIG_HOLDOFF
    0x0030, 0x0034, 0x0038,  # SQ_MODE / SQ_VALUE / SQ_MASK (STOR_QUAL=0)
}


class _SimSerial:
    """The part of ``serial.Serial`` SerialTapTransport uses, over queues."""

    def __init__(self, link: "_Link", port, baudrate, timeout=None) -> None:
        self.link = link
        self.timeout = timeout
        self.closed = False

    def write(self, data: bytes) -> int:
        for b in bytes(data):
            self.link.to_dut.put(b)
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, n: int) -> bytes:
        # pyserial semantics: up to n bytes, waiting at most `timeout`.
        out = bytearray()
        deadline = time.monotonic() + (self.timeout or 0)
        while len(out) < n:
            left = deadline - time.monotonic()
            try:
                out.append(self.link.to_host.get(timeout=max(left, 0.0))
                           if left > 0 else self.link.to_host.get_nowait())
            except queue.Empty:
                break
        return bytes(out)

    @property
    def in_waiting(self) -> int:
        return self.link.to_host.qsize()

    def reset_input_buffer(self) -> None:
        while True:
            try:
                self.link.to_host.get_nowait()
            except queue.Empty:
                return

    def reset_output_buffer(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _Link:
    def __init__(self) -> None:
        self.to_dut: queue.Queue[int] = queue.Queue()
        self.to_host: queue.Queue[int] = queue.Queue()

    def serial_module(self) -> types.ModuleType:
        mod = types.ModuleType("serial")
        link = self
        mod.Serial = lambda port, baudrate, timeout=None: _SimSerial(  # type: ignore[attr-defined]
            link, port, baudrate, timeout)
        mod.SerialException = OSError  # type: ignore[attr-defined]
        return mod


async def _uart_tx(dut, link: _Link, host: threading.Thread, activity: list[int]) -> None:
    """Host -> RTL.  Blocks the simulator while the host has nothing to send
    and nothing is coming back, so simulated time follows the traffic."""
    dut.uart_rxd.value = 1
    idle_clks = 0
    while host.is_alive():
        try:
            b = link.to_dut.get_nowait()
        except queue.Empty:
            b = None
        if b is None:
            if activity[0] or idle_clks < 400:
                # A reply may still be on its way out, or the core may need
                # sample clocks (a trigger) before the host's next poll.
                activity[0] = 0
                idle_clks += 50
                await ClockCycles(dut.sample_clk, 50)
                continue
            try:
                b = link.to_dut.get(timeout=0.02)
            except queue.Empty:
                await ClockCycles(dut.sample_clk, 50)
                continue
        idle_clks = 0
        for bit in [0, *((b >> i) & 1 for i in range(8)), 1]:
            dut.uart_rxd.value = bit
            await ClockCycles(dut.sample_clk, BIT_CLKS)


async def _uart_rx(dut, link: _Link, activity: list[int]) -> None:
    """RTL -> host: sample uart_txd mid-bit."""
    while True:
        await FallingEdge(dut.uart_txd)
        activity[0] = 1
        await ClockCycles(dut.sample_clk, BIT_CLKS // 2)
        if int(dut.uart_txd.value):
            continue  # glitch, not a start bit
        value = 0
        for i in range(8):
            await ClockCycles(dut.sample_clk, BIT_CLKS)
            value |= int(dut.uart_txd.value) << i
        await ClockCycles(dut.sample_clk, BIT_CLKS)
        assert int(dut.uart_txd.value) == 1, "uart_txd: missing stop bit"
        link.to_host.put(value)
        activity[0] = 1


async def _probe_counter(dut) -> None:
    value = 0
    while True:
        await RisingEdge(dut.sample_clk)
        value = (value + 1) & SAMPLE_MASK
        dut.probe_in.value = value


async def _record(dut, signal, addrs: set[int], ctrl_data: set[int] | None = None) -> None:
    while True:
        await RisingEdge(signal)
        addr = int(dut.u_ela.jtag_addr.value)
        addrs.add(addr)
        if ctrl_data is not None and addr == 0x0004:
            ctrl_data.add(int(dut.u_ela.jtag_wdata.value))


def _host_session(result: dict) -> None:
    from fcapz.analyzer import Analyzer, CaptureConfig, CaptureNotReady, TriggerConfig
    from fcapz.transport import SerialTapTransport

    try:
        transport = SerialTapTransport("sim", BAUD, timeout=5.0)
        ela = Analyzer(transport)
        ela.connect()
        result["chains"] = transport.num_chains
        result["probe"] = ela.probe()

        def config(trigger: TriggerConfig, pre: int, post: int, **kw) -> CaptureConfig:
            return CaptureConfig(
                pretrigger=pre, posttrigger=post, trigger=trigger,
                sample_width=SAMPLE_W, depth=DEPTH, sample_clock_hz=CLK_HZ, **kw,
            )

        def run(trigger: TriggerConfig, pre: int, post: int) -> list[int]:
            ela.configure(config(trigger, pre, post))
            ela.force_idle()
            ela.arm()
            return list(ela.capture(timeout=60.0).samples)

        result["value"] = run(TriggerConfig("value_match", 0x40, SAMPLE_MASK), 4, 7)
        result["edge"] = run(TriggerConfig("edge_detect", 0, 1 << 3), 3, 3)
        result["immediate"] = run(TriggerConfig("value_match", 0, 0), 2, 3)
        result["both"] = run(TriggerConfig("both", 0x80, 0x80), 2, 2)

        # A trigger that cannot fire (change detection on no bits): the
        # capture times out, and the host recovers with force_idle.
        ela.configure(config(TriggerConfig("edge_detect", 0, 0), 2, 2))
        ela.force_idle()
        ela.arm()
        try:
            ela.capture(timeout=0.5)
            result["timeout"] = "completed"
        except CaptureNotReady:
            result["timeout"] = "timed out"
        result["status_after_timeout"] = ela.status()
        ela.force_idle()
        result["status_after_idle"] = ela.status()

        # Runtime STARTUP_ARM: a soft reset re-arms the core with no ARM.
        ela.configure(config(TriggerConfig("value_match", 0x10, SAMPLE_MASK), 2, 2,
                             startup_arm=True))
        ela.reset()
        result["startup"] = list(ela.capture(timeout=60.0).samples)
        result["recovered"] = run(TriggerConfig("value_match", 0x22, SAMPLE_MASK), 1, 1)

        # The core has no trigger delay or holdoff: the host refuses them
        # rather than capture at the undelayed trigger.
        refused = {}
        for field in ("trigger_delay", "trigger_holdoff"):
            try:
                ela.configure(config(TriggerConfig("value_match", 0x40, SAMPLE_MASK),
                                     2, 2, **{field: 5}))
                refused[field] = "accepted"
            except ValueError as exc:
                refused[field] = str(exc)
        result["refused"] = refused
        ela.close()
    except BaseException as exc:  # reported by the cocotb side
        result["error"] = exc


@cocotb.test()
async def host_captures_through_tiny_uart(dut):
    link = _Link()
    sys.modules["serial"] = link.serial_module()
    cocotb.start_soon(Clock(dut.sample_clk, CLK_NS, unit="ns").start())
    dut.sample_rst.value = 1
    dut.probe_in.value = 0
    dut.uart_rxd.value = 1
    await ClockCycles(dut.sample_clk, 8)
    dut.sample_rst.value = 0
    await ClockCycles(dut.sample_clk, 8)

    writes: set[int] = set()
    reads: set[int] = set()
    ctrl_data: set[int] = set()
    cocotb.start_soon(_record(dut, dut.u_ela.jtag_wr_en, writes, ctrl_data))
    cocotb.start_soon(_record(dut, dut.u_ela.jtag_rd_en, reads))
    cocotb.start_soon(_probe_counter(dut))
    activity = [0]
    cocotb.start_soon(_uart_rx(dut, link, activity))

    result: dict = {}
    host = threading.Thread(target=_host_session, args=(result,), daemon=True)
    host.start()
    await _uart_tx(dut, link, host, activity)
    host.join(timeout=10)
    await Timer(1, "ns")

    if "error" in result:
        raise result["error"]
    dut._log.info(f"bridge chains: {result['chains']}")
    dut._log.info(f"probe: {result['probe']}")
    dut._log.info("writes: " + " ".join(f"{a:#06x}" for a in sorted(writes)))
    dut._log.info("CTRL values: " + " ".join(f"{v:#x}" for v in sorted(ctrl_data)))
    dut._log.info("reads: " + " ".join(f"{a:#06x}" for a in sorted(reads) if a < 0x100)
                  + f" + {sum(a >= 0x100 for a in reads)} window words")

    assert result["chains"] == 1
    for field, outcome in result["refused"].items():
        assert outcome.startswith(f"{field}=5 not supported"), (field, outcome)
    stray = writes - TINY_WRITABLE - IGNORED_OFF_WRITES
    assert not stray, "host wrote registers the tiny core cannot ignore: " + \
        " ".join(f"{a:#06x}" for a in sorted(stray))

    # The counter steps once per sample clock: a value trigger on 0x40 with
    # 4 before and 7 after is 0x3C..0x47.
    assert result["value"] == [(0x40 + i) & SAMPLE_MASK for i in range(-4, 8)], \
        [hex(v) for v in result["value"]]
    # Bit 3 changes every 8 counts; the window is centred on such a change.
    edge = result["edge"]
    assert len(edge) == 7, edge
    assert edge == [(edge[0] + i) & SAMPLE_MASK for i in range(7)], edge
    assert (edge[3] ^ edge[2]) & 0x8, [hex(v) for v in edge]

    # The tiny core decodes CTRL bits 0 (ARM) and 1 (RESET) only.
    assert ctrl_data and all(v & ~0x3 == 0 for v in ctrl_data), \
        [hex(v) for v in sorted(ctrl_data)]

    def contiguous(samples: list[int], n: int) -> bool:
        return len(samples) == n and \
            samples == [(samples[0] + i) & SAMPLE_MASK for i in range(n)]

    # Mask 0 matches at once: any 6 consecutive counts.
    assert contiguous(result["immediate"], 6), [hex(v) for v in result["immediate"]]
    # Value 0x80 on bit 7, or a change of bit 7: the trigger sample has bit 7
    # set, unless the arm landed exactly on the 0xFF -> 0x00 change.
    both = result["both"]
    assert contiguous(both, 5), [hex(v) for v in both]
    assert both[2] & 0x80 or both[2] == 0x00, [hex(v) for v in both]

    assert result["timeout"] == "timed out"
    after = result["status_after_timeout"]
    assert after["armed"] and not after["done"], after
    idle = result["status_after_idle"]
    assert not (idle["armed"] or idle["triggered"] or idle["done"]), idle

    assert result["startup"] == [(0x10 + i) & SAMPLE_MASK for i in range(-2, 3)], \
        [hex(v) for v in result["startup"]]
    assert result["recovered"] == [0x21, 0x22, 0x23], [hex(v) for v in result["recovered"]]
