# SPDX-License-Identifier: Apache-2.0
"""Real FCAPZ ELA samples and EIO-controlled AXI-Stream test circuit."""

from contextlib import ExitStack
import mmap
import os

from board_agent import CONTROL, SAMPLE, EIO, CaptureTriggerTimeout, DebugCores
from debug_dataset import observe_words
from probe_investigation import PLANS, summarize


class PhysicalStream:
    def __init__(self):
        import fcntl

        self.resources = ExitStack()
        try:
            lock = self.resources.enter_context(open("/run/lock/fcapz-agent-demo.lock", "a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
            self.resources.callback(os.close, fd)
            maps = [self.resources.enter_context(mmap.mmap(fd, 0x1000, offset=address))
                    for address in (CONTROL, SAMPLE, EIO)]
            self.cores = DebugCores(maps)
            self.probe_banks = max(1, self.cores.read(self.cores.control, 0xd0) // 32)
            self.last_control = None
        except BaseException:
            self.resources.close()
            raise

    @property
    def control(self):
        return self.cores.read(self.cores.eio, 0x100) & 0xff

    @control.setter
    def control(self, value):
        if not 0 <= value <= 0x3f:
            raise ValueError("Invalid AXI-Stream fixture control")
        self.cores.inject(value)
        if self.control != value:
            raise RuntimeError("FCAPZ EIO control readback differs from the request")

    def capture(self, cycles):
        control = self.control
        words, status = self.cores.capture(cycles)
        if self.control != control or status & 3 != control & 3:
            raise RuntimeError("FCAPZ fixture changed during the capture")
        if len(words) != cycles:
            raise RuntimeError("FCAPZ returned an incomplete capture")
        self.last_control = control
        return words

    def observe(self, words):
        if self.last_control is None:
            raise RuntimeError("No FCAPZ capture available")
        return observe_words(words, self.last_control)

    def capture_plan(self, choice):
        plan = PLANS[choice]
        if plan.bank >= self.probe_banks:
            raise RuntimeError("Requested probe bank is absent from this bitstream")
        control = self.control
        result = {"choice": choice, "probe": plan.probe, "bank": plan.bank,
                  "trigger": plan.condition, "mask": plan.mask, "value": plan.value,
                  "pretrigger": plan.pretrigger, "posttrigger": 31 - plan.pretrigger,
                  "matched": False}
        try:
            words, status = self.cores.capture(32, bank=plan.bank, pretrigger=plan.pretrigger,
                                               mask=plan.mask, value=plan.value)
        except CaptureTriggerTimeout:
            if self.control != control:
                raise RuntimeError("FCAPZ fixture changed during the trigger wait")
            result["summary"] = "Trigger did not occur before the ELA timeout."
            return result
        if self.control != control or status & 3 != control & 3:
            raise RuntimeError("FCAPZ fixture changed during the triggered capture")
        if plan.bank == 1 and any(word >> 8 & 0x3f != control for word in words):
            raise RuntimeError("Captured state bits disagree with EIO control")
        result.update(matched=True, words=words, summary=summarize(words, plan),
                      trigger_sample=words[plan.pretrigger])
        return result

    def close(self):
        self.resources.close()
