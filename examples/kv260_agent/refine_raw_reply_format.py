# SPDX-License-Identifier: Apache-2.0
"""Refine prompt format with actual measured controls; reuse unchanged status residuals."""
import argparse
import json
from pathlib import Path

import numpy as np

from debug_train import tokens
from raw_reply_prompt import prefix, header


def prepare(rows,port):
    result=[]
    for original in rows:
        r=dict(original)
        if r["kind"] in ("diagnosis","history"):
            control=r["evidence"]["control"] if r["kind"]=="diagnosis" else None
            lead=header(r["facts"],2)
            new_prompt=prefix(port,r["question"],r["facts"],control=control,format_version=2)
            text=lead+" "+r["reply"]
            combined=tokens(port,text)
            leading=tokens(port,lead)
            if combined[:len(leading)]!=leading:
                raise ValueError("Header/continuation tokenization mismatch")
            r["prompt"]=new_prompt
            r["target"]=combined[len(leading):]+tokens(port,"<|im_end|>")
            r["format_header"]=lead
            if len(r["prompt"])+len(r["target"])-1>128:
                raise ValueError("Reformatted reply exceeds FPGA context")
            r["recollect"]=True
        else:
            r["recollect"]=False
        result.append(r)
    return sorted(result,key=lambda r:r["prompt"])


def merge(old_rows,old_features,new_rows,new_features,fit_rows,out):
    def blocks(rows,path):
        raw=np.fromfile(path,dtype="<i4").reshape(-1,2048)
        offsets=np.cumsum([0]+[len(r["target"]) for r in rows])
        if offsets[-1]!=len(raw):
            raise ValueError("Residual cache lengths differ")
        return {r["id"]:raw[offsets[i]:offsets[i+1]] for i,r in enumerate(rows)}
    old=blocks(old_rows,old_features)
    new=blocks(new_rows,new_features)
    with out.open("wb") as stream:
        for r in fit_rows:
            block=new[r["id"]] if r["recollect"] else old[r["id"]]
            if len(block)!=len(r["target"]):
                raise ValueError("Prompt/target mismatch")
            block.tofile(stream)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rows",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--port",type=int,default=18567)
    a=p.parse_args()
    result=prepare(json.loads(a.rows.read_text()),a.port)
    a.out.mkdir(parents=True,exist_ok=True)
    for name,rows in (("rows",result),("fit",[r for r in result if r["split"]!="test"]),
                      ("collect",[r for r in result if r["split"]!="test" and r["recollect"]]),
                      ("dev",[r for r in result if r["split"]=="dev"]),
                      ("test",[r for r in result if r["split"]=="test"])):
        (a.out/(name+".json")).write_text(json.dumps(rows),encoding="utf-8")
    print("Recollect",sum(r["recollect"] and r["split"]!="test" for r in result),"rows; untouched test",sum(r["split"]=="test" for r in result))
