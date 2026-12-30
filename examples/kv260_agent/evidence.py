# SPDX-License-Identifier: Apache-2.0
"""Shared capture summary and action contract for Bonsai and the board agent."""

from dataclasses import dataclass

ACTIONS = {
    "A": "resume_consumer",
    "B": "start_source",
    "C": "report_healthy",
    "D": "inspect_again",
}
PAUSED = 1
STOPPED = 2
DEFAULT_REQUEST = "The packet counter stopped. Diagnose the stream."

HEADER = """You debug a packet stream. Choose one next action.
A: Resume a paused consumer when valid beats are blocked and no transfer occurs.
B: Start a stopped source when the consumer is ready and the source sends nothing.
C: Report healthy when packets transfer and neither endpoint is stopped.
D: Inspect again when the evidence is incomplete or conflicting.
Use the capture and endpoint status. Reply with one letter."""


@dataclass(frozen=True)
class Evidence:
    samples: int
    valid: int
    ready: int
    transfers: int
    stalled: int
    paused: bool
    stopped: bool

    @classmethod
    def from_words(cls, words, status):
        return cls(
            samples=len(words),
            valid=sum(bool(w & 1) for w in words),
            ready=sum(bool(w & 2) for w in words),
            transfers=sum((w & 3) == 3 for w in words),
            stalled=sum((w & 3) == 1 for w in words),
            paused=bool(status & PAUSED),
            stopped=bool(status & STOPPED),
        )

    def prompt(self, request):
        return (
            f"{HEADER}\nRequest: {request}\n"
            f"Capture: {self.samples} cycles, {self.valid} valid, {self.ready} ready, "
            f"{self.transfers} transfers, {self.stalled} stalled.\n"
            f"Consumer paused: {'yes' if self.paused else 'no'}. "
            f"Source stopped: {'yes' if self.stopped else 'no'}.\nAction:"
        )

    def allows_write(self, action):
        if action == "resume_consumer":
            return self.paused and not self.stopped and self.stalled > 0 and self.transfers == 0
        if action == "start_source":
            return self.stopped and not self.paused and self.valid == 0 and self.ready > 0
        return False


def action_ids(tokenizer):
    """Constrain the hardware and golden model to the same four single tokens."""
    ids = {}
    for code, action in ACTIONS.items():
        encoded = tokenizer.encode(code)
        if len(encoded) != 1 or tokenizer.decode_bytes(encoded) != f" {code}".encode():
            raise ValueError(f"Expected one Bonsai token for {code}")
        ids[encoded[0]] = action
    return ids


def verify_recovery(words, status):
    """Require resumed handshakes and consecutive sequence numbers, including wrap."""
    accepted = [(word >> 2) & 0xffff for word in words if (word & 3) == 3]
    return (
        not (status & (PAUSED | STOPPED))
        and len(accepted) >= 2
        and all(((after - before) & 0xffff) == 1 for before, after in zip(accepted, accepted[1:]))
    )
