# SPDX-License-Identifier: Apache-2.0
"""Generate complete held-out replies from a candidate on the physical FPGA."""
import argparse
import json
from pathlib import Path

from collect_reply_residuals import Reader


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--rows", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows = json.loads(args.rows.read_text())
    reader = Reader(args.socket)
    results = []
    try:
        for row in rows:
            if row["split"] == "train":
                continue
            output = reader.generate(row["prompt"])
            results.append({"id": row["id"], "tokens": output})
            args.out.write_text(json.dumps(results), encoding="utf-8")
            print(row["split"], row["id"], len(output), flush=True)
    finally:
        reader.close()


if __name__ == "__main__":
    main()
