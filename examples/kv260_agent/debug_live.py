# SPDX-License-Identifier: Apache-2.0
"""Live, learned-policy debugging agent for a simulated FCAPZ stream."""

from __future__ import annotations

import argparse
from collections import deque
from http.server import ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
from secrets import choice, token_urlsafe
import subprocess
from threading import Lock
import time

import numpy as np

from debug_dataset import ACTIONS, FIXTURES, Stream, finding, policy_prompt, propose
from debug_train import (
    INTENTS,
    ROUTES,
    chat_prefix,
    policy_vector,
    post,
    residual_normalized,
    tokens,
)
from dialogue_harness import READ_ONLY
from web_demo import Handler

ENGINE = "Bonsai 1.7B"
LABELS = {
    "capture": "Capture live AXI signals",
    "recapture": "Refresh the capture",
    "status": "Read endpoint controls",
    "history": "Compare saved waveforms",
    "resume_receiver": "Resume the receiver",
    "start_sender": "Start the sender",
    "clear_backpressure": "Disable periodic receiver backpressure",
    "unpace_sender": "Remove source pacing",
    "reply": "Reply to the operator",
}
FIXTURE_NAMES = {
    "healthy": "Healthy stream",
    "paused": "Receiver paused",
    "stopped": "Sender stopped",
    "both": "Both endpoints disabled",
    "backpressure": "Periodic receiver backpressure",
    "paced": "Source pacing",
}
FRESH_CAPTURE = re.compile(
    r"^\s*(?:please |(?:can|could|would|will) you (?:please )?)?"
    r"(?:(?:take|make|record|collect|trigger|perform|run|grab) (?:a |another |one )?"
    r"(?:new |fresh |live )?capture\b|capture (?:the )?(?:current|live) (?:stream|signals)\b"
    r"|probe\b|(?:configure|program|arm) (?:the )?(?:ELA|trigger)\b)",
    re.I,
)


class ResidualReader:
    def __init__(self, executable, model, dll_dir, log, threads):
        env = os.environ.copy()
        env["PATH"] = str(dll_dir) + os.pathsep + env["PATH"]
        self.log = log.open("wb")
        self.process = subprocess.Popen(
            [str(executable), str(model), "-", "-", str(threads)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def read(self, ids):
        if self.process.poll() is not None:
            raise RuntimeError("The residual reader exited")
        line = " ".join(map(str, [len(ids) - 1, *ids])) + "\n"
        self.process.stdin.write(line.encode("ascii"))
        self.process.stdin.flush()
        data = self.process.stdout.read(2048 * 4)
        if len(data) != 2048 * 4:
            raise RuntimeError("Incomplete residual")
        result = np.frombuffer(data, dtype="<f4")
        if not np.isfinite(result).all():
            raise RuntimeError("Nonfinite residual")
        return result

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=15)
        self.process.stdout.close()
        self.log.close()


class Policy:
    def __init__(self, reader, weights, token_port):
        self.reader = reader
        self.port = token_port
        with np.load(weights) as model:
            self.model = {key: model[key] for key in model.files}
        self.intent = 0
        self.question = None

    @staticmethod
    def predict(model, key, features):
        logits = model[f"{key}_weights"] @ features + model[f"{key}_bias"]
        probs = np.exp(logits - logits.max())
        probs /= probs.sum()
        index = int(probs.argmax())
        return int(model[f"{key}_classes"][index]), float(probs[index])

    def choose(self, question, facts="", saved=False, stale=False):
        prompt = policy_prompt(question, facts, stale=stale, saved=saved)
        ids = tokens(self.port, prompt)
        if len(ids) > 128:
            raise ValueError(
                "That request exceeds the FPGA context budget. Try a shorter question."
            )
        start = time.monotonic()
        residual = self.reader.read(ids)
        if not facts:
            self.intent, confidence = self.predict(
                self.model, "intent", residual_normalized(residual)
            )
            self.question = question
            action = ROUTES[INTENTS[self.intent]]
        else:
            if self.question != question:
                raise RuntimeError("The observation must follow the same operator request")
            features = policy_vector(
                residual, prompt, self.intent, float(self.model["typed_scale"])
            )
            selected, confidence = self.predict(self.model, "action", features)
            action = ACTIONS[selected]
        seconds = time.monotonic() - start
        call = {
            "engine": ENGINE,
            "purpose": "Choose tool",
            "prompt_tokens": len(ids),
            "session_ms": seconds * 1000,
            "output_tokens": 1,
            "prompt_tok_s": len(ids) / seconds,
            "generation_tok_s": 0,
            "confidence": confidence,
            "intent": INTENTS[self.intent],
            "selected_tool": action,
        }
        return action, call


def status_reply_conflicts(facts, reply):
    state = re.fullmatch(r"Control \d+\. Source stopped: (True|False)\. Receiver paused: (True|False)\.", facts)
    if not state:
        return False
    claims = re.finditer(
        r"\b(source|sender|producer|receiver|consumer) (?:is|are) (not )?"
        r"(stopped|paused|disabled|running|enabled|active)\b", reply, re.I
    )
    for claim in claims:
        endpoint, negative, description = claim.groups()
        stopped = description.lower() in ("stopped", "paused", "disabled")
        if negative:
            stopped = not stopped
        index = 2 if endpoint.lower() in ("receiver", "consumer") else 1
        if stopped != (state[index] == "True"):
            return True
    return False


def decision_timing(call):
    if call.get("prompt_tok_s", 0):
        return f"{call['prompt_tok_s']:.1f} prefill tok/s"
    return f"{call.get('session_ms', 0):.1f} ms CPU"


class Demo:
    managed = True
    decision_actor = "Bonsai"
    simulated = True
    capture_source = "FCAPZ simulator"
    fixtures = {**FIXTURE_NAMES, "mystery": "Hidden fault"}

    def __init__(self, policy, reply_port, audit, stream=None):
        self.policy = policy
        self.port = reply_port
        self.audit = audit
        self.operation_lock = Lock()
        self.operation_phase = None
        self.operation_started = None
        self.completion_lock = Lock()
        self.completed_operations = deque(maxlen=8)
        self.stream = stream if stream is not None else Stream(FIXTURES["backpressure"])
        self.fixture = next((name for name, value in FIXTURES.items()
                             if value == self.stream.control), "mystery")
        self.revision = 0
        self.pending = None
        self.traces = deque(maxlen=8)
        self.history = deque(maxlen=2)

    def status(self):
        return {
            "state": "ready",
            "fixture": self.fixture,
            "managed": True,
            "simulated": self.simulated,
            "models": [ENGINE],
            "agent_mode": True,
            "fixtures": list(self.fixtures),
            "operation_busy": self.operation_lock.locked(),
            "operation_phase": self.operation_phase,
            "operation_seconds": round(time.monotonic()-self.operation_started, 1) if self.operation_started is not None else 0,
            "recoverable_operations": True,
            "proposal": self.proposal_status(),
        }

    def proposal_status(self):
        pending = self.pending
        if pending and pending[1] == self.revision:
            request_id, _, _, action, expiry = pending
            remaining = expiry - time.monotonic()
            if remaining > 0:
                return {"id": request_id, "label": LABELS[action], "expires_in": int(remaining) + 1}
        return None

    def remember_operation(self, request_id, event):
        with self.completion_lock:
            self.completed_operations.append((request_id, event))

    def completed_operation(self, request_id):
        with self.completion_lock:
            return next((event for key, event in reversed(self.completed_operations) if key == request_id), None)

    def set_fixture(self, fixture):
        self.stream.control = (
            choice([1, 2, 3, 4, 24]) if fixture == "mystery" else FIXTURES[fixture]
        )
        self.stream.capture(32)
        self.fixture = fixture
        self.revision += 1
        self.pending = None
        return {"answer": f"{self.capture_source}: {self.fixtures[fixture]}.", "fixture": fixture}

    def capture(self):
        words = self.stream.capture(32)
        observation = self.stream.observe(words)
        self.traces.append((self.revision, words, observation))
        return words, observation

    def investigate(self, question, observation, calls, progress, step):
        return [], step

    @staticmethod
    def activity(progress, step, actor, action, outcome):
        progress(
            "Agent is working…", {"id": step, "actor": actor, "action": action, "outcome": outcome}
        )

    def choose(self, question, facts, calls, progress, step, stale=False):
        progress(f"{self.decision_actor} is choosing the next tool…")
        action, call = self.policy.choose(question, facts, saved=bool(self.traces), stale=stale)
        calls.append(call)
        self.activity(
            progress,
            step,
            f"{self.decision_actor} chose",
            LABELS[action],
            f"Policy confidence {call['confidence']:.0%} · {decision_timing(call)}",
        )
        return action

    def complete(self, ids):
        return post(
            self.port,
            "completion",
            {
                "prompt": ids,
                "n_predict": min(48, 128 - len(ids)),
                "temperature": 0.0,
                "cache_prompt": True,
            },
        )

    def refine_evidence_reply(self, facts, ids, reply, calls, progress):
        return reply

    def generate(self, question, facts, calls, progress):
        # Ground diagnostic replies in the current measurements. Preserve recent
        # dialogue context for ordinary conversation when the token budget allows.
        prompt_question = question + (
            " Answer in one short sentence using only the measurements." if facts else ""
        )
        if getattr(self, "raw_vocab_tuned", False):
            from raw_reply_prompt import prefix
            ids = prefix(self.port, question, facts, tuple(self.history),
                         control=getattr(self, "reply_control", None),
                         format_version=getattr(self, "raw_reply_format", 1))
        else:
            ids = chat_prefix(self.port, prompt_question, facts, () if facts else tuple(self.history))
            if len(ids) + 32 > 128:
                ids = chat_prefix(self.port, prompt_question, facts)
            if len(ids) + 24 > 128:
                ids = chat_prefix(self.port, question, facts)
            if len(ids) + 24 > 128 and " ELA confirmed " in facts:
                facts = facts.split(" ELA confirmed ", 1)[0]
                ids = chat_prefix(self.port, question, facts)
            if len(ids) + 16 > 128:
                raise ValueError("The question and evidence exceed the FPGA context budget.")
        progress("Bonsai is explaining the result…")
        start = time.monotonic()
        result = self.complete(ids)
        seconds = time.monotonic() - start
        timings = result.get("timings", {})
        text = result.get("content", "").strip()
        call = {
            "engine": ENGINE,
            "purpose": "Write reply",
            "prompt_tokens": len(ids),
            "session_ms": seconds * 1000,
            "output_tokens": timings.get("predicted_n", 0),
            "prompt_tok_s": timings.get("prompt_per_second", 0),
            "generation_tok_s": timings.get("predicted_per_second", 0),
        }
        calls.append(call)
        reply = {"engine": ENGINE, "text": text}
        measured = set(re.findall(r"\b\d+/\d+\b", facts))
        claimed = set(re.findall(r"\b\d+/\d+\b", text))
        if facts and claimed - measured:
            reply["warning"] = (
                "The generated counts disagree with the measurements. Use the captured evidence."
            )
        elif status_reply_conflicts(facts, text):
            reply["warning"] = "Bonsai's statement conflicts with the measured endpoint controls. Use the board evidence."
        elif (
            facts.startswith("Earlier capture:")
            and len(measured) > 1
            and re.search(r"\b(both|each) captures?\b", text, re.I)
        ):
            reply["warning"] = (
                "The captures had different transfer counts. Use the measured comparison."
            )
        elif "Awaiting approval" in facts and re.search(
            r"\b(?:pacing|backpressure|repair|sender|receiver) (?:is|was|has been) (?:disabled|removed|cleared|completed|applied|started|enabled|resumed|verified)\b",
            text,
            re.I,
        ):
            reply["warning"] = "The change is a proposal. No settings have been changed."
        elif "TVALID" in facts and re.search(
            r"\b(?:clock contention|clock mismatch|timing mismatch|resource contention)\b",
            text,
            re.I,
        ):
            reply["warning"] = "Clock and resource contention were not measured in this capture."
        elif result.get("stopped_limit") and not text.endswith((".", "!", "?")):
            reply["warning"] = "Bonsai reached its response token limit."
        reply = self.refine_evidence_reply(facts, ids, reply, calls, progress)
        progress(reply=reply)
        self.history.append((question, facts if reply.get("warning") and facts else text))
        return reply

    def finish(self, question, facts, calls, progress, result):
        reply = self.generate(question, facts, calls, progress)
        result.update(
            answer=facts, calls=calls, replies=[reply], fixture=self.fixture, reply_source="board",
            capture_source=self.capture_source,
        )
        with self.audit.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"question": question, "fixture": self.fixture, **result}) + "\n"
            )
        return result

    def message(self, question, progress):
        self.pending = None
        self.reply_control = None
        result, calls = {}, []
        facts = ""
        # A learned policy makes the first decision. The evidence guard constrains changes.
        action = self.choose(question, facts, calls, progress, 0)
        result["initial_route_source"] = "learned policy"
        if action in ("history", "status", "reply") and FRESH_CAPTURE.search(question):
            self.activity(progress, 0, "Harness", "Capture live AXI signals",
                          "The operator explicitly requested a new capture.")
            action = "capture"
            result["initial_route_source"] = "explicit capture guard"
        result["initial_action"] = action
        obs = None
        step = 1
        if action in ("capture", "recapture"):
            words, obs = self.capture()
            facts = obs.brief()
            result["before"] = words
            self.activity(progress, 0, self.capture_source, LABELS[action], facts)
            investigation, step = self.investigate(question, obs, calls, progress, step)
            if investigation:
                result["investigation"] = investigation
                result["observations"] = [f"{item['probe']}: {item['trigger']}. {item['summary']}"
                                          for item in investigation]
            action = self.choose(question, facts, calls, progress, step)
            step += 1
            if action == "recapture":
                words, obs = self.capture()
                facts = obs.brief()
                result["before"] = words
                self.activity(progress, step, self.capture_source, "Refresh capture", facts)
                step += 1
                action = self.choose(question, facts, calls, progress, step)
                step += 1
        elif action == "status":
            control = self.stream.control
            facts = f"Control {control}. Source stopped: {bool(control & 2)}. Receiver paused: {bool(control & 1)}."
            self.activity(progress, 0, self.capture_source, LABELS[action], facts)
        elif action == "history":
            if self.traces:
                _, words, latest = self.traces[-1]
                result["before"] = words
                facts = f"Last capture: {latest.transfers}/{latest.cycles} accepted."
                if len(self.traces) > 1:
                    _, before, prior = self.traces[-2]
                    result.update(
                        before=before,
                        after=words,
                        trace_labels=["Earlier capture", "Latest capture"],
                    )
                    prior_rate = prior.transfers / prior.cycles
                    latest_rate = latest.transfers / latest.cycles
                    trend = (
                        "increased"
                        if latest_rate > prior_rate
                        else "decreased"
                        if latest_rate < prior_rate
                        else "stayed the same"
                    )
                    facts = f"Earlier capture: {prior.transfers}/{prior.cycles} accepted. Latest capture: {latest.transfers}/{latest.cycles} accepted. Throughput {trend}."
            else:
                facts = "No saved captures yet."
            self.activity(progress, 0, self.capture_source, LABELS[action], facts)
        if obs is not None:
            self.reply_control = obs.control
            # Interpret handshake counts independently of text generation.
            facts = (
                f"{finding(obs)} TVALID {obs.valid}/{obs.cycles}; TREADY {obs.ready}/{obs.cycles}."
            )
        if action in ("resume_receiver", "start_sender", "clear_backpressure", "unpace_sender"):
            if (obs is None or READ_ONLY.search(question) or propose(obs) != action
                    or self.stream.control != obs.control):
                facts += " No change authorized by the measurements."
                self.activity(progress, step, "Harness", "Reject unsupported change", facts)
                result["rejected_action"] = action
                action = "reply"
            else:
                request_id = token_urlsafe(16)
                self.pending = (
                    request_id,
                    self.revision,
                    obs.control,
                    action,
                    time.monotonic() + 60,
                )
                result["proposal"] = self.proposal_status()
                facts += f" Proposed: {LABELS[action]}. Awaiting approval; no change made."
                self.activity(progress, step, "Harness", LABELS[action], "Waiting for your approval.")
        if result.get("investigation"):
            matched = [item["trigger"] for item in result["investigation"] if item["matched"]]
            if matched:
                facts += " ELA confirmed " + "; ".join(matched) + "."
        result["selected_action"] = action
        return self.finish(question, facts, calls, progress, result)

    def approve(self, request_id, progress):
        proposal = self.pending
        self.pending = None
        if not proposal or proposal[0] != request_id:
            raise ValueError("That proposal expired. Ask for a new investigation.")
        _, revision, control, action, expiry = proposal
        if revision != self.revision or control != self.stream.control or time.monotonic() > expiry:
            raise ValueError("The fixture changed; the approval is invalid.")
        before, obs = self.capture()
        if propose(obs) != action:
            raise ValueError("Fresh evidence does not support this exact change.")
        # Only the particular approved change is applied.
        masks = {
            "resume_receiver": 1,
            "start_sender": 2,
            "clear_backpressure": 4,
            "unpace_sender": 56,
        }
        if self.stream.control != control:
            raise ValueError("The fixture changed after capture; ask for a new investigation.")
        self.stream.control = control & ~masks[action]
        self.stream.capture(32)
        self.revision += 1
        self.fixture = next(
            (name for name, value in FIXTURES.items() if value == self.stream.control), "healthy"
        )
        after, checked = self.capture()
        verified = checked.consecutive and checked.transfers > obs.transfers
        facts = (
            f"Approved {LABELS[action]}. Before {obs.transfers}/32; after {checked.transfers}/32. "
            f"Ordered: {checked.consecutive}. Recovery {'verified' if verified else 'unverified'}."
        )
        self.activity(progress, 0, "You approved", LABELS[action], facts)
        return self.finish(
            "Did the approved repair work?",
            facts,
            [],
            progress,
            {"before": before, "after": after, "verified": verified, "selected_action": action},
        )


class SimulationHandler(Handler):
    def do_GET(self):
        prefix = "/api/result/"
        if not self.path.startswith(prefix):
            return super().do_GET()
        if self.headers.get("Host") != self.server.host:
            self.send(403, {"error": "Open the demo from its local address."})
            return
        request_id = self.path[len(prefix):]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
            self.send(400, {"error": "Invalid operation identifier."})
            return
        event = self.server.demo.completed_operation(request_id)
        self.send(200 if event else 202, event or {"state": "pending"})
        if event:
            print(f"FCAPZ_WEB_RECOVERY id={request_id}", flush=True)

    def do_POST(self):
        demo = self.server.demo
        if not demo.operation_lock.acquire(blocking=False):
            self.send(409, {"error":"Bonsai is already investigating. Wait for the current result."})
            return
        demo.operation_started = time.monotonic()
        demo.operation_phase = "Accepting request"
        try:
            super().do_POST()
        finally:
            demo.operation_phase = demo.operation_started = None
            demo.operation_lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--dll-dir", type=Path, required=True)
    parser.add_argument("--token-port", type=int, default=18567)
    parser.add_argument("--reply-port", type=int, default=18568)
    parser.add_argument("--port", type=int, default=17467)
    args = parser.parse_args()
    reader = ResidualReader(
        args.dll_dir / "debug_features.exe",
        args.model,
        args.dll_dir,
        args.out / "live-feature-reader.log",
        6,
    )
    policy = Policy(reader, args.policy or args.out / "policy-head.npz", args.token_port)
    try:
        with ThreadingHTTPServer(("127.0.0.1", args.port), SimulationHandler) as server:
            server.demo = Demo(policy, args.reply_port, args.out / "live-audit.jsonl")
            server.host = f"127.0.0.1:{args.port}"
            print(f"Live Bonsai diagnostic agent: http://{server.host}/", flush=True)
            server.serve_forever()
    finally:
        reader.close()


if __name__ == "__main__":
    main()
