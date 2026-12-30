# SPDX-License-Identifier: Apache-2.0
"""Recalibrate Bonsai's tool rows from cached integer residuals."""

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
import sys

from bonsai_dialogue import option_tokens
from dialogue_data import records, route_refinement


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tagent", type=Path, required=True)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--initial", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.tagent.resolve()))
    import numpy as np
    import torch
    from bonsai import tgolden as tg
    from bonsai.tok import Tokenizer
    from cmdlm.ttrain import int8_rows_v

    torch.set_num_threads(3)
    tokenizer = Tokenizer(args.tokenizer)
    choices = option_tokens(tokenizer)
    rows = sorted(choices)
    group = defaultdict(list)
    source = [row for index, row in enumerate(records())
              if row[1] == "plan" and (row[0] != "train" or index % 2 == 0)] + list(route_refinement())
    for split, _, text, label in source:
        group[split].append((text, tokenizer.encode(text), tokenizer.encode(label)))

    with np.load(args.initial, allow_pickle=False) as archive:
        delta = dict(archive)
    keys = ("head", "head_m", "head_s")
    original = tuple(delta[key][rows] for key in keys)
    codes, multipliers, shifts = original
    origin = torch.from_numpy((codes * (multipliers * np.exp2(-shifts.astype(np.float64)))[:, None]).astype(np.float32))
    image_key = hashlib.sha256(args.initial.read_bytes()).hexdigest()
    data = {}
    for split, examples in group.items():
        fingerprint = hashlib.sha256(json.dumps([image_key, examples]).encode()).hexdigest()
        with np.load(args.cache_dir / f"residual-{fingerprint[:16]}.npz", allow_pickle=False) as cached:
            data[split] = (torch.from_numpy(cached["features"]),
                           torch.searchsorted(torch.tensor(rows), torch.from_numpy(cached["labels"])))

    def important(examples):
        values = []
        for text, _, target in examples:
            name = choices[target[0]]
            lower = text.split("Operator:")[-1].lower()
            critical = ((name == "diagnose" and ("board: capture" in lower or any(
                word in lower for word in ("untouched", "without", "leave", "before changing"))))
                or (name == "repair" and "Earlier operator:" in text))
            values.append(float(critical))
        return torch.tensor(values)

    def scores(split, head):
        x, y = data[split]
        q, m, s = head
        logits = tg.rne_shift((x @ torch.from_numpy(q).float().T).long() * torch.from_numpy(m.astype(np.int64)),
                              torch.from_numpy(s.astype(np.int64)) - tg.nm.LOGIT_FRAC)
        predicted = logits.argmax(1)
        correct = predicted == y
        return int(correct.sum()), int((correct * important(group[split])).sum()), predicted

    baseline = scores("dev", original)
    best, best_rank = original, (baseline[0] + 2 * baseline[1], baseline[0])
    x, y = data["train"]
    x = x / 127
    for lr in (0.0003, 0.0008, 0.002, 0.004):
        for emphasis in (0, 2, 4):
            weights = torch.nn.Parameter(origin.clone())
            optimizer = torch.optim.AdamW([weights], lr=lr, weight_decay=0)
            importance = 1 + emphasis * important(group["train"])
            for step in range(1, 221):
                optimizer.zero_grad(set_to_none=True)
                errors = torch.nn.functional.cross_entropy(x @ weights.T, y, reduction="none")
                loss = (importance * errors).mean() + 0.3 * (weights - origin).square().mean()
                loss.backward()
                optimizer.step()
                if step % 5 == 0:
                    projected = int8_rows_v(weights.detach().numpy().astype(np.float64))
                    correct, critical, _ = scores("dev", projected)
                    rank = correct + 2 * critical, correct
                    if correct >= baseline[0] - 2 and rank > best_rank:
                        best, best_rank = projected, rank

    report = {"baseline": {}, "tuned": {}, "route_test": []}
    for split in ("dev", "test"):
        for key, head in (("baseline", original), ("tuned", best)):
            count, critical, predicted = scores(split, head)
            report[key][split] = {"correct": count, "turns": len(predicted), "critical_correct": critical}
        if split == "test":
            report["route_test"] = [
                {"prompt": text, "expected": choices[target[0]], "chosen": choices[rows[index]]}
                for (text, _, target), index in zip(group[split], predicted.tolist())
            ]
    args.out.mkdir(parents=True, exist_ok=True)
    for key, values in zip(keys, best, strict=True):
        delta[key][rows] = values
    np.savez(args.out / "bonsai_dialogue_delta.npz", **delta)
    (args.out / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("baseline", "tuned")}))


if __name__ == "__main__":
    main()
