# SPDX-License-Identifier: Apache-2.0
"""Compare the deployed FFN+head baseline's simulated and physical dev decisions."""
import argparse
import collections
import json
from pathlib import Path
import sys

import numpy as np
import torch

from train_attention_qat import AttentionBlock, full_head, matched_contrasts
from train_decoder_qat import Corpus, Decoder, linear, sha


@torch.no_grad()
def audit(a):
    sys.path.insert(0,str(a.gguf_source.resolve())); sys.path.insert(0,str(a.bn3.resolve()))
    import gguf
    from bonsai.qwen3 import unpack_q2_0
    torch.set_num_threads(a.threads)
    info=json.loads((a.stage/"bonsai.json").read_text())
    if sha(a.down_patch)!=info["decoder_lora_tuning"]["patch_sha256"] or sha(a.vocabulary_patch)!=info["raw_vocabulary_tuning"]["projection_sha256"]:
        raise ValueError("Audit base patch mismatch")
    tensors={t.name:t for t in gguf.GGUFReader(a.checkpoint).tensors}
    cal=dict(np.load(a.calibration,allow_pickle=False)); down=dict(np.load(a.down_patch,allow_pickle=False)); a.rank=16
    model=Decoder(a,tensors,cal,unpack_q2_0,blocks=[AttentionBlock(i,tensors,cal,unpack_q2_0,16,down,False) for i in (26,27)])
    head=full_head(tensors,unpack_q2_0,a.vocabulary_patch)
    rows=json.loads(a.rows.read_text()); cache=Corpus(rows,a.cache)
    raw={r["id"]:r["tokens"] for r in json.loads(a.generations.read_text())}
    groups=collections.defaultdict(list)
    for i,r in enumerate(rows):
        if r["split"]=="dev" and r.get("group"): groups[r["group"]].append(i)
    records=[]; first=[]
    for indices in groups.values():
        x,target,_=cache.batch(indices); hidden=model(x,adapted=False)
        logits=linear(hidden[target!=-1],head); pred=logits.argmax(-1).tolist()
        offsets=np.cumsum([0,*[len(rows[i]["target"]) for i in indices]])
        for j,i in enumerate(indices):
            row=rows[i]; actual=raw[row["id"]]
            if actual: first.append(dict(id=row["id"],fixture=row["fixture"],simulator=pred[offsets[j]],physical=actual[0],target=row["target"][0]))
        for kind,i,j,pos,x,y in matched_contrasts(rows,indices):
            for direction,wanted in ((i,x),(j,y)):
                row=rows[indices[direction]]; actual=raw[row["id"]]
                shared=actual[:pos]==row["target"][:pos] and len(actual)>pos
                records.append(dict(id=row["id"],fixture=row["fixture"],kind=kind,position=pos,target=wanted,
                                    simulation=pred[offsets[direction]+pos],physical=actual[pos] if shared else None,
                                    shared_gold_prefix=shared))
    comparable=[x for x in records if x["shared_gold_prefix"]]
    summary=dict(first_tokens=len(first),first_token_agreement=sum(x["simulator"]==x["physical"] for x in first),
                 critical_comparisons=len(comparable),critical_total=len(records),
                 critical_agreement=sum(x["simulation"]==x["physical"] for x in comparable),
                 physical_critical_correct=sum(x["physical"]==x["target"] for x in comparable),
                 simulation_critical_correct=sum(x["simulation"]==x["target"] for x in comparable))
    a.out.write_text(json.dumps(dict(summary=summary,first=first,critical=records),indent=2),encoding="utf-8")
    print(json.dumps(summary),flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("stage","checkpoint","calibration","down-patch","vocabulary-patch","rows","cache","generations","bn3","gguf-source","out"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--threads",type=int,default=4)
    audit(p.parse_args())
