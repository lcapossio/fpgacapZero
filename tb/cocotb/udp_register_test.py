# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Shared UDP register link checks for the Verilog and VHDL adapters.

``udp_register_vectors`` replays the stimulus and expected replies of
tb/gen_udp_reg_vectors.py (the ones tb/fcapz_udp_reg_iface_tb.sv runs on the
Verilog), whose replies come from the software responder.  It keeps that
testbench's checks: a register model that returns a read's data only
RD_WAIT clocks after reg_rd_en, receive bytes with random gaps, random reply
back-pressure under which the reply must hold its byte, flag, length, sum and
destination, and resets that land part way through a request.

``udp_tx_frame_frames`` checks fcapz_udp_tx_frame's Ethernet, IPv4 and UDP
headers against frames built here with the standard library.

Each loop samples the design at the falling clock edge, when everything has
settled, and changes what the testbench drives just after the rising edge,
like the SystemVerilog testbench's nonblocking assignments.
"""

from __future__ import annotations

import os
import random
import struct
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tb"))

from gen_udp_reg_vectors import (  # noqa: E402
    FORCED_CYCLE_COUNT, build, init_word,
)

# Per target: (RD_WAIT, WINDOW, PACKED_EN, BATCH_EN, STREAM_EN);
# SESSION_TIMEOUT is the generator's.  sim/run_cocotb.py builds each target
# with these.
CONFIGS = {
    "fcapz_udp_reg_iface": (2, 4, 1, 1, 1),
    "fcapz_udp_reg_iface_rdwait3": (3, 4, 1, 1, 1),
    "fcapz_udp_reg_iface_w1": (2, 1, 1, 1, 1),
    "fcapz_udp_reg_iface_w8": (2, 8, 1, 1, 1),
    "fcapz_udp_reg_iface_nopacked": (2, 4, 0, 1, 1),
    "fcapz_udp_reg_iface_nobatch": (2, 4, 1, 0, 0),
}
MAX_ERRORS = 20


def u(sig) -> int:
    return int(sig.value)


def ep_ip(ep: int) -> int:
    return 0xC0A8_8901 + (ep % 16)        # 192.168.137.(1+ep)


def ep_port(ep: int) -> int:
    return 50000 + (ep % 16)


def ep_mac(ep: int) -> int:
    return 0x02_00_00_00_10_00 + ep


def fold_sum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\x00"
    s = sum(struct.unpack(f">{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return s


class Bench:
    """The register model, the reply monitor and mid-request resets."""

    def __init__(self, dut, rd_wait: int, window: int) -> None:
        self.dut = dut
        self.rd_wait = rd_wait
        self.wmask = window - 1
        self.ext_base = 512 * window        # the two stream buffers
        self.rng = random.Random(0xACE1_2026)
        self.errors: list[str] = []
        self.mem = [init_word(i) for i in range(16384)]
        self.wr_count = 0
        self.rd_count = 0
        self.rd_pipe = 0            # bit n: a read issued n+1 clocks ago
        self.rd_value = 0
        self.rd_addr_held = 0
        self.rdata_driven = None
        # reply monitor
        self.replies: list[tuple[bytes, int, int, int, int, int]] = []
        self.taken = 0
        self.in_rep = False
        self.cur: list[int] = []
        self.cur_meta = None
        self.tx_ready = 0
        self.tx_hold = False
        self.held = None            # (data, last) waiting for tx_ready
        # resets
        self.rst = 1
        self.rx_valid = 0           # what the driver drives
        self.rst_armed = False
        self.rst_counting = False
        self.rst_in = 0
        self.rst_hold = 0
        self.mid_resets = 0

    def fail(self, what: str) -> None:
        self.errors.append(what)
        self.dut._log.error("FAIL: %s", what)
        assert len(self.errors) <= MAX_ERRORS, "too many failures"

    def set_rst(self, value: int) -> None:
        self.rst = value
        self.dut.rst.value = value

    async def run(self) -> None:
        dut = self.dut
        rd_mask = (1 << self.rd_wait) - 1
        while True:
            await FallingEdge(dut.clk)
            dut.cycle_cnt.value = FORCED_CYCLE_COUNT

            # ---- reply monitor ----
            tx_valid = u(dut.tx_valid)
            if tx_valid or self.held is not None:
                tx_data, tx_last = u(dut.tx_data), u(dut.tx_last)
            if self.held is not None and not self.rst and (
                    not tx_valid or (tx_data, tx_last) != self.held):
                self.fail("reply byte changed while waiting for tx_ready")
            self.held = (tx_data, tx_last) if tx_valid and not self.tx_ready and \
                not self.rst else None
            if tx_valid:
                meta = (u(dut.tx_len), u(dut.tx_sum), u(dut.tx_dst_ip),
                        u(dut.tx_dst_port), u(dut.tx_dst_mac))
                if self.in_rep and meta != self.cur_meta:
                    self.fail("tx_len, tx_sum or tx_dst changed during a reply")
                if self.tx_ready:
                    if not self.in_rep:
                        self.in_rep = True
                        self.cur = []
                        self.cur_meta = meta
                    self.cur.append(tx_data)
                    if tx_last:
                        self.in_rep = False
                        self.replies.append((bytes(self.cur), *self.cur_meta))
            if self.rst:
                self.in_rep = False
            if self.tx_hold:
                next_ready = 0
            else:
                next_ready = int(self.rng.getrandbits(2) != 0)

            # A reply's destination words never change while the transmitter
            # reads them: words 376 to 379 of the slot being sent.
            # A stream buffer is never written while it is being sent.
            if not self.rst and u(dut.ram_we) and u(dut.tstate) != 0:
                waddr = u(dut.ram_waddr)
                if u(dut.tstate) == 1 and not u(dut.t_scr) and not u(dut.t_ext) and \
                        (waddr >> 9) == (u(dut.t_idx) & self.wmask) and \
                        376 <= (waddr & 0x1FF) <= 379:
                    self.fail("reply destination rewritten while being read")
                if u(dut.t_ext) and waddr >= self.ext_base and \
                        (waddr - self.ext_base) >> 9 == (u(dut.t_idx) & 1):
                    self.fail("stream buffer written while being sent")

            # ---- register model ----
            wr_en, rd_en = u(dut.reg_wr_en), u(dut.reg_rd_en)
            pending = self.rd_pipe & rd_mask
            if wr_en or rd_en or pending:
                addr = u(dut.reg_addr)
                if wr_en and rd_en:
                    self.fail("read and write in the same clock")
                if wr_en:
                    self.mem[addr >> 2] = u(dut.reg_wdata)
                    self.wr_count += 1
                if rd_en:
                    if pending:
                        self.fail("read issued before the last one was sampled")
                    self.rd_value = self.mem[addr >> 2] ^ ((addr & 3) << 30)
                    self.rd_addr_held = addr
                    self.rd_count += 1
                elif pending and addr != self.rd_addr_held:
                    self.fail("reg_addr changed during a read")
            self.rd_pipe = ((self.rd_pipe << 1) | rd_en) & ((2 << self.rd_wait) - 1)

            # ---- a reset part way through a request ----
            fire = release = False
            if self.rst_hold:
                self.rst_hold -= 1
                release = self.rst_hold == 0
            else:
                if self.rst_armed and self.rx_valid:
                    self.rst_counting = True
                if self.rst_counting:
                    if self.rst_in == 0:
                        self.rst_armed = self.rst_counting = False
                        fire = True
                        self.rst_hold = 3
                    else:
                        self.rst_in -= 1

            await RisingEdge(dut.clk)
            if next_ready != self.tx_ready:
                self.tx_ready = next_ready
                dut.tx_ready.value = next_ready
            # Data only in the clock RD_WAIT after reg_rd_en; garbage otherwise.
            if self.rd_pipe >> (self.rd_wait - 1) & 1:
                rdata = self.rd_value
            else:
                rdata = self.rng.getrandbits(32) ^ 0xBAD0_0BAD
            dut.reg_rdata.value = rdata
            if fire:
                self.set_rst(1)
            if release:
                self.set_rst(0)
                self.wr_count = self.rd_count = 0
                self.mid_resets += 1


class Driver:
    def __init__(self, dut, bench: Bench, vec: list[int]) -> None:
        self.dut = dut
        self.b = bench
        self.vec = vec
        self.vp = 0

    def v16(self, p: int) -> int:
        return self.vec[p] << 8 | self.vec[p + 1]

    def v32(self, p: int) -> int:
        return int.from_bytes(bytes(self.vec[p:p + 4]), "big")

    async def step(self) -> None:
        await RisingEdge(self.dut.clk)

    def idle(self) -> bool:
        d = self.dut
        return (u(d.state) == 0 and u(d.tstate) == 0 and u(d.rq_cnt) == 0 and
                u(d.desc_cnt) == 0 and not u(d.rx_cmt) and not self.b.in_rep)

    async def wait_idle(self) -> None:
        while not self.idle():
            await self.step()
        await ClockCycles(self.dut.clk, 3)

    def set_rx_valid(self, value: int) -> None:
        self.b.rx_valid = value
        self.dut.rx_valid.value = value

    async def send_req(self) -> None:
        d, vec, vp, rng = self.dut, self.vec, self.vp, self.b.rng
        ep, opts, length = vec[vp + 1], vec[vp + 2], self.v16(vp + 7)
        if not opts & 4:
            await self.wait_idle()
        # opts bit 3: the first byte on the clock right after the last
        # datagram's last byte.
        if not opts & 8:
            await self.step()
        d.rx_src_mac.value = ep_mac(ep)
        d.rx_src_ip.value = ep_ip(ep)
        d.rx_src_port.value = ep_port(ep)
        d.rx_dst_port.value = self.v16(vp + 3)
        d.rx_udp_length.value = self.v16(vp + 5)
        for k in range(length):
            gap = 0 if (k == 0 and opts & 8) else rng.getrandbits(3)
            self.set_rx_valid(0)
            for _ in range(gap):
                d.rx_err.value = rng.getrandbits(1)     # must only matter with rx_last
                d.rx_bcast.value = rng.getrandbits(1)
                await self.step()
            last = int(k == length - 1)
            d.rx_data.value = vec[vp + 9 + k]
            self.set_rx_valid(1)
            d.rx_last.value = last
            d.rx_err.value = (opts & 1) if last else rng.getrandbits(1)
            d.rx_bcast.value = (opts >> 1 & 1) if last else rng.getrandbits(1)
            await self.step()
        self.set_rx_valid(0)
        d.rx_last.value = 0
        self.vp = vp + 9 + length

    async def check_reply(self) -> None:
        b, vec, vp = self.b, self.vec, self.vp
        ep, length, want_sum = vec[vp + 1], self.v16(vp + 2), self.v16(vp + 4)
        want = bytes(vec[vp + 6:vp + 6 + length])
        t = 0
        while len(b.replies) == b.taken and t < 400_000:
            await self.step()
            t += 1
        if len(b.replies) == b.taken:
            b.fail("expected a reply, none came")
        else:
            data, tx_len, tx_sum, dip, dport, dmac = b.replies[b.taken]
            b.taken += 1
            if data != want:
                diff = [k for k in range(min(len(data), length)) if data[k] != want[k]]
                b.fail(f"reply: {len(data)} bytes, want {length}; first differing "
                       f"bytes {diff[:8]}")
            if tx_len != length:
                b.fail(f"tx_len {tx_len} want {length}")
            if tx_sum != want_sum or tx_sum != fold_sum(want):
                b.fail(f"tx_sum {tx_sum:04x} want {want_sum:04x}")
            if (dip, dport, dmac) != (ep_ip(ep), ep_port(ep), ep_mac(ep)):
                b.fail(f"reply sent to {dmac:012x} {dip:08x}:{dport}, want endpoint {ep:02x}")
        self.vp = vp + 6 + length

    async def run(self) -> tuple[int, int]:
        b, vec = self.b, self.vec
        nreq = nrep = 0
        while vec[self.vp] != 0xFF:
            vp = self.vp
            rec = vec[vp]
            before = len(b.errors)
            if rec == 0x01:
                await self.send_req()
                nreq += 1
            elif rec == 0x02:
                await self.check_reply()
                nrep += 1
            elif rec == 0x03:
                await ClockCycles(self.dut.clk, 4000)
                if len(b.replies) != b.taken or b.in_rep:
                    b.fail("unexpected reply")
                    b.taken = len(b.replies)
                self.vp += 1
            elif rec == 0x04:
                await self.wait_idle()
                if (b.wr_count, b.rd_count) != (self.v16(vp + 1), self.v16(vp + 3)):
                    b.fail(f"register-bus activity: writes {b.wr_count} want "
                           f"{self.v16(vp + 1)}, reads {b.rd_count} want {self.v16(vp + 3)}")
                b.wr_count = b.rd_count = 0
                self.vp += 5
            elif rec == 0x05:
                await ClockCycles(self.dut.clk, self.v32(vp + 1))
                self.vp += 5
            elif rec == 0x06:
                await self.step()
                b.set_rst(1)
                await ClockCycles(self.dut.clk, 3)
                b.set_rst(0)
                await self.step()
                self.vp += 1
            elif rec == 0x07:
                b.tx_hold = bool(vec[vp + 1] & 1)
                self.vp += 2
            elif rec == 0x08:
                b.rst_in = self.v32(vp + 1)
                b.rst_armed = True
                self.vp += 5
            else:
                raise AssertionError(f"bad vector record {rec:02x} at {vp}")
            if len(b.errors) != before:
                self.dut._log.error("  (at record offset %d)", vp)
        if b.rst_armed:
            b.fail("a RESET_DURING never fired")
        return nreq, nrep


@cocotb.test()
async def udp_register_vectors(dut):
    target = os.environ.get("FCAPZ_COCOTB_TARGET", "fcapz_udp_reg_iface")
    rd_wait, window, packed, batch, stream = CONFIGS[target]
    vec = build(window=window, packed=bool(packed), batch=bool(batch), stream=bool(stream))

    for name in ("rx_data", "rx_valid", "rx_last", "rx_err", "rx_bcast", "rx_src_mac",
                 "rx_src_ip", "rx_src_port", "rx_dst_port", "rx_udp_length", "tx_ready",
                 "reg_rdata"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    bench = Bench(dut, rd_wait, window)
    cocotb.start_soon(bench.run())

    await ClockCycles(dut.clk, 5)
    bench.set_rst(0)
    await ClockCycles(dut.clk, 5)
    nreq, nrep = await Driver(dut, bench, vec).run()
    assert not bench.errors, f"{len(bench.errors)} failures, first: {bench.errors[0]}"
    dut._log.info("PASS: RD_WAIT=%d WINDOW=%d PACKED_EN=%d BATCH_EN=%d STREAM_EN=%d, "
                  "%d requests, %d replies, %d mid-request resets", rd_wait, window, packed,
                  batch, stream, nreq, nrep, bench.mid_resets)


# ---- fcapz_udp_tx_frame ----

OUR_MAC = 0x02_0A_35_00_00_01
OUR_IP = 0xC0A8_8902
OUR_PORT = 0xFCA0


def ip_checksum(header: bytes) -> int:
    return ~fold_sum(header) & 0xFFFF


def expected_frame(payload: bytes, dst_mac: int, dst_ip: int, dst_port: int,
                   ip_id: int) -> bytes:
    """The frame fcapz_udp_tx_frame must send, built from the RFCs."""
    eth = dst_mac.to_bytes(6, "big") + OUR_MAC.to_bytes(6, "big") + b"\x08\x00"
    ip = struct.pack(">BBHHHBBH4s4s", 0x45, 0, 20 + 8 + len(payload), ip_id, 0x4000,
                     64, 17, 0, OUR_IP.to_bytes(4, "big"), dst_ip.to_bytes(4, "big"))
    ip = ip[:10] + struct.pack(">H", ip_checksum(ip)) + ip[12:]
    udp = struct.pack(">HHHH", OUR_PORT, dst_port, 8 + len(payload), 0)
    pseudo = ip[12:20] + struct.pack(">BBH", 0, 17, 8 + len(payload))
    csum = ip_checksum(pseudo + udp + payload) or 0xFFFF
    udp = udp[:6] + struct.pack(">H", csum)
    return eth + ip + udp + payload


@cocotb.test()
async def udp_tx_frame_frames(dut):
    rng = random.Random(0x5EED_F00D)
    dut.our_mac.value = OUR_MAC
    dut.our_ip.value = OUR_IP
    dut.our_port.value = OUR_PORT
    for name in ("s_data", "s_valid", "s_last", "s_len", "s_sum", "s_dst_mac",
                 "s_dst_ip", "s_dst_port", "m_tready"):
        getattr(dut, name).value = 0
    dut.rst.value = 1
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await ClockCycles(dut.clk, 3)
    dut.rst.value = 0

    # The adapter never sends an empty payload.  Lengths around the edges,
    # then random ones.
    lengths = [1, 2, 3, 7, 8, 9, 1472] + [rng.randrange(1, 600) for _ in range(40)]
    frames = []
    for length in lengths:
        payload = bytes(rng.getrandbits(8) for _ in range(length))
        frames.append((payload, rng.getrandbits(48), rng.getrandbits(32),
                       rng.getrandbits(16)))
    # One payload whose UDP checksum computes to zero, so it is sent as FFFF:
    # its last two bytes cancel the rest of the sum.
    payload, dmac, dip, dport = frames[4]           # 8 bytes, even
    rest = (OUR_IP.to_bytes(4, "big") + dip.to_bytes(4, "big") +
            struct.pack(">BBHHHHH", 0, 17, 16, OUR_PORT, dport, 16, 0) + payload[:-2])
    fix = ~fold_sum(rest) & 0xFFFF
    frames[4] = (payload[:-2] + fix.to_bytes(2, "big"), dmac, dip, dport)
    assert expected_frame(frames[4][0], dmac, dip, dport, 0)[40:42] == b"\xff\xff"

    got_frames: list[bytes] = []
    cur: list[int] = []
    ready = 0
    for ip_id, (payload, dmac, dip, dport) in enumerate(frames):
        dut.s_len.value = len(payload)
        dut.s_sum.value = fold_sum(payload)
        dut.s_dst_mac.value = dmac
        dut.s_dst_ip.value = dip
        dut.s_dst_port.value = dport
        k = 0
        valid = 0
        while True:
            # drive the source: hold the byte until it is taken
            if not valid and k < len(payload) and rng.getrandbits(3):
                valid = 1
            dut.s_valid.value = valid
            dut.s_data.value = payload[k] if k < len(payload) else 0
            dut.s_last.value = int(k == len(payload) - 1)
            await FallingEdge(dut.clk)
            m_valid, s_ready = u(dut.m_tvalid), u(dut.s_ready)
            if m_valid and ready:
                cur.append(u(dut.m_tdata))
                if u(dut.m_tlast):
                    got_frames.append(bytes(cur))
                    cur = []
            took = valid and s_ready
            next_ready = int(rng.getrandbits(2) != 0)
            await RisingEdge(dut.clk)
            ready = next_ready
            dut.m_tready.value = ready
            if took:
                k += 1
                valid = 0
                if k == len(payload):
                    break
        dut.s_valid.value = 0
        want = expected_frame(payload, dmac, dip, dport, ip_id & 0xFFFF)
        got = got_frames[-1] if got_frames else b""
        assert got == want, (
            f"frame {ip_id} ({len(payload)} bytes): got {got[:48].hex()} want "
            f"{want[:48].hex()}")
        await ClockCycles(dut.clk, rng.randrange(0, 4))
    dut._log.info("PASS: %d frames", len(got_frames))
