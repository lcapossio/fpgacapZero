# SPDX-License-Identifier: Apache-2.0
"""Fresh physical side-by-side checks after the explanation gain update."""
import argparse
import json
from pathlib import Path

from verify_comparison_live import request

CASES = [
    ("healthy", "Is the source currently switched off?", "status"),
    ("paused", "Tell me whether the sink has been disabled.", "status"),
    ("stopped", "The sink seems ready but no words arrive. What is causing this? Only inspect.", "capture"),
    ("both", "What accounts for a quiet data channel? Observe only.", "capture"),
    ("backpressure", "What causes intermittent missing handshakes? Leave the settings alone.", "capture"),
    ("paced", "Tell me why valid pulses keep disappearing. Do not alter the configuration.", "capture"),
    ("healthy", "Which assistant am I talking to?", "reply"),
    ("healthy", "Could you contrast the most recent trace with the one before it?", "history"),
    ("healthy", "Inspect read response stalls on HP1 and HP3 during a complete FPGA inference.", "inspect_accelerator"),
]

GROUNDED_CASES = [
    ("healthy", "Read the current enable state for both endpoints.", "status"),
    ("paused", "Is the receiving end disabled at the moment?", "status"),
    ("stopped", "Take a capture and tell me why the stream has no data.", "capture"),
    ("backpressure", "Take a fresh capture. Explain the intermittent stalls without changing controls.", "capture"),
    ("paced", "Capture the live stream and explain the missing valid pulses.", "capture"),
    ("both", "Take a live capture. What can be inferred when nothing moves?", "capture"),
    ("healthy", "Review the most recent saved traces and explain how throughput changed.", "history"),
    ("healthy", "What is your role here?", "reply"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:17470")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--grounded", action="store_true", help="fresh evidence-head validation suite")
    args = parser.parse_args()
    results = []
    try:
        for fixture, question, expected in (GROUNDED_CASES if args.grounded else CASES):
            request(args.base, "fixture", {"fixture":fixture})
            result = request(args.base, "compare", {"message":question})
            results.append({"fixture":fixture,"question":question,"expected":expected,**result})
            args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
            print(question, flush=True)
            for name, row in result["comparison"].items():
                print(name, row.get("initial_action"), row.get("replies"), row.get("error"), flush=True)
    finally:
        request(args.base, "fixture", {"fixture":"healthy"})


if __name__ == "__main__":
    main()
