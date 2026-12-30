# SPDX-License-Identifier: Apache-2.0
"""Fit the ELA investigation head on the deployed Bonsai FPGA's residuals."""

import argparse
import json
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

from debug_fpga_live import Board
from debug_train import tokens
from probe_investigation import CHOICES, allowed_choices, probe_features, probe_prompt


QUESTIONS = {
    "train": (
        ("Find out what is limiting the stream.", False),
        ("Investigate the live AXI signals.", False),
        ("Trace why the channel is not transferring as expected.", False),
        ("The data path seems slow. Trace the cause.", False),
        ("Look at the endpoint state and then investigate the handshake.", True),
        ("Probe the control and timing signals first.", True),
        ("Show me the actual phase and endpoint flags before looking at packets.", True),
        ("Start with the internal state bank, then inspect valid and ready.", True),
    ),
    "dev": (("Can you diagnose the loss of transfers?", False),
            ("Find the handshakes that are holding up the channel.", False),
            ("Start by inspecting the endpoint controls.", True)),
    "test": (("What is happening on this AXI streaming interface?", False),
             ("Follow the reduced throughput to its source.", False),
             ("Check the state registers and phase before the handshake.", True)),
}
SCENARIOS = (
    ((32, 32, 32, 32), "transfer", "state"),
    ((32, 32, 0, 0), "stall", "receiver_state"),
    ((32, 0, 32, 0), "idle", "source_state"),
    ((32, 32, 20, 20), "stall", "receiver_state"),
    ((32, 20, 32, 20), "idle", "source_state"),
    ((32, 0, 0, 0), "quiescent", "state"),
)


def rows():
    for split, questions in QUESTIONS.items():
        for question, state_first in questions:
            for counts, first, second in SCENARIOS:
                sequence = (second, first) if state_first else (first, second)
                history = []
                for choice in (*sequence, "finish"):
                    yield {"split": split, "question": question, "counts": counts,
                           "history": list(history), "choice": choice}
                    history.append({"choice": choice, "matched": True})
        # A bounded follow-up after a missed trigger should select a different bank.
        for counts, first, _ in SCENARIOS[:3]:
            wrong = "idle" if first != "idle" else "stall"
            yield {"split": split, "question": questions[0][0], "counts": counts,
                   "history": [{"choice": wrong, "matched": False}], "choice": "state"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reuse", type=Path, help="reuse exact residuals from a previous probe dataset")
    parser.add_argument("--token-port", type=int, default=18567)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    examples = list(rows())
    dataset = args.out / "probe-dataset.json"
    cache = args.out / "probe-residuals.npy"
    serialized = json.dumps(examples, indent=2)
    if cache.exists() and (not dataset.exists() or json.loads(dataset.read_text(encoding="utf-8")) != json.loads(serialized)):
        raise ValueError("Existing feature cache belongs to another dataset; use a new output with --reuse")
    dataset.write_text(serialized, encoding="utf-8")
    residuals = list(np.load(cache)) if cache.exists() else []
    if len(residuals) > len(examples):
        raise ValueError("Probe feature cache has too many rows")
    reused = {}
    if args.reuse is not None:
        old_rows = json.loads((args.reuse / "probe-dataset.json").read_text(encoding="utf-8"))
        old_residuals = np.load(args.reuse / "probe-residuals.npy")
        reused = {probe_prompt(row["question"], row["counts"], row["history"]): residual
                  for row, residual in zip(old_rows, old_residuals)}
    board = Board(args.host, args.stage, args.token_port)
    try:
        for i, row in enumerate(examples[len(residuals):], start=len(residuals)):
            prompt = probe_prompt(row["question"], row["counts"], row["history"])
            if prompt not in reused:
                reused[prompt] = board.read(tokens(args.token_port, prompt))
            residuals.append(reused[prompt])
            if (i + 1) % 10 == 0:
                np.save(cache, np.asarray(residuals))
                print(f"FPGA features {i + 1}/{len(examples)}", flush=True)
    finally:
        np.save(cache, np.asarray(residuals))
        board.close()
    labels = np.array([row["choice"] for row in examples])
    splits = np.array([row["split"] for row in examples])
    train, dev, test = (splits == name for name in ("train", "dev", "test"))
    best = None
    def predict(model, features, mask):
        scores = model.decision_function(features[mask])
        for i, row in enumerate(np.array(examples, dtype=object)[mask]):
            scores[i, ~allowed_choices(model.classes_, row["history"])] = -np.inf
        return model.classes_[scores.argmax(axis=1)]

    for scale in (4.0, 12.0, 24.0, 40.0):
        features = np.stack([probe_features(residual, row["counts"], row["history"], scale)
                             for residual, row in zip(residuals, examples)])
        for c in (0.001, 0.01, 0.1, 1.0):
            model = LogisticRegression(C=c, max_iter=1000, class_weight="balanced")
            model.fit(features[train], labels[train])
            accuracy = float((predict(model, features, dev) == labels[dev]).mean())
            if best is None or accuracy > best[0]:
                best = (accuracy, scale, c, model, features)
    accuracy, scale, c, model, features = best
    if sorted(model.classes_.tolist()) != sorted(CHOICES):
        raise RuntimeError("Missing probe actions in training set")
    predicted = predict(model, features, test)
    report = {"features": "KV260 exact FPGA residuals", "train": int(train.sum()),
              "dev": int(dev.sum()), "test": int(test.sum()), "dev_accuracy": accuracy,
              "test_accuracy": float((predicted == labels[test]).mean()), "scale": scale, "C": c,
              "predictions": [{**row, "predicted": str(choice)}
                              for row, choice in zip(np.array(examples, dtype=object)[test], predicted)]}
    np.savez(args.out / "probe-policy.npz", weights=model.coef_.astype(np.float32),
             bias=model.intercept_.astype(np.float32), classes=model.classes_, scale=scale)
    (args.out / "probe-policy-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Probe policy: dev {accuracy:.1%}, fresh test {report['test_accuracy']:.1%}", flush=True)


if __name__ == "__main__":
    main()
