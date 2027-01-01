# SPDX-License-Identifier: Apache-2.0
"""Stage the final-gain-only candidate and generate independent integer-reference tokens."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

import numpy as np


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-stage", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--gain", type=Path, required=True)
    parser.add_argument("--calibration", type=Path, required=True)
    parser.add_argument("--bn3", type=Path, required=True)
    parser.add_argument("--gguf-source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.gguf_source.resolve()))
    sys.path.insert(0, str(args.bn3.resolve()))
    import gguf
    from tools.qwen3_full_reference import Qwen3Int, PROMPTS
    from tools.qwen3_full_stage import describe

    base_info = json.loads((args.base_stage / "bonsai.json").read_text())
    if digest(args.checkpoint) != base_info["checkpoint_sha256"]:
        raise ValueError("Base checkpoint differs from the deployed model")
    if digest(args.base_stage / "image.bin") != base_info["image_sha256"]:
        raise ValueError("Base model image differs from the deployed model")
    gain = np.load(args.gain, allow_pickle=False)
    if gain.shape != (2048,) or gain.dtype != np.dtype("<i2"):
        raise ValueError("Invalid Q11 gain checkpoint")
    args.out.mkdir(parents=True, exist_ok=True)
    candidate = args.out / "bonsai-evidence-q11.gguf"
    shutil.copyfile(args.checkpoint, candidate)
    checkpoint = gguf.GGUFReader(candidate, mode="r+")
    tensor = next(t for t in checkpoint.tensors if t.name == "output_norm.weight")
    tensor.data[:] = (gain.astype(np.float32) / 2048).astype(tensor.data.dtype)
    checkpoint.data.flush()
    del checkpoint

    stage = args.out / "stage"
    if stage.exists():
        raise ValueError("Candidate stage already exists")
    shutil.copytree(args.base_stage, stage)
    offset = base_info["generics"]["FIN_OFF0"]
    image = stage / "image.bin"
    with image.open("r+b") as out:
        out.seek(offset)
        out.write(gain.tobytes())
    with (args.base_stage / "image.bin").open("rb") as first, image.open("rb") as second:
        position = 0
        while True:
            a, b = first.read(1 << 20), second.read(1 << 20)
            if len(a) != len(b):
                raise ValueError("Candidate model size changed")
            if not a:
                break
            if a != b:
                lo, hi = max(0, offset-position), min(len(a), offset+gain.nbytes-position)
                if hi <= lo or a[:lo] != b[:lo] or a[hi:] != b[hi:]:
                    raise ValueError("Weights changed outside the final gain region")
            position += len(a)

    reader = gguf.GGUFReader(candidate)
    im, tensors = describe(reader, 128)
    with np.load(args.calibration, allow_pickle=False) as archive:
        calibration = dict(archive)
    calibration["g_final"] = gain
    print("Loading independent integer reference", flush=True)
    model = Qwen3Int(im.meta, calibration, tensors)
    residual_file = (stage / "model-residuals.bin").read_bytes()
    positions, width = np.frombuffer(residual_file[:8], dtype="<u4")
    records = np.frombuffer(residual_file[8:], dtype="<i4").reshape(positions, width+1)
    trace = {}
    model.forward(records[:, 0], trace=trace, want_logits=False)
    np.testing.assert_array_equal(trace[f"L{im.L - 1}.x"], records[:, 1:])
    print(f"Unchanged transformer: {positions} positions × {width} exact residual words", flush=True)
    eos = base_info["eos"]
    expected = []
    for prompt, ids in PROMPTS:
        output = model.generate(ids, 6, stop=eos)[len(ids):]
        if len(output) < 5:
            raise RuntimeError("Candidate no longer supports the existing stop/resume check")
        expected.append({"prompt": prompt, "ids": ids, "generated": output})
        print(prompt, output, flush=True)
    (stage / "expected.txt").write_text(
        "".join(f"6\t{' '.join(map(str,r['ids']))}\t{' '.join(map(str,r['generated']))}\n" for r in expected),
        encoding="ascii", newline="\n")

    info = {**base_info, "image_sha256": digest(image), "checkpoint_sha256": digest(candidate),
            "evidence_reply_tuning": {"base_image_sha256": base_info["image_sha256"],
                                      "base_checkpoint_sha256": base_info["checkpoint_sha256"],
                                      "offset": offset, "bytes": gain.nbytes}}
    (stage / "bonsai.json").write_text(json.dumps(info, indent=2)+"\n", encoding="utf-8")
    manifest = stage / "MANIFEST.sha256"
    names = [line.split(None, 1)[1].strip().lstrip("*") for line in manifest.read_text().splitlines()]
    manifest.write_text("".join(f"{digest(stage/name)}  {name}\n" for name in names),
                        encoding="ascii", newline="\n")
    (args.out / "reference-report.json").write_text(
        json.dumps({"exact_residual_words": int(positions*width), "only_gain_region_changed": True,
                    "image_size": image.stat().st_size, "cases": expected, "info": info}, indent=2),
        encoding="utf-8")
    print("Candidate manifest and integer reference ready", flush=True)


if __name__ == "__main__":
    main()
