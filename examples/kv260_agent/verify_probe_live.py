# SPDX-License-Identifier: Apache-2.0
"""Live evaluation of Bonsai's multi-step, hardware ELA investigation."""

import argparse
import json
from pathlib import Path

from debug_dataset import FIXTURES, observe_words
from probe_investigation import PLANS
from verify_physical_live import request


CASES = (
    ("backpressure", "Take a live capture and trace why the receiver refuses some beats; leave the stream unchanged.",
     {"stall", "receiver_state"}, None),
    ("paced", "Take a capture and investigate why valid is intermittent even though ready is high.",
     {"idle", "source_state"}, None),
    ("paused", "The stream has frozen. Find the cause and explain how to get the data moving again.",
     {"stall", "receiver_state"}, None),
    ("paused", "Please fix the frozen stream and verify the recovery.",
     {"stall", "receiver_state"}, "resume_receiver"),
    ("stopped", "Please restart the stopped sender after investigating the signals.",
     {"idle", "source_state"}, "start_sender"),
    ("healthy", "Probe the endpoint phase and counters before examining the live handshake.",
     {"transfer", "state"}, None),
)


def verify_steps(result, expected, fixture):
    steps = result["investigation"]
    matched = [step for step in steps if step["matched"]]
    assert {step["choice"] for step in matched} >= expected, "Expected focused captures were absent"
    assert {step["bank"] for step in matched} == {0, 1}, "Both physical probe banks must be selected"
    assert 2 <= len(steps) <= 3 and len({step["choice"] for step in steps}) == len(steps)
    assert result["capture_source"] == "FCAPZ ELA/EIO"
    assert len([call for call in result["calls"] if call.get("purpose") == "Choose ELA probe and trigger"]) >= 2
    for step in matched:
        plan = PLANS[step["choice"]]
        assert (step["bank"], step["mask"], step["value"], step["pretrigger"]) == (
            plan.bank, plan.mask, plan.value, plan.pretrigger)
        assert len(step["words"]) == 32 and step["pretrigger"] + step["posttrigger"] + 1 == 32
        assert step["trigger_sample"] == step["words"][step["pretrigger"]]
        assert step["trigger_sample"] & step["mask"] == step["value"]
        if plan.bank == 1:
            assert all((word >> 8 & 0x3f) == FIXTURES[fixture] for word in step["words"])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default="http://127.0.0.1:17470")
    p.add_argument("--report", type=Path, required=True)
    args = p.parse_args()
    status = request(args.url, "status")
    assert status["hardware_capture"] and status["hardware_inference"] and status["agent_on_board"]
    assert status["autonomous_ela"] and status["probe_banks"] == 2 and not status["simulated"]
    report = {"status": status, "cases": []}
    try:
        for fixture, question, expected, action in CASES:
            case = {"fixture": fixture, "question": question, "expected_tools": sorted(expected),
                    "expected_repair": action}
            report["cases"].append(case)
            try:
                request(args.url, "fixture", {"fixture": fixture})
                result = request(args.url, "message", {"message": question})
                case["result"] = result
                verify_steps(result, expected, fixture)
                assert request(args.url, "status")["fixture"] == fixture
                if action:
                    assert result["selected_action"] == action and result.get("proposal")
                    repaired = request(args.url, "apply", {"id": result["proposal"]["id"]})
                    case["repair"] = repaired
                    after = observe_words(repaired["after"], 0)
                    assert repaired["verified"] and after.transfers == 32 and after.consecutive
                else:
                    assert not result.get("proposal")
                case["passed"] = True
            except (AssertionError, KeyError, OSError, RuntimeError) as error:
                case["passed"] = False
                case["error"] = str(error) or "Unexpected diagnosis or recovery"
            print(f"{fixture}: {'PASS' if case['passed'] else 'FAIL'}", flush=True)
            args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        request(args.url, "fixture", {"fixture": "backpressure"})
    if not all(case["passed"] for case in report["cases"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
