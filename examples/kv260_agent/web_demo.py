# SPDX-License-Identifier: Apache-2.0
"""Loopback-only browser UI for the live KV260 demo."""

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import traceback

from bonsai_dialogue import Model
from dialogue_harness import Conversation

FAULTS = {"paused": "Receiver paused. Ask what’s wrong with the stream.",
          "stopped": "Sender stopped. Ask what’s wrong with the stream.",
          "both": "The test sender is stopped and the test receiver is paused.",
          "healthy": "Demo reset. The sender and receiver are running."}
STATIC = {
    "/": ("web_demo.html", "text/html; charset=utf-8"),
    "/bard0-logo.png": ("bard0-logo.png", "image/png"),
}


def trace_summary(words):
    accepted = [(word >> 2) & 0xFFFF for word in words if word & 3 == 3]
    valid = sum(bool(word & 1) for word in words)
    ready = sum(bool(word & 2) for word in words)
    text = (f"Capture of {len(words)} cycles: TVALID high in {valid}, TREADY high in {ready}, "
            f"{len(accepted)} transfers.")
    if accepted:
        text += f" First accepted sequence {accepted[0]}, last {accepted[-1]}."
    return text


def report(events):
    before = next(event for event in reversed(events) if "evidence" in event)
    evidence = before["evidence"]
    calls = [event for event in events if "agent_action" in event]
    action = calls[-1]["agent_action"]
    observed = f"The capture saw {evidence['transfers']} transfers in {evidence['samples']} clock cycles."
    fix_available = any(event.get("fix_available") for event in events)
    recovery = next((event for event in events if "capture_after" in event), {})
    healthy = any(event.get("healthy_verified") for event in events)
    outcome = observed

    if recovery:
        change = "Receiver resumed." if action == "resume_consumer" else "Sender restarted."
        did = "I resumed the receiver." if action == "resume_consumer" else "I restarted the sender."
        after = recovery["capture_after"]
        accepted = sum(word & 3 == 3 for word in after)
        outcome = (f"{change} Transfers per capture went from {evidence['transfers']} of {evidence['samples']} "
                   f"to {accepted} of {len(after)} clock cycles.")
        if recovery["recovery_verified"]:
            answer = f"{did} A fresh capture confirmed {accepted} beats went through in order."
            outcome += " Sequence verified."
        else:
            answer = f"{did} The fresh capture did not confirm that the stream recovered."
            outcome += " Recovery unverified."
    elif healthy:
        answer = f"The stream is healthy. {observed} The beats arrived in order."
        outcome = f"Stream flowing. {observed}"
    elif fix_available:
        cause = ("The sender has data waiting, but the receiver is paused."
                 if action == "resume_consumer" else "The receiver is ready, but the sender is stopped.")
        answer = f"{cause} {observed} A guarded repair is available."
        fault = "Receiver paused." if action == "resume_consumer" else "Sender stopped."
        outcome = f"{fault} {observed}"
    elif action == "inspect_again":
        cause = "The sender is stopped and the receiver is paused. " if evidence["paused"] and evidence["stopped"] else ""
        answer = f"{cause}Two captures did not identify a single guarded repair. The controls stayed as they were."
        outcome = f"{cause}The cause needs a closer look. {observed}"
    else:
        answer = f"{observed} The hardware evidence did not confirm a repair."

    explanation = [observed]
    if evidence["valid"] and evidence["stalled"] == evidence["valid"]:
        explanation.append("The sender signaled it had data, and the receiver never accepted it.")
    elif evidence["ready"] and not evidence["valid"]:
        explanation.append("The receiver signaled it was ready, and the sender offered no data.")
    if recovery.get("recovery_verified"):
        explanation.append("After the repair, both sides signaled a transfer and the sequence numbers advanced in order.")
    return {
        "answer": answer, "explanation": " ".join(explanation), "fix": fix_available,
        "recovered": recovery.get("recovery_verified", False),
        "before": before["capture"], "after": recovery.get("capture_after"), "calls": calls,
        "activity_summary": outcome,
    }


class Demo:
    def __init__(self, stage, log_start, unit, managed=False):
        self.stage = stage
        self.socket = stage / "bonsai.sock"
        self.log_start = log_start
        self.unit = unit
        self.managed = managed
        self.engine_inode = None
        self.fixture = "healthy"
        self.traces = []
        self.conversation = Conversation(Model(stage, self.socket), self.tool)
        self.ending = False

    def status(self):
        if self.managed:
            inode = self.listening_inode()
            if inode != self.engine_inode:
                self.engine_inode = inode
                self.fixture = "healthy"
                self.traces.clear()
                self.conversation.clear()
            return {"state": "ready" if inode is not None else "starting", "fixture": self.fixture, "managed": True}
        if self.log_start is None:
            return {"state": "standby", "fixture": self.fixture}
        with (self.stage / "run.log").open() as log:
            log.seek(self.log_start)
            lines = log.read()
        if "TSLM_RESTORE OK\n" in lines:
            state = "ended"
        elif "TSLM_RUN_RESULT " in lines:
            state = "error"
        elif self.ending or "TSLM_BENCH exit=" in lines:
            state = "restoring"
        else:
            state = "ready" if self.socket.is_socket() else "starting"
        return {"state": state, "fixture": self.fixture}

    def listening_inode(self):
        # A socket pathname can outlive its listener after a process crash.
        for line in Path("/proc/net/unix").read_text().splitlines()[1:]:
            fields = line.split(maxsplit=7)
            if len(fields) == 8 and fields[7] == str(self.socket) and int(fields[3], 16) & 0x10000:
                return int(fields[6])
        return None

    def command(self, *args):
        result = subprocess.run(
            [sys.executable, str(self.stage / "board_agent.py"), "--stage", str(self.stage),
             "--socket", str(self.socket), *args], capture_output=True, text=True, timeout=75,
        )
        events = [json.loads(line) for line in result.stdout.splitlines()]
        expected = (result.returncode == 0 or (result.returncode == 2 and events
                    and events[-1].get("agent_action") == "inspect_again")
                    or (result.returncode == 1 and events
                    and ("healthy_verified" in events[-1] or "recovery_verified" in events[-1])))
        if not expected:
            print(result.stderr.rstrip(), file=sys.stderr, flush=True)
            raise RuntimeError("The board could not complete that operation.")
        return events

    def set_fixture(self, fixture):
        self.conversation.pending = None
        self.command("--fixture-only", fixture)
        self.fixture = fixture
        return {"answer": FAULTS[fixture], "fixture": fixture}

    def tool(self, name):
        fixture = {"pause": "paused", "stop": "stopped", "both": "both", "reset": "healthy"}.get(name)
        if fixture is not None:
            return self.set_fixture(fixture)
        if name == "status":
            status = self.command("--status-only")[0]["status"]
            sender = "stopped" if status & 2 else "running"
            receiver = "paused" if status & 1 else "running"
            return {"answer": f"Live status: sender {sender}, receiver {receiver}, "
                              f"16-bit transfer counter {status >> 16} (wraps at 65,536)."}
        if name == "history":
            if not self.traces:
                return {"answer": "No captures have been made in this session."}
            summaries = [trace_summary(trace) for trace in self.traces]
            return {"answer": "Saved traces, oldest first: " + " ".join(summaries),
                    "activity_summary": f"Saved captures available: {len(self.traces)}.",
                    "before": self.traces[-2] if len(self.traces) >= 2 else self.traces[-1],
                    "after": self.traces[-1] if len(self.traces) >= 2 else None,
                    "trace_labels": ["Earlier capture", "Latest capture"]}
        if name in ("capture", "capture32"):
            captured = self.command("--capture-only", "32" if name == "capture32" else "16")[0]["capture"]
            accepted = sum(word & 3 == 3 for word in captured)
            result = {"answer": trace_summary(captured), "before": captured,
                      "activity_summary": f"{accepted} transfers in {len(captured)} clock cycles."}
        elif name in ("diagnose", "repair"):
            events = self.command("--inspect-only") if name == "diagnose" else self.command()
            result = report(events)
            if result["recovered"]:
                self.fixture = "healthy"
        else:
            raise ValueError("Unknown board operation.")
        self.traces.extend(result[key] for key in ("before", "after") if result.get(key) is not None)
        self.traces = self.traces[-3:]
        return result

    def message(self, text, progress):
        return {**self.conversation.message(text, progress), "fixture": self.fixture}

    def approve(self, request_id, progress):
        return {**self.conversation.approve(request_id, progress), "fixture": self.fixture}

    def end(self):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(self.socket))
            client.sendall(b"Q\n")
            client.recv(32)
        self.ending = True

    def start(self):
        active = subprocess.run(["systemctl", "is-active", "fcapz-prototype.service", self.unit],
                                capture_output=True, text=True, timeout=5)
        if self.socket.is_socket() or any(state in {"active", "activating", "deactivating"}
                                          for state in active.stdout.splitlines()):
            raise RuntimeError("The previous board session is still closing.")
        log = self.stage / "run.log"
        log.touch(exist_ok=True)
        log_start = log.stat().st_size
        subprocess.run([
            "systemd-run", "--quiet", "--collect", f"--unit={self.unit}", "--property=TimeoutStopSec=150",
            f"--setenv=TSLM_STAGE={self.stage}", "--setenv=BONSAI_IDLE=600",
            sys.executable, str(self.stage / "run_board.py"),
        ], check=True, timeout=10)
        self.log_start = log_start
        self.fixture = "healthy"
        self.traces.clear()
        self.conversation.clear()
        self.ending = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send(self, status, body, content_type="application/json"):
        if content_type == "application/json":
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            self.send(403, {"error": "Open the demo from its local address."})
        elif self.path in STATIC:
            filename, content_type = STATIC[self.path]
            self.send(200, Path(__file__).with_name(filename).read_bytes(), content_type)
        elif self.path == "/api/status":
            self.send(200, self.server.demo.status())
        else:
            self.send(404, {"error": "This page is unavailable."})

    def stream_message(self, operation, text):
        request_id = self.headers.get("X-Request-Id", "")
        remember = getattr(self.server.demo, "remember_operation", None)
        recoverable = remember is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id)
        disconnected = False
        started = time.monotonic()
        frames = 0
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if recoverable:
            self.connection.settimeout(10)

        def emit(event):
            nonlocal disconnected, frames
            if disconnected:
                return False
            try:
                self.wfile.write(json.dumps(event).encode() + b"\n")
                self.wfile.flush()
                frames += 1
                return True
            except OSError:
                if not recoverable:
                    raise
                disconnected = True
                return False

        def complete(event):
            if recoverable:
                remember(request_id, event)
            delivered = emit(event)
            if recoverable:
                print(f"FCAPZ_WEB_COMPLETE id={request_id} elapsed_ms={(time.monotonic()-started)*1000:.0f} "
                      f"frames={frames} final_written={int(delivered)} error={int('error' in event)}",
                      flush=True)

        def progress(update=None, step=None, *, reply=None, debug_event=None, comparison_event=None):
            event = {}
            if update is not None:
                event["progress"] = update
                if hasattr(self.server.demo, "operation_phase"):
                    self.server.demo.operation_phase = update
                    print(f"FCAPZ_WEB_PHASE id={request_id} {update}", flush=True)
            if step is not None:
                event["activity"] = step
            if reply is not None:
                event["model_reply"] = reply
            if debug_event is not None:
                event["debug_event"] = debug_event
            if comparison_event is not None:
                event["comparison_event"] = comparison_event
            emit(event)

        try:
            result = operation(text, progress)
            complete({"result": result})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as error:
            complete({"error": str(error)})
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(str(error), file=sys.stderr, flush=True)
            complete({"error": "I couldn’t complete that request on the board. Check the demo status and try again."})
        except Exception:
            traceback.print_exc()
            complete({"error": "The agent encountered an unexpected error. Check the demo status and try again."})

    def do_POST(self):
        if (self.headers.get("Host") != self.server.host or
                self.headers.get("Origin") != f"http://{self.server.host}" or
                self.headers.get_content_type() != "application/json"):
            self.send(403, {"error": "Open the demo from its local address."})
            return
        demo = self.server.demo
        if demo.managed and self.path in ("/api/start", "/api/end"):
            self.send(409, {"error": "The board manages this demo automatically."})
            return
        allowed = {"standby", "ended", "error"} if self.path == "/api/start" else {"ready"}
        if demo.status()["state"] not in allowed:
            self.send(409, {"error": "The board isn’t ready. Check the status at the top."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
            if self.path in ("/api/message", "/api/compare"):
                text = data.get("message")
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 500:
                    raise ValueError
                operation = demo.message if self.path == "/api/message" else getattr(demo, "compare", None)
                if operation is None:
                    raise ValueError("Comparison is unavailable")
                self.stream_message(operation, text.strip())
                return
            elif self.path == "/api/apply":
                if not isinstance(data.get("id"), str):
                    raise ValueError
                self.stream_message(demo.approve, data["id"])
                return
            elif self.path == "/api/fixture" and data.get("fixture") in getattr(demo, "fixtures", FAULTS):
                result = demo.set_fixture(data["fixture"])
            elif self.path == "/api/end":
                demo.end()
                result = demo.status()
            elif self.path == "/api/start":
                demo.start()
                result = demo.status()
            else:
                raise ValueError
        except (ValueError, TypeError):
            self.send(400, {"error": "That request couldn’t be read. Try a short question about the stream."})
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.send(503, {"error": "The board couldn’t complete that request. Try again when it’s ready."})
        else:
            self.send(200, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log-start", type=int, help="attach to a supervisor run at this byte offset")
    parser.add_argument("--unit", default="fcapz-agent-console.service")
    parser.add_argument("--managed", action="store_true", help="the board's startup service owns the engine lifecycle")
    args = parser.parse_args()
    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.demo = Demo(args.stage, args.log_start, args.unit, managed=args.managed)
        server.host = f"127.0.0.1:{args.port}"
        server.serve_forever()


if __name__ == "__main__":
    main()
