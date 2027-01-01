# Arty A7: debug cores over Ethernet

This example reaches two ELAs and an EIO on the Digilent Arty A7 over the
board's 100 Mbit/s Ethernet port, with no JTAG cable once it is programmed.
UDP datagrams to port 64672 (`0xFCA0`) reach
[`fcapz_udp_reg_iface`](../../../rtl/fcapz_udp_reg_iface.v), which drives the
cores' register bus. The protocol, its exactly-once rules and the design are
in the [UDP register link spec](../../../docs/specs/udp_register_link.md).

![Arty A7 Ethernet debug architecture](eth_debug_architecture.svg)

- The MAC is [emacZero](https://github.com/lcapossio/emacZero), a git
  submodule in `third_party/emaczero`, with its PHY setup sequencer, ARP
  responder and ping.
- Both ELAs sample a free-running 32-bit counter on a 125 MHz clock. Slot 0
  takes its low 16 bits and is 16384 samples deep. Slot 1 takes a 100-bit
  word made from it, `{count[3:0] ^ 0xA, count ^ 0x5A5AA5A5, ~count, count}`.
  It is 4096 deep
  with 48-bit timestamps and decimation, in 4 segments for continuous capture.
  The EIO, slot 2, reads back its outputs XORed with `0xA5A55A5A`.
- The board's addresses are emacZero's defaults: IP `192.168.137.200` and
  MAC `02:00:00:00:00:01`.
- LEDs: 0 is the link seen at start-up (the PHY setup sequencer checks
  once), 1 is a host holding the session, 2 toggles on each accepted
  request, and 3 toggles on each reply sent.

## Build

Check out the MAC first, then build with Vivado:

```
git submodule update --init --checkout third_party/emaczero
python examples/arty_a7/eth/build_eth.py
```

Pass `--vivado PATH/TO/vivado` if Vivado is not on `PATH`. The bitstream,
reports and logs go to `build/arty_a7_eth/`. The build fails if timing is not
met. emacZero's own `fcapz` submodule is not needed, so leave out
`--recursive`.

## Program and connect

Cable the board to a host network port with the address `192.168.137.1/24`.
A direct cable works. The cable can go in before or after programming; with
no link at start-up the board skips its gratuitous ARP and LED 0 stays off,
but it answers as soon as the link comes up.

The design has no JTAG register interface, so program it with Vivado alone,
with `hw_server` running:

```
vivado -mode batch -source examples/arty_a7/eth/program_eth.tcl
```

Pass `-tclargs BITFILE [HW_SERVER_URL]` for another bitstream or server. Vivado's
Hardware Manager works too. Then check that the board answers ping:

```
ping 192.168.137.200
```

Everything else runs over UDP:

```
fcapz --udp 192.168.137.200 discover
fcapz --udp 192.168.137.200 eio-write --instance 2 0xCAFEF00D
fcapz --udp 192.168.137.200 capture --trigger-value 0x1234 --trigger-mask 0xFFFF \
  --depth 16384 --pretrigger 8000 --posttrigger 8383 --format vcd --out ramp.vcd
```

Captures are read with `READ_PACKED`, which sends only the bytes each sample
and timestamp uses: half the data of whole register words for slot 0's
16-bit samples, 13 bytes of 16 for slot 1's 100-bit samples. A window
longer than one reply goes out as one `STREAM_READ`, answered by as many
replies as it takes, and `BATCH` runs several register accesses in one
request.

The web GUI, RPC and MCP reach the board the same way (backend `udp`); see
the spec's [host section](../../../docs/specs/udp_register_link.md#udp-host).
One host holds the board at a time. A second host gets `BUSY` until the first
closes its session or leaves it idle, or until it takes the session over with
`--udp-takeover`.

## Hardware test

With the board programmed and reachable, run this from the repository root:

```
python -m pytest examples/arty_a7/eth/test_hw_eth.py -v
```

The test covers discovery, EIO write and read-back, captures, a 16384-sample
capture read packed and whole-word, 100-bit captures with timestamps,
continuous capture (gapless raw blocks, and the rate at full speed), writes
run exactly once and reads and captures under 15% injected loss each way,
pipelined block reads, and a sustained read that checks every word.

| Variable | Effect |
|---|---|
| `FPGACAP_ETH_HOST` | the board's address (default `192.168.137.200`) |
| `FPGACAP_ETH_SUSTAIN_S` | seconds of sustained reading (default 20) |
| `FPGACAP_SKIP_HW` | skip the test |

On a direct cable from a Windows host, block reads with four requests in
flight run at about 10 MB/s of register data, close to what 100 Mbit/s
carries. The spec's [throughput](../../../docs/specs/udp_register_link.md#udp-throughput)
section has the measurements.

## Files

| File | What it is |
|---|---|
| `arty_a7_eth_top.v` | Top: emacZero MAC, ARP, ping and transmit arbiter, the UDP adapter and framer, and the ELA and EIO |
| `arty_a7_eth.xdc` | emacZero's Arty constraints plus the sample-clock crossings |
| `build_eth.py`, `build_eth.tcl` | Vivado non-project build |
| `program_eth.tcl` | Programs the bitstream over JTAG |
| `test_hw_eth.py` | Opt-in hardware test |
| `eth_debug_architecture.json`, `.svg` | Architecture diagram and its source |
