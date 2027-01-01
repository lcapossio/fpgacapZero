# SPDX-License-Identifier: Apache-2.0
"""Two independent policies on one physical board; capture equality is explicit."""
from copy import deepcopy
from collections import Counter
from threading import Lock

import cpu_comparison as cpu
from debug_dataset import observe_words
from debug_live import Policy
from probe_investigation import ProbePolicy
from accelerator_investigation import CounterPolicy
from debug_fpga_live import BoardDemo


class SharedStream:
    def __init__(self, stream):
        self.stream = stream
        self.cache = {}
        self.reused = 0
        self.acquired = 0
        self.control_at_start = stream.control
        self.probe_banks = stream.probe_banks
        self.begin_agent()

    @property
    def control(self):
        value = self.stream.control
        if value != self.control_at_start:
            raise RuntimeError("Fixture changed during comparison")
        return value

    def begin_agent(self):
        self.occurrence = Counter()

    def sample(self, kind, argument, acquire):
        key = kind, argument, self.occurrence[kind, argument]
        self.occurrence[kind, argument] += 1
        _ = self.control
        if key in self.cache:
            self.reused += 1
        else:
            self.cache[key] = deepcopy(acquire(argument))
            self.acquired += 1
        _ = self.control
        return deepcopy(self.cache[key])

    def capture(self, cycles):
        return self.sample("raw", cycles, self.stream.capture)

    def observe(self, words):
        return observe_words(words, self.control)

    def capture_plan(self, choice):
        return self.sample("plan", choice, self.stream.capture_plan)


class CpuDemo(BoardDemo):
    decision_actor = "CPU"

    def generate(self, question, facts, calls, progress):
        text = facts or "I am the CPU-only policy. I can select debugging tools and report their measurements."
        reply = {"engine": cpu.ENGINE, "text": text}
        self.history.append((question, text))
        progress(reply=reply)
        return reply


class ComparisonSession:
    def __init__(self, main, policy, probe_policy, counter_policy, cpu_weights):
        board = main.board
        self.main = main
        self.lock = Lock()
        model = cpu.load(cpu_weights)
        self.bonsai = BoardDemo(board, Policy(board, policy, board.token_port),
                                main.audit.with_name("comparison-bonsai.jsonl"), stream=main.stream,
                                probe_policy=ProbePolicy(board, probe_policy, board.token_port),
                                accelerator_ela=main.accelerator_ela,
                                accelerator_policy=CounterPolicy(board, counter_policy, board.token_port))
        self.bonsai.explanation_policy = main.explanation_policy
        self.cpu = CpuDemo(board, cpu.CpuPolicy(model), main.audit.with_name("comparison-cpu.jsonl"),
                           stream=main.stream, probe_policy=cpu.CpuProbePolicy(model),
                           accelerator_ela=main.accelerator_ela,
                           accelerator_policy=cpu.CpuProbePolicy(model,counter=True))

    def run(self, question, progress):
        with self.lock:
            shared = SharedStream(self.main.stream)
            measurements = {}
            results = {}
            self.main.pending = None
            for name, demo in (("bonsai",self.bonsai),("cpu",self.cpu)):
                shared.begin_agent()
                demo.stream = shared
                demo.fixture = self.main.fixture
                demo.revision = self.main.revision
                demo.shared_measurements = measurements
                activities = []

                def report(update=None, step=None, *, reply=None, debug_event=None):
                    if step:
                        activities.append(step)
                    event = {"agent":name,"progress":update,"activity":step,
                             "model_reply":reply,"debug_event":debug_event}
                    progress(f"{name.upper()} · {update}" if update else None, comparison_event=event)

                try:
                    report("Starting independent policy")
                    result = demo.message(question, report)
                    if result.pop("proposal",None):
                        result["proposal_only"] = True
                    decisions = [call for call in result["calls"] if "selected_tool" in call]
                    result["decisions"] = decisions
                    result["decision_ms"] = sum(call["session_ms"] for call in decisions)
                    result["activities"] = activities
                    results[name] = result
                except (ValueError, RuntimeError, OSError) as error:
                    results[name] = {"error":str(error),"activities":activities}
                finally:
                    demo.pending = None
                    demo.stream = self.main.stream
                    demo.shared_measurements = None

            _ = shared.control
            return {"comparison":results, "fixture":self.main.fixture,
                    "shared_evidence":{"stream_captures_acquired":shared.acquired,
                                       "stream_captures_reused":shared.reused,
                                       "full_snapshot_shared":"baseline" in measurements and
                                       all(r.get("full_inference") for r in results.values()),
                                       "accelerator_captures_reused":sum(
                                           1 for r in results.values() for c in r.get("accelerator_investigation",[])
                                           if c.get("evidence_reused"))}}
