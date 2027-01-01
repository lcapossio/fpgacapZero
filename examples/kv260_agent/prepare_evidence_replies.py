# SPDX-License-Identifier: Apache-2.0
"""Build explanation supervision from separately acquired physical FCAPZ evidence."""
import argparse
import json
from pathlib import Path

from debug_train import chat_prefix, tokens

STATUS_QUESTIONS = {
    "train": ("Is the sender enabled right now?", "Is the receiver paused?",
              "Are the source and sink operating?"),
    "dev": ("Which end is disabled at present?",),
    "test": ("Have either endpoint's controls switched it off at this moment?",)
}
DIAGNOSIS_QUESTIONS = {
    "train": ("Explain the current stream problem.", "What is causing the link to slow down?",
              "Tell me the origin of the missing transfers."),
    "dev": ("What conclusion do the sampled handshakes support?",),
    "test": ("Where does the data path appear to be held up? Please only observe.",)
}
IDENTITY = {
    "train": ("Introduce yourself briefly.", "What assistant is this?", "Who are you?"),
    "dev": ("What is your name and role?",),
    "test": ("Who is responding to me in this console?",)
}


def status_target(control, scope):
    sender = "The sender is stopped" if control & 2 else "The sender is running"
    receiver = "the receiver is paused" if control & 1 else "the receiver is not paused"
    if scope == 0:
        return sender + "."
    if scope == 1:
        return receiver.capitalize() + "."
    return sender + " and " + receiver + "."


def diagnosis_target(record):
    explanations = {
        "healthy": "Both endpoints are transferring normally",
        "paused": "The receiver is paused and blocking the sender",
        "stopped": "The sender is stopped while the receiver is ready",
        "both": "Both endpoints are disabled",
        "backpressure": "Receiver backpressure is limiting throughput",
        "paced": "Source pacing is limiting throughput",
    }
    return f"{explanations[record['fixture']]}; {record['transfers']} of {record['cycles']} clocks transferred."


def reply_prefix(port, question, facts):
    prompted = question + (" Answer in one short sentence using only the measurements." if facts else "")
    ids = chat_prefix(port, prompted, facts)
    if len(ids) + 24 > 128:
        ids = chat_prefix(port, question, facts)
    if len(ids) + 24 > 128 and " ELA confirmed " in facts:
        ids = chat_prefix(port, question, facts.split(" ELA confirmed ", 1)[0])
    return ids


def build(records, port):
    rows = []
    eos = tokens(port, "<|im_end|>")
    assert len(eos) == 1

    def add(split, fixture, kind, question, facts, reply, evidence=None):
        prompt = reply_prefix(port, question, facts)
        target = tokens(port, reply) + eos
        if len(prompt) + len(target) - 1 > 128 or len(prompt) + 16 > 128:
            raise ValueError(f"Example exceeds FPGA context: {question}")
        rows.append({"id": len(rows), "split": split, "fixture": fixture, "kind": kind,
                     "question": question, "facts": facts, "reply": reply,
                     "prompt": prompt, "target": target, "evidence": evidence})

    for record in records:
        split, repeat, control = record["split"], record["repeat"], record["control"]
        fixture = record["fixture"]
        status = f"Control {control}. Source stopped: {bool(control & 2)}. Receiver paused: {bool(control & 1)}."
        add(split, fixture, "status", STATUS_QUESTIONS[split][repeat], status,
            status_target(control, repeat if split == "train" else 2), record)
        add(split, fixture, "diagnosis", DIAGNOSIS_QUESTIONS[split][repeat], record["facts"],
            diagnosis_target(record), record)
    for split, questions in IDENTITY.items():
        for question in questions:
            add(split, None, "identity", question, "", "I am Bonsai, the FPGA debugging assistant.")
    # Use measured trace pairs rather than fabricated counts.
    for split in ("train", "dev", "test"):
        subset = {r["fixture"]: r for r in records if r["split"] == split}
        pairs = [("healthy", "paused"), ("paused", "healthy"), ("backpressure", "paced")]
        questions = {
            "train": "How did the two saved captures differ?",
            "dev": "What change in accepted transfers do the recordings show?",
            "test": "How does the latest recording compare with the earlier one?",
        }
        for a, b in pairs:
            earlier, latest = subset[a], subset[b]
            first, last = earlier["transfers"], latest["transfers"]
            trend = "increased" if last > first else "decreased" if last < first else "stayed the same"
            facts = f"Earlier capture: {first}/32 accepted. Latest capture: {last}/32 accepted. Throughput {trend}."
            add(split, None, "history", questions[split], facts,
                f"Throughput {trend}: the earlier capture accepted {first}/32 and the latest accepted {last}/32.",
                [earlier, latest])
    return sorted(rows, key=lambda r: r["prompt"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18567)
    args = parser.parse_args()
    rows = build(json.loads(args.evidence.read_text()), args.port)
    args.out.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"{len(rows)} examples; {sum(len(r['target']) for r in rows)} supervised tokens")
