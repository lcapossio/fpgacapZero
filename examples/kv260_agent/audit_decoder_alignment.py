# SPDX-License-Identifier: Apache-2.0
"""Compare simulated decoder decisions with physical FPGA residuals and both vocabulary heads."""
import argparse
import json
from pathlib import Path
import sys

import numpy as np
import torch

from train_decoder_qat import Corpus, Decoder, linear, sha


@torch.no_grad()
def audit(a):
    sys.path.insert(0, str(a.bn3.resolve()))
    sys.path.insert(0, str(a.gguf_source.resolve()))
    import gguf
    from bonsai.numerics import absmax_codes
    from bonsai.qwen3 import grouped_scores, unpack_q2_0

    torch.set_num_threads(a.threads)
    info = json.loads((a.stage / "bonsai.json").read_text())
    if sha(a.checkpoint) != info["checkpoint_sha256"] or sha(a.vocabulary_patch) != info["raw_vocabulary_tuning"]["projection_sha256"]:
        raise ValueError("Base hashes do not match physical model")
    tensors = {t.name: t for t in gguf.GGUFReader(a.checkpoint).tensors}
    calibration = dict(np.load(a.calibration, allow_pickle=False))
    a.rank = 16
    model = Decoder(a, tensors, calibration, unpack_q2_0)
    fit = json.loads(a.rows.read_text())
    rows = json.loads(a.alignment_rows.read_text())
    lookup = {r["id"]: i for i, r in enumerate(fit)}
    corpus = Corpus(fit, a.cache)
    actual = np.fromfile(a.residuals, dtype="<i4").reshape(-1, 2048)
    if len(actual) != sum(len(r["target"]) for r in rows):
        raise ValueError("Physical residual count mismatch")
    emb = tensors["token_embd.weight"]
    head = torch.empty((len(emb.data), 2048), dtype=torch.bfloat16)
    for start in range(0, len(head), 4096):
        t, s = unpack_q2_0(emb.data[start:start+4096])
        head[start:start+len(t)] = torch.from_numpy((t*s[..., None].astype(np.float32)).reshape(len(t), -1)).to(torch.bfloat16)
    patch = dict(np.load(a.vocabulary_patch, allow_pickle=False))
    revised_tokens = patch["tokens"].astype(np.int64)
    revised_scales = (patch["scales_q15"].astype(np.float32)/32768).astype(np.float16)
    revised_weights = (patch["trits"]*revised_scales[..., None].astype(np.float32)).reshape(-1, 2048)
    head_patch = torch.from_numpy(revised_weights).to(torch.bfloat16)
    gain = np.fromfile(a.stage / "image.bin", dtype="<i2", count=2048, offset=info["generics"]["FIN_OFF0"])
    codes, _ = absmax_codes(actual.astype(np.int64)*gain.astype(np.int64))

    # The full-head BF16 shortlist is rescored using exact integer group dots;
    # physical first-token generation independently checks the resulting argmax.
    candidates = linear(torch.from_numpy(codes.astype(np.float32)), head).topk(32, dim=-1).indices.numpy()
    revised_logits = linear(torch.from_numpy(codes.astype(np.float32)), head_patch)
    candidates = np.concatenate((candidates, revised_tokens[revised_logits.topk(16, dim=-1).indices.numpy()]), axis=1)
    original_argmax, edited_argmax = [], []
    for code, choices in zip(codes, candidates):
        choices = np.unique(choices)
        t, s = unpack_q2_0(emb.data[choices])
        old = grouped_scores(code, t, s)
        original_argmax.append(int(choices[old.argmax()]))
        for position in np.flatnonzero(np.isin(choices, revised_tokens)):
            edit = int(np.flatnonzero(revised_tokens == choices[position])[0])
            t[position], s[position] = patch["trits"][edit], revised_scales[edit]
        new = grouped_scores(code, t, s)
        edited_argmax.append(int(choices[new.argmax()]))

    head[revised_tokens] = head_patch
    offset = 0
    result = []
    for row in rows:
        index = lookup[row["id"]]
        x, target, _ = corpus.batch([index])
        h = model(x, adapted=False)[target != -1][:len(row["target"])]
        simulated = linear(h, head).argmax(-1).tolist()
        count = len(simulated)
        for i in range(count):
            result.append(dict(row=row["id"], fixture=row["fixture"], step=i, target=row["target"][i],
                               simulator=simulated[i], physical_edited_head=edited_argmax[offset+i],
                               physical_original_head=original_argmax[offset+i]))
        offset += count
    baseline = dict(samples=len(result), simulator_agreement=sum(r["simulator"] == r["physical_edited_head"] for r in result),
                    original_head_correct=sum(r["physical_original_head"] == r["target"] for r in result),
                    edited_head_correct=sum(r["physical_edited_head"] == r["target"] for r in result),
                    simulator_correct=sum(r["simulator"] == r["target"] for r in result))
    a.out.write_text(json.dumps(dict(summary=baseline, positions=result), indent=2), encoding="utf-8")
    print(json.dumps(baseline), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("rows", "alignment-rows", "cache", "residuals", "stage", "checkpoint", "calibration", "vocabulary-patch", "bn3", "gguf-source", "out"):
        p.add_argument("--"+name, type=Path, required=True)
    p.add_argument("--threads", type=int, default=6)
    audit(p.parse_args())
