# SPDX-License-Identifier: Apache-2.0
"""Verify live self-investigation through the normal console entry point."""
import argparse
import json
from pathlib import Path
import urllib.request
import uuid
from accelerator_investigation import decode

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default="http://127.0.0.1:17470")
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    url = args.url.rstrip("/")
    with urllib.request.urlopen(url + "/api/status", timeout=10) as response:
        status = json.load(response)
    assert status["state"] == "ready" and status["hardware_inference"] and status["accelerator_debug"], status
    records = []
    for question, required, direction in (
        ("Investigate your DDR stalls and compare both AXI memory ports.", {0, 1}, "read"),
        ("Show the actual HP3 and HP1 AXI read burst transactions.", {0, 1}, "read"),
        ("Capture HP1 and HP3 AXI write transactions during your inference.", {2, 3}, "write"),
    ):
        request_id = uuid.uuid4().hex
        request = urllib.request.Request(url + "/api/message", data=json.dumps({"message": question}).encode(),
            headers={"Origin": url, "Content-Type": "application/json", "X-Request-Id": request_id})
        with urllib.request.urlopen(request, timeout=120) as response:
            events = [json.loads(line) for line in response]
        final = events[-1]
        records.append({"question": question, "events": events})
        args.out.write_text(json.dumps(records, indent=2))
        assert "result" in final, final
        result = final["result"]
        assert result["selected_action"] == "inspect_accelerator"
        matched = [c for c in result["accelerator_investigation"] if c["matched"]]
        assert {c["bank"] for c in matched} >= required, result["answer"]
        for c in matched:
            assert c["clock_mhz"] == 250 and len(c["words"]) == 64
            assert c["words"][c["pretrigger"]][0] & c["mask"] == c["value"]
            assert c["stats"] == decode(c["words"], c["bank"])
            assert c["stats"]["response_errors"] == 0
            w = c["workload"]
            assert w["counters"]["engine_cycles"] > 0 and w["counters"]["walks"] > 0
            assert w["status"] & 6 == 6 and w["total_ms"] > 0
        if direction == "read":
            assert any(c["stats"]["data_beats"] or c["stats"]["address_requests"] for c in matched)
        else:
            assert any(c["stats"]["address_requests"] for c in matched)
        with urllib.request.urlopen(url + "/api/result/" + request_id, timeout=10) as response:
            recovered = json.load(response)
        assert recovered.get("event") == final or recovered.get("result") == result, recovered
        print(question, result["answer"], flush=True)
    print("SELF_DEBUG_LIVE_PASS", flush=True)

if __name__ == "__main__":
    main()
