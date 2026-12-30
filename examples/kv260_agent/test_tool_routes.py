# SPDX-License-Identifier: Apache-2.0
"""Score unexecuted tool choices from the physical Bonsai engine."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.stage))
    from bonsai_dialogue import Model
    from route_contrasts import HOLDOUT

    model = Model(args.stage, args.stage / "bonsai.sock")
    results = []
    for case in HOLDOUT:
        actual, timing = model.ask(case.question, case.history, case.observations)
        results.append({**asdict(case), "actual": actual, "timing": timing})
        print(f"{len(results):2} {'PASS' if actual == case.expected else 'MISS'} "
              f"{case.expected:10} {actual:10} {case.question}", flush=True)
        report = {"correct": sum(row["actual"] == row["expected"] for row in results),
                  "completed": len(results), "total": len(HOLDOUT), "cases": results}
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Physical Bonsai scored {report['correct']}/{report['total']}", flush=True)


if __name__ == "__main__":
    main()
