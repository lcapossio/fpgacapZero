# SPDX-License-Identifier: Apache-2.0
"""Acquire independent physical FCAPZ windows for decoder-adapter training."""
import argparse
import json
import random
from pathlib import Path

from collect_reply_evidence import PROBES
from debug_dataset import FIXTURES, finding
from physical_stream import PhysicalStream


def collect(path):
    stream = PhysicalStream()
    original = stream.control
    records = []
    rng = random.Random(7042)
    try:
        for split, repeat, pacing in (("train", 12, (8, 16, 32, 48)),
                                     ("dev", 4, (24,)), ("test", 3, (40, 56))):
            schedule = [(fixture, pacing[i % len(pacing)] if fixture == "paced" else control)
                        for fixture, control in FIXTURES.items() for i in range(repeat)]
            rng.shuffle(schedule)
            for fixture, control in schedule:
                stream.control = control
                words = stream.capture(32)
                obs = stream.observe(words)
                probes = []
                # When both endpoints are disabled the level can be static
                # before the comparator arms; retain independent bank-0 and
                # bank-1 captures without requiring the quiescent trigger.
                plans = ("state",) if fixture == "both" else PROBES[fixture]
                for plan in plans:
                    for attempt in range(3):
                        probe = stream.capture_plan(plan)
                        if probe["matched"]:
                            break
                    if not probe["matched"]:
                        raise RuntimeError(f"Trigger {plan} did not match for {fixture} control {control}: "
                                           f"V={obs.valid} R={obs.ready} beats={obs.transfers} words={words[:4]}")
                    probes.append(probe)
                if obs.control != control:
                    raise RuntimeError("FCAPZ capture control verification failed")
                facts = f"{finding(obs)} TVALID {obs.valid}/{obs.cycles}; TREADY {obs.ready}/{obs.cycles}."
                facts += " ELA confirmed " + "; ".join(p["trigger"] for p in probes) + "."
                records.append(dict(id=len(records), split=split, fixture=fixture, control=control,
                                    words=words, probes=probes, valid=obs.valid, ready=obs.ready,
                                    transfers=obs.transfers, cycles=obs.cycles, facts=facts))
                path.write_text(json.dumps(records, indent=2), encoding="utf-8")
            print(split, len(schedule), "physical captures", flush=True)
    finally:
        try:
            stream.control = original
        finally:
            stream.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path)
    collect(p.parse_args().out)
