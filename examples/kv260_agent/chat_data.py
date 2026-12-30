# SPDX-License-Identifier: Apache-2.0
"""Everyday conversation and mixed conversation/debug routing examples."""

from bonsai_dialogue import channel_prompt, prompt


HELLO = "Hi! What would you like to talk about?"
WELL = "I'm doing well, thanks for asking. How are you?"
THANKS = "You're welcome! I'm here if you need anything else."
BYE = "See you later! I'll be here when you need me."
IDENTITY = "I'm your onboard assistant. We can chat or talk about the FPGA."
CHAT = "Sure! What's on your mind?"
CLARIFY = "I'm listening. Can you tell me a little more?"
GROUPS = (
    (HELLO, ("hi", "hello", "hey there!", "good morning", "hello Bonsai", "hey, hello!", "Hi there, Bonsai.", "Hey!")),
    (WELL, ("how are you?", "hey, how are you doing?", "how's it going?", "are you doing well?",
            "how are things with you?", "how are you feeling today?")),
    (THANKS, ("thanks", "thank you so much", "that's helpful, thanks", "cheers, thank you",
              "thanks for helping me", "I appreciate your help.")),
    (BYE, ("bye", "see you later", "that's all for now, goodbye", "talk to you soon", "catch you later", "Bye for now.")),
    (IDENTITY, ("who are you?", "what is your name?", "are you a person?", "what kind of assistant are you?",
                "can you introduce yourself?", "who am I chatting with?")),
    (CHAT, ("can we just talk?", "let's have a conversation", "I feel like chatting", "can we chat for a bit?",
            "are you up for a chat?", "Can we just have a normal conversation?")),
    (CLARIFY, ("I want to tell you about my day", "I have something on my mind", "can I ask you something?",
               "I had a busy morning", "I've got something to share", "I've had a long day today.")),
)

BOARD = (
    "Hi, can you take a fresh 32-cycle trace?", "Hey there, read the transfer count.",
    "Good morning. Tell me why the packet counter is stuck.", "Thanks. Now look up the previous trace.",
    "Hello, pause just the test receiver.", "How are the valid and ready lines behaving?",
    "Can you describe the difference between TVALID and TREADY?", "Before changing anything, diagnose the stall.",
    "Get the data flowing when you can.", "Put the test fixture back in a healthy state.",
    "Collect sixteen cycles.", "What packets are flowing on this FPGA?", "Is the sink ready to accept data?",
    "Compare the two recordings you saved.", "Show me the current transfer counter.",
    "What did our last capture show?", "Reset the test setup.", "Stop the test source.",
    "Start with 32 samples, then diagnose why the stream is quiet.", "Please recover the stream and verify the repair.",
    "Hey Bonsai, are beats making it through right now?", "Hi! Please record the full 32-cycle waveform for me.",
    "Thanks. Could you tell me what the board is doing right now?", "How is the sender behaving?",
)


def chat_records():
    for answer, requests in GROUPS:
        for index, question in enumerate(requests):
            remaining = len(requests) - index
            split = "test" if remaining == 1 else "dev" if remaining == 2 else "train"
            yield split, "channel", channel_prompt(question), "L"
            yield split, "answer", prompt(question, answer=True, casual=True), answer
            # Replay a follow-up after the operator has already greeted the assistant.
            if answer != HELLO and index in (1, len(requests) - 2, len(requests) - 1):
                history = (("Hi!", HELLO),)
                yield split, "answer", prompt(question, history, answer=True, casual=True), answer
    for index, question in enumerate(BOARD):
        split = "train" if index < 16 else "dev" if index < 20 else "test"
        yield split, "channel", channel_prompt(question), "Z"
