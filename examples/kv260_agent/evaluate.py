# SPDX-License-Identifier: Apache-2.0
"""Evaluate or fine-tune Tagent Bonsai against fpgacapZero simulation episodes."""

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

from evidence import Evidence, action_ids, verify_recovery


def examples(path):
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["action"] in ("resume_consumer", "start_source"):
            if not verify_recovery(row["after"], row["after_status"]):
                raise ValueError(f"Simulation failed to recover {row['id']}")
        yield row


def encode(rows, tokenizer, ids):
    targets = {action: token for token, action in ids.items()}
    seqs = [
        tokenizer.encode(Evidence.from_words(row["before"], row["status"]).prompt(row["request"]))
        for row in rows
    ]
    labels = [targets[row["action"]] for row in rows]
    return seqs, labels


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tagent", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--initial-delta", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--updates", type=int, default=0, help="maximum steps for the four output-head rows")
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    if args.updates < 0 or args.threads < 1:
        parser.error("updates must be nonnegative and threads must be positive")

    sys.path.insert(0, str(args.tagent.resolve()))
    import numpy as np
    import torch
    from bonsai import tgolden as tg
    from cmdlm.ttrain import TParams
    from toolcall import train

    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    args.out.mkdir(parents=True, exist_ok=True)
    rows = list(examples(args.episodes))
    groups = {split: [r for r in rows if r["split"] == split] for split in ("train", "dev", "test", "board")}
    if any(not group for group in groups.values()):
        raise ValueError("Episodes must include train, dev, test and board splits")

    _, image, model, tokenizer = train.setup("cpu")
    if args.initial_delta:
        with np.load(args.initial_delta, allow_pickle=False) as checkpoint:
            initial = {key: checkpoint[key] for key in checkpoint.files}
        image.update(initial)
        model.update(initial, list(initial))
    else:
        initial = {}
    ids = action_ids(tokenizer)
    options = np.array(sorted(ids), dtype=np.int64)
    encoded = {split: encode(group, tokenizer, ids) for split, group in groups.items()}
    @torch.no_grad()
    def residuals(split):
        # Cache the exact integer residual at the decision position because
        # training changes only the output head.
        seqs, _ = encoded[split]
        last = []
        for start in range(0, len(seqs), 4):
            batch = seqs[start:start + 4]
            tokens, positions = tg.pad_batch(batch, model.dev)
            residual = model.residual_at(tokens, positions, model.L)
            last.append(residual[range(len(batch)), [len(seq) - 1 for seq in batch]])
        return torch.cat(last)

    @torch.no_grad()
    def score(split, data):
        expected = encoded[split][1]
        logits, _ = model.head(data)
        predictions = options[logits[:, options].argmax(1).numpy()].tolist()

        counts = Counter()
        details = []
        for row, target, guess in zip(groups[split], expected, predictions, strict=True):
            action = ids[guess]
            evidence = Evidence.from_words(row["before"], row["status"])
            counts["correct"] += guess == target
            counts["wrong_write"] += action in ("resume_consumer", "start_source") and not evidence.allows_write(action)
            details.append({"id": row["id"], "expected": ids[target], "predicted": action})
        return {"episodes": len(expected), "correct": counts["correct"],
                "wrong_write": counts["wrong_write"], "predictions": details}

    dev = residuals("dev")
    test = residuals("test")
    board = residuals("board")
    base_dev = score("dev", dev)
    base_test = score("test", test)
    print(f"Baseline: dev {base_dev['correct']}/{base_dev['episodes']}, "
          f"test {base_test['correct']}/{base_test['episodes']}", flush=True)
    report = {"initial_delta": str(args.initial_delta) if args.initial_delta else None,
              "baseline_dev": base_dev, "baseline_test": base_test, "baseline_board": score("board", board)}

    if args.updates and (base_dev["correct"] < base_dev["episodes"] or base_dev["wrong_write"]):
        data = residuals("train")
        activation, _, _ = tg.norm_site(data, model.t["g_final"], model.t["eps_int"])
        features = activation.codes.double() / 127
        labels = torch.tensor(np.searchsorted(options, encoded["train"][1]))
        params = TParams(model, image, model.L, options)
        original = params.Wh.detach().clone()
        optimizer = torch.optim.Adam([params.Wh], lr=0.002)
        best_rank = (-base_dev["wrong_write"], base_dev["correct"])
        best_delta = None
        best_update = 0
        for update in range(1, args.updates + 1):
            optimizer.zero_grad(set_to_none=True)
            logits = features @ params.Wh.T
            loss = torch.nn.functional.cross_entropy(logits, labels)
            loss += 0.1 * (params.Wh - original).square().mean()
            if not torch.isfinite(loss):
                raise RuntimeError("Non-finite fine-tuning loss")
            loss.backward()
            optimizer.step()
            if update % 25 == 0 or update == args.updates:
                projected = params.export()
                delta = {key: projected[key] for key in ("head", "head_m", "head_s")}
                model.update(delta, list(delta))
                result = score("dev", dev)
                rank = (-result["wrong_write"], result["correct"])
                print(f"Update {update}: loss {loss.item():.3f}, dev "
                      f"{rank[1]}/{result['episodes']}, unjustified actions {-rank[0]}", flush=True)
                if rank > best_rank:
                    best_rank = rank
                    best_delta = delta
                    best_update = update
                if rank == (0, result["episodes"]):
                    break
        report["selected_update"] = best_update
        if best_delta is not None:
            model.update(best_delta, list(best_delta))
            report["tuned_dev"] = score("dev", dev)
            report["tuned_test"] = score("test", test)
            report["tuned_board"] = score("board", board)
            qualification = (report["tuned_test"], report["tuned_board"])
            if all(result["correct"] == result["episodes"] and not result["wrong_write"]
                   for result in qualification):
                path = args.out / "bonsai_debug_delta.npz"
                np.savez(path, **(initial | best_delta))
                report["delta"] = str(path)
                print(f"Exported {path}", flush=True)

    (args.out / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
