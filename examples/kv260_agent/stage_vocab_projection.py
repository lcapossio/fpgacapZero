# SPDX-License-Identifier: Apache-2.0
"""Install a dictionary-representable, untied output projection into the two-port image."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

import numpy as np


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for key in ("base-stage","checkpoint","patch","calibration","bn3","gguf-source","out"):
        p.add_argument("--"+key,type=Path,required=True)
    p.add_argument("--prompt-format",type=int,choices=(1,2),default=1)
    a=p.parse_args()
    sys.path.insert(0,str(a.gguf_source.resolve()))
    sys.path.insert(0,str(a.bn3.resolve()))
    import gguf
    from bonsai.qwen3 import Qwen3FullImage, unpack_q2_0
    from tools.qwen3_full_stage import describe
    from tools.qwen3_full_reference import Qwen3Int,PROMPTS

    info=json.loads((a.base_stage/"bonsai.json").read_text())
    if digest(a.checkpoint)!=info["checkpoint_sha256"] or digest(a.base_stage/"image.bin")!=info["image_sha256"]:
        raise ValueError("Base stage/checkpoint verification failed")
    with np.load(a.patch,allow_pickle=False) as z:
        tokens=z["tokens"].astype(np.int64)
        trits=z["trits"]
        q15=z["scales_q15"]
        if str(z["base_image_sha256"])!=info["image_sha256"]:
            raise ValueError("Patch trained against a different model")
    im=Qwen3FullImage(info["meta"])
    dictionary=np.fromfile(a.base_stage/"dict.bin",dtype="<u4")
    values=[(dictionary[8+i*1024:8+i*1024+int(dictionary[3+i])]&0x7fff).astype(np.int64)
            for i in range(2)]
    im.set_dictionary(*values)
    if len(tokens)!=len(np.unique(tokens)) or np.any(tokens>=im.V):
        raise ValueError("Invalid vocabulary row IDs")
    if trits.shape!=(len(tokens),im.dm//64,64) or q15.shape!=trits.shape[:2]:
        raise ValueError("Invalid grouped vocabulary patch")
    if not np.isin(trits,(-1,0,1)).all() or not np.isin(q15,values[1]).all():
        raise ValueError("Projection is outside the existing ternary dictionary format")
    scales=(q15.astype(np.float32)/32768).astype(np.float16)
    np.testing.assert_array_equal(np.rint(scales.astype(np.float32)*32768),q15)
    reader=gguf.GGUFReader(a.checkpoint)
    _,tensors=describe(reader,128)
    embeddings=tensors["token_embd.weight"].data
    stage=a.out/"stage"
    a.out.mkdir(parents=True,exist_ok=True)
    if stage.exists():
        raise ValueError("Candidate stage already exists")
    shutil.copytree(a.base_stage,stage)
    spans=[]
    with (stage/"image.bin").open("r+b") as image:
        offsets=[im.final_off[0]+2*im.dm,im.final_off[1]]
        for start in range(0,im.V,im.HEAD_CHUNK):
            end=min(im.V,start+im.HEAD_CHUNK)
            selected=np.flatnonzero((tokens>=start)&(tokens<end))
            base_t,base_s=unpack_q2_0(embeddings[start:end])
            pad=(-(end-start))%16
            if pad:
                base_t=np.pad(base_t,((0,pad),(0,0),(0,0)))
                base_s=np.pad(base_s,((0,pad),(0,0)))
            candidate_t,candidate_s=base_t.copy(),base_s.copy()
            candidate_t[tokens[selected]-start]=trits[selected]
            candidate_s[tokens[selected]-start]=scales[selected]
            for port in range(2):
                lo,hi=im.half(len(base_t),port)
                original=im.pack_head(base_t[lo:hi],base_s[lo:hi])
                patched=im.pack_head(candidate_t[lo:hi],candidate_s[lo:hi])
                image.seek(offsets[port])
                if image.read(len(original))!=original:
                    raise RuntimeError(f"Projection packing parity failed on port {port}, chunk {start}")
                if patched!=original:
                    image.seek(offsets[port])
                    image.write(patched)
                    spans.append({"offset":offsets[port],"length":len(patched),"port":port,"chunk":start})
                offsets[port]+=len(original)
        if offsets!=[im.final_off[i]+im.final_len[i] for i in range(2)]:
            raise RuntimeError("Final head span size changed")

    # Compare every byte outside the output matrix (the gain, embeddings,
    # transformer matrices, positions, dictionaries and bitstream stay intact).
    first=(a.base_stage/"image.bin").read_bytes()
    second=(stage/"image.bin").read_bytes()
    assert len(first)==len(second)==im.kv_off
    cursor=0
    changed=0
    for span in sorted(spans,key=lambda row:row["offset"]):
        offset,end=span["offset"],span["offset"]+span["length"]
        if first[cursor:offset]!=second[cursor:offset]:
            raise RuntimeError("Unexpected model-image difference")
        changed+=int(np.count_nonzero(np.frombuffer(first[offset:end],dtype=np.uint8)!=np.frombuffer(second[offset:end],dtype=np.uint8)))
        cursor=end
    if first[cursor:]!=second[cursor:]:
        raise RuntimeError("Unexpected model image suffix")
    del first,second

    with np.load(a.calibration,allow_pickle=False) as z:
        calibration=dict(z)
    calibration["g_final"]=np.fromfile(stage/"image.bin",dtype="<i2",offset=im.final_off[0],count=im.dm)
    print("Constructing independent integer reference",flush=True)
    model=Qwen3Int(im.meta,calibration,tensors)
    for chunk,(t,s) in enumerate(model.head_weights):
        start=chunk*im.HEAD_CHUNK
        end=start+len(t)
        chosen=np.flatnonzero((tokens>=start)&(tokens<end))
        t[tokens[chosen]-start]=trits[chosen]
        s[tokens[chosen]-start]=scales[chosen]
    raw=(stage/"model-residuals.bin").read_bytes()
    positions,width=np.frombuffer(raw[:8],dtype="<u4")
    records=np.frombuffer(raw[8:],dtype="<i4").reshape(positions,width+1)
    trace={}
    model.forward(records[:,0],trace=trace,want_logits=False)
    np.testing.assert_array_equal(trace[f"L{im.L-1}.x"],records[:,1:])
    print(int(positions*width),"exact transformer words",flush=True)
    cases=[]
    for prompt,ids in PROMPTS:
        output=model.generate(ids,6,stop=info["eos"])[len(ids):]
        if len(output)<5:
            raise RuntimeError("Candidate failed existing stop/resume reference length")
        cases.append({"prompt":prompt,"ids":ids,"generated":output})
        print(prompt,output,flush=True)
    (stage/"expected.txt").write_text("".join(
        f"6\t{' '.join(map(str,r['ids']))}\t{' '.join(map(str,r['generated']))}\n" for r in cases
    ),encoding="ascii",newline="\n")
    info["raw_vocabulary_tuning"]={"base_image_sha256":info["image_sha256"],
                                  "projection_sha256":digest(a.patch),"trained_rows":len(tokens),
                                  "projection_is_untied":True,"changed_image_bytes":changed,
                                  "prompt_format":a.prompt_format,
                                  "output_spans":len(spans)}
    info["image_sha256"]=digest(stage/"image.bin")
    (stage/"bonsai.json").write_text(json.dumps(info,indent=2)+"\n",encoding="utf-8")
    names=[line.split(None,1)[1].strip().lstrip("*") for line in (stage/"MANIFEST.sha256").read_text().splitlines()]
    (stage/"MANIFEST.sha256").write_text("".join(f"{digest(stage/name)}  {name}\n" for name in names),encoding="ascii",newline="\n")
    (a.out/"reference-report.json").write_text(json.dumps({"exact_transformer_residuals":int(positions*width),
                  "output_only_patch":True,"image_size":im.kv_off,"changed_bytes":changed,
                  "cases":cases,"info":info},indent=2),encoding="utf-8")
    print("Projection staged and reference verified",flush=True)


if __name__=="__main__":
    main()
