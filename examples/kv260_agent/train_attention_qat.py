# SPDX-License-Identifier: Apache-2.0
"""Quantization-aware Q/V adaptation with matched FCAPZ causal contrasts."""
import argparse
import collections
import json
from pathlib import Path
import sys
import time

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from train_decoder_qat import Block, Corpus, Decoder, TernaryLoRA, linear, sha


class FrozenDown(nn.Module):
    def __init__(self, trits, scales):
        super().__init__()
        dense=(trits*scales[...,None].astype(np.float32)).reshape(len(trits),-1)
        self.register_buffer("weight",torch.from_numpy(dense).to(torch.bfloat16))

    def forward(self,x,adapted):
        return linear(x,self.weight)


class AttentionBlock(Block):
    def __init__(self, layer, tensors, calibration, unpack, rank, down_patch, active):
        super().__init__(layer,tensors,calibration,unpack,rank)
        prefix=f"L{layer}"
        trits=down_patch[prefix+"_trits"]
        scales=(down_patch[prefix+"_scales_q15"].astype(np.float32)/32768).astype(np.float16)
        if trits.shape != self.down.base_trits.shape or not np.array_equal(scales,self.down.scales.numpy()):
            raise ValueError("Deployed FFN patch shape/scales mismatch")
        self.down=FrozenDown(trits,scales)
        self.adapters=nn.ModuleDict()
        if active:
            for name in ("attn_q","attn_v"):
                t,s=unpack(tensors[f"blk.{layer}.{name}.weight"].data)
                self.adapters[name]=TernaryLoRA(t,s,rank)
                delattr(self,name)
        self.clip_count=0
        self.value_count=0

    def attention_projection(self,x,name,adapted):
        if name in self.adapters:
            adapter=self.adapters[name]
            # A frozen warm-start adapter is part of the deployed base,
            # including during hard-negative collection and baseline eval.
            result=adapter(x,adapted or not adapter.a.requires_grad)
        else:
            result=super().attention_projection(x,name,adapted)
        if name=="attn_v":
            with torch.no_grad():
                v=result.reshape(x.shape[0],x.shape[1],8,128).transpose(1,2)
                v=(v*2048).round()/2048
                self.clip_count+=int((v.abs()*self.vq_factor>127.5).sum())
                self.value_count+=v.numel()
        return result


def first_difference(a,b):
    for i,(left,right) in enumerate(zip(a,b)):
        if left!=right:
            return i,left,right
    raise ValueError("Contrasting answers have no divergent token")


def matched_contrasts(rows,indices):
    """Directed pairs use identical gold histories up to their first difference."""
    groups=collections.defaultdict(list)
    for i,row_id in enumerate(indices):
        row=rows[row_id]
        if row.get("group") and row["kind"]=="diagnosis":
            groups[row["group"]].append((i,row))
    result=[]
    for items in groups.values():
        normal={r["fixture"]:(i,r) for i,r in items if not r.get("extra_count")}
        for kind, names in (("positive",[("backpressure","paced")]),
                            ("zero",[("paused","stopped"),("paused","both"),("stopped","both")])):
            for left,right in names:
                if left in normal and right in normal:
                    i,a=normal[left]; j,b=normal[right]
                    if a["question"]!=b["question"]:
                        raise ValueError("Matched questions differ")
                    pos,x,y=first_difference(a["target"],b["target"])
                    result.append((kind,i,j,pos,x,y))
        if "paced" in normal:
            i,a=normal["paced"]
            for j,b in items:
                if b.get("extra_count"):
                    pos,x,y=first_difference(a["target"],b["target"])
                    result.append(("count",i,j,pos,x,y))
    return result


def full_head(tensors,unpack,vocabulary_patch):
    emb=tensors["token_embd.weight"]
    head=torch.empty((len(emb.data),2048),dtype=torch.bfloat16)
    for start in range(0,len(head),4096):
        t,s=unpack(emb.data[start:start+4096]); dense=(t*s[...,None].astype(np.float32)).reshape(len(t),-1)
        head[start:start+len(t)]=torch.from_numpy(dense).to(torch.bfloat16)
    with np.load(vocabulary_patch,allow_pickle=False) as p:
        dense=p["trits"]*(p["scales_q15"].astype(np.float32)/32768)[...,None]
        head[torch.from_numpy(p["tokens"].astype(np.int64))]=torch.from_numpy(dense.reshape(-1,2048)).to(torch.bfloat16)
    return head


def run(a):
    sys.path.insert(0,str(a.gguf_source.resolve())); sys.path.insert(0,str(a.bn3.resolve()))
    import gguf
    from bonsai.qwen3 import unpack_q2_0
    torch.set_num_threads(a.threads); torch.set_num_interop_threads(1); torch.manual_seed(619)
    rng=np.random.default_rng(619)
    info=json.loads((a.stage/"bonsai.json").read_text())
    if "attention_lora_tuning" in info:
        raise ValueError("Use the original FFN-tuned stage and --initial-patch for attention warm starts")
    if sha(a.checkpoint)!=info["checkpoint_sha256"] or sha(a.stage/"image.bin")!=info["image_sha256"]:
        raise ValueError("Deployed base checkpoint mismatch")
    if sha(a.down_patch)!=info["decoder_lora_tuning"]["patch_sha256"] or sha(a.vocabulary_patch)!=info["raw_vocabulary_tuning"]["projection_sha256"]:
        raise ValueError("Frozen deployed FFN/head patch mismatch")
    a.out.mkdir(parents=True,exist_ok=True)
    settings=dict(seed=619,steps=a.steps,threads=a.threads,lr=a.lr,v_lr=a.v_lr,
                  validate_every=a.validate_every,freeze_warm=a.freeze_warm,
                  zero_margin_weight=a.zero_margin_weight,positive_margin_weight=a.positive_margin_weight,
                  count_margin_weight=a.count_margin_weight,receiver_token_weight=a.receiver_token_weight)
    input_hashes={name:sha(getattr(a,name)) for name in ("rows","cache","calibration","checkpoint","vocabulary_patch","down_patch")}
    input_hashes["base_image"]=info["image_sha256"]
    if a.initial_patch:
        input_hashes["initial_patch"]=sha(a.initial_patch)
    down=dict(np.load(a.down_patch,allow_pickle=False))
    tensors={t.name:t for t in gguf.GGUFReader(a.checkpoint).tensors}
    calibration=dict(np.load(a.calibration,allow_pickle=False))
    active=tuple(a.layers)
    blocks=[AttentionBlock(li,tensors,calibration,unpack_q2_0,a.rank,down,li in active) for li in (26,27)]
    model=Decoder(a,tensors,calibration,unpack_q2_0,blocks=blocks)
    if a.initial_patch:
        warm=dict(np.load(a.initial_patch,allow_pickle=False))
        if str(warm["base_image_sha256"])!=info["image_sha256"] or int(warm["rank"])!=a.rank:
            raise ValueError("Warm-start patch mismatch")
        if not set(warm["layers"]).issubset(active): raise ValueError("Warm-start layers absent from active set")
        with torch.no_grad():
            for block in model.blocks:
                if block.layer in warm["layers"]:
                    for name,adapter in block.adapters.items():
                        key=f"L{block.layer}_{name}"
                        adapter.a.copy_(torch.from_numpy(warm[key+"_a"])); adapter.b.copy_(torch.from_numpy(warm[key+"_b"]))
                        if a.freeze_warm:
                            _, projected=adapter.weights()
                            if not np.array_equal(projected.numpy().astype(np.int8),warm[key+"_trits"]):
                                raise ValueError("Frozen warm-start trits disagree with staged patch")
                            adapter.requires_grad_(False)
    rows=json.loads(a.rows.read_text())
    if any(r["split"] not in ("train","dev") for r in rows): raise ValueError("Test data in training")
    corpus=Corpus(rows,a.cache)
    train_groups=collections.defaultdict(list); dev_groups=collections.defaultdict(list)
    anchors=[]; dev_anchors=[]
    for i,r in enumerate(rows):
        if r.get("group"):
            (train_groups if r["split"]=="train" else dev_groups)[r["group"]].append(i)
        else:
            (anchors if r["split"]=="train" else dev_anchors).append(i)
    train_ids=[i for i,r in enumerate(rows) if r["split"]=="train"]
    head=full_head(tensors,unpack_q2_0,a.vocabulary_patch)

    def output(indices,adapted):
        x, target, _=corpus.batch(indices)
        hidden=model(x,adapted=adapted)
        mask=target!=-1
        weights=torch.ones_like(target,dtype=torch.float32)
        for j,i in enumerate(indices):
            r=rows[i]
            if r["kind"]=="diagnosis":
                start=len(r["prompt"])-1
                decision_weight=a.receiver_token_weight if r["fixture"] in ("paused","backpressure") else 4
                weights[j,start]=decision_weight
                if r["target"][0]==576 and len(r["target"])>1: weights[j,start+1]=decision_weight
                for k,token in enumerate(r["target"]):
                    if token in r["digit_ids"]: weights[j,start+k]=3
        return hidden[mask],target[mask],weights[mask]

    candidates=[torch.tensor(sorted({t for i in train_ids for t in rows[i]["target"]}))]
    with torch.no_grad():
        for ids in list(train_groups.values())[:8]:
            h,y,w=output(ids,False)
            candidates.append(linear(h,head).topk(32,dim=-1).indices.flatten())
        if anchors:
            for ids in np.array_split(rng.choice(anchors,min(24,len(anchors)),replace=False),6):
                h,y,w=output(ids,False); candidates.append(linear(h,head).topk(32,dim=-1).indices.flatten())
    columns=torch.cat(candidates).unique(sorted=True); selected=head[columns]
    print("Training groups",len(train_groups),"dev groups",len(dev_groups),"replay anchors",len(anchors),"loss vocabulary",len(columns),flush=True)

    def contrast(logits,indices):
        lengths=[len(rows[i]["target"]) for i in indices]
        offsets=np.cumsum([0,*lengths]); losses=collections.defaultdict(list)
        for kind,i,j,pos,x,y in matched_contrasts(rows,indices):
            cc=torch.searchsorted(columns,torch.tensor([x,y])); left,right=int(cc[0]),int(cc[1])
            l=logits[offsets[i]+pos]; r=logits[offsets[j]+pos]
            losses[kind].append((F.softplus(2-(l[left]-l[right]))+F.softplus(2-(r[right]-r[left])))/2)
        if not losses:
            return logits.sum()*0
        configured={"zero":a.zero_margin_weight,"positive":a.positive_margin_weight,"count":a.count_margin_weight}
        group_weights={kind:configured[kind] for kind in losses}
        return sum(torch.stack(v).mean()*group_weights[k] for k,v in losses.items())/sum(group_weights.values())

    @torch.no_grad()
    def evaluate(adapted):
        for block in model.blocks: block.clip_count=block.value_count=0
        correct=count=exact=0; weighted_loss=weighted_total=0.
        kinds=collections.Counter(); cause=collections.Counter(); anchor_correct=anchor_total=0
        dev_batches=list(dev_groups.values())+[dev_anchors[i:i+4] for i in range(0,len(dev_anchors),4)]
        for indices in dev_batches:
            h,target,w=output(indices,adapted); logits=linear(h,head); prediction=logits.argmax(-1)
            match=prediction==target; correct+=int(match.sum()); count+=len(target)
            weighted_loss+=float((F.cross_entropy(logits,target,reduction="none")*w).sum()); weighted_total+=float(w.sum())
            offsets=np.cumsum([0,*[len(rows[i]["target"]) for i in indices]])
            row_exact=[bool(match[offsets[i]:offsets[i+1]].all()) for i in range(len(indices))]
            exact+=sum(row_exact)
            if not rows[indices[0]].get("group"):
                anchor_correct+=sum(row_exact); anchor_total+=len(indices)
                continue
            for kind,i,j,pos,x,y in matched_contrasts(rows,indices):
                both=bool(prediction[offsets[i]+pos]==x and prediction[offsets[j]+pos]==y)
                cause[kind+"_pairs_total"]+=1; cause[kind+"_pairs_correct"]+=both
            normal={rows[i]["fixture"]:j for j,i in enumerate(indices) if not rows[i].get("extra_count")}
            for kind,names in (("positive",("backpressure","paced")),("zero",("paused","stopped","both"))):
                kinds[kind+"_groups_total"]+=1
                kinds[kind+"_groups_exact"]+=all(row_exact[normal[n]] for n in names)
        return dict(correct=correct,total=count,exact_teacher_rows=exact,weighted_loss=weighted_loss/weighted_total,
                    anchor_exact=anchor_correct,anchor_total=anchor_total,**kinds,**cause,
                    value_clip_fraction={f"L{b.layer}":b.clip_count/max(b.value_count,1) for b in model.blocks})

    def save(path,step):
        patch={"layers":np.array(active),"rank":np.array(a.rank),"step":np.array(step),
               "base_image_sha256":np.array(info["image_sha256"])}; changes={}
        with torch.no_grad():
            for block in model.blocks:
                for name,adapter in block.adapters.items():
                    _,t=adapter.weights(); key=f"L{block.layer}_{name}"
                    trits=t.numpy().astype(np.int8)
                    patch[key+"_trits"]=trits
                    patch[key+"_scales_q15"]=np.rint(adapter.scales.numpy()*32768).astype("<u2")
                    patch[key+"_a"]=adapter.a.numpy(); patch[key+"_b"]=adapter.b.numpy()
                    changes[key]=int(np.count_nonzero(trits!=adapter.base_trits.numpy()))
        np.savez_compressed(path,**patch)
        return changes

    # Favor complete matched groups, then the cause-token contrast, then loss.
    def score(x):
        return (x.get("positive_groups_exact",0)+x.get("zero_groups_exact",0),
                x.get("positive_pairs_correct",0)+x.get("zero_pairs_correct",0),x["anchor_exact"],-x["weighted_loss"])

    history=[]; baseline=evaluate(False); history.append(dict(step=0,**baseline)); print("baseline",baseline,flush=True)
    starting=evaluate(True) if a.initial_patch else baseline
    if a.initial_patch: history.append(dict(step=0,warm_start=True,**starting)); print("warm start",starting,flush=True)
    best=score(starting); chosen=0; changes=save(a.out/"attention-lora.npz",0)
    parameter_groups=[]
    for block in model.blocks:
        for name,adapter in block.adapters.items():
            params=[p for p in adapter.parameters() if p.requires_grad]
            if params: parameter_groups.append(dict(params=params,lr=a.v_lr if name=="attn_v" and a.v_lr else a.lr))
    if not parameter_groups: raise ValueError("No trainable attention factors")
    opt=torch.optim.AdamW(parameter_groups,weight_decay=0)
    groups=list(train_groups.values()); start=time.monotonic()
    for step in range(1,a.steps+1):
        indices=list(groups[int(rng.integers(len(groups)))])
        if step%4==0 and anchors: indices.extend(rng.choice(anchors,4,replace=False).tolist())
        opt.zero_grad(set_to_none=True); h,target,w=output(indices,True)
        labels=torch.searchsorted(columns,target)
        if not torch.equal(columns[labels],target): raise ValueError("Missing loss token")
        logits=linear(h,selected)
        ce=(F.cross_entropy(logits,labels,reduction="none")*w).sum()/w.sum()
        pair=contrast(logits,indices)
        loss=ce+0.5*pair+0.01*sum(adapter.penalty() for block in model.blocks for adapter in block.adapters.values())
        loss.backward(); torch.nn.utils.clip_grad_norm_(model.parameters(),1.); opt.step()
        if step%5==0: print("step",step,"CE",round(float(ce.detach()),3),"contrast",round(float(pair.detach()),3),"elapsed",round(time.monotonic()-start,1),flush=True)
        if step%a.validate_every==0 or step==a.steps:
            dev=evaluate(True); history.append(dict(step=step,**dev)); print("dev",history[-1],flush=True)
            if score(dev)>best:
                best,chosen=score(dev),step; changes=save(a.out/"attention-lora.npz",step)
                print("selected",chosen,"changed trits",changes,flush=True)
            report=dict(layers=list(active),projections=["attn_q","attn_v"],rank=a.rank,chosen_step=chosen,
                        changes=changes,history=history,patch_sha256=sha(a.out/"attention-lora.npz"),
                        matched_train_groups=len(train_groups),matched_dev_groups=len(dev_groups),replay_train=len(anchors),
                        elapsed_s=time.monotonic()-start,settings=settings,input_hashes=input_hashes)
            (a.out/"training-report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    # Preserve the last candidate as a separate dev comparator if it differs.
    if chosen!=a.steps:
        final_changes=save(a.out/"attention-final.npz",a.steps)
        print("last checkpoint changes",final_changes,flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("rows","cache","stage","checkpoint","calibration","vocabulary-patch","down-patch","bn3","gguf-source","out"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--layers",type=int,nargs="+",choices=(26,27),default=[26])
    p.add_argument("--initial-patch",type=Path)
    p.add_argument("--freeze-warm",action="store_true")
    p.add_argument("--rank",type=int,default=16); p.add_argument("--steps",type=int,default=120)
    p.add_argument("--lr",type=float,default=.002); p.add_argument("--threads",type=int,default=8)
    p.add_argument("--v-lr",type=float)
    p.add_argument("--zero-margin-weight",type=float,default=1.0)
    p.add_argument("--positive-margin-weight",type=float,default=1.0)
    p.add_argument("--count-margin-weight",type=float,default=1.0)
    p.add_argument("--receiver-token-weight",type=float,default=4.0)
    p.add_argument("--validate-every",type=int,default=20)
    run(p.parse_args())
