# SPDX-License-Identifier: Apache-2.0
"""JSON lines to the local bn3 Unix socket, running on the KV260 A53."""

import argparse
import json
import socket
import sys
import time


def infer(path, ids, count):
    if not ids or len(ids) + count > 128 or count < 0:
        raise ValueError("Invalid context length")
    with socket.socket(socket.AF_UNIX) as client:
        # 128 total tokens are comfortably below this budget on the 1.7B FPGA.
        # A missing completion must surface before the console's request timeout.
        deadline = time.monotonic() + 20
        client.settimeout(20)
        client.connect(path)
        with client.makefile("rwb") as stream:
            stream.write(("G 0 %d 151645 %s\n" % (count, " ".join(map(str, ids)))).encode())
            stream.flush()
            output = []
            while True:
                client.settimeout(max(0.001, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    raise TimeoutError("FPGA inference completion timed out")
                line = stream.readline().decode().split()
                if not line or line[0] == "ERR":
                    raise RuntimeError("FPGA session failed: " + " ".join(line))
                if line[0] == "T":
                    output.append(int(line[1]))
                elif line[0] == "E":
                    status, kvl, generated, fault = (int(v, 0) for v in line[1:5])
                    first, last, total = map(float, line[5:8])
                    stop, timeout, fault2 = (int(v, 0) for v in line[8:11])
                    if status & 0x400 or status & 6 != 6 or fault or fault2 or stop or timeout:
                        raise RuntimeError("FPGA session did not finish cleanly: " + " ".join(line))
                    if generated != len(output) or kvl != len(ids) + max(generated - 1, 0):
                        raise RuntimeError("FPGA session token counts disagree")
                    break
                else:
                    raise RuntimeError("Unexpected FPGA protocol line")
            result = {"tokens": output, "first_ms": first, "last_ms": last,
                      "total_ms": total, "status": status, "kvl": kvl}
            if len(line) >= 18:
                names = ("engine_cycles", "engine_words0", "engine_words1", "engine_input_stall_cycles",
                         "groups", "walks")
                result["counters"] = dict(zip(names, map(int, line[12:18])))
            if count == 0:
                deadline = time.monotonic() + 10
                stream.write(b"F\n")
                stream.flush()
                residual = []
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("FPGA residual read timed out")
                    client.settimeout(max(0.001, deadline - time.monotonic()))
                    line = stream.readline().decode().split()
                    if not line or line[0] == "ERR":
                        raise RuntimeError("FPGA residual read failed: " + " ".join(line))
                    if line[0] == "V":
                        residual.append(int(line[1]))
                    elif line[0] == "F" and int(line[1]) == len(residual) == 2048:
                        break
                    else:
                        raise RuntimeError("Unexpected FPGA residual line")
                result["residual"] = residual
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True)
    args = parser.parse_args()
    for line in sys.stdin:
        try:
            request = json.loads(line)
            ids, count = request["ids"], request["count"]
            if not all(isinstance(token, int) and 0 <= token < 151669 for token in ids):
                raise ValueError("Invalid token ID")
            result = infer(args.socket, ids, count)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            result = {"error": str(error)}
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
