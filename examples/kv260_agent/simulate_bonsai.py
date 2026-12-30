# SPDX-License-Identifier: Apache-2.0
"""Run the tuned integer Bonsai and PrismML's ternary Bonsai against the same simulator."""

import codecs
import json
import re
import sys
from time import monotonic
from urllib.request import Request, urlopen

from bonsai_dialogue import CHANNELS, EOS, channel_prompt, option_tokens, prompt
from dialogue_harness import SOCIAL_ONLY


SMALL = "Bonsai 0.5B (tuned)"
LARGE = "Ternary Bonsai 1.7B"
ADAPTED = "Ternary Bonsai 1.7B (LoRA)"


class IntegerBonsai:
    def __init__(self, args):
        sys.path.insert(0, str(args.tagent.resolve()))
        import numpy as np
        import torch
        from bonsai import numerics, tgolden
        from cmdlm.runner import load

        torch.set_num_threads(args.cpu_threads)
        torch.set_num_interop_threads(1)
        base, self.tokenizer = load(str(args.base_05b))
        stage = args.checkpoint_05b
        expected = json.loads((stage / "stage/bonsai.json").read_text())["meta"]
        if base.meta["checkpoint_sha256"] != expected["checkpoint_sha256"]:
            raise ValueError("The 0.5B base does not match the tuned board checkpoint.")
        with np.load(stage / "bonsai_dialogue_delta.npz", allow_pickle=False) as delta:
            arrays = {**base.d, **delta}
        if args.int8_cpu:
            from bonsai_cpu import CpuBonsai

            self.model = CpuBonsai(base.meta, arrays)
        else:
            self.model = tgolden.TBonsai(base.meta, arrays)
        self.purpose = "Write reply · INT8 CPU" if args.int8_cpu else "Write reply"
        self.torch = torch
        self.integer = tgolden
        self.logit_fraction = numerics.LOGIT_FRAC
        self.answers = sorted(map(int, (stage / "dialogue_tokens.txt").read_text().split()))
        self.channels = option_tokens(self.tokenizer, CHANNELS)
        self.heads = {}
        for ids in (self.answers, sorted(self.channels)):
            self.heads[tuple(ids)] = tuple(self.model.t[key][ids] for key in ("head", "head_m", "head_s"))

    def generate(self, text, ids, limit, emit=None):
        torch, model = self.torch, self.model
        weights, multipliers, shifts = self.heads[tuple(ids)]
        tokens = self.tokenizer.encode(text)
        length = len(tokens)
        if length + limit > model.ctx:
            raise ValueError("The prompt exceeds the integer Bonsai context.")
        cache = model.new_cache(1, length + limit)
        feed = torch.tensor([tokens])
        position = torch.arange(length)[None, :]
        reply = []
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        start = monotonic()
        with torch.inference_mode():
            for index in range(limit):
                residual = model.forward(feed, position, cache)[0, -1:]
                act, _, _ = self.integer.norm_site(residual, model.t["g_final"], model.t["eps_int"])
                dot = self.integer.head_dot(act.codes, weights)
                logits = self.integer.rne_shift(dot * multipliers, shifts - self.logit_fraction)
                token = ids[int(logits.argmax())]
                if index == 0:
                    first = monotonic()
                if token == EOS:
                    break
                reply.append(token)
                if emit:
                    piece = decoder.decode(self.tokenizer.decode_bytes([token]))
                    if piece:
                        emit(piece)
                feed = torch.tensor([[token]])
                position = torch.tensor([[length + index]])
        if emit:
            remaining = decoder.decode(b"", final=True)
            if remaining:
                emit(remaining)
        end = monotonic()
        return reply, {"engine": SMALL, "purpose": self.purpose, "prompt_tokens": length,
                       "output_tokens": len(reply), "session_ms": (end - start) * 1000,
                       "prompt_tok_s": length / (first - start),
                       "generation_tok_s": (len(reply) - 1) / (end - first) if len(reply) > 1 else 0}

    def __call__(self, question, facts, history, events):
        casual = False
        if not facts:
            standalone = question.strip().rstrip(".!?, ")
            for pattern, social_prompt in SOCIAL_ONLY:
                if re.fullmatch(pattern, standalone, re.I):
                    question, casual = social_prompt, True
                    break
            else:
                channel, _ = self.generate(channel_prompt(question), sorted(self.channels), 1)
                casual = self.channels[channel[0]] == "chat"
        text = prompt(question, () if facts else history, (facts,) if facts else (),
                      answer=True, casual=casual)

        def emit(piece):
            events.put(("delta", {"engine": SMALL, "text": piece}))

        tokens, call = self.generate(text, self.answers, 45, emit)
        answer = self.tokenizer.decode_bytes(tokens).decode("utf-8", errors="replace").strip()
        if not answer:
            raise RuntimeError("The model produced an empty reply.")
        return {"engine": SMALL, "text": answer, "call": call}


class TernaryBonsai:
    def __init__(self, port, chat_messages, name=LARGE, adapter=False):
        self.name = name
        self.url = f"http://127.0.0.1:{port}"
        self.chat_messages = chat_messages
        with urlopen(self.url + "/v1/models", timeout=5) as response:
            if "bonsai-1.7b" not in {row["id"] for row in json.load(response)["data"]}:
                raise ValueError("llama.cpp is not serving the bonsai-1.7b model alias.")
        if adapter:
            with urlopen(self.url + "/lora-adapters", timeout=5) as response:
                if not any(row["scale"] == 1 for row in json.load(response)):
                    raise ValueError("The adapted llama.cpp server has no active LoRA adapter.")

    def __call__(self, question, facts, history, events):
        payload = {"model": "bonsai-1.7b", "messages": self.chat_messages(question, facts, history),
                   "stream": True, "temperature": 0, "max_tokens": 84,
                   "chat_template_kwargs": {"enable_thinking": False}}
        request = Request(self.url + "/v1/chat/completions", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
        start = monotonic()
        text, timing, finished = [], {}, False
        with urlopen(request, timeout=90) as response:
            for line in response:
                if not line.startswith(b"data: "):
                    continue
                data = line[6:].strip()
                if data == b"[DONE]":
                    finished = True
                    break
                result = json.loads(data)
                if "error" in result:
                    raise RuntimeError(result["error"])
                for choice in result.get("choices", []):
                    piece = choice.get("delta", {}).get("content") or ""
                    if piece:
                        text.append(piece)
                        events.put(("delta", {"engine": self.name, "text": piece}))
                timing = result.get("timings", timing)
        answer = "".join(text).strip()
        if not finished or not answer:
            raise RuntimeError("The llama.cpp stream closed without a complete reply.")
        return {"engine": self.name, "text": answer,
                "call": {"engine": self.name, "purpose": "Write reply",
                         "prompt_tokens": timing.get("prompt_n", 0),
                         "output_tokens": timing.get("predicted_n", 0),
                         "session_ms": (monotonic() - start) * 1000,
                         "prompt_tok_s": timing.get("prompt_per_second", 0),
                         "generation_tok_s": timing.get("predicted_per_second", 0)}}


def comparison_models(args, chat_messages):
    models = {SMALL: IntegerBonsai(args), LARGE: TernaryBonsai(args.llama_port, chat_messages)}
    if args.lora_port:
        models[ADAPTED] = TernaryBonsai(args.lora_port, chat_messages, ADAPTED, adapter=True)
    return models
