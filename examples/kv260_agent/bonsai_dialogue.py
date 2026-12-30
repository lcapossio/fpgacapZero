# SPDX-License-Identifier: Apache-2.0
"""Shared Bonsai dialogue prompts and board token-generation client."""

from contextlib import closing
from pathlib import Path
import socket
import time


TOOLS = dict(R="reply", K="capture", W="capture32", E="diagnose", S="status", H="history",
             Y="repair", P="pause", T="stop", J="both", G="reset")
PLAN = ("KV260 debug operator. Choose one next step. R reply, K capture 16 cycles, W capture 32, "
        "E diagnose, S live status, H earlier captures, Y propose repair, P pause test receiver, "
        "T stop test sender, J both test faults, G reset test fixture. Respect read-only requests. "
        "After tools return, reply or take another requested step.")
ANSWER = ("KV260 debug assistant. Answer the operator in one or two sentences from the board observations. "
          "If nothing was measured, explain general concepts or ask a clarifying question. Do not invent observations.")
CASUAL = ("Friendly conversation with Bonsai. Answer naturally in one or two sentences. "
          "Use the preceding conversation and never invent board activity.")
CHANNELS = {"L": "chat", "Z": "board"}
EOS = 2


def prompt(question, history=(), observations=(), *, answer=False, casual=False):
    clean = lambda text: " ".join(text.split())
    lines = [CASUAL if casual else ANSWER if answer else PLAN]
    for user, assistant in history[-2:]:
        lines.extend(("Earlier operator: " + clean(user)[:220], "Earlier assistant: " + clean(assistant)[:300]))
    lines.append("Operator: " + clean(question)[:500])
    lines.extend("Board: " + clean(text)[:380] for text in observations[-2:])
    return "\n".join(lines) + ("\nAssistant:" if answer else "\nNext:")


def channel_prompt(question):
    text = " ".join(question.split())[:500]
    return ("Choose the kind of turn. L casual conversation or social question. "
            "Z board question, task, or hardware-related follow-up.\nOperator: " + text + "\nChannel:")


def option_tokens(tokenizer, choices=TOOLS):
    options = {}
    for code, name in choices.items():
        tokens = tokenizer.encode(code)
        if len(tokens) != 1 or tokenizer.decode_bytes(tokens).strip() != code.encode():
            raise ValueError(f"Bonsai cannot encode tool code {code} as a single token")
        options[tokens[0]] = name
    return options


class Model:
    def __init__(self, stage, sock):
        from tok import Tokenizer

        self.sock = sock
        self.tokenizer = Tokenizer(Path(stage) / "tokenizer.json")
        self.tools = option_tokens(self.tokenizer)
        self.channels = option_tokens(self.tokenizer, CHANNELS)
        self.answers = tuple(int(word) for word in (Path(stage) / "dialogue_tokens.txt").read_text().split())

    def channel(self, question):
        reply, call = self.generate(channel_prompt(question), self.channels, False)
        return self.channels[reply[0]], call

    def ask(self, question, history, observations, *, answer=False, casual=False, excluded=()):
        allowed = self.answers if answer else {token for token, name in self.tools.items() if name not in excluded}
        reply, call = self.generate(prompt(question, history, observations, answer=answer, casual=casual), allowed, answer)
        if answer:
            text = self.tokenizer.decode_bytes(reply).decode("utf-8", errors="replace")
            return text.strip(), call
        return self.tools[reply[0]], call

    def generate(self, text, allowed, answer):
        from bonsai_tools import Server
        import fcntl

        ids = self.tokenizer.encode(text)
        limit = 45 if answer else 1
        with open("/run/lock/fcapz-agent-demo.lock", "a") as lock, socket.socket(socket.AF_UNIX) as connection:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            connection.settimeout(30)
            connection.connect(str(self.sock))
            server = Server(sock=connection)
            with closing(server.f):
                info = server.info()
                if len(ids) + limit > info["ctx"]:
                    raise RuntimeError("The conversation exceeded the Bonsai context.")
                mask = [0] * ((info["voc"] + 31) // 32)
                for token in allowed:
                    mask[token // 32] |= 1 << (token % 32)
                bitmap = " ".join(f"{word:x}" for word in mask)
                feed, position, reply = ids, 0, []
                start = time.monotonic()
                try:
                    for index in range(limit):
                        # The board accepts one output token per armed masked session.
                        server.mask(bitmap)
                        token, position, _, latency = server.step(position, feed)
                        if index == 0:
                            first = latency
                            first_at = time.monotonic()
                        if token not in allowed:
                            raise RuntimeError("Bonsai returned a token outside the active mask.")
                        if answer and token == EOS:
                            break
                        reply.append(token)
                        feed = [token]
                    end = time.monotonic()
                finally:
                    server.unmask()

        call = {"engine": "Bonsai", "prompt_tokens": len(ids), "session_ms": (end - start) * 1000,
                "output_tokens": len(reply),
                "prompt_tok_s": len(ids) * 1000 / first if first > 0 else 0,
                "generation_tok_s": (len(reply) - 1) / (end - first_at) if len(reply) > 1 else 0}
        return reply, call
