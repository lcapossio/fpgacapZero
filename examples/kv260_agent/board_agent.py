# SPDX-License-Identifier: Apache-2.0
"""Capture, diagnose and verify a demo stream using the local Tagent server."""

import argparse
from contextlib import ExitStack
import ctypes
from dataclasses import asdict
import json
import mmap
import os
from pathlib import Path
import socket
import sys
import time

from evidence import DEFAULT_REQUEST, Evidence, PAUSED, STOPPED, action_ids, verify_recovery

CONTROL = 0xA0010000
SAMPLE = 0xA0020000
EIO = 0xA0030000
WINDOW = 16
MAX_WINDOW = 32
FAULTS = {"healthy": 0, "paused": PAUSED, "stopped": STOPPED, "both": PAUSED | STOPPED}


class CaptureTriggerTimeout(TimeoutError):
    """The armed ELA did not complete a capture in its allotted time."""


class DebugCores:
    def __init__(self, maps):
        self.control, self.samples, self.eio = maps
        if self.read(self.control, 0) & 0xffff != 0x4c41:
            raise RuntimeError("ELA is absent at the demo address")
        if self.read(self.eio, 0) & 0xffff != 0x494f:
            raise RuntimeError("EIO is absent at the demo address")

    @staticmethod
    def read(mapping, offset):
        return ctypes.c_uint32.from_buffer(mapping, offset).value

    @staticmethod
    def write(mapping, offset, value):
        ctypes.c_uint32.from_buffer(mapping, offset).value = value

    def wait(self, mask, value):
        deadline = time.monotonic() + 0.2
        while (self.read(self.control, 0x08) & mask) != value:
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for ELA")
            time.sleep(0.001)

    def status(self):
        return self.read(self.eio, 0x10)

    def capture(self, window=WINDOW, *, bank=0, pretrigger=0, mask=0, value=0):
        if not 1 <= window <= self.read(self.control, 0x10) or not 0 <= pretrigger < window:
            raise ValueError("Invalid ELA capture window")
        if bank < 0 or bank >= max(1, self.read(self.control, 0xd0) // 32):
            raise ValueError("Unavailable ELA probe bank")
        if not 0 <= mask <= 0xffffffff or not 0 <= value <= 0xffffffff or value & ~mask:
            raise ValueError("Invalid ELA trigger comparator")
        self.wait(0x10, 0)  # no command in flight
        self.write(self.control, 0x04, 2)  # RESET
        self.wait(0x1f, 0)
        config = ((0xac, bank), (0x14, pretrigger), (0x18, window - pretrigger - 1),
                  (0x20, 1), (0x24, value), (0x28, mask))
        for offset, setting in config:
            self.write(self.control, offset, setting)
        for offset, setting in config:
            if self.read(self.control, offset) != setting:
                raise RuntimeError(f"ELA configuration readback differs at {offset:#x}")
        self.write(self.control, 0x04, 1)  # ARM
        try:
            self.wait(0x1c, 4)  # DONE, no overflow, command settled
        except TimeoutError as error:
            self.write(self.control, 0x04, 2)
            self.wait(0x1f, 0)
            raise CaptureTriggerTimeout("No matching ELA capture completed") from error
        if self.read(self.control, 0x1c) != window:
            raise RuntimeError("Unexpected ELA capture length")
        words = [self.read(self.samples, 0x100 + i * 4) for i in range(window)]
        if words[pretrigger] & mask != value:
            raise RuntimeError("Captured trigger sample does not match the ELA comparator")
        return words, self.status()

    def inject(self, modes):
        self.write(self.eio, 0x100, modes)

    def recover(self, action, evidence):
        control = self.read(self.eio, 0x100)
        observed = int(evidence.paused) | (int(evidence.stopped) << 1)
        if (control & 3) != observed or not evidence.allows_write(action):
            raise RuntimeError("Current EIO state and capture do not justify the selected write")
        clear = PAUSED if action == "resume_consumer" else STOPPED
        self.write(self.eio, 0x100, control & ~clear)


def choose(server, tokenizer, evidence, request):
    options = action_ids(tokenizer)
    info = server.info()
    ids = tokenizer.encode(evidence.prompt(request))
    if len(ids) >= info["ctx"]:
        raise ValueError("Request and capture exceed the Bonsai context")
    mask = [0] * ((info["voc"] + 31) // 32)
    for token in options:
        mask[token // 32] |= 1 << (token % 32)
    server.mask(" ".join(f"{word:x}" for word in mask))
    try:
        token, _, _, latency = server.step(0, ids)
    except (OSError, RuntimeError, ValueError):
        print(json.dumps({"bonsai_error": True}), flush=True)
        raise
    finally:
        server.unmask()
    return options[token], latency, len(ids)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True, help="Tagent staging directory on the board")
    parser.add_argument("--socket", type=Path, required=True, help="local bonsai3_bench serve socket")
    fixture = parser.add_mutually_exclusive_group()
    fixture.add_argument("--fault", choices=FAULTS, help="optional fixture setting before capture")
    fixture.add_argument("--fixture-only", choices=FAULTS, help="set the fixture without diagnosing it")
    fixture.add_argument("--capture-only", type=int, metavar="CYCLES", help="read an ELA trace without inference")
    fixture.add_argument("--status-only", action="store_true", help="read the current EIO status")
    parser.add_argument("--inspect-only", action="store_true", help="diagnose without applying a recovery")
    parser.add_argument("--request", default=DEFAULT_REQUEST)
    args = parser.parse_args()
    if args.capture_only is not None and not 2 <= args.capture_only <= MAX_WINDOW:
        parser.error(f"capture length must be between 2 and {MAX_WINDOW} cycles")

    import fcntl

    with ExitStack() as stack:
        lock = stack.enter_context(open("/run/lock/fcapz-agent-demo.lock", "a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
        stack.callback(os.close, fd)
        maps = [stack.enter_context(mmap.mmap(fd, 0x1000, offset=base)) for base in (CONTROL, SAMPLE, EIO)]
        cores = DebugCores(maps)
        if args.fixture_only is not None:
            cores.inject(FAULTS[args.fixture_only])
            return 0
        if args.status_only:
            print(json.dumps({"status": cores.status()}), flush=True)
            return 0
        if args.capture_only is not None:
            words, status = cores.capture(args.capture_only)
            print(json.dumps({"capture": words, "evidence": asdict(Evidence.from_words(words, status))}), flush=True)
            return 0

        sys.path.insert(0, str(args.stage.resolve()))
        from bonsai_tools import Server
        from tok import Tokenizer

        connection = stack.enter_context(socket.socket(socket.AF_UNIX))
        connection.settimeout(30)
        connection.connect(str(args.socket))
        server = Server(sock=connection)
        stack.callback(server.f.close)
        tokenizer = Tokenizer(args.stage / "tokenizer.json")
        if args.fault is not None:
            cores.inject(FAULTS[args.fault])

        for _ in range(2):
            before, status = cores.capture()
            evidence = Evidence.from_words(before, status)
            print(json.dumps({"capture": before, "evidence": asdict(evidence)}), flush=True)
            action, latency, prompt_tokens = choose(server, tokenizer, evidence, args.request)
            print(json.dumps({
                "agent_action": action, "session_ms": latency, "prompt_tokens": prompt_tokens,
            }), flush=True)
            if action != "inspect_again":
                break
        if action in ("resume_consumer", "start_source"):
            if args.inspect_only:
                print(json.dumps({"fix_available": evidence.allows_write(action)}), flush=True)
                return 0
            cores.recover(action, evidence)
            after, status = cores.capture()
            verified = verify_recovery(after, status)
            print(json.dumps({"capture_after": after, "recovery_verified": verified}), flush=True)
            return 0 if verified else 1
        if action == "report_healthy":
            healthy = verify_recovery(before, status)
            print(json.dumps({"healthy_verified": healthy}), flush=True)
            return 0 if healthy else 1
        return 2  # still insufficient evidence after one retry


if __name__ == "__main__":
    sys.exit(main())
