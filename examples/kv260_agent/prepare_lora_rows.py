# SPDX-License-Identifier: Apache-2.0
"""Prepare a larger, capture-disjoint FCAPZ corpus for quantization-aware SFT."""
import argparse
import json
import random
from pathlib import Path

from debug_train import tokens
from prepare_raw_reply_rows import CAUSE
from raw_reply_prompt import prefix, header

STATUS = {
    "train": ("What are the endpoint states?", "Are both ends running?", "Is either port disabled?",
              "Check the enable controls.", "Which endpoints are off?", "Read the current configuration.",
              "Tell me if the source is stopped.", "Is the receiver paused?", "Summarize the endpoint enables.",
              "Check the stream control bits.", "Are the sender and receiver enabled?", "What does EIO report?",
              "Check whether both ports can run.", "Is the transmitting side active?", "What is the sink state?",
              "Read back the endpoint settings.", "Are the controls allowing traffic?", "Report which sides are enabled.",
              "Check the stream endpoints.", "What is the current transmit and receive configuration?",
              "Is there a stop or pause configured?", "Show me the endpoint control status.",
              "Which side has been halted?", "Tell me how the two sides are configured."),
    "dev": ("Are any endpoint enables deasserted?", "What does the control register say about each side?",
            "Are the two participants allowed to exchange data?", "Report the active endpoint inhibits."),
    "test": ("Check if either side has been switched off.", "Which end is prevented from running by its setting?",
             "What are the current run or stop settings on the link?"),
}
DIAGNOSIS = {
    "train": ("Why is the stream slow?", "What is holding up the data?", "Explain the observed transfer rate.",
              "Analyze the handshake capture.", "What caused the missed transfers?", "Diagnose the current flow.",
              "Why did the data not move on every beat?", "What does this trace show?", "Interpret the valid and ready signals.",
              "Find the source of the bottleneck.", "What is the stream doing right now?", "Explain how the endpoints are behaving.",
              "Summarize this ELA measurement.", "Is this sender or receiver limited?", "Explain the transfer count.",
              "What is responsible for any reduced bandwidth?", "Inspect the live AXI stream.", "Why are there gaps in traffic?",
              "Check whether flow is healthy.", "What could be preventing the handshake?", "Explain the reason for this sample count.",
              "Tell me what these measurements imply.", "Find the cause of the observed throughput.", "Make sense of the stream capture."),
    "dev": ("Can the captured handshake rates explain the bottleneck?", "Which participant determines the measured bandwidth?",
            "Determine the cause of the data flow pattern.", "What do the observed stalls and transfers suggest?"),
    "test": ("Pinpoint the constraint shown by the captured cycles.", "Why did this observation deliver that many beats?",
             "Use the live evidence to identify what is limiting the exchange."),
}
HISTORY = {
    "train": ("Compare these two captures.", "Did the throughput improve?", "What changed in the accepted beats?",
              "Were more or fewer transfers accepted?", "Compare before and after.", "Tell me the change in transfer rate.",
              "How does the latest capture differ?", "Review the two stored observations."),
    "dev": ("How did the stream performance evolve?", "What is the measured difference across recordings?"),
    "test": ("Did the accepted count rise, fall, or remain fixed?", "Summarize the change across these two windows."),
}
IDENTITY = {"train": ("Hi", "Hello", "Who are you?", "What can you help with?", "Tell me about yourself.",
                      "Hi, what do you do?", "What is your role?", "How can you assist me?"),
            "dev": ("What kind of assistant are you?", "Good morning, can you introduce yourself?"),
            "test": ("Hey there, what's your function?", "Who is speaking and what can you help me with?")}


def prepare(records, port):
    rng = random.Random(821)
    rows = []
    seen = set()
    eos = tokens(port, "<|im_end|>")
    if len(eos) != 1:
        raise ValueError("Unexpected end-of-turn token")

    def add(split, kind, fixture, question, facts, reply, evidence, control=None):
        ids = prefix(port, question, facts, control=control, format_version=2)
        lead = header(facts, 2)
        result = tokens(port, lead + " " + reply if lead else reply)
        if lead:
            leading = tokens(port, lead)
            if result[:len(leading)] != leading:
                raise ValueError("Header tokenization mismatch")
            result = result[len(leading):]
        target = result + eos
        if len(ids) + len(target) - 1 > 128:
            raise ValueError("Reply exceeds FPGA context")
        key = tuple(ids)
        if key in seen:
            return
        seen.add(key)
        rows.append(dict(id=len(rows), split=split, kind=kind, fixture=fixture, question=question,
                         facts=facts, reply=reply, prompt=ids, target=target, evidence=evidence))

    for split in ("train", "dev", "test"):
        subset = [r for r in records if r["split"] == split]
        for fixture in CAUSE:
            examples = [r for r in subset if r["fixture"] == fixture]
            variants = 2 if split == "train" else 1
            for index, r in enumerate(examples):
                control = r["control"]
                sender = "stopped" if control & 2 else "enabled"
                receiver = "paused" if control & 1 else "enabled"
                status = f"Control {control}. Source stopped: {bool(control & 2)}. Receiver paused: {bool(control & 1)}."
                for i in range(variants):
                    q = index * variants + i
                    add(split, "status", fixture, STATUS[split][q], status,
                        f"The sender is {sender} and the receiver is {receiver}.", [r["id"]])
                    add(split, "diagnosis", fixture, DIAGNOSIS[split][q], r["facts"],
                        f"{CAUSE[fixture]}; {r['transfers']}/{r['cycles']} clocks transferred.", [r["id"]], control)
        # Include contrasts for both directions and unchanged transfer counts.
        for trend, predicate in (("decreased", lambda a, b: a > b), ("increased", lambda a, b: a < b),
                                 ("stayed the same", lambda a, b: a == b)):
            pairs = [(a, b) for a in subset for b in subset if a["id"] != b["id"]
                     and predicate(a["transfers"], b["transfers"])]
            rng.shuffle(pairs)
            for i, (a, b) in enumerate(pairs[:(56 if split == "train" else 8)]):
                f, l = a["transfers"], b["transfers"]
                facts = f"Earlier capture: {f}/32 accepted. Latest capture: {l}/32 accepted. Throughput {trend}."
                add(split, "history", None, HISTORY[split][i % len(HISTORY[split])], facts,
                    f"Throughput {trend} from {f}/32 to {l}/32.", [a["id"], b["id"]])
        for question in IDENTITY[split]:
            add(split, "identity", None, question, "", "I am Bonsai, the FPGA debugging assistant.", [])
    return sorted(rows, key=lambda r: r["prompt"] + r["target"])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--evidence", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--port", type=int, default=18567)
    a = p.parse_args()
    rows = prepare(json.loads(a.evidence.read_text(encoding="utf-8")), a.port)
    a.out.mkdir(parents=True, exist_ok=True)
    for name, subset in (("rows", rows), ("fit", [r for r in rows if r["split"] != "test"]),
                         ("test", [r for r in rows if r["split"] == "test"])):
        (a.out / (name + ".json")).write_text(json.dumps(subset, indent=2), encoding="utf-8")
    with (a.out / "fit-tokens.txt").open("w", encoding="ascii") as stream:
        for r in rows:
            if r["split"] != "test":
                stream.write(" ".join(map(str, [len(r["prompt"]) - 1, *r["prompt"], *r["target"][:-1]])) + "\n")
    for split in ("train", "dev", "test"):
        subset = [r for r in rows if r["split"] == split]
        print(split, len(subset), "requests", sum(len(r["target"]) for r in subset), "target tokens", flush=True)
