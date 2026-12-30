# SPDX-License-Identifier: Apache-2.0
"""Isolate inference, idle ELA readout and combined capture on the physical board."""
import argparse
import json
from pathlib import Path
import time

from accelerator_investigation import AcceleratorELA, validate_session
from debug_train import tokens
from fpga_bridge import infer


def mark(message, **fields):
    print(json.dumps({"phase":message,"monotonic":time.monotonic(),**fields}),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--idle-seconds", type=int, default=60)
    args = parser.parse_args()
    text = ("Explain how an FPGA accelerator uses AXI read and write transactions to fetch model weights "
            "and update its memory during inference. Describe the role of the memory controller, the two "
            "high performance memory ports, read response latency, burst transfers, data backpressure, "
            "and how measuring each interface can identify throughput limits in the design. "
            "Consider the effect of parallel memory accesses and the utilization of the transport channels.")
    ids = tokens(18567,text)[:64]
    assert len(ids) == 64
    path = str(args.stage/"bonsai.sock")
    def workload():
        return infer(path,ids,12)

    expected = None
    for i in range(12):
        mark("inference_begin",index=i)
        result=workload()
        if expected is None: expected=result["tokens"]
        assert result["tokens"] == expected and len(expected)==12
        mark("inference_end",index=i,ms=result["total_ms"])

    ela = AcceleratorELA()
    try:
        mark("idle_counter_begin")
        original=ela.read_counters()
        for _ in range(32):
            snapshot=ela.read_counters()
            assert all(snapshot[k]==original[k] for k in ("epoch","cycles","ports"))
        mark("idle_counter_end",epoch=original["epoch"])
        for i, choice in enumerate(("hp1_arblock","hp3_arblock","hp1_wait","hp3_wait",
                                   "hp1_read","hp3_read")):
            mark("combined_begin",index=i,choice=choice)
            before=ela.read_counters()
            capture=ela.capture(choice,workload)
            snapshot=validate_session(before,ela.read_counters(),capture["workload"])
            assert capture["matched"] and capture["workload"]["tokens"]==expected
            assert all(snapshot["ports"][p][m]==original["ports"][p][m]
                       for p in ("HP1","HP3") for m in ("read_requests","read_beats","write_requests","write_beats"))
            mark("combined_end",index=i,choice=choice,epoch=snapshot["epoch"])
        mark("idle_begin",seconds=args.idle_seconds)
        time.sleep(args.idle_seconds)
        mark("idle_end")
        before=ela.read_counters()
        result=workload()
        validate_session(before,ela.read_counters(),result)
        assert result["tokens"]==expected
        mark("BOARD_RELIABILITY_PASS",inferences=19,idle_snapshots=32)
    finally:
        ela.close()


if __name__ == "__main__":
    main()
