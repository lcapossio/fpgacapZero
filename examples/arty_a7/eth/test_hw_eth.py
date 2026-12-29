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
DEPTH = 1024
SAMPLE_W = 16
EIO_XOR = 0xA5A5_5A5A
MGR_COUNT = 0xF004
MGR_ACTIVE = 0xF008
EIO_SLOT = 1
EIO_OUTPUT = 0x0100


def expect(actual, wanted, what):
    if actual != wanted:
        show = (lambda v: f"{v:#x}") if isinstance(wanted, int) else repr
        raise AssertionError(f"{what}: got {show(actual)}, expected {show(wanted)}")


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
        expect(self.t.read_reg(MGR_COUNT), 2, "MGR_COUNT")
        cores = discover_cores(self.t, bridges=False)
        found = {(core["type"], core["instance"]) for core in cores}
        expect(found, {("manager", None), ("ela", 0), ("eio", 1)}, "cores found")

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

    def test_read_range(self):
        self.t.write_reg(MGR_ACTIVE, EIO_SLOT)
        self.t.write_reg(EIO_OUTPUT, 0x1234_5678)
        words = self.t.read_block(0x0000, 0x0110 // 4)
        expect(words[0x0100 // 4], 0x1234_5678, "EIO output word in a READ_RANGE")
        expect(words[0x0010 // 4], 0x1234_5678 ^ EIO_XOR, "EIO input word in a READ_RANGE")
        # A long run of 360-word reads.
        start = time.perf_counter()
        for _ in range(20):
            self.t.read_block(0x0000, 360)
        rate = 20 * 360 * 4 / (time.perf_counter() - start)
        print(f"\nREAD_RANGE: {rate / 1e6:.2f} MB/s, stats {self.t.stats}")

    def test_writes_exactly_once(self):
        """Many writes and read-backs; retries must not repeat any."""
        self.t.write_reg(MGR_ACTIVE, EIO_SLOT)
        for i in range(500):
            self.t.write_reg(EIO_OUTPUT, i)
            expect(self.t.read_reg(EIO_OUTPUT), i, "EIO output")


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

    def test_bad_crc_dropped(self):
        data = bytearray(encode(OP_READ, session=1, seq=1, addr=MGR_COUNT, count=1))
        data[-5] ^= 1
        self.s.send(bytes(data))
        with self.assertRaises(socket.timeout):
            self.s.recv(2048)


if __name__ == "__main__":
    unittest.main()
