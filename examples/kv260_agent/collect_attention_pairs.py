# SPDX-License-Identifier: Apache-2.0
"""Acquire capture-disjoint FCAPZ cause contrasts with equal accepted counts."""
import argparse
import json
import random
from pathlib import Path

from collect_reply_evidence import PROBES
from debug_dataset import FIXTURES, finding, observe_words
from physical_stream import PhysicalStream


def acquire(stream, fixture, control, both_pending):
    if fixture == "both":
        # AXI requires an outstanding valid beat to hold while ready is low.
        # Explicitly collect both legal signal variants of the disabled controls.
        stream.control = 1 if both_pending else 2
        stream.capture(32)
    stream.control = control
    words = stream.capture(32)
    observation = stream.observe(words)
    plans = ("state",) if fixture == "both" else PROBES[fixture]
    probes = []
    for plan in plans:
        for _ in range(3):
            probe = stream.capture_plan(plan)
            if probe["matched"]:
                break
        if not probe["matched"]:
            raise RuntimeError(f"Failed physical probe {plan} at control {control}")
        probes.append(probe)
    if observation.control != control or stream.control != control:
        raise RuntimeError("EIO control changed during acquisition")
    return dict(fixture=fixture, control=control, parent_words=words, probes=probes)


def slices(record, width):
    for start in range(33-width):
        words = record["parent_words"][start:start+width]
        obs = observe_words(words, record["control"])
        yield start, words, obs


def crop(record, start, words, obs):
    facts = f"{finding(obs)} TVALID {obs.valid}/{obs.cycles}; TREADY {obs.ready}/{obs.cycles}."
    if obs.cycles == 32:
        facts += " ELA confirmed " + "; ".join(p["trigger"] for p in record["probes"]) + "."
    return {**record, "window_start": start, "words": words, "valid": obs.valid, "ready": obs.ready,
            "transfers": obs.transfers, "cycles": obs.cycles, "facts": facts}


def matched_windows(first, second, width, rng):
    a, b = list(slices(first, width)), list(slices(second, width))
    pairs = [(left, right) for left in a for right in b
             if 0 < left[2].transfers == right[2].transfers < width
             and left[2].valid == width and right[2].ready == width]
    if not pairs:
        raise RuntimeError(f"No matched positive {width}-clock window")
    left, right = rng.choice(pairs)
    return crop(first, *left), crop(second, *right)


def collect(path):
    stream = PhysicalStream()
    original = stream.control
    rng = random.Random(2907)
    rows = []
    extra = (8, 16, 32, 40, 48, 56)
    try:
        for split, group_count in (("train", 24), ("dev", 6), ("test", 8)):
            for index in range(group_count):
                if split == "train":
                    width = 32 if index < 18 else (8, 16, 24)[(index-18) % 3]
                else:
                    width = 32 if index < group_count-2 else (12, 20)[index-(group_count-2)]
                group = f"{split}-{index:02d}"
                schedule = list(FIXTURES.items())
                rng.shuffle(schedule)
                records = {fixture: acquire(stream, fixture, control, index % 2 == 0)
                           for fixture, control in schedule}
                backpressure, paced = matched_windows(records["backpressure"], records["paced"], width, rng)
                group_rows = [backpressure, paced]
                for fixture in ("healthy", "paused", "stopped", "both"):
                    record = records[fixture]
                    group_rows.append(crop(record, *rng.choice(list(slices(record, width)))))
                # An additional independent raw capture teaches count changes at fixed cause.
                if index < (24 if split == "train" else 6):
                    record = acquire(stream, "paced", extra[index % len(extra)], False)
                    group_rows.append({**crop(record, *next(slices(record, 32))), "extra_count": True})
                for row in group_rows:
                    rows.append({**row, "id": len(rows), "split": split, "group": group,
                                 "extra_count": row.get("extra_count", False)})
                path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
            print(split, group_count, "matched groups", flush=True)
    finally:
        try:
            stream.control = original
        finally:
            stream.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path)
    collect(p.parse_args().out)
