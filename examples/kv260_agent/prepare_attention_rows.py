# SPDX-License-Identifier: Apache-2.0
"""Create identical-question cause groups and capture-disjoint acceptance prompts."""
import argparse
import json
from pathlib import Path
import random

from debug_train import chat_prefix, tokens
from prepare_raw_reply_rows import CAUSE
from raw_reply_prompt import header, measurements, prefix


QUESTIONS = {
    "train": (
        "What is restricting this link?", "Explain this AXI handshake window.", "Identify the transfer constraint.",
        "Why are there missing accepted beats?", "What accounts for the observed rate?", "Diagnose the current connection.",
        "Where is the flow being held up?", "What caused these accepted beats?", "Interpret the waveform and controls.",
        "Explain the cause visible in this trace.", "What does the handshake tell us?", "Summarize the root cause.",
        "Which endpoint determines the rate?", "Inspect the reason for this throughput.", "Why is this many beats accepted?",
        "What is causing the current stream behavior?", "Read the evidence and identify the cause.", "What explains the count?",
        "Is anything preventing full throughput?", "Diagnose the limiting condition.", "What is happening to the flow?",
        "Explain this measured stream state.", "What is responsible for the accepted rate?", "What can we conclude from this ELA trace?",
    ),
    "dev": (
        "Explain why these handshakes succeeded.", "Which side is responsible for this observation?",
        "Identify the restriction behind this measured count.", "Interpret the captured controls and handshakes.",
        "Why that number of accepted beats?", "What is the observed flow's limiting condition?",
    ),
    "test": (
        "What sets this window's rate?", "Which endpoint behavior explains the accepted samples?",
        "Read the evidence and pinpoint the limiting mechanism.", "Why are these beats being accepted or rejected?",
        "What cause do the measurements reveal?", "What accounts for the handshake pattern here?",
        "Determine the actual reason behind this short capture.", "Diagnose this recorded AXI exchange.",
    ),
}


def prepare(records, port):
    if len({r["id"] for r in records})!=len(records):
        raise ValueError("Duplicate capture parent ID")
    if any(r["group"].split("-")[0]!=r["split"] for r in records):
        raise ValueError("Capture group and split disagree")
    rows = []
    eos = tokens(port, "<|im_end|>")
    if len(eos) != 1:
        raise ValueError("Unexpected end-of-turn token")
    digits = sorted({t for digit in "0123456789" for t in tokens(port, digit)})

    def add(split, kind, fixture, question, facts, reply, evidence, group=None, control=None, extra=False):
        ids = prefix(port, question, facts, control=control, format_version=2)
        lead = header(facts, 2)
        target = tokens(port, lead + " " + reply if lead else reply)
        if lead:
            leading = tokens(port, lead)
            if target[:len(leading)] != leading:
                raise ValueError("Header tokenization mismatch")
            target = target[len(leading):]
        target += eos
        if len(target)>min(48,128-len(ids)):
            raise ValueError("FPGA context overflow")
        if kind == "diagnosis":
            compact = measurements(facts, control, 2)
            if not compact.startswith("FCAPZ "):
                raise ValueError("A diagnosis prompt would expose the derived cause label")
            expected = chat_prefix(port, question+" State the cause and accepted/total transfers in one sentence.", compact)
            if ids != expected + tokens(port, lead):
                raise ValueError("Matched diagnosis lost the uniform instruction")
        rows.append(dict(id=len(rows), split=split, kind=kind, fixture=fixture, question=question,
                         facts=facts, reply=reply, prompt=ids, target=target, evidence=evidence,
                         group=group, extra_count=extra, digit_ids=digits))

    for rec in records:
        split, index = rec["group"].split("-")
        question = QUESTIONS[split][int(index)]
        add(split, "diagnosis", rec["fixture"], question, rec["facts"],
            f"{CAUSE[rec['fixture']]}; {rec['transfers']}/{rec['cycles']} clocks transferred.", [rec["id"]],
            rec["group"], rec["control"], rec["extra_count"])

    # Fresh independent regression questions, using only test capture parents.
    subset = [r for r in records if r["split"] == "test" and not r["extra_count"]]
    for j, fixture in enumerate(("healthy", "paused", "stopped", "both")):
        rec = next(r for r in subset if r["fixture"] == fixture)
        c = rec["control"]
        sender, receiver = ("stopped" if c & 2 else "enabled"), ("paused" if c & 1 else "enabled")
        add("test", "status", fixture, ("Report the current run controls at either end.",
            "Is the link configured to let both ports run?", "Read whether the two participants are inhibited.",
            "Which endpoint enable settings are in effect?")[j],
            f"Control {c}. Source stopped: {bool(c&2)}. Receiver paused: {bool(c&1)}.",
            f"The sender is {sender} and the receiver is {receiver}.", [rec["id"]])
    by_name = {fixture:next(r for r in subset if r["fixture"] == fixture and r["cycles"] == 32)
               for fixture in CAUSE}
    for j, (a,b) in enumerate((("healthy","paused"),("stopped","healthy"),("backpressure","paced"),("both","paused"))):
        f,l=by_name[a]["transfers"],by_name[b]["transfers"]
        trend="increased" if l>f else "decreased" if l<f else "stayed the same"
        add("test", "history", None, ("Describe the before and after accepted counts.", "How has the accepted-beat rate changed?",
            "What is the difference in throughput in those two captures?", "Compare the measurements across the saved windows.")[j],
            f"Earlier capture: {f}/32 accepted. Latest capture: {l}/32 accepted. Throughput {trend}.",
            f"Throughput {trend} from {f}/32 to {l}/32.", [by_name[a]["id"],by_name[b]["id"]])
    for q in ("Hello, which assistant is this?", "Tell me your name and your task."):
        add("test", "identity", None, q, "", "I am Bonsai, the FPGA debugging assistant.", [])
    return sorted(rows, key=lambda r:r["prompt"]+r["target"])


def merge_replay(out, prior_rows, prior_cache):
    new = json.loads((out/"new-fit.json").read_text())
    prior = json.loads(prior_rows.read_text())
    rng=random.Random(1904)
    indices=[]
    for split, limits in (("train", {"status":32,"history":24,"identity":8}),
                          ("dev", {"status":12,"history":12,"identity":2})):
        for kind, count in limits.items():
            options=[i for i,r in enumerate(prior) if r["split"]==split and r["kind"]==kind]
            rng.shuffle(options)
            indices.extend(options[:count])
    offsets=[0]
    for row in prior:
        offsets.append(offsets[-1]+(len(row["prompt"])+len(row["target"])-1)*2048*4)
    if prior_cache.stat().st_size != offsets[-1]:
        raise ValueError("Previous cache size mismatch")
    rows=list(new)
    with (out/"fit-cache.bin").open("wb") as dest, (out/"new-prefix.bin").open("rb") as source, prior_cache.open("rb") as replay:
        import shutil
        expected=sum((len(r["prompt"])+len(r["target"])-1)*2048*4 for r in new)
        if (out/"new-prefix.bin").stat().st_size != expected:
            raise ValueError("New frozen prefix cache incomplete")
        shutil.copyfileobj(source,dest)
        for i in indices:
            row=prior[i]
            rows.append({**row,"id":10000+row["id"],"group":None,"extra_count":False,"replay":True,"digit_ids":[]})
            replay.seek(offsets[i]); dest.write(replay.read(offsets[i+1]-offsets[i]))
    (out/"fit.json").write_text(json.dumps(rows,indent=2),encoding="utf-8")
    print("Cached replay anchors",len(indices),"total fit rows",len(rows),flush=True)


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--evidence",type=Path)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--port",type=int,default=18567)
    p.add_argument("--prior-rows",type=Path)
    p.add_argument("--prior-cache",type=Path)
    a=p.parse_args()
    if a.prior_rows and a.prior_cache:
        merge_replay(a.out,a.prior_rows,a.prior_cache)
    else:
        rows=prepare(json.loads(a.evidence.read_text(encoding="utf-8")),a.port)
        a.out.mkdir(parents=True,exist_ok=True)
        for name,subset in (("rows",rows),("new-fit",[r for r in rows if r["split"]!="test"]),
                            ("dev",[r for r in rows if r["split"]=="dev"]),("test",[r for r in rows if r["split"]=="test"])):
            (a.out/(name+".json")).write_text(json.dumps(subset,indent=2),encoding="utf-8")
        with (a.out/"new-fit-tokens.txt").open("w",encoding="ascii") as stream:
            for r in rows:
                if r["split"]!="test": stream.write(" ".join(map(str,[len(r["prompt"])-1,*r["prompt"],*r["target"][:-1]]))+"\n")
        for split in ("train","dev","test"):
            subset=[r for r in rows if r["split"]==split]
            print(split,len(subset),"requests",sum(len(r["target"]) for r in subset),"supervised tokens",flush=True)
