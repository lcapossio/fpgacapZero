# SPDX-License-Identifier: Apache-2.0
import json,sys
from pathlib import Path
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from scipy.sparse import hstack,csr_matrix
from debug_train import ACTIONS,INTENTS,ROUTES,question_from_prompt,typed_observation
import argparse
parser=argparse.ArgumentParser(description="Reproduce held-out policy ablation")
parser.add_argument("--data",type=Path,required=True)
parser.add_argument("--out",type=Path,required=True)
args=parser.parse_args()
root=args.data
rows=json.loads((root/'policy-rows.json').read_text())+json.loads((root/'supplement/policy-rows.json').read_text())
report=json.loads((root/'policy-report.json').read_text())
questions=np.asarray([question_from_prompt(r['prompt']) for r in rows]); prompts=np.asarray([r['prompt'] for r in rows])
intents=np.asarray([INTENTS.index(r['intent']) for r in rows]); actions=np.asarray([ACTIONS.index(r['expected']) for r in rows]); splits=np.asarray([r['split'] for r in rows])
initial=np.asarray(['Evidence: none' in p for p in prompts]); train,dev,test=(splits==s for s in ('train','dev','test'))
old=np.asarray([ACTIONS.index(row['predicted']) for row in report['test_rows']]); assert [row['id'] for row,s in zip(rows,test) if s]==[row['id'] for row in report['test_rows']]

def score(pred):
    return {name:{'correct':int(np.sum(pred[mask]==actions[mask])),'count':int(mask.sum())} for name,mask in [('all',test),('first',test&initial),('after',test&~initial)]}
actual=np.zeros(len(rows),dtype=int); actual[test]=old

def best_model(features,target,tmask,dmask):
    best=None
    for c in (.003,.01,.03,.1,.3,1,3,10,30):
        model=LogisticRegression(C=c,class_weight='balanced',max_iter=600).fit(features[tmask],target[tmask])
        pred=model.predict(features); a=np.mean(pred[dmask]==target[dmask])
        if best is None or a>best[0]:best=a,c,model,pred
    return best

# Match the model's two-stage architecture, replacing embeddings with lexical features.
word=TfidfVectorizer(ngram_range=(1,2),sublinear_tf=True).fit(questions[train&initial]); char=TfidfVectorizer(analyzer='char',ngram_range=(2,5),sublinear_tf=True).fit(questions[train&initial]);
lexical=hstack((word.transform(questions),char.transform(questions))).tocsr()
intent_fit=best_model(lexical,intents,train&initial,dev&initial)
# The same predicted initial intent persists for later observations.
initial_preds=intent_fit[3]; per_question={(r['split'],q):int(i) for r,q,i,flag in zip(rows,questions,initial_preds,initial) if flag}
route_intent=np.asarray([per_question[(r['split'],q)] for r,q in zip(rows,questions)])
typed=np.stack([typed_observation(p) for p in prompts]); intent_vectors=np.eye(len(INTENTS))[route_intent]
features=hstack((csr_matrix(15*np.concatenate((typed,intent_vectors),axis=1)),lexical)).tocsr()
action_fit=best_model(features,actions,train&~initial,dev&~initial)
cpu=action_fit[3].copy();cpu[initial]=[ACTIONS.index(ROUTES[INTENTS[i]]) for i in route_intent[initial]]
outputs={'source':'same held-out synthetic debug episodes; deployed general policy predictions use the tuned CPU GGUF residual, not a fresh FPGA run','llm_plus_typed':score(actual),'reported_text_only_accuracy':report['text_baseline_accuracy'],'cpu_text_plus_typed':score(cpu),'cpu_intent_dev_accuracy':intent_fit[0],'cpu_action_dev_accuracy':action_fit[0]}
examples=[]
for i in np.flatnonzero(test&initial&(actual!=cpu)):
    examples.append({'question':questions[i],'expected':ACTIONS[actions[i]],'bonsai':ACTIONS[actual[i]],'cpu':ACTIONS[cpu[i]]})
outputs['initial_disagreements']=examples
args.out.write_text(json.dumps(outputs,indent=2)); print(json.dumps(outputs,indent=2))
