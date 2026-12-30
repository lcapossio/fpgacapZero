# SPDX-License-Identifier: Apache-2.0
"""Bonsai's bounded, evidence-conditioned ELA acquisition policy."""

from dataclasses import dataclass
import time

import numpy as np

from debug_train import residual_normalized, tokens


PROBE_BANKS = (
    {"bank": 0, "name": "AXI handshake and sequence",
     "signals": ("TVALID", "TREADY", "sequence")},
    {"bank": 1, "name": "Endpoint state and phase",
     "signals": ("TVALID", "TREADY", "transfer", "periodic_stall", "phase",
                 "receiver_paused", "source_stopped", "backpressure_enable", "pacing_level", "transfers")},
)


@dataclass(frozen=True)
class CapturePlan:
    bank: int
    mask: int
    value: int
    pretrigger: int
    label: str
    condition: str

    @property
    def probe(self):
        return PROBE_BANKS[self.bank]["name"]


PLANS = {
    "stall": CapturePlan(0, 3, 1, 8, "Capture a blocked beat", "TVALID=1, TREADY=0"),
    "idle": CapturePlan(0, 3, 2, 8, "Capture a source-idle cycle", "TVALID=0, TREADY=1"),
    "transfer": CapturePlan(0, 3, 3, 8, "Capture an accepted beat", "TVALID=1, TREADY=1"),
    "quiescent": CapturePlan(0, 3, 0, 8, "Capture both endpoints idle", "TVALID=0, TREADY=0"),
    "receiver_state": CapturePlan(1, 2, 0, 16, "Inspect receiver gating", "TREADY=0"),
    "source_state": CapturePlan(1, 1, 0, 16, "Inspect source gating", "TVALID=0"),
    "state": CapturePlan(1, 0, 0, 16, "Inspect endpoint phase and controls", "Any cycle"),
}
CHOICES = (*PLANS, "finish")


def evidence_counts(observation):
    return (observation.cycles, observation.valid, observation.ready, observation.transfers)


def probe_prompt(question, counts, history):
    n, valid, ready, transfers = counts
    previous = ", ".join(f"{step['choice']}:{'hit' if step['matched'] else 'timeout'}"
                         for step in history) or "none"
    return (f"FPGA ELA investigation. {n} cycles V={valid} R={ready} beats={transfers}. "
            f"Follow-up captures: {previous}.\nUser: {question}\nNext probe:")


def probe_features(residual, counts, history, scale):
    n, valid, ready, transfers = counts
    outcome = {step["choice"]: 1 if step["matched"] else -1 for step in history}
    typed = np.array([valid / n, ready / n, transfers / n,
                      (valid - transfers) / n, (ready - transfers) / n,
                      *[outcome.get(choice, 0) for choice in PLANS]], dtype=np.float32)
    return np.concatenate((residual_normalized(residual), scale * typed))


def allowed_choices(classes, history):
    used = {step["choice"] for step in history}
    matched_banks = {PLANS[step["choice"]].bank for step in history if step["matched"]}
    # After a successful capture, gather independent evidence from the other
    # physical probe bank before concluding. Unmatched triggers may be replaced
    # by a different condition or bank, within the acquisition budget.
    if len(matched_banks) < 2:
        allowed = np.array([name in PLANS and name not in used and PLANS[name].bank not in matched_banks
                            for name in classes])
        return allowed if allowed.any() else np.asarray(classes) == "finish"
    return np.array([name not in used for name in classes])


class ProbePolicy:
    def __init__(self, reader, weights, token_port):
        self.reader = reader
        self.token_port = token_port
        with np.load(weights) as model:
            self.weights = model["weights"]
            self.bias = model["bias"]
            self.classes = model["classes"]
            self.scale = float(model["scale"])
        if sorted(self.classes.tolist()) != sorted(CHOICES):
            raise ValueError("Probe policy has incompatible capture tools")

    def choose(self, question, counts, history):
        ids = tokens(self.token_port, probe_prompt(question, counts, history))
        if len(ids) > 128:
            raise ValueError("The investigation exceeds Bonsai's context budget")
        start = time.monotonic()
        residual = self.reader.read(ids)
        logits = self.weights @ probe_features(residual, counts, history, self.scale) + self.bias
        allowed = allowed_choices(self.classes, history)
        logits = np.where(allowed, logits, -np.inf)
        probabilities = np.exp(logits - logits.max())
        probabilities /= probabilities.sum()
        index = int(probabilities.argmax())
        choice = str(self.classes[index])
        elapsed = time.monotonic() - start
        return choice, {"purpose": "Choose ELA probe and trigger", "selected_tool": choice,
                        "prompt_tokens": len(ids), "session_ms": elapsed * 1000,
                        "prompt_tok_s": len(ids) / elapsed, "output_tokens": 1,
                        "generation_tok_s": 0, "confidence": float(probabilities[index])}


def summarize(words, plan):
    valid = sum(word & 1 for word in words)
    ready = sum(bool(word & 2) for word in words)
    beats = sum(word & 3 == 3 for word in words)
    summary = f"{valid}/{len(words)} valid, {ready}/{len(words)} ready, {beats} transfers."
    if plan.bank == 1:
        controls = {word >> 8 & 0x3f for word in words}
        if len(controls) != 1:
            raise RuntimeError("Endpoint configuration changed in the captured window")
        control = controls.pop()
        gates = sum(bool(word & 8) for word in words)
        summary += (f" Receiver paused={bool(control & 1)}, source stopped={bool(control & 2)},"
                    f" periodic gate active {gates}/{len(words)} cycles, source pacing={control >> 3}.")
    return summary
