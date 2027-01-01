# SPDX-License-Identifier: Apache-2.0
"""Checks for trace integrity and approval binding in the live agent."""

from __future__ import annotations

import json
from http.server import ThreadingHTTPServer
from threading import Thread
import time
from urllib.request import Request, urlopen

import pytest

from board_agent import CaptureTriggerTimeout
from debug_dataset import FIXTURES, Stream, propose
from debug_live import Demo, SimulationHandler
from physical_stream import PhysicalStream
from probe_investigation import CHOICES, PLANS, allowed_choices, summarize


@pytest.mark.parametrize(
    "fixture,expected",
    [
        ("healthy", "reply"),
        ("paused", "resume_receiver"),
        ("stopped", "start_sender"),
        ("both", "reply"),
        ("backpressure", "clear_backpressure"),
        ("paced", "unpace_sender"),
    ],
)
def test_handshake_and_proposal(fixture, expected):
    stream = Stream(FIXTURES[fixture], sequence=65520)
    words = stream.capture(32)
    obs = stream.observe(words)
    assert obs.transfers == sum(word & 3 == 3 for word in words)
    assert obs.stalled == sum(word & 3 == 1 for word in words)
    assert propose(obs) == expected
    if obs.transfers >= 2:
        assert obs.consecutive
    if fixture == "backpressure":
        assert (obs.valid, obs.ready, obs.transfers) == (32, 20, 20)


class MockPolicy:
    def __init__(self, actions):
        self.actions = iter(actions)

    def choose(self, *args, **kwargs):
        return next(self.actions), {"confidence": 1.0, "prompt_tok_s": 23.0}


class MockDemo(Demo):
    def generate(self, question, facts, calls, progress):
        return {"engine": "test model", "text": "A reply."}


def noop(*args, **kwargs):
    pass


def test_approval_exact_target_and_stale_rejection(tmp_path):
    demo = MockDemo(MockPolicy(["capture", "resume_receiver"]), 0, tmp_path / "audit.jsonl")
    demo.set_fixture("paused")
    result = demo.message("Fix the stream.", noop)
    assert demo.stream.control == 1
    proposal = result["proposal"]["id"]
    demo.set_fixture("stopped")
    with pytest.raises(ValueError):
        demo.approve(proposal, noop)
    assert demo.stream.control == 2
    demo.policy = MockPolicy(["capture", "start_sender"])
    result = demo.message("Fix the stream.", noop)
    done = demo.approve(result["proposal"]["id"], noop)
    assert demo.stream.control == 0 and done["verified"]
    assert (
        len([json.loads(row) for row in (tmp_path / "audit.jsonl").read_text().splitlines()]) == 3
    )


def test_read_only_guard(tmp_path):
    demo = MockDemo(MockPolicy(["capture", "resume_receiver"]), 0, tmp_path / "audit.jsonl")
    demo.set_fixture("paused")
    reply = demo.message("Diagnose without changing anything.", noop)
    assert "proposal" not in reply
    assert demo.stream.control == 1


def test_explicit_capture_overrides_history_route(tmp_path):
    demo = MockDemo(MockPolicy(["history", "reply"]), 0, tmp_path / "audit.jsonl")
    demo.set_fixture("healthy")
    result = demo.message("Please take a fresh capture without changing anything.", noop)
    assert len(result["before"]) == 32
    assert "32 of 32" in result["answer"]
    assert "proposal" not in result
    demo.policy = MockPolicy(["history"])
    previous = demo.message("Show the previous capture.", noop)
    assert previous["selected_action"] == "history"


class FakeCores:
    eio = object()

    def __init__(self):
        self.control = 4
        self.change_during_capture = False

    def read(self, mapping, offset):
        assert mapping is self.eio and offset == 0x100
        return self.control

    def inject(self, value):
        self.control = value

    def capture(self, cycles):
        words = Stream(self.control).capture(cycles)
        if self.change_during_capture:
            self.control = 2
        return words, self.control & 3


def test_physical_capture_uses_the_control_at_capture_time():
    stream = PhysicalStream.__new__(PhysicalStream)
    stream.cores = FakeCores()
    stream.last_control = None
    words = stream.capture(32)
    stream.control = 24
    observation = stream.observe(words)
    assert (observation.control, observation.valid, observation.ready, observation.transfers) == (4, 32, 20, 20)
    stream.cores.change_during_capture = True
    with pytest.raises(RuntimeError, match="changed during"):
        stream.capture(32)


def test_state_probe_decodes_actual_control_and_phase():
    plan = PLANS["receiver_state"]
    words = [(4 << 8) | ((phase % 16) << 4) | (9 if phase % 8 < 3 else 7)
             for phase in range(32)]
    summary = summarize(words, plan)
    assert "32/32 valid, 20/32 ready, 20 transfers" in summary
    assert "periodic gate active 12/32" in summary


def test_trigger_plan_uses_physical_bank_and_register_config():
    class Cores(FakeCores):
        def capture(self, cycles, **config):
            self.config = config
            return [0x409] * cycles, 0

    stream = PhysicalStream.__new__(PhysicalStream)
    stream.cores = Cores()
    stream.probe_banks = 2
    result = stream.capture_plan("receiver_state")
    assert stream.cores.config == {"bank": 1, "pretrigger": 16, "mask": 2, "value": 0}
    assert result["matched"] and result["bank"] == 1
    assert result["trigger_sample"] & result["mask"] == result["value"]
    assert stream.control == 4


def test_probe_policy_can_choose_new_triggers_and_requires_independent_bank():
    def allowed(history):
        return {choice for choice, enabled in zip(CHOICES, allowed_choices(CHOICES, history)) if enabled}

    assert "finish" not in allowed([])
    assert allowed([{"choice": "stall", "matched": True}]) == {"receiver_state", "source_state", "state"}
    assert "idle" in allowed([{"choice": "stall", "matched": False}])
    assert "stall" not in allowed([{"choice": "stall", "matched": False}])
    assert "finish" in allowed([{"choice": "stall", "matched": True},
                                {"choice": "receiver_state", "matched": True}])


def test_missed_trigger_is_reported_without_fabricating_samples():
    class Cores(FakeCores):
        def capture(self, cycles, **config):
            raise CaptureTriggerTimeout("no match")

    stream = PhysicalStream.__new__(PhysicalStream)
    stream.cores = Cores()
    stream.probe_banks = 2
    result = stream.capture_plan("idle")
    assert not result["matched"] and "words" not in result
    assert stream.control == 4


def test_browser_can_recover_completed_reply_and_pending_approval(tmp_path):
    demo = MockDemo(MockPolicy(["capture", "resume_receiver"]), 0, tmp_path / "audit.jsonl")
    demo.set_fixture("paused")
    with ThreadingHTTPServer(("127.0.0.1", 0), SimulationHandler) as server:
        server.demo = demo
        server.host = f"127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://{server.host}"
        try:
            req = Request(base + "/api/message", json.dumps({"message": "Fix the stream."}).encode(),
                          {"Origin": base, "Content-Type": "application/json", "X-Request-Id": "test-1"})
            with urlopen(req, timeout=5) as response:
                # Leave the response stream after the first progress update.
                assert json.loads(response.readline())["progress"]
            deadline = time.monotonic() + 5
            while True:
                with urlopen(base + "/api/result/test-1", timeout=5) as response:
                    if response.status == 200:
                        result = json.load(response)["result"]
                        break
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert result["proposal"]["id"] and demo.stream.control == 1
            with urlopen(base + "/api/status", timeout=5) as response:
                assert json.load(response)["proposal"]["id"] == result["proposal"]["id"]
            demo.pending = (*demo.pending[:-1], time.monotonic() - 1)
            with urlopen(base + "/api/status", timeout=5) as response:
                assert json.load(response)["proposal"] is None
        finally:
            server.shutdown()
            thread.join(timeout=5)

def test_endpoint_reply_guard():
    from debug_live import status_reply_conflicts

    healthy = "Control 0. Source stopped: False. Receiver paused: False."
    paused = "Control 1. Source stopped: False. Receiver paused: True."
    assert status_reply_conflicts(healthy, "Receiver is paused.")
    assert status_reply_conflicts(paused, "The receiver is running.")
    assert not status_reply_conflicts(paused, "The receiver is paused.")
    assert not status_reply_conflicts(healthy, "The sender is not stopped.")


def test_comparison_reuses_exact_acquisitions_and_rejects_fixture_changes():
    from comparison_session import SharedStream

    physical = PhysicalStream.__new__(PhysicalStream)
    physical.cores = FakeCores()
    physical.probe_banks = 2
    physical.last_control = None
    shared = SharedStream(physical)
    first = shared.capture(32)
    second = shared.capture(32)
    assert shared.acquired == 2
    shared.begin_agent()
    assert shared.capture(32) == first
    assert shared.capture(32) == second
    assert shared.reused == 2
    assert shared.observe(first).control == 4
    physical.control = 2
    with pytest.raises(RuntimeError, match="changed during"):
        shared.capture(32)

def test_grounded_reply_validates_measured_facts():
    from grounded_reply import evidence_kind, render

    status = "Control 1. Source stopped: False. Receiver paused: True."
    assert evidence_kind(status) == "status"
    answer, accepted = render(status, "status", "receiver")
    assert accepted and "receiver is paused" in answer.lower() and "sender is running" in answer
    facts = "Receiver backpressure is limiting throughput. 20 of 32 clocks transferred. TVALID 32/32; TREADY 20/32."
    assert render(facts, "diagnosis", "backpressure") == (
        "Receiver backpressure is limiting throughput; 20 of 32 clocks transferred.", True
    )
    assert render(facts, "diagnosis", "paced") == (facts, False)
    history = "Earlier capture: 32/32 accepted. Latest capture: 0/32 accepted. Throughput decreased."
    assert render(history, "history", "increased") == (history, False)
    assert "0/32" in render(history, "history", "decreased")[0]

def test_raw_reply_prompt_supplies_measurements_without_a_diagnostic_label():
    from raw_reply_prompt import measurements

    status="Control 1. Source stopped: False. Receiver paused: True."
    assert measurements(status)=="Endpoint controls: sender enabled; receiver paused."
    facts="Receiver backpressure is limiting throughput. 20 of 32 clocks transferred. TVALID 32/32; TREADY 20/32. ELA confirmed TREADY=0."
    raw=measurements(facts)
    assert "transfers 20/32" in raw and "TREADY high 20/32" in raw
    assert "limiting throughput" not in raw
    history="Earlier capture: 32/32 accepted. Latest capture: 0/32 accepted. Throughput decreased."
    assert measurements(history)=="Earlier capture: 32/32 accepted. Latest capture: 0/32 accepted."

def test_raw_reply_format_includes_measured_control_flags():
    from raw_reply_prompt import header, measurements

    facts="The source is pacing its output. 4 of 32 clocks transferred. TVALID 4/32; TREADY 32/32."
    raw=measurements(facts,control=56,format_version=2)
    assert "sender enabled" in raw and "receiver enabled" in raw
    assert "pacing 7" in raw and "transfers 4" in raw
    assert "pacing its output" not in raw and header(facts,2)=="Diagnosis:"
