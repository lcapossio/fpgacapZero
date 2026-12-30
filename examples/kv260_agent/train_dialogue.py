# SPDX-License-Identifier: Apache-2.0
"""Fit Bonsai's int8 head to tool choices and every token of grounded replies."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import sys

from bonsai_dialogue import CHANNELS, EOS, option_tokens
from chat_data import chat_records
from dialogue_data import answer_refinement, records, route_refinement
from evidence import action_ids


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tagent", type=Path, required=True)
    parser.add_argument("--initial-delta", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--updates", type=int, default=700)
    refinement = parser.add_mutually_exclusive_group()
    refinement.add_argument("--refine-plan", action="store_true", help="improve tool choices while retaining an existing reply head")
    refinement.add_argument("--refine-answer", action="store_true", help="improve replies while retaining existing tool choices")
    refinement.add_argument("--refine-chat", action="store_true", help="fit conversational replies and a chat intent head")
    args = parser.parse_args()
    sys.path.insert(0, str(args.tagent.resolve()))
    import numpy as np
    import torch
    from bonsai import tgolden as tg
    from cmdlm.ttrain import TParams, int8_rows_v
    from toolcall.train import setup

    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    generator = torch.Generator().manual_seed(2026)
    args.out.mkdir(parents=True, exist_ok=True)
    _, image, model, tokenizer = setup("cpu")
    with np.load(args.initial_delta, allow_pickle=False) as initial:
        delta = {key: initial[key] for key in initial.files}
    image.update(delta)
    model.update(delta, list(delta))
    options = option_tokens(tokenizer)
    groups = defaultdict(list)
    source = list(records())
    if args.refine_plan:
        source = [row for index, row in enumerate(source)
                  if row[1] == "plan" and (row[0] != "train" or index % 2 == 0)] + list(route_refinement())
    if args.refine_answer:
        source = [row for row in source if row[1] == "answer"] + list(answer_refinement())
    if args.refine_chat:
        source = [row for row in source if row[1] == "answer"] + list(answer_refinement()) + list(chat_records())
    for split, kind, text, target in source:
        tokens = tokenizer.encode(target)
        groups[split, kind].append((text, tokenizer.encode(text), tokens + [EOS] if kind == "answer" else tokens))

    plan_vocab = sorted(options)
    channels = option_tokens(tokenizer, CHANNELS)
    answer_vocab = sorted({token for _, _, target in groups.get(("train", "answer"), ()) for token in target})
    protected = set(plan_vocab) | set(action_ids(tokenizer))
    if set(answer_vocab) & (protected | set(channels)) or protected & set(channels):
        raise RuntimeError("A reply token overlaps a reserved tool or diagnostic code")
    vocabularies = {}
    if not args.refine_answer and not args.refine_chat:
        vocabularies["plan"] = plan_vocab
    if not args.refine_plan:
        vocabularies["answer"] = answer_vocab
    if args.refine_chat:
        vocabularies["channel"] = sorted(channels)
    vectors = {}
    image_key = hashlib.sha256(args.initial_delta.read_bytes()).hexdigest()
    with torch.no_grad():
        for (split, kind), examples in groups.items():
            fingerprint = hashlib.sha256(json.dumps([image_key, examples]).encode()).hexdigest()
            cache_file = args.out / f"residual-{fingerprint[:16]}.npz"
            if cache_file.is_file():
                with np.load(cache_file, allow_pickle=False) as cached:
                    vectors[split, kind] = torch.from_numpy(cached["features"]), torch.from_numpy(cached["labels"])
                print(f"Reused {split} {kind} residuals", flush=True)
                continue
            # All turns of a kind share an instruction prefix. Its K/V is identical to full prefill.
            prompts = [ids for _, ids, _ in examples]
            prefix_len = next((i for i, column in enumerate(zip(*prompts)) if len(set(column)) > 1), 0)
            prefix = prompts[0][:prefix_len]
            prefix_cache = None
            if prefix:
                prefix_cache = model.new_cache(1, prefix_len)
                tokens, positions = tg.pad_batch([prefix], model.dev)
                model.forward(tokens, positions, prefix_cache)
            features, labels = [], []
            for start in range(0, len(examples), 6):
                batch = examples[start:start + 6]
                inputs = [ids[prefix_len:] + target[:-1] for _, ids, target in batch]
                tokens, positions = tg.pad_batch(inputs, model.dev)
                positions += prefix_len
                cache = model.new_cache(len(batch), tokens.shape[1] + prefix_len)
                if prefix_cache is not None:
                    for key in cache:
                        cache[key][..., :prefix_len, :].copy_(prefix_cache[key])
                residual = model.forward(tokens, positions, cache)
                offsets = [len(ids) - prefix_len - 1 for _, ids, _ in batch]
                wanted = torch.cat([residual[i, offset:offset + len(target)]
                                    for i, (offset, (_, _, target)) in enumerate(zip(offsets, batch))])
                act, _, _ = tg.norm_site(wanted, model.t["g_final"], model.t["eps_int"])
                features.append(act.codes.float())
                labels.extend(token for _, _, target in batch for token in target)
            vectors[split, kind] = torch.cat(features), torch.tensor(labels)
            np.savez(cache_file, features=vectors[split, kind][0].numpy(), labels=vectors[split, kind][1].numpy())
            print(f"Cached {split} {kind}: {len(examples)} turns, {len(labels)} supervised tokens", flush=True)

    def exact_rows(codes, head):
        q, m, s = head
        dot = (codes @ torch.from_numpy(q).float().T).long()
        return tg.rne_shift(dot * torch.from_numpy(m.astype(np.int64)),
                            torch.from_numpy(s.astype(np.int64)) - tg.nm.LOGIT_FRAC)

    def head_arrays(kind):
        rows = vocabularies[kind]
        return tuple(image[field][rows] for field in ("head", "head_m", "head_s"))

    def classify(split, kind, projected):
        data, gold = vectors[split, kind]
        predicted = torch.tensor(vocabularies[kind])[exact_rows(data, projected).argmax(1)]
        return int((predicted == gold).sum()), len(gold)

    report = {"baseline": {}, "tuned": {}}
    for kind, rows in vocabularies.items():
        original = head_arrays(kind)
        report["baseline"][kind] = {split: classify(split, kind, original) for split in ("dev", "test")}
        params = TParams(model, image, model.L, rows)
        weights = torch.nn.Parameter(params.Wh.detach().float())
        origin = weights.detach().clone()
        x, labels = vectors["train", kind]
        target = torch.searchsorted(torch.tensor(rows), labels)
        counts = target.bincount(minlength=len(rows)).float()
        class_weights = counts.clamp(min=1).rsqrt() if kind == "plan" else None
        optimizer = torch.optim.AdamW([weights], lr=0.0015 if kind == "answer" and (args.refine_answer or args.refine_chat) or args.refine_plan else 0.004,
                                      weight_decay=0)
        best = original
        best_score = classify("dev", kind, best)[0]
        for step in range(1, args.updates + 1):
            sample = torch.randint(0, len(x), (min(len(x), 256),), generator=generator)
            optimizer.zero_grad(set_to_none=True)
            logits = (x[sample] / 127) @ weights.T
            loss = torch.nn.functional.cross_entropy(logits, target[sample], weight=class_weights)
            loss += 0.15 * (weights - origin).square().mean()
            loss.backward()
            optimizer.step()
            if step % 50 == 0 or step == args.updates:
                current = int8_rows_v(weights.detach().numpy().astype(np.float64))
                correct, total = classify("dev", kind, current)
                if correct > best_score:
                    best, best_score = current, correct
                if step % 100 == 0 or step == args.updates or correct == total:
                    print(f"{kind} step {step}: dev {correct}/{total}, loss {loss.item():.3f}", flush=True)
                if correct == total:
                    break
        for key, values in zip(("head", "head_m", "head_s"), best, strict=True):
            image[key][rows] = values
            delta[key] = image[key]
        report["tuned"][kind] = {split: classify(split, kind, best) for split in ("dev", "test")}
        if kind in ("plan", "channel"):
            ids = torch.tensor(rows)
            test_features, gold = vectors["test", kind]
            guesses = ids[exact_rows(test_features, best).argmax(1)]
            names = options if kind == "plan" else channels
            report["route_test" if kind == "plan" else "channel_test"] = [{"prompt": row[0], "expected": names[want], "chosen": names[got]}
                                    for row, want, got in zip(groups["test", kind], gold.tolist(), guesses.tolist())]

    @torch.no_grad()
    def generate(split):
        result = []
        cases = groups[split, "answer"]
        head = head_arrays("answer")
        allowed = torch.tensor(answer_vocab)
        for start in range(0, len(cases), 6):
            batch = cases[start:start + 6]
            tokens, positions = tg.pad_batch([ids for _, ids, _ in batch], model.dev)
            cache = model.new_cache(len(batch), tokens.shape[1] + 45)
            pos = torch.tensor([[len(ids) - 1] for _, ids, _ in batch])
            rows = torch.arange(len(batch))
            residual = model.forward(tokens, positions, cache)[rows, pos[:, 0]]
            output = [[] for _ in batch]
            done = [False] * len(batch)
            for _ in range(45):
                act, _, _ = tg.norm_site(residual, model.t["g_final"], model.t["eps_int"])
                guessed = allowed[exact_rows(act.codes.float(), head).argmax(1)]
                for index, token in enumerate(guessed.tolist()):
                    if not done[index] and token != EOS:
                        output[index].append(token)
                    done[index] = done[index] or token == EOS
                if all(done):
                    break
                pos += 1
                residual = model.forward(guessed[:, None], pos, cache)[:, 0]
            for (text, _, expected), predicted in zip(batch, output):
                decode = lambda ids: tokenizer.decode_bytes(ids).decode("utf-8", errors="replace").strip()
                result.append({"prompt": text, "expected": decode(expected[:-1]), "generated": decode(predicted)})
        return result

    path = args.out / "bonsai_dialogue_delta.npz"
    np.savez(path, **delta)
    if args.refine_plan:
        shutil.copyfile(args.initial_delta.with_name("dialogue_tokens.txt"), args.out / "dialogue_tokens.txt")
        (args.out / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({key: report[key] for key in ("baseline", "tuned")}), flush=True)
        return
    (args.out / "dialogue_tokens.txt").write_text(" ".join(map(str, answer_vocab)) + "\n")
    (args.out / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Exported {path}; running free generation", flush=True)
    report["generated_test"] = generate("test")
    report["exact_generated_test"] = sum(row["expected"] == row["generated"] for row in report["generated_test"])
    (args.out / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("baseline", "tuned", "exact_generated_test")}), flush=True)


if __name__ == "__main__":
    main()
