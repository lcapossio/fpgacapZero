# SPDX-License-Identifier: Apache-2.0
"""Existing debug console with bn3 inference over the KV260's board-local socket."""

import argparse
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import time

import numpy as np

import debug_live
from debug_live import Demo, Policy, SimulationHandler, decision_timing
from debug_train import post
from fpga_bridge import infer
from probe_investigation import PLANS, PROBE_BANKS, ProbePolicy, evidence_counts
import accelerator_investigation as accelerator
from debug_train import tokens


class Board:
    def __init__(self, host, stage, token_port):
        self.token_port = token_port
        self.host = host
        self.stage = stage
        self.process = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
             "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3", host,
             "python3", stage + "/fpga_bridge.py", "--socket", stage + "/bonsai.sock"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) if host else None

    def call(self, ids, count):
        if self.process is None:
            return infer(self.stage + "/bonsai.sock", ids, count)
        if self.process.poll() is not None:
            raise RuntimeError("KV260 SSH inference bridge disconnected")
        self.process.stdin.write(json.dumps({"ids": ids, "count": count}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("KV260 SSH inference bridge closed")
        result = json.loads(line)
        if "error" in result:
            raise RuntimeError(result["error"])
        return result

    def read(self, ids):
        result = self.call(ids, 0)
        self.prefill_ms = result["total_ms"]
        return np.asarray(result["residual"], dtype=np.float32) / 2048

    def complete(self, ids):
        maximum = min(48, 128 - len(ids))
        result = self.call(ids, maximum)
        output = result["tokens"]
        text = post(self.token_port, "detokenize", {"tokens": [v for v in output if v != 151645]}, timeout=10)["content"]
        first, last = result["first_ms"], result["last_ms"]
        return {"content": text, "stopped_limit": len(output) == maximum and output[-1] != 151645,
                "timings": {"predicted_n": len(output),
                            "prompt_per_second": len(ids) * 1000 / max(first, 1),
                            "predicted_per_second": (len(output) - 1) * 1000 / (last - first)
                            if len(output) > 1 and last > first else 0}}

    def close(self):
        if self.process is None:
            return
        self.process.stdin.close()
        self.process.wait(timeout=15)


class BoardDemo(Demo):
    def __init__(self, board, policy, audit, stream=None, probe_policy=None, accelerator_ela=None, accelerator_policy=None):
        self.simulated = stream is None
        self.capture_source = "FCAPZ simulator" if self.simulated else "FCAPZ ELA/EIO"
        super().__init__(policy, board.token_port, audit, stream=stream)
        self.board = board
        self.probe_policy = probe_policy
        self.accelerator_ela = accelerator_ela
        self.accelerator_policy = accelerator_policy
        self.explanation_policy = None
        self.reply_tuning = False
        self.raw_vocab_tuned = False
        self.decoder_lora_tuned = False
        self.attention_lora_tuned = False
        self.raw_reply_format = 1
        metadata = Path(board.stage, "bonsai.json")
        if board.process is None and metadata.is_file():
            model_info = json.loads(metadata.read_text())
            self.reply_tuning = "evidence_reply_tuning" in model_info
            self.raw_vocab_tuned = "raw_vocabulary_tuning" in model_info
            self.decoder_lora_tuned = "decoder_lora_tuning" in model_info
            self.attention_lora_tuned = "attention_lora_tuning" in model_info
            self.raw_reply_format = model_info.get("raw_vocabulary_tuning", {}).get("prompt_format", 1)
        self.comparison = None
        self.shared_measurements = None

    def status(self):
        status = super().status()
        status["comparison_available"] = self.comparison is not None
        status["evidence_reply_tuned"] = self.reply_tuning
        status["grounded_explanation"] = self.explanation_policy is not None
        status["raw_vocab_tuned"] = self.raw_vocab_tuned
        status["decoder_lora_tuned"] = self.decoder_lora_tuned
        status["attention_lora_tuned"] = self.attention_lora_tuned
        status["hardware_inference"] = True
        status["agent_on_board"] = self.board.process is None
        status["hardware_capture"] = not self.simulated
        status["autonomous_ela"] = self.probe_policy is not None
        status["accelerator_debug"] = self.accelerator_ela is not None
        if self.accelerator_ela is not None:
            status["accelerator_probes"] = accelerator.PROBE_BANKS
            status["accelerator_sample_mhz"] = accelerator.CLOCK_MHZ
            status["accelerator_counters"] = self.accelerator_ela.has_counters
            if self.accelerator_ela.has_counters:
                status["counter_metrics"] = accelerator.COUNTER_METRICS
        if self.probe_policy is not None:
            status["probe_banks"] = self.stream.probe_banks
            status["available_probes"] = PROBE_BANKS
        if self.board.process is not None and self.board.process.poll() is not None:
            status["state"] = "disconnected"
        if self.board.process is None and not Path(self.board.stage, "bonsai.sock").is_socket():
            status["state"] = "disconnected"
        return status

    def refine_evidence_reply(self, facts, ids, reply, calls, progress):
        if self.explanation_policy is None or not facts:
            return reply
        from grounded_reply import evidence_kind
        if evidence_kind(facts) is None:
            return reply
        progress("Bonsai is selecting a grounded explanation from the measured evidence…")
        decision = self.explanation_policy.choose(ids, facts)
        call = {k:v for k,v in decision.items() if k not in ("text","kind","choice","accepted")}
        call["engine"] = debug_live.ENGINE
        call["selected_explanation"] = decision["choice"]
        calls.append(call)
        reply["raw_text"] = reply["text"]
        if "warning" in reply:
            reply["raw_warning"] = reply.pop("warning")
        reply["text"] = decision["text"]
        reply["explanation_policy"] = {k:decision[k] for k in ("kind","choice","accepted","confidence")}
        if not decision["accepted"]:
            reply["warning"] = "The learned explanation choice disagreed with the capture. Showing measured evidence."
        return reply

    def compare(self, question, progress):
        if self.comparison is None:
            raise ValueError("Comparison is unavailable")
        return self.comparison.run(question, progress)

    def complete(self, ids):
        return self.board.complete(ids)

    def message(self, question, progress):
        if self.accelerator_ela is None or not accelerator.REQUEST.search(question):
            return super().message(question, progress)
        if self.accelerator_ela.has_counters:
            return self.investigate_full_inference(question, progress)
        self.pending = None
        history, calls = [], []
        step = 0
        # A short actual inference runs after each selected trigger is armed.
        workload_ids = tokens(self.board.token_port, "Explain AXI memory.")
        def workload():
            result = self.board.call(workload_ids, 3)
            first, last = result["first_ms"], result["last_ms"]
            output = len(result["tokens"])
            calls.append({"engine": debug_live.ENGINE, "purpose": "Run measured accelerator workload",
                          "prompt_tokens": len(workload_ids), "session_ms": result["total_ms"],
                          "output_tokens": output, "prompt_tok_s": len(workload_ids)*1000/max(first, 1),
                          "generation_tok_s": (output-1)*1000/(last-first)
                          if output > 1 and last > first else 0})
            return result
        for _ in range(4):
            progress("Bonsai is selecting an AXI memory probe…")
            choice, call = self.accelerator_policy.choose(question, history)
            call.setdefault("engine", debug_live.ENGINE)
            calls.append(call)
            if choice == "finish":
                self.activity(progress, step, f"{self.decision_actor} chose", "Finish investigation", "Summarize measured AXI evidence.")
                break
            plan = accelerator.PLANS[choice]
            self.activity(progress, step, f"{self.decision_actor} chose", accelerator.PROBE_BANKS[plan.bank],
                          f"{plan.trigger} · {decision_timing(call)}")
            progress("FCAPZ armed; running Bonsai's own FPGA inference…")
            capture = self.accelerator_ela.capture(choice, workload)
            history.append(capture)
            self.activity(progress, step+1, "FCAPZ ELA", capture["probe"], capture["summary"])
            step += 2
        matched = [c for c in history if c["matched"]]
        facts = " ".join(
            (f"{c['probe']}: {c['stats']['data_beats']}/{c['stats']['cycles']} data beats, "
             f"{c['stats']['data_wait_cycles']} {'response-wait' if c['bank'] < 2 else 'outstanding-write/no-WVALID'} cycles, "
             f"{c['stats']['data_backpressure_cycles']} backpressure cycles.")
            if c["matched"] else f"{c['probe']}: trigger did not occur."
            for c in history)
        counter = next((c["workload"].get("counters") for c in matched if "workload" in c), None)
        if counter and counter["engine_cycles"]:
            fraction = 100 * counter["engine_input_stall_cycles"] / counter["engine_cycles"]
            facts += (f" Engine input stalls {counter['engine_input_stall_cycles']}/"
                      f"{counter['engine_cycles']} cycles ({fraction:.3f}%) on one inference.")
        facts += " Each ELA window covers 256 ns at 250 MHz; wait counts apply to that window."
        result = {"answer": facts, "calls": calls, "fixture": self.fixture,
                  "reply_source": "board", "capture_source": "FCAPZ accelerator ELA",
                  "initial_action": "inspect_accelerator", "initial_route_source": "shared accelerator request router",
                  "selected_action": "inspect_accelerator", "accelerator_investigation": history,
                  "observations": [f"{c['probe']}: {c['summary']}" for c in history]}
        # Measurements are the answer; the learned head is responsible for the investigation.
        self.history.append((question, facts))
        with self.audit.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"question": question, **result}) + "\n")
        return result

    def investigate_full_inference(self, question, progress):
        self.pending = None
        calls, history = [], []
        ela = self.accelerator_ela
        # A fixed, representative full workload makes repeated measurements
        # comparable and leaves the model's tool-selection calls outside it.
        text = ("Explain how an FPGA accelerator uses AXI read and write transactions to fetch model weights "
                "and update its memory during inference. Describe the role of the memory controller, the two "
                "high performance memory ports, read response latency, burst transfers, data backpressure, "
                "and how measuring each interface can identify throughput limits in the design. "
                "Consider the effect of parallel memory accesses and the utilization of the transport channels.")
        workload_ids = tokens(self.board.token_port, text)[:64]
        if len(workload_ids) != 64:
            raise RuntimeError("Full-inference test prompt is not 64 tokens")
        def workload():
            result = self.board.call(workload_ids, 12)
            first, last, output = result["first_ms"], result["last_ms"], len(result["tokens"])
            result["prompt_tokens"] = len(workload_ids)
            result["requested_decode_tokens"] = 12
            calls.append({"engine": debug_live.ENGINE, "purpose": "Run full measured inference",
                          "prompt_tokens": len(workload_ids), "session_ms": result["total_ms"],
                          "output_tokens": output, "prompt_tok_s": len(workload_ids)*1000/max(first,1),
                          "generation_tok_s": (output-1)*1000/(last-first)
                          if output>1 and last>first else 0})
            return result

        progress("Reading the previous FCAPZ counter snapshot…")
        shared = self.shared_measurements
        if shared is not None and "baseline" in shared:
            baseline, baseline_workload, measurement_call = shared["baseline"]
            calls.append({**measurement_call, "evidence_reused": True})
            progress("Using the same measured full-inference snapshot…")
        else:
            before = ela.read_counters()
            progress("Running one full inference while FCAPZ counts every AXI beat and stall…",
                     debug_event={"kind": "measure"})
            baseline_workload = workload()
            progress("Reading frozen per-port counters from the completed inference…")
            baseline = accelerator.validate_session(before, ela.read_counters(), baseline_workload)
            baseline["workload"] = baseline_workload
            if shared is not None:
                shared["baseline"] = (baseline, baseline_workload, calls[-1])
        progress(debug_event={"kind": "baseline", "snapshot": baseline, "call": calls[-1]})
        self.activity(progress, 0, "FCAPZ counters", "Measure full inference",
                      accelerator.full_summary(baseline))
        step = 1
        for _ in range(4):
            progress(f"{self.decision_actor} is choosing a targeted probe from the full-inference evidence…",
                     debug_event={"kind": "reason"})
            choice, call = self.accelerator_policy.choose(question, history, baseline)
            call.setdefault("engine", debug_live.ENGINE)
            calls.append(call)
            if choice == "finish":
                self.activity(progress,step,f"{self.decision_actor} chose","Finish investigation",
                              "Use the cumulative counters and verified AXI waveforms.")
                break
            plan = accelerator.COUNTER_PLANS[choice]
            selection = {"choice": choice, "probe": accelerator.PROBE_BANKS[plan.bank],
                         "trigger": plan.trigger, "call": call}
            progress(debug_event={"kind": "selected", **selection})
            self.activity(progress,step,f"{self.decision_actor} chose",accelerator.PROBE_BANKS[plan.bank],
                          f"{plan.trigger} · {decision_timing(call)}")
            # Snapshot the previous epoch after policy inference, arm the raw ELA,
            # rerun exactly the same workload, then read its frozen full counters.
            progress("Reading the previous FCAPZ counter snapshot…")
            before = ela.read_counters()
            def armed_workload():
                # The acquisition backend calls this only after the arm readback passes.
                progress("FCAPZ armed; repeating the same full inference…",
                         debug_event={"kind": "armed", **selection})
                return workload()

            if shared is not None and choice in shared:
                saved, measurement_call = shared[choice]
                capture = {**saved, "evidence_reused": True}
                calls.append({**measurement_call, "evidence_reused": True})
            else:
                capture = ela.capture(choice, armed_workload)
                progress("Validating the completed inference counters against its ELA capture…")
                capture["full_session"] = accelerator.validate_session(before,ela.read_counters(),capture["workload"])
                if shared is not None:
                    shared[choice] = (capture, calls[-1])
            history.append(capture)
            progress(debug_event={"kind": "capture", "capture": capture, "call": calls[-1]})
            self.activity(progress,step+1,"FCAPZ ELA",capture["probe"],capture["summary"])
            step += 2
        cycle_seconds = baseline["cycles"] / (accelerator.CLOCK_MHZ*1e6)
        output = len(baseline_workload["tokens"])
        facts = (f"Full inference: 64 prompt tokens, {output} generated, {cycle_seconds:.3f} s. "
                 + accelerator.full_summary(baseline))
        labels = {
            "read_response_wait_cycles": "read-response wait while requests were outstanding",
            "read_backpressure_cycles": "accelerator-side read backpressure",
            "read_address_stall_cycles": "read-address acceptance stalls",
            "write_address_stall_cycles": "write-address acceptance stalls",
            "write_backpressure_cycles": "write-data backpressure",
        }
        dominant = max((baseline["ports"][port][metric], port, metric)
                       for port in ("HP1","HP3") for metric in accelerator.STALL_METRICS)
        if dominant[0]:
            facts += f" Largest measured AXI stall category: {dominant[1]} {labels[dominant[2]]}, {100*dominant[0]/baseline['cycles']:.1f}% of transport cycles."
        else:
            facts += " No AXI stalls were observed in the full session."
        engine = baseline_workload["counters"]
        read_rate = sum(accelerator.bandwidth(baseline, port, "read") for port in ("HP1", "HP3"))
        ceiling = 2 * 16 * accelerator.CLOCK_MHZ / 1000
        facts += (f" Combined reads: {read_rate:.2f} of {ceiling:.2f} GB/s AXI peak "
                  f"({100*read_rate/ceiling:.1f}%). Engine input stalls: "
                  f"{100*engine['engine_input_stall_cycles']/engine['engine_cycles']:.3f}%."
                  " Address stalls can overlap accepted read data, so their percentages cannot be added as lost throughput."
                  " These counters measure the accelerator's AXI interfaces.")
        if any(capture["matched"] for capture in history):
            facts += " Targeted waveforms accompany the investigation."
        elif history:
            facts += " None of the targeted triggers matched."
        else:
            facts += " No targeted capture was selected."
        result = {"answer": facts, "calls": calls, "fixture": self.fixture, "reply_source": "board",
                  "capture_source": "FCAPZ full-inference counters and ELA",
                  "initial_action": "inspect_accelerator", "initial_route_source": "shared accelerator request router",
                  "selected_action": "inspect_accelerator", "full_inference": baseline,
                  "accelerator_investigation": history,
                  "observations": [f"{c['probe']}: {c['summary']}" for c in history]}
        self.history.append((question,facts))
        with self.audit.open("a",encoding="utf-8") as stream:
            stream.write(json.dumps({"question":question,**result})+"\n")
        return result

    def investigate(self, question, observation, calls, progress, step):
        if self.probe_policy is None:
            return [], step
        history = []
        for _ in range(3):
            if self.stream.control != observation.control:
                raise RuntimeError("The fixture changed during the investigation; start a new capture")
            progress(f"{self.decision_actor} is choosing a more focused ELA capture…")
            selected, call = self.probe_policy.choose(question, evidence_counts(observation), history)
            call.setdefault("engine", debug_live.ENGINE)
            calls.append(call)
            if selected == "finish":
                self.activity(progress, step, f"{self.decision_actor} chose", "Finish investigation",
                              "Use the captured evidence to decide what to do next.")
                return history, step + 1
            plan = PLANS[selected]
            self.activity(progress, step, f"{self.decision_actor} chose", plan.label,
                          f"{plan.probe} · {plan.condition} · {plan.pretrigger} pre-trigger clocks")
            step += 1
            capture = self.stream.capture_plan(selected)
            if self.stream.control != observation.control:
                raise RuntimeError("The fixture changed during the investigation; start a new capture")
            history.append(capture)
            self.activity(progress, step, "FCAPZ ELA", plan.label, capture["summary"])
            step += 1
        return history, step


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", help="SSH target; omit when running on the KV260")
    p.add_argument("--stage", required=True)
    p.add_argument("--policy", required=True, type=Path)
    p.add_argument("--probe-policy", type=Path, help="learned ELA acquisition head")
    p.add_argument("--accelerator-policy", type=Path, help="learned accelerator ELA acquisition head")
    p.add_argument("--cpu-comparison", type=Path, help="trained CPU-only comparison weights")
    p.add_argument("--explanation-policy", type=Path, help="learned evidence-grounded explanation selection head")
    p.add_argument("--audit", required=True, type=Path)
    p.add_argument("--token-port", type=int, default=18567)
    p.add_argument("--port", type=int, default=17469)
    p.add_argument("--physical", action="store_true", help="use physical FCAPZ ELA/EIO on the KV260")
    args = p.parse_args()
    if args.physical and args.host:
        p.error("Physical capture requires running the agent on the KV260")
    if (args.probe_policy is not None or args.accelerator_policy is not None) and not args.physical:
        p.error("The ELA acquisition head requires the physical capture backend")
    debug_live.ENGINE = "Bonsai 1.7B · KV260 FPGA"
    board = Board(args.host, args.stage, args.token_port)
    stream = None
    accelerator_ela = None
    accelerator_policy = None
    try:
        # No ready console until both the real FPGA residual and tokenizer respond.
        start = time.monotonic()
        residual = board.read([151644, 872, 198, 9707])
        if residual.shape != (2048,) or not np.isfinite(residual).all() or not residual.any():
            raise RuntimeError("Invalid FPGA residual")
        print(f"FPGA residual verified live in {time.monotonic() - start:.2f}s", flush=True)
        post(args.token_port, "detokenize", {"tokens": [9707]}, timeout=10)
        policy = Policy(board, args.policy, args.token_port)
        probe_policy = None
        if args.physical:
            from physical_stream import PhysicalStream
            stream = PhysicalStream()
            words = stream.capture(32)
            print(f"FCAPZ physical capture verified: {stream.observe(words).brief()}", flush=True)
            if args.probe_policy is not None:
                if stream.probe_banks != 2:
                    raise RuntimeError("The expected two-bank ELA probe mux is absent")
                probe_policy = ProbePolicy(board, args.probe_policy, args.token_port)
                print("Autonomous ELA probe and trigger policy ready", flush=True)
            if args.accelerator_policy is not None:
                accelerator_ela = accelerator.AcceleratorELA()
                if accelerator_ela.has_counters:
                    initial = accelerator_ela.read_counters()
                    accelerator_policy = accelerator.CounterPolicy(board, args.accelerator_policy, args.token_port)
                    print(f"Counter snapshot verified: epoch {initial['epoch']}, {initial['cycles']} transport cycles", flush=True)
                else:
                    accelerator_policy = accelerator.AcceleratorPolicy(board, args.accelerator_policy, args.token_port)
                print("Accelerator ELA verified at 250 MHz; both DDR ports available", flush=True)
        with ThreadingHTTPServer(("127.0.0.1", args.port), SimulationHandler) as server:
            server.demo = BoardDemo(board, policy, args.audit, stream=stream, probe_policy=probe_policy,
                                    accelerator_ela=accelerator_ela, accelerator_policy=accelerator_policy)
            if args.explanation_policy is not None:
                from grounded_reply import ExplanationPolicy
                server.demo.explanation_policy = ExplanationPolicy(board, args.explanation_policy)
            if args.cpu_comparison is not None:
                if stream is None or probe_policy is None or accelerator_ela is None or not accelerator_ela.has_counters:
                    p.error("Comparison requires the physical two-bank instrumented accelerator")
                from comparison_session import ComparisonSession
                server.demo.comparison = ComparisonSession(server.demo, args.policy, args.probe_policy,
                                                           args.accelerator_policy, args.cpu_comparison)
            server.host = f"127.0.0.1:{args.port}"
            print(f"KV260 FPGA inference console: http://{server.host}/", flush=True)
            server.serve_forever()
    finally:
        if accelerator_ela is not None:
            accelerator_ela.close()
        if stream is not None:
            stream.close()
        board.close()


if __name__ == "__main__":
    main()
