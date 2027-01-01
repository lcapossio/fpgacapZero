# SPDX-License-Identifier: Apache-2.0
"""Train QAT LoRA in two Qwen3 decoder blocks with hardware-representable merges."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def ste(original, projected):
    return original + (projected - original).detach()


def a8(x):
    scale = x.detach().abs().amax(dim=-1, keepdim=True).clamp_min(1e-9) / 127
    return ste(x, (x / scale).round().clamp(-127, 127) * scale)


def q11(x):
    return ste(x, (x * 2048).round().clamp(-(1 << 23), (1 << 23)-1) / 2048)


def fixed_kv(x, factor):
    return ste(x, (x * factor).round().clamp(-127, 127) / factor)


def rms(x, gain, eps):
    return x * torch.rsqrt(x.square().mean(-1, keepdim=True) + eps) * gain


def linear(x, weight):
    return F.linear(x.to(torch.bfloat16), weight.to(torch.bfloat16)).float()


class TernaryLoRA(nn.Module):
    """A low-rank update merged and rounded in the original 64-weight groups."""
    def __init__(self, trits, scales, rank):
        super().__init__()
        self.register_buffer("base_trits", torch.from_numpy(trits.astype(np.int8)))
        self.register_buffer("scales", torch.from_numpy(scales.astype(np.float32)))
        base = self.base_trits.float() * self.scales.unsqueeze(-1)
        self.register_buffer("base", base.flatten(1))
        self.register_buffer("base_bf16", self.base.to(torch.bfloat16))
        self.rank = rank
        self.a = nn.Parameter(torch.empty(rank, self.base.shape[1]))
        self.b = nn.Parameter(torch.zeros(self.base.shape[0], rank))
        nn.init.kaiming_uniform_(self.a, a=5 ** .5)

    def weights(self):
        delta = self.b @ self.a
        effective = (self.base + delta).reshape_as(self.base_trits)
        scale = self.scales.unsqueeze(-1)
        trits = (effective / scale.clamp_min(1e-9)).round().clamp(-1, 1)
        trits = torch.where(scale > 0, trits, self.base_trits.float())
        return ste(effective, trits * scale).flatten(1), trits

    def forward(self, x, adapted):
        if adapted:
            w, _ = self.weights()
        else:
            w = self.base_bf16
        return linear(x, w)

    def penalty(self):
        # Factor regularization discourages gratuitously large merged deltas.
        return self.a.square().mean() + self.b.square().mean()


class Block(nn.Module):
    def __init__(self, layer, tensors, calibration, unpack, rank):
        super().__init__()
        self.layer = layer
        self.eps = float(calibration["eps_int"]) / 2048**2
        prefix = f"blk.{layer}."
        for name, frac in (("attn_norm", 7), ("ffn_norm", 7), ("attn_q_norm", 11), ("attn_k_norm", 8)):
            gain = tensors[prefix + name + ".weight"].data.astype(np.float32)
            self.register_buffer(name, torch.from_numpy(np.rint(gain * 2**frac) / 2**frac))
        for name in ("attn_q", "attn_k", "attn_v", "attn_output", "ffn_gate", "ffn_up", "ffn_down"):
            trits, scales = unpack(tensors[prefix + name + ".weight"].data)
            if name == "ffn_down":
                self.down = TernaryLoRA(trits, scales, rank)
            else:
                dense = (trits * scales[..., None].astype(np.float32)).reshape(len(trits), -1)
                self.register_buffer(name, torch.from_numpy(dense).to(torch.bfloat16))
        for name in ("kq", "vq"):
            factor = np.ldexp(calibration[name + "_m"][layer].astype(np.float64),
                              11 - calibration[name + "_s"][layer].astype(int))
            self.register_buffer(name + "_factor", torch.from_numpy(factor.astype(np.float32))[None, :, None, None])

    def attention_projection(self, x, name, adapted):
        return linear(x, getattr(self, name))

    def forward(self, x, cos, sin, adapted):
        batch, n, _ = x.shape
        normalized = a8(rms(x, self.attn_norm, self.eps))
        q = q11(self.attention_projection(normalized, "attn_q", adapted)).reshape(batch, n, 16, 128).transpose(1, 2)
        k = q11(self.attention_projection(normalized, "attn_k", adapted)).reshape(batch, n, 8, 128).transpose(1, 2)
        v = q11(self.attention_projection(normalized, "attn_v", adapted)).reshape(batch, n, 8, 128).transpose(1, 2)

        def rope(value):
            half = value.shape[-1] // 2
            rotated = torch.cat((-value[..., half:], value[..., :half]), -1)
            return q11(value * cos + rotated * sin)

        q = a8(rope(q11(rms(q, self.attn_q_norm, self.eps))))
        k = fixed_kv(rope(q11(rms(k, self.attn_k_norm, self.eps))), self.kq_factor)
        v = fixed_kv(v, self.vq_factor)
        attention = F.scaled_dot_product_attention(q, k.repeat_interleave(2, dim=1),
                                                   v.repeat_interleave(2, dim=1), is_causal=True)
        x = q11(x + q11(self.attention_projection(a8(q11(attention.transpose(1, 2).reshape(batch, n, 2048))), "attn_output", adapted)))
        post = a8(rms(x, self.ffn_norm, self.eps))
        gate = q11(linear(post, self.ffn_gate))
        up = q11(linear(post, self.ffn_up))
        product = a8(q11(F.silu(gate) * up))
        return q11(x + q11(self.down(product, adapted)))


class Decoder(nn.Module):
    def __init__(self, args, tensors, calibration, unpack, blocks=None):
        super().__init__()
        self.blocks = nn.ModuleList(blocks if blocks is not None else
                                    [Block(layer, tensors, calibration, unpack, args.rank) for layer in (26, 27)])
        self.eps = float(calibration["eps_int"]) / 2048**2
        info = json.loads((args.stage / "bonsai.json").read_text())
        gain = np.fromfile(args.stage / "image.bin", dtype="<i2", count=2048, offset=info["generics"]["FIN_OFF0"])
        self.register_buffer("gain", torch.from_numpy(gain.astype(np.float32) / 2048))
        for name in ("cos", "sin"):
            raw = calibration["rope_" + name].astype(np.float32) / 16384
            self.register_buffer(name, torch.from_numpy(np.tile(raw, (1, 2)))[None, None])

    def forward(self, x, adapted=True):
        x = q11(x)
        for block in self.blocks:
            x = block(x, self.cos[:, :, :x.shape[1]], self.sin[:, :, :x.shape[1]], adapted)
        return a8(rms(x, self.gain, self.eps))


class Corpus:
    def __init__(self, rows, cache):
        self.rows = rows
        self.lengths = [len(r["prompt"]) + len(r["target"]) - 1 for r in rows]
        self.offsets = np.cumsum([0, *self.lengths])
        self.cache = np.memmap(cache, dtype="<f4", mode="r", shape=(int(self.offsets[-1]), 2048))
        if cache.stat().st_size != self.cache.size * 4:
            raise ValueError("Incomplete frozen-prefix cache")

    def batch(self, indices):
        n = max(self.lengths[i] for i in indices)
        features = torch.zeros(len(indices), n, 2048)
        targets = torch.full((len(indices), n), -1, dtype=torch.long)
        weights = torch.zeros(len(indices), n)
        for j, i in enumerate(indices):
            r = self.rows[i]
            length = self.lengths[i]
            features[j, :length] = torch.from_numpy(self.cache[self.offsets[i]:self.offsets[i+1]].copy())
            targets[j, len(r["prompt"])-1:length] = torch.tensor(r["target"])
            weights[j, len(r["prompt"])-1:length] = 1
            # The beginning of a diagnosis determines its cause; give the
            # discriminating prefix more weight than repeated boilerplate.
            if r["kind"] == "diagnosis":
                weights[j, len(r["prompt"])-1:min(length, len(r["prompt"])+5)] = 3
        return features, targets, weights


def train(args):
    sys.path.insert(0, str(args.gguf_source.resolve()))
    sys.path.insert(0, str(args.bn3.resolve()))
    import gguf
    from bonsai.qwen3 import unpack_q2_0

    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    torch.manual_seed(814)
    rng = np.random.default_rng(814)
    info = json.loads((args.stage / "bonsai.json").read_text())
    if sha(args.checkpoint) != info["checkpoint_sha256"] or sha(args.stage / "image.bin") != info["image_sha256"]:
        raise ValueError("Training base differs from the deployed checkpoint")
    if sha(args.vocabulary_patch) != info["raw_vocabulary_tuning"]["projection_sha256"]:
        raise ValueError("Untied output projection differs from the deployed checkpoint")
    reader = gguf.GGUFReader(args.checkpoint)
    tensors = {t.name: t for t in reader.tensors}
    calibration = dict(np.load(args.calibration, allow_pickle=False))
    model = Decoder(args, tensors, calibration, unpack_q2_0)
    rows = json.loads(args.rows.read_text())
    if any(r["split"] not in ("train", "dev") for r in rows):
        raise ValueError("Held-out test evidence cannot enter fitting")
    corpus = Corpus(rows, args.cache)
    train_ids = [i for i, r in enumerate(rows) if r["split"] == "train"]
    dev_ids = [i for i, r in enumerate(rows) if r["split"] == "dev"]
    emb = tensors["token_embd.weight"]
    head = torch.empty((len(emb.data), 2048), dtype=torch.bfloat16)
    for start in range(0, len(head), 4096):
        trits, scales = unpack_q2_0(emb.data[start:start+4096])
        values = (trits * scales[..., None].astype(np.float32)).reshape(len(trits), -1)
        head[start:start+len(values)] = torch.from_numpy(values).to(torch.bfloat16)
    with np.load(args.vocabulary_patch, allow_pickle=False) as patch:
        values = patch["trits"] * (patch["scales_q15"].astype(np.float32) / 32768)[..., None]
        head[torch.from_numpy(patch["tokens"].astype(np.int64))] = torch.from_numpy(values.reshape(-1, 2048)).to(torch.bfloat16)

    def output(indices, adapted):
        x, targets, weights = corpus.batch(indices)
        hidden = model(x, adapted)
        mask = targets != -1
        return hidden[mask], targets[mask], weights[mask]

    # Select hard negatives from training prompts only. Full-vocabulary dev
    # evaluation and FPGA decoding still use every token.
    candidates = [torch.tensor(sorted({token for i in train_ids for token in rows[i]["target"]}))]
    with torch.no_grad():
        for pick in np.array_split(rng.choice(train_ids, min(48, len(train_ids)), replace=False), 12):
            h, target, _ = output(pick, False)
            candidates.append(linear(h, head).topk(32, dim=-1).indices.flatten())
    columns = torch.cat(candidates).unique(sorted=True)
    selected_head = head[columns]
    print("Training rows", len(train_ids), "dev rows", len(dev_ids), "loss vocabulary", len(columns), flush=True)

    @torch.no_grad()
    def evaluate(adapted):
        count, correct, loss, weighted_total, first_correct, exact = 0, 0, 0., 0., 0, 0
        for start in range(0, len(dev_ids), args.batch):
            indices = dev_ids[start:start+args.batch]
            x, target, weights = output(indices, adapted)
            logits = linear(x, head)
            matched = logits.argmax(-1) == target
            correct += int(matched.sum())
            loss += float((F.cross_entropy(logits, target, reduction="none")*weights).sum())
            weighted_total += float(weights.sum())
            count += len(target)
            offset = 0
            for i in indices:
                size = len(rows[i]["target"])
                first_correct += int(matched[offset])
                exact += int(matched[offset:offset+size].all())
                offset += size
        return dict(correct=correct, total=count, loss=loss/weighted_total,
                    first_correct=first_correct, exact_teacher_rows=exact, rows=len(dev_ids))

    def save_patch(step):
        output = {"layers": np.array([26, 27]), "rank": np.array(args.rank), "step": np.array(step),
                  "base_image_sha256": np.array(info["image_sha256"])}
        changes = []
        for block in model.blocks:
            adapter = block.down
            _, trits = adapter.weights()
            t = trits.detach().numpy().astype(np.int8)
            prefix = f"L{block.layer}"
            output[prefix + "_trits"] = t
            output[prefix + "_scales_q15"] = np.rint(adapter.scales.numpy() * 32768).astype("<u2")
            output[prefix + "_a"] = adapter.a.detach().numpy()
            output[prefix + "_b"] = adapter.b.detach().numpy()
            changes.append(int(np.count_nonzero(t != adapter.base_trits.numpy())))
        np.savez_compressed(args.out / "decoder-lora.npz", **output)
        return changes

    start = time.monotonic()
    initial = evaluate(False)
    print("baseline", initial, flush=True)
    history = [dict(step=0, **initial)]
    best = initial["loss"]
    chosen = 0
    changes = save_patch(0)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.0)
    for step in range(1, args.steps + 1):
        indices = rng.choice(train_ids, args.batch, replace=False)
        optimizer.zero_grad(set_to_none=True)
        hidden, target, weights = output(indices, True)
        labels = torch.searchsorted(columns, target)
        if not torch.equal(columns[labels], target):
            raise RuntimeError("Missing supervised loss token")
        logits = linear(hidden, selected_head)
        loss = (F.cross_entropy(logits, labels, reduction="none")*weights).sum()/weights.sum()
        loss += 0.01 * sum(b.down.penalty() for b in model.blocks)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.)
        optimizer.step()
        if step % 5 == 0:
            print("step", step, "train loss", round(float(loss.detach()), 3), "elapsed", round(time.monotonic()-start, 1), flush=True)
        if step % args.validate_every == 0 or step == args.steps:
            report = dict(step=step, **evaluate(True))
            history.append(report)
            print("dev", report, flush=True)
            if report["loss"] < best:
                best, chosen = report["loss"], step
                changes = save_patch(step)
            result = dict(method="Two decoder FFN down projections, rank LoRA, existing group-scale ternary STE, A8/Q11/KV simulated",
                          layers=[26, 27], rank=args.rank, train_rows=len(train_ids), dev_rows=len(dev_ids),
                          chosen_step=chosen, changed_trits=changes, history=history,
                          patch_sha256=sha(args.out / "decoder-lora.npz"), elapsed_s=time.monotonic()-start)
            (args.out / "training-report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("rows", "cache", "stage", "checkpoint", "calibration", "vocabulary-patch", "bn3", "gguf-source", "out"):
        p.add_argument("--"+name, type=Path, required=True)
    p.add_argument("--rank", type=int, default=16)
    p.add_argument("--steps", type=int, default=150)
    p.add_argument("--batch", type=int, default=3)
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--lr", type=float, default=.002)
    p.add_argument("--validate-every", type=int, default=30)
    train(p.parse_args())
