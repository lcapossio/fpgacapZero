# SPDX-License-Identifier: Apache-2.0
"""Learned Bonsai explanation selection over verified physical observations."""
import re
import time

import numpy as np

from debug_train import residual_normalized

STATUS = re.compile(r"Control (\d+)\. Source stopped: (True|False)\. Receiver paused: (True|False)\.")
HISTORY = re.compile(r"Earlier capture: (\d+)/(\d+) accepted\. Latest capture: (\d+)/(\d+) accepted\. Throughput (increased|decreased|stayed the same)\.")
CAUSES = {
    "healthy": ("The stream is healthy in this capture.", "Both endpoints are transferring normally"),
    "paused": ("The receiver is blocking the sender.", "The receiver is blocking the sender"),
    "stopped": ("The sender is offering no data.", "The sender is offering no data"),
    "both": ("Both endpoints are disabled.", "Both endpoints are disabled"),
    "backpressure": ("Receiver backpressure is limiting throughput.", "Receiver backpressure is limiting throughput"),
    "paced": ("The source is pacing its output.", "Source pacing is limiting throughput"),
}
DIAGNOSIS_COUNT = re.compile(r"(\d+) of (\d+) clocks transferred\.")


def evidence_kind(facts):
    if STATUS.fullmatch(facts):
        return "status"
    if HISTORY.fullmatch(facts):
        return "history"
    if any(facts.startswith(prefix) for prefix, _ in CAUSES.values()):
        return "diagnosis"
    return None


def features(residual, facts, kind, scale):
    typed = []
    if kind == "diagnosis":
        match = re.search(r"TVALID (\d+)/(\d+); TREADY (\d+)/(\d+)\.", facts)
        if not match:
            raise ValueError("Missing measured handshake counts")
        valid, v_cycles, ready, r_cycles = map(int, match.groups())
        if v_cycles != r_cycles or not v_cycles:
            raise ValueError("Inconsistent measurement cycles")
        count = DIAGNOSIS_COUNT.search(facts)
        accepted = int(count[1]) if count else min(valid,ready)
        typed = [valid/v_cycles, ready/v_cycles, accepted/v_cycles,
                 (valid-accepted)/v_cycles, (ready-accepted)/v_cycles]
    elif kind == "history":
        match = HISTORY.fullmatch(facts)
        earlier = int(match[1])/int(match[2])
        latest = int(match[3])/int(match[4])
        typed = [earlier, latest, latest-earlier]
    return np.concatenate((residual_normalized(residual), scale*np.asarray(typed,dtype=np.float32)))


def render(facts, kind, choice):
    """Return a verified selected explanation, or the original evidence on rejection."""
    if kind == "status":
        match = STATUS.fullmatch(facts)
        sender = "The sender is stopped" if match[2] == "True" else "The sender is running"
        receiver = "the receiver is paused" if match[3] == "True" else "the receiver is not paused"
        # The learned focus changes which endpoint leads the explanation;
        # both measured states remain available for ambiguous wording.
        if choice == "receiver":
            return f"{receiver.capitalize()}; {sender.lower()}.", True
        if choice in ("sender", "both"):
            return f"{sender}; {receiver}.", True
    elif kind == "history":
        match = HISTORY.fullmatch(facts)
        if choice == match[5]:
            return (f"Throughput {choice}: the earlier capture accepted {match[1]}/{match[2]} "
                    f"and the latest accepted {match[3]}/{match[4]}.", True)
    elif kind == "diagnosis":
        if choice in CAUSES and facts.startswith(CAUSES[choice][0]):
            cause = CAUSES[choice][1]
            count = DIAGNOSIS_COUNT.search(facts)
            return (f"{cause}; {count[1]} of {count[2]} clocks transferred." if count else cause + ".", True)
    return facts, False


class ExplanationPolicy:
    def __init__(self, board, weights):
        self.board = board
        with np.load(weights, allow_pickle=False) as archive:
            self.models = {name:archive[name] for name in archive.files}

    def choose(self, ids, facts):
        kind = evidence_kind(facts)
        if kind is None:
            return None
        start = time.monotonic()
        residual = self.board.read(ids)
        model = self.models
        vector = features(residual, facts, kind, float(model[kind+"_scale"]))
        scores = model[kind+"_weights"] @ vector + model[kind+"_bias"]
        probabilities = np.exp(scores-scores.max())
        probabilities /= probabilities.sum()
        i = int(scores.argmax())
        choice = str(model[kind+"_classes"][i])
        duration = time.monotonic()-start
        text, accepted = render(facts, kind, choice)
        return {"text":text,"choice":choice,"kind":kind,"accepted":accepted,
                "confidence":float(probabilities[i]), "purpose":"Select evidence-grounded explanation",
                "prompt_tokens":len(ids), "output_tokens":1, "session_ms":duration*1000,
                "prompt_tok_s":len(ids)/duration,"generation_tok_s":0}
