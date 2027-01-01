# SPDX-License-Identifier: Apache-2.0
"""Merge projected LoRA weights into existing DDR spans and build integer parity fixtures."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

import numpy as np


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main(a):
    sys.path.insert(0, str(a.gguf_source.resolve()))
    sys.path.insert(0, str(a.bn3.resolve()))
    import gguf
    from bonsai.qwen3 import Qwen3FullImage, pack_grouped_half_dict, unpack_q2_0
    from tools.qwen3_full_stage import describe, RESIDUAL_TOKENS
    from tools.qwen3_full_reference import Qwen3Int, PROMPTS

    info = json.loads((a.base_stage / "bonsai.json").read_text())
    if sha(a.checkpoint) != info["checkpoint_sha256"] or sha(a.base_stage / "image.bin") != info["image_sha256"]:
        raise ValueError("Stage and checkpoint hashes disagree")
    if sha(a.vocabulary_patch) != info["raw_vocabulary_tuning"]["projection_sha256"]:
        raise ValueError("Untied vocabulary patch differs from base")
    patch = dict(np.load(a.patch, allow_pickle=False))
    if str(patch["base_image_sha256"]) != info["image_sha256"] or not np.array_equal(patch["layers"], [26, 27]):
        raise ValueError("Unexpected adapter base or layers")
    reader = gguf.GGUFReader(a.checkpoint)
    _, tensors = describe(reader, 128)
    im = Qwen3FullImage(info["meta"])
    dictionary = np.fromfile(a.base_stage / "dict.bin", dtype="<u4")
    values = [(dictionary[8+i*1024:8+i*1024+int(dictionary[3+i])] & 0x7fff).astype(np.int64) for i in range(2)]
    im.set_dictionary(*values)
    a.out.mkdir(parents=True, exist_ok=True)
    stage = a.out / "stage"
    if stage.exists():
        raise ValueError("Candidate already exists")
    shutil.copytree(a.base_stage, stage)
    spans = []
    merged = {}
    with (stage / "image.bin").open("r+b") as image:
        for layer in patch["layers"]:
            li = int(layer)
            prefix = f"L{li}"
            base_t, base_s = unpack_q2_0(tensors[f"blk.{li}.ffn_down.weight"].data)
            trits, scales = patch[prefix + "_trits"], patch[prefix + "_scales_q15"]
            if trits.shape != base_t.shape or scales.shape != base_s.shape or not np.isin(trits, [-1, 0, 1]).all():
                raise ValueError("Invalid ternary adapter shape or values")
            if not np.array_equal(scales, np.rint(base_s.astype(np.float32)*32768)) or not np.isin(scales, values[1]).all():
                raise ValueError("Adapter changed a fixed dictionary scale")
            # Independently recompute the merged trits from LoRA A/B.
            delta = patch[prefix + "_b"] @ patch[prefix + "_a"]
            scale = base_s.astype(np.float32)[..., None]
            recomputed = np.rint((base_t.astype(np.float32)*scale + delta.reshape(base_t.shape)) /
                                 np.maximum(scale, 1e-9)).clip(-1, 1)
            recomputed = np.where(scale > 0, recomputed, base_t)
            # BLAS summation may differ at exact quantizer boundaries. The
            # saved projected trits, which passed the forward loss, own ties.
            if np.count_nonzero(recomputed != trits) > 32:
                raise ValueError("Saved trits disagree with independently merged factors")
            merged[li] = (trits, base_s)
            for port in range(2):
                pos = im.b_off[li][port]
                for item in im.matrix_items("B", port):
                    if item[0] == "raw":
                        pos += item[1]
                        continue
                    _, name, groups, compact = item
                    length = compact * 7 // 8
                    if name == "down_proj":
                        lo, hi = im.half(len(trits), port)
                        original = pack_grouped_half_dict(base_t[lo:hi], base_s[lo:hi], im.dict_index[1])
                        replacement = pack_grouped_half_dict(trits[lo:hi], base_s[lo:hi], im.dict_index[1])
                        if len(original) != length or len(replacement) != length:
                            raise ValueError("DDR span length changed")
                        image.seek(pos)
                        if image.read(length) != original:
                            raise ValueError(f"Original layer {li} port {port} packing mismatch")
                        image.seek(pos)
                        image.write(replacement)
                        spans.append(dict(layer=li, port=port, offset=pos, length=length,
                                          changed_bytes=int(np.count_nonzero(np.frombuffer(original, dtype=np.uint8) !=
                                                                            np.frombuffer(replacement, dtype=np.uint8)))))
                    pos += length
                if pos - im.b_off[li][port] != im.b_len[port]:
                    raise ValueError("Span layout mismatch")
    original = np.memmap(a.base_stage / "image.bin", dtype=np.uint8, mode="r")
    candidate = np.memmap(stage / "image.bin", dtype=np.uint8, mode="r")
    if len(original) != len(candidate) or len(candidate) != im.kv_off:
        raise ValueError("Model size changed")
    cursor = 0
    for span in sorted(spans, key=lambda s: s["offset"]):
        off = span["offset"]
        if not np.array_equal(original[cursor:off], candidate[cursor:off]):
            raise ValueError("Unexpected image edit outside LoRA spans")
        cursor = off + span["length"]
    if not np.array_equal(original[cursor:], candidate[cursor:]):
        raise ValueError("Unexpected image suffix edit")
    del original, candidate
    print("Packed and byte-verified", len(spans), "two-port decoder spans", flush=True)
    cal = dict(np.load(a.calibration, allow_pickle=False))
    cal["g_final"] = np.fromfile(stage / "image.bin", dtype="<i2", offset=im.final_off[0], count=im.dm)
    model = Qwen3Int(im.meta, cal, tensors)
    for li, (t, s) in merged.items():
        model.d[f"L{li}.down_proj.trits"] = t
        model.d[f"L{li}.down_proj.scales"] = s
    vocab = dict(np.load(a.vocabulary_patch, allow_pickle=False))
    for chunk, (t, s) in enumerate(model.head_weights):
        start = chunk * im.HEAD_CHUNK
        selected = np.flatnonzero((vocab["tokens"] >= start) & (vocab["tokens"] < start + len(t)))
        local = vocab["tokens"][selected].astype(np.int64) - start
        t[local] = vocab["trits"][selected]
        s[local] = (vocab["scales_q15"][selected].astype(np.float32)/32768).astype(np.float16)
    trace = {}
    ids = np.asarray(RESIDUAL_TOKENS, dtype="<u4")
    model.forward(ids, trace=trace, want_logits=False)
    residuals = trace["L27.x"].astype("<i4")
    with (stage / "model-residuals.bin").open("wb") as out:
        out.write(np.asarray(residuals.shape, dtype="<u4").tobytes())
        for token, residual in zip(ids, residuals):
            out.write(token.tobytes())
            out.write(residual.tobytes())
    cases = []
    for prompt, ids in PROMPTS:
        generated = model.generate(ids, 6, stop=info["eos"])[len(ids):]
        if len(generated) < 5:
            raise RuntimeError("Insufficient reference tokens for the existing stop/resume parity suite")
        cases.append(dict(prompt=prompt, ids=ids, generated=generated))
        print(prompt, generated, flush=True)
    (stage / "expected.txt").write_text("".join(f"6\t{' '.join(map(str, c['ids']))}\t{' '.join(map(str, c['generated']))}\n"
                                                 for c in cases), encoding="ascii", newline="\n")
    info["decoder_lora_tuning"] = dict(base_image_sha256=info["image_sha256"], patch_sha256=sha(a.patch),
                                       layers=[26, 27], rank=int(patch["rank"]), step=int(patch["step"]), spans=spans)
    info["image_sha256"] = sha(stage / "image.bin")
    (stage / "bonsai.json").write_text(json.dumps(info, indent=2)+"\n", encoding="utf-8")
    for name in ("debug_fpga_live.py", "web_demo.html"):
        shutil.copy2(Path(__file__).resolve().parent / name, stage / name)
    names = [line.split(None, 1)[1].strip().lstrip("*") for line in (stage / "MANIFEST.sha256").read_text().splitlines()]
    (stage / "MANIFEST.sha256").write_text("".join(f"{sha(stage/name)}  {name}\n" for name in names), encoding="ascii", newline="\n")
    report = dict(image_size=im.kv_off, reference_residual_words=int(residuals.size), spans=spans, cases=cases, info=info)
    (a.out / "reference-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Prepared independent integer reference and unchanged-size model image", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("base-stage", "checkpoint", "vocabulary-patch", "patch", "calibration", "bn3", "gguf-source", "out"):
        p.add_argument("--"+name, type=Path, required=True)
    main(p.parse_args())
