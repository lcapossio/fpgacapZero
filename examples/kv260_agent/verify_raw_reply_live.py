# SPDX-License-Identifier: Apache-2.0
"""Fresh live raw-reply comparisons with the CPU-only agent."""
import argparse
import json
from pathlib import Path
from urllib.request import urlopen
from verify_comparison_live import request

CASES=(
    ("healthy","Read the enable flags for both endpoints.","status"),
    ("paused","Take a fresh capture and explain why no words are accepted.","capture"),
    ("backpressure","Capture the live stream and identify the limiting side without changing it.","capture"),
    ("paced","Capture the current stream and describe why throughput is lower.","capture"),
    ("healthy","How did accepted beats change between the last two saved captures?","history"),
)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base",default="http://127.0.0.1:17470")
    p.add_argument("--out",type=Path,required=True)
    a=p.parse_args()
    with urlopen(a.base+"/api/status",timeout=5) as response:
        status=json.load(response)
    if not status["raw_vocab_tuned"] or status["grounded_explanation"]:
        raise RuntimeError("Raw tuned vocabulary projection is not active")
    results=[]
    try:
        for fixture,question,expected in CASES:
            request(a.base,"fixture",{"fixture":fixture})
            result=request(a.base,"compare",{"message":question})
            row={"fixture":fixture,"question":question,"expected":expected,**result}
            results.append(row)
            a.out.write_text(json.dumps(results,indent=2))
            for name,agent in result["comparison"].items():
                replies=agent.get("replies",[])
                if any("explanation_policy" in reply for reply in replies):
                    raise RuntimeError("Comparison substituted a validated explanation")
                print(name,agent.get("initial_action"),replies,agent.get("error"),flush=True)
    finally:
        request(a.base,"fixture",{"fixture":"healthy"})


if __name__=="__main__":
    main()
