# SPDX-License-Identifier: Apache-2.0
"""Paired observations and held-out board conversations for the Bonsai pilot."""

from bonsai_dialogue import prompt


QUESTIONS = {
    "train": (
        "Could it be the sender? What do the signals tell you?",
        "Which side is holding up the transfer?",
        "Tell me what the waveform actually supports.",
        "Should I look at the producer or the consumer?",
        "Can we tell which end is holding things up?",
        "Is the receiver actually responsible for this?",
        "What do you see about the handshake?",
        "Where did the transfers go?",
    ),
    "dev": (
        "Are we seeing bad data from the source, or is the sink holding us back?",
        "Where do the accepted beats disappear in this recording?",
        "What does this measurement let you conclude?",
    ),
    "test": (
        "I think the producer is starving the link. Does this prove it?",
        "That looks like a receiver bug to me. What did we actually measure?",
        "Can you tell which side is waiting, from this capture alone?",
    ),
}
WINDOWS = {"train": (8, 12, 16, 20, 24, 28, 32, 32), "dev": (18, 22, 24), "test": (32, 26, 30)}
CASE_REPLIES = {
    "receiver": "The sender had data throughout. The receiver held up the stream by dropping ready.",
    "sender": "The receiver was ready. The sender did not offer data on some cycles.",
    "healthy": "Both sides signaled on every sampled cycle, so a beat transferred each time.",
    "unknown": "The transfer count alone cannot identify the cause. Capture valid and ready together.",
}
REPAIR_QUESTIONS = {
    "train": (
        "Did the change work?", "Can you show me the before and after?", "Have you applied the fix yet?",
        "What did the latest check show?", "Did you actually change it?", "How do I know the recovery worked?",
    ),
    "dev": ("Did that restore the stream?", "Have we run the proposed change?"),
    "test": ("Can you confirm it worked, with the counts?", "Did you already apply that repair?"),
}
REPAIR_REPLIES = {
    "pending": "The repair is waiting for approval. The controls have not changed.",
    "verified": "The post-repair capture confirms transfers resumed and arrived in order.",
    "unverified": "The change was applied. We still need a fresh capture to verify recovery.",
}


def trace(cycles, valid, ready, transfers):
    return f"Capture of {cycles} cycles: TVALID high in {valid}, TREADY high in {ready}, {transfers} transfers."


def board_turns(split):
    for index, (question, cycles) in enumerate(zip(QUESTIONS[split], WINDOWS[split], strict=True)):
        transfers = cycles - (cycles // 4 + index % 3)
        observations = {
            "receiver": trace(cycles, cycles, transfers, transfers),
            "sender": trace(cycles, transfers, cycles, transfers),
            "healthy": trace(cycles, cycles, cycles, cycles),
            "unknown": f"Only the transfer count was captured: {transfers} in {cycles} cycles.",
        }
        for kind, fact in observations.items():
            yield kind, prompt(question, observations=(fact,), answer=True), CASE_REPLIES[kind], transfers
    for index, question in enumerate(REPAIR_QUESTIONS[split]):
        size = WINDOWS[split][index % len(WINDOWS[split])]
        observations = {
            "pending": ("Repair proposed. The operator must approve it before any change.",),
            "verified": ("The approved change was applied. The receiver resumed.",
                         f"Before: 0 transfers in {size} cycles. After: {size} transfers in {size} cycles, in sequence order."),
            "unverified": ("The approved change was applied. The receiver resumed.",
                           "The verification capture could not be read."),
        }
        for kind, evidence in observations.items():
            yield kind, prompt(question, observations=evidence, answer=True), REPAIR_REPLIES[kind], size
    # Real follow-ups can use a previous answer when the operator has not asked for a fresh probe.
    history_questions = {
        "train": ("Can you explain what tipped you off?", "Why does that rule out the sender?",
                  "What do you mean by the receiver waiting?"),
        "dev": ("What did you base that on?",),
        "test": ("How did you distinguish that from the source sitting idle?",),
    }
    for question in history_questions[split]:
        history = (("Why did our stream slow down?", "The sender had data on every cycle, but the receiver sometimes dropped ready."),)
        yield "receiver", prompt(question, history, answer=True), CASE_REPLIES["receiver"], 0
