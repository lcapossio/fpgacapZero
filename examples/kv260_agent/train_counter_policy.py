# SPDX-License-Identifier: Apache-2.0
"""Fit a counter-aware acquisition head using physical Bonsai residuals."""
import argparse
import json
from pathlib import Path
import numpy as np
from sklearn.linear_model import LogisticRegression
from accelerator_investigation import (COUNTER_CHOICES, COUNTER_METRICS, PLAN_METRIC,
    counter_allowed, counter_features, counter_prompt)
from debug_fpga_live import Board
from debug_train import tokens


def port(read, wait, sink, ar, aw=0, w=0):
    return dict(zip(COUNTER_METRICS, (12, ar, read, wait, sink, 4, aw, 10, w)))


def profiles():
    wait = port(560, 390, 15, 15)
    sink = port(320, 40, 600, 20)
    address = port(300, 30, 5, 650)
    write = port(540, 40, 10, 15, 530, 5)
    wdata = port(520, 30, 10, 10, 15, 610)
    fast = port(870, 25, 10, 15)
    return [
        (wait, fast), (fast, wait), (sink, wait), (wait, sink),
        (address, fast), (fast, address), (write, wdata), (wdata, write),
        (fast, fast), (sink, address), (address, sink),
    ]


QUESTIONS = {
    "train": [
        ("Where is your memory bandwidth being lost?", "auto", None, None),
        ("Investigate the DDR data path for your full inference.", "auto", None, None),
        ("Find the source of the accelerator's slow memory throughput.", "auto", None, None),
        ("Measure the AXI transport and locate the bottleneck.", "auto", None, None),
        ("Capture the actual AXI read commands from both masters.", "read", None, [0, 4]),
        ("Start with HP3 read transactions and compare HP1.", "read", 1, [1, 2]),
        ("Trace the write addresses on both ports.", "write", None, [0, 6]),
        ("Show HP3 write requests before HP1.", "write", 1, [3, 7]),
        ("Find the cause of read stalls on both DDR channels.", "read_stall", None, [0, 2, 4]),
        ("Inspect write-side backpressure on the memory ports.", "write_stall", None, [6, 7]),
    ],
    "dev": [
        ("What's holding up your FPGA accelerator?", "auto", None, None),
        ("Compare the read address transactions, HP1 first.", "read", 0, [3, 5]),
        ("Inspect write bursts starting on HP3.", "write", 1, [6]),
        ("Why do the write channels stall?", "write_stall", None, [7]),
    ],
    "test": [
        ("What limits your end-to-end memory throughput?", "auto", None, None),
        ("Can you identify the worst bottleneck during a complete FPGA inference?", "auto", None, [1, 3, 5, 7, 8]),
        ("Show real HP3 and HP1 read requests in this inference.", "read", 1, [4, 7]),
        ("Examine the write transactions issued by HP1 and HP3.", "write", 0, [0, 6]),
        ("Is there read-data starvation or consumer backpressure?", "read_stall", None, [0, 9]),
        ("Trace the cause of blocked writes on the accelerator.", "write_stall", None, [6, 7]),
    ],
}


def ranked(stats, intent):
    if intent in ("read", "write"):
        return intent, 100
    options = (("wait", "rblock", "arblock") if intent == "read_stall" else
               ("awblock", "wblock") if intent == "write_stall" else
               ("wait", "rblock", "arblock", "awblock", "wblock"))
    dominant = max(options, key=lambda kind: stats[PLAN_METRIC[kind]])
    severity = stats[PLAN_METRIC[dominant]]
    if severity < 50:
        return ("write" if intent == "write_stall" else "read"), 0
    return dominant, severity


def rows():
    scenarios = profiles()
    for split, questions in QUESTIONS.items():
        for question, intent, preferred, subset in questions:
            for i in (range(len(scenarios)) if subset is None else subset):
                port_stats = scenarios[i]
                snapshot = {"cycles": 1000, "ports": {"HP1": port_stats[0], "HP3": port_stats[1]}}
                ranked_ports = [ranked(stats, intent) for stats in port_stats]
                first = preferred if preferred is not None else int(ranked_ports[1][1] > ranked_ports[0][1])
                order = (first, 1-first)
                sequence = [f"hp{1+2*p}_{ranked_ports[p][0]}" for p in order]
                history = []
                for choice in (*sequence, "finish"):
                    row = dict(split=split, question=question, snapshot=snapshot, history=list(history), choice=choice)
                    assert counter_allowed(COUNTER_CHOICES,question,history,snapshot)[COUNTER_CHOICES.index(choice)], row
                    yield row
                    history.append({"choice": choice, "matched": True})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--token-port", type=int, default=18567)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    dataset, cache = args.out/"dataset.json", args.out/"residuals.npy"
    examples = list(rows())
    if cache.exists() and json.loads(dataset.read_text()) != examples:
        raise RuntimeError("Existing counter residual cache differs from dataset")
    dataset.write_text(json.dumps(examples, indent=2))
    residuals = list(np.load(cache)) if cache.exists() else []
    by_prompt = {counter_prompt(row["question"], row["history"], row["snapshot"]): residual
                 for row, residual in zip(examples, residuals)}
    board = Board(args.host,args.stage,args.token_port)
    try:
        for i, row in enumerate(examples[len(residuals):],len(residuals)):
            prompt = counter_prompt(row["question"], row["history"], row["snapshot"])
            if prompt not in by_prompt:
                ids = tokens(args.token_port, prompt)
                if len(ids)>128:
                    raise ValueError(f"Policy prompt too long: {len(ids)}")
                by_prompt[prompt] = board.read(ids)
            residuals.append(by_prompt[prompt])
            if (i+1)%5==0:
                np.save(cache,np.asarray(residuals))
                print(f"FPGA residuals {i+1}/{len(examples)}",flush=True)
    finally:
        np.save(cache,np.asarray(residuals))
        board.close()
    labels=np.asarray([r["choice"] for r in examples])
    splits=np.asarray([r["split"] for r in examples])
    train, dev, test = (splits==s for s in ("train","dev","test"))
    def predict(model,x,mask,guarded):
        predictions=[]
        for row, score in zip(np.asarray(examples,dtype=object)[mask],model.decision_function(x[mask])):
            if guarded:
                allowed=counter_allowed(model.classes_,row["question"],row["history"],row["snapshot"])
            else:
                allowed=[c not in {h["choice"] for h in row["history"]} for c in model.classes_]
            predictions.append(str(model.classes_[np.where(allowed,score,-np.inf).argmax()]))
        return np.asarray(predictions)
    best=None
    for scale in (2., 6., 12., 24.):
        x=np.stack([counter_features(v,r["history"],r["snapshot"],scale) for v,r in zip(residuals,examples)])
        for c in (0.01,0.1,1.,10.):
            model=LogisticRegression(C=c,max_iter=1000,class_weight="balanced").fit(x[train],labels[train])
            if set(model.classes_)!=set(COUNTER_CHOICES):
                raise RuntimeError("Counter training set does not cover every tool")
            score=(float(np.mean(predict(model,x,dev,True)==labels[dev])),
                   float(np.mean(predict(model,x,dev,False)==labels[dev])))
            if best is None or score>best[:2]:
                best=(*score,scale,model,x)
    dev_acc,dev_raw,scale,model,x=best
    predictions=predict(model,x,test,True)
    accuracy=float(np.mean(predictions==labels[test]))
    raw=float(np.mean(predict(model,x,test,False)==labels[test]))
    np.savez(args.out/"counter-policy.npz",weights=model.coef_.astype(np.float32),
        bias=model.intercept_.astype(np.float32),classes=model.classes_,scale=scale)
    report={"source":"KV260 physical FPGA intent residuals; synthetic counter states and capture histories",
            "unique_physical_prompts":len(by_prompt),
            "train":int(train.sum()),"dev":int(dev.sum()),"test":int(test.sum()),
            "dev_accuracy":dev_acc,"test_accuracy":accuracy,"raw_test_accuracy":raw,
            "predictions":[{**r,"predicted":v} for r,v in zip(np.asarray(examples,dtype=object)[test],predictions)]}
    (args.out/"report.json").write_text(json.dumps(report,indent=2))
    print(json.dumps({k:v for k,v in report.items() if k!="predictions"}),flush=True)


if __name__=="__main__":
    main()
