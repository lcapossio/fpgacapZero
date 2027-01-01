# UDP Register Link

<a id="udp-top"></a>

Status: **version 1 of the wire protocol, implemented in Verilog and VHDL and
tested on the Arty A7 (the Verilog).** The adapter, the reply framer, the host transport, the software
responder and the Arty example exist and pass their tests. The CLI, RPC, the
web GUI and MCP offer the UDP target, and captures are read in `READ_RANGE`
blocks with several requests in flight, or with `READ_PACKED`, which sends only
the bytes a sample uses. The VHDL twins of the adapter and the framer pass the
same simulation tests; they have not run on a board.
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
| `0x01` | `OPEN` | `addr`=0, `count`=0, payload 8 bytes: host nonce. | 16 bytes: host nonce echoed (8), `max_range_words` (2), `range_limit` (2), `features` (4): bits 7:0 the reply window, bit 8 `READ_PACKED` runs, bit 9 `BATCH` runs, bit 10 `STREAM_READ` runs, other bits 0. |
| `0x02` | `CLOSE` | `addr`=0, `count`=0, no payload. Ends the session when it runs; its reply still goes out. | none |
| `0x10` | `READ` | `count`=1, any 16-bit `addr` (unaligned allowed, see below), no payload. | 4 bytes: the word. |
| `0x11` | `WRITE` | `count`=1, payload 4 bytes: the word. | none |
| `0x12` | `READ_RANGE` | `addr` 4-byte aligned, `count` 1..`max_range_words`, no payload. Reads `addr`, `addr+4`, ... | `4*count` bytes, words in address order. |
| `0x13` | `BATCH` | `addr`=0, `count` operations (at least 1), payload 4 to 200 bytes, a multiple of 4: the operation list (see [BATCH](#udp-batch)). | 4 bytes for each `READ` of the list, in list order. |
| `0x14` | `READ_PACKED` | `addr` 4-byte aligned, `count` samples (at least 1), payload 4 bytes: `{16'd0, W, L}`, W words per sample (1..16), L bytes of each sample's last word (1..4). Reads `count`×W words from `addr` up. | Each sample's bytes in address order: 4 from each of its first W-1 words, the low L of its last, each word's bytes top first. `count`×(4(W-1)+L) bytes, padded with zeros to a multiple of 4. |
| `0x20` | `STREAM_READ` | As `READ_PACKED`, `count` the total samples, payload 8 bytes: `{16'd0, W, L}`, then `{16'd0, S}`, S samples per reply (1..2047). | ceil(`count`/S) replies, each laid out as a `READ_PACKED` reply (see [STREAM_READ](#udp-stream)). |
| `0x21` | `STREAM_RECOVER` | Reserved. A host re-reads lost stream replies with `READ_PACKED`. | |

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

`READ_PACKED` is `READ_RANGE` for samples narrower than their words: a 16-bit
sample sends 2 bytes instead of 4, a 72-bit one (three words) 9 instead of 12.
A sample of B bits takes W = ceil(B/32) words and sends L =
ceil((B - 32·(W-1))/8) bytes of its last one.
The target reads every word, so register side effects are those of the same
`READ_RANGE`. It is rejected with `RANGE` if the reserved payload bits are not
0, W or L is out of range, `count` is 0, `addr` is unaligned, any word read is
at or above `range_limit`, or the padded reply payload is over
4×`max_range_words` bytes. A target that does not run it (features bit 8 clear)
answers `BAD_OPCODE`. The opcode keeps the protocol at version 1: a host checks
bit 8 before it sends one.

<a id="udp-batch"></a>

`BATCH` runs a list of single-word operations as one request, so a selector
write and the reads it selects, or a handful of scattered registers, cost one
round trip. Each operation is a word `{kind, 8'd0, addr}`: kind `0x10` is a
`READ` of the 16-bit `addr` (unaligned allowed, as for `READ`); kind `0x11` is a
`WRITE` of `addr`, followed by one word of data. The list holds at most 50
words. The target checks the whole list before it runs any of it, and answers
`RANGE` if `addr` is not 0, a kind is unknown, a reserved byte is set, a `WRITE`
has no data word, or the list does not hold exactly `count` operations; a
length outside 36 to 232 bytes or not a multiple of 4 is `BAD_LENGTH`. The
operations then run in list order, one register access at a time, with the
same timing as single `READ`s and `WRITE`s. The reply is cached and replayed
like any other, so a retried `BATCH` runs nothing again. A target without
features bit 9 answers `BAD_OPCODE`, and the host falls back to single
requests.

<a id="udp-stream"></a>

`STREAM_READ` is one `READ_PACKED` of `count` samples (up to 65535) answered by
several replies of at most S samples each, sent back to back without waiting
for the host: a full 16384-sample window costs one request. Its range checks
are those of `READ_PACKED` over all `count` samples, plus S between 1 and 2047
with S samples' bytes at most 4×`max_range_words`. Every reply has opcode
`0x20`, the request's `session` and `seq`, status `OK`, and in `addr` and
`count` the address of its first sample and its number of samples (the last
reply may be short), so the host places each reply without any transfer state.
Only the last reply is cached: a retry of the request replays that one reply
and runs nothing. The host keeps every reply that arrives and re-reads the
missing ones with ordinary `READ_PACKED` requests, which is safe because a
`STREAM_READ` is only sent for windows whose reads have no side effects (ELA
sample and timestamp windows). If no reply arrives at all, the host resends
the request: either the request was lost and now runs, or it ran and the last
reply is replayed, and the rest is re-read. A target without features bit 10
(which it sets only with bit 8) answers `BAD_OPCODE`.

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
| `0x02` | `BAD_OPCODE` | Unknown or reserved opcode, a reserved flag set, or a request `status` other than 0. |
| `0x03` | `BAD_LENGTH` | Datagram length does not match the opcode. |
| `0x04` | `RANGE` | `count` or `addr` out of range for the opcode, or an OPEN with `session` or `seq` other than 0. |
| `0x05` | `NO_SESSION` | No session, or `session` does not match the current one. |
| `0x06` | `NOT_OWNER` | The session belongs to another endpoint (source IP and port). |
| `0x07` | `STALE_SEQ` | `seq` older than the reply window. |
| `0x08` | `FUTURE_SEQ` | `seq` ahead of the expected one. |
| `0x09` | `SEQ_CONFLICT` | `seq` is in the reply window but the request differs. |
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
6. `version`, `flags`, request `status` 0, `opcode` and exact length for the
   opcode.
7. Session and sequence rules below.
8. Opcode-specific range checks.

Requests that pass steps 1 to 5 wait in a queue of `window` entries and are
checked and run one at a time, in arrival order; their replies go out in the
same order. A datagram that starts while the queue is full is dropped whole.
The drop decision is latched for the datagram's whole length, so a queue that
frees an entry part way through never takes the tail of a datagram for a new
request. A datagram that fails steps 1 to 5 takes no entry, even for the clock
it is checked in. Keeping no more than `window` sequence numbers in flight does
not bound the datagrams: with transmit stalled, retries and network duplicates
take entries too, and once the queue is full they are dropped like any other
datagram (the host retries them).

<a id="udp-sessions"></a>

## Sessions and exactly-once execution

Requests in a session are strictly ordered, and the target caches the replies
to the last `window` requests it ran. Together these mean a request runs **at
most once**, and a host can safely retry any request among its last `window`
whose reply it never saw. A host may keep up to `window` requests in flight:
request q goes out only after the replies to every request up to q-`window`.

The window is a target property, reported in the OPEN reply's `features`
field. A target that reports 0 (the original version 1 value) has a window of
1: one request at a time. `rtl/fcapz_udp_reg_iface.v` has a `WINDOW` parameter
of 1, 2, 4 or 8 (default 4); the software responder takes any window from 1 to
255, and the host uses at most 8.

### Target state

- `session`: 64-bit ID, or none.
- `owner`: source IP and UDP port that opened the session, plus the source MAC
  replies go to.
- `host_nonce`: the nonce of the OPEN that created the session.
- `expected_seq`: the next sequence number to run; 1 after OPEN.
- The reply window: for each of the last `window` committed requests, its
  `crc` and its full reply, in slot `seq` mod `window`. Only a committed `OK`
  reply is ever written to it.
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
| q equals `expected_seq` | Run it, cache the reply and c in its slot, set `expected_seq`=q+1, send the reply. |
| q is not 0, `expected_seq`-`window` ≤ q < `expected_seq`, c equals the slot's `crc` | Resend the cached reply without running anything, to the MAC the retry came from. |
| q is not 0, `expected_seq`-`window` ≤ q < `expected_seq`, c differs | `SEQ_CONFLICT` |
| q below `expected_seq`-`window`, or q is 0 | `STALE_SEQ` |
| q above `expected_seq` | `FUTURE_SEQ` |

`CLOSE` follows the same rules. The session ends when CLOSE runs, so another
host can OPEN before the CLOSE reply has gone out (it still goes to the old
owner), and a retried CLOSE gets `NO_SESSION`, which the host treats as
success.

### Host rules

- Pick a fresh random nonce for every OPEN (not for its retries) and never
  reuse a sequence number in a session. Ordinary requests start at `seq` 1;
  `seq` 0 is never valid for them.
- A sequence number is used up only by an `OK` reply. After an error reply
  (which does not advance the target's `seq`) the next request reuses it.
- On timeout, resend the same datagram unchanged, up to a retry limit.
- With several requests in flight, a lost request makes the target refuse
  every later one with `FUTURE_SEQ`. Resend, in order, every request still
  unanswered: those the target already ran replay from its window, the rest
  run. `UdpRegisterTransport` does this as soon as a reply arrives for a
  request while one sent before it, in an earlier round, is still unanswered:
  an `OK` reply resends the unanswered requests before it, a `FUTURE_SEQ`
  every unanswered one. Requests resent together share a round, so a loss
  within one round waits for the timeout. A reply that was already waiting
  when a timeout comes due still counts, up to about two windows' worth, so
  stale datagrams cannot hold the resend off; each resend starts that count
  again.
- A `WRITE` without an `OK` reply has an unknown outcome when the retries run
  out, when the socket fails after it went out, or when it gets `NO_SESSION`
  or `NOT_OWNER`, even on the first try (a copy of it, duplicated by the
  network, may have run before the session ended). Raise an error that says so, invalidate any cached core state, and
  require a new connection. Never resend the write in a new session
  automatically.
- If a request is interrupted after it was sent (for example by
  `KeyboardInterrupt`), stop using the session: its reply could still arrive
  and match the next request, which reuses the seq. The host only drops its
  socket; the target keeps the session until a CLOSE, a reset, or an OPEN
  that replaces it. An idle session is not ended, but any fresh OPEN (not a
  replay of the owner's own) may replace it; before that, an OPEN needs
  `takeover`.
- Accept a reply only if its source, `RESPONSE` flag, version, session, seq,
  opcode, `addr`, `count`, exact length and `crc` all match. An error reply
  is the bare 32-byte header; anything longer is ignored, not acted on.

<a id="udp-rtl"></a>

## RTL: `fcapz_udp_reg_iface`

New file `rtl/fcapz_udp_reg_iface.v`, Verilog-2001 and vendor-agnostic, with a
VHDL-2008 twin in `rtl/vhdl/core/fcapz_udp_reg_iface.vhd`. It owns the protocol, sessions and reply window, and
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
| `WINDOW` | 4 | Requests a host may keep in flight: 1, 2, 4 or 8. Each costs 512 words of reply RAM and a 16-word request slot. Reported in the OPEN reply. |
| `PACKED_EN` | 1 | Run `READ_PACKED` (OPEN features bit 8). 0 answers it with `BAD_OPCODE`. |
| `BATCH_EN` | 1 | Run `BATCH` (features bit 9). It makes each request slot 64 words, in block RAM, instead of 16 in LUT RAM. 0 answers it with `BAD_OPCODE`. |
| `STREAM_EN` | 1 | Run `STREAM_READ` (features bit 10), if `PACKED_EN` is 1. It adds two 512-word stream buffers to the reply RAM. 0 answers it with `BAD_OPCODE`. |

### Ports

| Group | Ports |
|---|---|
| Clock | `clk`, `rst` (synchronous to `clk`) |
| UDP receive | `rx_data[7:0]`, `rx_valid`, `rx_last`, `rx_err` (with `rx_last`: discard), `rx_bcast` (with `rx_last`: IPv4 destination was broadcast), `rx_src_mac[47:0]`, `rx_src_ip[31:0]`, `rx_src_port[15:0]`, `rx_dst_port[15:0]`, `rx_udp_length[15:0]`. No back-pressure: bytes are accepted whenever `rx_valid` is high. |
| Reply out | `tx_data[7:0]`, `tx_valid`, `tx_ready`, `tx_last`, and, stable from the first byte to the last: `tx_len[15:0]` (payload bytes), `tx_sum[15:0]` (ones' complement sum of the payload), `tx_dst_mac`, `tx_dst_ip`, `tx_dst_port`. |
| Register bus | `reg_wr_en`, `reg_rd_en`, `reg_addr[15:0]`, `reg_wdata[31:0]`, `reg_rdata[31:0]` |
| Status | `session_active`, for an LED; `rx_good`, a one-clock pulse for each request that passed the silent-drop checks. |

### Behaviour

- **Three stages.** Receive, the request engine and transmit run at once.
  Receive writes each datagram's first 40 bytes (232 with `BATCH_EN`, all a
  version 1 request can have), its length and its source into a queue of
  `WINDOW` slots of 16 words in distributed RAM (64 words in block RAM with
  `BATCH_EN`), and commits it only if it passes checks 1 to 5. The
  engine takes one queued request at a time, checks it, runs it and writes the
  whole reply into the reply RAM; transmit sends queued replies in order. A
  `READ_PACKED` feeds each word it reads into a packer, one kept byte a clock,
  which writes whole payload words; the range check multiplies an 11-bit
  `count` (a larger one cannot fit a reply) by W and by the sample's bytes.
  A `BATCH` keeps its queue slot until it has run, reading its operation list
  from the slot one word at a time: one pass to check it, one to run it.
  A `STREAM_READ` packs its replies one after another. Every reply but the
  last is built in one of two 512-word stream buffers after the `WINDOW`
  slots, in turn, each waiting until the transmitter has sent the reply
  last built there; the last reply is built and cached in the request's slot.
  Nothing reaches the register bus before a whole datagram has arrived and
  passed every check.
- **Register timing.** One access at a time on `clk`. A read raises `reg_rd_en`
  for one clock, holds `reg_addr` steady, and samples `reg_rdata` `RD_WAIT`
  clocks later. This is the contract `fcapz_axil_regbus` already uses: control
  registers answer one clock after `reg_rd_en`, the ELA DATA window two (three
  with `SEAM_RD_PIPE=1`), and the core manager and EIO read paths are
  combinational on the held address. A write raises `reg_wr_en` for one clock
  with `reg_addr` and `reg_wdata` valid.
- **Wide ELAs on a fast clock.** An ELA with more than one word per sample
  turns a DATA window address into a sample index within one register read.
  At 100 MHz that does not fit in one cycle (the Arty build missed by 6.7 ns
  with a 3-word sample). Build such an ELA with `SEAM_RD_PIPE=1`, which
  `fcapz_debug_multi_core` passes to every ELA it holds, and set `RD_WAIT` to
  3. That is enough when the words per sample and per timestamp are powers of
  two (2, 4, 8, 16: the divide is a shift). With 3, 5, 6 or 7 words the
  divide is a multiply, and its second half still missed 100 MHz by 0.8 ns
  on the Arty: give such a core a slower register clock, or widen its probe
  to the next power of two.
- **Commands with handshakes are the host's job.** ELA ARM and RESET, and
  `STREAM_RELEASE`, are toggle handshakes; the analyzer already waits on their
  busy bits before issuing the next one. The adapter does not interpret
  registers.
- **Reply RAM.** A synchronous RAM of `WINDOW` × 512 32-bit words. Slot k
  holds the whole reply (header and payload, at most 368 words) of the
  committed request whose `seq` mod `WINDOW` is k, followed by its length,
  payload sum and destination. Error replies and OPEN replies go to a ring of
  eight 16-word scratch areas in slot 0's unused words, so a stray packet
  between a lost reply and its retry cannot overwrite a cached reply. A
  request does not overwrite a slot while that slot's reply waits to be sent
  or is being sent. A replay runs nothing and builds nothing: it rewrites the
  slot's two MAC words with the retry's source MAC and queues the slot for
  transmit (a copy of that reply still queued goes to the new MAC too). The
  rewrite waits while the transmitter is reading a destination, and the
  transmitter starts no reply during it. The CRC and the payload's ones' complement sum are
  accumulated a word at a time while the reply is built, so length, checksum
  and CRC are known before the first byte goes out. The MAC's TX FIFO is never
  used as the cache.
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
  then runs OPEN with a fresh nonce and reads `max_range_words`, `range_limit`
  and the window (`link_info()` reports all three).
- `read_reg`, `write_reg`: one `READ` or `WRITE` each.
- `read_block`, `read_window_block`: split into `READ_RANGE` requests of at most
  `max_range_words` words, up to the window of them in flight, with single
  `READ`s for any part at or above `range_limit`. Replies are matched by `seq`.
- `read_window_packed(addr, words, sample_width)`: the same words, sent with
  `READ_PACKED` as whole samples of `sample_width` bits (as many per request as
  fit 4×`max_range_words` bytes, 1440 at most), with the cut bits zero. It
  falls back to `read_window_block` when the target lacks features bit 8,
  L is 4 (the last word is sent whole, so nothing is saved: any width
  that is 25 to 32 bits modulo 32) or the width is over 512 bits. The
  target's capabilities are read under the transport's locks, so a
  reconnect to a different target in another thread cannot leave a read
  built for the old one. When the samples need more than one reply and the
  target has features bit 10, the read is one `STREAM_READ` of up to 2047
  samples a reply, with lost replies re-read by `READ_PACKED`
  (`stats["stream_recovered"]` counts them).
- `run_batch(ops)`: a list of `("r", addr)` and `("w", addr, value)`, run in
  order as `BATCH` requests of at most 50 words each; returns the values read.
  `read_regs_after_write` (a selector write and its reads, in one `BATCH` when
  it fits) and `read_regs_pipelined_user1` use it. Without features bit 9
  they are single requests. A `BATCH` with writes whose outcome is not known
  raises the "outcome unknown" error, as a `WRITE` does.
- `prefetch(ops)`: the analyzer names the register accesses it is about to
  make, in the same form, and the transport runs them at once as `BATCH`
  requests. The thread's next accesses are then answered from the results
  while they are those accesses in that order; any other access or request,
  from any thread, drops the rest and goes out as usual. Every access still
  runs on the target once and in order, only sooner and with no other
  client's request in between, so the analyzer's checks around a readout
  (slot, epochs, `CAPTURE_GEN`, `DATA_OFFSET`, `SEG_START`) stay as they are.
  The analyzer lists a write only where it makes it next: the page write of
  `DATA_OFFSET` comes after its `CAPTURE_GEN` check, in a `BATCH` of its own.
  Other transports do nothing for it.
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

A transport that also sets `packed_window_reads` (default false) offers
`read_window_packed`; the analyzer then reads sample and timestamp windows by
their bit width, for narrow and wide slots alike (also on slots with burst
wiring, which the link does not burst), and pages the DATA window at whole
samples. A 16-bit capture moves half the bytes of a whole-word read,
a 72-bit one three quarters, and a 48-bit timestamp three quarters.
Continuous capture (`Analyzer.stream_segments`) uses the same readout and
registers only, so it works over the link unchanged.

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

When the transport ends a session itself (a takeover by another client, or a
write with an unknown outcome), RPC fails the session command that finds it,
even one that otherwise succeeded, closes every controller and counts the drop;
MCP then clears its connection flags. A stateless command never ends a session,
since it may run beside a reconnect. In the broker, an engine whose every OPEN
the target refused (BUSY) and that runs nothing is retired atomically when a
client asks for the same target with other settings (`--udp-takeover`), and a
client still holding it looks the target up again.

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
  plus `fcapz_core_manager` with two ELAs sampling a 32-bit counter on an
  unrelated 125 MHz clock (slot 0: its low 16 bits, 16384 deep; slot 1: a
  100-bit word made from it, 4096 deep with 48-bit timestamps and decimation,
  in 4 segments for continuous capture) and an EIO in slot 2 (inputs equal
  outputs XOR a constant), and emacZero's ping responder. The cores are built
  with `SEAM_RD_PIPE=1` and the adapter with `RD_WAIT=3`, for the wide
  slot's timing. emacZero's PHY setup
  sequencer stays: it sets the MAC address and the PHY, sends a gratuitous ARP
  and reports over the UART.
- `arty_a7_eth.xdc` adds the sample-clock crossings to emacZero's Arty
  constraints; `build_eth.py` builds with Vivado and fails when timing is not
  met. A VHDL top comes later.
- LEDs: link seen at start-up, session held, a toggle per accepted request, a toggle per
  reply sent.
- Default addresses as in emacZero's Arty demo: MAC `02:00:00:00:00:01`, IP
  `192.168.137.200`, host NIC `192.168.137.1/24`.
- The build script checks for the submodule and, if it is missing, tells the
  user to run
  `git submodule update --init --checkout third_party/emaczero`
  (no `--recursive`: emacZero's own `fcapz` submodule is not needed).
- `program_eth.tcl` programs the bitstream with Vivado alone (the design has
  no JTAG register interface). The cable can go in before or after
  programming: with no link at start-up, emacZero's PHY setup sequencer
  skips its gratuitous ARP but still hands the transmitter over (emacZero
  PR #39; before it, the board stayed silent until BTN0 reset it).
- An opt-in hardware test (`test_hw_eth.py`) that needs the board and a host
  NIC on its subnet.
- `README.md` in that directory: build, program, connect and test.

<a id="udp-throughput"></a>

## Throughput

- **One request at a time:** each full reply carries 360 words in about
  123 µs of wire time, plus the host's turnaround. Measured on the Arty from a
  Windows host over a direct cable: about **5 MB/s (42 Mbit/s)** of
  `READ_RANGE` data, 4.9 MB/s sustained over 60 s (median round trip 285 µs,
  p99 410 µs), with no retries.
- **A window of 4 in flight** (the RTL default): the replies follow each other
  on the wire, and each `read_block` pays one round trip to drain. On the same
  setup, with every word checked and no retries:

  | Block | Median | Sustained |
  |---|---|---|
  | 8 requests (2880 words) | 1191 µs, 9.7 MB/s | 8.6 MB/s |
  | 43 requests (15360 words) | 5615 µs, 10.9 MB/s | 9.6 MB/s |

  10.9 MB/s is about 95% of what 100 Mbit/s carries. The gap between median and
  sustained is the host: about 10% of the time goes to blocks that take more
  than twice the median, with nothing lost or retried. Decoding a reply's
  words with `int.from_bytes` per word took 87 µs, most of a reply's wire time;
  `struct.unpack` takes 8 µs.
- **Capture:** a 1024-sample capture through RPC (configure, arm, trigger,
  read) takes about 15 ms and 94 requests, the sample readout 3 of them.
- **Line rate:** about **93.6 Mbit/s** (11.7 MB/s) of register data at
  100 Mbit/s. emacZero has measured 95.16 Mbit/s of UDP from the FPGA on this
  board.
- **Streamed reads:** one `STREAM_READ` of 15000 16-bit samples (21 replies)
  takes a median 2.9 ms, 10.4 MB/s of samples; the same window in 21
  `READ_PACKED` requests, four in flight, takes about the same, because the
  window already hides the round trips. What `STREAM_READ` saves is requests
  (the Arty's 16384-sample capture takes 10 requests in all, against 32 with
  `READ_PACKED` and 55 in whole words), not time. The replies come at line
  rate, 123 µs apart for 720 samples, and the host unpacks each one while
  the next is on the wire (about 7 µs for 720 samples, most of it making
  Python integers). What is left is about 255 µs before the first reply:
  the request's round trip, and the board reading the reply's samples before
  it sends it (its header's CRC covers them), then its wire time. Unpacking
  every reply after the last one came, as the host first did, cost 3.2 ms
  (9.5 MB/s).
- **Batched registers:** 48 register reads take 735 µs in one `BATCH`
  against about 15.6 ms as single `READ`s. A request's round trip at the
  host comes out at about 63 or 127 µs whatever the `BATCH`'s length, so
  fewer requests is what counts.
- **Batched readout checks:** with `prefetch`, the register reads around a
  16384 x 16-bit capture's readout take 8 requests instead of 33, and the
  whole capture read-back a median 5.8 ms instead of 8.8 ms (10 requests
  against 35). The two streamed reads take about 3.3 ms of it.
- **Packed samples:** `READ_PACKED` sends only a sample's bytes. The Arty's
  16384 x 16-bit capture reads in about 6 ms packed (the same streamed)
  against 11 ms in whole words; a 100-bit sample sends 13 bytes of 16.
- **Continuous capture** (the Arty's 100-bit slot, 48-bit timestamps, 4
  segments of 1024): a window's data reads in about 3.5 ms, but the analyzer
  spends about 12 ms a window in all, most of it single-register round trips
  (about 94 µs each) for the segment handshake and the multi-client checks.
  With every clock stored the ring outruns the link, and windows come out at
  about 90 k samples/s (1.7 MB/s of samples and timestamps); 1024-sample
  windows every 33 ms arrive with no gap. Each lost datagram costs a 20 ms
  retry timeout: at 5% loss each way a window spends about 0.4 s in retries.
- The register bus is not the bottleneck: 360 reads take about 1100 clocks at
  100 MHz, against about 12300 clocks of wire time per full frame.

<a id="udp-resources"></a>

## Resources

The adapter in the Arty build (Vivado, xc7a100t, 100 MHz system clock):

| Module | LUTs | FFs | Block RAM |
|---|---|---|---|
| `fcapz_udp_reg_iface`, `WINDOW`=4 | 2594 (36 as LUT RAM) | 1422 | 4 RAMB36 (reply window and stream buffers), 1 RAMB18 (request queue), 2 DSP48 |
| `fcapz_udp_tx_frame` | 166 | 213 | none |

`READ_PACKED` costs about 500 LUTs, 60 FFs and the two DSP48s, which multiply
the sample count by the bytes and words a sample takes: the same build before
it was 1955 LUTs, 1278 FFs and no DSP. `PACKED_EN`=0 leaves it out.
`BATCH` and `STREAM_READ` together cost about 120 LUTs, 80 FFs, the RAMB18
(the request queue grows from 16 to 64 words a slot and moves out of LUT RAM)
and two RAMB36: the reply RAM grows from 2048 to 3072 words, which Vivado
builds from four 4K×9 RAMB36, one more than the words need. `BATCH_EN`=0 and
`STREAM_EN`=0 leave them out.

Most of the flip-flops hold the request being run and the session state. The
request queue and the per-slot request CRCs are LUT RAM. The reply window
keeps whole replies, so a replay never touches the bus again; it is
`WINDOW` × 512 words, so `WINDOW`=1 needs one RAMB18 and `WINDOW`=8 four
RAMB36. With one request at a time the adapter was 1795 LUTs, 1198 FFs and one
RAMB18.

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
The VHDL twins run the same tests in cocotb. The reply framer's twin is
proven equivalent to the Verilog for all time
(`sim/parity/fcapz_udp_tx_frame.yml`). The adapter's proof
(`sim/parity/fcapz_udp_reg_iface.yml`) passes the port and register checks
but its induction did not finish within an hour, so the adapter's twin
rests on the cocotb tests alone: Verilog and VHDL give identical results
in all six configurations.

What exists now:

- `tb/fcapz_udp_reg_iface_tb.sv`, with vectors from `tb/gen_udp_reg_vectors.py`
  (the software responder is the reference model), at `RD_WAIT` 2 and 3, at
  `WINDOW` 1, 4 and 8, with `PACKED_EN`=0, and with `BATCH_EN` and
  `STREAM_EN` 0: `BATCH` lists of reads and writes (up to 50 reads, and 25
  writes with their data), replayed, malformed and of bad lengths;
  `STREAM_READ` of many sizes, ending exactly at the range limit, retried
  (the last reply replayed), refused, stalled by transmit, and reset part way;
  `READ_PACKED` over many sample
  widths and counts (up to full replies, and ending exactly at the range
  limit), its range errors, a packed reply replayed, and resets while it
  packs; items 1 and 2, a reused `seq`, a second client, a
  target reset between requests and part way through one (while it arrives,
  while its reads run and while its reply waits to go out: nothing of it comes
  out afterwards, and the session is gone), item 4 except the FCS (the MAC's job), random
  back-pressure on every byte, timeouts, takeover, the range checks and the
  validation order; a full window sent back to back, every reply in the window
  replayed, `STALE_SEQ` just behind it and `SEQ_CONFLICT` inside it, a request
  lost in flight (the next refused, both run when resent), and, with transmit
  stalled, requests queued until the queue is full and the next dropped whole;
  a valid datagram right behind a bad-CRC one, retries from another MAC
  replayed to that MAC, a takeover queued behind the old owner's read, and a
  sweep of replays timed against the transmitter reading a destination. Each
  expected reply names its destination, and the testbench fails if a
  destination is rewritten while being read. The register model presents read
  data only in the clock `RD_WAIT` after `reg_rd_en`.
- `tb/cocotb/udp_register_test.py`, run by `sim/run_cocotb.py --hdl both`,
  replays the same vectors, with the same checks, on the Verilog and the VHDL
  adapter at each of those settings, and checks `fcapz_udp_tx_frame` in both
  languages against frames built from the RFCs (lengths 1 to 1472, random
  back-pressure, and a UDP checksum that computes to zero, sent as FFFF).
- `tb/fcapz_udp_eth_tb.sv`, with frames from `tb/gen_udp_eth_vectors.py`:
  Ethernet frames through emacZero's `net_rx`, the adapter, the framer and a
  real `fcapz_debug_multi_core`, with emacZero's ARP responder and ping
  sharing the transmitter through the Arty example's arbiter, and every reply
  frame compared byte for byte against an independent IPv4/UDP/ICMP/ARP
  encoder, including a UDP sum that computes to zero. Register, ARP and ping
  replies, to three different requesters, wait together behind a held
  transmitter and then go out whole, one after another; with a slow
  transmitter, ARP and ping requests arrive while a reply is going out.
  Back-pressure is random and usually holds a frame's last byte while
  another source waits, and a beat not taken must stay as it was (item 5).
  emacZero's PHY setup sequencer runs as wired in the example, against a
  model of the MAC's registers, and must hand the transmitter over before
  any of this: with the link up (`fcapz_udp_eth`) after its gratuitous ARP,
  checked byte for byte as the only frame out while it held the
  transmitter; with the link down (`fcapz_udp_eth_nolink`) with no frame at
  all. Only its 3 s link wait is skipped. The no-link run fails on emacZero
  before PR #39.
- `tests/test_udp_transport.py`: the transport against the responder, with 20%
  loss each way (200 writes run exactly 200 times), outcome-unknown writes,
  BUSY and takeover, `read_block` across the range limit, the window from the
  OPEN reply (1 to 16, capped at 8), the window kept full, a lost request in
  flight resent at once on `FUTURE_SEQ`, a lost reply and a lost request in
  one window both resent at once, replies that arrived while the window was
  being filled, errors that keep their type, interrupted requests that end
  the session, an unaligned range limit, a socket left blocking after a late
  poll, retries not held off by a flood of stale replies, a fresh drain
  allowance after a fast resend, an error reply with a payload ignored, an
  OPEN error reply for another session ignored, cached core state dropped
  with the session (also on cancel), a WRITE whose retry fails on the socket
  reported as unknown, a block kept on one session across a reconnect, a
  fresh drain allowance after a `FUTURE_SEQ` resend too, a late cancel that
  keeps a newer session's state, a malformed `WRITE` reply reported as
  unknown, a `WRITE` that never went out reported as a plain failure, and
  block reads under 15% loss each
  way that match and run each register read exactly once; `BATCH` results,
  splitting, the fallback without features bit 9, writes run once under
  30% loss and an unanswered `BATCH` with writes reported as unknown;
  `STREAM_READ` as one request, refused with its status, the fallback
  without bit 10, and a first try whose replies are all lost (the retry
  replays the last, the rest re-read with `READ_PACKED`). The responder's
  `BATCH` and `STREAM_READ` checks are tested directly, and the analyzer's
  packed captures run with and without streaming. `prefetch`: the accesses
  that follow answered from one `BATCH` with each write run once, any other
  access, request or thread dropping the rest, and captures with paging,
  `CAPTURE_GEN`, burst slots and timestamps that read the same samples and
  write the same pages in fewer requests.
- `examples/arty_a7/eth/test_hw_eth.py` on the board: discovery, 204 EIO
  write and read-back pairs, value-match captures up to full depth with every
  counter step checked, `READ_RANGE`, 500 write and read-back pairs, BUSY and
  takeover, `NO_SESSION`, a bad-CRC drop, and an OPEN to 255.255.255.255
  that gets no reply (the host NIC's counter confirms the broadcast went out).
  A 16384-sample capture streamed, read packed and read in whole words;
  a 15000-sample window streamed 20 times and compared; 200 `BATCH`es of an
  EIO write and read-back, 20 batched selector writes counted once by
  `MGR_SELECT_COUNT`, and 48 reads batched against single `READ`s; under
  15% loss, 100 `BATCH`es with writes counted once and four full
  16384-sample windows streamed (14 replies re-read); 100-bit captures
  with 48-bit timestamps, every sample and timestamp step checked;
  continuous capture with 60 consecutive raw windows and no gap, 200 windows
  with every clock stored (the rate), and 8 windows under 5% loss each way.
  The window reported by OPEN is 4, and a block of eight `READ_RANGE`
  requests in flight matches the same block read one request at a time.
  With 15% of datagrams lost each way on purpose: 400 writes counted exactly
  once by `MGR_SELECT_COUNT` with 61 replies lost (so replayed from the reply
  cache), EIO write and read-back, and ten full-depth captures with every
  counter step checked, and 50 pipelined eight-request blocks that match a
  lossless read (266 resends for 411 requests). A sustained run reads
  eight-request blocks, four in flight, and checks every word: 30 s gave 25959
  blocks (75 million words) with no error and no retry, 9.97 MB/s, median
  block latency 1144 µs.

Not yet covered: items 6 to 9 beyond the board test above. The Arty top's
broadcast detector is tested on the board only (the integration testbench
ties `rx_bcast` low).

<a id="udp-deferred"></a>

## Deferred to later versions

| Item | Why deferred | Kept open by |
|---|---|---|
| `STREAM_RECOVER` (a re-read of named stream replies) | `READ_PACKED` re-reads lost replies well enough while `STREAM_READ` is used only on windows without read side effects. | Reserved opcode. |
| `STREAM_READ` of windows with read side effects | Needs replies that the target can resend without reading again. | The host sends it only for ELA sample and timestamp windows. |
| More than one simultaneous client | Needs master identity on the register seam. | Single owner per session. |
| SoC software agent (KV260 and similar) | Same protocol, software target. | Software responder module. |
| Exporting the IPv4 destination from emacZero's `net_rx` | Belongs in emacZero. | `rx_bcast` input. |

[Back to top](#udp-top)
