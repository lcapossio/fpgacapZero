# SPDX-License-Identifier: Apache-2.0
"""A compact raw measurement prompt for the trainable vocabulary projection."""
import re

from debug_train import chat_prefix, tokens

STATUS = re.compile(r"Control (\d+)\. Source stopped: (True|False)\. Receiver paused: (True|False)\.")
SIGNALS = re.compile(r"TVALID (\d+)/(\d+); TREADY (\d+)/(\d+)\.")
COUNTS = re.compile(r"(\d+) of (\d+) clocks transferred\.")
HISTORY = re.compile(r"Earlier capture: (\d+)/(\d+) accepted\. Latest capture: (\d+)/(\d+) accepted\.")


def measurements(facts, control=None, format_version=1):
    """Translate captured quantities and register states into a compact prompt."""
    status = STATUS.fullmatch(facts)
    if status:
        sender = "stopped" if status[2] == "True" else "enabled"
        receiver = "paused" if status[3] == "True" else "enabled"
        return f"Endpoint controls: sender {sender}; receiver {receiver}."
    history = HISTORY.search(facts)
    if history:
        return f"Earlier capture: {history[1]}/{history[2]} accepted. Latest capture: {history[3]}/{history[4]} accepted."
    signals = SIGNALS.search(facts)
    if signals:
        valid, vc, ready, rc = map(int, signals.groups())
        counts = COUNTS.search(facts)
        if vc != rc or not vc or (not counts and min(valid,ready)):
            return facts
        accepted = int(counts[1]) if counts else 0
        if format_version == 2 and control is not None:
            sender = "stopped" if control & 2 else "enabled"
            receiver = "paused" if control & 1 else "enabled"
            gate = "enabled" if control & 4 else "disabled"
            pacing = control >> 3 & 7
            result = (f"FCAPZ {vc} clocks: TVALID {valid}, TREADY {ready}, transfers {accepted}. "
                      f"Control flags: sender {sender}; receiver {receiver}; periodic backpressure {gate}; pacing {pacing}.")
        else:
            result = f"FCAPZ sampled {vc} AXI clocks. TVALID high {valid}/{vc}; TREADY high {ready}/{vc}; transfers {accepted}/{vc}."
        if " ELA confirmed " in facts and not (format_version == 2 and control is not None):
            result += " ELA trigger: " + facts.split(" ELA confirmed ",1)[1]
        if "Awaiting approval" in facts:
            result += " A repair is proposed and awaits operator approval."
        return result
    return facts


def header(facts, format_version=1):
    if format_version != 2:
        return ""
    if SIGNALS.search(facts):
        return "Diagnosis:"
    if HISTORY.search(facts):
        return "Comparison:"
    return ""


def prefix(port, question, facts, history=(), control=None, format_version=1):
    compact = measurements(facts, control, format_version)
    lead = header(facts, format_version)
    if lead == "Diagnosis:":
        instruction = " State the cause and accepted/total transfers in one sentence."
    elif lead == "Comparison:":
        instruction = " State the direction and both measured counts in one sentence."
    else:
        instruction = " Answer in one short sentence using only the measurements." if facts else ""
    prompted = question + instruction
    ids = chat_prefix(port, prompted, compact, () if facts else history)
    if len(ids)+24 > 128:
        ids = chat_prefix(port, question, compact)
    if len(ids)+24 > 128 and " ELA trigger: " in compact:
        ids = chat_prefix(port, question, compact.split(" ELA trigger: ",1)[0])
    if lead:
        ids += tokens(port, lead)
    if len(ids)+16 > 128:
        raise ValueError("The question and measurements exceed FPGA context")
    return ids
