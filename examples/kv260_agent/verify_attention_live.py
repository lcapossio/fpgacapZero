# SPDX-License-Identifier: Apache-2.0
"""Live matched-question physical-board comparison for the attention experiment."""
import argparse
import json
from pathlib import Path
from urllib.request import urlopen

from verify_comparison_live import request


POSITIVE="Capture the current handshake and identify its limiting cause."
ZERO="Take a waveform and explain why the stream made no progress."
CASES=(
    ("backpressure",POSITIVE,"capture"),
    ("paced",POSITIVE,"capture"),
    ("paused",ZERO,"capture"),
    ("stopped",ZERO,"capture"),
    ("both",ZERO,"capture"),
    ("healthy","Look at the flow and explain whether it is being constrained.","capture"),
    ("healthy","Read the two endpoint run controls for me.","status"),
    ("healthy","Compare the accepted counts in the last two stored waveforms.","history"),
    ("healthy","Good afternoon, what kind of assistant is this?","reply"),
    ("healthy","Inspect both DDR read channels during one full accelerator inference.","inspect_accelerator"),
)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base",default="http://127.0.0.1:17470")
    p.add_argument("--out",type=Path,required=True)
    a=p.parse_args()
    with urlopen(a.base+"/api/status",timeout=10) as response: status=json.load(response)
    if not status.get("attention_lora_tuned") or not status["hardware_capture"] or status["grounded_explanation"]:
        raise RuntimeError("Raw physical attention-LoRA console is not active")
    rows=[]
    try:
        for fixture,question,expected in CASES:
            request(a.base,"fixture",{"fixture":fixture})
            result=request(a.base,"compare",{"message":question})
            rows.append({**result,"fixture":fixture,"question":question,"expected":expected})
            a.out.write_text(json.dumps(rows,indent=2),encoding="utf-8")
            for name,agent in result["comparison"].items():
                replies=agent.get("replies",[])
                if any("explanation_policy" in reply for reply in replies): raise RuntimeError("Validated explanation substituted")
                print(fixture,name,agent.get("initial_action"),replies,agent.get("error"),flush=True)
    finally:
        request(a.base,"fixture",{"fixture":"healthy"})


if __name__=="__main__": main()
