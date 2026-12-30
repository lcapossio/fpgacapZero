# SPDX-License-Identifier: Apache-2.0
"""Keep the KV260 demo's two loopback forwards available and log health."""
import argparse
import json
import subprocess
import time
from urllib.request import urlopen


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def status(port):
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as response:
            info = json.load(response)
        return (info.get("state"), info.get("operation_busy"), info.get("operation_phase"))
    except OSError:
        return ("unreachable", False, None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Previously verified KV260 SSH address")
    parser.add_argument("--web-port", type=int, default=17470)
    parser.add_argument("--token-port", type=int, default=18567)
    args = parser.parse_args()
    command = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
               "-o", "ExitOnForwardFailure=yes",
               "-L", f"127.0.0.1:{args.web_port}:127.0.0.1:{args.web_port}",
               "-R", f"127.0.0.1:{args.token_port}:127.0.0.1:{args.token_port}", args.host]
    delay = 1
    while True:
        process = subprocess.Popen(command, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log(f"Tunnel started pid={process.pid}")
        last = None
        try:
            while process.poll() is None:
                current = status(args.web_port)
                if current != last:
                    log(f"Console {current}")
                    last = current
                if current[0] == "ready":
                    delay = 1
                time.sleep(2)
            log(f"Tunnel exited {process.returncode}; reconnect in {delay}s")
        except KeyboardInterrupt:
            process.terminate()
            process.wait(timeout=10)
            return
        time.sleep(delay)
        delay = min(10, delay*2)


if __name__ == "__main__":
    main()
