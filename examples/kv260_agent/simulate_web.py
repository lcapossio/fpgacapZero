# SPDX-License-Identifier: Apache-2.0
"""Run the board console against a simulated test stream and two local chat models."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from queue import Queue
import re
from secrets import token_urlsafe
from threading import Lock
from urllib.request import Request, urlopen

from dialogue_harness import READ_ONLY
from evidence import Evidence, verify_recovery
from web_demo import FAULTS, Handler


FIXTURES = {**FAULTS, "backpressure": "Periodic receiver backpressure enabled in the simulation."}
MODEL_NAMES = {"lfm-mock-230": "LFM2.5-230M", "lfm-mock-350": "LFM2.5-350M"}
SYSTEM = (
    "You are the conversational interface to an FPGA test stream simulator. Reply naturally, usually in two "
    "sentences. Respond to small talk normally. A separate harness reads measurements and controls the fixture. "
    "Use its observations to answer hardware questions. Never claim a measurement or completed change without "
    "evidence. If evidence is incomplete, say what is missing. A proposed change requires operator approval."
)
HISTORY = re.compile(
    r"\b(?:compare\b.*\b(?:captures|traces)|before and after|what changed|"
    r"(?:last|saved|previous|earlier) (?:capture|trace)|did (?:it|that|the (?:repair|change)) (?:help|work))\b", re.I
)
REPAIR = re.compile(r"\b(?:fix|repair|recover|restore|resume|restart|clear|what would you change|get .* flowing)\b", re.I)
INSPECT = re.compile(r"\b(?:capture|trace|sample|stall(?:ed|ing)?|backpressure|slow(?:down|er)?|diagnos\w*|"
                     r"receiver|sender|check (?:the )?(?:link|stream|board)|(?:link|stream) status|"
                     r"(?:stream|link) (?:looks|feels|is|seems)|what(?:'s| is) wrong)\b", re.I)
WINDOW = re.compile(r"\b(\d{1,3})[- ](?:cycles?|clocks?|samples?)\b", re.I)

REPAIRS = {
    "paused": ("Resume the simulated receiver", "resume_consumer"),
    "stopped": ("Restart the simulated sender", "start_source"),
    "backpressure": ("Disable periodic receiver backpressure", None),
}


class Stream:
    """Model the handshake, held TVALID, and sequence counter of stream_fixture.v."""

    def __init__(self):
        self.phase = self.sequence = 0
        self.valid = False
        self.set_fixture("backpressure")

    def set_fixture(self, fixture):
        self.fixture = fixture
        self.capture(32)  # Let the modeled stream settle after changing its controls.

    def capture(self, size):
        words = []
        for _ in range(size):
            ready = self.fixture not in ("paused", "both")
            ready = ready and not (self.fixture == "backpressure" and self.phase % 8 < 3)
            transfer = self.valid and ready
            words.append(self.sequence << 2 | int(ready) << 1 | int(self.valid))
            if transfer:
                self.sequence = (self.sequence + 1) & 0xffff
            if not self.valid or transfer:
                self.valid = self.fixture not in ("stopped", "both")
            self.phase = (self.phase + 1) % 16
        return words

    def evidence(self, words):
        status = int(self.fixture in ("paused", "both")) | (int(self.fixture in ("stopped", "both")) << 1)
        return Evidence.from_words(words, status)

    def actionable(self, evidence):
        if self.fixture == "backpressure":
            return evidence.stalled > 0 and evidence.valid == evidence.samples
        return self.fixture in REPAIRS and evidence.allows_write(REPAIRS[self.fixture][1])


def chat_messages(question, facts, history):
    messages = [{"role": "system", "content": SYSTEM}]
    if not facts:
        for user, assistant in history:
            messages.extend(({"role": "user", "content": user}, {"role": "assistant", "content": assistant}))
    messages.append({"role": "user", "content": with_evidence(question, facts)})
    return messages


def with_evidence(question, facts):
    return question + "\n\nSIMULATOR OBSERVATIONS\n" + facts if facts else question


def handshake_summary(trace):
    evidence = Evidence.from_words(trace, 0)
    if evidence.transfers == evidence.samples:
        finding = "The sender had data and the receiver was ready on every sampled clock."
    elif evidence.valid == evidence.ready == 0:
        finding = "The sender offered no data and the receiver never asserted ready."
    elif evidence.valid == 0:
        finding = "The sender offered no data."
    elif evidence.ready == 0:
        finding = "The receiver never asserted ready."
    elif evidence.valid == evidence.samples:
        finding = "The receiver held up transfers on clocks when it deasserted ready."
    elif evidence.ready == evidence.samples:
        finding = "The sender offered data on some clocks only. The receiver stayed ready."
    else:
        finding = "Both data availability and receiver readiness varied during the capture."
    return (
        f"{finding} {evidence.transfers} transfers in {evidence.samples} sampled clocks. "
        f"TVALID was high on {evidence.valid} of {evidence.samples} clocks. "
        f"TREADY was high on {evidence.ready} of {evidence.samples} clocks."
    )


def infer(url, model, question, facts, history, events):
    name = MODEL_NAMES[model]
    payload = {"model": model, "messages": chat_messages(question, facts, history),
               "stream": True, "keep_alive": "10m",
               "options": {"num_ctx": 2048, "num_thread": 4, "num_gpu": 0, "temperature": 0.25, "num_predict": 128}}
    request = Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    text = []
    with urlopen(request, timeout=60) as response:
        for line in response:
            result = json.loads(line)
            if result.get("error"):
                raise RuntimeError(result["error"])
            chunk = result.get("message", {}).get("content", "")
            if chunk:
                text.append(chunk)
                events.put(("delta", {"engine": name, "text": chunk}))
            if result.get("done"):
                answer = "".join(text).strip()
                if not answer:
                    raise RuntimeError("The model produced an empty reply")
                prompt = result.get("prompt_eval_count", 0)
                output = result.get("eval_count", 0)
                prefill_ns = result.get("prompt_eval_duration", 0)
                decode_ns = result.get("eval_duration", 0)
                return {"engine": name, "text": answer,
                        "call": {"engine": name, "purpose": "Write reply", "prompt_tokens": prompt,
                                 "output_tokens": output, "session_ms": result.get("total_duration", 0) / 1e6,
                                 "prompt_tok_s": prompt * 1e9 / prefill_ns if prefill_ns else 0,
                                 "generation_tok_s": output * 1e9 / decode_ns if decode_ns else 0}}
    raise RuntimeError("The inference stream closed early")


class Simulator:
    managed = True
    fixtures = FIXTURES

    def __init__(self, models):
        self.stream = Stream()
        self.operation_lock = Lock()
        self.pending = None
        self.traces = deque(maxlen=3)
        self.models = models
        self.histories = {name: deque(maxlen=4) for name in models}

    def status(self):
        return {"state": "ready", "fixture": self.stream.fixture, "managed": True, "simulated": True,
                "models": list(self.models)}

    def set_fixture(self, fixture):
        self.pending = None
        self.stream.set_fixture(fixture)
        return {"answer": FIXTURES[fixture], "fixture": fixture}

    def stored_captures(self):
        if not self.traces:
            return {"answer": "There are no saved captures in this session."}
        if len(self.traces) == 1:
            return {"answer": handshake_summary(self.traces[0]), "before": self.traces[0]}
        before, after = self.traces[-2], self.traces[-1]
        first, latest = (sum(word & 3 == 3 for word in trace) for trace in (before, after))
        answer = f"Earlier capture: {first} transfers in {len(before)} cycles. Latest capture: {latest} in {len(after)}."
        return {"answer": answer, "before": before, "after": after, "trace_labels": ["Earlier capture", "Latest capture"]}

    def turn(self, text, progress):
        if HISTORY.search(text):
            result = self.stored_captures()
            self.activity(progress, "Review saved captures", result["answer"])
            return result
        repair = REPAIR.search(text) and not READ_ONLY.search(text)
        if not repair and not INSPECT.search(text):
            return {}
        requested = WINDOW.search(text)
        size = int(requested[1]) if requested else 32
        if not 2 <= size <= 32:
            raise ValueError("The simulated capture supports 2–32 clock cycles.")
        trace = self.stream.capture(size)
        self.traces.append(trace)
        evidence = self.stream.evidence(trace)
        outcome = handshake_summary(trace)
        self.activity(progress, f"Capture {size} clock cycles", outcome)
        result = {"answer": outcome, "before": trace}
        if repair:
            if self.stream.actionable(evidence):
                action, _ = REPAIRS[self.stream.fixture]
                request_id = token_urlsafe(16)
                self.pending = (request_id, self.stream.fixture, size)
                result["proposal"] = {"id": request_id, "label": "Approve simulated repair"}
                result["answer"] += f" Proposed change: {action.lower()}. Waiting for approval."
                self.activity(progress, action, "Waiting for your approval.", step=1)
            else:
                result["answer"] += " The capture does not support a single repair."
        return result

    @staticmethod
    def activity(progress, action, outcome, step=0, actor="Simulator"):
        progress("Reading simulated evidence…", {"id": step, "actor": actor, "action": action, "outcome": outcome})

    def message(self, text, progress):
        self.pending = None
        return self.respond(text, self.turn(text, progress), progress)

    def approve(self, request_id, progress):
        if self.pending is None or request_id != self.pending[0]:
            raise ValueError("That proposal expired. Ask for a new repair proposal.")
        _, fixture, size = self.pending
        self.pending = None
        before = self.stream.capture(size)
        evidence = self.stream.evidence(before)
        if self.stream.fixture != fixture or not self.stream.actionable(evidence):
            raise ValueError("The latest simulated capture no longer supports that repair.")
        action, _ = REPAIRS[fixture]
        self.stream.set_fixture("healthy")
        after = self.stream.capture(size)
        accepted = self.stream.evidence(after).transfers
        self.traces.extend((before, after))
        result = {"before": before, "after": after}
        did_work = "Sequence verified." if verify_recovery(after, 0) else "Recovery unverified."
        result["answer"] = (
            f"{action} applied in the simulation. Before: {evidence.transfers} of {size} cycles transferred. "
            f"After: {accepted} of {size}. {did_work}"
        )
        self.activity(progress, action, result["answer"], actor="You approved")
        return self.respond("Did the approved repair work?", result, progress)

    def respond(self, text, result, progress):
        facts = result.get("answer")
        progress("Models are writing…")
        events = Queue()
        completed = {}
        with ThreadPoolExecutor(max_workers=len(self.models)) as pool:
            for name, generate in self.models.items():
                task = pool.submit(generate, text, facts, tuple(self.histories[name]), events)
                task.add_done_callback(lambda task, name=name: events.put(("done", (name, task))))
            while len(completed) < len(self.models):
                kind, event = events.get()
                if kind == "delta":
                    progress(reply=event)
                else:
                    name, task = event
                    try:
                        completed[name] = task.result()
                    except Exception as error:
                        print(f"{name}: {error}", flush=True)
                        completed[name] = {"engine": name, "text": "This local model could not finish its reply.",
                                           "error": True}
        replies, calls = [], []
        for name in self.models:
            reply = completed[name]
            call = reply.pop("call", None)
            if call:
                calls.append(call)
                self.histories[name].append((with_evidence(text, facts), reply["text"]))
            replies.append(reply)
        return {**result, "replies": replies, "calls": calls, "reply_source": "board" if facts else "harness",
                "fixture": self.stream.fixture}


class SimulationHandler(Handler):
    timeout = 15

    def do_POST(self):
        # Keep GETs responsive while a browser opens idle connections or requests a model reply.
        # Serialize operations that share the simulated fixture and conversation.
        with self.server.demo.operation_lock:
            super().do_POST()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=17463)
    parser.add_argument("--ollama-port", type=int, default=18543)
    parser.add_argument("--llama-port", type=int, help="compare the Bonsai models using this llama.cpp port")
    parser.add_argument("--lora-port", type=int, help="add the adapted 1.7B from this llama.cpp port")
    parser.add_argument("--tagent", type=Path, help="Tagent source directory for integer Bonsai inference")
    parser.add_argument("--base-05b", type=Path, help="base Bonsai integer export")
    parser.add_argument("--checkpoint-05b", type=Path, help="fine-tuned checkpoint directory")
    parser.add_argument("--cpu-threads", type=int, default=4)
    parser.add_argument("--int8-cpu", action="store_true", help="use INT8 CPU projections for the tuned 0.5B")
    args = parser.parse_args()
    if (args.int8_cpu or args.lora_port) and not args.llama_port:
        parser.error("--int8-cpu and --lora-port require the Bonsai comparison mode (--llama-port)")
    if args.llama_port:
        if not all((args.tagent, args.base_05b, args.checkpoint_05b)):
            parser.error("--llama-port requires --tagent, --base-05b, and --checkpoint-05b")
        from simulate_bonsai import comparison_models

        models = comparison_models(args, chat_messages)
    else:
        url = f"http://127.0.0.1:{args.ollama_port}/api/chat"
        models = {name: partial(infer, url, model) for model, name in MODEL_NAMES.items()}
    with ThreadingHTTPServer(("127.0.0.1", args.port), SimulationHandler) as server:
        server.demo = Simulator(models)
        server.host = f"127.0.0.1:{args.port}"
        print(f"Simulated board console is ready at http://{server.host}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
