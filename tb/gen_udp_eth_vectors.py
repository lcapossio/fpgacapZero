#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Write the frames for tb/fcapz_udp_eth_tb.sv.

The testbench runs Ethernet frames through emacZero's net_rx, the UDP
register adapter, the reply framer and a real fcapz_debug_multi_core (one ELA,
one EIO).  This script builds the request frames and the exact reply frames
expected, with an IPv4/UDP encoder of its own, so the framer's headers and
checksums are checked against independent code.

    python tb/gen_udp_eth_vectors.py OUT.hex

Records, one byte per line in hex:
  01 FRAME   len[2] data...     a frame into net_rx
  02 EXPECT  len[2] data...     the next frame out of the framer
  03 NONE                       no frame within a while
  FF END
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))

from fcapz.udp_responder import UdpRegisterResponder  # noqa: E402
from fcapz.udp_transport import (  # noqa: E402
    DEFAULT_PORT, FLAG_RESPONSE, OP_CLOSE, OP_OPEN, OP_READ, OP_READ_RANGE, OP_WRITE, encode,
)

# Must match the testbench.
FORCED_CYCLE_COUNT = 0x89AB_CDEF  # the RTL count is 32 bits
BOARD_MAC = bytes.fromhex("020000000001")
BOARD_IP = bytes([192, 168, 137, 200])
HOST_MAC = bytes.fromhex("0200000010aa")
HOST_IP = bytes([192, 168, 137, 1])
HOST_PORT = 50123


class CoreModel:
    """The registers of the testbench's fcapz_debug_multi_core that this
    test touches: the manager's core count and slot select, and the EIO's
    output and input words (input = output ^ 0xA5A55A5A)."""

    def __init__(self) -> None:
        self.active = 0
        self.eio_out = 0
        self.reads = self.writes = 0

    def read(self, addr: int) -> int:
        self.reads += 1
        if addr == 0xF004:
            return 2
        if addr == 0xF008:
            return self.active
        if self.active == 1:
            if addr == 0x0004 or addr == 0x0008:
                return 32
            if addr == 0x0010:
                return self.eio_out ^ 0xA5A5_5A5A
            if addr == 0x0100:
                return self.eio_out
        raise AssertionError(f"the model has no register {addr:#06x}")

    def write(self, addr: int, value: int) -> None:
        self.writes += 1
        if addr == 0xF008:
            self.active = value
        elif addr == 0x0100 and self.active == 1:
            self.eio_out = value
        else:
            raise AssertionError(f"the model has no register {addr:#06x}")


def csum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack(f">{len(data) // 2}H", data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def frame(dst_mac: bytes, src_mac: bytes, src_ip: bytes, dst_ip: bytes,
          sport: int, dport: int, payload: bytes, ip_id: int) -> bytes:
    udp_len = 8 + len(payload)
    ip = bytearray(struct.pack(">BBHHHBBH4s4s", 0x45, 0, 20 + udp_len, ip_id, 0x4000,
                               64, 17, 0, src_ip, dst_ip))
    struct.pack_into(">H", ip, 10, csum(bytes(ip)))
    pseudo = src_ip + dst_ip + struct.pack(">BBH", 0, 17, udp_len)
    udp = bytearray(struct.pack(">HHHH", sport, dport, udp_len, 0) + payload)
    c = csum(pseudo + bytes(udp))
    struct.pack_into(">H", udp, 6, c or 0xFFFF)
    return dst_mac + src_mac + b"\x08\x00" + bytes(ip) + bytes(udp)


def build() -> list[int]:
    out: list[int] = []
    core = CoreModel()
    resp = UdpRegisterResponder(core, max_range_words=360, range_limit=0xF000,
                                session_id=lambda n: FORCED_CYCLE_COUNT ^ n)
    state = {"seq": 0, "session": 0, "reply_id": 0, "req_id": 0x100}

    def record(tag: int, data: bytes) -> None:
        out.extend([tag, len(data) >> 8, len(data) & 0xFF])
        out.extend(data)

    def send(payload: bytes) -> bytes | None:
        record(0x01, frame(BOARD_MAC, HOST_MAC, HOST_IP, BOARD_IP, HOST_PORT,
                           DEFAULT_PORT, payload, state["req_id"]))
        state["req_id"] += 1
        reply = resp.handle(payload, (".".join(map(str, HOST_IP)), HOST_PORT),
                            dst_port=DEFAULT_PORT, broadcast=False)
        if reply is None:
            out.append(0x03)
            return None
        record(0x02, frame(HOST_MAC, BOARD_MAC, BOARD_IP, HOST_IP, DEFAULT_PORT,
                           HOST_PORT, reply, state["reply_id"]))
        state["reply_id"] += 1
        return reply

    def req(opcode: int, addr: int = 0, count: int = 0, payload: bytes = b"") -> None:
        reply = send(encode(opcode, session=state["session"], seq=state["seq"] + 1,
                            addr=addr, count=count, payload=payload))
        assert reply is not None and reply[7] == 0, reply
        state["seq"] += 1

    reply = send(encode(OP_OPEN, payload=(0x0BAD_CAFE_1234_5678).to_bytes(8, "big")))
    state["session"] = int.from_bytes(reply[8:16], "big")
    req(OP_READ, 0xF004, 1)
    req(OP_WRITE, 0xF008, 1, (1).to_bytes(4, "big"))
    req(OP_READ, 0x0004, 1)
    for value in (0x1234_5678, 0xFFFF_0000, 0x0000_0001):
        req(OP_WRITE, 0x0100, 1, value.to_bytes(4, "big"))
        req(OP_READ, 0x0010, 1)
    req(OP_READ_RANGE, 0x0004, 2)
    # A UDP sum that computes to zero goes out as 0xFFFF: find an EIO value
    # whose READ reply does that, then write and read it.
    seq = state["seq"] + 2
    for value in range(1, 1 << 24):
        data = (value ^ 0xA5A5_5A5A).to_bytes(4, "big")
        trial = encode(OP_READ, flags=FLAG_RESPONSE, session=state["session"], seq=seq,
                       addr=0x0010, count=1, payload=data)
        pseudo = BOARD_IP + HOST_IP + struct.pack(">BBH", 0, 17, 8 + len(trial))
        udp = struct.pack(">HHHH", DEFAULT_PORT, HOST_PORT, 8 + len(trial), 0) + trial
        if csum(pseudo + udp) == 0:
            break
    else:
        raise AssertionError("no value gives a zero UDP sum")
    req(OP_WRITE, 0x0100, 1, value.to_bytes(4, "big"))
    req(OP_READ, 0x0010, 1)
    req(OP_CLOSE)
    # Garbage: a frame to another port gets no reply.
    record(0x01, frame(BOARD_MAC, HOST_MAC, HOST_IP, BOARD_IP, HOST_PORT,
                       DEFAULT_PORT + 1, b"\0" * 32, state["req_id"]))
    out.append(0x03)
    out.append(0xFF)
    return out


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "sim" / "udp_eth_vectors.hex"
    data = build()
    out.write_text("".join(f"{b:02x}\n" for b in data))
    print(f"[gen_udp_eth_vectors] {len(data)} bytes -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
