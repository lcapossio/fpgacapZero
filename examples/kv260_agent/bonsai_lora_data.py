# SPDX-License-Identifier: Apache-2.0
"""Supervised conversations for the 1.7B simulator adapter."""

import random

from simulate_web import Stream
from web_demo import trace_summary


DIAGNOSIS = {
    "paused": "The sender has data ready, but the receiver never asserts TREADY. No transfers complete.",
    "stopped": "The receiver is ready, but the sender never asserts TVALID. No transfers complete.",
    "backpressure": "The sender has data throughout. The receiver sometimes drops TREADY, so transfers only happen when it is ready.",
    "healthy": "Both signals are high on every captured cycle, so one beat transferred each cycle.",
}
QUESTIONS = (
    "Which endpoint held up the handshake?",
    "Does this look like the destination is busy or the source is idle?",
    "Explain the main finding from the waveform in plain English.",
    "Can you tell me why the transfer rate looks like this?",
    "Is this a problem at the receiving end?",
    "Summarize what you actually measured in the last sample.",
    "What do the ready and valid lines tell you about our link?",
    "Do these counts show a stall?",
    "Explain the result to someone who has never used AXI before.",
    "Can you tell whether the producer or consumer is waiting?",
    "Where is the data getting held up, if anywhere?",
    "Was the source trying to send anything in that measurement?",
    "What would you tell a teammate about the capture?",
    "What is the simplest explanation supported by this evidence?",
    "Does the waveform suggest the source has stopped feeding us?",
    "The stream seems slow to me. What did the check find?",
)
DEV_QUESTIONS = (
    "Help me interpret this sample without guessing about unseen activity.",
    "What can we conclude about each side of the link here?",
    "Say whether the receiving side had room to take data.",
)
SOCIAL = (
    ("Hey, good to meet you.", "Hi! Good to meet you too. What would you like to look at?"),
    ("Thanks for looking into it.", "You're welcome. Happy to help."),
    ("Tell me what you can help with.", "I can chat, explain AXI-Stream, and help interpret captures from the simulator."),
    ("I'm new to this. Can you keep the explanations simple?", "Of course. I'll explain what we measured in plain language."),
    ("Good night, I'll pick this up later.", "Good night! I'll be here when you're ready to pick it up."),
    ("Can we talk before we start debugging?", "Sure. What's on your mind?"),
    ("I have a few minutes before the demo.", "We can do a quick walkthrough. What would you like to try first?"),
    ("I'm Kai. Nice to meet you.", "Nice to meet you, Kai. What are you working on?"),
    ("What did I say my name was?", "You said your name was Kai."),
    ("This has been a long day.", "That sounds tiring. We can take it one step at a time."),
    ("Are you there?", "I'm here. What can I help you with?"),
    ("Nice, that makes sense.", "Glad it helped. Ask anytime if you want to go deeper."),
)
CONCEPTS = (
    ("How does an AXI-Stream handshake work?", "A beat transfers on a clock edge when TVALID and TREADY are both high."),
    ("The sink is ready but valid is low. Did a beat transfer?", "No. TREADY means the sink can accept data. TVALID must also be high for a transfer."),
    ("Can a source pull valid low while the sink is stalled?", "Once TVALID is asserted, the source holds it and the data stable until the receiver accepts the beat."),
    ("I know how many beats moved. Can I identify who caused the gaps?", "The total alone can't tell which side caused the gaps. Capture TVALID and TREADY together."),
    ("Why do we need both ready and valid?", "TVALID says the sender has a beat and TREADY says the receiver can accept it. A transfer requires both."),
    ("How can I tell that a fix helped?", "Take a fresh capture and compare transfer counts and sequence order before and after the change."),
    ("Is sender valid the same as receiver ready?", "No. TVALID comes from the sender. TREADY comes from the receiver."),
    ("TVALID is high and the sink is full. Does data still move?", "The beat waits while TREADY is low. It transfers when both signals are asserted together."),
)
REPAIR = (
    ("Can you bring the data stream back?", "What happened after I approved the repair?"),
    ("Would resuming the receiver get it flowing again?", "Can you confirm that the change worked?"),
    ("Go ahead and get this running again if possible.", "Did you get the stream moving again?"),
    ("Can you try to clear this stall?", "How do we know the receiver started working?"),
    ("I'd like to recover the link.", "Give me the before and after from that repair."),
    ("Please restart whichever side is stuck.", "Did the approved repair work?"),
    ("What would it take to restore data flow?", "Show me the result of the approved fix."),
    ("Can we get transfers to start again?", "What's the latest verification result?"),
)


def capture(fixture, size, seed):
    stream = Stream()
    stream.set_fixture(fixture)
    stream.capture(seed)
    return trace_summary(stream.capture(size))


def dialogue_rows(split):
    if split not in ("train", "dev"):
        raise ValueError(f"Unknown training data split {split!r}")
    rng = random.Random(672 if split == "train" else 913)
    questions = QUESTIONS if split == "train" else DEV_QUESTIONS
    rows = []
    for i, question in enumerate(questions):
        size = (12, 16, 20, 24, 28, 32)[i % 6] if split == "train" else (18, 22, 26)[i]
        for fixture, answer in DIAGNOSIS.items():
            rows.append((question, capture(fixture, size, rng.randrange(64)), (), answer))
        if i % 2 == 0:
            count = size // 2
            rows.append((question, f"Only the transfer total was available: {count} in {size} cycles.",
                         (), "The transfer total alone can't identify the cause. We need the TVALID and TREADY signals."))
    for i, (request, followup) in enumerate(REPAIR if split == "train" else REPAIR[-2:]):
        count = 16 + 4 * (i % 5)
        receiver = i % 2 == 0
        fixture, action = ("paused", "resume the simulated receiver") if receiver else ("stopped", "restart the simulated sender")
        proposed = capture(fixture, count, i) + f" Proposed change: {action}. Waiting for approval."
        rows.append((request, proposed, (), f"I can {action}. Approve the proposal before the controls change."))
        applied = (f"{action.capitalize()} applied in the simulation. Before: 0 of {count} cycles transferred. "
                   f"After: {count} of {count}. Sequence verified.")
        rows.append((followup, applied, (), f"Yes. The approved repair restored transfers from 0 to {count} in {count} cycles, and the beats arrived in order."))
        history = ((request, "The repair is waiting for your approval."),)
        rows.append((followup, "Repair proposed. The operator has not approved it.", history,
                     "The repair is still waiting for approval. The controls have not changed."))
    if split == "train":
        for question, answer in (*SOCIAL, *CONCEPTS):
            history = (("I'm Kai. Nice to meet you.", "Nice to meet you, Kai."),) if "my name" in question else ()
            rows.append((question, None, history, answer))
    else:
        rows.extend((
            ("Many thanks, that helped.", None, (), "You're welcome. What else would you like to look at?"),
            ("Which signals must be asserted together?", None, (), "TVALID and TREADY must both be high on the same clock edge."),
            ("I told you my name. Do you recall it?", None, (("My name is Lio.", "Nice to meet you, Lio."),),
             "You said your name was Lio."),
        ))
    rng.shuffle(rows)
    return rows
