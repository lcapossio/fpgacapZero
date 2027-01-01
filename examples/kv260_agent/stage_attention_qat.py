# SPDX-License-Identifier: Apache-2.0
"""Merge Q/V attention LoRA into existing dictionary-packed FPGA spans."""
import argparse
import json
from pathlib import Path
import shutil
import sys

import numpy as np

from stage_decoder_qat import sha


def main(a):
    sys.path.insert(0,str(a.gguf_source.resolve())); sys.path.insert(0,str(a.bn3.resolve()))
    import gguf
    from bonsai.qwen3 import DICT_CLASS, Qwen3FullImage, pack_grouped_half_dict, unpack_q2_0
    from tools.qwen3_full_stage import describe, RESIDUAL_TOKENS
    from tools.qwen3_full_reference import Qwen3Int, PROMPTS

    info=json.loads((a.base_stage/"bonsai.json").read_text())
    if "attention_lora_tuning" in info:
        raise ValueError("Export the complete attention patch against the original FFN-tuned stage")
    if sha(a.checkpoint)!=info["checkpoint_sha256"] or sha(a.base_stage/"image.bin")!=info["image_sha256"]:
        raise ValueError("Stage base hash mismatch")
    if sha(a.down_patch)!=info["decoder_lora_tuning"]["patch_sha256"] or sha(a.vocabulary_patch)!=info["raw_vocabulary_tuning"]["projection_sha256"]:
        raise ValueError("Frozen FFN/vocabulary patch mismatch")
    patch=dict(np.load(a.patch,allow_pickle=False)); down=dict(np.load(a.down_patch,allow_pickle=False))
    if str(patch["base_image_sha256"])!=info["image_sha256"] or not set(patch["layers"]).issubset({26,27}):
        raise ValueError("Unexpected base or attention layers")
    layers=[int(x) for x in patch["layers"]]
    if len(set(layers))!=len(layers) or not layers: raise ValueError("Invalid active layers")
    _,tensors=describe(gguf.GGUFReader(a.checkpoint),128)
    im=Qwen3FullImage(info["meta"])
    dictionary=np.fromfile(a.base_stage/"dict.bin",dtype="<u4")
    values=[(dictionary[8+i*1024:8+i*1024+int(dictionary[3+i])]&0x7fff).astype(np.int64) for i in range(2)]
    im.set_dictionary(*values)
    a.out.mkdir(parents=True,exist_ok=True); stage=a.out/"stage"
    if stage.exists(): raise ValueError("Candidate already exists")
    shutil.copytree(a.base_stage,stage)
    names={"q_proj":"attn_q","v_proj":"attn_v"}
    merged={}; spans=[]
    with (stage/"image.bin").open("r+b") as image:
        for li in layers:
            for mat,name in names.items():
                key=f"L{li}_{name}"
                base_t,base_s=unpack_q2_0(tensors[f"blk.{li}.{name}.weight"].data)
                t,s=patch[key+"_trits"],patch[key+"_scales_q15"]
                if t.shape!=base_t.shape or s.shape!=base_s.shape or not np.isin(t,[-1,0,1]).all():
                    raise ValueError("Invalid ternary adapter")
                cls=DICT_CLASS[mat]
                if not np.array_equal(s,np.rint(base_s.astype(np.float32)*32768)) or not np.isin(s,values[cls]).all():
                    raise ValueError("Attention group scales changed")
                scale=base_s.astype(np.float32)[...,None]
                delta=patch[key+"_b"]@patch[key+"_a"]
                rec=np.rint((base_t.astype(np.float32)*scale+delta.reshape(base_t.shape))/np.maximum(scale,1e-9)).clip(-1,1)
                rec=np.where(scale>0,rec,base_t)
                if int(np.count_nonzero(rec!=t))>32:
                    raise ValueError("Independent merge differs from trained trits")
                merged[(li,mat)]=(t,base_s)
                for port in range(2):
                    offset=im.a_off[li][port]
                    for item in im.matrix_items("A",port):
                        if item[0]=="raw":
                            offset+=item[1]; continue
                        _,item_name,groups,compact=item
                        length=compact*7//8
                        if item_name==mat:
                            lo,hi=im.half(len(t),port)
                            original=pack_grouped_half_dict(base_t[lo:hi],base_s[lo:hi],im.dict_index[cls])
                            replacement=pack_grouped_half_dict(t[lo:hi],base_s[lo:hi],im.dict_index[cls])
                            if len(original)!=length or len(replacement)!=length: raise ValueError("Span length mismatch")
                            image.seek(offset)
                            if image.read(length)!=original: raise ValueError(f"Base packing mismatch {li} {mat} {port}")
                            image.seek(offset); image.write(replacement)
                            spans.append(dict(layer=li,matrix=mat,port=port,offset=offset,length=length,
                                changed_bytes=int(np.count_nonzero(np.frombuffer(original,dtype=np.uint8)!=np.frombuffer(replacement,dtype=np.uint8)))))
                        offset+=length
                    if offset-im.a_off[li][port]!=im.a_len[port]: raise ValueError("Incorrect A span layout")
    source=np.memmap(a.base_stage/"image.bin",dtype=np.uint8,mode="r")
    candidate=np.memmap(stage/"image.bin",dtype=np.uint8,mode="r")
    if len(source)!=len(candidate) or len(candidate)!=im.kv_off: raise ValueError("Model image size changed")
    cursor=0
    for span in sorted(spans,key=lambda r:r["offset"]):
        off=span["offset"]
        if off<cursor or not np.array_equal(source[cursor:off],candidate[cursor:off]): raise ValueError("Unexpected image difference")
        cursor=off+span["length"]
    if not np.array_equal(source[cursor:],candidate[cursor:]): raise ValueError("Unexpected model suffix edit")
    del source,candidate
    print("Packed",len(spans),"Q/V spans; untouched bytes verified",flush=True)

    cal=dict(np.load(a.calibration,allow_pickle=False))
    cal["g_final"]=np.fromfile(stage/"image.bin",dtype="<i2",offset=im.final_off[0],count=im.dm)
    model=Qwen3Int(im.meta,cal,tensors)
    for li in (26,27):
        model.d[f"L{li}.down_proj.trits"]=down[f"L{li}_trits"]
        model.d[f"L{li}.down_proj.scales"]=(down[f"L{li}_scales_q15"].astype(np.float32)/32768).astype(np.float16)
    for (li,mat),(t,s) in merged.items():
        model.d[f"L{li}.{mat}.trits"]=t; model.d[f"L{li}.{mat}.scales"]=s
    vocab=dict(np.load(a.vocabulary_patch,allow_pickle=False))
    for chunk,(t,s) in enumerate(model.head_weights):
        start=chunk*im.HEAD_CHUNK
        sel=np.flatnonzero((vocab["tokens"]>=start)&(vocab["tokens"]<start+len(t)))
        local=vocab["tokens"][sel].astype(np.int64)-start
        t[local]=vocab["trits"][sel]; s[local]=(vocab["scales_q15"][sel].astype(np.float32)/32768).astype(np.float16)
    trace={}; ids=np.asarray(RESIDUAL_TOKENS,dtype="<u4")
    model.forward(ids,trace=trace,want_logits=False); residual=trace["L27.x"].astype("<i4")
    with (stage/"model-residuals.bin").open("wb") as out:
        out.write(np.asarray(residual.shape,dtype="<u4").tobytes())
        for token,value in zip(ids,residual): out.write(token.tobytes()); out.write(value.tobytes())
    cases=[]
    for question,ids in PROMPTS:
        generated=model.generate(ids,6,stop=info["eos"])[len(ids):]
        if len(generated)<5: raise RuntimeError("Insufficient reference tokens for existing parity suite")
        cases.append(dict(prompt=question,ids=ids,generated=generated)); print(question,generated,flush=True)
    (stage/"expected.txt").write_text("".join(f"6\t{' '.join(map(str,x['ids']))}\t{' '.join(map(str,x['generated']))}\n" for x in cases),encoding="ascii",newline="\n")
    info["attention_lora_tuning"]=dict(base_image_sha256=info["image_sha256"],patch_sha256=sha(a.patch),layers=layers,
                                       projections=list(names),rank=int(patch["rank"]),step=int(patch["step"]),spans=spans)
    info["image_sha256"]=sha(stage/"image.bin")
    (stage/"bonsai.json").write_text(json.dumps(info,indent=2)+"\n",encoding="utf-8")
    for name in ("debug_fpga_live.py","web_demo.html"):
        shutil.copy2(Path(__file__).resolve().parent/name,stage/name)
    files=[line.split(None,1)[1].strip().lstrip("*") for line in (stage/"MANIFEST.sha256").read_text().splitlines()]
    (stage/"MANIFEST.sha256").write_text("".join(f"{sha(stage/name)}  {name}\n" for name in files),encoding="ascii",newline="\n")
    report=dict(image_size=im.kv_off,reference_residual_words=int(residual.size),spans=spans,cases=cases,info=info)
    (a.out/"reference-report.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print("Attention stage and independent integer reference ready",flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("base-stage","checkpoint","vocabulary-patch","down-patch","patch","calibration","bn3","gguf-source","out"):
        p.add_argument("--"+name,type=Path,required=True)
    main(p.parse_args())
