# SPDX-License-Identifier: Apache-2.0
"""Verify round-trip decoding of the frozen per-session ELA counter bank."""
import copy

import pytest

from accelerator_investigation import (COUNTER_SLOTS, COUNTER_METRICS, bandwidth,
                                       decode_counter_snapshot, validate_session)


def capture(epoch=255):
    values = [100_000, 100, 23, 71_000, 20_000, 100, 5, 10, 50, 4,
              150, 54, 83_000, 10_000, 200, 6, 12, 60, 8]
    halves = [half for value in values for half in (value & 65535, value >> 16)]
    header = 0xc3700000 | epoch << 12 | 1 << 11
    slots = [(i + 31) % COUNTER_SLOTS for i in range(64)]
    return [[halves[slot], header | slot] for slot in slots], values


def test_frozen_capture_and_epoch_wrap():
    words, values = capture(0)
    snapshot = decode_counter_snapshot(words)
    assert snapshot["cycles"] == values[0]
    for i, port in enumerate(("HP1", "HP3")):
        assert [snapshot["ports"][port][metric] for metric in COUNTER_METRICS] == values[1 + 9*i:10 + 9*i]
    assert bandwidth(snapshot, "HP1", "read") == pytest.approx(2.84)
    assert validate_session({"epoch": 255}, snapshot, {"counters": {"engine_cycles": 49_900}}) is snapshot
    with pytest.raises(RuntimeError):
        validate_session({"epoch": 0}, snapshot, {"counters": {"engine_cycles": 49_900}})
    with pytest.raises(RuntimeError):
        validate_session({"epoch": 255}, snapshot, {"counters": {"engine_cycles": 1}})


@pytest.mark.parametrize("index,word,mask", [(0, 1, 1 << 9), (12, 1, 1 << 12),
                                             (12, 1, 1), (38, 0, 1)])
def test_corrupt_or_overflowed_capture(index, word, mask):
    words, _ = capture()
    bad = copy.deepcopy(words)
    bad[index][word] ^= mask
    with pytest.raises(ValueError):
        decode_counter_snapshot(bad)
