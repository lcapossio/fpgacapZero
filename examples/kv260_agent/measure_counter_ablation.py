# SPDX-License-Identifier: Apache-2.0
from pathlib import Path
import sys, json
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.feature_extraction.text import TfidfVectorizer
from scipy.sparse import hstack, csr_matrix

from accelerator_investigation import counter_allowed, counter_features, PLAN_METRIC
import argparse
parser=argparse.ArgumentParser(description="Reproduce held-out policy ablation")
parser.add_argument("--data",type=Path,required=True)
parser.add_argument("--out",type=Path,required=True)
args=parser.parse_args()
root=args.data
rows=json.loads((root/'dataset.json').read_text())
residuals=np.load(root/'residuals.npy')
with np.load(root/'counter-policy.npz') as ckpt:
    weights,bias,classes,scale=ckpt['weights'],ckpt['bias'],ckpt['classes'],float(ckpt['scale'])
assert len(rows)==len(residuals) and residuals.shape[1]==2048
x=np.stack([counter_features(v,r['history'],r['snapshot'],scale) for v,r in zip(residuals,rows)])
labels=np.array([r['choice'] for r in rows])
split=np.array([r['split'] for r in rows])
train,dev,test=(split==s for s in ('train','dev','test'))
history=np.array([len(r['history']) for r in rows])
allowed=np.stack([counter_allowed(classes,r['question'],r['history'],r['snapshot']) for r in rows])
all_unseen=np.array([r['question'] for r in rows])
assert not (set(all_unseen[train])&set(all_unseen[test]))

def choose(scores,mask=allowed):
    return classes[np.where(mask,scores,-np.inf).argmax(axis=1)]

def summary(pred):
    groups={'all':test,'first':test&(history==0),'probe_choices':test&(labels!='finish'),'finish':test&(labels=='finish')}
    return {name:{'correct':int(np.sum(pred[m]==labels[m])),'count':int(m.sum())} for name,m in groups.items()}

results={}
full_scores=x@weights.T+bias
full=choose(full_scores)
results['deployed_bonsai']=summary(full)
cut=x.copy(); cut[:,:2048]=0
ablated=choose(cut@weights.T+bias)
results['same_head_zero_bonsai']=summary(ablated)
mask_only=choose(np.zeros((len(rows),len(classes))))
results['guard_only_first_allowed']=summary(mask_only)
results['single_allowed']={'count':int(np.sum(allowed[test].sum(1)==1)),'total':int(test.sum())}

def fit_cpu(features):
    best=None
    for c in (.001,.01,.1,1.,10.,100.):
        model=LogisticRegression(C=c,max_iter=1500,class_weight='balanced').fit(features[train],labels[train])
        assert np.array_equal(model.classes_,classes)
        scores=model.decision_function(features)
        prediction=choose(scores)
        # Hyperparameter selection uses development questions only, then test once.
        criterion=(np.mean(prediction[dev]==labels[dev]),np.mean(prediction[dev&(labels!='finish')]==labels[dev&(labels!='finish')]))
        if best is None or criterion>best[0]:best=criterion,c,model,prediction
    return best

cpu=fit_cpu(x[:,2048:])
results['retrained_cpu_counters_history']=summary(cpu[3])
vectorizer=TfidfVectorizer(analyzer='char',ngram_range=(2,5),min_df=1,sublinear_tf=True)
vectorizer.fit(all_unseen[train])
text=vectorizer.transform(all_unseen)
# Select the text feature scale and regularization with development questions only.
best=None
for text_scale in (1.,3.,6.,12.,24.):
    features=hstack((csr_matrix(x[:,2048:]),text*text_scale)).tocsr()
    candidate=fit_cpu(features)
    if best is None or candidate[0]>best[0]:best=(*candidate,text_scale)
results['retrained_cpu_text_counters']=summary(best[3])
# Straightforward counter-based ranking. The existing guard chooses legal ports,
# read/write direction, whether a peer is required, and when finish is available.
heuristic=np.full((len(rows),len(classes)),-1e9)
for i,row in enumerate(rows):
    for j,choice in enumerate(classes):
        if choice=='finish':
            heuristic[i,j]=1e6 if len(row['history'])>=2 else -1000
        else:
            port,kind=choice.split('_'); value=row['snapshot']['ports'][port.upper()][PLAN_METRIC[kind]]
            # Compare sampled stall-cycle counts; request-capture fallback is smaller.
            heuristic[i,j]=value if kind not in ('read','write') else .01*value
results['cpu_largest_counter_heuristic']=summary(choose(heuristic))
# Shuffle semantic embeddings by question rather than row, keeping all numeric inputs fixed.
unique_test=np.unique(all_unseen[test]); shuffles=[]
rng=np.random.default_rng(42)
for _ in range(100):
    shuffled=rng.permutation(unique_test)
    y=x.copy()
    for target,source in zip(unique_test,shuffled):
        y[all_unseen==target,:2048]=x[np.flatnonzero(all_unseen==source)[0],:2048]
    pred=choose(y@weights.T+bias)
    shuffles.append((summary(pred)['all']['correct'],summary(pred)['first']['correct']))
results['shuffled_bonsai_mean']={'all_correct_mean':float(np.mean(np.array(shuffles)[:,0])),'first_correct_mean':float(np.mean(np.array(shuffles)[:,1])),'runs':len(shuffles),'all_count':int(test.sum())}
examples=[]
for i in np.flatnonzero(test & (history<2) & (full!=ablated)):
    r=rows[i]; examples.append({'question':r['question'],'step':int(history[i]),'expected':labels[i],'bonsai':full[i],'no_bonsai':ablated[i],'cpu_text':best[3][i]})
report={'source':'cached exact KV260 FPGA residuals; synthetic counter scenarios and held-out questions','unique_test_questions':len(unique_test),'results':results,'differing_probe_examples':examples,'cpu_counters_C':cpu[1],'cpu_text_C':best[1],'cpu_text_scale':best[4]}
args.out.write_text(json.dumps(report,indent=2))
print(json.dumps(report,indent=2))
