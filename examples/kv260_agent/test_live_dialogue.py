# SPDX-License-Identifier: Apache-2.0
"""Exercise the live demo on a KV260 with independent conversation turns."""

import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:17462")
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--contrast-phrasing", action="store_true", help="exercise the contrastive holdout wording")
    mode.add_argument("--chat", action="store_true", help="exercise social turns followed by a live read")
    args = parser.parse_args()
    base = args.url.rstrip("/")
    transcript = []

    def request(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = Request(f"{base}/api/{path}", data, {"Content-Type": "application/json", "Origin": base})
        with urlopen(req, timeout=100) as response:
            if response.headers.get_content_type() != "application/x-ndjson":
                return json.load(response)
            activity = []
            for line in response:
                event = json.loads(line)
                if "activity" in event:
                    activity.append(event["activity"])
                if "result" in event:
                    result = event["result"]
                    transcript.append({"path": path, "message": (body or {}).get("message"),
                                       "activity": activity, "result": result})
                    args.out.write_text(json.dumps(transcript, indent=2) + "\n", encoding="utf-8")
                    print(result["answer"], result.get("observations", []), flush=True)
                    return result
                if "error" in event:
                    raise RuntimeError(event["error"])
        raise RuntimeError("Browser API closed before sending a result")

    def say(text):
        print(f"Operator: {text}", flush=True)
        return request("message", {"message": text})

    assert request("status")["state"] == "ready"
    if args.chat:
        for question, expected in (
            ("hi", ("hi", "hello", "hey")),
            ("How are you doing today?", ("well", "how are you", "thanks for asking")),
            ("I appreciate your help.", ("welcome", "anytime", "glad", "if you need anything else")),
            ("Who am I chatting with?", ("assistant", "bonsai")),
            ("Bye for now.", ("bye", "see you", "take care")),
        ):
            reply = say(question)
            assert any(phrase in reply["answer"].lower() for phrase in expected), reply
            assert reply["reply_source"] == "bonsai" and not reply["observations"], reply
            assert not reply.get("proposal") and all("selected_tool" not in call for call in reply["calls"]), reply
            assert not transcript[-1]["activity"], transcript[-1]
        capture = say("Hi! Please record the full 32-cycle waveform for me.")
        assert len(capture.get("before", [])) == 32 and not capture.get("proposal"), capture
        count = sum(word & 3 == 3 for word in capture["before"])
        assert any(f"{count} {noun}" in capture["answer"] for noun in ("transfers", "beats")), capture
        assert any(step.get("outcome") == f"{count} transfers in 32 clock cycles."
                   for step in transcript[-1]["activity"]), transcript[-1]
        print("Bonsai social turns and a greeting followed by a board read passed.")
        return
    if not args.contrast_phrasing:
        explanation = say("In this stream, what do TVALID and TREADY tell you?")
        answer = explanation["answer"].lower()
        assert "valid" in answer and "ready" in answer and explanation.get("reply_source") == "bonsai", explanation
        assert not explanation.get("proposal"), explanation

    request("fixture", {"fixture": "paused"})
    if args.contrast_phrasing:
        capture = say("Acquire thirty two sample points from the live stream.")
        assert any("32 cycles" in fact for fact in capture["observations"]), capture
        diagnosis = say("Trace the freeze to its cause, but don't modify the setup.")
    else:
        diagnosis = say("First sample 32 clocks, then tell me why the data is stuck.")
        assert any("32 cycles" in fact for fact in diagnosis["observations"]), diagnosis
    assert any("receiver is paused" in fact for fact in diagnosis["observations"]), diagnosis
    assert any("Receiver paused." in step.get("outcome", "") and "0 transfers" in step["outcome"]
               for step in transcript[-1]["activity"]), transcript[-1]
    assert not diagnosis.get("proposal") and request("status")["fixture"] == "paused", diagnosis

    proposal = say("See whether you can get packets transferring again." if args.contrast_phrasing
                   else "Okay, can you get it flowing again?")
    assert proposal.get("proposal", {}).get("label") == "Approve repair", proposal
    assert any(step.get("outcome") == "Waiting for your approval."
               for step in transcript[-1]["activity"]), transcript[-1]
    assert request("status")["fixture"] == "paused", proposal
    approved = request("apply", {"id": proposal["proposal"]["id"]})
    assert any(step["actor"] == "You approved" and "from 0 of 16 to 16 of 16" in step.get("outcome", "")
               and "Sequence verified." in step["outcome"] for step in transcript[-1]["activity"]), transcript[-1]
    after = approved["after"]
    accepted = [(word >> 2) & 0xffff for word in after if word & 3 == 3]
    assert len(accepted) == 16 and all(((y - x) & 0xffff) == 1 for x, y in zip(accepted, accepted[1:]))
    assert request("status")["fixture"] == "healthy"
    try:
        request("apply", {"id": proposal["proposal"]["id"]})
    except RuntimeError as error:
        assert "expired" in str(error)
    else:
        raise AssertionError("The tool approval could be reused")

    request("fixture", {"fixture": "stopped"})
    read_only = say("I'd like a root-cause check with the controls left untouched." if args.contrast_phrasing
                    else "Tell me what broke. Please leave the hardware alone.")
    assert any("sender is stopped" in fact for fact in read_only["observations"]), read_only
    assert not read_only.get("proposal") and request("status")["fixture"] == "stopped", read_only
    request("fixture", {"fixture": "healthy"})
    print("Live capture, diagnosis, contextual repair, read-only request and approval replay all passed.")


if __name__ == "__main__":
    main()
