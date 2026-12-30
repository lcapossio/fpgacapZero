# SPDX-License-Identifier: Apache-2.0
"""Exercise the physical full-inference investigation through the chat API."""
import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from accelerator_investigation import decode_counter_snapshot, bandwidth, COUNTER_PLANS


def verified_snapshot(snapshot):
    decoded = decode_counter_snapshot(snapshot["words"])
    assert all(decoded[key] == snapshot[key] for key in decoded)
    assert all(not p["response_error"] and p["read_beats"] > 0 for p in decoded["ports"].values())
    return decoded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:17470")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with urlopen(args.url + "/api/status", timeout=10) as response:
        status = json.load(response)
    assert all(status[key] for key in ("hardware_inference", "agent_on_board", "hardware_capture", "accelerator_counters"))
    records = []
    for question in ("Investigate your DDR bottleneck over a complete inference.",
                     "Compare HP3 and HP1 read transactions in your inference."):
        request = Request(args.url + "/api/message", json.dumps({"message": question}).encode(),
                          {"Content-Type": "application/json", "Origin": args.url, "X-Request-Id": uuid4().hex})
        with urlopen(request, timeout=80) as response:
            for line in response:
                frame = json.loads(line)
                if "error" in frame:
                    raise RuntimeError(frame["error"])
                if "result" in frame:
                    result = frame["result"]
                    break
            else:
                raise RuntimeError("Chat request returned no completed result")
        baseline = result["full_inference"]
        verified_snapshot(baseline)
        workload = baseline["workload"]
        assert workload["prompt_tokens"] == 64 and workload["requested_decode_tokens"] == 12
        assert len(workload["tokens"]) > 0
        assert 0 <= baseline["cycles"]-2*workload["counters"]["engine_cycles"] <= 4096
        history = result["accelerator_investigation"]
        assert len(history) >= 2
        assert {h["choice"][:3] for h in history if h["matched"]} == {"hp1", "hp3"}
        for capture in history:
            verified_snapshot(capture["full_session"])
            assert capture["workload"]["tokens"] == workload["tokens"]
            for port in ("HP1", "HP3"):
                for metric in ("read_requests", "read_beats", "write_requests", "write_beats"):
                    assert capture["full_session"]["ports"][port][metric] == baseline["ports"][port][metric]
            if capture["matched"]:
                plan = COUNTER_PLANS[capture["choice"]]
                assert capture["words"][capture["pretrigger"]][0] & plan.mask == plan.value
        records.append({"question": question, **result})
        args.out.write_text(json.dumps(records, indent=2), encoding="utf-8")
        print(question, result["answer"], [h["choice"] for h in history],
              [bandwidth(baseline, port, "read") for port in ("HP1", "HP3")], flush=True)
    print("COUNTER_LIVE_PASS", flush=True)


if __name__ == "__main__":
    main()
