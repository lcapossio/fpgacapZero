# SPDX-License-Identifier: Apache-2.0
"""CPU-only lexical and measured-evidence policy. Runtime requires only NumPy."""
import re
from collections import Counter
import time

import numpy as np

from debug_dataset import ACTIONS, policy_prompt
from debug_train import INTENTS, ROUTES, typed_observation
from probe_investigation import allowed_choices, probe_features
from accelerator_investigation import counter_allowed, counter_features

ENGINE = "CPU-only · Cortex-A53"


class Lexical:
    def __init__(self, model, name):
        self.indices = {word: i for i, word in enumerate(model[name + "_vocab"])}
        self.idf = model[name + "_idf"]
        self.char = name.endswith("char")

    def transform(self, text):
        text = text.lower()
        if self.char:
            text = re.sub(r"\s\s+", " ", text)
            grams = (text[i:i+n] for n in range(2, 6) for i in range(len(text)-n+1))
        else:
            words = re.findall(r"(?u)\b\w\w+\b", text)
            grams = iter(words + [" ".join(words[i:i+2]) for i in range(len(words)-1)])
        counts = Counter(g for g in grams if g in self.indices)
        vector = np.zeros(len(self.indices), dtype=np.float64)
        for gram, count in counts.items():
            index = self.indices[gram]
            vector[index] = (1 + np.log(count)) * self.idf[index]
        norm = np.linalg.norm(vector)
        return vector / norm if norm else vector


class CpuPolicy:
    def __init__(self, model):
        self.model = model
        self.word = Lexical(model, "general_word")
        self.char = Lexical(model, "general_char")
        self.question = None
        self.intent = None

    def choose(self, question, facts="", saved=False, stale=False):
        start = time.monotonic()
        lexical = np.concatenate((self.word.transform(question), self.char.transform(question)))
        if not facts:
            self.intent, confidence = predict(self.model, "intent", lexical)
            self.question = question
            action = ROUTES[INTENTS[int(self.intent)]]
        else:
            if question != self.question:
                raise RuntimeError("Observation follows a different request")
            prompt = policy_prompt(question, facts, stale=stale, saved=saved)
            features = np.concatenate((15 * typed_observation(prompt),
                                       15 * np.eye(len(INTENTS))[int(self.intent)], lexical))
            selected, confidence = predict(self.model, "action", features)
            action = ACTIONS[int(selected)]
        return action, call(start, "Choose tool", action, confidence, INTENTS[int(self.intent)])


def predict(model, name, features, allowed=None):
    scores = model[name + "_weights"] @ features + model[name + "_bias"]
    if allowed is not None:
        scores = np.where(allowed, scores, -np.inf)
    probabilities = np.exp(scores - scores.max())
    probabilities /= probabilities.sum()
    index = int(scores.argmax())
    return model[name + "_classes"][index], float(probabilities[index])


def call(start, purpose, selected, confidence, intent=None):
    result = {"engine": ENGINE, "purpose": purpose, "selected_tool": str(selected),
              "session_ms": (time.monotonic() - start) * 1000, "prompt_tokens": 0,
              "output_tokens": 0, "prompt_tok_s": 0, "generation_tok_s": 0,
              "confidence": confidence}
    if intent is not None:
        result["intent"] = intent
    return result


class CpuProbePolicy:
    def __init__(self, model, counter=False):
        self.model = model
        self.counter = counter
        self.name = "counter" if counter else "probe"
        self.lexical = Lexical(model, self.name + "_char")

    def choose(self, question, counts_or_history, history_or_snapshot):
        start = time.monotonic()
        zero = np.zeros(2048, dtype=np.float32)
        scale = float(self.model[self.name + "_scale"])
        classes = self.model[self.name + "_classes"]
        if self.counter:
            history, snapshot = counts_or_history, history_or_snapshot
            numeric = counter_features(zero, history, snapshot, scale)[2048:]
            allowed = counter_allowed(classes, question, history, snapshot)
            purpose = "Choose AXI probe from full-inference counters"
        else:
            counts, history = counts_or_history, history_or_snapshot
            numeric = probe_features(zero, counts, history, scale)[2048:]
            allowed = allowed_choices(classes, history)
            purpose = "Choose ELA probe and trigger"
        features = np.concatenate((numeric, self.lexical.transform(question) *
                                   float(self.model[self.name + "_text_scale"])))
        selected, confidence = predict(self.model, self.name, features, allowed)
        return str(selected), call(start, purpose, selected, confidence)


def load(path):
    with np.load(path, allow_pickle=False) as archive:
        return {name: archive[name] for name in archive.files}
