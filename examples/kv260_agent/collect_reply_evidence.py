# SPDX-License-Identifier: Apache-2.0
"""Collect real FCAPZ endpoint controls, waveforms and independent triggered captures."""
import argparse
import json

from debug_dataset import FIXTURES, finding
from physical_stream import PhysicalStream
from probe_investigation import PLANS


PROBES = {
    "healthy": ("transfer", "state"),
    "paused": ("stall", "receiver_state"),
    "stopped": ("idle", "source_state"),
    "both": ("quiescent", "state"),
    "backpressure": ("stall", "receiver_state"),
    "paced": ("idle", "source_state"),
}


def collect():
    stream = PhysicalStream()
    original = stream.control
    records = []
    try:
        for split, repeats in (("train", 3), ("dev", 1), ("test", 1)):
            for fixture, control in FIXTURES.items():
                stream.control = control
                for repeat in range(repeats):
                    words = stream.capture(32)
                    observation = stream.observe(words)
                    if observation.control != control:
                        raise RuntimeError("Fixture control changed")
                    probes = [stream.capture_plan(choice) for choice in PROBES[fixture]]
                    if not all(probe["matched"] for probe in probes):
                        raise RuntimeError(f"Unable to verify {fixture} with two physical probe banks")
                    facts = f"{finding(observation)} TVALID {observation.valid}/{observation.cycles}; TREADY {observation.ready}/{observation.cycles}."
                    facts += " ELA confirmed " + "; ".join(p["trigger"] for p in probes) + "."
                    records.append({"split": split, "fixture": fixture, "repeat": repeat,
                                    "control": control, "words": words, "probes": probes,
                                    "valid": observation.valid, "ready": observation.ready,
                                    "transfers": observation.transfers, "cycles": observation.cycles,
                                    "facts": facts})
    finally:
        try:
            stream.control = original
        finally:
            stream.close()
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    with open(args.out, "w", encoding="utf-8") as out:
        json.dump(collect(), out, indent=2)
