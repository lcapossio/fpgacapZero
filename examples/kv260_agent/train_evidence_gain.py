# SPDX-License-Identifier: Apache-2.0
"""Quantization-aware fine-tuning of the real final Q11 row gains on FPGA residuals.

The transformer, ternary output matrix, tokenizer and tool-policy residuals stay fixed.
Only a 4096-byte region of the existing model image is changed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

import numpy as np


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fit(rows_path, residual_path, stage, checkpoint, gguf_source, out, steps):
    import torch
    from torch.nn import functional as F

    sys.path.insert(0, str(gguf_source))
    import gguf

    torch.set_num_threads(6)
    torch.manual_seed(31)
    rows = json.loads(rows_path.read_text())
    raw = np.fromfile(residual_path, dtype="<i4").reshape(-1, 2048)
    labels = np.asarray([token for row in rows for token in row["target"]])
    splits = np.asarray([row["split"] for row in rows for _ in row["target"]])
    if len(raw) != len(labels):
        raise ValueError("Incomplete FPGA teacher-forced residual cache")
    info = json.loads((stage / "bonsai.json").read_text())
    if info["checkpoint_sha256"] != file_hash(checkpoint):
        raise ValueError("Checkpoint differs from the deployed stage")
    offset = info["generics"]["FIN_OFF0"]
    base_int = np.fromfile(stage / "image.bin", dtype="<i2", count=2048, offset=offset)
    reader = gguf.GGUFReader(checkpoint)
    tensors = {tensor.name: tensor for tensor in reader.tensors}
    checkpoint_gain = np.rint(tensors["output_norm.weight"].data * 2048).astype("<i2")
    np.testing.assert_array_equal(base_int, checkpoint_gain)
    base = torch.from_numpy(base_int.astype(np.float32) / 2048)
    values = torch.from_numpy(raw.astype(np.float32) / 2048)
    hidden = values * torch.rsqrt(values.square().mean(-1, keepdim=True) + 1e-6)
    target = torch.from_numpy(labels).long()
    masks = {split: torch.from_numpy(np.flatnonzero(splits == split))
             for split in ("train", "dev", "test")}
    embedding = tensors["token_embd.weight"]
    # Dequantize the actual fixed ternary output matrix in bounded chunks.
    head = torch.empty((len(embedding.data), 2048), dtype=torch.bfloat16)
    for start in range(0, len(head), 4096):
        end = min(start + 4096, len(head))
        block = gguf.dequantize(embedding.data[start:end], embedding.tensor_type)
        head[start:end] = torch.from_numpy(block.copy()).to(torch.bfloat16)
    gain = torch.nn.Parameter(base.clone())

    def quantized():
        q = torch.round(gain * 2048).clamp(-32767, 32767) / 2048
        return gain + (q - gain).detach()

    def activations(indices, weights):
        z = hidden[indices] * weights
        magnitude = z.abs().amax(dim=-1, keepdim=True).clamp_min(1e-12)
        # Simulate the accelerator's symmetric A8 output normalization.
        q = (z * 127 / magnitude).round().clamp(-127, 127) * magnitude / 127
        return (z + (q - z).detach()).to(torch.bfloat16)

    @torch.no_grad()
    def evaluate(indices, weights):
        correct, loss = 0, 0.
        for batch in indices.split(48):
            logits = F.linear(activations(batch, weights), head).float()
            loss += float(F.cross_entropy(logits, target[batch], reduction="sum"))
            correct += int((logits.argmax(-1) == target[batch]).sum())
        return {"correct": correct, "total": len(indices), "loss": loss / len(indices)}

    # Retain true teacher tokens and difficult competitors over all training positions.
    with torch.no_grad():
        candidates = [target[masks["train"]]]
        for batch in masks["train"].split(48):
            scores = F.linear(activations(batch, base), head).float()
            candidates.append(scores.topk(64, dim=-1).indices.flatten())
        columns = torch.cat(candidates).unique(sorted=True)
        subhead = head[columns]
    local = torch.searchsorted(columns, target[masks["train"]])
    optimizer = torch.optim.AdamW([gain], lr=0.008, weight_decay=0)
    before = evaluate(masks["dev"], base)
    history = [{"step": 0, **before}]
    best = (before["loss"], base.clone(), 0)
    print(f"Q11 output gains: {len(base)} trainable; {len(columns)} output competitor tokens", flush=True)
    print(history[-1], flush=True)
    for step in range(1, steps + 1):
        indices = torch.randint(len(local), (48,))
        batch = masks["train"][indices]
        optimizer.zero_grad()
        weights = quantized()
        logits = F.linear(activations(batch, weights), subhead).float()
        loss = F.cross_entropy(logits, local[indices]) + .08 * (weights - base).square().mean()
        loss.backward()
        optimizer.step()
        with torch.no_grad():
            gain.clamp_(-32767 / 2048, 32767 / 2048)
        if step % 75 == 0 or step == steps:
            weights = quantized().detach()
            score = evaluate(masks["dev"], weights)
            history.append({"step": step, **score})
            print(history[-1], flush=True)
            if score["loss"] < best[0]:
                best = (score["loss"], weights.clone(), step)

    selected = (best[1].numpy() * 2048).round().astype("<i2")
    output = out / "final-gain-q11.npy"
    np.save(output, selected)
    report = {"parameter": "output_norm.weight", "format": "signed Q11; A8 training approximation",
              "physical_residuals": len(raw), "examples": len(rows), "chosen_step": best[2],
              "changed_gains": int(np.sum(selected != base_int)), "image_offset": offset,
              "base_image_sha256": file_hash(stage / "image.bin"), "history": history,
              "dev_base": before, "dev_tuned": evaluate(masks["dev"], best[1]),
              "test_base": evaluate(masks["test"], base), "test_tuned": evaluate(masks["test"], best[1]),
              "candidate_checkpoint": str(output.name)}
    (out / "gain-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=Path, required=True)
    parser.add_argument("--residuals", type=Path, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--gguf-source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--steps", type=int, default=450)
    args = parser.parse_args()
    fit(args.rows, args.residuals, args.stage, args.checkpoint, args.gguf_source, args.out, args.steps)
