# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Hardware test of the UDP register link on the Arty A7.

Needs the board programmed with the bitstream from ``build_eth.py``, its
Ethernet port cabled to this computer, and a host address on 192.168.137.0/24
on that port.  Run from the repository root:

    python -m pytest examples/arty_a7/eth/test_hw_eth.py -v

Environment:

FPGACAP_SKIP_HW=1            skip the module
FPGACAP_ETH_HOST=<address>   the board's address (default 192.168.137.200)

The board's cores (see arty_a7_eth_top.v): slot 0 a 16-bit ELA, 16384 deep;
slot 1 a 100-bit ELA, 4096 deep with 48-bit timestamps, in 4 segments; slot 2
a 32-bit EIO.  Both ELAs sample one 125 MHz 32-bit counter.
"""

from __future__ import annotations

import os
import random
import socket
import subprocess
import sys
import time
import unittest

from fcapz import Analyzer, CaptureConfig, EioController, TriggerConfig
from fcapz.discovery import discover_cores
from fcapz.udp_transport import (
    DEFAULT_PORT, OP_OPEN, OP_READ, Status, UdpRegisterTransport, UdpStatusError, decode,
    encode,
)

HOST = os.environ.get("FPGACAP_ETH_HOST", "192.168.137.200")
DEPTH = 16384
SAMPLE_W = 16
WIDE_SLOT = 1
WIDE_W = 100
WIDE_DEPTH = 4096
WIDE_SEGMENTS = 4
SEG_DEPTH = WIDE_DEPTH // WIDE_SEGMENTS
TS_MASK = (1 << 48) - 1
EIO_XOR = 0xA5A5_5A5A
MGR_COUNT = 0xF004
MGR_ACTIVE = 0xF008
MGR_SELECT_COUNT = 0xF034   # counts writes to MGR_ACTIVE
EIO_SLOT = 2
EIO_OUTPUT = 0x0100
# A block of eight full READ_RANGE requests, kept in flight a window at a time.
BLOCK_WORDS = 8 * 360


def expect(actual, wanted, what):
    if actual != wanted:
        show = (lambda v: f"{v:#x}") if isinstance(wanted, int) else repr
        raise AssertionError(f"{what}: got {show(actual)}, expected {show(wanted)}")


def check_wide(test, samples, step=1):
    """Every 100-bit sample is {count[3:0] ^ 0xA, count ^ 0x5A5AA5A5, ~count,
    count}, the counts *step* apart."""
    counts = []
    for i, s in enumerate(samples):
        count = s & 0xFFFF_FFFF
        if ((s >> 32) & 0xFFFF_FFFF != count ^ 0xFFFF_FFFF
                or (s >> 64) & 0xFFFF_FFFF != count ^ 0x5A5A_A5A5
                or s >> 96 != (count & 0xF) ^ 0xA):
            raise AssertionError(f"sample {i}: {s:#027x} is not a counter word")
        counts.append(count)
    expect({(b - a) & 0xFFFF_FFFF for a, b in zip(counts, counts[1:])} or {step}, {step},
           "steps between counts")
    return counts


def wide_config(**kw):
    base = dict(pretrigger=0, posttrigger=SEG_DEPTH - 1,
                trigger=TriggerConfig("value_match", 0, 0),
                sample_width=WIDE_W, depth=WIDE_DEPTH, sample_clock_hz=125_000_000)
    base.update(kw)
    return CaptureConfig(**base)


def setUpModule():
    if os.environ.get("FPGACAP_SKIP_HW"):
        raise unittest.SkipTest("FPGACAP_SKIP_HW set")
    count = ["-n", "1", "-w", "1000"] if sys.platform == "win32" else ["-c", "1", "-W", "1"]
    for _ in range(5):
        if subprocess.run(["ping", *count, HOST], capture_output=True).returncode == 0:
            return
        time.sleep(1)
    raise unittest.SkipTest(f"{HOST} does not answer ping")


class ArtyEthTests(unittest.TestCase):
    def setUp(self):
        self.t = UdpRegisterTransport(HOST, takeover=True)
        self.t.connect()

    def tearDown(self):
        self.t.close()

    def test_manager(self):
        expect(self.t.read_reg(MGR_COUNT), 3, "MGR_COUNT")
        cores = discover_cores(self.t, bridges=False)
        found = {(core["type"], core["instance"]) for core in cores}
        expect(found, {("manager", None), ("ela", 0), ("ela", 1), ("eio", 2)}, "cores found")
        expect(self.t.read_packed, True, "READ_PACKED in the OPEN reply")
        expect(self.t.batch_op, True, "BATCH in the OPEN reply")
        expect(self.t.stream_read, True, "STREAM_READ in the OPEN reply")

    def test_eio(self):
        eio = EioController(self.t, chain=1, instance=EIO_SLOT)
        eio.attach()
        expect((eio.in_w, eio.out_w), (32, 32), "EIO widths")
        rng = random.Random(7)
        words = [0, 0xFFFF_FFFF, 0xAAAA_AAAA, 0x5555_5555]
        words += [rng.getrandbits(32) for _ in range(200)]
        for word in words:
            eio.write_outputs(word)
            expect(eio.read_outputs(), word, "EIO outputs")
            expect(eio.read_inputs(), word ^ EIO_XOR, "EIO inputs")

    def test_captures(self):
        analyzer = Analyzer(self.t, chain=1, instance=0)
        analyzer.attach()
        info = analyzer.probe()
        expect((info["sample_width"], info["depth"]), (SAMPLE_W, DEPTH), "ELA geometry")
        for pre, post, value in ((5, 10, 0x40), (100, 200, 0x77), (1000, 23, 0x99)):
            analyzer.configure(CaptureConfig(
                pretrigger=pre, posttrigger=post,
                trigger=TriggerConfig("value_match", value, 0xFF),
                sample_width=SAMPLE_W, depth=DEPTH))
            analyzer.arm()
            samples = analyzer.capture(timeout=30.0).samples
            expect(len(samples), pre + post + 1, "captured samples")
            wanted = [(samples[pre] - pre + i) % (1 << SAMPLE_W) for i in range(len(samples))]
            expect(samples, wanted, "captured counter")
            expect(samples[pre] & 0xFF, value, "sample at the trigger")

    def test_deep_capture(self):
        """All 16384 samples (two DATA_OFFSET pages), read with STREAM_READ,
        with READ_PACKED requests, and with whole words; the readout timed."""
        analyzer = Analyzer(self.t, chain=1, instance=0)
        analyzer.attach()
        pre = 8000
        analyzer.configure(CaptureConfig(
            pretrigger=pre, posttrigger=DEPTH - pre - 1,
            trigger=TriggerConfig("value_match", 0x1234, 0xFFFF),
            sample_width=SAMPLE_W, depth=DEPTH))
        times = {}
        for mode in ("stream", "packed", "whole"):
            self.t.stream_read = mode == "stream"
            self.t.read_packed = mode != "whole"
            try:
                analyzer.arm()
                # Timed from the trigger on: the wait for the counter to
                # reach it varies from run to run.
                expect(analyzer.wait_done(30.0), True, "capture done")
                before = self.t.stats["requests"]
                start = time.perf_counter()
                samples = analyzer.capture(timeout=30.0).samples
                times[mode] = (time.perf_counter() - start, self.t.stats["requests"] - before)
            finally:
                self.t.read_packed = self.t.stream_read = True
            expect(len(samples), DEPTH, "captured samples")
            expect(samples[pre], 0x1234, "sample at the trigger")
            wanted = [(0x1234 - pre + i) & 0xFFFF for i in range(DEPTH)]
            expect(samples, wanted, "captured counter")
        print(f"\n{DEPTH} x {SAMPLE_W}-bit capture: " + ", ".join(
            f"{secs * 1e3:.0f} ms and {reqs} requests {mode}"
            for mode, (secs, reqs) in times.items()))

    def test_stream_rate(self):
        """The 16-bit ELA's DATA window, 15000 samples, read again and again
        straight from the window: every sample checked, and the rate
        streamed against READ_PACKED requests."""
        analyzer = Analyzer(self.t, chain=1, instance=0)
        analyzer.attach()
        analyzer.configure(CaptureConfig(
            pretrigger=0, posttrigger=DEPTH - 1,
            trigger=TriggerConfig("value_match", 0, 0),
            sample_width=SAMPLE_W, depth=DEPTH))
        analyzer.arm()
        analyzer.capture(timeout=30.0)
        self.t.write_reg(MGR_ACTIVE, 0)
        n = 15000
        self.t.stream_read = False
        try:
            reference = self.t.read_window_packed(0x0100, n, SAMPLE_W)
        finally:
            self.t.stream_read = True
        expect({(b - a) & 0xFFFF for a, b in zip(reference, reference[1:])}, {1},
               "steps between samples")
        rates = {}
        for stream in (True, False):
            self.t.stream_read = stream
            try:
                before = self.t.stats["requests"]
                start = time.perf_counter()
                for _ in range(20):
                    expect(self.t.read_window_packed(0x0100, n, SAMPLE_W) == reference,
                           True, "samples read again")
                rates[stream] = (20 * n * 2 / (time.perf_counter() - start),
                                 self.t.stats["requests"] - before)
            finally:
                self.t.stream_read = True
        expect(rates[True][1], 20, "one STREAM_READ a window")
        print(f"\n{n} x {SAMPLE_W}-bit reads: {rates[True][0] / 1e6:.2f} MB/s of samples "
              f"streamed, {rates[False][0] / 1e6:.2f} MB/s with "
              f"{rates[False][1] // 20} READ_PACKED requests a window")

    def test_batch(self):
        """Writes and reads in one request: an EIO write and read-back, each
        write counted once, and a selector write with the reads it selects."""
        rng = random.Random(5)
        before = self.t.stats["requests"]
        for _ in range(200):
            word = rng.getrandbits(32)
            got = self.t.run_batch([("w", MGR_ACTIVE, EIO_SLOT), ("w", EIO_OUTPUT, word),
                                    ("r", EIO_OUTPUT), ("r", 0x0010)])
            expect(got, [word, word ^ EIO_XOR], "EIO output and input in a batch")
        expect(self.t.stats["requests"] - before, 200, "one request a batch")
        count = self.t.read_reg(MGR_SELECT_COUNT)
        got = self.t.run_batch([("w", MGR_ACTIVE, k & 1) for k in range(20)]
                               + [("r", MGR_SELECT_COUNT)])
        expect((got[0] - count) & 0xFFFF, 20, "writes counted by MGR_SELECT_COUNT")
        self.t.write_reg(MGR_ACTIVE, 0)
        expect(self.t.read_regs_after_write(MGR_ACTIVE, EIO_SLOT, [MGR_ACTIVE, EIO_OUTPUT]),
               [EIO_SLOT, word], "selector write and its reads")
        # 48 reads in one request against one request each.
        addrs = [0x0000 + 4 * (k % 8) for k in range(48)]
        start = time.perf_counter()
        for _ in range(50):
            batched = self.t.read_regs_pipelined_user1(addrs)
        one = time.perf_counter() - start
        start = time.perf_counter()
        for _ in range(5):
            single = [self.t.read_reg(a) for a in addrs]
        each = (time.perf_counter() - start) * 10
        expect(batched, single, "batched reads")
        print(f"\n48 reads: {one / 50 * 1e6:.0f} us batched, {each / 50 * 1e6:.0f} us "
              "one request each")

    def test_wide_captures(self):
        """100-bit samples (four words each, 13 bytes sent) and 48-bit
        timestamps."""
        analyzer = Analyzer(self.t, chain=1, instance=WIDE_SLOT)
        analyzer.attach()
        info = analyzer.probe()
        expect((info["sample_width"], info["depth"], info["timestamp_width"],
                info["num_segments"]), (WIDE_W, WIDE_DEPTH, 48, WIDE_SEGMENTS),
               "wide ELA geometry")
        for pre, post, value in ((0, 1, 0x3C), (100, 400, 0x77), (511, 512, 0xC3)):
            analyzer.configure(wide_config(
                pretrigger=pre, posttrigger=post,
                trigger=TriggerConfig("value_match", value, 0xFF)))
            analyzer.arm()
            result = analyzer.capture(timeout=30.0)
            expect(len(result.samples), pre + post + 1, "captured samples")
            counts = check_wide(self, result.samples)
            expect(counts[pre] & 0xFF, value, "count at the trigger")
            expect(len(result.timestamps), len(result.samples), "timestamps")
            expect({(b - a) & TS_MASK for a, b in zip(result.timestamps,
                                                      result.timestamps[1:])} or {1},
                   {1}, "steps between timestamps")

    def test_continuous_gapless(self):
        """Raw blocks from the segment ring, slow enough that the host keeps
        up: every block follows the one before, sample for sample."""
        analyzer = Analyzer(self.t, chain=1, instance=WIDE_SLOT)
        analyzer.attach()
        # 31 k samples/s, a window each 33 ms: the host spends about 12 ms on
        # one (3.5 ms of data, the rest single-register round trips).
        decim = 3999
        analyzer.configure(wide_config(decimation=decim))
        blocks = list(analyzer.stream_segments(count=60, raw=True, timeout=10.0))
        expect([b.seq for b in blocks], list(range(60)), "window numbers")
        expect([b.seq for b in blocks if b.after_gap], [], "windows after a wait")
        expect(blocks[-1].lost, 0, "lost windows")
        samples = [v for b in blocks for v in b.samples]
        stamps = [t for b in blocks for t in b.timestamps]
        expect(len(samples), 60 * SEG_DEPTH, "samples")
        check_wide(self, samples, step=decim + 1)
        expect({(b - a) & TS_MASK for a, b in zip(stamps, stamps[1:])}, {decim + 1},
               "steps between timestamps")

    def test_continuous_rate(self):
        """Every clock stored: the ring outruns the link, so this measures how
        fast windows come out (each checked within itself)."""
        analyzer = Analyzer(self.t, chain=1, instance=WIDE_SLOT)
        analyzer.attach()
        analyzer.configure(wide_config())
        count = 200
        start = time.perf_counter()
        blocks = list(analyzer.stream_segments(count=count, raw=True, timeout=10.0))
        elapsed = time.perf_counter() - start
        for b in blocks:
            check_wide(self, b.samples)
            expect(len(b.samples), SEG_DEPTH, "samples in a window")
        rate = count * SEG_DEPTH / elapsed
        print(f"\ncontinuous: {count} windows of {SEG_DEPTH} x {WIDE_W}-bit samples, "
              f"{rate / 1e3:.0f} k samples/s, {rate * 19 / 1e6:.2f} MB/s of samples "
              f"and timestamps, {sum(b.after_gap for b in blocks)} waits")

    def test_read_range(self):
        self.t.write_reg(MGR_ACTIVE, EIO_SLOT)
        self.t.write_reg(EIO_OUTPUT, 0x1234_5678)
        words = self.t.read_block(0x0000, 0x0110 // 4)
        expect(words[0x0100 // 4], 0x1234_5678, "EIO output word in a READ_RANGE")
        expect(words[0x0010 // 4], 0x1234_5678 ^ EIO_XOR, "EIO input word in a READ_RANGE")
        expect(self.t.window, 4, "window from the OPEN reply")
        # One request at a time, then the window kept full.
        start = time.perf_counter()
        for _ in range(20):
            self.t.read_block(0x0000, 360)
        single = 20 * 360 * 4 / (time.perf_counter() - start)
        reference = self.t.read_block(0x0000, BLOCK_WORDS)
        start = time.perf_counter()
        for _ in range(20):
            expect(self.t.read_block(0x0000, BLOCK_WORDS) == reference, True,
                   "pipelined block matches")
        piped = 20 * BLOCK_WORDS * 4 / (time.perf_counter() - start)
        print(f"\nREAD_RANGE: {single / 1e6:.2f} MB/s one at a time, "
              f"{piped / 1e6:.2f} MB/s {self.t.window} in flight, stats {self.t.stats}")

    def test_writes_exactly_once(self):
        """Many writes and read-backs; retries must not repeat any."""
        self.t.write_reg(MGR_ACTIVE, EIO_SLOT)
        for i in range(500):
            self.t.write_reg(EIO_OUTPUT, i)
            expect(self.t.read_reg(EIO_OUTPUT), i, "EIO output")


class LossySocket:
    """Wraps the transport's socket and loses datagrams each way at random."""

    def __init__(self, sock, rate, seed):
        self._sock = sock
        self._rate = rate
        self._rng = random.Random(seed)
        self.lost = {"tx": 0, "rx": 0}

    def send(self, data):
        if self._rng.random() < self._rate:
            self.lost["tx"] += 1
            return len(data)
        return self._sock.send(data)

    def recv(self, size):
        while True:
            data = self._sock.recv(size)
            if self._rng.random() >= self._rate:
                return data
            self.lost["rx"] += 1   # a lost reply: the timeout resends

    def __getattr__(self, name):
        return getattr(self._sock, name)


class ArtyEthLossTests(unittest.TestCase):
    """Datagrams lost on purpose, so retries and replays from the target's
    reply cache run on the board."""

    RATE = 0.15

    def setUp(self):
        self.t = UdpRegisterTransport(HOST, takeover=True, timeout=0.02, retries=30)
        self.t.connect()
        self.lossy = LossySocket(self.t._sock, self.RATE, seed=self._testMethodName)
        self.t._sock = self.lossy

    def tearDown(self):
        print(f"\n{self._testMethodName}: lost {self.lossy.lost}, stats {self.t.stats}")
        self.t._sock = self.lossy._sock
        self.t.close()

    def test_writes_run_exactly_once(self):
        before = self.t.read_reg(MGR_SELECT_COUNT)
        count = 400
        for i in range(count):
            self.t.write_reg(MGR_ACTIVE, i & 1)
        after = self.t.read_reg(MGR_SELECT_COUNT)
        expect((after - before) & 0xFFFF, count, "writes counted by MGR_SELECT_COUNT")
        self.assertGreater(self.t.stats["retries"], 0)
        self.assertGreater(self.lossy.lost["rx"], 0)

    def test_eio_under_loss(self):
        eio = EioController(self.t, chain=1, instance=EIO_SLOT)
        eio.attach()
        rng = random.Random(11)
        for _ in range(200):
            word = rng.getrandbits(32)
            eio.write_outputs(word)
            expect(eio.read_inputs(), word ^ EIO_XOR, "EIO inputs")

    def test_pipelined_reads_under_loss(self):
        self.t.write_reg(MGR_ACTIVE, EIO_SLOT)
        self.t.write_reg(EIO_OUTPUT, 0x5A5A_0F0F)
        self.lossy._rate = 0.0
        reference = self.t.read_block(0x0000, BLOCK_WORDS)
        self.lossy._rate = self.RATE
        for _ in range(50):
            expect(self.t.read_block(0x0000, BLOCK_WORDS) == reference, True,
                   "pipelined block under loss matches")
        self.assertGreater(self.t.stats["retries"], 0)

    def test_captures_under_loss(self):
        analyzer = Analyzer(self.t, chain=1, instance=0)
        analyzer.attach()
        for index in range(10):
            value = (0x21 + 53 * index) & 0xFF
            analyzer.configure(CaptureConfig(
                pretrigger=500, posttrigger=523,
                trigger=TriggerConfig("value_match", value, 0xFF),
                sample_width=SAMPLE_W, depth=DEPTH))
            analyzer.arm()
            samples = analyzer.capture(timeout=30.0).samples
            expect(len(samples), 1024, "captured samples")
            wanted = [(samples[500] - 500 + i) % (1 << SAMPLE_W) for i in range(1024)]
            expect(samples, wanted, "captured counter")
            expect(samples[500] & 0xFF, value, "sample at the trigger")

    def test_batch_under_loss(self):
        before = self.t.read_reg(MGR_SELECT_COUNT)
        for i in range(100):
            got = self.t.run_batch([("w", MGR_ACTIVE, EIO_SLOT), ("w", EIO_OUTPUT, i),
                                    ("r", EIO_OUTPUT), ("w", MGR_ACTIVE, 0)])
            expect(got, [i], "EIO output in a batch")
        after = self.t.read_reg(MGR_SELECT_COUNT)
        expect((after - before) & 0xFFFF, 200, "batched writes counted once each")
        self.assertGreater(self.t.stats["retries"], 0)

    def test_deep_stream_under_loss(self):
        """Whole 16384-sample windows streamed with 15% of datagrams lost:
        the lost packets are read again."""
        analyzer = Analyzer(self.t, chain=1, instance=0)
        analyzer.attach()
        for index in range(4):
            value = (0x3000 + 0x1111 * index) & 0xFFFF
            analyzer.configure(CaptureConfig(
                pretrigger=100, posttrigger=DEPTH - 101,
                trigger=TriggerConfig("value_match", value, 0xFFFF),
                sample_width=SAMPLE_W, depth=DEPTH))
            analyzer.arm()
            samples = analyzer.capture(timeout=30.0).samples
            expect(samples, [(value - 100 + i) & 0xFFFF for i in range(DEPTH)],
                   "captured counter")
        self.assertGreater(self.t.stats.get("stream_recovered", 0), 0)

    def test_continuous_under_loss(self):
        # 5% each way, a window each second.  Each lost datagram costs a 20 ms
        # timeout: at 5% a window spends about 0.4 s in retries, at 15% about
        # 1 s, and the host would fall behind a ring of four.
        self.lossy._rate = 0.05
        analyzer = Analyzer(self.t, chain=1, instance=WIDE_SLOT)
        analyzer.attach()
        decim = 124_999
        analyzer.configure(wide_config(decimation=decim))
        blocks = list(analyzer.stream_segments(count=8, raw=True, timeout=10.0))
        expect([b.seq for b in blocks if b.after_gap], [], "windows after a wait")
        samples = [v for b in blocks for v in b.samples]
        check_wide(self, samples, step=decim + 1)
        self.assertGreater(self.t.stats["retries"], 0)


class ArtyEthSustainedTests(unittest.TestCase):
    def test_sustained_reads(self):
        """Blocks of full READ_RANGE requests, a window in flight, for a while,
        every word checked."""
        t = UdpRegisterTransport(HOST, takeover=True)
        t.connect()
        try:
            t.write_reg(MGR_ACTIVE, EIO_SLOT)
            t.write_reg(EIO_OUTPUT, 0x0F1E_2D3C)
            reference = t.read_block(0x0000, BLOCK_WORDS)
            expect(reference[0x0100 // 4], 0x0F1E_2D3C, "EIO output in the block")
            expect(reference[0x0010 // 4], 0x0F1E_2D3C ^ EIO_XOR, "EIO input in the block")
            seconds = float(os.environ.get("FPGACAP_ETH_SUSTAIN_S", "20"))
            latencies = []
            start = time.perf_counter()
            while time.perf_counter() - start < seconds:
                t0 = time.perf_counter()
                block = t.read_block(0x0000, BLOCK_WORDS)
                latencies.append(time.perf_counter() - t0)
                if block != reference:
                    bad = next(i for i, (a, b) in enumerate(zip(block, reference)) if a != b)
                    raise AssertionError(f"block {len(latencies)}: word {bad} differs")
            elapsed = time.perf_counter() - start
            latencies.sort()
            n = len(latencies)
            print(f"\nsustained: {n} blocks of {BLOCK_WORDS} words, "
                  f"{n * BLOCK_WORDS * 4 / elapsed / 1e6:.2f} MB/s, "
                  f"latency median {latencies[n // 2] * 1e6:.0f} us, "
                  f"p99 {latencies[int(n * 0.99)] * 1e6:.0f} us, "
                  f"max {latencies[-1] * 1e6:.0f} us, stats {t.stats}")
        finally:
            t.close()


class ArtyEthProtocolTests(unittest.TestCase):
    """Raw datagrams for the cases the transport never sends."""

    def setUp(self):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.settimeout(0.5)
        self.s.connect((HOST, DEFAULT_PORT))

    def tearDown(self):
        self.s.close()

    def ask(self, data):
        self.s.send(data)
        return decode(self.s.recv(2048))

    def test_busy_and_takeover(self):
        first = UdpRegisterTransport(HOST, takeover=True)
        first.connect()
        try:
            reply = self.ask(encode(OP_OPEN, payload=bytes(8)))
            expect(reply.status, Status.BUSY, "OPEN while another host holds the link")
            with self.assertRaises(UdpStatusError):
                UdpRegisterTransport(HOST, retries=1).connect()
        finally:
            first.close()

    def test_no_session(self):
        reply = self.ask(encode(OP_READ, session=0x1234, seq=1, addr=MGR_COUNT, count=1))
        expect(reply.status, Status.NO_SESSION, "READ without a session")

    def test_broadcast_dropped(self):
        """An OPEN to 255.255.255.255 must get no reply; unicast still works."""
        local = self.s.getsockname()[0]
        b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            b.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            b.bind((local, 0))
            b.settimeout(0.5)
            b.sendto(encode(OP_OPEN, payload=bytes(8)), ("255.255.255.255", DEFAULT_PORT))
            with self.assertRaises(socket.timeout):
                b.recvfrom(2048)
        finally:
            b.close()
        reply = self.ask(encode(OP_READ, session=0x1234, seq=1, addr=MGR_COUNT, count=1))
        expect(reply.status, Status.NO_SESSION, "unicast READ after the broadcast")

    def test_bad_crc_dropped(self):
        data = bytearray(encode(OP_READ, session=1, seq=1, addr=MGR_COUNT, count=1))
        data[-5] ^= 1
        self.s.send(bytes(data))
        with self.assertRaises(socket.timeout):
            self.s.recv(2048)


if __name__ == "__main__":
    unittest.main()
