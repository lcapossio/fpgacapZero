# SPDX-License-Identifier: Apache-2.0
"""Collect exact FPGA residuals for teacher-forced reply prefixes, with safe KV reuse."""
import argparse
import json
from pathlib import Path
import socket
import struct
import time


class Reader:
    def __init__(self, path):
        self.client = socket.socket(socket.AF_UNIX)
        self.client.settimeout(30)
        self.client.connect(path)
        self.stream = self.client.makefile("rwb")
        self.previous = []

    def close(self):
        self.stream.close()
        self.client.close()

    def generate(self, ids):
        count = min(48, 128 - len(ids))
        self.stream.write(f"G 0 {count} 151645 ".encode() +
                          " ".join(map(str, ids)).encode() + b"\n")
        self.stream.flush()
        output = []
        self.previous = []
        while True:
            line = self.stream.readline().decode().split()
            if line and line[0] == "T":
                output.append(int(line[1]))
            elif (line and line[0] == "E" and len(line) >= 11 and
                  int(line[3]) == len(output) and not int(line[4], 0) and
                  not int(line[8]) and not int(line[9]) and not int(line[10], 0)):
                return output
            else:
                raise RuntimeError(f"FPGA generation failed: {line}")

    def read(self, ids):
        # Use only the identical prefix held by this exclusive socket session.
        common = 0
        for a, b in zip(self.previous, ids[:-1]):
            if a != b:
                break
            common += 1
        self.stream.write(f"G {common} 0 151645 ".encode() +
                          " ".join(map(str, ids[common:])).encode() + b"\n")
        self.stream.flush()
        end = self.stream.readline().decode().split()
        if (len(end) < 11 or end[0] != "E" or int(end[2]) != len(ids) or int(end[3])
                or int(end[4], 0) or int(end[8]) or int(end[9]) or int(end[10], 0)
                or int(end[1], 0) & 6 != 6):
            raise RuntimeError(f"FPGA prefill failed: {end}")
        self.stream.write(b"F\n")
        self.stream.flush()
        values = []
        while True:
            line = self.stream.readline().decode().split()
            if line and line[0] == "V":
                values.append(int(line[1]))
            elif line and line[0] == "F" and int(line[1]) == len(values) == 2048:
                break
            else:
                raise RuntimeError(f"FPGA residual failed: {line}")
        self.previous = list(ids)
        return struct.pack("<2048i", *values)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--rows", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--generations", type=Path)
    args = parser.parse_args()
    rows = json.loads(args.rows.read_text())
    partial = args.out.with_suffix(".part")
    reader = Reader(args.socket)
    count = 0
    start = time.monotonic()
    try:
        with partial.open("wb") as out:
            for row in rows:
                ids = list(row["prompt"])
                for token in row["target"]:
                    out.write(reader.read(ids))
                    count += 1
                    ids.append(token)
                out.flush()
                print(f"row {row['id']} {row['split']} {row['kind']}: {count} residuals, {time.monotonic()-start:.1f}s", flush=True)
        partial.replace(args.out)
        if args.generations:
            results = []
            for row in rows:
                if row["split"] != "train":
                    results.append({"id": row["id"], "tokens": reader.generate(row["prompt"])})
                    args.generations.write_text(json.dumps(results), encoding="utf-8")
                    print(f"generated {row['split']} row {row['id']}", flush=True)
    finally:
        reader.close()


if __name__ == "__main__":
    main()
