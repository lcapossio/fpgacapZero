# SPDX-License-Identifier: Apache-2.0
"""Fit CPU comparison policies on the original training/dev splits, export NumPy weights."""
import argparse
import json
from pathlib import Path

import numpy as np
from scipy.sparse import hstack, csr_matrix
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from cpu_comparison import Lexical, CpuPolicy, CpuProbePolicy
from debug_train import ACTIONS, INTENTS, ROUTES, question_from_prompt, typed_observation
from probe_investigation import allowed_choices, probe_features
from accelerator_investigation import counter_allowed, counter_features


def vector(output, name, questions, train, char):
    vec = TfidfVectorizer(analyzer="char" if char else "word",
                          ngram_range=(2, 5) if char else (1, 2), sublinear_tf=True)
    vec.fit(questions[train])
    output[name + "_vocab"] = vec.get_feature_names_out().astype(str)
    output[name + "_idf"] = vec.idf_
    matrix = vec.transform(questions)
    runtime = Lexical(output, name)
    for i in range(min(8, len(questions))):
        np.testing.assert_allclose(runtime.transform(questions[i]), matrix[i].toarray()[0], atol=1e-10)
    return matrix


def fit(features, labels, train, dev, allowed=None, costs=(.003,.01,.03,.1,.3,1,3,10,30)):
    best = None
    for cost in costs:
        model = LogisticRegression(C=cost, class_weight="balanced", max_iter=1500).fit(features[train], labels[train])
        scores = model.decision_function(features)
        if allowed is not None:
            scores = np.where(allowed(model.classes_), scores, -np.inf)
        pred = model.classes_[scores.argmax(axis=1)]
        score = (np.mean(pred[dev] == labels[dev]),)
        if allowed is not None:
            probe_dev = dev & (labels != "finish")
            score += (np.mean(pred[probe_dev] == labels[probe_dev]),)
        if best is None or score > best[0]:
            best = score, model, pred
    return best


def export(output, name, model):
    output[name + "_weights"] = model.coef_
    output[name + "_bias"] = model.intercept_
    output[name + "_classes"] = model.classes_.astype(str) if model.classes_.dtype.kind in "OU" else model.classes_


def general(root, output):
    rows = json.loads((root/"policy-rows.json").read_text()) + json.loads((root/"supplement/policy-rows.json").read_text())
    prompts = np.array([r["prompt"] for r in rows])
    questions = np.array([question_from_prompt(p) for p in prompts])
    split = np.array([r["split"] for r in rows])
    train, dev, test = (split == name for name in ("train", "dev", "test"))
    initial = np.array(["Evidence: none" in p for p in prompts])
    intents = np.array([INTENTS.index(r["intent"]) for r in rows])
    actions = np.array([ACTIONS.index(r["expected"]) for r in rows])
    lexical = hstack((vector(output, "general_word", questions, train & initial, False),
                      vector(output, "general_char", questions, train & initial, True))).tocsr()
    _, model, predicted = fit(lexical, intents, train & initial, dev & initial)
    export(output, "intent", model)
    per_question = {(s, q): i for s,q,i,flag in zip(split,questions,predicted,initial) if flag}
    routed = np.array([per_question[s,q] for s,q in zip(split,questions)])
    typed = np.stack([typed_observation(p) for p in prompts])
    features = hstack((csr_matrix(15*np.concatenate((typed,np.eye(len(INTENTS))[routed]),axis=1)),lexical)).tocsr()
    _, model, pred = fit(features,actions,train & ~initial,dev & ~initial)
    export(output,"action",model)
    pred[initial] = [ACTIONS.index(ROUTES[INTENTS[i]]) for i in routed[initial]]
    runtime = CpuPolicy(output)
    for i in np.flatnonzero(test):
        question = questions[i]
        if not initial[i]:
            runtime.choose(question)
        evidence = prompts[i].split("Evidence: ", 1)[1].split(" Saved traces:", 1)[0]
        stale = evidence.endswith(" (stale)")
        facts = "" if initial[i] else evidence.removesuffix(" (stale)")
        actual, _ = runtime.choose(question, facts, saved="Saved traces: yes." in prompts[i], stale=stale)
        assert ACTIONS.index(actual) == pred[i], (i, actual, pred[i])
    report = {key: [int(np.sum(pred[mask] == actions[mask])), int(mask.sum())]
              for key, mask in (("all",test),("first",test & initial),("after",test & ~initial))}
    return report


def probes(path, output, name):
    rows = json.loads(path.read_text())
    questions = np.array([r["question"] for r in rows])
    split = np.array([r["split"] for r in rows])
    train,dev,test = (split == name for name in ("train","dev","test"))
    labels = np.array([r["choice"] for r in rows])
    lexical = vector(output,name+"_char",questions,train,True)
    scale = 6.
    zero = np.zeros(2048)
    if name == "counter":
        numeric = np.stack([counter_features(zero,r["history"],r["snapshot"],scale)[2048:] for r in rows])
        def allowed(classes):
            return np.stack([counter_allowed(classes,r["question"],r["history"],r["snapshot"]) for r in rows])
    else:
        numeric = np.stack([probe_features(zero,r["counts"],r["history"],scale)[2048:] for r in rows])
        def allowed(classes):
            return np.stack([allowed_choices(classes,r["history"]) for r in rows])
    best = None
    for text_scale in (1.,3.,6.,12.,24.):
        features = hstack((csr_matrix(numeric),lexical*text_scale)).tocsr()
        candidate = fit(features, labels,train,dev,allowed,costs=(.001,.01,.1,1.,10.,100.))
        if best is None or candidate[0] > best[0]:
            best = (*candidate,text_scale)
    _,model,pred,text_scale = best
    export(output,name,model)
    output[name+"_scale"] = scale
    output[name+"_text_scale"] = text_scale
    runtime = CpuProbePolicy(output, counter=name=="counter")
    for i in np.flatnonzero(test):
        r=rows[i]
        args=(r["history"],r["snapshot"]) if name=="counter" else (r["counts"],r["history"])
        actual,_=runtime.choose(r["question"],*args)
        assert actual == pred[i], (name,i,actual,pred[i])
    return [int(np.sum(pred[test] == labels[test])),int(test.sum())]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--general",type=Path,required=True)
    parser.add_argument("--probe",type=Path,required=True)
    parser.add_argument("--counter",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    output={}
    report={"general":general(args.general,output),
            "fixture_probes":probes(args.probe,output,"probe"),
            "counter_probes":probes(args.counter,output,"counter")}
    np.savez_compressed(args.out,**output)
    print(json.dumps(report,indent=2))


if __name__=="__main__":
    main()
