# SPDX-License-Identifier: Apache-2.0
"""Fresh FCAPZ captures with controlled pacing variations and held-out wording."""
import argparse
import json

from collect_reply_evidence import PROBES
from debug_dataset import FIXTURES, finding
from physical_stream import PhysicalStream


def collect():
    result = []
    stream = PhysicalStream()
    original = stream.control
    try:
        for split, repeats in (("train", 2), ("dev", 1), ("test", 1)):
            for fixture, default in FIXTURES.items():
                for repeat in range(repeats):
                    pacing = {"train": (8, 40), "dev": (24,), "test": (56,)}
                    control = pacing[split][repeat] if fixture=="paced" else default
                    stream.control = control
                    words = stream.capture(32)
                    obs = stream.observe(words)
                    if obs.control != control:
                        raise RuntimeError("Control changed during collection")
                    probes = [stream.capture_plan(plan) for plan in PROBES[fixture]]
                    if not all(p["matched"] for p in probes):
                        raise RuntimeError("Physical trigger verification failed")
                    facts = f"{finding(obs)} TVALID {obs.valid}/{obs.cycles}; TREADY {obs.ready}/{obs.cycles}."
                    facts += " ELA confirmed " + "; ".join(p["trigger"] for p in probes) + "."
                    result.append({"split":split,"fixture":fixture,"repeat":repeat,
                                   "control":control,"words":words,"probes":probes,
                                   "valid":obs.valid,"ready":obs.ready,"transfers":obs.transfers,
                                   "cycles":obs.cycles,"facts":facts})
    finally:
        try:
            stream.control = original
        finally:
            stream.close()
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",required=True)
    args=parser.parse_args()
    with open(args.out,"w",encoding="utf-8") as stream:
        json.dump(collect(),stream,indent=2)
