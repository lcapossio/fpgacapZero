# SPDX-License-Identifier: Apache-2.0
"""Decode held-out physical-FPGA reply outputs for paired evidence review."""
import argparse
import json
from pathlib import Path

from debug_train import post


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=Path, required=True)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18567)
    args = parser.parse_args()
    rows = {r["id"]: r for r in json.loads(args.rows.read_text())}
    base = {r["id"]:r["tokens"] for r in json.loads(args.base.read_text())}
    candidate = ({r["id"]:r["tokens"] for r in json.loads(args.candidate.read_text())}
                 if args.candidate else {})
    if candidate and set(base) != set(candidate):
        raise ValueError("Paired comparison requires the same held-out requests")

    def decode(ids):
        return post(args.port, "detokenize", {"tokens":[i for i in ids if i != 151645]}, timeout=10)["content"].strip()

    result = []
    for row_id in sorted(base):
        row = rows[row_id]
        item = {k:row[k] for k in ("id","split","fixture","kind","question","facts","reply")}
        item["base"] = decode(base[row_id])
        item["base_terminated"] = bool(base[row_id] and base[row_id][-1] == 151645)
        if candidate:
            item["candidate"] = decode(candidate[row_id])
            item["candidate_terminated"] = bool(candidate[row_id] and candidate[row_id][-1] == 151645)
        result.append(item)
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    for row in result:
        if row["split"] == "test":
            print(f"{row['id']} {row['kind']} {row['fixture']}\n  expected: {row['reply']}\n  base: {row['base']}\n  tuned: {row.get('candidate','')}")


if __name__ == "__main__":
    main()
