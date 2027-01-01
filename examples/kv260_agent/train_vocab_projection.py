# SPDX-License-Identifier: Apache-2.0
"""Train actual ternary vocabulary projection rows on exact FPGA reply residuals."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

import numpy as np


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def examples(rows_path,residuals_path,allowed):
    rows=json.loads(rows_path.read_text())
    raw=np.fromfile(residuals_path,dtype="<i4").reshape(-1,2048)
    tokens=np.array([t for row in rows for t in row["target"]])
    split=np.array([row["split"] for row in rows for _ in row["target"]])
    if len(raw)!=len(tokens):
        raise ValueError("Incomplete residual cache")
    mask=np.isin(split,allowed)
    return raw[mask],tokens[mask],split[mask]


def fit(args):
    import torch
    from torch.nn import functional as F

    sys.path.insert(0,str(args.gguf_source.resolve()))
    sys.path.insert(0,str(args.bn3.resolve()))
    import gguf
    from bonsai.numerics import absmax_codes
    from bonsai.qwen3 import unpack_q2_0

    torch.set_num_threads(6)
    torch.manual_seed(137)
    raw,y,split=examples(args.rows,args.residuals,("train","dev"))
    replay_raw,replay_y,_=examples(args.replay_rows,args.replay_residuals,("train",))
    train_new=np.flatnonzero(split=="train")
    dev=np.flatnonzero(split=="dev")
    replay=np.arange(len(raw),len(raw)+len(replay_raw))
    raw=np.concatenate((raw,replay_raw))
    y=np.concatenate((y,replay_y))
    model_info=json.loads((args.stage/"bonsai.json").read_text())
    if digest(args.checkpoint)!=model_info["checkpoint_sha256"]:
        raise ValueError("Checkpoint differs from active gain model")
    gain=np.fromfile(args.stage/"image.bin",dtype="<i2",count=2048,
                     offset=model_info["generics"]["FIN_OFF0"])
    z=raw.astype(np.int64)*gain.astype(np.int64)
    codes,amax=absmax_codes(z)
    rms=np.sqrt(np.mean(raw.astype(np.float64)**2,axis=1)+model_info["generics"]["EPS"])
    # Exact hardware A8 codes, with a common real-valued scale for training CE.
    hidden=torch.from_numpy((codes*(amax/(127*rms*2048))[:,None]).astype(np.float32))
    target=torch.from_numpy(y).long()

    dictionary=np.fromfile(args.stage/"dict.bin",dtype="<u4")
    size=int(dictionary[4])
    values=(dictionary[8+1024:8+1024+size]&0x7fff).astype(np.int32)
    codebook=torch.from_numpy(values.astype(np.float32)/32768)
    reader=gguf.GGUFReader(args.checkpoint)
    emb=next(t for t in reader.tensors if t.name=="token_embd.weight")
    head=torch.empty((len(emb.data),2048),dtype=torch.bfloat16)
    for start in range(0,len(head),4096):
        end=min(start+4096,len(head))
        block=gguf.dequantize(emb.data[start:end],emb.tensor_type)
        head[start:end]=torch.from_numpy(block.copy()).to(torch.bfloat16)
    train=torch.from_numpy(np.concatenate((train_new,replay)))
    new_idx=torch.from_numpy(train_new)
    replay_idx=torch.from_numpy(replay)
    dev_idx=torch.from_numpy(dev)
    mutable=np.unique(y[train.numpy()])
    trits,scales=unpack_q2_0(emb.data[mutable])
    base_trits=torch.from_numpy(trits.astype(np.float32))
    base_scale=torch.from_numpy(scales.astype(np.float32))
    if not np.isin(np.rint(scales.astype(np.float32)*32768).astype(int),values).all():
        raise ValueError("Initial head scales outside the hardware dictionary")
    trit=torch.nn.Parameter(base_trits.clone())
    scale=torch.nn.Parameter(base_scale.clone())
    mutable_t=torch.from_numpy(mutable).long()

    with torch.no_grad():
        candidates=[mutable_t]
        for batch in train.split(48):
            logits=F.linear(hidden[batch].to(torch.bfloat16),head).float()
            candidates.append(logits.topk(64,dim=-1).indices.flatten())
        columns=torch.cat(candidates).unique(sorted=True)
        positions=torch.searchsorted(columns,mutable_t)
        local=torch.searchsorted(columns,target)
        subhead=head[columns]
        cached=F.linear(hidden.to(torch.bfloat16),subhead).float()

    def projected():
        ts=trit.round().clamp(-1,1)
        hi=torch.searchsorted(codebook,scale.contiguous()).clamp(1,len(codebook)-1)
        lo=hi-1
        qs=torch.where(scale-codebook[lo] <= codebook[hi]-scale,codebook[lo],codebook[hi])
        return trit+(ts-trit).detach(),scale+(qs-scale).detach()

    def matrix(t,s):
        return (t*s[...,None]).reshape(len(mutable),2048)

    @torch.no_grad()
    def evaluate(indices,t,s):
        weight=matrix(t,s)
        correct=0
        loss=0.
        for batch in indices.split(48):
            logits=F.linear(hidden[batch].to(torch.bfloat16),head).float()
            revised=F.linear(hidden[batch],weight)
            logits.index_copy_(1,mutable_t,revised)
            correct+=int((logits.argmax(-1)==target[batch]).sum())
            loss+=float(F.cross_entropy(logits,target[batch],reduction="sum"))
        return {"correct":correct,"total":len(indices),"loss":loss/len(indices)}

    before=evaluate(dev_idx,base_trits,base_scale)
    print(f"Trainable vocabulary rows {len(mutable)}; ternary signs {base_trits.numel()}; dictionary scales {base_scale.numel()}; train {len(new_idx)} new + {len(replay_idx)} replay",flush=True)
    print("baseline",before,flush=True)
    best=(before["loss"],base_trits.clone(),base_scale.clone(),0)
    history=[{"step":0,**before}]
    optimizer=torch.optim.AdamW([{"params":[trit],"lr":.025},
                                 {"params":[scale],"lr":.00035}],weight_decay=0)
    base_weights=matrix(base_trits,base_scale)
    anchor=base_weights.square().mean().clamp_min(1e-9)
    for step in range(1,args.steps+1):
        # New evidence gets most batches; replay preserves prior response behavior.
        batch=torch.cat((new_idx[torch.randint(len(new_idx),(40,))],
                         replay_idx[torch.randint(len(replay_idx),(24,))]))
        optimizer.zero_grad()
        t,s=projected()
        weights=matrix(t,s)
        logits=cached[batch].index_copy(1,positions,F.linear(hidden[batch],weights))
        loss=F.cross_entropy(logits,local[batch])+.12*(weights-base_weights).square().mean()/anchor
        loss.backward()
        optimizer.step()
        with torch.no_grad():
            trit.clamp_(-1.5,1.5)
            scale.clamp_(0,float(codebook[-1]))
        if step%75==0 or step==args.steps:
            t,s=(v.detach() for v in projected())
            score=evaluate(dev_idx,t,s)
            history.append({"step":step,**score})
            print(history[-1],flush=True)
            if score["loss"]<best[0]:
                best=(score["loss"],t.clone(),s.clone(),step)

    selected_t=best[1].numpy().astype(np.int8)
    selected_s=np.rint(best[2].numpy()*32768).astype("<u2")
    if not np.isin(selected_t,(-1,0,1)).all() or not np.isin(selected_s,values).all():
        raise ValueError("Unrepresentable output row")
    patch=args.out/"vocab-projection.npz"
    np.savez_compressed(patch,tokens=mutable.astype("<u4"),trits=selected_t,scales_q15=selected_s,
                        base_image_sha256=digest(args.stage/"image.bin"))
    report={"source":"Exact FPGA teacher-forced residuals; development questions alone select checkpoint",
            "new_train_tokens":len(new_idx),"prior_train_replay_tokens":len(replay_idx),
            "dev_tokens":len(dev_idx),"mutable_vocabulary_rows":len(mutable),
            "ternary_signs_changed":int(np.sum(selected_t!=trits)),
            "dictionary_scales_changed":int(np.sum(selected_s!=np.rint(scales.astype(np.float32)*32768))),
            "selected_step":best[3],"dev_base":before,"dev_candidate":evaluate(dev_idx,best[1],best[2]),
            "training_history":history,"patch_sha256":digest(patch)}
    (args.out/"projection-report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,indent=2),flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for key in ("rows","residuals","replay-rows","replay-residuals","stage","checkpoint","bn3","gguf-source","out"):
        p.add_argument("--"+key,type=Path,required=True)
    p.add_argument("--steps",type=int,default=600)
    fit(p.parse_args())
