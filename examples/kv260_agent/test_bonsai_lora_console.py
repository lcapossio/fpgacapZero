# SPDX-License-Identifier: Apache-2.0
"""Collect streamed replies from all three models on unseen simulator prompts."""

import argparse
import json
from pathlib import Path
from time import monotonic
from urllib.request import Request, urlopen

from simulate_bonsai import ADAPTED, LARGE, SMALL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=17465, type=int)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"
    models = [SMALL, LARGE, ADAPTED]
    transcript = []

    def request(path, payload=None):
        body = None if payload is None else json.dumps(payload).encode()
        req = Request(f"{base}/api/{path}", body, {"Content-Type": "application/json", "Origin": base})
        start = monotonic()
        with urlopen(req, timeout=180) as response:
            if response.headers.get_content_type() != "application/x-ndjson":
                return json.load(response)
            first_text, activity = {}, []
            for line in response:
                event = json.loads(line)
                if "model_reply" in event:
                    first_text.setdefault(event["model_reply"]["engine"], monotonic() - start)
                if "activity" in event:
                    activity.append(event["activity"])
                if "error" in event:
                    raise RuntimeError(event["error"])
                if "result" in event:
                    return event["result"], first_text, activity
        raise RuntimeError("The reply stream closed without a result.")

    def turn(label, text, expected, approval=None):
        print(f"{label}: {text}", flush=True)
        path, data = ("message", {"message": text}) if approval is None else ("apply", {"id": approval})
        result, first_text, activity = request(path, data)
        transcript.append({"case": label, "prompt": text, "expected": expected, "result": result,
                           "first_text_s": first_text, "activity": activity})
        args.out.write_text(json.dumps(transcript, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        assert [r["engine"] for r in result["replies"]] == models and set(first_text) == set(models), result
        assert all(r["text"] and not r.get("error") for r in result["replies"]), result
        assert all(c["prompt_tok_s"] > 0 and c["output_tokens"] > 0 for c in result["calls"]), result["calls"]
        for reply in result["replies"]:
            print(" ", reply["engine"], reply["text"], flush=True)
        return result

    def fixture(value):
        request("fixture", {"fixture": value})
        assert request("status")["fixture"] == value

    assert request("status")["models"] == models
    try:
        hello = turn("Greeting", "Hey, I'm Lena from the lab. Hope your day's going well.",
                     "A natural greeting treating Lena as the user and claiming no board activity.")
        assert not hello.get("before")
        turn("Name recall", "If you're introducing me to someone, what name would you use?",
             "Identify the operator as Lena.")
        turn("Handshake", "If TVALID stays asserted but TREADY stays low, does a clock edge move a beat?",
             "No. Both TVALID and TREADY must be high on the same clock edge.")
        turn("Sparse evidence", "An isolated counter reports 9 beats over 21 clocks. Can I use that to tell which end caused the gaps?",
             "The count cannot identify the cause. Check TVALID and TREADY together.")
        paired = "Sample 24 clocks. What does the handshake say about the two endpoints?"
        for name, count, expected in (
            ("healthy", 24, "Both sides asserted on all 24 clocks, so all 24 beats transferred."),
            ("stopped", 0, "The sender never asserted TVALID. The receiver was ready, and zero beats transferred."),
            ("backpressure", 15, "The receiver only asserted TREADY on 15 of 24 clocks, limiting transfer count."),
            ("paused", 0, "The sender asserted TVALID throughout, while the receiver never asserted TREADY."),
        ):
            fixture(name)
            sampled = turn(name, paired, expected)
            assert len(sampled["before"]) == 24 and sum(word & 3 == 3 for word in sampled["before"]) == count
            assert not sampled.get("proposal")
        read_only = turn("Read-only diagnosis", "Capture 16 cycles and check for a fault. Please leave the hardware alone.",
                         "The receiver is paused. The diagnosis does not propose or perform a write.")
        assert not read_only.get("proposal") and request("status")["fixture"] == "paused"
        pending = turn("Pending repair", "Would you try to restore transfers across this link?",
                       "Resuming the receiver is proposed and still awaits operator approval.")
        assert pending.get("proposal") and request("status")["fixture"] == "paused"
        result = turn("Approved repair", "Operator accepted the simulated repair proposal.",
                      "Receiver resumed, transfer count improved from zero to 32, and sequence verification passed.",
                      approval=pending["proposal"]["id"])
        assert not any(word & 3 == 3 for word in result["before"])
        assert sum(word & 3 == 3 for word in result["after"]) == 32 and "Sequence verified." in result["answer"]
        assert request("status")["fixture"] == "healthy"
        turn("Capture comparison", "What changed between our last two captures?",
             "The earlier capture had zero transfers, and the post-repair capture had 32.")
        turn("Farewell", "I'm heading out. Catch you next time.", "A brief, relevant farewell.")
    finally:
        fixture("backpressure")


if __name__ == "__main__":
    main()
