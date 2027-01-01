# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Whole captures over the UDP link with READ_PACKED: an ELA whose windows
are modelled word by word, served by the software responder, read by the
analyzer through UdpRegisterTransport."""

from __future__ import annotations

import pytest

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz.udp_responder import UdpRegisterResponder, UdpResponderServer
from fcapz.udp_transport import (
    OP_READ_PACKED, OP_READ_RANGE, OP_STREAM_READ, UdpRegisterTransport, decode,
)

from test_data_offset_host import ElaWindowTransport


class ModelRegisters:
    """An ElaWindowTransport as a responder backend."""

    def __init__(self, model: ElaWindowTransport) -> None:
        self.model = model

    def read(self, addr: int) -> int:
        return self.model.read_reg(addr) & 0xFFFF_FFFF

    def write(self, addr: int, value: int) -> None:
        self.model.write_reg(addr, value)


def run_capture(model, *, read_packed=True, stream=True):
    opcodes = []

    def tap(direction, data):
        if direction == "rx":
            opcodes.append(decode(data).opcode)
        return False

    responder = UdpRegisterResponder(ModelRegisters(model), read_packed=read_packed,
                                     stream=stream)
    with UdpResponderServer(responder, drop=tap) as server:
        host, port = server.address
        t = UdpRegisterTransport(host, port=port, timeout=0.2)
        t.connect()
        try:
            analyzer = Analyzer(t, chain=1, instance=0)
            analyzer.connect()
            analyzer.configure(CaptureConfig(
                pretrigger=1, posttrigger=model.depth - 2,
                trigger=TriggerConfig(mode="value_match", value=7, mask=0xFF),
                sample_width=model.sample_w, depth=model.depth,
            ))
            analyzer.reset()
            analyzer.arm()
            result = analyzer.capture(timeout=1.0)
        finally:
            t.close()
    return result, opcodes


def expected_samples(model):
    per = model.words_per_sample
    mask = (1 << model.sample_w) - 1
    out = []
    for k in range(model.depth):
        value = 0
        for j in range(per):
            value |= (0x1000_0000 + k * per + j) << (32 * j)
        out.append(value & mask)
    return out


def expected_timestamps(model):
    per, ts_per = model.words_per_sample, model.ts_words
    mask = (1 << model.timestamp_w) - 1
    base = model.depth * per
    out = []
    for k in range(model.depth):
        value = 0
        for j in range(ts_per):
            value |= (0x1000_0000 + base + k * ts_per + j) << (32 * j)
        out.append(value & mask)
    return out


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("sample_w, depth, timestamp_w", [
    (8, 2048, 0),
    (16, 16384, 0),     # past 0xF000: DATA_OFFSET pages
    (12, 1024, 48),
    (72, 2048, 0),      # pages of 3-word samples
    (48, 1024, 48),
    (100, 512, 64),
])
def test_capture_reads_packed(sample_w, depth, timestamp_w, stream):
    model = ElaWindowTransport(sample_w=sample_w, depth=depth, timestamp_w=timestamp_w,
                               managed=True)
    result, opcodes = run_capture(model, stream=stream)
    assert result.samples == expected_samples(model)
    if timestamp_w:
        assert result.timestamps == expected_timestamps(model)
    # Every window is several replies long: streamed when the target can.
    assert (OP_STREAM_READ in opcodes) == stream
    assert (OP_READ_PACKED in opcodes) != stream
    # Values that fill their words (the 64-bit timestamps) come whole; the
    # others never do.
    whole = any(w and w % 32 == 0 for w in (sample_w, timestamp_w))
    assert (OP_READ_RANGE in opcodes) == whole
    assert model.offset == 0


def test_capture_without_read_packed_reads_whole_words():
    model = ElaWindowTransport(sample_w=72, depth=2048, timestamp_w=48, managed=True)
    result, opcodes = run_capture(model, read_packed=False)
    assert result.samples == expected_samples(model)
    assert result.timestamps == expected_timestamps(model)
    assert OP_READ_PACKED not in opcodes and OP_READ_RANGE in opcodes


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("sample_w, depth, pages", [
    (16, 2048, []),
    # 24576 words: past the managed window's 15296, so DATA_OFFSET pages it,
    # at a whole 3-word sample (15294), not at the window's end.
    (72, 8192, [15294]),
])
def test_capture_on_a_burst_slot_reads_packed(sample_w, depth, pages, stream):
    """A slot with burst wiring, which the link does not burst, still reads
    its window packed, paged at whole samples."""
    model = ElaWindowTransport(sample_w=sample_w, depth=depth, managed=True, burst=True)
    result, opcodes = run_capture(model, stream=stream)
    assert result.samples == expected_samples(model)
    packed = OP_STREAM_READ if stream else OP_READ_PACKED
    assert packed in opcodes and OP_READ_RANGE not in opcodes
    assert [o for o in model.offsets_written if o] == pages
    assert model.offset == 0


@pytest.mark.parametrize("kw", [
    dict(sample_w=16, depth=16384),                        # pages
    dict(sample_w=16, depth=16384, capture_gen=True),      # checked each page
    dict(sample_w=72, depth=8192, burst=True, capture_gen=True),
    dict(sample_w=12, depth=1024, timestamp_w=48, capture_gen=True),
])
def test_capture_prefetches_its_register_reads(monkeypatch, kw):
    """The analyzer's register checks around a readout come in BATCHes:
    the same capture, in fewer requests, and the same writes to the core."""
    model = ElaWindowTransport(managed=True, **kw)
    batched, opcodes = run_capture(model)
    batched_offsets = list(model.offsets_written)
    monkeypatch.setattr(UdpRegisterTransport, "prefetch", lambda self, ops: None)
    model = ElaWindowTransport(managed=True, **kw)
    single, single_opcodes = run_capture(model)
    assert batched.samples == single.samples == expected_samples(model)
    assert batched.timestamps == single.timestamps
    assert batched_offsets == list(model.offsets_written)
    assert len(opcodes) < len(single_opcodes)
    assert model.offset == 0
