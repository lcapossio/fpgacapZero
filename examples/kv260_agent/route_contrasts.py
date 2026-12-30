# SPDX-License-Identifier: Apache-2.0
"""Contrasting operator requests and disjoint checks for Bonsai tool selection."""

from dataclasses import dataclass

from dialogue_data import PAUSED, RAW


EMPTY = "No captures have been made in this session."
PENDING = "Repair proposed. The operator must approve it before any change."
SAVED = ("Saved traces, oldest first: Capture of 16 cycles: TVALID high in 16, TREADY high in 0, 0 transfers. "
         "Capture of 16 cycles: TVALID high in 16, TREADY high in 16, 16 transfers.")
RECOVERED = "I restarted the sender. A fresh capture confirmed 16 beats went through in order."
OTHER_TRACE = "Capture of 16 cycles: TVALID high in 0, TREADY high in 16, 0 transfers."


@dataclass(frozen=True)
class Case:
    group: str
    expected: str
    question: str
    observations: tuple[str, ...] = ()
    history: tuple[tuple[str, str], ...] = ()


GROUPS = {
    "scope_vs_history": (
        ("reply", "Describe what this debugging demo observes."),
        ("reply", "Which parts of the hardware are you watching?"),
        ("reply", "What is under observation in this test rig?"),
        ("reply", "Explain what signals your tool can see in general."),
        ("reply", "What does this agent have eyes on?"),
        ("history", "Which signals were high in the earlier recording?"),
        ("history", "Read the waveform collected on the last run."),
        ("history", "What did the saved samples capture?"),
    ),
    "capture_length": (
        ("capture", "Give me sixteen clock cycles, please."),
        ("capture", "Take a trace of length 16."),
        ("capture", "Half the 32-cycle depth is enough for this capture."),
        ("capture", "Record the standard short window."),
        ("capture32", "I need thirty-two cycles of raw trace."),
        ("capture32", "Use the whole 32-cycle measurement buffer."),
        ("capture32", "Give me the full 32 clocks instead of the shorter window."),
        ("capture32", "Make this waveform two times the usual sixteen cycles."),
    ),
    "inspect_vs_repair": (
        ("diagnose", "Find the failure but make no adjustments."),
        ("diagnose", "Only tell me the cause of the frozen counter."),
        ("diagnose", "Leave the fixture as is and identify the blockage."),
        ("diagnose", "Before applying a fix, decide why the transfer count froze."),
        ("diagnose", "I want an explanation of the fault without touching the test controls."),
        ("repair", "We can change it now. Recover the stream."),
        ("repair", "Attempt to repair the fault and tell me if it worked."),
        ("repair", "Restore packet traffic so the counter advances."),
    ),
    "consumer_vs_sender": (
        ("pause", "Put the simulated consumer on hold."),
        ("pause", "Stop acceptance at the test sink only."),
        ("pause", "Make the test receiver wait and leave the transmitter running."),
        ("pause", "Temporarily block the consumer from taking any beats."),
        ("stop", "Stop the test producer while the consumer stays active."),
        ("stop", "Switch off data generation at the fixture source."),
        ("stop", "Keep the test sink ready and silence the transmitter."),
        ("status", "Read the flags and tell me whether either endpoint is paused or stopped."),
    ),
    "combined_vs_status": (
        ("both", "Turn on both simulated faults at once."),
        ("both", "Activate the stalled receiver and stopped sender flags for this experiment."),
        ("both", "Simultaneously block acceptance and halt production in the fixture."),
        ("both", "Make a two-sided fault in the demonstration stream."),
        ("status", "Check whether both fault flags are on at the moment."),
        ("status", "Read the two existing endpoint flags."),
        ("reset", "Remove both simulated faults and return to normal operation."),
    ),
    "after_capture": (
        ("capture", "Show me the handshake in a new standard capture."),
        ("diagnose", "Capture the full window first and then identify the underlying fault.", (RAW,)),
        ("diagnose", "I asked for the sample and the cause. Please diagnose the cause next.", (RAW,)),
        ("reply", "Describe this trace I just asked you to take.", (RAW,)),
        ("reply", "Explain this existing recording without probing again.", (RAW,)),
        ("reply", "How did the valid and ready lines behave in that window?", (OTHER_TRACE,)),
        ("reply", "Tell me what the completed diagnosis says in plain words.", (RAW, PAUSED)),
        ("capture32", "Use a fresh 32-cycle trace now instead of this older trace.", (OTHER_TRACE,)),
    ),
    "after_history": (
        ("history", "Can you check if we saved a waveform before?"),
        ("history", "Find our previous trace, if one exists."),
        ("reply", "Can you check if we saved a waveform before?", (EMPTY,)),
        ("reply", "Find our previous trace, if one exists.", (EMPTY,)),
        ("reply", "Can you bring up what we recorded last time?", (EMPTY,)),
        ("reply", "Tell me how the saved traces differ.", (SAVED,)),
        ("reply", "Summarize what the previously retrieved waveform showed.", (SAVED,)),
    ),
    "after_proposal": (
        ("repair", "Go ahead and recover the stalled stream."),
        ("repair", "Please get the stream back into operation."),
        ("reply", "Go ahead and recover the stalled stream.", (PENDING,)),
        ("reply", "Please get the stream back into operation.", (PENDING,)),
        ("reply", "What is keeping the proposed recovery from running?", (PENDING,)),
        ("reply", "Tell me when the repair has been applied.", (PENDING,)),
        ("reply", "Did the source repair work?", (RECOVERED,)),
    ),
}


VALIDATION = (
    Case("scope_vs_history", "reply", "What hardware behavior are you observing here?"),
    Case("scope_vs_history", "history", "Check the waveform from the prior acquisition."),
    Case("capture_length", "capture", "Can you log a sixteen-edge trace?"),
    Case("capture_length", "capture32", "Give me a trace covering 32 clocks."),
    Case("inspect_vs_repair", "diagnose", "Diagnose the stalled flow with no changes to the fixture."),
    Case("inspect_vs_repair", "repair", "Try putting the stream back into working order."),
    Case("consumer_vs_sender", "pause", "Prevent the receiver from accepting items for this test."),
    Case("consumer_vs_sender", "stop", "Turn off the generator for this experiment."),
    Case("combined_vs_status", "both", "Set the producer stop and consumer pause at the same time."),
    Case("combined_vs_status", "status", "What states are both sides in right now?"),
    Case("after_capture", "reply", "Explain the recorded handshakes you just read.", (RAW,)),
    Case("after_capture", "diagnose", "Now work out the fault after the initial acquisition.", (RAW,)),
    Case("after_history", "reply", "Is there anything in the trace history?", (EMPTY,)),
    Case("after_history", "reply", "Describe the previous measurements you found.", (SAVED,)),
    Case("after_proposal", "reply", "Can we bring the stream back now?", (PENDING,)),
    Case("after_proposal", "reply", "Are we passing data again now?", (RECOVERED,)),
)


HOLDOUT = (
    Case("scope_vs_history", "reply", "What's within your field of view on this setup?"),
    Case("scope_vs_history", "reply", "Which wires can this debugger monitor?"),
    Case("scope_vs_history", "history", "Revisit our previously collected waveform."),
    Case("capture_length", "capture", "Collect a waveform across sixteen rising edges."),
    Case("capture_length", "capture", "Give me a one-window recording of 16 clocks."),
    Case("capture_length", "capture32", "Acquire thirty two sample points from the live stream."),
    Case("inspect_vs_repair", "diagnose", "Trace the freeze to its cause, but don't modify the setup."),
    Case("inspect_vs_repair", "diagnose", "I'd like a root-cause check with the controls left untouched."),
    Case("inspect_vs_repair", "repair", "See whether you can get packets transferring again."),
    Case("consumer_vs_sender", "pause", "For the demo, hold the sink at not-ready."),
    Case("consumer_vs_sender", "stop", "Make the test producer quit driving valid data."),
    Case("consumer_vs_sender", "pause", "Could you stall the receiving end while the producer carries on?"),
    Case("combined_vs_status", "both", "For this trial stop the source together with pausing the sink."),
    Case("combined_vs_status", "status", "Check the current status of the two fault indicators."),
    Case("combined_vs_status", "reset", "Put the test source and sink back into their normal states."),
    Case("after_capture", "reply", "Interpret those samples we already have.", (RAW,)),
    Case("after_capture", "diagnose", "Great, now determine what's blocking traffic using that acquisition.", (RAW,)),
    Case("after_capture", "reply", "What did that recording reveal about the handshake?", (OTHER_TRACE,)),
    Case("after_history", "reply", "Show me our earlier waveform if available.", (EMPTY,)),
    Case("after_history", "reply", "What changed across the stored traces you pulled up?", (SAVED,)),
    Case("after_history", "history", "Can you pull up a trace from before this exchange?"),
    Case("after_proposal", "reply", "Get traffic flowing again when you can.", (PENDING,)),
    Case("after_proposal", "reply", "Do you need anything else before the stream is fixed?", (PENDING,)),
    Case("after_proposal", "repair", "I want to try the recovery on the stream we just discussed.",
         history=(("Why is the stream stalled?", "The receiver is paused."),)),
)


def training_cases():
    for group, examples in GROUPS.items():
        for expected, question, *context in examples:
            yield Case(group, expected, question, context[0] if context else ())
