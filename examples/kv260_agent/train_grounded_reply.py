# SPDX-License-Identifier: Apache-2.0
"""Train separate explanation selection heads on exact Bonsai FPGA reply residuals."""
import argparse
import json
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

from grounded_reply import features, render


def label(row):
    if row["kind"] == "diagnosis":
        return row["fixture"]
    if row["kind"] == "status":
        if row["split"] == "train":
            return ("sender","receiver","both")[row["evidence"]["repeat"]]
        return "both"
    if row["kind"] == "history":
        earlier, latest = row["evidence"]
        return ("increased" if latest["transfers"] > earlier["transfers"] else
                "decreased" if latest["transfers"] < earlier["transfers"] else "stayed the same")
    raise ValueError("Unsupported explanation label")


def fit(rows_path, residual_path, output):
    rows = json.loads(rows_path.read_text())
    residuals = np.fromfile(residual_path,dtype="<i4").reshape(-1,2048)
    offsets = np.cumsum([0]+[len(row["target"]) for row in rows])
    if offsets[-1] != len(residuals):
        raise ValueError("Missing physical residuals")
    residual = residuals[offsets[:-1]].astype(np.float32)/2048
    weights = {}
    report = {}
    for kind in ("status","diagnosis","history"):
        mask = np.array([r["kind"]==kind for r in rows])
        selected = [r for r in rows if r["kind"]==kind]
        h = residual[mask]
        y = np.array([label(r) for r in selected])
        split = np.array([r["split"] for r in selected])
        train,dev,test = (split==name for name in ("train","dev","test"))
        best = None
        for scale in ((0.,) if kind=="status" else (0.,6.,15.,30.,60.)):
            x = np.stack([features(v,r["facts"],kind,scale) for v,r in zip(h,selected)])
            for cost in (.001,.01,.1,1.,10.):
                model = LogisticRegression(C=cost,class_weight="balanced",max_iter=1000).fit(x[train],y[train])
                pred = model.predict(x)
                correct = int(np.sum(pred[dev]==y[dev]))
                if best is None or correct>best[0]:
                    best = correct,model,pred,scale
        _,model,pred,scale = best
        weights[kind+"_scale"] = scale
        weights[kind+"_weights"] = model.coef_.astype(np.float32)
        weights[kind+"_bias"] = model.intercept_.astype(np.float32)
        weights[kind+"_classes"] = model.classes_.astype(str)
        report[kind] = {"typed_scale":scale,"dev_correct":int(np.sum(pred[dev]==y[dev])),"dev_total":int(dev.sum()),
                        "test_correct":int(np.sum(pred[test]==y[test])),"test_total":int(test.sum()),
                        "test_choices":[{"fixture":r["fixture"],"expected":a,"choice":b,
                                         "accepted":render(r["facts"],kind,b)[1]}
                                        for r,a,b,flag in zip(selected,y,pred,test) if flag]}
    np.savez_compressed(output,**weights)
    print(json.dumps(report,indent=2))
    output.with_suffix(".json").write_text(json.dumps(report,indent=2),encoding="utf-8")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows",type=Path,required=True)
    parser.add_argument("--residuals",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    fit(args.rows,args.residuals,args.out)
