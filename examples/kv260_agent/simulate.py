# SPDX-License-Identifier: Apache-2.0
"""Run real ELA and EIO RTL and export captured debug episodes as JSONL."""

import argparse
import json
from pathlib import Path
import subprocess

from evidence import DEFAULT_REQUEST, Evidence, verify_recovery

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RTL = ("fcapz_ela_axi", "fcapz_axil_regbus", "fcapz_eio_axil", "fcapz_eio", "fcapz_seam_lock",
       "fcapz_ela", "trig_compare", "dpram", "reset_sync", "dff_sync", "dff_reg_sync")
CASES = ("report_healthy", "resume_consumer", "start_source", "inspect_again")
SPLITS = ("train",) * 6 + ("dev",) * 3 + ("test",) * 3 + ("board",)
REQUESTS = {
    "train": "The packet count looks stuck. Diagnose the stream.",
    "dev": "Check why no new packets seem to be arriving.",
    "test": "Is the stream stalled? Find the next step.",
    "board": DEFAULT_REQUEST,
}


def run(out):
    out.mkdir(parents=True, exist_ok=True)
    binary = out / "fixture.vvp"
    sources = [HERE / name for name in ("stream_fixture_tb.sv", "stream_fixture.v", "kv260_agent_debug.v")]
    sources.extend(ROOT / "rtl" / f"{name}.v" for name in RTL)
    subprocess.run(["iverilog", "-g2012", "-I", str(ROOT / "rtl"), "-s", "stream_fixture_tb",
                    "-o", str(binary), *map(str, sources)], check=True)
    with (out / "fixture.log").open("w", encoding="utf-8") as log:
        subprocess.run(["vvp", str(binary)], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=30)

    episodes = {}
    for line in (out / "fixture.log").read_text(encoding="utf-8").splitlines():
        if not line.startswith(("BEFORE ", "AFTER ")):
            continue
        phase, variant, fault, status, *samples = line.split()
        variant, fault = int(variant), int(fault)
        status = int(status, 16)
        words = [int(word, 16) for word in samples]
        split = SPLITS[variant]
        key = (variant, fault)
        if phase == "BEFORE":
            episodes[key] = {"id": f"{variant}-{fault}", "split": split, "request": REQUESTS[split],
                             "action": CASES[fault], "status": status, "before": words}
        else:
            episodes[key].update(after_status=status, after=words)

    expected = len(SPLITS) * len(CASES)
    if len(episodes) != expected:
        raise RuntimeError(f"Expected {expected} episodes, got {len(episodes)}")
    recoveries = 0
    for (variant, fault), row in episodes.items():
        evidence = Evidence.from_words(row["before"], row["status"])
        expected_length = 16 if row["split"] == "board" else 8 + variant % 4 * 4
        if (row["status"] & 3) != fault or evidence.samples != expected_length:
            raise RuntimeError(f"Incorrect fixture state in episode {row['id']}")
        if fault in (1, 2) and (
            not evidence.allows_write(row["action"]) or not verify_recovery(row["after"], row["after_status"])
        ):
            raise RuntimeError(f"Invalid recovery episode {row['id']}")
        recoveries += fault in (1, 2)
        if fault == 0 and evidence.transfers < 2:
            raise RuntimeError(f"Invalid healthy episode {row['id']}")
        if fault == 3 and evidence.transfers:
            raise RuntimeError(f"Unexpected transfers in episode {row['id']}")

    path = out / "episodes.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in episodes.values()), encoding="utf-8")
    print(f"{len(episodes)} AXI/ELA episodes, including {recoveries} verified recoveries: {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "build" / "kv260_agent")
    run(parser.parse_args().out.resolve())
