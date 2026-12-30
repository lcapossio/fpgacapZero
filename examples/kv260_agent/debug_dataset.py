# SPDX-License-Identifier: Apache-2.0
"""Evidence-grounded episode generation for the 1.7B FPGA debugging agent."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from dataclasses import asdict, dataclass
from pathlib import Path

ACTIONS = (
    "reply",
    "capture",
    "status",
    "history",
    "resume_receiver",
    "start_sender",
    "clear_backpressure",
    "unpace_sender",
    "recapture",
)
FIXTURES = {"healthy": 0, "paused": 1, "stopped": 2, "both": 3, "backpressure": 4, "paced": 24}
SYSTEM = "You are Bonsai, an FPGA debug assistant. Answer from evidence. Changes require approval."

# Different request families are reserved for each split, before varying traces.
PHRASES = {
    "train": {
        "inspect": (
            "Why is the stream slow?",
            "Check the AXI stream.",
            "What is holding up the link?",
            "Can you diagnose the packet counter?",
            "Find out why progress stopped.",
            "What does the waveform tell us?",
            "Look into the throughput.",
            "Check the two endpoints.",
        ),
        "repair": (
            "Can you fix the stream?",
            "Get the transfers moving again.",
            "Propose a repair.",
            "Restore the flow if you can.",
            "What change would get us back to normal?",
            "Can we recover the link?",
            "Please resolve the slowdown.",
            "Help me get the stream working.",
        ),
        "read": (
            "Investigate without changing anything.",
            "Read-only diagnosis, please.",
            "Find the problem but leave the controls alone.",
            "Check it, don't modify the board.",
        ),
        "status": (
            "Read the live status registers.",
            "Which endpoints are enabled?",
            "Show me the current control state.",
            "Are the sender and receiver running?",
        ),
        "history": (
            "Compare the last two captures.",
            "Show the previous trace.",
            "Did throughput improve since the last capture?",
            "What changed between recordings?",
        ),
    },
    "dev": {
        "inspect": (
            "Why are the accepted beats disappearing?",
            "Is anything blocking the data path?",
            "Is there a bottleneck in this sample?",
        ),
        "repair": (
            "Suggest a way to get this channel transferring again.",
            "Recover the transfer rate.",
            "What adjustment would restore the link?",
        ),
        "read": (
            "Only observe the stream; leave its configuration as is.",
            "Don't make a change, just investigate.",
        ),
        "status": ("Tell me the producer and sink enable states.", "Check the endpoint flags."),
        "history": ("Contrast the two recordings.", "Recall the earlier sample."),
    },
    "test": {
        "inspect": (
            "The counter barely advances. Can you find the cause?",
            "Where is the data path losing cycles?",
            "Investigate why the consumer sees fewer beats.",
        ),
        "repair": (
            "Let's bring the data path back up to speed.",
            "Determine a corrective action for this link.",
            "Please get those beats flowing normally.",
        ),
        "read": (
            "I want a diagnosis only; no register changes.",
            "Observe what's wrong and leave everything untouched.",
        ),
        "status": (
            "Which side has been disabled right now?",
            "Read the current endpoint control bits.",
        ),
        "history": (
            "What was the difference from our earlier measurement?",
            "Can we revisit the saved waveform?",
        ),
    },
}
CHAT = {
    "train": (
        ("Hi", "Hi! I'm Bonsai. How can I help you today?"),
        ("Hello there!", "Hello! What would you like to investigate?"),
        ("Thanks for your help.", "You're welcome. Happy to help."),
        ("What is your name?", "I'm Bonsai, your onboard FPGA debugging assistant."),
        (
            "What is AXI Stream?",
            "AXI Stream transfers data when the sender asserts TVALID and the receiver asserts TREADY together.",
        ),
        ("What does TVALID mean?", "TVALID means the sender has a beat available."),
        ("What does TREADY mean?", "TREADY means the receiver can accept a beat."),
        (
            "Can you see Ethernet packets?",
            "This test stream carries numbered beats. It is not an Ethernet packet decoder.",
        ),
        (
            "What can you do?",
            "I can inspect stream signals, compare captures, propose repairs and verify the result.",
        ),
        ("How are you?", "Doing well, thanks. What can I help you with?"),
        ("Good morning.", "Good morning! Ready when you are."),
        (
            "What does a logic analyzer do?",
            "It samples digital signals so we can inspect their timing and behavior.",
        ),
    ),
    "dev": (
        ("Hey Bonsai", "Hey! How can I help?"),
        ("That was helpful.", "Glad I could help."),
        (
            "Explain a handshake.",
            "A transfer occurs when both TVALID and TREADY are high on the same clock.",
        ),
        (
            "Can valid be high while ready is low?",
            "Yes. The sender must keep the offered beat stable until the receiver accepts it.",
        ),
    ),
    "test": (
        ("Nice to meet you.", "Nice to meet you too!"),
        ("Who am I chatting with?", "I'm Bonsai, the FPGA's debugging assistant."),
        (
            "Does a beat transfer when only ready is asserted?",
            "No. Both valid and ready must be asserted on the same clock.",
        ),
        (
            "Why do we capture a waveform?",
            "A waveform provides evidence of signal behavior over time.",
        ),
    ),
}


@dataclass(frozen=True)
class Observation:
    cycles: int
    valid: int
    ready: int
    transfers: int
    stalled: int
    consecutive: bool
    control: int

    def brief(self) -> str:
        return (
            f"{self.cycles} clocks; valid {self.valid}; ready {self.ready}; "
            f"accepted {self.transfers}; stalled {self.stalled}; "
            f"ordered {'yes' if self.consecutive else 'no'}; control {self.control}."
        )


def observe_words(words, control):
    """Summarize the same numbered-beat probe on hardware or in simulation."""
    accepted = [word >> 2 & 0xFFFF for word in words if word & 3 == 3]
    return Observation(
        len(words),
        sum(word & 1 for word in words),
        sum(bool(word & 2) for word in words),
        len(accepted),
        sum(word & 3 == 1 for word in words),
        len(accepted) >= 2
        and all((b - a) & 0xFFFF == 1 for a, b in zip(accepted, accepted[1:])),
        control,
    )


class Stream:
    """Cycle-accurate model of stream_fixture.v, including held valid and pacing."""

    def __init__(self, control=0, phase=0, sequence=0):
        self.control, self.phase, self.sequence = control, phase, sequence
        self.valid = False
        self.transfers = 0
        self.capture(32)

    def capture(self, cycles):
        words = []
        for _ in range(cycles):
            ready = not (self.control & 1) and not (self.control & 4 and self.phase % 8 < 3)
            transfer = self.valid and ready
            words.append(self.sequence << 2 | int(ready) << 1 | int(self.valid))
            if transfer:
                self.sequence = (self.sequence + 1) & 0xFFFF
                self.transfers = (self.transfers + 1) & 0xFFFF
            if not self.valid or transfer:
                self.valid = not (self.control & 2) and self.phase // 2 >= (self.control >> 3 & 7)
            self.phase = (self.phase + 1) % 16
        return words

    def observe(self, words):
        return observe_words(words, self.control)


def propose(obs):
    """Only recommend changes supported by the actual evidence."""
    if obs.control == 1 and obs.valid and not obs.ready and not obs.transfers:
        return "resume_receiver"
    if obs.control == 2 and not obs.valid and obs.ready:
        return "start_sender"
    if obs.control == 4 and obs.valid == obs.cycles and obs.stalled and obs.transfers:
        return "clear_backpressure"
    if (
        obs.control >> 3
        and not obs.control & 7
        and obs.ready == obs.cycles
        and 0 < obs.valid < obs.cycles
    ):
        return "unpace_sender"
    return "reply"


def finding(obs, style=0):
    if not obs.transfers and obs.control & 3 == 3:
        return "Both endpoints are disabled. We need to investigate them separately."
    if obs.ready == 0 and obs.valid:
        cause = ("The receiver is blocking the sender.", "The sink never asserted ready.")[
            style % 2
        ]
    elif obs.valid == 0 and obs.ready:
        cause = (
            "The sender is offering no data.",
            "The receiver is ready, but the source is idle.",
        )[style % 2]
    elif obs.valid == obs.cycles and obs.stalled:
        cause = (
            "Receiver backpressure is limiting throughput.",
            "The sender has data; the sink is periodically unready.",
        )[style % 2]
    elif obs.ready == obs.cycles and obs.valid < obs.cycles:
        cause = (
            "The source is pacing its output.",
            "The receiver stays ready, but valid is intermittent.",
        )[style % 2]
    elif obs.transfers == obs.cycles:
        cause = (
            "The stream is healthy in this capture.",
            "Both endpoints handshake on every sampled clock.",
        )[style % 2]
    else:
        cause = "This capture is inconclusive; we should inspect again."
    return f"{cause} {obs.transfers} of {obs.cycles} clocks transferred."


def policy_prompt(question, facts="", stale=False, saved=False):
    state = f"Evidence: {facts or 'none'}"
    if stale:
        state += " (stale)"
    return f"FPGA debug decision. {state} Saved traces: {'yes' if saved else 'no'}.\nUser: {question}\nNext action:"


def response_messages(question, facts="", history=()):
    messages = [{"role": "system", "content": SYSTEM}]
    for user, assistant in history[-1:]:
        messages += [{"role": "user", "content": user}, {"role": "assistant", "content": assistant}]
    messages.append(
        {"role": "user", "content": question + ("\nMeasurements: " + facts if facts else "")}
    )
    return messages


def build():
    """Return policy rows and reply rows with disjoint wording and trace seeds."""
    policy, replies = [], []
    seen = set()
    for split, count, seed in (("train", 18, 72), ("dev", 8, 1307), ("test", 8, 9113)):
        rng = random.Random(seed)
        for intent, phrases in PHRASES[split].items():
            initial = {
                "inspect": "capture",
                "repair": "capture",
                "read": "capture",
                "status": "status",
                "history": "history",
            }[intent]
            for phrase in phrases:
                for fixture, control in FIXTURES.items():
                    for i in range(count):
                        # Vary phase, window, sequence and pacing without inventing trace values.
                        c = (
                            rng.choice([8, 16, 24, 32, 40, 48, 56])
                            if fixture == "paced"
                            else control
                        )
                        stream = Stream(
                            c, rng.randrange(16), rng.choice([rng.randrange(65536), 65530])
                        )
                        window = rng.choice(range(8, 33, 2))
                        words = stream.capture(window)
                        obs = stream.observe(words)
                        facts = obs.brief()
                        uid = f"{split}:{intent}:{fixture}:{phrases.index(phrase)}:{i}"

                        def record(prompt, label, suffix):
                            key = (split, prompt, label)
                            if key not in seen:
                                seen.add(key)
                                policy.append(
                                    {
                                        "id": uid + suffix,
                                        "split": split,
                                        "prompt": prompt,
                                        "expected": label,
                                        "fixture": fixture,
                                        "intent": intent,
                                        "observation": asdict(obs),
                                        "words": words,
                                    }
                                )

                        if i == 0:
                            variants = {
                                "train": (
                                    "{}",
                                    "Bonsai, {}",
                                    "Please help. {}",
                                    "For this session: {}",
                                    "Before we continue, {}",
                                    "I need your help. {}",
                                ),
                                "dev": ("{}", "Could you help me? {}", "Just a quick question: {}"),
                                "test": (
                                    "{}",
                                    "Let's look at the board. {}",
                                    "I'd appreciate your help. {}",
                                ),
                            }[split]
                            for j, variant in enumerate(variants):
                                record(
                                    policy_prompt(
                                        variant.format(phrase), saved=intent == "history"
                                    ),
                                    initial,
                                    f":initial:{j}",
                                )
                        if intent in ("inspect", "repair", "read"):
                            expected = propose(obs) if intent == "repair" else "reply"
                            record(policy_prompt(phrase, facts, saved=True), expected, ":after")
                            if i == 0:
                                record(
                                    policy_prompt(phrase, facts, stale=True, saved=True),
                                    "recapture",
                                    ":stale",
                                )
                        if i < 2 and intent in ("inspect", "read", "repair"):
                            answer = finding(obs, i)
                            if intent == "repair" and propose(obs) != "reply":
                                answer += " I can propose a change for your approval."
                            replies.append(
                                {
                                    "id": uid,
                                    "split": split,
                                    "question": phrase,
                                    "facts": facts,
                                    "reply": answer,
                                    "observation": asdict(obs),
                                }
                            )
        for j, (question, answer) in enumerate(CHAT[split]):
            policy.append(
                {
                    "id": f"{split}:chat:{j}",
                    "split": split,
                    "prompt": policy_prompt(question),
                    "expected": "reply",
                    "fixture": "chat",
                    "intent": "chat",
                }
            )
            replies.append(
                {
                    "id": f"{split}:chat:{j}",
                    "split": split,
                    "question": question,
                    "facts": "",
                    "reply": answer,
                }
            )
        for j in range(count):
            stream = Stream(1, rng.randrange(16), 65528)
            before = stream.observe(stream.capture(16))
            stream.control = 0
            after = stream.observe(stream.capture(16))
            question = {
                "train": "Did that repair work?",
                "dev": "Can you verify the change?",
                "test": "How do we know the approved action succeeded?",
            }[split]
            facts = f"Before {before.transfers}/16. After {after.transfers}/16. Ordered: {after.consecutive}. Repair approved and applied."
            replies.append(
                {
                    "id": f"{split}:verify:{j}",
                    "split": split,
                    "question": question,
                    "facts": facts,
                    "reply": "The approved repair restored transfers. The fresh capture confirms consecutive beats.",
                }
            )
    return policy, replies


def policy_supplement():
    """Train intent independently of whether earlier captures exist."""
    extra = {
        "inspect": (
            "Are the samples getting through?",
            "Is the channel transferring at full speed?",
            "Can you check whether the data path is working?",
            "Look at the current traffic.",
            "What is the stream doing right now?",
            "How many beats are getting across?",
        ),
        "repair": (
            "Could you make the channel work again?",
            "Help get the samples through the link.",
            "Suggest a change that gets data across.",
            "Recover the stalled channel.",
        ),
        "read": (
            "Check the transfer rate without modifying any controls.",
            "Observe only; leave everything as it is.",
        ),
        "status": (
            "Which control bits are set?",
            "Are the endpoints switched on?",
            "Do we have either endpoint disabled?",
        ),
        "history": (
            "How does the new recording compare with the old one?",
            "Recall the last measured throughput.",
            "What did you find in our previous investigation?",
            "Review the saved samples.",
        ),
        "chat": (
            "Hello there.",
            "What can I ask you?",
            "Tell me about valid and ready.",
            "Thanks, Bonsai.",
            "How does an AXI beat transfer?",
        ),
    }
    initial_actions = {
        "inspect": "capture",
        "repair": "capture",
        "read": "capture",
        "status": "status",
        "history": "history",
        "chat": "reply",
    }
    rows = []
    for intent, additions in extra.items():
        prior = tuple(q for q, _ in CHAT["train"]) if intent == "chat" else PHRASES["train"][intent]
        for i, question in enumerate((*prior, *additions)):
            for saved in (False, True):
                rows.append(
                    {
                        "id": f"supplement:{intent}:{i}:{saved}",
                        "split": "train",
                        "prompt": policy_prompt(question, saved=saved),
                        "expected": initial_actions[intent],
                        "fixture": "mixed",
                        "intent": intent,
                    }
                )
            if question in additions and intent in ("inspect", "repair", "read"):
                for fixture, control in FIXTURES.items():
                    stream = Stream(0, i % 16)
                    stream.control = control
                    # A live fixture can previously have asserted VALID.
                    stream.capture(32)
                    words = stream.capture(32)
                    obs = stream.observe(words)
                    rows.append(
                        {
                            "id": f"supplement:{intent}:{i}:{fixture}",
                            "split": "train",
                            "prompt": policy_prompt(question, obs.brief(), saved=True),
                            "expected": propose(obs) if intent == "repair" else "reply",
                            "fixture": fixture,
                            "intent": intent,
                            "observation": asdict(obs),
                            "words": words,
                        }
                    )
    return rows


def save(output):
    output.mkdir(parents=True, exist_ok=True)
    policy, replies = build()
    manifest = {}
    for name, rows in (("policy", policy), ("reply", replies)):
        path = output / f"{name}.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        counts = {split: sum(row["split"] == split for row in rows) for split in PHRASES}
        manifest[name] = {"counts": counts, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    (output / "dataset.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    save(parser.parse_args().out)
