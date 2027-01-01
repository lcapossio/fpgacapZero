# SPDX-License-Identifier: Apache-2.0
"""Make and apply a hash-checked, reversible decoder-only weight-image delta."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build(source, target, reference, out):
    out.mkdir(parents=True, exist_ok=True)
    report = json.loads(reference.read_text())
    spans = sorted(report["spans"], key=lambda r: r["offset"])
    size = (source / "image.bin").stat().st_size
    if size != (target / "image.bin").stat().st_size:
        raise ValueError("Model image size changed")
    items = []
    with (source / "image.bin").open("rb") as s, (target / "image.bin").open("rb") as t, (out / "spans.bin").open("wb") as data:
        cursor = 0
        for item in spans:
            offset, length = item["offset"], item["length"]
            if offset < cursor or offset + length > size:
                raise ValueError("Invalid span bounds")
            if s.read(offset-cursor) != t.read(offset-cursor):
                raise ValueError("Unlisted model image change")
            before, after = s.read(length), t.read(length)
            items.append(dict(offset=offset, length=length, before=hashlib.sha256(before).hexdigest(),
                              after=hashlib.sha256(after).hexdigest()))
            data.write(after)
            cursor = offset + length
        if s.read() != t.read():
            raise ValueError("Unlisted suffix change")
    files = ("model-residuals.bin", "expected.txt", "bonsai.json", "debug_fpga_live.py", "web_demo.html", "MANIFEST.sha256")
    for f in files:
        shutil.copy2(target/f, out/f)
    index = dict(source=sha(source/"image.bin"), target=sha(target/"image.bin"), size=size,
                 items=items, data_sha256=sha(out/"spans.bin"),
                 files={name:sha(out/name) for name in files})
    (out/"delta.json").write_text(json.dumps(index, indent=2), encoding="utf-8")


def apply(stage, delta):
    index = json.loads((delta/"delta.json").read_text())
    image = stage/"image.bin"
    if image.stat().st_size != index["size"] or sha(image) != index["source"]:
        raise ValueError("Staged model is not the expected source")
    if sha(delta/"spans.bin") != index["data_sha256"]:
        raise ValueError("Delta checksum mismatch")
    for file, expected in index["files"].items():
        if sha(delta/file) != expected:
            raise ValueError("Delta companion file checksum mismatch")
    payload = (delta/"spans.bin").read_bytes()
    backups = []
    cursor, previous_end = 0, 0
    with image.open("r+b") as out:
        for item in index["items"]:
            offset, length = item["offset"], item["length"]
            if offset < previous_end or offset + length > index["size"]:
                raise ValueError("Invalid span bounds")
            out.seek(offset)
            before = out.read(length)
            after = payload[cursor:cursor+length]
            if hashlib.sha256(before).hexdigest() != item["before"] or hashlib.sha256(after).hexdigest() != item["after"]:
                raise ValueError("Individual span checksum mismatch")
            backups.append((offset, before, after))
            cursor += length
            previous_end = offset + length
        if cursor != len(payload):
            raise ValueError("Unexpected trailing delta bytes")
        try:
            for offset, _, after in backups:
                out.seek(offset)
                out.write(after)
            out.flush()
            if sha(image) != index["target"]:
                raise ValueError("Merged candidate image checksum mismatch")
        except BaseException:
            for offset, before, _ in backups:
                out.seek(offset)
                out.write(before)
            out.flush()
            raise
    for file in index["files"]:
        shutil.copy2(delta/file, stage/file)
    print("Decoder image verified", index["target"], flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    for name in ("source", "target", "reference", "out"):
        b.add_argument("--"+name, type=Path, required=True)
    a = sub.add_parser("apply")
    a.add_argument("--stage", type=Path, required=True)
    a.add_argument("--delta", type=Path, required=True)
    args = p.parse_args()
    if args.command == "build":
        build(args.source, args.target, args.reference, args.out)
    else:
        apply(args.stage, args.delta)
