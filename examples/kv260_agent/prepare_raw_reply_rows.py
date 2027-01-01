# SPDX-License-Identifier: Apache-2.0
"""Prepare raw-evidence supervised replies with disjoint question families."""
import argparse
import json
from pathlib import Path

from debug_train import tokens
from raw_reply_prompt import prefix

STATUS = {
    "train": ("Report the enabled and disabled ports.", "Tell me the state of each endpoint."),
    "dev": ("Are the transmitting and receiving ends switched on?",),
    "test": ("Which of the two endpoint controls is restricting operation?",),
}
DIAGNOSIS = {
    "train": ("What is preventing beats from transferring?", "Interpret these measured AXI handshakes."),
    "dev": ("What pattern explains the observed transfer count?",),
    "test": ("Based on these samples, describe the root cause of the current transfer rate.",),
}
HISTORY = {
    "train": "Compare accepted beats between these two recordings.",
    "dev": "What does the change in accepted handshakes indicate?",
    "test": "Describe the direction and magnitude of the change between the captures.",
}
IDENTITY = {
    "train": ("Introduce the debugging assistant.", "Tell me your job.", "What is this assistant called?"),
    "dev": ("What do you help the FPGA engineer do?",),
    "test": ("Identify yourself and explain your purpose.",),
}
CAUSE = {"healthy":"The stream is healthy", "paused":"The receiver is paused",
         "stopped":"The sender is stopped", "both":"Both endpoints are disabled",
         "backpressure":"Receiver backpressure is limiting throughput",
         "paced":"Source pacing is limiting throughput"}


def build(records,port):
    rows=[]
    eos=tokens(port,"<|im_end|>")
    assert len(eos)==1
    def add(split,kind,fixture,question,facts,reply,evidence):
        prompt=prefix(port,question,facts)
        target=tokens(port,reply)+eos
        if len(prompt)+len(target)-1>128:
            raise ValueError("Training target exceeds context")
        rows.append({"id":len(rows),"split":split,"kind":kind,"fixture":fixture,
                     "question":question,"facts":facts,"reply":reply,"prompt":prompt,
                     "target":target,"evidence":evidence})
    for r in records:
        split,repeat,control=r["split"],r["repeat"],r["control"]
        sender="stopped" if control&2 else "enabled"
        receiver="paused" if control&1 else "enabled"
        status=f"Control {control}. Source stopped: {bool(control&2)}. Receiver paused: {bool(control&1)}."
        add(split,"status",r["fixture"],STATUS[split][repeat],status,
            f"The sender is {sender} and the receiver is {receiver}.",r)
        add(split,"diagnosis",r["fixture"],DIAGNOSIS[split][repeat],r["facts"],
            f"{CAUSE[r['fixture']]}; {r['transfers']}/{r['cycles']} clocks transferred.",r)
    for split in ("train","dev","test"):
        subset={r["fixture"]:r for r in records if r["split"]==split}
        pairs=(("healthy","paused"),("paused","healthy"),("backpressure","paced"))
        for a,b in pairs:
            first,last=subset[a],subset[b]
            f,l=first["transfers"],last["transfers"]
            trend="increased" if l>f else "decreased" if l<f else "stayed the same"
            facts=f"Earlier capture: {f}/32 accepted. Latest capture: {l}/32 accepted. Throughput {trend}."
            add(split,"history",None,HISTORY[split],facts,
                f"Throughput {trend} from {f}/32 to {l}/32.",[first,last])
        for question in IDENTITY[split]:
            add(split,"identity",None,question,"","I am Bonsai, the FPGA debugging assistant.",None)
    return sorted(rows,key=lambda r:r["prompt"])


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--evidence",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--port",type=int,default=18567)
    a=p.parse_args()
    rows=build(json.loads(a.evidence.read_text()),a.port)
    a.out.write_text(json.dumps(rows,indent=2),encoding="utf-8")
    print(len(rows),"examples",sum(len(r["target"]) for r in rows),"target tokens")
