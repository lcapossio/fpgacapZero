# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Checks of arty_a7_spi_top through SPI, for the board and the simulation.

Each function takes a :class:`JtagSpiPort`.  Registers are reached with
``SpiRegisterTransport``, so the host driver is under test too.
"""

from __future__ import annotations

import functools
import random

from fcapz import Analyzer, CaptureConfig, EioController, SpiRegisterTransport, TriggerConfig
from fcapz.discovery import discover_cores

DEPTH = 1024
SAMPLE_W = 16
EIO_XOR = 0xA5A5_5A5A

MGR_COUNT = 0xF004
MGR_ACTIVE = 0xF008
MGR_EPOCH = 0xF020
MGR_OWNER = 0xF024
EIO_SLOT = 1
EIO_OUTPUT = 0x0100

READ_CYCLES = 64
# The 57th SCK edge, the first of the padding byte, commits a write.
WRITE_COMMIT_CYCLES = 57


def expect(actual, wanted, what):
    if actual != wanted:
        show = (lambda v: f"{v:#x}") if isinstance(wanted, int) else repr
        raise AssertionError(f"{what}: got {show(actual)}, expected {show(wanted)}")


def check_enable(port):
    """The adapter must have driven MISO during read replies only."""
    if port.enable_errors:
        raise AssertionError(
            f"{len(port.enable_errors)} transfers with a wrong MISO enable; "
            f"first: {port.enable_errors[0]}")


def over_spi(check):
    """Run *check*(port, transport, ...) on a fresh transport, and close it."""
    @functools.wraps(check)
    def run(port, *args):
        transport = SpiRegisterTransport(port.exchange)
        transport.connect()
        try:
            check(port, transport, *args)
        finally:
            transport.close()
        owner = port.exchange(b"\x00" + MGR_OWNER.to_bytes(2, "big") + bytes(5))
        expect(int.from_bytes(owner[4:], "big"), 0, "MGR_OWNER after closing")
        check_enable(port)
    return run


@over_spi
def check_first_frame(port, transport):
    """The first frame after configuration also releases the hub's reset."""
    # Bit 0 is the reset itself and the rest counts its releases, so 2 means
    # that the reset was on when SCK started and has been released once.
    expect(transport.read_reg(MGR_EPOCH), 2, "MGR_EPOCH in the first SPI frame")
    expect(transport.read_reg(MGR_COUNT), 2, "MGR_COUNT")


@over_spi
def check_discovery(port, transport):
    cores = discover_cores(transport, bridges=False)
    found = {(core["type"], core["instance"]) for core in cores}
    expect(found, {("manager", None), ("ela", 0), ("eio", 1)}, "cores found over SPI")


@over_spi
def check_eio(port, transport, count, seed=1):
    """Random words to the EIO, checked over SPI and, separately, over JTAG."""
    eio = EioController(transport, chain=1, instance=EIO_SLOT)
    eio.attach()
    expect((eio.in_w, eio.out_w), (32, 32), "EIO widths")
    rng = random.Random(seed)
    words = [0, 0xFFFF_FFFF, 0xAAAA_AAAA, 0x5555_5555]
    words += [rng.getrandbits(32) for _ in range(count - len(words))]
    for word in words:
        eio.write_outputs(word)
        expect(port.eio_pins(), word, "EIO pins read over JTAG")
        expect(eio.read_outputs(), word, "EIO outputs read over SPI")
        expect(eio.read_inputs(), word ^ EIO_XOR, "EIO inputs read over SPI")


@over_spi
def check_frames(port, transport):
    """Cut-off, unknown, over-long and deselected transfers."""
    transport.write_reg(MGR_ACTIVE, EIO_SLOT)
    transport.write_reg(EIO_OUTPUT, 0x1234_5678)

    def write_frame(value, opcode=0x80):
        return bytes([opcode]) + EIO_OUTPUT.to_bytes(2, "big") + value.to_bytes(4, "big")

    def pins(wanted, what):
        expect(port.eio_pins(), wanted, what)
        expect(transport.read_reg(EIO_OUTPUT), wanted, f"{what}, over SPI")

    pins(0x1234_5678, "a whole write")
    port.transfer(write_frame(0xDEAD_BEEF), WRITE_COMMIT_CYCLES - 1)
    pins(0x1234_5678, "a write cut one clock before its commit edge")
    port.transfer(write_frame(0xCAFE_F00D), WRITE_COMMIT_CYCLES)
    pins(0xCAFE_F00D, "a write cut right after its commit edge")
    port.transfer(write_frame(0x0BAD_0BAD), READ_CYCLES, keep_cs_high=True)
    pins(0xCAFE_F00D, "a write with CS high")
    got = port.transfer(write_frame(0x0BAD_0BAD, opcode=0x55), READ_CYCLES)
    expect(got.oe, 0, "MISO enable for an unknown opcode")
    pins(0xCAFE_F00D, "an unknown opcode")
    port.transfer(write_frame(0x600D_600D), 127)
    pins(0x600D_600D, "a write with extra clocks")

    # A read cut inside its reply releases MISO, and the next read is whole.
    read_frame = b"\x00" + EIO_OUTPUT.to_bytes(2, "big")
    got = port.transfer(read_frame, 40)
    expect(got.oe, 0xFF << 24, "MISO enable of a read cut after 8 reply bits")
    expect(got.rx >> 24 & 0xFF, 0x60, "first reply byte of a cut read")
    pins(0x600D_600D, "after a cut read")
    got = port.transfer(read_frame, 127)
    expect(got.rx & 0xFFFF_FFFF, 0x600D_600D, "a read with extra clocks")


def capture(analyzer, pre, post, trigger):
    analyzer.configure(CaptureConfig(
        pretrigger=pre, posttrigger=post, trigger=trigger,
        sample_width=SAMPLE_W, depth=DEPTH))
    analyzer.arm()
    samples = analyzer.capture(timeout=30.0).samples
    expect(len(samples), pre + post + 1, "captured samples")
    # The counter does not repeat within the ELA's depth.
    wanted = [(samples[pre] - pre + index) % (1 << SAMPLE_W) for index in range(len(samples))]
    expect(samples, wanted, "captured counter")
    return samples


def attach_analyzer(transport) -> Analyzer:
    analyzer = Analyzer(transport, chain=1, instance=0)
    analyzer.attach()
    info = analyzer.probe()
    expect((info["sample_width"], info["depth"]), (SAMPLE_W, DEPTH), "ELA geometry")
    return analyzer


@over_spi
def check_captures(port, transport, count):
    """Value-match captures at varying trigger values, then an edge capture."""
    analyzer = attach_analyzer(transport)
    for index in range(count):
        value = (0x40 + 37 * index) & 0xFF
        samples = capture(analyzer, 5, 10, TriggerConfig("value_match", value, 0xFF))
        expect(samples[5] & 0xFF, value, "sample at the trigger")
    samples = capture(analyzer, 4, 8, TriggerConfig("edge_detect", 0, 0x80))
    if samples[4] & 0x7F:
        raise AssertionError(f"edge trigger at {samples[4]:#x}")


@over_spi
def check_reset(port, transport):
    """Reset the ELA over SPI, then capture.  SCK stops between frames."""
    analyzer = attach_analyzer(transport)
    capture(analyzer, 2, 2, TriggerConfig("value_match", 0x77, 0xFF))
    # DONE clears as the command is written; TRIGGERED only once the reset has
    # reached the sample clock.
    held = {"armed": False, "triggered": True, "done": True, "overflow": False}
    expect(analyzer.status(), held, "ELA status before the reset")
    analyzer.reset()
    analyzer.status()  # Its SCK edges bring the status back.
    expect(analyzer.status(), dict.fromkeys(held, False), "ELA status after the reset")
    capture(analyzer, 2, 2, TriggerConfig("value_match", 0x12, 0xFF))


@over_spi
def check_full_depth(port, transport):
    analyzer = attach_analyzer(transport)
    samples = capture(analyzer, 1000, 23, TriggerConfig("value_match", 0x99, 0xFF))
    expect(samples[1000] & 0xFF, 0x99, "sample at the trigger")
