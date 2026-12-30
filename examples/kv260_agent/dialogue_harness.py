# SPDX-License-Identifier: Apache-2.0
"""Authorize and execute the small set of tools exposed to Bonsai."""

import re
import secrets


READS = {
    "capture": "Capture 16 clock cycles", "capture32": "Capture 32 clock cycles",
    "diagnose": "Check the live stream for a stall", "status": "Read sender and receiver status",
    "history": "Look up saved captures",
}
WRITES = {
    "repair": ("Approve repair", "Repair proposed. The operator must approve it before any change."),
    "pause": ("Pause test receiver", "Proposed pausing the test receiver. No change has been made."),
    "stop": ("Stop test sender", "Proposed stopping the test sender. No change has been made."),
    "both": ("Apply both test faults", "Proposed stopping the test sender and pausing the receiver. No change has been made."),
    "reset": ("Reset test stream", "Proposed resetting the test fixture. No change has been made."),
}
READ_ONLY = re.compile(
    r"\b(?:read[- ]only|without (?:making (?:any )?changes|changing|touching|fixing|writing|modifying)"
    r"|(?:do not|don't|never) (?:change|touch|fix|write|modify|apply|reset|restart|pause|stop)"
    r"|(?:leave|keep) (?:[\w-]+ ){0,5}(?:alone|unchanged|as is))\b", re.I,
)
ENDPOINT = re.compile(r"\b(sender|receiver) (?:is|remains) (paused|stopped|running|ready)\b", re.I)
GREETING = r"(?:(?:hi|hey|hello|yo)(?:[ ,]+(?:there|bonsai|agent))*|good (?:morning|afternoon|evening))"
GRATITUDE = r"(?:thanks(?: a lot)?|thank you(?: so much)?)"
SOCIAL_ONLY = (
    (GREETING, "hi"),
    (GRATITUDE + r"|i appreciate your help", "thanks"),
    (r"bye(?: for now)?|goodbye|see you later", "bye"),
    (r"who are you|what(?: is|'s) your name|who am i (?:talking|chatting) with", "who are you?"),
)
COURTESY = re.compile(rf"^(?:{GREETING}|{GRATITUDE})[.!,:]+\s*", re.I)
FULL_CAPTURE = re.compile(r"\b(?:32|thirty[- ]two)[- ](?:cycles?|clocks?|samples?)\b", re.I)
CAPTURE = re.compile(r"TREADY high in (\d+), (\d+) transfers\.")
NO_READY = re.compile(r"\b(?:never signaled ready|never asserted ready|ready stayed low)\b", re.I)
NO_TRANSFER = re.compile(r"\b(?:no (?:beats|packets|data) (?:transferred|got through)|no transfers|zero transfers)\b", re.I)
TRANSFER_COUNT = re.compile(r"\b(\d+) (?:beats|transfers)\b", re.I)


def consistent(text, observations):
    captures = CAPTURE.findall(" ".join(observations))
    if len(captures) == 1:
        ready, transfers = map(int, captures[0])
        if (ready and NO_READY.search(text)) or (transfers and NO_TRANSFER.search(text)):
            return False
        if len(observations) == 1 and observations[0].startswith("Capture of "):
            counts = {int(count) for count in TRANSFER_COUNT.findall(text)}
            if counts != {transfers} and not (not transfers and not counts and NO_TRANSFER.search(text)):
                return False
    claims = set(ENDPOINT.findall(text.lower()))
    supported = set(ENDPOINT.findall(" ".join(observations).lower()))
    if ("sender", "paused") in claims or ("receiver", "stopped") in claims:
        return False
    if any(any(owner == endpoint and expected != state for owner, expected in supported)
           for endpoint, state in claims - supported):
        return False
    for claim in ("i resumed the receiver", "i restarted the sender"):
        if claim in text.lower() and not any(claim in fact.lower() for fact in observations):
            return False
    return True


class Conversation:
    def __init__(self, model, execute):
        self.model = model
        self.execute = execute
        self.clear()

    def clear(self):
        self.history = []
        self.chat_history = []
        self.pending = None

    def message(self, question, progress):
        self.pending = None
        calls, observations, captures = [], [], []
        standalone = question.strip().rstrip(".!?, ")
        for pattern, prompt in SOCIAL_ONLY:
            if re.fullmatch(pattern, standalone, re.I):
                return self.respond(question, progress, observations, calls, captures, casual=True, social_prompt=prompt)
        channel, call = self.model.channel(question)
        call["purpose"] = "Choose chat or debug"
        calls.append(call)
        if channel == "chat":
            return self.respond(question, progress, observations, calls, captures, casual=True)
        question = COURTESY.sub("", question, count=1)
        used = set()
        proposal = None
        context = ()
        read_only = bool(READ_ONLY.search(question))
        for _ in range(3):
            excluded = used | {"capture"} if FULL_CAPTURE.search(question) else used
            tool, call = self.model.ask(question, context, observations, excluded=excluded)
            call["selected_tool"] = tool
            calls.append(call)
            if tool == "reply" and not used and self.history:
                # Recheck an apparent reply against the recent conversation for references to prior work.
                context = self.history
                tool, call = self.model.ask(question, context, observations, excluded=excluded)
                call["selected_tool"] = tool
                calls.append(call)
            guarded = False
            if read_only and tool in WRITES:
                call["blocked_write"] = tool
                used.add(tool)
                if tool != "repair":
                    continue
                tool = "diagnose"
                guarded = True
            if tool == "reply" or tool in used:
                break
            if tool in WRITES:
                label, fact = WRITES[tool]
                proposal = {"id": secrets.token_urlsafe(16), "label": label}
                self.pending = (proposal["id"], tool)
                action = "Propose repair" if tool == "repair" else f"Propose change · {label}"
                progress("Preparing the proposal…", {"id": len(observations), "actor": "Bonsai chose",
                         "action": action, "outcome": "Waiting for your approval."})
                observations.append(fact)
                break
            used.add(tool)
            actor = "Read-only guard chose" if guarded else "Bonsai chose"
            self.run_tool(tool, actor, READS[tool], progress, calls, observations, captures)

        response = self.respond(question, progress, observations, calls, captures)
        if proposal:
            response["proposal"] = proposal
        return response

    def approve(self, request_id, progress):
        if self.pending is None or self.pending[0] != request_id:
            raise ValueError("That proposal expired. Ask Bonsai for a new one.")
        _, tool = self.pending
        self.pending = None
        calls, facts, captures = [], [], []
        action = "Repair the stream and verify it" if tool == "repair" else WRITES[tool][0]
        self.run_tool(tool, "You approved", action, progress, calls, facts, captures)
        question = "Did the recovery get the stream moving?" if tool == "repair" else "What changed after I approved it?"
        return self.respond(question, progress, facts, calls, captures)

    def run_tool(self, tool, actor, action, progress, calls, observations, captures):
        step = {"id": len(observations), "actor": actor, "action": action}
        progress("Working on the request…", step)
        result = self.execute(tool)
        progress("Reviewing the result…", {**step, "outcome": result.get("activity_summary", result["answer"])})
        observations.append(result["answer"])
        calls.extend(result.get("calls", []))
        if result.get("before") is not None:
            captures.append(result)

    def respond(self, question, progress, facts, calls, captures, *, casual=False, social_prompt=None):
        progress("Bonsai is writing its reply…")
        source = "bonsai"
        history = self.chat_history if casual else self.history
        try:
            text, call = self.model.ask(social_prompt or question, () if facts or social_prompt else history, facts,
                                        answer=True, casual=casual)
            call["purpose"] = "Write reply"
            calls.append(call)
        except (OSError, RuntimeError):
            if not facts:
                raise
            text = ""
        if not text or text[-1] not in ".?!" or not consistent(text, facts):
            text = (facts[-1] if facts else "I'm listening. What would you like to talk about?" if casual
                    else "What would you like me to check on the test stream?")
            source = "board" if facts else "harness"
        if self.pending and "approve" not in text.lower():
            text = "I can propose that change. Use the approval button to apply it on the board."
            source = "harness"
        if casual:
            self.chat_history = (history + [(question, text)])[-2:]
        else:
            self.history = (history + [(question, text)])[-2:]
        response = {"answer": text, "reply_source": source, "calls": calls, "observations": facts}
        if captures:
            response.update({key: captures[-1].get(key) for key in ("before", "after", "trace_labels")})
        return response
