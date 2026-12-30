# SPDX-License-Identifier: Apache-2.0
"""Exercise the deployed hardware agent through its actual browser API."""

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen

from debug_dataset import FIXTURES, observe_words


def request(base, endpoint, data=None):
    url = f"{base}/api/{endpoint}"
    req = Request(url, None if data is None else json.dumps(data).encode(),
                  {"Content-Type": "application/json", "Origin": base})
    with urlopen(req, timeout=120) as response:
        if not response.headers.get("Content-Type", "").startswith("application/x-ndjson"):
            return json.load(response)
        for line in response:
            event = json.loads(line)
            if "error" in event:
                raise RuntimeError(event["error"])
            if "result" in event:
                return event["result"]
    raise RuntimeError("The live console returned no result")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:17470")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    status = request(args.url, "status")
    if not (status.get("hardware_capture") and status.get("hardware_inference")
            and status.get("agent_on_board") and status.get("state") == "ready"):
        raise RuntimeError(f"Physical agent is not available: {status}")
    # Inspect the two faults with identical throughput but opposite causes,
    # then exercise the approved physical EIO repairs and their fresh traces.
    cases = [
        ("healthy", "Take a capture from the live stream without changing anything.", (32, 32, 32), None),
        ("backpressure", "Why are some beats not getting through even though the sender has data?", (32, 20, 20), None),
        ("paced", "Please investigate why the source is delivering less than a full stream.", (20, 32, 20), None),
        ("paused", "The stream has gone silent. Can you get it moving again?", (32, 0, 0), "resume_receiver"),
        ("stopped", "Please restart the stopped source and verify the stream.", (0, 32, 0), "start_sender"),
        ("backpressure", "Fix the periodic receiver backpressure and verify the recovery.", (32, 20, 20), "clear_backpressure"),
        ("paced", "Remove the source pacing and verify that transfers recover.", (20, 32, 20), "unpace_sender"),
    ]
    report = {"status": status, "cases": []}
    try:
        for fixture, question, expected, action in cases:
            case = {"fixture": fixture, "question": question, "expected_counts": expected,
                    "expected_action": action}
            report["cases"].append(case)
            try:
                request(args.url, "fixture", {"fixture": fixture})
                result = request(args.url, "message", {"message": question})
                case["result"] = result
                obs = observe_words(result.get("before", []), FIXTURES[fixture])
                assert result["capture_source"] == "FCAPZ ELA/EIO"
                assert obs.cycles == 32 and (obs.valid, obs.ready, obs.transfers) == expected
                assert obs.transfers < 2 or obs.consecutive
                if action:
                    assert result["selected_action"] == action and result.get("proposal")
                    repaired = request(args.url, "apply", {"id": result["proposal"]["id"]})
                    case["repair"] = repaired
                    after = observe_words(repaired["after"], 0)
                    assert repaired["verified"] and after.transfers == 32 and after.consecutive
                else:
                    assert not result.get("proposal")
                case["passed"] = True
            except (AssertionError, KeyError, RuntimeError, OSError) as error:
                case["passed"] = False
                case["error"] = str(error) or "Unexpected capture or action"
            print(f"{fixture}: {'PASS' if case['passed'] else 'FAIL'} {question}", flush=True)
            args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        request(args.url, "fixture", {"fixture": "backpressure"})
    if not all(case["passed"] for case in report["cases"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
