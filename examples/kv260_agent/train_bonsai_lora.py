# SPDX-License-Identifier: Apache-2.0
"""Fit a last-block LoRA from the deployed ternary Bonsai model's cached activations."""

import argparse
import json
from pathlib import Path
import sys
from urllib.request import Request, urlopen


def prepare(port, output):
    from bonsai_lora_data import dialogue_rows
    from simulate_web import chat_messages

    def post(route, payload):
        request = Request(f"http://127.0.0.1:{port}/{route}", json.dumps(payload).encode(),
                          {"Content-Type": "application/json"})
        with urlopen(request, timeout=20) as response:
            return json.load(response)

    def tokenize(text):
        return post("tokenize", {"content": text, "add_special": False, "parse_special": True})["tokens"]

    eos = tokenize("<|im_end|>")
    if len(eos) != 1:
        raise ValueError("The runtime does not recognize the checkpoint's end-of-turn token.")
    examples = []
    for split in ("train", "dev"):
        for question, facts, history, reply in dialogue_rows(split):
            prefix = post("apply-template", {"messages": chat_messages(question, facts, history),
                                             "add_generation_prompt": True,
                                             "chat_template_kwargs": {"enable_thinking": False}})["prompt"]
            prompt = tokenize(prefix)
            targets = tokenize(reply) + eos
            examples.append({"split": split, "question": question, "facts": facts,
                             "expected": reply, "first": len(prompt) - 1,
                             "tokens": prompt + targets[:-1], "targets": targets})
    examples.sort(key=lambda row: row["tokens"])
    (output / "training-rows.json").write_text(json.dumps(examples, indent=2), encoding="utf-8")
    with (output / "training-tokens.txt").open("w", encoding="ascii") as token_file:
        for row in examples:
            token_file.write(" ".join(map(str, [row["first"], *row["tokens"]])) + "\n")
    print(f"Prepared {sum(r['split'] == 'train' for r in examples)} training and "
          f"{sum(r['split'] == 'dev' for r in examples)} validation turns.", flush=True)


def fit(output, model_path, gguf_source, steps, threads):
    sys.path.insert(0, str(gguf_source.resolve()))
    import gguf
    import numpy as np
    import torch
    from torch.nn import functional as F

    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    torch.manual_seed(197)
    model = gguf.GGUFReader(model_path)
    tensors = {t.name: t for t in model.tensors}
    metadata = {name: model.fields[f"qwen3.{name}"].contents() for name in
                ("block_count", "embedding_length", "feed_forward_length", "attention.layer_norm_rms_epsilon")}
    ff_width = int(metadata["feed_forward_length"])
    width = int(metadata["embedding_length"])
    layer = int(metadata["block_count"]) - 1
    eps = float(metadata["attention.layer_norm_rms_epsilon"])
    rank = 8
    alpha = 16.0
    rows = json.loads((output / "training-rows.json").read_text(encoding="utf-8"))
    labels, train, dev = [], [], []
    gates, residuals = [], []
    with (output / "features.bin").open("rb") as feature_file:
        for row in rows:
            target = row["targets"]
            count = len(target)
            gate = np.fromfile(feature_file, dtype="<f4", count=count * ff_width).reshape(count, ff_width)
            residual = np.fromfile(feature_file, dtype="<f4", count=count * width).reshape(count, width)
            gates.append(gate)
            residuals.append(residual)
            subset = train if row["split"] == "train" else dev
            subset.extend(range(len(labels), len(labels) + count))
            labels.extend(target)
        if feature_file.read(1):
            raise ValueError("Unused data in the feature cache.")
    gate = torch.from_numpy(np.concatenate(gates))
    residual = torch.from_numpy(np.concatenate(residuals))
    norm = torch.from_numpy(gguf.dequantize(tensors["output_norm.weight"].data,
                                           tensors["output_norm.weight"].tensor_type).copy())
    head_tensor = tensors.get("output.weight", tensors["token_embd.weight"])
    head = torch.from_numpy(gguf.dequantize(head_tensor.data, head_tensor.tensor_type)).to(torch.bfloat16)
    train = torch.tensor(train)
    dev = torch.tensor(dev)
    labels = torch.tensor(labels)

    def rms(value):
        return value * torch.rsqrt(value.square().mean(-1, keepdim=True) + eps) * norm

    # Keep all training labels and the base model's most likely competitors in the loss.
    # Restricting the head here reduces training cost. Inference uses the full vocabulary.
    with torch.no_grad():
        candidates = [labels[train]]
        for batch in train.split(96):
            logits = F.linear(rms(residual[batch]).to(torch.bfloat16), head).float()
            candidates.append(logits.topk(32, dim=-1).indices.flatten())
        columns = torch.cat(candidates).unique(sorted=True)
        selected_head = head[columns]
        local = torch.searchsorted(columns, labels[train])
    print(f"Training rank {rank} on {len(train)} answer tokens, {len(dev)} validation tokens, "
          f"and {len(columns)} candidate output tokens.", flush=True)
    a = torch.nn.Parameter(torch.empty(rank, ff_width))
    b = torch.nn.Parameter(torch.zeros(width, rank))
    torch.nn.init.kaiming_uniform_(a, a=5 ** 0.5)
    optimizer = torch.optim.AdamW([a, b], lr=0.002, weight_decay=0.01)

    def adapted(batch):
        update = F.linear(F.linear(gate[batch], a), b) * (alpha / rank)
        return rms(residual[batch] + update)

    @torch.no_grad()
    def evaluate():
        total_loss, correct = 0.0, 0
        for batch in dev.split(64):
            logits = F.linear(adapted(batch).to(torch.bfloat16), head).float()
            target = labels[batch]
            total_loss += F.cross_entropy(logits, target, reduction="sum").item()
            correct += int((logits.argmax(-1) == target).sum())
        return {"loss": total_loss / len(dev), "correct": correct, "total": len(dev)}

    history = [{"step": 0, **evaluate()}]
    print(history[0], flush=True)
    best = float("inf")
    best_weights = None
    for step in range(1, steps + 1):
        pick = torch.randint(len(train), (48,))
        pairs = train[pick]
        optimizer.zero_grad(set_to_none=True)
        logits = F.linear(adapted(pairs).to(torch.bfloat16), selected_head).float()
        loss = F.cross_entropy(logits, local[pick])
        loss.backward()
        torch.nn.utils.clip_grad_norm_([a, b], 1.0)
        optimizer.step()
        if step % 25 == 0 or step == steps:
            row = {"step": step, "training_loss": loss.item(), **evaluate()}
            print(row, flush=True)
            history.append(row)
            if row["loss"] < best:
                best = row["loss"]
                best_weights = (step, a.detach().half().numpy().copy(), b.detach().half().numpy().copy())

    chosen, a_array, b_array = best_weights
    adapter = gguf.GGUFWriter(output / "bonsai-1.7b-axi-lora.gguf", "qwen3")
    adapter.add_type("adapter")
    adapter.add_string("adapter.type", "lora")
    adapter.add_name("Ternary Bonsai 1.7B AXI-Stream LoRA")
    adapter.add_float32("adapter.lora.alpha", alpha)
    prefix = f"blk.{layer}.ffn_down.weight"
    adapter.add_tensor(prefix + ".lora_a", a_array)
    adapter.add_tensor(prefix + ".lora_b", b_array)
    adapter.write_header_to_file()
    adapter.write_kv_data_to_file()
    adapter.write_tensors_to_file()
    adapter.close()
    report = {"rank": rank, "alpha": alpha, "tensor": prefix, "train_tokens": len(train), "dev_tokens": len(dev),
              "train_turns": sum(r["split"] == "train" for r in rows), "dev_turns": sum(r["split"] == "dev" for r in rows),
              "steps": steps, "chosen_step": chosen, "history": history}
    (output / "training-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Exported adapter at step {chosen}.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "fit"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18547)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--gguf-source", type=Path)
    parser.add_argument("--steps", type=int, default=150)
    parser.add_argument("--threads", type=int, default=6)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.phase == "prepare":
        prepare(args.port, args.out)
    else:
        if not args.model or not args.gguf_source or args.steps < 1:
            parser.error("fit requires --model, --gguf-source, and at least one training step")
        fit(args.out, args.model, args.gguf_source, args.steps, args.threads)


if __name__ == "__main__":
    main()
