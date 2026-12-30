# SPDX-License-Identifier: Apache-2.0
"""Fit contrastive tool-choice examples against the exact Bonsai residuals."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import sys

from bonsai_dialogue import option_tokens, prompt
from dialogue_data import records, route_refinement
from route_contrasts import HOLDOUT, VALIDATION, training_cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tagent", type=Path, required=True)
    parser.add_argument("--initial", type=Path, required=True)
    parser.add_argument("--replay-initial", type=Path, required=True)
    parser.add_argument("--replay-cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=7)
    args = parser.parse_args()
    sys.path.insert(0, str(args.tagent.resolve()))
    import numpy as np
    import torch
    from bonsai import tgolden as tg
    from cmdlm.ttrain import int8_rows_v
    from toolcall.train import setup

    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    args.out.mkdir(parents=True, exist_ok=True)
    _, image, model, tokenizer = setup("cpu")
    with np.load(args.initial, allow_pickle=False) as archive:
        delta = dict(archive)
    head_keys = ("head", "head_m", "head_s")
    with np.load(args.replay_initial, allow_pickle=False) as replay:
        if any(not np.array_equal(delta.get(key, image.get(key)), replay[key])
               for key in replay.files if key not in head_keys):
            raise ValueError("The cached examples came from a different transformer")
    model.update(delta, list(delta))
    options = option_tokens(tokenizer)
    ids = sorted(options)
    classes = {options[token]: index for index, token in enumerate(ids)}

    replay_groups = defaultdict(list)
    original = [row for index, row in enumerate(records())
                if row[1] == "plan" and (row[0] != "train" or index % 2 == 0)] + list(route_refinement())
    replay_key = hashlib.sha256(args.replay_initial.read_bytes()).hexdigest()
    for split, _, text, target in original:
        replay_groups[split].append((text, tokenizer.encode(text), tokenizer.encode(target)))
    replay_data = {}
    for split, examples in replay_groups.items():
        fingerprint = hashlib.sha256(json.dumps([replay_key, examples]).encode()).hexdigest()
        with np.load(args.replay_cache / f"residual-{fingerprint[:16]}.npz", allow_pickle=False) as cache:
            replay_data[split] = (torch.from_numpy(cache["features"]),
                                  torch.searchsorted(torch.tensor(ids), torch.from_numpy(cache["labels"])))

    @torch.no_grad()
    def features(name, cases):
        prompts = [tokenizer.encode(prompt(case.question, case.history, case.observations)) for case in cases]
        signature = hashlib.sha256(json.dumps([replay_key, prompts]).encode()).hexdigest()[:16]
        path = args.out / f"features-{signature}.npy"
        if path.is_file():
            return torch.from_numpy(np.load(path, allow_pickle=False))
        shared = next((index for index, column in enumerate(zip(*prompts)) if len(set(column)) > 1), 0)
        prefix_cache = None
        if shared:
            prefix_cache = model.new_cache(1, shared)
            model.forward(*tg.pad_batch([prompts[0][:shared]], model.dev), prefix_cache)
        output = []
        for start in range(0, len(prompts), 8):
            batch = prompts[start:start + 8]
            tokens, positions = tg.pad_batch([seq[shared:] for seq in batch], model.dev)
            cache = model.new_cache(len(batch), shared + tokens.shape[1])
            if prefix_cache is not None:
                for key in cache:
                    cache[key][..., :shared, :].copy_(prefix_cache[key])
            output.append(model.forward(tokens, positions + shared, cache)[range(len(batch)),
                                                                           [len(seq) - shared - 1 for seq in batch]])
        result, _, _ = tg.norm_site(torch.cat(output), model.t["g_final"], model.t["eps_int"])
        codes = result.codes.float()
        np.save(path, codes.numpy())
        print(f"Computed exact {name} features for {len(cases)} prompts", flush=True)
        return codes

    def targets(cases):
        return torch.tensor([classes[case.expected] for case in cases])

    train = tuple(training_cases())
    x_new, y_new = features("contrast training", train), targets(train)
    x_dev, y_dev = features("contrast validation", VALIDATION), targets(VALIDATION)
    x_old, y_old = replay_data["train"]
    old_dev, old_dev_y = replay_data["dev"]
    initial = tuple(delta[key][ids] for key in head_keys)
    q, multipliers, shifts = initial
    origin = torch.from_numpy((q * (multipliers * np.exp2(-shifts.astype(np.float64)))[:, None]).astype(np.float32))

    def predict(x, head):
        q, m, s = head
        dot = (x @ torch.from_numpy(q).float().T).long()
        return tg.rne_shift(dot * torch.from_numpy(m.astype(np.int64)),
                            torch.from_numpy(s.astype(np.int64)) - tg.nm.LOGIT_FRAC).argmax(1)

    def correct(x, y, head):
        return int((predict(x, head) == y).sum())

    base_dev = correct(x_dev, y_dev, initial)
    base_replay = correct(old_dev, old_dev_y, initial)
    best = initial
    best_rank = (2 * base_dev + base_replay, base_dev)
    print(f"Baseline validation: contrast {base_dev}/{len(y_dev)}, replay {base_replay}/{len(old_dev_y)}", flush=True)
    for lr in (0.0004, 0.0012, 0.003):
        for replay_weight in (0.3, 0.8, 1.4):
            weights = torch.nn.Parameter(origin.clone())
            optimizer = torch.optim.AdamW([weights], lr=lr, weight_decay=0)
            for step in range(1, 301):
                optimizer.zero_grad(set_to_none=True)
                focus = torch.nn.functional.cross_entropy((x_new / 127) @ weights.T, y_new)
                retain = torch.nn.functional.cross_entropy((x_old / 127) @ weights.T, y_old)
                loss = focus + replay_weight * retain + 0.3 * (weights - origin).square().mean()
                loss.backward()
                optimizer.step()
                if step % 5 == 0:
                    candidate = int8_rows_v(weights.detach().numpy().astype(np.float64))
                    contrast = correct(x_dev, y_dev, candidate)
                    replay = correct(old_dev, old_dev_y, candidate)
                    rank = (2 * contrast + replay, contrast)
                    if replay >= base_replay - 3 and rank > best_rank:
                        best, best_rank = candidate, rank
                        print(f"Selected validation candidate: contrast {contrast}/{len(y_dev)}, "
                              f"replay {replay}/{len(old_dev_y)}", flush=True)

    # The held-out examples are evaluated only after selecting the checkpoint.
    x_test, y_test = features("fresh holdout", HOLDOUT), targets(HOLDOUT)
    old_test, old_test_y = replay_data["test"]
    baseline = predict(x_test, initial)
    tuned = predict(x_test, best)
    report = {
        "baseline": {"fresh": int((baseline == y_test).sum()), "previous": correct(old_test, old_test_y, initial)},
        "tuned": {"fresh": int((tuned == y_test).sum()), "previous": correct(old_test, old_test_y, best)},
        "total": {"fresh": len(y_test), "previous": len(old_test_y)},
        "cases": [{"group": case.group, "question": case.question, "observations": case.observations,
                   "expected": case.expected, "baseline": options[ids[before]], "tuned": options[ids[after]]}
                  for case, before, after in zip(HOLDOUT, baseline.tolist(), tuned.tolist(), strict=True)],
    }
    for key, values in zip(head_keys, best, strict=True):
        delta[key][ids] = values
    np.savez(args.out / "bonsai_dialogue_delta.npz", **delta)
    shutil.copyfile(args.initial.with_name("dialogue_tokens.txt"), args.out / "dialogue_tokens.txt")
    (args.out / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("baseline", "tuned", "total")}), flush=True)


if __name__ == "__main__":
    main()
