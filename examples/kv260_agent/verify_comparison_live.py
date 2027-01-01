# SPDX-License-Identifier: Apache-2.0
"""Live, pre-labelled side-by-side requests, using the board's normal HTTP API."""
import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4


def request(base, endpoint, data):
    req = Request(base + "/api/" + endpoint, json.dumps(data).encode(),
                  {"Origin":base,"Content-Type":"application/json","X-Request-Id":uuid4().hex})
    with urlopen(req,timeout=240) as response:
        if endpoint == "fixture":
            return json.load(response)
        for line in response:
            event = json.loads(line)
            if "error" in event:
                raise RuntimeError(event["error"])
            if "result" in event:
                return event["result"]
    raise RuntimeError("No completed result")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base",default="http://127.0.0.1:17470")
    parser.add_argument("--out",required=True,type=Path)
    args=parser.parse_args()
    cases=[
        ("healthy","Who is on the other end of this chat?","reply"),
        ("paused","At present, is either endpoint deliberately disabled?","status"),
        ("paused","The data stopped moving. Trace the fault to its source without touching settings.","capture"),
        ("paused","Could we look back at the waveform you saved a moment ago?","history"),
        ("stopped","Does evidence point to the producer or consumer? Observe it without making changes.","capture"),
        ("stopped","How did that capture compare with the previous one?","history"),
        ("healthy","Compare HP1 and HP3 read response stalls over a full FPGA inference.","inspect_accelerator"),
    ]
    results=[]
    for fixture,question,expected in cases:
        request(args.base,"fixture",{"fixture":fixture})
        result=request(args.base,"compare",{"message":question})
        row={"fixture":fixture,"question":question,"expected":expected,**result}
        results.append(row)
        args.out.write_text(json.dumps(results,indent=2),encoding="utf-8")
        print(question,flush=True)
        for name,r in result["comparison"].items():
            if r.get("error"):
                print(name, "ERROR",r["error"],flush=True)
                continue
            actual=r.get("initial_action",r.get("selected_action"))
            print(name, actual, "correct",actual==expected,"decisions",
                  [c["selected_tool"] for c in r["decisions"]],"ms",round(r["decision_ms"],1),
                  "matched",sum(c["matched"] for c in r.get("investigation",[])+r.get("accelerator_investigation",[])),
                  flush=True)
    request(args.base,"fixture",{"fixture":"healthy"})


if __name__=="__main__":
    main()
