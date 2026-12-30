# SPDX-License-Identifier: Apache-2.0
"""Passive FCAPZ acquisition on the two bn3 AXI4 memory masters."""
from contextlib import ExitStack
from dataclasses import dataclass
import mmap
import os
import re
import time
import numpy as np
from board_agent import DebugCores
from debug_train import residual_normalized, tokens

BASE = 0xA0038000
DEPTH = 64
PRE = 8
CLOCK_MHZ = 250
PROBE_BANKS = ("HP1 read", "HP3 read", "HP1 write", "HP3 write")

@dataclass(frozen=True)
class Plan:
    bank: int
    mask: int
    value: int
    trigger: str

PLANS = {
    "hp1_read": Plan(0, 3, 3, "ARVALID and ARREADY"),
    "hp3_read": Plan(1, 3, 3, "ARVALID and ARREADY"),
    "hp1_wait": Plan(0, 0x2c, 0x28, "Outstanding read, RREADY, no RVALID"),
    "hp3_wait": Plan(1, 0x2c, 0x28, "Outstanding read, RREADY, no RVALID"),
    "hp1_write": Plan(2, 3, 3, "AWVALID and AWREADY"),
    "hp3_write": Plan(3, 3, 3, "AWVALID and AWREADY"),
}
CHOICES = (*PLANS, "finish")
COUNTER_BANK = 4
COUNTER_METRICS = (
    "read_requests", "read_address_stall_cycles", "read_beats",
    "read_response_wait_cycles", "read_backpressure_cycles",
    "write_requests", "write_address_stall_cycles", "write_beats",
    "write_backpressure_cycles",
)
COUNTER_SLOTS = 2 * (1 + 2 * len(COUNTER_METRICS))
COUNTER_PLANS = {
    **PLANS,
    "hp1_rblock": Plan(0, 0xc, 4, "RVALID and no RREADY"),
    "hp3_rblock": Plan(1, 0xc, 4, "RVALID and no RREADY"),
    "hp1_arblock": Plan(0, 3, 1, "ARVALID and no ARREADY"),
    "hp3_arblock": Plan(1, 3, 1, "ARVALID and no ARREADY"),
    "hp1_awblock": Plan(2, 3, 1, "AWVALID and no AWREADY"),
    "hp3_awblock": Plan(3, 3, 1, "AWVALID and no AWREADY"),
    "hp1_wblock": Plan(2, 0xc, 4, "WVALID and no WREADY"),
    "hp3_wblock": Plan(3, 0xc, 4, "WVALID and no WREADY"),
}
COUNTER_CHOICES = (*COUNTER_PLANS, "finish")
PLAN_METRIC = {
    "read": "read_requests", "wait": "read_response_wait_cycles",
    "rblock": "read_backpressure_cycles", "arblock": "read_address_stall_cycles",
    "write": "write_requests", "awblock": "write_address_stall_cycles",
    "wblock": "write_backpressure_cycles",
}

REQUEST = re.compile(r"\b(ddr|hp[13]|accelerator|memory bandwidth|axi transactions?|your inference|inference speed|your (speed|performance))\b", re.I)


def decode(words, bank):
    read = bank < 2
    result = {"cycles": len(words), "address_requests": [], "address_stall_cycles": 0,
              "data_beats": 0, "data_wait_cycles": 0, "data_backpressure_cycles": 0,
              "response_errors": 0, "completed_bursts": 0}
    for i, (low, high) in enumerate(words):
        if low & 3 == 3:
            address = ((low >> 28) << 36) | (high << 4)
            length = (low >> (8 if read else 9)) & (255 if read else 63)
            req_id = (low >> (16 if read else 15)) & 63
            result["address_requests"].append({"cycle": i, "address": f"0x{address:010x}",
                                                "beats": length + 1, "id": req_id})
        result["address_stall_cycles"] += (low & 3 == 1)
        result["data_beats"] += (low & 12 == 12)
        if read:
            result["data_wait_cycles"] += (low & 0x2c == 0x28)
            result["data_backpressure_cycles"] += (low & 12 == 4)
            result["response_errors"] += (low & 12 == 12 and bool(low & 0xc0))
            result["completed_bursts"] += (low & 0x1c == 0x1c)
        else:
            result["data_wait_cycles"] += (low & 0x0800000c == 0x08000008)
            result["data_backpressure_cycles"] += (low & 12 == 4)
            result["response_errors"] += (low & 0x60 == 0x60 and bool(low & 0x180))
            result["completed_bursts"] += (low & 0x60 == 0x60)
    return result


def summary(stats, bank):
    n = stats["cycles"]
    requests = len(stats["address_requests"])
    return (f"{requests} accepted addresses, {stats['data_beats']}/{n} data beats, "
            f"{stats['address_stall_cycles']} address-blocked cycles, "
            f"{stats['data_wait_cycles']} {'read-response wait' if bank < 2 else 'outstanding-write/no-WVALID'} cycles, "
            f"{stats['data_backpressure_cycles']} backpressure cycles, "
            f"{stats['response_errors']} response errors.")


class AcceleratorELA:
    def __init__(self):
        self.resources = ExitStack()
        try:
            fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
            self.resources.callback(os.close, fd)
            self.mapping = self.resources.enter_context(mmap.mmap(fd, 0x1000, offset=BASE))
            mux_width = self.read(0xd0)
            if self.read(0) & 0xffff != 0x4c41 or [self.read(i) for i in (12, 16)] != [64, DEPTH] or mux_width not in (256, 320):
                raise RuntimeError("Expected accelerator ELA is absent")
            self.has_counters = mux_width == 320
        except BaseException:
            self.resources.close()
            raise

    def read(self, offset):
        return DebugCores.read(self.mapping, offset)

    def write(self, offset, value):
        DebugCores.write(self.mapping, offset, value)

    def wait(self, mask, value):
        deadline = time.monotonic() + 0.25
        while self.read(8) & mask != value:
            if time.monotonic() >= deadline:
                raise TimeoutError("Accelerator ELA status timeout")
            time.sleep(0.001)

    def capture(self, choice, workload):
        plan = COUNTER_PLANS[choice]
        record = {"choice": choice, "bank": plan.bank, "probe": PROBE_BANKS[plan.bank],
                  "trigger": plan.trigger, "mask": plan.mask, "value": plan.value,
                  "pretrigger": PRE, "posttrigger": DEPTH-PRE-1, "clock_mhz": CLOCK_MHZ,
                  "matched": False}
        self.wait(0x10, 0)
        self.write(4, 2)
        self.wait(0x1f, 0)
        config = ((0xac, plan.bank), (0x14, PRE), (0x18, DEPTH-PRE-1),
                  (0x20, 1), (0x24, plan.value), (0x28, plan.mask))
        for offset, value in config:
            self.write(offset, value)
        for offset, value in config:
            if self.read(offset) != value:
                raise RuntimeError("Accelerator ELA configuration mismatch")
        self.write(4, 1)
        try:
            self.wait(0x11, 1)
            record["workload"] = workload()
            try:
                self.wait(0x1c, 4)
            except TimeoutError:
                record["summary"] = "No matching transaction during the inference workload."
                return record
            if self.read(0x1c) != DEPTH:
                raise RuntimeError("Unexpected accelerator capture length")
            words = [[self.read(0x100 + i*8), self.read(0x104 + i*8)] for i in range(DEPTH)]
            if words[PRE][0] & plan.mask != plan.value:
                raise RuntimeError("Accelerator capture trigger mismatch")
            stats = decode(words, plan.bank)
            record.update(matched=True, words=words, stats=stats, summary=summary(stats, plan.bank))
            return record
        finally:
            self.write(4, 2)
            self.wait(0x1f, 0)

    def read_counters(self):
        if not self.has_counters:
            raise RuntimeError("Full-inference counter bank is absent")
        self.wait(0x10, 0)
        self.write(4, 2)
        self.wait(0x1f, 0)
        config = ((0xac, COUNTER_BANK), (0x14, 0), (0x18, DEPTH-1),
                  (0x20, 1), (0x24, 0), (0x28, 0))
        for offset, value in config:
            self.write(offset, value)
        for offset, value in config:
            if self.read(offset) != value:
                raise RuntimeError("Counter acquisition configuration mismatch")
        self.write(4, 1)
        try:
            self.wait(0x1c, 4)
            if self.read(0x1c) != DEPTH:
                raise RuntimeError("Incomplete counter snapshot")
            words = [[self.read(0x100+i*8), self.read(0x104+i*8)] for i in range(DEPTH)]
            snapshot = decode_counter_snapshot(words)
            snapshot["words"] = words
            return snapshot
        finally:
            self.write(4, 2)
            self.wait(0x1f, 0)

    def close(self):
        self.resources.close()


def prompt(question, history):
    evidence = ", ".join(f"{c['choice']}:{'hit' if c['matched'] else 'miss'}"
                         for c in history) or "none"
    return f"Bonsai accelerator AXI DDR investigation. Captures: {evidence}. User: {question}\nNext probe:"


def features(residual, history, scale):
    outcome = {c["choice"]: 1 if c["matched"] else -1 for c in history}
    return np.concatenate((residual_normalized(residual), scale * np.array(
        [outcome.get(c, 0) for c in PLANS], dtype=np.float32)))


def allowed(classes, history, question=""):
    used = {c["choice"] for c in history}
    matched = {c["choice"] for c in history if c["matched"]}
    # User-requested transaction direction restricts the tools. With a general
    # DDR investigation, the learned head can choose both reads and writes.
    write = bool(re.search(r"\b(writes?|write[- ]data|AWVALID|BRESP)\b", question, re.I))
    read = bool(re.search(r"\b(reads?|read[- ]data|ARVALID|RVALID|DDR stalls|response wait)\b", question, re.I))
    candidates = [c for c in PLANS if c not in used and
                  (not write or read or c.endswith("_write")) and
                  (not read or write or not c.endswith("_write"))]
    if not candidates:
        candidates = [c for c in PLANS if c not in used]
    # A requested port is honored for the first view. Independent evidence
    # from its peer is required before concluding a comparative diagnosis.
    if not history:
        ports = re.findall(r"\bHP([13])\b", question, re.I)
        if len(set(ports)) == 1:
            target = "hp" + ports[0]
            scoped = [c for c in candidates if c.startswith(target)]
            if scoped:
                candidates = scoped
    elif len({c[:3] for c in matched}) == 1:
        peer = [c for c in candidates if c[:3] not in {v[:3] for v in matched}]
        if peer:
            candidates = peer
    can_finish = len(matched) >= 2 and len({c[:3] for c in matched}) >= 2 or len(history) >= 3
    return np.array([c in candidates or c == "finish" and can_finish for c in classes])


class AcceleratorPolicy:
    def __init__(self, board, weights, token_port):
        self.board, self.token_port = board, token_port
        with np.load(weights) as model:
            self.weights, self.bias = model["weights"], model["bias"]
            self.classes, self.scale = model["classes"], float(model["scale"])
        if set(self.classes) != set(CHOICES):
            raise ValueError("Accelerator policy action mismatch")

    def choose(self, question, history):
        ids = tokens(self.token_port, prompt(question, history))
        if len(ids) > 128:
            raise ValueError("Accelerator investigation exceeds model context")
        start = time.monotonic()
        residual = self.board.read(ids)
        scores = self.weights @ features(residual, history, self.scale) + self.bias
        scores = np.where(allowed(self.classes, history, question), scores, -np.inf)
        probability = np.exp(scores - scores.max())
        probability /= probability.sum()
        index = int(scores.argmax())
        elapsed = time.monotonic() - start
        return str(self.classes[index]), {"purpose": "Choose accelerator AXI probe", "prompt_tokens": len(ids),
            "session_ms": elapsed*1000, "prompt_tok_s": len(ids)/elapsed, "output_tokens": 1,
            "confidence": float(probability[index]), "selected_tool": str(self.classes[index])}


def decode_counter_snapshot(words):
    if len(words) != DEPTH:
        raise ValueError("Incomplete full-inference capture")
    halves = {}
    common = words[0][1] & ~63
    if common >> 20 != 0xc37 or not common & (1 << 11) or common & ((1 << 10) | (1 << 9) | (1 << 6)):
        raise ValueError("Counter snapshot is active, incomplete, invalid, or overflowed")
    previous = None
    for low, high in words:
        slot = high & 63
        if high & ~63 != common or low >> 16 or slot >= COUNTER_SLOTS:
            raise ValueError("Counter snapshot has inconsistent metadata")
        if previous is not None and slot != (previous + 1) % COUNTER_SLOTS:
            raise ValueError("Counter snapshot is missing a slot")
        if slot in halves and halves[slot] != low:
            raise ValueError("Frozen counter value changed during acquisition")
        halves[slot] = low
        previous = slot
    if len(halves) != COUNTER_SLOTS:
        raise ValueError("Counter snapshot does not contain every metric")
    counts = [halves[i] | (halves[i+1] << 16) for i in range(0, COUNTER_SLOTS, 2)]
    cycles = counts[0]
    if not cycles:
        raise ValueError("No completed accelerator session")
    ports = {}
    for i, name in enumerate(("HP1", "HP3")):
        stats = dict(zip(COUNTER_METRICS, counts[1 + i*len(COUNTER_METRICS):1 + (i+1)*len(COUNTER_METRICS)]))
        stats["response_error"] = bool(common & (1 << (8-i)))
        if any(v > cycles for v in stats.values()) or (
            stats["read_beats"] + stats["read_response_wait_cycles"] + stats["read_backpressure_cycles"] > cycles
        ) or stats["read_requests"] + stats["read_address_stall_cycles"] > cycles or (
            stats["write_beats"] + stats["write_backpressure_cycles"] > cycles
        ) or stats["write_requests"] + stats["write_address_stall_cycles"] > cycles:
            raise ValueError("Counter totals disagree with session cycle count")
        ports[name] = stats
    return {"epoch": (common >> 12) & 255, "cycles": cycles, "clock_mhz": CLOCK_MHZ, "ports": ports}


def validate_session(before, snapshot, workload):
    if snapshot["epoch"] != (before["epoch"] + 1) & 255:
        raise RuntimeError("Counter snapshot does not belong to the measured inference")
    if any(port["response_error"] for port in snapshot["ports"].values()):
        raise RuntimeError("An AXI response error occurred during the full inference")
    engine = workload.get("counters")
    if not engine or not engine["engine_cycles"]:
        raise RuntimeError("Inference engine cycle measurement is absent")
    # The transport window includes segment-table copy and synchronization.
    # A bounded setup allowance proves that the acquisition spans one session.
    if not 0 <= snapshot["cycles"] - 2*engine["engine_cycles"] <= 4096:
        raise RuntimeError("Transport and engine session durations disagree")
    return snapshot


def port_percentages(snapshot, name):
    stats = snapshot["ports"][name]
    n = snapshot["cycles"]
    return {metric: 100 * stats[metric] / n for metric in COUNTER_METRICS}


def bandwidth(snapshot, name, direction):
    # 128-bit AXI at 250 MHz: one accepted beat transfers 16 bytes.
    return snapshot["ports"][name][direction + "_beats"] * 16 * CLOCK_MHZ / (1000 * snapshot["cycles"])


STALL_METRICS = ("read_response_wait_cycles", "read_backpressure_cycles",
                 "read_address_stall_cycles", "write_address_stall_cycles",
                 "write_backpressure_cycles")


def full_summary(snapshot):
    parts = []
    for name in ("HP1", "HP3"):
        p = port_percentages(snapshot, name)
        parts.append(f"{name}: {bandwidth(snapshot,name,'read'):.2f} GB/s read ({p['read_beats']:.1f}% of cycles), "
                     f"{p['read_response_wait_cycles']:.1f}% read-response wait, "
                     f"{p['read_backpressure_cycles']:.3f}% read backpressure, "
                     f"{p['read_address_stall_cycles']:.1f}% AR blocked.")
    return " ".join(parts)


def counter_prompt(question, history, snapshot):
    # Numerical counters and capture outcomes enter the policy as typed features.
    # Use the model residual to encode the user's diagnostic intent.
    return f"FPGA accelerator DDR and AXI debugging. User: {question}\nRequested diagnostic:"


def counter_features(residual, history, snapshot, scale):
    outcome = {h["choice"]: 1 if h["matched"] else -1 for h in history}
    typed = []
    for name in ("HP1", "HP3"):
        percentages = port_percentages(snapshot, name)
        typed.extend(percentages[m]/100 for m in (*STALL_METRICS, "read_beats", "write_beats"))
    typed.extend(outcome.get(c, 0) for c in COUNTER_PLANS)
    return np.concatenate((residual_normalized(residual), scale*np.asarray(typed, dtype=np.float32)))


def counter_allowed(classes, question, history, snapshot):
    used = {c["choice"] for c in history}
    matched = {c["choice"][:3] for c in history if c["matched"]}
    write = bool(re.search(r"\b(writes?|write[- ]data|AWVALID|BRESP)\b", question, re.I))
    read = bool(re.search(r"\b(reads?|read[- ]data|ARVALID|RVALID|DDR stalls|response wait)\b", question, re.I))
    candidates = []
    for choice in COUNTER_PLANS:
        port, kind = choice.split("_")
        if choice in used or not snapshot["ports"][port.upper()][PLAN_METRIC[kind]]:
            continue
        write_plan = kind in ("write", "awblock", "wblock")
        if (write and not read and not write_plan) or (read and not write and write_plan):
            continue
        candidates.append(choice)
    if not history:
        ports = set(re.findall(r"\bHP([13])\b", question, re.I))
        if len(ports) == 1:
            scoped = [c for c in candidates if c.startswith("hp" + next(iter(ports)))]
            if scoped:
                candidates = scoped
    elif len(matched) == 1:
        peer = [c for c in candidates if c[:3] not in matched]
        if peer:
            candidates = peer
    may_finish = len(matched) >= 2 or len(history) >= 3 or not candidates
    return np.asarray([c in candidates or c == "finish" and may_finish for c in classes])


class CounterPolicy:
    def __init__(self, board, weights, token_port):
        self.board, self.token_port = board, token_port
        with np.load(weights) as model:
            self.weights, self.bias = model["weights"], model["bias"]
            self.classes, self.scale = model["classes"], float(model["scale"])
        if set(self.classes) != set(COUNTER_CHOICES):
            raise ValueError("Counter-aware tool policy has incompatible actions")

    def choose(self, question, history, snapshot):
        ids = tokens(self.token_port, counter_prompt(question, history, snapshot))
        if len(ids) > 128:
            raise ValueError("Counter investigation exceeds Bonsai context")
        start = time.monotonic()
        residual = self.board.read(ids)
        scores = self.weights @ counter_features(residual, history, snapshot, self.scale) + self.bias
        scores = np.where(counter_allowed(self.classes, question, history, snapshot), scores, -np.inf)
        probabilities = np.exp(scores-scores.max())
        probabilities /= probabilities.sum()
        index = int(scores.argmax())
        elapsed = time.monotonic()-start
        return str(self.classes[index]), {"purpose": "Choose AXI probe from full-inference counters",
            "selected_tool": str(self.classes[index]), "prompt_tokens": len(ids), "output_tokens": 1,
            "session_ms": elapsed*1000, "prompt_tok_s": len(ids)/elapsed,
            "confidence": float(probabilities[index])}
