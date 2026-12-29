# UDP Register Link

<a id="udp-top"></a>

Status: **version 1 of the wire protocol, implemented in Verilog and tested on
the Arty A7.** The adapter, the reply framer, the host transport, the software
responder and the Arty example exist and pass their tests. The CLI, RPC, the
web GUI and MCP offer the UDP target, and captures are read in `READ_RANGE`
blocks. Still to come: the VHDL twins.
Names marked *tentative* may still change.

## Index

- [Overview](#udp-overview)
- [Wire protocol](#udp-wire)
  - [Packet header](#udp-header)
  - [Opcodes](#udp-opcodes)
  - [Status codes](#udp-status)
  - [Validation order](#udp-validation)
- [Sessions and exactly-once execution](#udp-sessions)
- [RTL: `fcapz_udp_reg_iface`](#udp-rtl)
- [RTL: `fcapz_udp_tx_frame`](#udp-framer)
- [Host: `UdpRegisterTransport`](#udp-host)
- [Arty A7 example](#udp-arty)
- [Throughput](#udp-throughput)
- [Resources](#udp-resources)
- [Security](#udp-security)
- [Tests](#udp-tests)
- [Deferred to later versions](#udp-deferred)

<a id="udp-overview"></a>

## Overview

The UDP register link reaches the fcapz register bus over Ethernet. A host
sends register operations in UDP packets; the target runs them on the decoded
register bus (16-bit address, 32-bit data: `reg_wr_en`, `reg_rd_en`,
`reg_addr`, `reg_wdata`, `reg_rdata`) and answers with one reply packet.

It is the network sibling of the SPI register link
(`rtl/fcapz_spi_reg_iface.v`, `host/fcapz/spi_transport.py`): there is no
virtual TAP, no scan chain and no burst chain. Every core that works on a plain
register bus (`fcapz_core_manager`, `fcapz_ela`, `fcapz_eio`) works over this
link. Cores with their own scan protocols (`fcapz_ejtagaxi`, `fcapz_ejtaguart`)
do not.

The target end can be FPGA logic or software:

- **FPGA logic** (this plan): `fcapz_udp_reg_iface` behind a MAC and an IPv4/UDP
  receive parser in the fabric. The reference board is the Arty A7, using the
  emacZero MAC on its onboard 10/100 PHY. The link keeps working when every CPU
  in the design is hung.
- **Software** (later): a small agent on a SoC's processor answers the same
  packets and performs the register operations through memory-mapped AXI
  (`fcapz_axil_regbus`). This suits boards whose Ethernet port belongs to the
  processor, such as the KV260. The host side is identical.

Block diagram of the proposed Arty A7 design:
[eth_debug_architecture.svg](../../examples/arty_a7/eth/eth_debug_architecture.svg).

<a id="udp-wire"></a>

## Wire protocol

One request per UDP datagram, one reply per UDP datagram. All multi-byte
fields are in **network byte order (big-endian)**, unlike the little-endian
TAP-bridge protocol. Datagrams are never fragmented: the largest is 1472 bytes
of UDP payload, which fits a standard 1500-byte Ethernet MTU.

<a id="udp-header"></a>

### Packet header

Every request and reply starts with this 32-byte header:

| Offset | Size | Field | Meaning |
|---:|---:|---|---|
| 0 | 4 | `magic` | ASCII `FCZE` (`0x46 0x43 0x5A 0x45`). |
| 4 | 1 | `version` | Protocol version, `1`. |
| 5 | 1 | `opcode` | See [Opcodes](#udp-opcodes). A reply echoes the request's opcode. |
| 6 | 1 | `flags` | Bit 0 `RESPONSE`: 0 in requests, 1 in replies. Bit 1 `TAKEOVER`: OPEN only. Other bits are reserved: send 0, and a target rejects a request with a reserved bit set. |
| 7 | 1 | `status` | 0 in requests. In replies, a [status code](#udp-status). |
| 8 | 8 | `session` | Session ID issued by the target at OPEN. 0 in an OPEN request. |
| 16 | 8 | `seq` | Request sequence number within the session. 0 in OPEN. |
| 24 | 2 | `addr` | Register byte address. |
| 26 | 2 | `count` | Word count; meaning depends on the opcode. |
| 28 | 4 | `crc` | CRC-32 (IEEE 802.3 polynomial, the value Python's `zlib.crc32` returns) over the whole datagram with this field set to zero. |
| 32 | n | payload | Opcode-specific, length exactly as the opcode defines. |

The CRC is an end-to-end check on top of the Ethernet FCS. It catches damage
inside either end's buffering or software, not only on the wire. It is not
authentication.

<a id="udp-opcodes"></a>

### Opcodes

| Code | Name | Request | Reply payload |
|---:|---|---|---|
| `0x01` | `OPEN` | `addr`=0, `count`=0, payload 8 bytes: host nonce. | 16 bytes: host nonce echoed (8), `max_range_words` (2), `range_limit` (2), `features` (4, 0 in version 1). |
| `0x02` | `CLOSE` | `addr`=0, `count`=0, no payload. Ends the session after its reply. | none |
| `0x10` | `READ` | `count`=1, any 16-bit `addr` (unaligned allowed, see below), no payload. | 4 bytes: the word. |
| `0x11` | `WRITE` | `count`=1, payload 4 bytes: the word. | none |
| `0x12` | `READ_RANGE` | `addr` 4-byte aligned, `count` 1..`max_range_words`, no payload. Reads `addr`, `addr+4`, ... | `4*count` bytes, words in address order. |
| `0x13` | `BATCH` | Reserved for mixed operation lists. | |
| `0x20` | `STREAM_READ` | Reserved for multi-packet reads. | |
| `0x21` | `STREAM_RECOVER` | Reserved for re-reading lost stream packets. | |

`READ` must pass all 16 address bits through unchanged. `CoreManager.probe()`
reads the unaligned address `0xF001` on purpose to tell a core manager from a
deep standalone buffer.

`READ_RANGE` is rejected with `RANGE` if `count` is 0 or above
`max_range_words`, if `addr` is unaligned, or if any address of the range is at
or above the target's `range_limit` (default `0xF000`, the start of the
core-manager block). Since `range_limit` is at most `0x10000`, a range can never
wrap past `0xFFFC`. The target never runs part of a rejected request.
`max_range_words` is at most 360, the most that fits in one 1472-byte reply.
Both limits are reported in the OPEN reply; `range_limit` is sent as its value
modulo `0x10000`, so 0 means no limit.

`READ_RANGE` exists for the ELA DATA and timestamp windows, which the analyzer
already keeps below `0xF000`. A host that wants a block at or above
`range_limit` (a register dump of the manager block, say) reads it with single
`READ`s.

A target never truncates a reply and never runs a prefix of a request.

<a id="udp-status"></a>

### Status codes

| Code | Name | Meaning |
|---:|---|---|
| `0x00` | `OK` | Ran (or replayed, see [Sessions](#udp-sessions)). |
| `0x01` | `BAD_VERSION` | `version` not supported. |
| `0x02` | `BAD_OPCODE` | Unknown or reserved opcode, or a reserved flag set. |
| `0x03` | `BAD_LENGTH` | Datagram length does not match the opcode. |
| `0x04` | `RANGE` | `count` or `addr` out of range for the opcode. |
| `0x05` | `NO_SESSION` | No session, or `session` does not match the current one. |
| `0x06` | `NOT_OWNER` | The session belongs to another endpoint (source IP and port). |
| `0x07` | `STALE_SEQ` | `seq` older than the last committed request. |
| `0x08` | `FUTURE_SEQ` | `seq` ahead of the expected one. |
| `0x09` | `SEQ_CONFLICT` | `seq` equals the last committed one but the request differs. |
| `0x0A` | `BUSY` | OPEN refused: another endpoint owns an active session. |

An error reply echoes the request's `opcode`, `session`, `seq`, `addr` and
`count`, carries no payload, is not cached and does not advance the sequence.

<a id="udp-validation"></a>

### Validation order

The target runs no register operation until the whole datagram has arrived and
passed every check. Datagrams failing steps 1 to 5 are dropped silently,
because their header cannot be trusted. Later failures get an error reply.

1. The frame completed without a receive error (bad FCS, PHY error, overflow,
   truncation).
2. UDP destination port is `LISTEN_PORT`, and the IPv4 destination is not
   broadcast.
3. UDP length agrees with the number of payload bytes received.
4. Length is at least 32 and at most 1472, and `magic` matches.
5. `crc` matches.
6. `version`, `flags`, `opcode` and exact length for the opcode.
7. Session and sequence rules below.
8. Opcode-specific range checks.

A datagram that arrives while the target is busy running or sending a reply is
dropped whole. The drop decision is latched for the datagram's whole length, so
a target that becomes idle part way through never takes the tail of a datagram
for a new request.

<a id="udp-sessions"></a>

## Sessions and exactly-once execution

A host runs one request at a time and waits for its reply. Requests in a
session are strictly ordered, and the target caches the reply to the last
request it ran. Together these mean a request runs **at most once**, and a host
can safely retry any request whose reply it never saw.

### Target state

- `session`: 64-bit ID, or none.
- `owner`: source IP and UDP port that opened the session, plus the source MAC
  replies go to.
- `host_nonce`: the nonce of the OPEN that created the session.
- `expected_seq`: the next sequence number to run; 1 after OPEN.
- `last_crc`: the `crc` of the last committed request.
- The reply cache: the full reply to the last committed request. Only a
  committed `OK` reply is ever written to it.
- An idle timer since the owner's last valid request.

Reset clears all of it: no session.

### OPEN

From endpoint E with nonce N:

| Condition | Action |
|---|---|
| A session exists, E is its owner, N equals `host_nonce` | Replay the OPEN reply. A retried OPEN never rewinds the sequence. |
| No session, or the session has been idle for `SESSION_TIMEOUT`, or `TAKEOVER` is set | Start a new session (below) owned by E. |
| Otherwise | `BUSY`. |

The new session ID is `cycle_count XOR N`, where `cycle_count` is a free-running
counter of the target clock, zero-extended to 64 bits and latched when the OPEN
is accepted (32 bits in `rtl/fcapz_udp_reg_iface.v`). An old session's packets
are only accepted again if a later OPEN lands on exactly the value that gives
the same ID, which in practice does not happen: each OPEN carries a new random
nonce, so the counter's width matters only to a host that reuses one. This is a
probability argument, not a guarantee. A target with a true entropy source may
use it instead, behind the same interface.

`TAKEOVER` lets a host take the board from a crashed client without waiting for
the timeout. The old owner then sees `NO_SESSION`.

### Ordinary requests

For a request with session S, sequence q and CRC c from endpoint E:

| Condition | Action |
|---|---|
| No session, or S differs | `NO_SESSION` |
| E is not the owner | `NOT_OWNER` |
| q equals `expected_seq` | Run it, cache the reply, set `last_crc`=c, `expected_seq`=q+1, send the reply. |
| q equals `expected_seq`-1 and is not 0, c equals `last_crc` | Resend the cached reply without running anything. |
| q equals `expected_seq`-1 and is not 0, c differs | `SEQ_CONFLICT` |
| q below `expected_seq`-1, or q is 0 | `STALE_SEQ` |
| q above `expected_seq` | `FUTURE_SEQ` |

`CLOSE` follows the same rules. After its reply the session ends, so a retried
CLOSE gets `NO_SESSION`, which the host treats as success.

### Host rules

- Pick a fresh random nonce for every OPEN (not for its retries) and never
  reuse a sequence number in a session. Ordinary requests start at `seq` 1;
  `seq` 0 is never valid for them.
- A sequence number is used up only by an `OK` reply. After an error reply
  (which does not advance the target's `seq`) the next request reuses it.
- On timeout, resend the same datagram unchanged, up to a retry limit.
- A `WRITE` whose reply never arrived has an unknown outcome when the retries
  run out, or when a retry gets `NO_SESSION` or `NOT_OWNER`. Raise an error that says so, invalidate any
  cached core state, and require a new connection. Never resend the write in a
  new session automatically.
- Accept a reply only if its source, `RESPONSE` flag, version, session, seq,
  opcode, `addr`, `count`, exact length and `crc` all match.

<a id="udp-rtl"></a>

## RTL: `fcapz_udp_reg_iface`

New file `rtl/fcapz_udp_reg_iface.v`, Verilog-2001 and vendor-agnostic, with a
VHDL twin in `rtl/vhdl/`. It owns the protocol, sessions and reply cache, and
drives the register bus. It does not build Ethernet, IP or UDP headers
(`fcapz_udp_tx_frame` does), so it works behind any MAC and IPv4/UDP stack that
provides the ports below.

### Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `LISTEN_PORT` | `16'hFCA0` | UDP port to answer on. |
| `RD_WAIT` | 2 | Clocks from `reg_rd_en` to sampling `reg_rdata`. Use 3 for an ELA built with `SEAM_RD_PIPE=1`. |
| `MAX_RANGE_WORDS` | 360 | Largest `READ_RANGE`. |
| `RANGE_LIMIT` | `17'h0F000` | `READ_RANGE` addresses must be below it. `17'h10000` means no limit. |
| `SESSION_TIMEOUT` | 5 s worth of clocks | Idle time after which another endpoint may OPEN. |

### Ports

| Group | Ports |
|---|---|
| Clock | `clk`, `rst` (synchronous to `clk`) |
| UDP receive | `rx_data[7:0]`, `rx_valid`, `rx_last`, `rx_err` (with `rx_last`: discard), `rx_bcast` (with `rx_last`: IPv4 destination was broadcast), `rx_src_mac[47:0]`, `rx_src_ip[31:0]`, `rx_src_port[15:0]`, `rx_dst_port[15:0]`, `rx_udp_length[15:0]`. No back-pressure: bytes are accepted whenever `rx_valid` is high. |
| Reply out | `tx_data[7:0]`, `tx_valid`, `tx_ready`, `tx_last`, and, stable from the first byte to the last: `tx_len[15:0]` (payload bytes), `tx_sum[15:0]` (ones' complement sum of the payload), `tx_dst_mac`, `tx_dst_ip`, `tx_dst_port`. |
| Register bus | `reg_wr_en`, `reg_rd_en`, `reg_addr[15:0]`, `reg_wdata[31:0]`, `reg_rdata[31:0]` |
| Status | `session_active`, for an LED; `rx_good`, a one-clock pulse for each request that passed the silent-drop checks. |

### Behaviour

- **Request staging.** Version 1 requests are at most 40 bytes, so the parsed
  header and payload are held in registers. Nothing reaches the register bus
  before `rx_last` arrives without `rx_err` and validation passes.
- **Register timing.** One access at a time on `clk`. A read raises `reg_rd_en`
  for one clock, holds `reg_addr` steady, and samples `reg_rdata` `RD_WAIT`
  clocks later. This is the contract `fcapz_axil_regbus` already uses: control
  registers answer one clock after `reg_rd_en`, the ELA DATA window two (three
  with `SEAM_RD_PIPE=1`), and the core manager and EIO read paths are
  combinational on the held address. A write raises `reg_wr_en` for one clock
  with `reg_addr` and `reg_wdata` valid.
- **Commands with handshakes are the host's job.** ELA ARM and RESET, and
  `STREAM_RELEASE`, are toggle handshakes; the analyzer already waits on their
  busy bits before issuing the next one. The adapter does not interpret
  registers.
- **Reply cache.** A synchronous RAM of 512 32-bit words holds the payload of
  the last committed reply (at most 360 words). Its header is not stored: the
  committed request's opcode, session, seq, `addr` and `count` are kept in
  registers, with the reply's CRC, payload sum and length, and the header is
  rebuilt from them on a replay. Error replies and OPEN replies (first or
  replayed) are built from registers without touching the RAM, so a stray
  packet between a lost reply and its retry cannot overwrite the cached reply.
  The RAM is written only when a request runs. The CRC and the payload's ones'
  complement sum are accumulated a word at a time while the reply is built, so
  length, checksum and CRC are known before the first byte goes out. The MAC's
  TX FIFO is never used as the cache.
- **Back-pressure.** `tx_data`, `tx_valid` and `tx_last` hold until accepted,
  including on the last byte.
- **Clocking.** The register bus runs on the free-running `clk`. Each core's
  existing clock-domain crossings handle its own sample clock, as on the SPI
  link; keep their timing constraints.

<a id="udp-framer"></a>

## RTL: `fcapz_udp_tx_frame`

New file `rtl/fcapz_udp_tx_frame.v`, also vendor-agnostic.
It wraps one reply payload in Ethernet II, IPv4 and UDP headers and sends it as
an 8-bit AXI-Stream frame for a MAC (`eth_mac_sys` on the Arty).

- Inputs: `our_mac`, `our_ip`, `our_port`, and the reply-out group of
  `fcapz_udp_reg_iface`.
- IPv4: version 4, IHL 5, TTL 64, DF set, identification incremented per
  frame, header checksum computed.
- UDP: a valid checksum, from the pseudo-header plus `tx_sum`.
- The MAC adds preamble, padding, FCS and the inter-frame gap.

The receive side reuses emacZero's `net_rx`. It needs two additions at board
level, because `net_rx` checks neither: a destination-port compare (the adapter
does it) and a broadcast flag. `net_rx` accepts IPv4 broadcast UDP and does not
export the destination IP, so the Arty top derives `rx_bcast` from the MAC
receive stream (IPv4 destination bytes 30 to 33 of the frame). Exporting it from
`net_rx` upstream in emacZero is the cleaner long-term fix.

<a id="udp-host"></a>

## Host: `UdpRegisterTransport`

New class in `host/fcapz/udp_transport.py`, modelled on
`SpiRegisterTransport`.

- `connect()` opens a connected UDP socket to the target (request and reply on
  the same local port), asks for a 4 MiB receive buffer and checks what it got,
  then runs OPEN with a fresh nonce and reads `max_range_words`.
- `read_reg`, `write_reg`: one `READ` or `WRITE` each.
- `read_block`, `read_window_block`: split into `READ_RANGE` requests of at most
  `max_range_words` words, with single `READ`s for any part at or above
  `range_limit`.
- One register bus, chain 1. No burst path: `bursts_data_window()` stays false.
- Retries, reply validation and the "outcome unknown" error follow the
  [host rules](#udp-sessions).
- `close()` sends `CLOSE`.
- Keeps `transaction_lock()` and `slot_scope()` working as the other transports
  do. With the broker, one broker owns the board's single session.

### Capture readout

For a narrow (one word per sample) slot without a burst, the analyzer reads the
DATA window one `read_reg_stable()` per word (`Analyzer._read_window_words`),
which over UDP would be one round trip per sample. A transport that sets
`stable_window_blocks` (default false) promises that its `read_window_block`
returns the words a sequence of `read_reg_stable` calls would; the analyzer
then reads that window with `read_window_block`. `UdpRegisterTransport` sets
it, so a 1024-sample capture takes 3 `READ_RANGE` requests instead of 1024
`READ`s. Other transports keep their per-register reads.

### Front ends

The CLI takes `--udp HOST[:PORT]` (port 0xFCA0 by default) in place of
`--backend`, and `--udp-takeover` to take a held session; `eio-*` defaults to
chain 1 there, `axi-*` and `uart-*` (JTAG bridges driven by raw DR scans) are
refused, and `--broker` keys the target as `udp:HOST:PORT`.

RPC takes `"backend": "udp"` with `host`, `port` (default 64672) and
`takeover`. `eio_connect` and `eio_discover` share the analyzer's session
(chain 1 by default); a side connection on its own transport, `axi_connect`,
`uart_connect` and `program` are refused, and `ejtag_axi_probe` answers
`present: false`. The web gateway's token rule for serial ports does not cover
a UDP session, which reaches the board over the network as hw_server and
OpenOCD sessions do. The web GUI lists `udp` as a backend with a takeover
checkbox and shows the AXI tab as unavailable. MCP's `fcapz_connect` takes
`backend="udp"` and `takeover`; the board's address must be allowed with
`--allow-host`, as for any non-loopback host.

### Software responder

`host/fcapz/udp_responder.py` implements the target side of this
spec in Python over a register backend. The tests run it against a simulated
register file on a local UDP port. Later, with a memory-mapped backend, the
same code becomes the SoC agent.

<a id="udp-arty"></a>

## Arty A7 example

New directory `examples/arty_a7/eth/`:

- `arty_a7_eth_top.v`: emacZero's `eth_mac_sys` (MII, 100 Mbit/s), `net_rx`,
  `arp_responder` and `arty_tx_arbiter` from `third_party/emaczero`, plus
  `fcapz_udp_reg_iface` and `fcapz_udp_tx_frame` on the 100 MHz system clock,
  plus `fcapz_core_manager` with an ELA in slot 0 (a counter on an unrelated
  125 MHz clock) and an EIO in slot 1 (inputs equal outputs XOR a constant),
  as in the SPI example, and emacZero's ping responder. emacZero's PHY setup
  sequencer stays: it sets the MAC address and the PHY, sends a gratuitous ARP
  and reports over the UART.
- `arty_a7_eth.xdc` adds the sample-clock crossings to emacZero's Arty
  constraints; `build_eth.py` builds with Vivado and fails when timing is not
  met. A VHDL top comes later.
- LEDs: PHY link, session held, a toggle per accepted request, a toggle per
  reply sent.
- Default addresses as in emacZero's Arty demo: MAC `02:00:00:00:00:01`, IP
  `192.168.137.200`, host NIC `192.168.137.1/24`.
- The build script checks for the submodule and, if it is missing, tells the
  user to run
  `git submodule update --init --checkout third_party/emaczero`
  (no `--recursive`: emacZero's own `fcapz` submodule is not needed).
- An opt-in hardware test (`test_hw_eth.py`) that needs the board and a host
  NIC on its subnet.

<a id="udp-throughput"></a>

## Throughput

- **Version 1 (one request, one reply):** each full reply carries 360 words in
  about 123 µs of wire time, plus the host's turnaround. The estimate was
  **25 to 45 Mbit/s** of register data, depending mainly on host turnaround.
  Measured on the Arty from a Windows host over a direct cable: **5.25 MB/s
  (42 Mbit/s)** of `READ_RANGE` data in a burst and 4.9 MB/s sustained over
  60 s (median round trip 285 µs, p99 410 µs), with no retries.
- **Capture:** a 1024-sample capture through RPC (configure, arm, trigger,
  read) takes about 15 ms and 94 requests, the sample readout 3 of them.
- **Later streamed reads:** about **93.6 Mbit/s** (11.7 MB/s) of register data
  at full 100 Mbit/s line rate. emacZero has measured 95.16 Mbit/s of UDP from
  the FPGA on this board.
- A 16-bit sample occupies a whole 32-bit register word, so useful sample data
  is half those figures until a packed read exists.
- The register bus is not the bottleneck: 360 reads take about 1100 clocks at
  100 MHz, against about 12300 clocks of wire time per full frame.

<a id="udp-resources"></a>

## Resources

The adapter in the Arty build (Vivado, xc7a100t, 100 MHz system clock):

| Module | LUTs | FFs | Block RAM |
|---|---|---|---|
| `fcapz_udp_reg_iface` | 1795 | 1198 | 1 RAMB18 (reply cache) |
| `fcapz_udp_tx_frame` | 165 | 213 | none |

Most of the flip-flops hold the request header and the session state; the
reply cache keeps a whole reply, so a replay never touches the bus again.

<a id="udp-security"></a>

## Security

The link is an unauthenticated register port: anyone who can send it packets
can read and write every register behind it. Use it only on a direct cable or
an isolated network. The session rules stop accidents (a second client, a
restarted host, delayed duplicates), not attackers. The CRC detects corruption,
not forgery.

<a id="udp-tests"></a>

## Tests

Before a hardware release, at least:

1. Drop a `WRITE` reply, retry, and count exactly one `reg_wr_en` pulse.
2. Deliver an old duplicate ARM after several newer requests: no second ARM.
3. Reuse a `seq` with different contents, restart the host, add a second
   client, and reset the target part way through a request.
4. Corrupt the FCS, the application CRC and the UDP length one at a time, and
   truncate requests at every byte position: no register-bus activity.
5. Apply random TX back-pressure, including on the last byte, while ARP and
   ICMP requests arrive.
6. Read known counter captures with unrelated register and sample clock
   phases: wide samples, segment wrap, timestamps, RLE and `DATA_OFFSET` paging.
7. Try to cross `0xF000`, wrap the address, disable the DATA window, and change
   slot or segment selectors during readout: each fails with an explicit error.
8. Stop the sample clock with an ARM or a release outstanding: the host fails
   within its timeout and does not repeat the command.
9. Sustained transfers on Windows, checking every word against a known pattern
   and recording retries, gaps and latency.

Items 1 to 5 run without hardware: the RTL in simulation with packets fed in,
and the host transport against the software responder on a local UDP port.
The VHDL twin is checked for equivalence with the Verilog.

What exists now:

- `tb/fcapz_udp_reg_iface_tb.sv`, with vectors from `tb/gen_udp_reg_vectors.py`
  (the software responder is the reference model), at `RD_WAIT` 2 and 3:
  items 1 and 2, a reused `seq`, a second client, a target reset between
  requests, item 4 except the FCS (the MAC's job), random back-pressure on
  every byte, busy drops, timeouts, takeover, the range checks and the
  validation order. The register model presents read data only in the clock
  `RD_WAIT` after `reg_rd_en`.
- `tb/fcapz_udp_eth_tb.sv`, with frames from `tb/gen_udp_eth_vectors.py`:
  Ethernet frames through emacZero's `net_rx`, the adapter, the framer and a
  real `fcapz_debug_multi_core`, with every reply frame compared byte for byte
  against an independent IPv4/UDP encoder, including a UDP sum that computes
  to zero.
- `tests/test_udp_transport.py`: the transport against the responder, with 20%
  loss each way (200 writes run exactly 200 times), outcome-unknown writes,
  BUSY and takeover, and `read_block` across the range limit.
- `examples/arty_a7/eth/test_hw_eth.py` on the board: discovery, 204 EIO
  write and read-back pairs, value-match captures up to full depth with every
  counter step checked, `READ_RANGE`, 500 write and read-back pairs, BUSY and
  takeover, `NO_SESSION`, a bad-CRC drop, and an OPEN to 255.255.255.255
  that gets no reply (the host NIC's counter confirms the broadcast went out).
  With 15% of datagrams lost each way on purpose: 400 writes counted exactly
  once by `MGR_SELECT_COUNT` with 61 replies lost (so replayed from the reply
  cache), EIO write and read-back, and ten full-depth captures with every
  counter step checked. A sustained run reads full `READ_RANGE` blocks and
  checks every word: 60 s gave 151486 blocks (54.5 million words) with no
  error and no retry, 3.6 MB/s, median block latency 391 µs, p99 517 µs.

Not yet covered: item 3's reset part way through a request, ARP and ICMP
competing for the transmitter in simulation, and items 6 to 9 beyond the
board test above. The Arty top's broadcast detector is tested on the board
only (the integration testbench ties `rx_bcast` low). Captures are read one
register at a time (10 full-depth captures took about 11000 requests) until
the analyzer change above uses `READ_RANGE`.

<a id="udp-deferred"></a>

## Deferred to later versions

| Item | Why deferred | Kept open by |
|---|---|---|
| `STREAM_READ` / `STREAM_RECOVER` | Needs transfer IDs, capture identity checks, held segment ownership and host reassembly. Measure version 1 first. | Reserved opcodes and flags. |
| `BATCH` (mixed operation lists) | Needs request storage and partial-completion rules. | Reserved opcode. |
| Several requests in flight | Would lift reads from about 42 Mbit/s towards line rate without streaming; needs a reply window on the target. | Sequence numbers. |
| Packed narrow samples | Doubles useful data rate for 16-bit samples. | New opcode. |
| More than one simultaneous client | Needs master identity on the register seam. | Single owner per session. |
| SoC software agent (KV260 and similar) | Same protocol, software target. | Software responder module. |
| Exporting the IPv4 destination from emacZero's `net_rx` | Belongs in emacZero. | `rx_bcast` input. |

[Back to top](#udp-top)
