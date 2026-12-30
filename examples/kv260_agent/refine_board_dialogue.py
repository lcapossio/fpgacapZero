# SPDX-License-Identifier: Apache-2.0
"""Compare the current Bonsai image, a reply-head tune, and a frozen-trit block tune."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import random
import sys
import time

from board_dialogue_data import board_turns
from bonsai_dialogue import CHANNELS, EOS, option_tokens, prompt
from chat_data import chat_records
from dialogue_data import answer_refinement, records, route_refinement
from evidence import ACTIONS, Evidence, action_ids
from route_contrasts import HOLDOUT, VALIDATION


@dataclass(frozen=True)
class Turn:
    split: str
    family: str
    category: str
    text: str
    reply: str


def cases(tokenizer, episodes):
    rng = random.Random(12206)
    for split in ("train", "dev", "test"):
        for category, text, reply, _ in board_turns(split):
            yield Turn(split, "answer", category, text, reply)

    replay = defaultdict(list)
    for split, family, text, reply in (*records(), *answer_refinement(), *chat_records()):
        if family == "answer" or family == "channel":
            row = Turn(split, family, "replay", text, reply)
            if split == "train":
                kind = "casual" if text.startswith("Friendly conversation") else family
                replay[kind].append(row)
            else:
                yield row
    for kind, count in (("answer", 34), ("casual", 21), ("channel", 24)):
        yield from rng.sample(replay[kind], min(count, len(replay[kind])))
    examples = defaultdict(list)
    for split, family, text, reply in (*records(), *route_refinement()):
        if split == "train" and family == "plan":
            examples[reply].append(Turn(split, family, "replay", text, reply))
    for group in examples.values():
        yield from rng.sample(group, min(5, len(group)))

    codes = {name: tokenizer.decode_bytes([token]).decode().strip()
             for token, name in option_tokens(tokenizer).items()}
    for split, group in (("dev", VALIDATION), ("test", HOLDOUT)):
        for case in group:
            yield Turn(split, "plan", case.group, prompt(case.question, case.history, case.observations), codes[case.expected])

    actions = {name: code for code, name in ACTIONS.items()}
    seen = defaultdict(int)
    for line in episodes.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        split = row["split"] if row["split"] != "board" else "test"
        key = (split, row["action"])
        seen[key] += 1
        if split == "train" and seen[key] > 3:
            continue
        evidence = Evidence.from_words(row["before"], row["status"])
        yield Turn(split, "diagnostic", row["action"], evidence.prompt(row["request"]), actions[row["action"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tagent", type=Path, required=True)
    parser.add_argument("--initial", type=Path, required=True)
    parser.add_argument("--episodes", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=7)
    parser.add_argument("--updates", type=int, default=84)
    parser.add_argument("--blocks", type=int, default=2)
    args = parser.parse_args()
    sys.path.insert(0, str(args.tagent.resolve()))
    import numpy as np
    import torch
    from bonsai import numerics as nm, tgolden as tg
    from cmdlm.ttrain import TParams, int8_rows_v, proxy_forward, ste
    from toolcall.train import TData, setup

    args.out.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    rng = random.Random(2026)
    generator = torch.Generator().manual_seed(2026)
    _, image, model, tokenizer = setup()
    with np.load(args.initial, allow_pickle=False) as initial:
        base = {key: initial[key] for key in initial.files}
    image.update(base)
    model.update(base, list(base))
    l0 = model.L - args.blocks
    assert 0 < l0 < model.L and args.updates >= 3
    old_vocab = [int(token) for token in args.initial.with_name("dialogue_tokens.txt").read_text().split()]
    turns = list(cases(tokenizer, args.episodes))
    targets = [tokenizer.encode(turn.reply) + ([EOS] if turn.family == "answer" else []) for turn in turns]
    inputs = [tokenizer.encode(turn.text) for turn in turns]
    reserved = {"plan": set(option_tokens(tokenizer)), "channel": set(option_tokens(tokenizer, CHANNELS)),
                "diagnostic": set(action_ids(tokenizer))}
    reply_rows = set(old_vocab).union(*(target for turn, target in zip(turns, targets, strict=True)
                                        if turn.family == "answer" and turn.split == "train"))
    collisions = reply_rows & set.union(*reserved.values())
    if collisions:
        raise ValueError(f"Reply vocabulary overlaps reserved codes: {tokenizer.decode_bytes(sorted(collisions))!r}")
    rows = sorted(reply_rows)
    vocab = {family: torch.tensor(sorted(ids)) for family, ids in reserved.items()}
    vocab["answer"] = torch.tensor(rows)
    labels = [torch.searchsorted(vocab[turn.family], torch.tensor(target))
              for turn, target in zip(turns, targets, strict=True)]
    for turn, target, label in zip(turns, targets, labels, strict=True):
        ids = vocab[turn.family]
        if not (label < len(ids)).all() or not torch.equal(ids[label], torch.tensor(target)):
            raise ValueError(f"Missing trained token in {turn.split}/{turn.family}: {turn.reply!r}")
    by = defaultdict(list)
    for index, turn in enumerate(turns):
        group = "grounding" if turn.family == "answer" and turn.category != "replay" else turn.family
        by[turn.split, group].append(index)
    seqs = [ids + target[:-1] for ids, target in zip(inputs, targets, strict=True)]

    class DialogueResiduals(TData):
        """Use Tagent's shared-prefix cache for the layers that will stay frozen."""

        def __init__(self, indices):
            self.indices = indices
            self.seq = [seqs[i] for i in indices]
            self.x = [None] * len(indices)
            tags = [{"tool": (turns[i].family, turns[i].text.startswith("Friendly conversation"))} for i in indices]
            self._cache_shared(tags, model, l0, chunk=6)

    cached = {}
    with args.initial.open("rb") as stream:
        image_key = hashlib.file_digest(stream, "sha256").hexdigest()
    for group, indices in by.items():
        if group[0] == "test" and group[1] in ("answer", "grounding"):
            continue
        fingerprint = hashlib.sha256(json.dumps([image_key, model.meta["checkpoint_sha256"], l0,
                                                  [seqs[i] for i in indices]]).encode()).hexdigest()
        path = args.out / f"residual-{fingerprint[:16]}.npz"
        names = [f"turn_{n}" for n in range(len(indices))]
        if path.is_file():
            with np.load(path, allow_pickle=False) as stored:
                cached.update((i, torch.from_numpy(stored[name])) for i, name in zip(indices, names, strict=True))
        else:
            data = DialogueResiduals(indices)
            cached.update(zip(data.indices, data.x, strict=True))
            temporary = path.with_suffix(".tmp.npz")
            np.savez(temporary, **dict(zip(names, [x.numpy() for x in data.x], strict=True)))
            temporary.replace(path)
        print(f"Cached {group[0]} {group[1]}: {len(indices)} turns", flush=True)

    def pack(indices):
        width = max(len(seqs[i]) for i in indices)
        x = torch.zeros(len(indices), width, model.meta["d"], dtype=torch.int64)
        pos = torch.arange(width)[None].expand(len(indices), width).contiguous()
        batches, steps = [], []
        for batch, i in enumerate(indices):
            x[batch, :len(seqs[i])] = cached[i]
            batches.extend([batch] * len(targets[i]))
            steps.extend(range(len(inputs[i]) - 1, len(seqs[i])))
        return x, pos, torch.tensor(batches), torch.tensor(steps)

    def logits_at(x, allowed):
        t = model.t
        act, k, rt = tg.norm_site(x, t["g_final"], t["eps_int"])
        dot = tg.head_dot(act.codes, t["head"][allowed])
        logits = tg.rne_shift(dot * t["head_m"][allowed], t["head_s"][allowed] - nm.LOGIT_FRAC)
        common = act.a.double() * torch.exp2((k - nm.GAIN_FRAC).double()) / (127.0 * rt.double().clamp(min=1))
        return logits, common.masked_fill(rt <= 0, 0)

    def residual_batch(indices, keeps=None):
        x, pos, batch, steps = pack(indices)
        with torch.no_grad():
            cache = model.new_cache(x.shape[0], x.shape[1])
            out = model.forward(None, pos, cache, l_from=l0, x=x, keep_from=l0, keeps=keeps)[batch, steps]
        return x, pos, batch, steps, out

    @torch.no_grad()
    def classify(split):
        report = {}
        for (portion, group), indices in by.items():
            if portion != split or indices[0] not in cached:
                continue
            hits = 0
            for offset in range(0, len(indices), 6):
                batch = indices[offset:offset + 6]
                _, _, _, _, out = residual_batch(batch)
                scores, _ = logits_at(out, vocab[turns[batch[0]].family])
                hits += int((scores.argmax(1) == torch.cat([labels[i] for i in batch])).sum())
            report[group] = [hits, sum(len(labels[i]) for i in indices)]
        return report

    def score(report):
        fraction = lambda group: report[group][0] / report[group][1]
        return fraction("grounding") + 0.23 * fraction("answer") + 0.12 * sum(
            fraction(group) for group in ("plan", "channel", "diagnostic")
        )

    @torch.no_grad()
    def cache_head_features(split):
        features = []
        for group in ("grounding", "answer"):
            indices = by[split, group]
            for offset in range(0, len(indices), 6):
                batch = indices[offset:offset + 6]
                _, _, _, _, residual = residual_batch(batch)
                act, _, _ = tg.norm_site(residual, model.t["g_final"], model.t["eps_int"])
                features.append((act.codes.float(), torch.cat([labels[i] for i in batch])))
        return features

    def fit_head():
        features = cache_head_features("train")
        x, y = (torch.cat([part[i] for part in features]) for i in range(2))
        features = cache_head_features("dev")
        x_dev, y_dev = (torch.cat([part[i] for part in features]) for i in range(2))
        seed = TParams(model, image, model.L, rows)
        weights = torch.nn.Parameter(seed.Wh.detach().float())
        origin = weights.detach().clone()
        optimizer = torch.optim.AdamW([weights], lr=0.0015, weight_decay=0)
        best, best_correct = None, -1
        for step in range(1, 401):
            take = torch.randint(len(x), (256,), generator=generator)
            optimizer.zero_grad(set_to_none=True)
            loss = torch.nn.functional.cross_entropy((x[take] / 127) @ weights.T, y[take])
            loss += 0.15 * (weights - origin).square().mean()
            loss.backward()
            optimizer.step()
            if step % 40 == 0:
                values = int8_rows_v(weights.detach().numpy().astype(np.float64))
                q, m, s = map(torch.from_numpy, values)
                dot = tg.head_dot(x_dev, q.float())
                scores = tg.rne_shift(dot * m.long(), s.long() - nm.LOGIT_FRAC)
                correct = int((scores.argmax(1) == y_dev).sum())
                if correct > best_correct:
                    best, best_correct = values, correct
        delta = {}
        for key, values in zip(("head", "head_m", "head_s"), best, strict=True):
            delta[key] = image[key].copy()
            delta[key][rows] = values
        return delta

    def train_batch(params, group):
        pool = by["train", group]
        batch = rng.sample(pool, min(3, len(pool)))
        family = turns[batch[0]].family
        allowed = vocab[family]
        keeps = []
        x, pos, bs, ts, out = residual_batch(batch, keeps)
        with torch.no_grad():
            exact, common = logits_at(out, allowed)
        h = proxy_forward(params, x, pos, keeps, bs, ts)
        if family == "answer":
            weights = params.Wh
        else:
            t = model.t
            weights = t["head"][allowed].double() * (t["head_m"][allowed] * torch.exp2(-t["head_s"][allowed].double()))[:, None]
        logits = ste(h @ weights.T, exact.double() * 2.0 ** -nm.LOGIT_FRAC * common[:, None])
        return torch.nn.functional.cross_entropy(logits, torch.cat([labels[i] for i in batch]))

    def export(name, delta, allowed):
        path = args.out / name
        path.mkdir(exist_ok=True)
        np.savez(path / "bonsai_dialogue_delta.npz", **delta)
        (path / "dialogue_tokens.txt").write_text(" ".join(map(str, allowed)) + "\n", encoding="ascii")

    report = {"configuration": {"updates": args.updates, "blocks": args.blocks, "threads": args.threads}}
    report["current_dev"] = classify("dev")
    head = fit_head()
    warm = {**base, **head}
    model.update(head, list(head))
    image.update(head)
    report["head_dev"] = classify("dev")
    export("head", warm, rows)
    print("Head-only dev", report["head_dev"], flush=True)

    params = TParams(model, image, l0, rows)
    origin = params.Wh.detach().clone()
    optimizer = torch.optim.AdamW(params.groups(0.003, 0.0006), weight_decay=0)
    best, best_score = warm, score(report["head_dev"])
    report["block_dev"] = report["head_dev"]
    report["block_selected_step"] = 0
    start = time.monotonic()
    schedule = ["grounding"] * 6 + ["answer"] * 3 + ["plan"] * 2 + ["channel", "diagnostic"]
    for step in range(1, args.updates + 1):
        group = rng.choice(schedule) if step > 3 else "grounding"
        optimizer.zero_grad(set_to_none=True)
        loss = train_batch(params, group)
        loss += 0.10 * (params.Wh - origin).square().mean()
        loss.backward()
        optimizer.step()
        params.clamp(0.09)
        delta = params.push()
        if step % 12 == 0 or step <= 3 or step == args.updates:
            print(f"Block step {step}/{args.updates} {group} loss {loss.item():.3f} elapsed {time.monotonic()-start:.0f}s", flush=True)
        if step % 28 == 0 or step == args.updates:
            scores = classify("dev")
            print("Block dev", scores, flush=True)
            # Preserve the aggregate tool/channel/diagnostic dev score while selecting on replies.
            control = ("plan", "channel", "diagnostic")
            floor = sum(report["head_dev"][key][0] for key in control)
            if score(scores) > best_score and sum(scores[key][0] for key in control) >= floor:
                best, best_score = {**base, **delta}, score(scores)
                report["block_dev"] = scores
                report["block_selected_step"] = step
                export("blocks", best, rows)
    if report["block_selected_step"] == 0:
        best = {**base, **delta}
        report["block_dev"] = scores
        report["block_selected_by_dev"] = False
    else:
        report["block_selected_by_dev"] = True
    export("blocks", best, rows)
    (args.out / "evaluation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    @torch.no_grad()
    def generate(indices, allowed):
        replies = []
        limit = 45
        for offset in range(0, len(indices), 6):
            actual = indices[offset:offset + 6]
            tokens, positions = tg.pad_batch([inputs[i] for i in actual], model.dev)
            cache = model.new_cache(len(actual), tokens.shape[1] + limit)
            last = torch.tensor([[len(inputs[i]) - 1] for i in actual])
            batch = torch.arange(len(actual))
            out = model.forward(tokens, positions, cache)[batch, last[:, 0]]
            stopped = [False] * len(actual)
            outputs = [[] for _ in actual]
            for _ in range(limit):
                logits, _ = logits_at(out, allowed)
                feed = allowed[logits.argmax(1)]
                for i, token in enumerate(feed.tolist()):
                    if not stopped[i] and token != EOS:
                        outputs[i].append(token)
                    stopped[i] |= token == EOS
                if all(stopped):
                    break
                last += 1
                out = model.forward(feed[:, None], last, cache)[:, 0]
            for i, generated in zip(actual, outputs, strict=True):
                replies.append({"category": turns[i].category, "prompt": turns[i].text, "expected": turns[i].reply,
                                "generated": tokenizer.decode_bytes(generated).decode("utf-8", errors="replace").strip()})
        return replies

    eval_indices = by["test", "grounding"]
    # A compact replay sample includes both everyday conversation and earlier board work.
    replay = by["test", "answer"]
    plain = [i for i in replay if not turns[i].text.startswith("Friendly conversation")][:4]
    casual = [i for i in replay if turns[i].text.startswith("Friendly conversation")][:6]
    for name, change, allowed in (
        ("current", base, old_vocab), ("head", warm, rows), ("blocks", best, rows),
    ):
        # Restore the original block parameters when switching from a block variant.
        restore = {key: image[key] for key in best.keys() - base.keys()}
        model.update(restore, list(restore))
        model.update(change, list(change))
        model_report = {"routing": classify("test")}
        print(f"Generating {name} held-out replies", flush=True)
        model_report["grounding"] = generate(eval_indices, torch.tensor(allowed))
        model_report["replay"] = generate(plain + casual, torch.tensor(allowed))
        model_report["exact_grounding"] = sum(row["expected"] == row["generated"] for row in model_report["grounding"])
        model_report["exact_replay"] = sum(row["expected"] == row["generated"] for row in model_report["replay"])
        report[name] = model_report
        (args.out / "evaluation.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(name, {key: value for key, value in model_report.items() if key not in ("grounding", "replay")}, flush=True)


if __name__ == "__main__":
    main()
