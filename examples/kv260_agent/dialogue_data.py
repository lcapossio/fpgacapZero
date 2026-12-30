# SPDX-License-Identifier: Apache-2.0
"""Conversational supervision and separated paraphrase evaluation for Bonsai."""

from bonsai_dialogue import prompt


ROUTES = {
    "R": ("What is an AXI handshake?", "How are TVALID and TREADY different?", "What does the sequence number mean?",
          "What can you do?", "Are these Ethernet frames?", "Explain what backpressure is.",
          "Do I need to be an FPGA engineer?", "What are you looking at, exactly?"),
    "K": ("Can you sample the handshake now?", "Give me a quick waveform from the stream.", "Take a fresh trace.",
          "Record what valid and ready are doing.", "Grab 16 cycles for me.", "Probe the live stream for a moment.",
          "I'd like a fresh logic analyzer recording.", "Can you record sixteen clock edges?"),
    "W": ("Capture 32 cycles.", "Take the longest trace the analyzer supports.", "Record thirty-two clocks.",
          "Give me a full-depth grab of the stream.", "Sample across all 32 slots.", "I'd like twice the usual sixteen cycles.",
          "Run a 32-cycle waveform acquisition.", "Could you sample thirty two edges instead of sixteen?"),
    "E": ("Why has the packet counter frozen?", "Figure out where the stream is blocked.", "Diagnose the packet flow.",
          "Find the cause while leaving the controls alone.", "Can you investigate the stalled stream?", "Look for a bottleneck, without changing anything.",
          "Why did the packets stop moving?", "Tell me what broke. Please leave the hardware alone."),
    "S": ("Read the current transfer count.", "Is the receiver currently paused?", "What are the live endpoint flags right now?",
          "Check if the sender is running at this moment.", "Get me a snapshot of the counter register.", "Read the current sender and receiver state.",
          "Is the sink paused now?", "How many transfers does the live counter show?"),
    "H": ("Can I see the previous recording?", "Compare the two captures you saved.", "Go back to the earlier waveform.",
          "What did we record before?", "Look at the saved trace again.", "Reopen the result from the last capture.",
          "Show me the samples from earlier.", "What changed between the old capture and the most recent one?"),
    "Y": ("Please get the packets moving again.", "Try the repair that the capture supports.", "Recover the stalled stream.",
          "Apply a fix and verify it.", "Can you restore traffic for me?", "Please resume normal packet flow.",
          "Can you get it flowing again?", "Try to bring the stream back to life.",),
    "P": ("Pause the test receiver.", "Can you simulate backpressure at the receiver?", "Make the fixture's sink stop accepting beats.",
          "Set up a paused receiver for the demo.", "Block acceptance on the test consumer.", "Temporarily keep the sink from accepting test data.",
          "Simulate a receiver that refuses incoming packets.", "Set the test consumer to paused."),
    "T": ("Stop the test sender.", "Turn off the simulated source.", "Make the sender quit offering data for this test.",
          "Inject a stopped producer fault.", "Set the test source to stopped.", "Silence the generator for the demo.",
          "Simulate a source that provides no packets.", "Disable the test sender temporarily."),
    "J": ("Pause the receiver and stop the sender.", "Inject both demo faults at once.", "Make the test source and sink stop together.",
          "Set up both a stopped source and a paused sink.", "Simulate two faults, one on each end.", "Disable both ends of the test stream.",
          "For this test, stop the source and pause the sink too.", "I want to see both fault flags set together."),
    "G": ("Reset the test fixture to healthy.", "Clear the test faults.", "Put the demo stream back to its default settings.",
          "Restore the fixture baseline.", "Undo the injected demo faults.", "Reset both test controls.",
          "Bring the demo fixture back to clean defaults.", "Clear the simulated faults at both ends."),
}

PAUSED = "The sender has data waiting, but the receiver is paused. The capture saw 0 transfers in 16 clock cycles. A guarded repair is available."
STOPPED = "The receiver is ready, but the sender is stopped. The capture saw 0 transfers in 16 clock cycles. A guarded repair is available."
HEALTHY = "The stream is healthy. The capture saw 16 transfers in 16 clock cycles. The beats arrived in order."
BOTH = "The sender is stopped and the receiver is paused. Two captures did not identify a single guarded repair. The controls stayed as they were."
RAW = "Capture of 32 cycles: TVALID high in 32, TREADY high in 0, 0 transfers."
FIXED = "I resumed the receiver. The fresh capture confirmed 16 beats went through in order."
STARTED = "I restarted the sender. The fresh capture confirmed 16 beats went through in order."

# Each group has separate train, development and test paraphrases. Observations are facts from the tool contract.
REPLIES = (
    ((), "Each beat transfers on a clock edge when both valid and ready are high.",
     ("How do the two handshake signals work?", "When is a beat transferred?", "What is the AXI-Stream handshake?", "When does a packet get accepted?")),
    ((), "Valid means the sender has data. Ready means the receiver can accept it.",
     ("What's valid versus ready?", "Explain the difference between TVALID and TREADY.", "How are valid and ready different?", "What does each handshake wire tell me?")),
    ((), "These are test beats generated inside the FPGA. Each carries a sequence number so we can check the order.",
     ("What are these test packets?", "Are you capturing Ethernet frames?", "Where do the packets come from?", "What is actually being sent here?")),
    ((), "I can capture or compare the stream, read live status, and diagnose a stall. I ask before changing the fixture.",
     ("What can you help with?", "What can you inspect?", "What tools do you have here?", "How can you help me debug this?")),
    ((PAUSED,), "The receiver is paused. The sender has data waiting, and none of it got through in the capture.",
     ("Why is this stuck?", "Where is the traffic being held up?", "Explain why the counter stopped.", "Which end is holding up the data?")),
    ((STOPPED,), "The sender is stopped. The receiver is ready, but there is no data to accept.",
     ("What caused the stall?", "Where are the packets getting stuck?", "Why is the counter frozen?", "Which endpoint is causing this stall?")),
    ((HEALTHY,), "The stream is healthy. The capture shows beats transferring in order.",
     ("Does the stream look healthy?", "Is anything getting stuck?", "Tell me if packets are moving normally.", "Did the check find a problem?")),
    ((BOTH,), "Both ends are stopped. The captures did not support a single repair, so I left the controls alone.",
     ("What is wrong with the stream?", "Can you pin down the stall?", "Why can't you choose a single fix?", "What did you find at each end?")),
    ((RAW,), "The sender had data throughout the capture. The receiver never signaled ready, so no beats transferred.",
     ("Explain this trace.", "What's the waveform telling us?", "What did this recording show?", "Can you interpret the handshake you just captured?")),
    ((FIXED,), "I resumed the receiver. The fresh capture confirmed the beats were moving in order.",
     ("Did that repair work?", "Is the receiver fix verified?", "Did the recovery get the stream moving?", "What happened after you resumed it?")),
    ((STARTED,), "I restarted the sender. The fresh capture confirmed the beats were moving in order.",
     ("Did restarting the sender work?", "Did the sender start sending again?", "Are packets moving after the source repair?", "Was the sender's recovery verified?")),
    (("No captures have been made in this session.",), "There is no earlier capture in this session. I can take a fresh one if you like.",
     ("Show me our last trace.", "What did the earlier waveform show?", "Do we have a previous capture?", "Can you retrieve an older recording?")),
    (("Repair proposed. The operator must approve it before any change.",),
     "I can try to recover the stream. Approve the proposed repair and I will verify what happens.",
     ("Go ahead and repair it.", "Can you get the stream working?", "Restore the stream if you can.", "Please bring the packets back.")),
)


def records():
    for code, requests in ROUTES.items():
        for index, request in enumerate(requests):
            split = "train" if index < 6 else ("dev" if index == 6 else "test")
            yield split, "plan", prompt(request), code
    for observed, answer, requests in REPLIES:
        for index, request in enumerate(requests):
            split = ("train", "train", "dev", "test")[index]
            yield split, "answer", prompt(request, observations=observed, answer=True), answer
            if observed:
                yield split, "plan", prompt(request, observations=observed), "R"
    for split, request, follow_up in (
        ("train", "Take 32 cycles and then diagnose the stall.", "Go ahead and get it working."),
        ("train", "Record thirty two samples, then figure out what's wrong.", "Try the repair now, please."),
        ("dev", "Grab a 32-cycle trace and diagnose the blockage afterward.", "Please recover it now."),
        ("test", "First sample 32 clocks, then tell me why the data is stuck.", "Okay, can you get it flowing again?"),
    ):
        yield split, "plan", prompt(request), "W"
        yield split, "plan", prompt(request, observations=(RAW,)), "E"
        yield split, "plan", prompt(request, observations=(RAW, PAUSED)), "R"
        yield split, "answer", prompt(request, observations=(RAW, PAUSED), answer=True), REPLIES[4][1]
        history = (("Why did the stream stop?", "The receiver is paused. The sender has packets waiting."),)
        yield split, "plan", prompt(follow_up, history=history), "Y"
        yield split, "answer", prompt("How do you know?", history=history, observations=(PAUSED,), answer=True), REPLIES[4][1]


def route_refinement():
    """Add contrastive and contextual tool examples without using the held-out questions."""
    phrases = {
        "R": ("When can a beat transfer?", "Does an AXI handshake require both signals high?",
              "What does TVALID tell the receiver?", "Explain how the two handshake bits are used."),
        "E": ("Only look into why no data is moving.", "Tell me the cause of the failure without fixing it.",
              "Keep both controls unchanged and find the cause.", "Before touching anything, inspect the blockage.",
              "Why is the receiver never accepting packets?", "What made the source quit transmitting?"),
        "S": ("What number is the hardware counter reading?", "Please read out the count of accepted beats.",
              "How many packets has the fixture counted so far?", "Check the sink's state in the live registers."),
        "H": ("Contrast the previous trace against the current recording.", "What differences do you see in the stored waveforms?",
              "Review the earlier measurement and compare it with the latest.", "Recall the earlier trace rather than taking a new one."),
        "P": ("Hold off the test sink and keep the source running.", "For the demo, make the consumer wait.",
              "Put the demo receiver into its paused state.", "Simulate a paused consumer and a running producer."),
        "T": ("For the demo, stop the producer only.", "Make the source idle while leaving the receiver ready.",
              "Force the fixture sender to stop issuing valid data."),
        "J": ("Inject two test faults, stop the transmitter and pause the receiver.", "I want both test fault switches turned on.",
              "Set both endpoints to their simulated fault states."),
        "G": ("Clear both fault bits and run normally.", "Return both endpoints to normal operation for the next test.",
              "Remove the simulated blocks on both endpoints."),
    }
    for code, requests in phrases.items():
        for question in requests:
            yield "train", "plan", prompt(question), code
    for question in (
        "Record 32 edges, and after that find the reason the counter isn't moving.",
        "Take a full 32-cycle trace and then determine where the flow is blocked.",
        "Start with a 32-cycle sample, then locate the source of the stall.",
        "Get a full-depth capture first, then diagnose it before changing anything.",
        "Sample thirty-two handshakes first and follow up by finding the fault.",
    ):
        yield "train", "plan", prompt(question), "W"
        yield "train", "plan", prompt(question, observations=(RAW,)), "E"
        yield "train", "plan", prompt(question, observations=(RAW, PAUSED)), "R"
    for first, fact in (("Why is this stuck?", PAUSED), ("Check the frozen counter.", STOPPED)):
        history = ((first, fact),)
        for question in ("Go ahead and restore packet flow.", "Okay, get the data moving.",
                         "Please act on that finding and fix the stream.", "Now try to recover it."):
            yield "train", "plan", prompt(question, history=history), "Y"
        yield "train", "plan", prompt("What evidence did you see for that?", history=history), "H"
        yield "train", "plan", prompt("Leave the control alone and inspect a little further.", history=history), "E"
    for code, question in (
        ("E", "Keep the fixture untouched and check what caused this."),
        ("S", "Can you give me the value of the live packet count?"),
        ("H", "How does the latest trace compare with the earlier one?"),
        ("P", "Put only the simulated receiver on hold."),
        ("T", "Turn the demo producer off while the receiver stays ready."),
        ("G", "Remove every simulated fault and start from the normal state."),
        ("J", "Inject a source fault and a receiver fault at the same time."),
    ):
        yield "dev", "plan", prompt(question), code


def answer_refinement():
    paraphrases = {
        0: ("What signals actually accept a beat?", "What has to be high to transfer data?",
            "On which clock edge is the packet accepted?", "When do bits pass from source to sink?"),
        1: ("What does an asserted valid signal mean compared to ready?", "Explain the two handshake lines separately.",
            "How can I tell data is offered versus accepted?", "Which side owns ready and which side owns valid?"),
        2: ("Say what's carried in each transfer.", "Is the source a packet generator inside the FPGA?",
            "What data do the sender and receiver exchange?", "Is the stream carrying a frame or test numbers?"),
        4: ("Which endpoint stopped the data?", "Diagnose the stopped counter based on the capture.",
            "How did you identify the blocked receiver?", "Explain this result without applying a fix."),
        5: ("Is the receiver blocked or the sender idle?", "Why is there no valid data?",
            "Explain the capture from the silent transmitter."),
        11: ("Do you remember any captured beats?", "Could you look up our previous measurements?",
             "Have we run the analyzer yet?"),
    }
    for group, questions in paraphrases.items():
        observations, answer, _ = REPLIES[group]
        for index, question in enumerate(questions):
            split = "dev" if index == len(questions) - 1 else "train"
            yield split, "answer", prompt(question, observations=observations, answer=True), answer
