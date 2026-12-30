# SPDX-License-Identifier: Apache-2.0
"""Train a residual tool head and a deployable fixed-point final gain update."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import re
from pathlib import Path
import shutil
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import numpy as np

from debug_dataset import ACTIONS, response_messages


def post(port, route, value, timeout=120):
    request = Request(
        f"http://127.0.0.1:{port}/{route}",
        json.dumps(value).encode(),
        {"Content-Type": "application/json"},
    )
    if route not in ("tokenize", "detokenize", "apply-template"):
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urlopen(request, timeout=max(0.1, min(3, deadline - time.monotonic()))) as response:
                return json.load(response)
        except HTTPError:
            raise
        except (OSError, URLError):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.5, remaining))


def tokens(port, text):
    return post(port, "tokenize", {"content": text, "add_special": False, "parse_special": True}, timeout=10)[
        "tokens"
    ]


def chat_prefix(port, question, facts, history=()):
    result = post(
        port,
        "apply-template",
        {
            "messages": response_messages(question, facts, history),
            "add_generation_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
        }, timeout=10,
    )
    return tokens(port, result["prompt"])


def load_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def prepare(out, name, port):
    rows = load_rows(out / f"{name}.jsonl")
    eos = tokens(port, "<|im_end|>")
    if len(eos) != 1:
        raise ValueError("Unexpected end token")

    def encode(row):
        if name == "policy":
            ids = tokens(port, row["prompt"])
            return {**row, "first": len(ids) - 1, "tokens": ids, "targets": []}
        ids = chat_prefix(port, row["question"], row["facts"])
        target = tokens(port, row["reply"]) + eos
        return {**row, "first": len(ids) - 1, "tokens": ids + target[:-1], "targets": target}

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(encode, rows))
    rows.sort(key=lambda row: row["tokens"])
    if max(len(row["tokens"]) for row in rows) > 128:
        raise ValueError(
            f"Training example exceeds staged FPGA context: {max(len(row['tokens']) for row in rows)}"
        )
    (out / f"{name}-rows.json").write_text(json.dumps(rows), encoding="utf-8")
    (out / f"{name}-tokens.txt").write_text(
        "".join(" ".join(map(str, [r["first"], *r["tokens"]])) + "\n" for r in rows),
        encoding="ascii",
    )
    print(
        f"{name}: {len(rows)} rows, {sum(len(r['tokens']) for r in rows):,} prompt/target tokens",
        flush=True,
    )


def read_features(out, name):
    rows = json.loads((out / f"{name}-rows.json").read_text(encoding="utf-8"))
    residuals, targets, splits = [], [], []
    with (out / f"{name}-features.bin").open("rb") as stream:
        for row in rows:
            count = len(row["tokens"]) - row["first"]
            stream.seek(count * 6144 * 4, 1)
            result = np.fromfile(stream, dtype="<f4", count=count * 2048)
            if result.size != count * 2048:
                raise ValueError("Truncated residual cache")
            residuals.append(result.reshape(count, 2048))
            targets.extend(row["targets"] if name == "reply" else [ACTIONS.index(row["expected"])])
            splits.extend([row["split"]] * count)
        if stream.read(1):
            raise ValueError("Unexpected trailing features")
    return rows, np.concatenate(residuals), np.array(targets), np.array(splits)


def residual_normalized(x):
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12) * np.sqrt(x.shape[-1])


def read_gates(out, name, groups=None):
    rows = json.loads((out / f"{name}-rows.json").read_text(encoding="utf-8"))
    gates = []
    with (out / f"{name}-features.bin").open("rb") as stream:
        for row in rows:
            count = len(row["tokens"]) - row["first"]
            g = np.fromfile(stream, dtype="<f4", count=count * 6144).reshape(count, 96, 64)
            gates.append(g if groups is None else g[:, groups, :].copy())
            stream.seek(count * 2048 * 4, 1)
    return np.concatenate(gates)


def apply_scale_update(out, name, raw, delta):
    with np.load(delta) as patch:
        groups, trits, change = patch["groups"], patch["trits"], patch["delta"]
    gates = read_gates(out, name, groups)
    for group in range(len(groups)):
        raw += (gates[:, group] @ trits[group].T) * change[group]
    return raw


INTENTS = ("chat", "inspect", "repair", "read", "status", "history")
ROUTES = {
    "chat": "reply",
    "inspect": "capture",
    "repair": "capture",
    "read": "capture",
    "status": "status",
    "history": "history",
}
OBSERVATION = re.compile(
    r"(\d+) clocks; valid (\d+); ready (\d+); accepted (\d+); stalled (\d+); "
    r"ordered (yes|no); control (\d+)\."
)


def question_from_prompt(prompt):
    return prompt.split("\nUser: ", 1)[1].split("\nNext action:", 1)[0]


def typed_observation(prompt):
    match = OBSERVATION.search(prompt)
    if not match:
        return np.zeros(13, dtype=np.float32)
    n, v, r, t, stalls = map(int, match.groups()[:5])
    control = int(match[7])
    return np.asarray(
        [
            n / 32,
            v / n,
            r / n,
            t / n,
            stalls / n,
            match[6] == "yes",
            bool(control & 1),
            bool(control & 2),
            bool(control & 4),
            (control >> 3 & 7) / 7,
            control == 0,
            control & 3 == 3,
            "(stale)" in prompt,
        ],
        dtype=np.float32,
    )


def policy_vector(residual, prompt, intent, scale):
    intent_features = np.eye(len(INTENTS), dtype=np.float32)[intent]
    return np.concatenate(
        (residual_normalized(residual), scale * typed_observation(prompt), scale * intent_features)
    )


def fit_policy(out, delta=None, supplement=None):
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import classification_report
    from sklearn.feature_extraction.text import TfidfVectorizer

    rows, raw, labels, split = read_features(out, "policy")
    if delta is not None:
        raw = apply_scale_update(out, "policy", raw, delta)
    if supplement is not None:
        extra_rows, extra_raw, extra_labels, extra_split = read_features(supplement, "policy")
        if delta is not None:
            extra_raw = apply_scale_update(supplement, "policy", extra_raw, delta)
        rows += extra_rows
        raw = np.concatenate((raw, extra_raw))
        labels = np.concatenate((labels, extra_labels))
        split = np.concatenate((split, extra_split))
    x = residual_normalized(raw)
    prompts = np.array([r["prompt"] for r in rows])
    questions = [question_from_prompt(p) for p in prompts]
    intent_labels = np.array([INTENTS.index(r["intent"]) for r in rows])
    initial = np.array(["Evidence: none" in p for p in prompts])
    train, dev, test = (split == s for s in ("train", "dev", "test"))

    def choose_model(features, target, train_mask, dev_mask, candidates):
        best = None
        for c in candidates:
            model = LogisticRegression(C=c, max_iter=400, class_weight="balanced")
            model.fit(features[train_mask], target[train_mask])
            result = model.predict(features[dev_mask])
            accuracy = float((result == target[dev_mask]).mean())
            if best is None or accuracy > best[0]:
                best = (accuracy, c, model)
        return best

    cs = (0.0003, 0.001, 0.003, 0.01, 0.03, 0.1)
    intent_acc, intent_c, intent_model = choose_model(
        x, intent_labels, train & initial, dev & initial, cs
    )
    initial_intents = intent_model.predict(x[initial])
    question_intent = {
        (r["split"], q): int(i)
        for r, q, i in zip(
            np.array(rows, dtype=object)[initial], np.array(questions)[initial], initial_intents
        )
    }
    predicted_intents = np.array(
        [question_intent[(r["split"], q)] for r, q in zip(rows, questions)]
    )
    predicted_intents[initial] = initial_intents
    best = None
    for scale in (5.0, 15.0, 30.0):
        combined = np.stack(
            [policy_vector(r, p, i, scale) for r, p, i in zip(raw, prompts, predicted_intents)]
        )
        acc, c, m = choose_model(combined, labels, train & ~initial, dev & ~initial, cs)
        print(f"after-evidence typed scale={scale}: dev {acc:.3f}", flush=True)
        if best is None or acc > best[0]:
            best = (acc, c, scale, m, combined)
    _, action_c, scale, action_model, combined = best
    predicted = np.empty(len(rows), dtype=int)
    predicted[initial] = [ACTIONS.index(ROUTES[INTENTS[i]]) for i in predicted_intents[initial]]
    predicted[~initial] = action_model.predict(combined[~initial])
    report = {
        "kind": "residual intent head and learned post-observation policy with typed evidence",
        "representation": ("tuned GGUF residual" if delta is not None else "stock GGUF residual")
        + " on CPU; exact FPGA residual calibration remains pending",
        "intent_C": intent_c,
        "action_C": action_c,
        "typed_scale": scale,
        "intent_dev_accuracy": intent_acc,
        "dev_accuracy": float((predicted[dev] == labels[dev]).mean()),
        "test_accuracy": float((predicted[test] == labels[test]).mean()),
        "initial_test_accuracy": float(
            (predicted[test & initial] == labels[test & initial]).mean()
        ),
        "after_test_accuracy": float(
            (predicted[test & ~initial] == labels[test & ~initial]).mean()
        ),
        "test_count": int(test.sum()),
        "per_action": classification_report(
            labels[test],
            predicted[test],
            labels=np.arange(len(ACTIONS)),
            target_names=ACTIONS,
            output_dict=True,
            zero_division=0,
        ),
    }
    vectorizer = TfidfVectorizer(ngram_range=(1, 2))
    vectorizer.fit(prompts[train])
    text_x = vectorizer.transform(prompts)
    text_model = LogisticRegression(C=1.0, class_weight="balanced", max_iter=500)
    text_model.fit(text_x[train], labels[train])
    report["text_baseline_accuracy"] = float(
        (text_model.predict(text_x[test]) == labels[test]).mean()
    )
    np.savez(
        out / "policy-head.npz",
        intent_weights=intent_model.coef_.astype(np.float32),
        intent_bias=intent_model.intercept_.astype(np.float32),
        intent_classes=intent_model.classes_,
        action_weights=action_model.coef_.astype(np.float32),
        action_bias=action_model.intercept_.astype(np.float32),
        action_classes=action_model.classes_,
        typed_scale=scale,
    )
    report["test_rows"] = [
        {"id": row["id"], "expected": ACTIONS[int(y)], "predicted": ACTIONS[int(p)]}
        for row, y, p in zip(np.array(rows, dtype=object)[test], labels[test], predicted[test])
    ]
    (out / "policy-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    "dev_accuracy",
                    "test_accuracy",
                    "initial_test_accuracy",
                    "after_test_accuracy",
                    "test_count",
                    "text_baseline_accuracy",
                )
            },
            indent=2,
        )
    )


def fit_gain(out, model_path, gguf_source, dictionary_path, steps, group_count=8):
    import torch
    from torch.nn import functional as F

    sys.path.insert(0, str(gguf_source.resolve()))
    import gguf

    torch.set_num_threads(6)
    torch.manual_seed(31)
    _, raw, labels, split = read_features(out, "reply")
    reader = gguf.GGUFReader(model_path)
    tensors = {tensor.name: tensor for tensor in reader.tensors}
    base = torch.from_numpy(tensors["output_norm.weight"].data.astype(np.float32).copy())
    base = torch.round(base * 2048) / 2048
    emb = tensors["token_embd.weight"]
    # Dequantize once. This is the actual tied ternary head, not an auxiliary text model.
    head = torch.from_numpy(gguf.dequantize(emb.data, emb.tensor_type).copy()).to(torch.bfloat16)
    raw_x = torch.from_numpy(raw)
    labels = torch.from_numpy(labels).long()
    train = torch.from_numpy(np.flatnonzero(split == "train"))
    dev = torch.from_numpy(np.flatnonzero(split == "dev"))
    test = torch.from_numpy(np.flatnonzero(split == "test"))

    # Select high-activity groups of the final down projection using TRAIN only.
    gates = read_gates(out, "reply")
    energy = np.mean(gates[train.numpy()] ** 2, axis=(0, 2))
    groups = np.sort(np.argsort(energy)[-group_count:])
    down = tensors["blk.27.ffn_down.weight"]
    packed = down.data.reshape(2048, 96, 18)
    scale = np.ascontiguousarray(packed[:, groups, :2]).view("<f2")[..., 0].T.copy()
    digits = (packed[:, groups, 2:, None] >> np.array([0, 2, 4, 6], dtype=np.uint8)) & 3
    trits = (digits.reshape(2048, len(groups), 64).astype(np.int8) - 1).transpose(1, 0, 2).copy()
    trits[scale == 0] = 0
    if not np.isin(trits, (-1, 0, 1)).all():
        raise ValueError("The selected groups must be ternary")
    dictionary = np.fromfile(dictionary_path, dtype="<u4")
    n = int(dictionary[4])
    codebook = torch.from_numpy(
        (dictionary[8 + 1024 : 8 + 1024 + n] & 0x7FFF).astype(np.float32) / 32768
    )
    base_scale = torch.from_numpy(scale.astype(np.float32))
    if not np.isin(scale.astype(np.float32), codebook.numpy()).all():
        raise ValueError("Base scales are not on the deployment dictionary")
    # Cache group dot products, not dense weights. Changes to only the last MLP
    # do not alter its gate input for the same teacher-forced prefix.
    dots = torch.empty((len(raw), len(groups), 2048), dtype=torch.float16)
    for i, group in enumerate(groups):
        d = torch.from_numpy(gates[:, group, :]) @ torch.from_numpy(trits[i].astype(np.float32)).T
        dots[:, i, :] = d.to(torch.float16)
    del gates
    print(f"Training groups {groups.tolist()} and final Q11 gain", flush=True)

    def rms(x):
        return x * torch.rsqrt(x.square().mean(-1, keepdim=True) + 1e-6)

    gain = torch.nn.Parameter(base.clone())
    scale_param = torch.nn.Parameter(base_scale.clone())
    opt = torch.optim.AdamW(
        [{"params": [gain], "lr": 0.003}, {"params": [scale_param], "lr": 0.00015}], weight_decay=0
    )
    history = []

    def projected():
        qgain = torch.round(gain * 2048).clamp(-32767, 32767) / 2048
        hi = torch.searchsorted(codebook, scale_param.contiguous()).clamp(1, len(codebook) - 1)
        lo = hi - 1
        qs = torch.where(
            scale_param - codebook[lo] <= codebook[hi] - scale_param, codebook[lo], codebook[hi]
        )
        qs = torch.where(base_scale == 0, base_scale, qs)
        return gain + (qgain - gain).detach(), scale_param + (qs - scale_param).detach()

    def hidden(batch, weight, scales):
        delta = scales - base_scale
        x = raw_x[batch] + (dots[batch].float() * delta).sum(1)
        return rms(x) * weight

    # Include the stock competitors at a deterministic subset of training tokens.
    with torch.no_grad():
        candidate = [labels[train]]
        sample = train[torch.randperm(len(train))[: min(1024, len(train))]]
        for batch in sample.split(64):
            scores = F.linear(hidden(batch, base, base_scale).to(torch.bfloat16), head).float()
            candidate.append(scores.topk(40, dim=-1).indices.flatten())
        columns = torch.cat(candidate).unique(sorted=True)
        subhead = head[columns]
        local_labels = torch.searchsorted(columns, labels[train])

    @torch.no_grad()
    def evaluate(indices, weight, scales):
        loss = correct = 0
        for batch in indices.split(64):
            scores = F.linear(hidden(batch, weight, scales).to(torch.bfloat16), head).float()
            loss += float(F.cross_entropy(scores, labels[batch], reduction="sum"))
            correct += int((scores.argmax(-1) == labels[batch]).sum())
        return {"loss": loss / len(indices), "correct": correct, "total": len(indices)}

    dev_sample = dev[torch.randperm(len(dev))[: min(768, len(dev))]]
    baseline = evaluate(dev_sample, base, base_scale)
    history.append({"step": 0, **baseline})
    print("baseline", baseline, flush=True)
    best = (baseline["loss"], base.clone(), base_scale.clone(), 0)
    for step in range(1, steps + 1):
        indices = torch.randint(len(train), (64,))
        batch = train[indices]
        opt.zero_grad()
        weight, scales = projected()
        logits = F.linear(hidden(batch, weight, scales).to(torch.bfloat16), subhead).float()
        loss = F.cross_entropy(logits, local_labels[indices])
        loss = (
            loss
            + 0.1 * (weight - base).square().mean()
            + 50 * (scales - base_scale).square().mean()
        )
        loss.backward()
        opt.step()
        with torch.no_grad():
            scale_param.clamp_(0, float(codebook[-1]))
        if step % 75 == 0 or step == steps:
            q, qs = (v.detach() for v in projected())
            result = evaluate(dev_sample, q, qs)
            history.append({"step": step, **result})
            print(history[-1], flush=True)
            if result["loss"] < best[0]:
                best = (result["loss"], q.clone(), qs.clone(), step)

    chosen, chosen_scale = best[1].numpy(), best[2].numpy()
    target = out / "bonsai-1.7b-debug-q11.gguf"
    shutil.copyfile(model_path, target)
    patched = gguf.GGUFReader(target, mode="r+")
    tensor = next(t for t in patched.tensors if t.name == "output_norm.weight")
    tensor.data[:] = chosen.astype(tensor.data.dtype)
    dst = next(t for t in patched.tensors if t.name == down.name).data.reshape(2048, 96, 18)
    for i, group in enumerate(groups):
        dst[:, group, :2] = (
            np.ascontiguousarray(chosen_scale[i].astype("<f2")).view(np.uint8).reshape(2048, 2)
        )
    patched.data.flush()
    np.savez(
        out / "scale-patch.npz", groups=groups, trits=trits, delta=chosen_scale - base_scale.numpy()
    )
    report = {
        "parameters": ["output_norm.weight", down.name],
        "format": "signed Q11 gains and existing Q15 dictionary scales; ternary signs unchanged",
        "groups": groups.tolist(),
        "chosen_step": best[3],
        "changed_gains": int(np.count_nonzero(chosen - base.numpy())),
        "changed_scales": int(np.count_nonzero(chosen_scale - base_scale.numpy())),
        "train_tokens": len(train),
        "dev_tokens": len(dev),
        "test_tokens": len(test),
        "history": history,
        "dev_base": evaluate(dev, base, base_scale),
        "dev_tuned": evaluate(dev, best[1], best[2]),
        "test_base": evaluate(test, base, base_scale),
        "test_tuned": evaluate(test, best[1], best[2]),
    }
    (out / "gain-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("prepare-policy", "prepare-reply", "fit-policy", "fit-gain")
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18567)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--gguf-source", type=Path)
    parser.add_argument("--steps", type=int, default=300)
    parser.add_argument("--dictionary", type=Path)
    parser.add_argument("--groups", type=int, default=8)
    parser.add_argument("--delta", type=Path)
    parser.add_argument("--supplement", type=Path)
    args = parser.parse_args()
    if args.phase.startswith("prepare-"):
        prepare(args.out, args.phase.split("-")[1], args.port)
    elif args.phase == "fit-policy":
        fit_policy(args.out, args.delta, args.supplement)
    else:
        fit_gain(args.out, args.model, args.gguf_source, args.dictionary, args.steps, args.groups)


if __name__ == "__main__":
    main()
