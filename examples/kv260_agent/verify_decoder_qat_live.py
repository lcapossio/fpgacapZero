# SPDX-License-Identifier: Apache-2.0
"""Exercise the deployed decoder LoRA with new live FCAPZ requests."""
import argparse
import json
from pathlib import Path
from urllib.request import urlopen

from verify_comparison_live import request


CASES = (
    ("healthy", "Are the two stream endpoints operating or disabled?", "status"),
    ("paused", "Look at an ELA trace and tell me what's blocking this data path.", "capture"),
    ("stopped", "Inspect the stream. Why are no beats getting through?", "capture"),
    ("both", "Capture what is happening and explain why the link is quiet.", "capture"),
    ("backpressure", "Read the waveform and tell me which end is limiting the transfer rate.", "capture"),
    ("paced", "Take a capture and explain why the data is coming through intermittently.", "capture"),
    ("healthy", "Compare the accepted beats in the two most recent saved captures.", "history"),
    ("healthy", "Hello. Who am I talking to?", "reply"),
    ("healthy", "Measure read-channel waiting on both DDR ports during a complete accelerator inference.", "inspect_accelerator"),
)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base", default="http://127.0.0.1:17470")
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args()
    with urlopen(a.base + "/api/status", timeout=10) as response:
        status = json.load(response)
    if not status.get("decoder_lora_tuned") or not status["hardware_capture"] or status["grounded_explanation"]:
        raise RuntimeError("Raw physical decoder-LoRA console is not active")
    results = []
    try:
        for fixture, question, expected in CASES:
            request(a.base, "fixture", {"fixture": fixture})
            result = request(a.base, "compare", {"message": question})
            results.append({**result, "fixture": fixture, "question": question, "expected": expected})
            a.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
            for name, agent in result["comparison"].items():
                replies = agent.get("replies", [])
                if any("explanation_policy" in reply for reply in replies):
                    raise RuntimeError("Comparison substituted a validated explanation")
                print(name, agent.get("initial_action"), replies, agent.get("error"), flush=True)
    finally:
        request(a.base, "fixture", {"fixture":"healthy"})


if __name__ == "__main__":
    main()
