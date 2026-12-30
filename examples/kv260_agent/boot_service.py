# SPDX-License-Identifier: Apache-2.0
"""Readiness and orderly shutdown hooks for the managed KV260 demo."""

import argparse
import fcntl
import json
from pathlib import Path
import socket
import time
from urllib.request import urlopen


def send(path, command):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(str(path))
        client.sendall(command + b"\n")
        return client.recv(256)


def wait_for(check, seconds, description):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.25)
    raise TimeoutError(description)


def stop(path, pid):
    if not pid or not path.is_socket():
        return
    with open("/run/lock/fcapz-agent-demo.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # The socket may close while we wait for a live request to release its lock.
        if path.is_socket() and send(path, b"Q").strip() != b"OK":
            raise RuntimeError("Bonsai did not acknowledge shutdown")
    wait_for(lambda: not Path(f"/proc/{pid}").exists(), 100, "The FPGA supervisor did not finish restoring the board")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("engine-ready", "web-ready", "stop"))
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--pid", type=int)
    args = parser.parse_args()
    path = args.stage / "bonsai.sock"
    if args.action == "engine-ready":
        wait_for(lambda: send(path, b"I").startswith(b"I "), 70, "Bonsai did not become ready")
    elif args.action == "web-ready":
        def ready():
            with urlopen("http://127.0.0.1:17462/api/status", timeout=3) as response:
                status = json.load(response)
            return status.get("managed") and status.get("state") == "ready"

        wait_for(ready, 15, "The managed web demo did not become ready")
        print("FCAPZ_DEMO_READY", flush=True)
    else:
        stop(path, args.pid)


if __name__ == "__main__":
    main()
