# 14 — Transports

> [!NOTE]
> **Goal**: understand the `Transport` abstract base class, the built-in
> backends (AMD/Xilinx hw_server, OpenOCD, Quartus USB-Blaster, direct FTDI,
> and the serial TAP bridge), the named
> `IR_TABLE_*` presets that handle the AMD/Xilinx per-family IR opcode
> differences, the readiness wait that catches "FPGA isn't programmed yet",
> the TCL injection prevention, and how to add a new transport.

## What a transport is

A `Transport` is the host-side bridge between the Python `fcapz`
controllers and the JTAG cable hardware.  It provides four
operations the controllers care about:

| Operation | Purpose |
|---|---|
| `connect()` | Open the cable, validate FPGA readiness if a bitfile was passed |
| `select_chain(chain)` | Switch to a BSCANE2 USER chain (`1`..`4`) — internally this picks an IR opcode from the `ir_table` |
| `read_reg(addr)` / `write_reg(addr, value)` | 49-bit DR scan against the chain's register interface |
| `raw_dr_scan(bits, width)` / `raw_dr_scan_batch(...)` | Raw DR shift for the burst engines (32-, 72-, 256-bit) |
| `raw_dr_capture(width, tdi=0)` | One long DR scan shifting a constant TDI, returning TDO (the EJTAG-AXI streaming read). The default builds the word and calls `raw_dr_scan()` |

For EJTAG-AXI on Arty / `hw_server`, the batched form matters in
practice: isolated USER4 raw scans were observed to return zeros on
that setup even though the bridge was alive, while the same USER4
traffic worked when kept inside one `raw_dr_scan_batch()` / single
XSDB `jtag sequence`.

There is also `read_block(addr, words)` for batched register reads.
It is abstract, so every transport implements it: a loop of
`read_reg()` is enough, and transports that want to batch round-trips
for throughput do more (the AMD/Xilinx hw_server transport uses it for
the ELA burst readback). Default AMD/Xilinx builds keep those wide burst scans on
the selected ELA control chain; pass `single_chain_burst=False` only
for legacy two-chain builds.

Burst readout is declared, never probed: a build with no burst path at
all (`SINGLE_CHAIN_BURST=0` with `BURST_EN=0`) is opened with
`burst=False` (CLI `--no-burst`, RPC `"burst": false`, GUI "Burst
readout: None"), and every capture is then read through the register
window. Otherwise a burst that fails is raised, with a hint naming the
option that matches the build; it is never read around, since a JTAG
fault mid-burst would otherwise come back as a slow, silent re-read.
The frontends do not pass these options to every backend: the serial TAP
bridge takes `burst=False` from Python only (the CLI and RPC build it from
the port and baud rate alone), and `QuartusStpTransport` picks its burst path
per core (the separate data chain for a standalone ELA of any sample width,
the core's own instance for an AXI monitor or a managed slot), so it ignores
`single_chain_burst` / CLI `--two-chain-burst`.

Two kinds of older bitstream are read differently.  A v0.3.0 core (it has no
`COMPARE_CAPS`) is always read through the register window, because its burst
engine returns data in the scan that newer ones use for priming.  That core's
window reads cross into the sample clock and back, so the host reads each word
twice and keeps the second value.  This makes the readout slower.  Nothing in
the data shows whether a v0.3.0 capture is right, so the host logs a warning
on every one.  Rebuild the design with a current release.  The limits are:

- With the sample clock stopped, every window read returns the same old value.
- With a sample clock far slower than JTAG, reading twice is not enough and
  words come back late.  In simulation with a 16.7 MHz TCK, 1.25 MHz was read
  correctly and 500 kHz was not.
- Timestamps wider than 32 bits lose their upper bits.
- It stores one sample more than the capture length.  A capture that fills the
  buffer, or a segment, therefore loses its first sample, and the first sample
  and timestamp read are the last ones stored.
- With storage qualification, a trigger on a sample that the qualifier rejects
  is missing from the capture, and the first sample is the one after it.
- The last segment of a segmented capture is overwritten at its base.
- A trigger before the pre-trigger samples are stored is not held back, so
  those samples are whatever the buffer held.
- With decimation, a trigger on a skipped sample clock is missing from the
  capture.

v0.4.x cores can put old samples in a capture.  The host looks at the state of
the core when it arms, and warns on each capture that may be affected:

- **One segment, with pre-trigger samples**, armed while the core still holds a
  finished capture: samples before the trigger can be from before that
  capture.  Call `reset()` before `arm()` to avoid it, after `configure()` and
  with `CaptureConfig.startup_arm` off: otherwise the reset may itself start a
  capture, which `arm()` can find finished, so the host keeps warning.  When
  `configure()` has just turned `startup_arm` off, give the sample clock a few
  cycles before the reset (a slow or paused clock may not have them yet): a
  reset in the first two cycles can still start that capture, with no warning.
- **Several segments**, armed from idle (the first arm, or the first after a
  reset) or before all segments were captured: segment 0 can start at the wrong
  address and hold old samples.  Arm again after a finished capture to avoid
  it.  The Verilog core of v0.4.9 does not have this fault when idle, but
  cannot say so, so it gets the warning too.

A capture that the session did not arm, or armed before it reconnected, gets
either warning, because the host cannot know.

A third fault gets **no warning**, because nothing tells which cores have it:
in the Verilog core of v0.4.9 with `INPUT_PIPE` of 1 or more, the sample stored
as the core is armed keeps its old value.  It is in the capture when the trigger
comes within `pretrigger` samples of the arm, also after a `reset()`.  Another
`reset()` of the idle core shortly before can leave a second such sample.

Rebuild the design with a current release to remove these faults.

A v0.4.x
core built with `USER1_DATA_EN=0` answers the window with zeros and cannot
say so.  The host raises `DataWindowError` when the timestamps of the trigger
sample and the one after it both read 0.  Where that proves nothing (no
timestamps, no sample after the trigger, storage qualification on), it logs a
warning when everything read
through the window is 0.

The 256-bit burst DR packs **whole samples** per scan, so `read_block`
uses it only when a sample fits one 32-bit word (`SAMPLE_W <= 32`); it
gates on the selected core's `SAMPLE_W`, read fresh before every burst, so it
is correct when a session hops between an ELA and a monitor or between
core-manager slots. That width is also the unpacking stride — sample *i* sits
at bit `i * SAMPLE_W` — so widths that do not divide 256 (24, 30, …) decode
correctly. Wider cores — notably the AXI
monitor (`SAMPLE_W=160`) — are read with `read_sample_block()`, one sample
per scan, which returns each sample as 32-bit words for `capture()` to
reassemble. A slot without burst wiring, or a request the burst engine
cannot take (`BurstUnavailableError`, raised before any scan: burst off,
or a width outside 1..256), is read through the 32-bit-word DATA window
instead; any other burst failure raises, and a burst that runs but
returns the wrong number of samples raises `BurstIntegrityError`. Feeding a
wide core's 32-bit *word* count to the burst engine would build a
multi-hundred-KB single-line TCL scan sequence that xsdb never
completes — a hard readback hang, not a throughput issue.

A burst on a separate data chain first writes `BURST_PTR` and runs one
discarded scan, then writes `BURST_PTR` again.  Its engine sees the start only
during a data-chain scan, so a pointer write left behind by an interrupted
session would otherwise hide it.

Every burst readback is a single pass.  The `BURST_PTR` write, its
idle (real TCKs) and every burst scan run as one JTAG
transaction, so nothing else can reach the chain mid-burst.  The first scan
starts the fill of the staging register and is not returned as data.  Behind a
core manager that advertises the burst header (`MGR_CAPS` bit 4), that
priming scan carries a header (slot, start pointer, sample width, epochs)
which the host checks, raising `BurstIntegrityError` on a mismatch; otherwise
it is discarded.  The sample payload itself carries no CRC: the reference
Arty and DE25-Nano hardware tests capture a
free-running counter and require adjacent samples to increment by +1 when
decimation is disabled.  Designs with critical readback requirements should
check a similar application-level invariant.

An **optional** extension method `read_timestamp_block(addr, words,
timestamp_width)` accelerates timestamp readback via the burst path.
The host checks for it via `getattr(transport,
"read_timestamp_block", None)` and falls back to `read_block` when
absent.  See "Timestamp burst readback" below.

The full ABC contract is documented in
[`specs/transport_api.md`](specs/transport_api.md) — it's the
spec you implement against if you're adding a new backend.

## The built-in transports

### `XilinxHwServerTransport`

Drives Vivado's `hw_server` daemon via `xsdb` (the AMD/Xilinx system
debugger console).  This is the **default for AMD/Xilinx boards** and
hardware-validated on Arty A7-100T (direct FTDI is too).  The Arty S7-25
example added after 0.5.2 (unreleased, PR #85) also runs over it: its
contributor reported its 3 hardware tests (probe, capture, EIO) passing.

```python
from fcapz import XilinxHwServerTransport

t = XilinxHwServerTransport(
    host="127.0.0.1",
    port=3121,
    fpga_name="xc7a100t",                 # JTAG target name
    bitfile="my_design.bit",              # optional, programs FPGA on connect
    ir_table=None,                        # default = 7-series IR codes
    ready_probe_addr=0x0000,              # polled after programming until non-zero
    ready_probe_timeout=2.0,              # seconds
    read_timeout_sec=None,                # None = $FCAPZ_XSDB_TIMEOUT or 60 s
)
t.connect()
```

Responses are read through a reader thread and a queue, never straight
from the pipe, so every call has a deadline. `xsdb` can stay alive and
stop answering, and a bare `readline()` on that returns never — which
wedges whatever thread is driving the transport. When the deadline
passes the process is killed and the transport refuses further use until
reconnected, because the unread reply would otherwise be paired with the
next request. `cancel()` (used by the MCP watchdog) does the same from
another thread, ending a wait immediately. After a Ctrl+C in a call the
transport drops that call's reply if it ends within a second, and stays
usable; otherwise it is torn down too. `fpga -file` gets its own,
much longer budget — a large bitstream is minutes, not seconds.

What `connect()` does:

1. Spawns `xsdb` as a subprocess (uses `xsdb_path` if set,
   otherwise looks on `PATH`).
2. Sends `connect -url {tcp:HOST:PORT}` to xsdb's stdin, braced as one
   Tcl word.  The host and port are checked when the transport is
   constructed: a host that is not a DNS name or an IPv4 address (XSDB
   takes no IPv6 literal) or a port that is not a whole number in
   `1..65535` is refused.  Both the braces and the checks are on `main`,
   unreleased; 0.5.2 sends `tcp:HOST:PORT` unchecked.  See
   [TCL injection prevention](#tcl-injection-prevention).
3. If `bitfile` is set: waits for a live FPGA target (step 4), selects the
   **configuration target** (see below), then sends `fpga -file {BITFILE}`
   and `after <ms>` (GUI default 200 ms post-program delay).
4. Waits for a JTAG target matching `fpga_name`, selects it with
   `jtag targets -set -filter`, and confirms it with one IDCODE scan.
   About 1 s after the last xsdb client exits, hw_server releases its
   cables one after another; once a client is connected again it reopens
   and rescans them all, which can take several seconds with a few boards
   attached. A client that connects after the release has begun does not
   stop it: some cables are listed closed, and a target on a cable still
   open answers a scan, then drops out with "JTAG node is not accessible"
   until the reopen finishes. So connect first waits until hw_server
   reports every cable open and initialized: none closes on its own while a
   client is connected, so that marks the end of the release. A cable
   reporting an error (its board powered off, say) is not waited for. It then waits
   for the target to be listed (a board still powering up, say). Both waits
   share `target_wait_timeout` (default 10 s; with no release under way a
   live target is selected in milliseconds); a cable still closed or a
   target still missing at the deadline is an error. A select or IDCODE scan
   that fails (two boards matching `fpga_name`, say) is raised at once.
   One window remains, and only hw_server could close it. A client whose
   connect lands right as the release starts can be told every cable is
   open for about 0.2 s after hw_server has decided to close one, and
   hw_server reports no closing state to wait on. The target then drops
   out for about 1 s: either connect's IDCODE scan fails, or connect
   succeeds and the reads just after it fail. Both fail with "JTAG node is
   not accessible"; neither returns wrong data. To avoid it, don't start a session within about 1 s of the
   previous one exiting, or keep one xsdb client connected throughout.
   The timeout bounds this polling, not a single xsdb command: as
   everywhere on this transport, a command hw_server never answers is
   waited for.
5. **Runs the readiness wait** — see "Readiness wait" below.

The connection persists until you call `close()` or the
subprocess dies.

#### Two target namespaces, and why programming picks a different one

xsdb has two separate target trees, and configuration uses the second:

* `jtag targets` — the **JTAG scan chain**. Nodes are named for the part
  (`xc7a100t`, `xck26`, `xczu7`). This is what step 4 selects, for the raw
  IR/DR scans the analyzer does.
* `targets` — the **debug targets**. On a standalone FPGA there is one node
  per device, named for the part. On Zynq UltraScale+ MPSoC (Kria xck24 /
  xck26, ZCU+ xczu\*) there is **no node named for the part at all**: the tree
  is `PS TAP` → `PMU`/`PL`, plus `PSU` → `RPU`/`APU`, and `fpga` works from
  `PS TAP`.

So the configuration target is chosen by trying, in order:

```tcl
targets -set -filter {jtag_device_name =~ "PART" && name =~ "PS TAP"}
targets -set -filter {jtag_device_name =~ "PART" && name =~ "PART"}
```

Both are scoped by `jtag_device_name`, because several boards can be attached
at once and each MPSoC contributes its own node named `PS TAP` — the part name
is the only thing that distinguishes them. If neither matches, `connect()`
raises rather than programming nothing.

Verified on a chain carrying an Arty A7 (`xc7a100t`), a KV260 (`xck26`) and a
ZCU-class board (`xczu7`) simultaneously, xsdb 2025.2.

> [!NOTE]
> **Fixed in 0.5.0.** Programming previously filtered `targets` by the
> part name, which matches nothing on MPSoC. xsdb printed an error, the
> transport discarded it, `fpga -file` loaded nothing, and the session then ran
> against whatever configuration was already in the FPGA — wrong data with no
> warning. Both commands now run with error checking (see below).

#### xsdb error checking

xsdb reports a failure by *printing* a message and carrying on; a piped session
has no per-command exit status. `_send()` therefore returns the printed text
and lets the caller interpret it, which suits the read commands whose output is
parsed anyway. Commands whose only failure signal *is* that message —
`targets -set`, `fpga -file` — are sent with `check=True`, which wraps them in
a Tcl `catch` and raises `RuntimeError` instead of letting the failure pass.

**Why `connect()` can feel slow:** `fpga -file` dominates (bitstream size
and USB/JTAG speed — often tens of seconds). After that, the readiness
poll issues one full JTAG register read per interval until `VERSION` is
non-zero (GUI default timeout 60 s, interval 20 ms). Spawning `xsdb` and
`connect -url tcp:…` is usually sub-second on a warm `hw_server`.

**Profiling (no cProfile required):** set environment variable
`FCAPZ_LOG_CONNECT_TIMING=1` before starting the GUI or CLI. Logger
`fcapz.transport.hw_server` then emits phase timings for
`XilinxHwServerTransport.connect()` (spawn, TCP attach, programming,
JTAG target select, ready poll). The GUI connect worker also logs
`transport_build`, `transport.connect`, and `probe()` durations on
logger `fcapz.gui.connect`.

#### Timestamp burst readback

`XilinxHwServerTransport` implements the optional
`read_timestamp_block(addr, words, timestamp_width)` method, which
reads timestamp data from the ELA's timestamp BRAM using the same
256-bit DR burst path used for sample data. Default AMD/Xilinx transports
use the selected ELA control chain; `single_chain_burst=False` selects
legacy DATA_CHAIN readout.

The key difference from a sample burst:

Note: current hardware uses the same priming-scan behavior for timestamp
bursts as for sample bursts; the host discards that first 256-bit scan.

- `BURST_PTR` is written with `bit[31]=1` to switch the staging mux
  to the timestamp BRAM instead of the sample BRAM.
- `words_per_scan = 256 // timestamp_width` (e.g. 8 words per scan
  for 32-bit timestamps).

The host `Analyzer._read_timestamps()` uses this path automatically
when the transport supports it, avoiding the much slower per-word
USER1 readback that previously caused duplicate/backward timestamp
bugs (BUG-004).

```python
# Called internally by Analyzer.capture() — you don't call this directly
timestamps = transport.read_timestamp_block(0x1100, capture_len, 32)
```

#### Long scans and the chain lock

Two methods serve the EJTAG-AXI [streaming read](07_ejtag_axi_bridge.md#streaming-read):

- `raw_dr_capture(width, tdi=0)` shifts one DR scan of a constant TDI
  with `drshift -tdi`, so no per-bit Tcl string goes in, and reads TDO
  back with `run -hex`.  A 270 kbit scan costs about its TCK time.
- `jtag_lock(timeout_ms=5000)` / `jtag_unlock()` wrap xsdb's
  `jtag lock` / `jtag unlock`.  One `jtag sequence` always runs
  uninterrupted, but between two sequences other hw_server clients (a
  soft-CPU debugger, the Vivado hardware manager, hw_server's own
  polls) can scan the chain.  A protocol that keeps state across
  sequences holds the lock for its whole length.  `jtag_lock()` raises
  `RuntimeError` when the lock is not granted; `jtag_unlock()` is best
  effort.  Only `XilinxHwServerTransport` has them; `stream_read()`
  looks them up with `getattr` and runs unprotected without them.

### `OpenOcdTransport`

Talks to OpenOCD's TCL listener (default port `6666`) via raw
`irscan` / `drscan` commands.  Cross-platform, vendor-neutral,
usually **slower than hw_server** per scan.  Each burst readout goes to
OpenOCD as one Tcl command line (a run of identical scans becomes a Tcl
`for` loop), so no other client can interleave a scan within a burst.
`raw_dr_scan_batch()` sends its scans as separate commands.

```python
from fcapz import OpenOcdTransport

t = OpenOcdTransport(
    host="127.0.0.1",
    port=6666,
    tap="xc7a100t.tap",
    ir_table=None,
)
t.connect()
```

OpenOCD must already be running with a board config that has the
right TAP defined:

```bash
openocd -f examples/arty_a7/arty_a7.cfg
```

The transport opens a TCP socket to OpenOCD's TCL listener,
sends commands like `irscan xc7a100t.tap 0x02 ; drscan xc7a100t.tap 49 0x...`,
parses the hex responses.  No subprocess, no Vivado required.

Each register access is one command line: a read is
`irscan; drscan; runtest; irscan; drscan`.  OpenOCD's Tcl server runs a
whole line before it serves another client, so behind a core manager the
slot select at the head of the line holds for the access even with a second
program on the same OpenOCD server.

OpenOCD does **not** program the FPGA from this transport — you do
that separately with `pld load`, an `init`-time script, or your own
`openocd -c "...; init; pld load 0 my.bit; exit"`.

#### Tap auto-detect

The tap name must match a tap defined in the running OpenOCD config.  Pass
`tap="auto"` (or leave it empty) and `connect()` resolves it to the first name
OpenOCD reports from `jtag names` — handy for single-FPGA chains where you don't
want to hard-code the name.  The helper `fcapz.transport.list_openocd_taps()`
returns that list; the GUI's **Scan** button uses it to populate the TAP field
for the OpenOCD backend.

#### Burst readback over OpenOCD

With `burst=True` the transport reads the ELA data window through the
wrapper's 256-bit burst engine instead of one 49-bit register read per
sample.  The `BURST_PTR` write and every burst scan go in one Tcl
command line, the scans in a `for` loop that collects each `drscan` result
with `lappend`, so a capture costs one TCL round trip instead of two per
sample.  On the PolarFire Discovery Kit, through a `remote_bitbang`
bridge on the FlashPro5, 1024 8-bit samples come back in about 0.06 s; the
same capture through the register window took about 41 s.  How fast it goes
depends mostly on the adapter path.

- **Default:** the constructor defaults to `burst=False` for every IR table,
  the PolarFire preset included; Python callers pass `burst=True`.  The CLI,
  RPC and GUI turn it on for the PolarFire preset
  (`openocd_burst_default()`) and leave it off otherwise.  The CLI's
  `--burst` / `--no-burst` and the RPC's `"burst"` override that.  Gowin
  wrappers have no burst engine.  The Intel wrapper
  bursts on a second chain only (`single_chain_burst=False`, CLI
  `--two-chain-burst`); the ECP5 wrapper bursts on its control chain, like
  the PolarFire one (the default `single_chain_burst=True`).  Burst over
  OpenOCD is hardware-validated on PolarFire only.
- `read_block` bursts only for cores with `SAMPLE_W <= 32`.  Wider samples
  and timestamps go through `read_sample_block` / `read_timestamp_block`, as
  on hw_server.
- Any 49-bit scan between the `BURST_PTR` write and the last burst scan
  ends a single-chain burst.  OpenOCD's Tcl server runs a whole line before
  it serves another client, so no other program's scan lands inside it.
- Behind a core manager the line starts with the slot select, before
  `BURST_PTR`, and a burst on the control chain ends with a VERSION read and
  idle clocks that let the last staging fill finish, as on `hw_server`.  Its
  priming scan is checked against the burst header.  A two-chain session
  bursts a managed slot on the control chain, the only chain a manager
  answers on.  Run-length counts burst too (`read_run_length_block`).
- After a Ctrl+C in a call, the transport sends a marker command and drops
  everything up to its answer.  If that takes more than a second the session
  is dropped, and the next call raises `ConnectionError`: reconnect.
- OpenOCD answers only when the whole line has run, so the read timeout
  grows with the burst: 5 s plus 50 ms per scan.

#### Gowin over OpenOCD

Gowin boards use this transport with `ir_table=OpenOcdTransport.IR_TABLE_GOWIN`
(ER1/ER2 → chains 1/2).  The CLI auto-selects it for `--tap GW...`; in code,
pass it explicitly.  The ELA sits on chain 1; a shared-chain EIO (`EIO_EN=1`) is
reached on chain 1 at base offset `0x8000`
(`EioController(t, chain=1, base_addr=0x8000)`).  See the
[BRS-100-GW1NR9 example](../examples/brs_100_gw1nr9/README.md).

#### PolarFire over OpenOCD

PolarFire and PolarFire SoC use this transport with
`ir_table=OpenOcdTransport.IR_TABLE_POLARFIRE` (USER1/USER2 = IR `0x20`/`0x21`).
The CLI and board discovery select it for a tap name starting with `MPF`.

- A device has one `UJTAG`, so a design gets one fcapz wrapper.  An EIO next
  to the ELA rides on chain 1 at offset `0x8000` (`EIO_EN=1`), as on Gowin.
- `UJTAG`'s JTAG pins must reach top-level ports; the wrappers pass them
  through on their `*_pad_*` ports, and Libero binds those ports to the
  dedicated pins.
- On PolarFire SoC the MSS RISC-V debug module answers at IR `0x10`/`0x11`.
  Declare only the FPGA TAP in the OpenOCD config (no RISC-V `target create`)
  unless you also debug the MSS, and keep the fcapz IRs out of that range.
- With the PolarFire preset, the CLI, RPC and GUI read captures by burst (see
  above; in Python pass `burst=True`): on USER1
  by default (`SINGLE_CHAIN_BURST=1`), or on USER2 for a
  `SINGLE_CHAIN_BURST=0` build (`single_chain_burst=False`).
- On Windows, Microchip's FlashPro driver owns the embedded FlashPro5's JTAG
  channel, so OpenOCD's `ftdi` driver cannot open it.  Use
  [`FtdiMpsseTransport`](#ftdimpssetransport) instead, which goes through that
  same driver, or keep OpenOCD and run it through
  [`fcapz openocd-bridge`](#openocd-on-windows-through-fcapz-openocd-bridge).

See the [Discovery Kit example](../examples/mpfs_disco_kit/README.md).

#### OpenOCD on Windows through `fcapz openocd-bridge`

On Windows, FTDI-based cables that ship with a vendor driver (the embedded
FlashPro5, Digilent cables) are bound to FTDI's D2XX driver, and OpenOCD's
`ftdi` driver cannot open them.  `fcapz openocd-bridge` opens the cable
through D2XX and serves it to OpenOCD over `remote_bitbang` on `127.0.0.1`
(see the [CLI reference](10_cli_reference.md#openocd-bridge)).  OpenOCD then
uses `adapter driver remote_bitbang` in place of the `ftdi` adapter lines; the
TAP declarations and everything above stay the same.  TRST is driven on the
FlashPro5's nTRST pin; on other adapters use `reset_config none`, which the
bridge prints with the adapter lines.  On the PolarFire
Discovery Kit the full hardware suite runs this way, captures by burst
(1024 samples in about 0.05 s).  The bridge drives each TCK edge as a pin
write, so it is slower than OpenOCD's own `ftdi` driver for long scans; for
fcapz alone, [`FtdiMpsseTransport`](#ftdimpssetransport) is faster still.

Some FT2232-compatible adapters (the BRS-100's) implement only MPSSE's
clocked commands: pin writes (`0x80`) do nothing and pin reads (`0x81`)
return a constant.  The bridge checks for that when it opens the adapter
and then sends each rising TCK edge as a one-bit clocked command, which
also reads TDO where OpenOCD samples it; it says so when it starts.  TRST
is not driven there.  The Gowin BRS-100 hardware suite runs this way.

#### Efinix (Trion / Titanium) over OpenOCD

Efinix boards use this transport with
`ir_table=OpenOcdTransport.IR_TABLE_EFINIX` (JTAG User TAP USER1/USER2 →
chains 1/2).  The CLI auto-selects it for `--tap trion...`, `--tap titanium...`,
or `--tap efinix...`; in code, pass it explicitly.

Unlike Xilinx `BSCANE2` or Intel `sld_virtual_jtag`, the Efinix JTAG User TAP
is **not an RTL primitive** — it is added as a block in the Efinity Interface
Designer, which surfaces its signals as top-level ports.  Trion packages have
**two** hard JTAG User TAP blocks (`JTAG_USER1`, `JTAG_USER2`), the Ti60F225
has four, and the T8F49 package has none.  Add `JTAG_USER1` and `JTAG_USER2`
and wire them to [`fcapz_ela_efinix`](../rtl/fcapz_ela_efinix.v)'s exposed
`jtag1_*` (control) and `jtag2_*` (burst) port groups.  The ELA sits on chain 1.  In an Interface
Designer script (`.isf`), that is:

```python
for n in (1, 2):
    design.create_block(f"jtag{n}", "JTAG")
    design.assign_resource(f"jtag{n}", f"JTAG_USER{n}", "JTAG")
    for sig in ("CAPTURE", "DRCK", "RESET", "RUNTEST", "SEL", "SHIFT",
                "TCK", "TDI", "TMS", "UPDATE", "TDO"):
        design.set_property(f"jtag{n}", sig, f"jtag{n}_{sig.lower()}", "JTAG")
```

The wrapper uses `TCK`, `TDI`, `TDO`, `CAPTURE`, `SHIFT`, `UPDATE` and `SEL`.
`DRCK` is accepted but unused, and the burst chain ignores `UPDATE`, so
synthesis reports those ports, plus any `RESET` / `RUNTEST` / `TMS` you wire
up, as unconnected.  That is expected.  Constrain both `TCK` ports as clocks,
asynchronous to the sample clock.

`IR_TABLE_EFINIX = {1: 0x08, 2: 0x09}` matches the USER1/USER2 opcodes in the
BSDL Efinity 2025.1 generates for the T20F256 and the Ti60F225.  The IR is
4 bits on Trion and 5 bits on Titanium; OpenOCD takes that from the tap
definition (`jtag newtap ... -irlen 4` or `-irlen 5`).

> **Status.** The Verilog wrapper synthesizes, places and routes with Efinity
> 2025.1 on a Trion T20F256 and a Titanium Ti60F225, and the VHDL wrapper on
> the T20F256.  Both User TAP blocks bind and timing closes.  It has not run on
> hardware yet.  That run still has to confirm that `TCK` reaches the fabric
> free-running and that the strobes behave as on `BSCANE2`.

### `TapBridgeTransport` (and `SerialTapTransport`)

For boards that expose **no JTAG to the fabric at all**.  Instead of a hard TAP
block the design instantiates
[`fcapz_tap_bridge`](../rtl/fcapz_tap_bridge.v), which reproduces the
fpgacapZero TAP contract (`tck`, `tdi`, `tdo`, `capture`, `shift`, `update`,
`sel`) from a stream of bytes.  Everything behind it — `jtag_reg_iface`,
`jtag_burst_read`, `fcapz_ela`, `fcapz_eio` — is bit-identical to the JTAG
case, so this is a change of delivery, not of protocol.

**Protocol and physical layer are separate on both sides**, so a new link type
does not mean a new protocol:

| Layer | RTL | Host |
|---|---|---|
| Protocol + TAP | `fcapz_tap_bridge.v` | `TapBridgeTransport` |
| UART PHY | `fcapz_uart_tap.v` | `SerialTapTransport` |
| ELA wrapper | `fcapz_ela_uart.v` | — |
| Tiny ELA wrapper | `fcapz_ela_tiny_uart.v` | — |

To carry the virtual TAP protocol over SPI, USB-FIFO or TCP, write the PHY
on each side. The RTL module produces the byte interface. The
`TapBridgeTransport` subclass implements `_open`, `_close`, `_write_bytes`
and `_read_bytes`. The wire
format, identity probe and register semantics come for free.
For direct access to a decoded register bus over SPI, see
[Direct SPI register access](#direct-spi-register-access).

```python
from fcapz.transport import SerialTapTransport

t = SerialTapTransport("COM5", baudrate=1_000_000)    # /dev/ttyACM0 on Linux
t.connect()
```

Requires pyserial: `pip install 'fpgacapzero[serial]'`.

Chain numbers are the RTL front-end's `sel[]` index (1-based), so unlike the
JTAG transports there is **no IR table** — the chain travels in the command
itself.  RPC sessions on this transport report `ir_table: null` rather than a
preset name, for the same reason.  `fcapz_ela_uart` maps chain 1 to the control registers and chain 2 to
the burst readout.  `fcapz_ela_tiny_uart` has chain 1 only (see
[the tiny ELA](04_rtl_integration.md#the-tiny-ela-fcapz_ela_tiny)), so its
samples come back through the register window.

`connect()` first asks the bridge for its identity (magic `FCZU`, protocol
version, chain count, `MAX_DR_BITS`, and a PHY-defined byte), so a wrong port
fails with a clear message rather than returning garbage.  `num_chains` and
`max_dr_bits` are then available on the transport and enforced host-side
before a scan is sent.  A failed identity probe **closes the port** — the wrong
port on a development machine is usually a JTAG probe or a programmer, which is
not hardware to keep an exclusive handle on.

`link_info()` returns the negotiated bridge identity as a dict once connected
(`kind`, `channel`, `proto_version`, `num_chains`, `max_dr_bits`, and `baudrate`
over serial); the RPC `connect` reply carries it as `link`, so a UI can show
what it is actually attached to.  JTAG transports negotiate nothing and return
`None`.  `transport_kind` is `"bytestream"` here and `"jtag"` elsewhere.

The burst chain is a streaming DR, not a register interface, so the transport
reports it in `unprobeable_chains` and the generic core sweeps skip it.  A scan
there would advance the burst reader's staging registers (harmless in practice —
a real burst start reinitialises them) and, worse, burst data that happened to
contain an ELA or EIO magic word would be reported as a core that is not there.

One consequence of the exclusive port: a side controller that needs a
**second** transport beside the analyzer's -- EJTAG-AXI, EJTAG-UART, or an EIO
on another chain with no core-manager slot named -- cannot have one, since a
JTAG probe daemon multiplexes connections but a serial link cannot.  The RPC
server refuses those rather than failing with the OS's port-in-use error.  An
EIO the session's transport reaches itself (on its chain, or in a core-manager
slot) shares that transport and works.

The wire protocol is documented in the header of `rtl/fcapz_tap_bridge.v`.  It
is framed and status-coded, and the parser hunts for a start-of-frame byte
between commands, which is what lets the link survive the junk a
configuration-pin handover leaves behind.

There is no frame length or checksum, so a lost byte is recovered by time
instead.  If a command stalls mid-parse for `RX_TIMEOUT_US` (a
`fcapz_uart_tap` / `fcapz_ela_uart` parameter, 10 ms by default; 0 turns it
off; rounded up to whole clocks, and clamped at 2^31-2 of them), the bridge
drops it and goes back to hunting for start-of-frame.  It
does so silently, and always before the scan starts, so a dropped command
never touches the TAP.  On the host side, a transaction that fails without a
complete reply (no reply, a short one, or bad framing) waits until the link
has been quiet for `RESYNC_QUIET_S` (50 ms), discarding anything that arrives,
before raising.  By then the bridge has dropped whatever it was waiting on, so
the next command starts clean, without a board reset.  A reply that begins only
after that quiet time would still be read as the next command's: nothing in the
protocol tells them apart.  A bridge error status
is a complete reply, and needs no resync.  A Ctrl+C in a call
resyncs the same way, once the command has had time to go out.  The drain allows for the failed
reply's own wire time, so a long burst reply on a slow link is drained rather
than given up on; a link that still will not go quiet, or whose port
reports an error in the middle of a transaction or of this wait, leaves the transport
**out of step**, and every later command raises `ConnectionError` until it is
reconnected, since any reply could then be the tail of the old one.

`timeout` (2 s by default) is how long the link may be **silent**, not how
long a reply may take: a reply is read for as long as its bytes keep arriving.
A burst reply is the whole readback in one piece -- 4 kB for a 4096-sample
8-bit capture, over four seconds at 9,600 baud -- and the bridge streams it
scan by scan at a pace set by the fabric clock, which the host cannot know, so
no fixed deadline would fit every build.  The drain after a failed reply does
allow for its wire time at the configured baud (10 bits a byte); through a
USB-CDC bridge to an MCU (as on Forgix), pass the rate of the MCU-to-FPGA UART,
the slowest hop.

Corrupted bytes inside a command are not detected: they are parsed as data,
like any other byte.  The timeout recovers lost bytes, not wrong ones.

#### Burst readback

`read_block()` on the DATA window (`0x0100`) uses the ELA's burst chain, the
same way the Xilinx and Intel transports do.  First comes the start sync: a
control-chain write to `BURST_PTR`, an idle, and one wide scan that is
discarded.  Then the burst itself: `BURST_PTR` again, an idle, one priming
scan whose capture starts the staging fill and which is discarded too, and one
wide scan per group of samples.  With a 64-bit DR and an
8-bit core that is 8 samples per scan instead of one 32-bit word per *two*
49-bit scans — about 1.05 bytes per sample on the wire against ~48.

The scan width barely matters to that figure: a batched reply carries one
packed DR per scan under a single header, so widening the DR mostly just moves
the same bytes in bigger groups.  It does grow the discarded priming scan, so
wider is fractionally *worse* on the wire as well as costing buffer in the
fabric.  `fcapz_ela_uart` therefore defaults `BURST_W` to 64; the hard-TAP
wrappers keep 256, where the scan engine is free silicon.

The sync scan is a command of its own.  The priming scan and the data scans
travel as **one** `CMD_BREAD` command and one reply
(bridge protocol 2 and later).  That is not mainly a byte saving — it removes a
USB CDC round trip per scan, and a 1024-sample 8-bit readback on the default
64-bit DR is 129 of them (128 data scans plus the prime; about 33 on a 256-bit
DR), which costs about as much as the bytes do.  A protocol-1 bridge is driven one scan at
a time instead; the result is identical either way.

The burst width defaults to the bridge's `MAX_DR_BITS`, since `fcapz_ela_uart`
ties the two together (`MAX_DR_BITS(BURST_W)`); pass `burst_dr_bits` if a
wrapper sizes them apart. For samples and timestamps, the host uses the
register window when a burst is unavailable before readout. For example,
the bridge may advertise fewer chains than `burst_data_chain`, or the
transport may have been constructed with `burst=False`.
A burst that runs and fails (a rejected wide scan, a short reply) raises, the
same as on the JTAG transports, and is never read around through the window.
The window is not a safe second try: a core built with `USER1_DATA_EN=0`
answers it with zeros, which would turn a link fault into a capture of zeros.
The burst runs only on the bridge's data chain, which a core manager never
answers, so a core-manager slot behind the bridge is read through the register
window; build such a slot with `USER1_DATA_EN=1` (on one built without it,
the host raises `DataWindowError`).

The UART burst supports any sample width up to the burst DR width.
`jtag_burst_read` packs `BURST_W // SAMPLE_W` whole samples per
scan, sample *i* at bit `i * SAMPLE_W`, so the host unpacks at a stride of
`SAMPLE_W` itself — a 24-bit core on a 64-bit DR has two samples per scan, at
bits 0 and 24, not 0 and 32.  `SAMPLE_W` is read from the selected core before
every burst, never cached.  `read_block()` still returns 32-bit words, so a
core wider than 32 bits comes back as `ceil(SAMPLE_W / 32)` words per sample,
low word first, the same layout `read_sample_block()` returns and
`Analyzer.capture()` reassembles.  Timestamps take the same path through
`read_timestamp_block()`, one whole value per timestamp at any width up to the
DR; `timestamp_burst_max_width` tells `Analyzer` how wide that is, so a
48-bit timestamp is burst rather than read word by word through the window.
The Python UART backend reads RLE run counts through the auxiliary register
window using `RLE_CTRL[1]`. Keep `USER1_DATA_EN=1` for UART run-count
readout.
The start sync of a data-chain burst applies here too.  Its pointer writes and
scans are separate bridge commands rather than one JTAG sequence; the link has
a single host, so nothing can come between them.

> **Bandwidth.** A capture readback is bounded by the sample buffer, not the
> link: a 15 kB buffer at 1 Mbaud drains in well under a second with burst
> readback.  Without it (`fcapz_ela_tiny_uart`) every sample costs a
> register-window read, about 1 ms each: a 1024-sample capture took about
> 1.07 s on the Forgix board.  Small parts — the usual
> reason a board has no spare JTAG — are exactly where this matters least.

The two pins need not be a dedicated UART header.  On boards configured by a
companion MCU they are often the **configuration pins themselves**, which go
idle once configuration finishes;
[`examples/forgix/`](../examples/forgix/README.md) is a worked example that
reuses an Efinix Trion's CCK/CDI pins and needs no extra wiring at all.

### Direct SPI register access

[`fcapz_spi_reg_iface`](../rtl/fcapz_spi_reg_iface.v) uses chip-select-framed
transactions to reach the decoded register bus directly. This link uses the
[SPI register frame format](04_rtl_integration.md#using-an-spi-register-bus).
The built-in CLI and GUI have no backend for these frames. In Python,
`SpiRegisterTransport` builds the frames and calls your SPI port, a function
that sends bytes in one CS assertion and returns the bytes received. Set the
port to mode 0, MSB first:

```python
from fcapz import Analyzer, SpiRegisterTransport

# port: a pyftdi SpiPort. With spidev: lambda data: bytes(dev.xfer2(list(data)))
transport = SpiRegisterTransport(lambda data: port.exchange(data, duplex=True))
analyzer = Analyzer(transport)
analyzer.connect()
```

Pass `cmd_read` and `cmd_write` if the adapter's opcodes are not the defaults,
and `open` and `close` functions if the transport should manage the port. `close`
also runs when `open` fails, and `cancel()` calls it from another thread to end
a blocked transfer. Without a `close` function, a cancelled call ends only when
its transfer does. A failed or short transfer raises `ConnectionError`.

The frames carry no check, so call `analyzer.probe()` to confirm that a core
answers. The [Arty A7 SPI test](../examples/arty_a7/spi/README.md) runs this
transport against the adapter.
For EIO, use `EioController(transport, chain=1)` on a direct bus, or
`EioController(transport, instance=slot)` behind a core manager. If an
address mux places a direct EIO at an offset, pass that offset as `base_addr`.
Capture readout uses the ELA's DATA register window. Use
`TapBridgeTransport` with a matching byte-stream PHY when carrying virtual
TAP commands over SPI.

### Direct UDP register access

[`fcapz_udp_reg_iface`](../rtl/fcapz_udp_reg_iface.v) puts the register bus
behind UDP on an Ethernet MAC. `UdpRegisterTransport` speaks its protocol,
described in the [UDP register link spec](specs/udp_register_link.md); the CLI
takes it as `--udp HOST[:PORT]` ([chapter 10](10_cli_reference.md#udp-ethernet-register-link)).

```python
from fcapz import Analyzer, UdpRegisterTransport

transport = UdpRegisterTransport("192.168.137.200")   # port 0xFCA0
analyzer = Analyzer(transport)
analyzer.connect()
```

`connect()` opens a session; another client gets BUSY until it closes or times
out, unless it passes `takeover=True`. A lost request or reply is resent after
`timeout` seconds, up to `retries` times, and the target replays its cached
reply instead of running the request again, so a write runs at most once. A
write whose replies are all lost raises `OutcomeUnknownError` and ends the
connection: reconnect and re-read what it may have changed. `read_block`
fetches up to 360 words per datagram, with as many requests in flight as the
target allows (4 for the RTL default; `link_info()["window"]`). The analyzer
reads captures with `READ_PACKED` when the target offers it
(`link_info()["read_packed"]`): each sample and timestamp sends only the bytes
its width needs, so a 16-bit capture moves half the data of whole words.
A window longer than one reply is one `STREAM_READ` when the target offers it
(`link_info()["stream_read"]`), with any lost reply read again, and
`run_batch` sends a list of reads and writes as `BATCH` requests
(`link_info()["batch"]`), falling back to single requests.
Wide, timestamped and continuous (`stream_segments`) captures work the same
way. The bus is chain 1, so use
`EioController(transport, chain=1)`; behind a core manager it finds the EIO
slot itself. The [Arty A7 Ethernet test](../examples/arty_a7/eth/test_hw_eth.py) runs this
transport against the adapter.

### `QuartusStpTransport`

Talks to Quartus Prime's `quartus_stp -s` Tcl shell and uses Quartus
virtual JTAG commands to reach Intel/Altera `sld_virtual_jtag` instances.
This is the built-in path for USB-Blaster / USB-Blaster II cables.

```python
from fcapz.transport import QuartusStpTransport

t = QuartusStpTransport(
    hardware_name="DE25-Nano [USB-1]",     # optional when one cable is present
    device_name=None,                      # None / auto selects first @1 device
    quartus_stp_path=None,                 # or full path to quartus_stp.exe
)
t.connect()
```

The Intel RTL wrapper sets:

```verilog
.sld_auto_instance_index ("NO"),
.sld_instance_index      (CHAIN),
.sld_ir_width            (1)
```

That means host-side `select_chain()` uses the RTL `CHAIN` parameter,
not a zero-based Python index.  The default fcapz Intel control path
is instance 1; EIO and other subsidiary cores use their own wrapper
parameters.

`QuartusStpTransport` keeps a persistent `quartus_stp` process, frames
each Tcl request with sentinels, and uses `device_lock` around composite
operations so a read transaction is not interleaved with SignalTap,
Programmer, or another Quartus Tcl session.  `read_reg()`,
`read_block()`, and `raw_dr_scan_batch()` are emitted as single locked
Tcl blocks where atomicity matters.  Behind a core manager each block that
reaches a slot starts with that slot's select, inside the same lock, so
another program on the cable cannot redirect it.

Auto device selection opens the first Quartus device whose name starts
with `@1`.  If the FPGA is at another JTAG position, pass the exact
Quartus device name as `device_name` / CLI `--tap`.  The CLI and GUI
treat `auto`, an empty tap, `xc7a100t`, and `xc7a100t.tap` as auto for
USB-Blaster so older AMD/Xilinx defaults do not get passed to Quartus as
literal device names.

### `FtdiMpsseTransport`

Drives an FTDI MPSSE JTAG adapter directly through FTDI's D2XX library
(`ftd2xx.dll`, `libftd2xx.so`) or, with a `usb:` selector, through libusb
(see **libusb** below), with no OpenOCD or vendor server in between.
Each register access is one USB round trip.  A whole burst or register-window
block takes a few USB transfers.

```python
from fcapz import FtdiMpsseTransport

t = FtdiMpsseTransport()               # the single FlashPro / Digilent / KV260 channel A
# t = FtdiMpsseTransport("Embedded FlashPro5 A", tck_hz=15e6)
t.connect()
print(hex(t.idcode), t.family)         # 0xf8181cf polarfire (MPFS095T)
```

CLI: `fcapz --backend ftdi probe`.  `--hardware` names the channel,
`--tck-mhz` sets the clock and `--program` loads a bitstream first.

- **Adapter.** `device` is a D2XX channel description (for example
  `"Embedded FlashPro5 A"`) or a serial.  Left empty, the transport uses
  the channel A of the one known adapter (FlashPro, Digilent or the KV260
  carrier); other adapters are never picked, so name them.  If there are
  several known ones, it asks you to name one.  `list_ftdi_devices()` lists the
  channels.  Known adapters get their pin layout (FlashPro5: nTRST on ADBUS4;
  Digilent: buffer enable on ADBUS7; the Kria KV260 carrier card, `"ML
  Carrier Card A"`: ADBUS5 driven low).  For other adapters, pass
  `layout=(value, direction)`.
- **Device and IR table.** `connect()` reads the IDCODE chain and
  measures the IR length.  The IR table comes from the IDCODE: PolarFire
  (`0x20` / `0x21`), AMD/Xilinx with IR length 6 (7-series, Zynq-7000 PL
  and single-die UltraScale, which share the USER codes), Zynq
  UltraScale+ MPSoC (IR length 12: `0x902` / `0x903` / `0x922` / `0x923`)
  or Gowin.  For anything else, multi-die UltraScale(+) included, pass
  `ir_table=` with the part's codes from its BSDL.
- **Several devices on the chain.** The transport scans one device and
  keeps the others in BYPASS: their IRs get all ones and each adds one
  bit to every DR scan, which the transport pads and strips.  Devices are
  numbered from the TDO end, in the order their IDCODEs are read; a device
  in BYPASS after reset (a Zynq UltraScale+ ARM DAP) shows up without an
  IDCODE.  `tap=` picks one; by default it is the one device whose family
  is known, and a chain with none or several asks for `tap=`.  Each
  device's IR length comes from its IDCODE where known (AMD/Xilinx
  7-series and Zynq UltraScale+, ARM DAP: 4), and a single device left
  over gets the rest of the measured total; otherwise pass
  `ir_lengths=[...]` in the same order.  `tap=` and `ir_lengths=` are
  Python API arguments only: the CLI, RPC, MCP, GUI and web interface rely
  on the automatic choice.  `chain` and `chain_tap` report
  what `connect()` found.  `program()` works through such a chain too.
  Transports sharing a channel all scan the device it was opened for.
  Validated on a Kria KV260 (ARM DAP in BYPASS on the TDO side, then the
  `xck26`): its hardware suite passes over FTDI at 15 and 30 MHz.
- **Burst.** `burst` defaults to the family's wrapper default: on for
  PolarFire and AMD/Xilinx (single chain), off for Gowin.  `burst=False`
  (CLI `--no-burst`) reads through the pipelined register window instead.
- **Clock.** `tck_hz` (default 6 MHz) becomes 30 MHz divided by an integer,
  so 30 MHz at most.  `actual_tck_hz` reports the clock you got.
- **TDO sample edge.** Up to 15 MHz TDO is sampled on the rising TCK edge,
  above it on the falling edge (`sample_falling` says which), a full period
  after the target drove it.  At 30 MHz the Arty A7's onboard cable takes
  longer than half a period to return TDO: sampled on the rising edge, every
  bit lands one late (IDCODE `0x27c72027`, IR length 7).
  `tdo_sample_edge="rising"` or `"falling"` overrides the choice.
- **Driver.** On Windows, FTDI-based cables (FlashPro5, Digilent) already run
  on FTDI's D2XX driver, which installs `ftd2xx.dll`, so you swap no
  drivers.  Each channel opens for one program at a time.  Close Libero's
  programmer, FlashPro Express, hw_server or OpenOCD before connecting, and
  disconnect before programming with them.  On Linux, install FTDI's D2XX library and
  detach `ftdi_sio` from the adapter.  `$FCAPZ_D2XX_LIBRARY` names the
  library explicitly.
- **libusb.** An adapter bound to WinUSB or libusbK on Windows (as OpenOCD
  or Zadig sets it up), or any adapter on Linux and macOS without FTDI's
  library, works through libusb: `pip install "fpgacapzero[usb]"` (pyusb and
  a bundled libusb; released in 0.5.2), then name the channel with a `usb:`
  selector.  `usb:`
  alone picks the one known adapter, `usb:Digilent USB Device A` names it
  by description and `usb:<serial>` by serial.  libusb channels are named as
  D2XX names them (product string, channel letter on a multi-channel chip),
  so the known pin layouts apply.  Without the D2XX library a plain
  `device` picks from the libusb channels too.  `list_ftdi_targets()` lists
  the selectors of both.  Nothing reads the chip in the background as D2XX
  does, so a transfer whose reply could fill the chip's buffer reads on a
  second thread while it writes.  On an FT2232H bound to WinUSB (through
  libusb-1.0 and libusb-0.1 alike) 307,200 bytes shifted through BYPASS come
  back bit-exact at 1 to 30 MHz, 3.3 MB/s at 30 MHz.  A full `connect()`
  session (identification, register access, captures) over libusb has not
  been run on hardware yet; it shares every scan path with D2XX, which has.
- **Sharing in one process.** Transports on the same channel in one Python
  process share one handle: for example the ELA, EIO and bridge sessions of
  the RPC server or the GUI.  The first transport's clock, layout and sample
  edge apply,
  and the channel closes with the last transport.  Two libusb channels are
  matched by where libusb found them (USB location and interface), which
  also tells apart adapters that share a serial number or have none.
  Across backends a channel is matched by USB VID/PID, serial and channel
  letter, so a D2XX name and a `usb:` name for the same channel share it
  when the adapter has a serial.  If a USB transfer fails partway, the
  channel closes for every transport on it (the adapter may be left
  mid-command); each refuses I/O until it connects again, which opens the
  channel afresh.  A channel opened with `open_pins()` (`fcapz
  openocd-bridge`) is never shared: other transports in the process are
  refused it.
- **Programming.** `program(bitfile)`, or `bitfile=` (CLI `--program`, RPC
  and MCP `program`, the desktop GUI's *Program on connect*), configures an
  AMD/Xilinx 7-series FPGA over JTAG with a Vivado `.bit` or a raw `.bin`,
  following UG470: JPROGRAM, wait for INIT_COMPLETE, shift the bitstream
  through CFG_IN, JSTART, then wait for DONE (the MCP server takes `.bit`
  only).  A bitstream built for another part (its IDCODE check) is refused
  before the FPGA is cleared, and DONE staying low (a corrupt bitstream
  fails its CRC) is an error.  `bitfile=` programs only when the transport
  opens the channel, and no other transport can join until programming
  ends; one that joins a channel another transport holds never reprograms
  the FPGA under it.  `program()` is refused while other transports share
  the channel.  If a USB transfer fails partway through, the channel is
  closed, since the adapter may be left mid-command; connect again.
  Cancelling (the RPC and MCP watchdogs, the GUI's Cancel) takes no lock:
  programming stops within about a quarter second of TCK and closes the
  channel the same way, and any other call stops at its next USB transfer,
  leaving other transports on the channel working.  A batch of scans
  longer than about a quarter second of TCK (a very wide `raw_dr_scan` at
  a slow clock) goes in pieces of that length, or of half the channel's
  USB timeout when that is shorter, each waited for, so no USB transfer
  outlasts `timeout_ms`; a cancel between pieces returns the TAP to
  Run-Test/Idle first.  On `main` (unreleased) programming and long idle
  clocks use the same capped piece; in 0.5.2 they use a quarter second,
  without the USB-timeout cap.  A programming piece also holds at most
  64 KiB of bitstream (about 87 ms of TCK at 6 MHz).  The
  Arty A7's `xc7a100t` loads in 1.2 s at 30 MHz and 5.2 s at 6 MHz.
  Single-die UltraScale takes the same sequence but is not
  hardware-validated.

  On `main` (unreleased, not in 0.5.2), a Gowin GW1NR-9C (IDCODE
  `0x1100481B`) takes a `.fs` instead, loaded into
  SRAM only: the flash is never written, so a power cycle boots the flash
  image again.  The sequence is the one Gowin's programmer uses on that
  part: erase the SRAM, load each configuration frame in a DR scan of its
  own, write the file's USERCODE, then wait for DONE and READY with no
  error flag, and read the USERCODE back.  The whole file is checked
  before the erase: its structure, each frame's CRC (when built with CRC
  on; CRC-off files load too), the frame checksum, the frame count, and
  the IDCODE it was built for.  Compressed and encrypted `.fs` files are
  refused, as are images with initialized block RAM (extra frames, not
  supported yet), other Gowin parts, and a GW1NR-9C that is not alone on
  the JTAG chain.  The BRS-100 loads in about 2.5 s.  Its FT2232-compatible
  adapter loses data from a clocked-write command of about 2 KB or more,
  so every write-only scan goes out as commands of at most 1 KB, on every
  adapter.

  PolarFire is not supported (use its vendor tools).  The web interface
  has no bitstream field.
- **Validated** on the PolarFire SoC Discovery Kit's embedded FlashPro5: all
  11 hardware tests of
  [`examples/mpfs_disco_kit`](../examples/mpfs_disco_kit/README.md) pass, in
  about 2 s.

Measured on the PolarFire Discovery Kit (embedded FlashPro5, 6 MHz TCK):

| Operation | Time |
|---|---|
| connect | 0.13 s |
| `read_reg` | 0.14 ms |
| 1024-sample burst | 3 ms |
| 1024 samples through the register window | 22 ms |

All 11 board hardware tests pass on it.

On the Arty A7 (`arty_a7_vex_top`, onboard Digilent channel A) the board's
hardware suite (`FPGACAP_BACKEND=ftdi`, see
[`examples/arty_a7`](../examples/arty_a7/README.md)) passes at 6 and 30 MHz
with no Vivado at all: it programs the bitstream over FTDI, then runs ELA,
EIO, EJTAG-AXI, the AXI monitor and the configuration-time startup-arm test,
71 tests in about 25 s.  Only the tests that need a UART loopback bitstream
are skipped.  At 30 MHz `read_block` reads about 190 KB/s and the streaming
read about 2.8 MB/s (1.9 MB/s through `hw_server` on the same cable).
The web interface works over it too, at its fixed 6 MHz: connect, the core
list, an ELA capture, EIO writes and input polling, AXI read, write and dump
(single and burst), and an AXI-monitor capture triggered by a write, with
that transaction decoded.

## IR table presets

Different AMD/Xilinx families use different IR opcodes for the BSCANE2
USER chains.  The `ir_table` constructor parameter is a dict
mapping `chain_index` (1..4) → `ir_opcode` (e.g. `0x02`).  The
controllers call `transport.select_chain(N)` and the transport
looks up the opcode in the table.

To save users from looking up the codes, both AMD/Xilinx-style transports expose
named class-level presets:

```python
XilinxHwServerTransport.IR_TABLE_XILINX7
# {1: 0x02, 2: 0x03, 3: 0x22, 4: 0x23}

XilinxHwServerTransport.IR_TABLE_XILINX_ULTRASCALE
# {1: 0x02, 2: 0x03, 3: 0x22, 4: 0x23}  (single-die UltraScale, 6-bit IR)

XilinxHwServerTransport.IR_TABLE_US        # alias for IR_TABLE_XILINX_ULTRASCALE
```

`OpenOcdTransport` exposes the same three constants under the same
names — both AMD/Xilinx-style transports use identical preset shapes so you can
swap one for the other without changing the IR table.

### When to use which

| Family | Preset | Extra constructor args |
|---|---|---|
| AMD/Xilinx Artix-7, Kintex-7, Virtex-7, Spartan-7, Zynq-7000 | `IR_TABLE_XILINX7` (default; you can omit `ir_table=`) | none |
| AMD/Xilinx Kintex / Virtex UltraScale (standalone) | none on hw_server; `IR_TABLE_XILINX_ULTRASCALE` (alias `IR_TABLE_US`) for raw opcodes on single-die parts | `use_register_ir=True` on hw_server |
| AMD/Xilinx Artix / Kintex / Virtex UltraScale+ (standalone) | none on hw_server; raw opcodes from the part's BSDL | `use_register_ir=True` on hw_server |
| **Zynq UltraScale+ MPSoC** (Kria xck24/xck26, ZCU+ xczu*) | none | `use_register_ir=True` (see below) |
| Lattice ECP5 | `OpenOcdTransport.IR_TABLE_ECP5` (ER1 / ER2 = `0x32` / `0x38`, as in `rtl/jtag_tap/jtag_tap_ecp5.v`) | Auto-selected by the CLI for `--tap ecp5...` / `lfe5...`; RPC/MCP `ir_table: "ecp5"`.  ECP5 is not hardware-validated. |
| Intel / Altera | n/a — `sld_virtual_jtag` chains are addressed by instance index on the USB-Blaster transport; `ir_table` doesn't apply | n/a |
| Gowin GW-family | `OpenOcdTransport.IR_TABLE_GOWIN` | Auto-selected by the CLI for `--tap GW...`; current RTL wrappers still require one shared `GW_JTAG` primitive per design |
| Microchip PolarFire / PolarFire SoC | `OpenOcdTransport.IR_TABLE_POLARFIRE` | Auto-selected by the CLI for `--tap MPF...`; one `UJTAG` per device |
| Efinix Trion / Titanium | `OpenOcdTransport.IR_TABLE_EFINIX` | Auto-selected by the CLI for `--tap trion.../titanium.../efinix...`; opcodes match Efinity's BSDL for Trion and Titanium |

On ECP5 from Python, pass the preset when you build the transport (the
tap name is whatever your OpenOCD config declares, `ecp5.tap` with
OpenOCD's stock Lattice ECP5 target file):

```python
t = OpenOcdTransport(port=6666, tap="ecp5.tap", ir_table=OpenOcdTransport.IR_TABLE_ECP5)
```

On MPSoC the ARM DAP's 1-bit BYPASS register is in series with the PL
TAP's DR, so every DR scan is one shift longer than the fcapz frame.
`use_register_ir=True` lets xsdb route the IR and pad the DR; the host
then shifts plain 49-bit / 256-bit frames.  The raw-opcode path
(`IR_TABLE_XILINX_ZYNQUS` with `ir_length`, `dr_extra_bits=1` and
`dr_extra_position`) is kept for experiments only — raw opcodes don't
reach the PL BSCANE2 through xsdb on MPSoC (see below), and which end of
the scan the DAP bit sits on is not established (next section).

CLI, GUI, RPC (web UI) and MCP users don't have to pick manually: a tap
named `xck26` (or any `xck*` / `xczu*`) selects `use_register_ir=True`,
and so does a standalone UltraScale(+) part (any `xcku*` / `xcvu*` /
`xcau*`).  All of them use `fcapz.transport.hw_server_chain_shape_kwargs`.

The raw USER opcodes are not one table across UltraScale(+): single-die
parts with a 6-bit IR use the 7-series codes (`0x02`, `0x03`, `0x22`,
`0x23`, per e.g. the KU035 BSDL), while multi-die parts have a longer IR
(KU085 / KU115: 12 bits, `USER1 = 0x0A4`) and Zynq UltraScale+ uses
`0x902`, `0x903`, `0x922`, `0x923`.  Register-IR mode sidesteps all of
them.  It is validated on a Kintex UltraScale KU035 (on a proprietary
board, fcapz 0.5.0): two 144-bit × 1024 ELAs on separate sample clocks on
USER3, sharing the JTAG port with Vivado's `dbg_hub` (USER1) and a
MicroBlaze MDM (USER2), ran 20 full burst captures while another xsdb
session held the JTAG UART, with TCK constrained at 30 MHz.

### Zynq UltraScale+ MPSoC — how the JTAG chain works with xsdb

Zynq UltraScale+ MPSoC parts (Kria xck24/xck26, ZCU+ xczu*) have a
**multi-TAP boundary scan chain**: the PL TAP and the ARM DAP.
The ARM DAP (4-bit IR) handles Arm CoreSight debug; the PL TAP
(12-bit IR) handles FPGA configuration and BSCANE2 USER instructions.
When both TAPs are in the chain, every IR shift is 16 bits and every
DR shift carries an extra 1-bit BYPASS register from the DAP.

The physical order of the two TAPs is not established.  Earlier notes
here gave `TDI -> ARM DAP -> PL TAP -> TDO`, based on a KV260 TDO trace
taken through xsdb; OpenOCD's `xilinx_zynqmp.cfg` declares the DAP
nearest TDO, which implies the opposite.  It doesn't matter for
`use_register_ir=True`, where xsdb pads the DR.  It does matter for the
RTL: either way the PL sees one extra shift clock per DR scan, which is
why `jtag_pipe_iface` decodes the last 49 bits of a scan instead of
requiring exactly 49 shifts.

#### Why raw hex opcodes don't work on MPSoC

On 7-series, fcapz shifts USER opcodes as raw hex values
(`irshift -hex 6 02` for USER1).  On MPSoC, xsdb
presents the PL TAP as a "virtual" target at the device level — and
its internal chain-handling intercepts the `irshift -hex` path in ways
that prevent USER2/3/4 from being reached:

- `irshift -hex 12 024` (the opcode that empirically hits USER1 at the
  PL-target level) **does** return ELA data.  But `0x025`, `0x026`,
  `0x027` (attempted USER2/3/4) all collapse to USER1's DR content.
- The BSDL-authoritative opcodes (`USER1=0x902`, `USER2=0x903`,
  `USER3=0x922`, `USER4=0x923` from the xczu5ev BSDL) return all
  zeros (BYPASS) at the PL-target level — xsdb's virtual-target
  translation doesn't forward them.

This was confirmed by an exhaustive sweep of candidate opcodes on
xck26 / KV260 with Vivado 2025.2 / xsdb 2025.2.

#### The fix: `-register userN` named-IR mode

xsdb's `irshift` command accepts a `-register <name>` option (documented
in UG1725) that selects a JTAG instruction by name instead of by hex
opcode.  In this mode, xsdb handles the multi-TAP IR routing and DR
BYPASS padding internally — the host shifts standard 49-bit / 256-bit
DRs with no extra bits.

Verified on xck26 / KV260:

<!-- docs-sync: skip (measured on a v0.3 bitstream) -->

| `-register` name | DR width | Result |
|---|---|---|
| `user1` | 49 | ELA VERSION `0x0003_4C41` ("LA") |
| `user2` | 256 | Real staging-buffer data (burst engine) |
| `user3` | 49 | Reachable (EIO can be instantiated here) |
| `user4` | 49 | Reachable |

All four USER chains work.  Reads, writes, and 256-bit burst scans
are confirmed end-to-end.

That verification predates the single-chain pipe interface
(`jtag_pipe_iface`): it ran on the register interface on USER1 with
bursts on USER2.  xsdb hides the DAP's BYPASS bit from the host, but
the PL still sees it as one extra shift clock on every DR scan (a
49-bit command is 50 TCKs in Shift-DR).  The pipe interface therefore
decodes a command from the last 49 bits of any scan that is at least
49 and fewer than `BURST_W` shifts long, instead of requiring exactly
49 (see the changelog).  The single-chain multi-core manager on USER1,
with the AXI monitor, JTAG-UART and AXI bridge on USER2-4, has since been
verified on a KV260 ([`examples/kv260`](../examples/kv260/)).

#### Register access sequence

Every DR scan the transport issues ends in an explicit `-state DRUPDATE`:
register reads and writes, block-read and pipelined-read scans, the burst
`BURST_PTR` write and burst scans, and the raw scans of the bridges.  Each
scan that carries a command for the core to act on before the next capture
is followed by idle TCKs with `state IDLE <n>`.  The explicit UPDATE-DR is
required on MPSoC in `-register` mode, where the `-state IDLE` shortcut
doesn't reliably fire the UPDATE-DR event through the named-register path.
The idle must be `state IDLE <n>`, which clocks `n` TCKs; xsdb's
`delay <usec>` only waits and clocks nothing, so it gives the TCK-domain
core no time to accept the command or stage the response.  Writes in
`-register` mode get 100 idle TCKs instead of 20:

```
# Write (MPSoC, -register mode):
$seq irshift -state IRUPDATE -register user1
$seq drshift -state DRUPDATE -bits 49 $write_frame
$seq state IDLE 100
# [run; delete]
```

The transport handles this automatically when `use_register_ir=True`.

#### Usage

```python
# Programmatic:
t = XilinxHwServerTransport(
    fpga_name="xck26",
    use_register_ir=True,   # the only MPSoC-specific arg
)

# CLI (auto-detected for xck* / xczu* part names):
fcapz --tap xck26 probe
```

No `ir_table`, `ir_length`, or `dr_extra_bits` needed — xsdb handles
everything when using the named-register path.

#### Troubleshooting on MPSoC

If reads return wrong values or writes don't land:

1. **Confirm `hw_server` is running with `bscan-switch-user-mask 0xF`:**
   ```bash
   hw_server -e "set bscan-switch-user-mask 0xF"
   ```
   Verify after connect: `configparams bscan-switch-user-mask` should
   print `15`.

2. **Confirm no other debug logic collides with your BSCANE2 chains.**
   Some design flows can insert extra JTAG-facing debug logic on a USER
   scan chain. If another block is using the same chain as fpgacapZero,
   move it to an unused chain:
   ```tcl
   set_property C_USER_SCAN_CHAIN 3 [get_debug_cores dbg_hub]
   ```

3. **Use `FCAPZ_LOG_XSDB=1`** to trace every TCL command and xsdb
   response for wire-level debugging.

4. **Verify BSCANE2 instances exist in the bitstream** for the chains
   you intend to use:
   ```tcl
   get_cells -hier -filter {REF_NAME == BSCANE2}
   ```

### Chain-shape parameters (advanced / non-xsdb transports)

The `use_register_ir` mode above is the recommended path for MPSoC
through xsdb.  For cable-root JTAG access, non-xsdb transports, or
other multi-TAP scenarios where named-register mode isn't available,
the transport also supports explicit chain-shape parameters:

| Arg | Default | Meaning |
|---|---|---|
| `ir_length` | `6` | Total IR bits to shift on every `irshift`. |
| `dr_extra_bits` | `0` | Extra zero-padded bits for BYPASS registers of other TAPs. |
| `dr_extra_position` | `"tdo"` | Which end of the captured token holds the extra bits: `"tdo"` or `"tdi"`. |

These are overridden to defaults when `use_register_ir=True` (xsdb
handles chain-walking internally in that mode).

### Example: UltraScale board

```python
from fcapz import XilinxHwServerTransport, Analyzer

t = XilinxHwServerTransport(
    port=3121,
    fpga_name="xcku040",                                    # not xc7a100t
    bitfile="my_ultrascale_design.bit",
    use_register_ir=True,                     # xsdb looks up USER1-4 per part
)
a = Analyzer(t)
a.connect()
print(a.probe())
```

### Example: Zynq UltraScale+ MPSoC (Kria KV260)

```python
from fcapz import XilinxHwServerTransport, Analyzer
from fcapz.transport import hw_server_chain_shape_kwargs

t = XilinxHwServerTransport(
    port=3121,
    fpga_name="xck26",
    bitfile="examples/kv260/kv260_top.bit",                 # loaded through the PS TAP
    **hw_server_chain_shape_kwargs("xck26"),                # → use_register_ir=True
)
a = Analyzer(t)
a.connect()
print(a.probe())
```

The CLI, GUI, RPC server (web UI) and MCP server make the same choice
from the tap name, so `fcapz --backend hw_server --tap xck26 ...` needs
nothing else.  [`examples/kv260`](../examples/kv260/) is a reference
design with a core on every USER chain, and its hardware test exercises
them all.

The desktop GUI ([chapter 12](12_gui.md)) has an "IR table" dropdown
in the Connection panel that selects between the two presets, so
GUI users never have to remember the codes.

## Readiness wait

When `XilinxHwServerTransport.connect()` programs a bitstream
(`bitfile=` set) and `ready_probe_addr` is not `None`, it does **not**
return until the FPGA answers on the JTAG chain.  After programming
and selecting the target, the host polls the `ready_probe_addr`
register on the active chain (USER1 by default) every
`ready_poll_interval_sec` (default 20 ms) until it returns a non-zero
value or `ready_probe_timeout` seconds elapse.  A connect without
`bitfile` (attach to the image already in the FPGA) skips the poll.

```python
t = XilinxHwServerTransport(
    port=3121,
    fpga_name="xc7a100t",
    bitfile="my_design.bit",
    ready_probe_addr=0x0000,        # default
    ready_probe_timeout=2.0,        # 2 seconds is plenty for any 7-series
)
t.connect()
# The chain now answers with a non-zero value at 0x0000.  That is not an
# identity check: Analyzer.probe() still verifies the core separately.
```

Any non-zero value passes: an ELA's `VERSION` on an unmanaged chain,
or the selected slot's `VERSION` on a managed one.  To poll the core
manager's own identity (`"CM"`), pass `ready_probe_addr=0xF000`.

If the timeout elapses, the transport raises:

```
ConnectionError: FPGA did not become ready within 2.0s after program()
(probe addr=0x0000, last_value=0x00000000, attempts=...).
Either the bitstream failed to load, the wrong fpga_name was selected,
or the probe register address is wrong for this design.
```

The message names three causes, but by the time the poll runs
`connect()` has already selected the target matching `fpga_name`
and checked it with an IDCODE scan, so a part name that matches no
target fails earlier, during target selection.  What the timeout
usually means:

1. **Bitstream failed to load** — Vivado's `fpga -file` reported
   success but the FPGA didn't actually configure.  Sometimes
   happens with corrupted bitfiles or USB issues.
2. **Nothing non-zero at the probe address** — the design has no
   register at `ready_probe_addr` on the active chain that reads
   non-zero once configured (no ELA or core manager on USER1, for
   example).  Pass `ready_probe_addr=None` to skip the wait for
   such a design (e.g. one with only the AXI bridge).

The wait was added in v0.2.0 and eliminated a class of "first read
returns garbage" race conditions where tests would `connect()`,
immediately read the ELA's identity, and get back zeros from a
not-yet-configured FPGA.  It only shows that the chain answers;
`Analyzer.probe()` is the identity check.

## TCL injection prevention

`XilinxHwServerTransport` interpolates `fpga_name` and `bitfile`
into TCL commands sent to xsdb.  Since these values come from
user input (CLI flags, RPC `connect` requests, GUI form fields),
there's a real injection risk if a malicious value contains TCL
metacharacters.

The transport validates both fields against safe-character regexes
at construction time and at every `program()` call:

```python
_TCL_NAME_RE = re.compile(r'^[A-Za-z0-9._:/*\- ]+$')
_TCL_PATH_RE = re.compile(r'^[A-Za-z0-9._:/*\-\\ ]+$')
```

`_TCL_NAME_RE` is the strict pattern for `fpga_name` (used inside
a double-quoted TCL string in the `targets -set -filter` command).
`_TCL_PATH_RE` is the slightly more permissive pattern for
`bitfile` (which is wrapped in TCL braces in `fpga -file {...}`,
where backslash is fine but `{`/`}`/`"` are not — Windows paths
need backslash, hence the split).

If either pattern fails to match, the transport raises `ValueError`
(`fpga_name contains unsafe characters for TCL` or `bitfile path
contains unsafe characters for TCL`) **before** sending anything to
xsdb.  This means a CLI invocation like:

```bash
fcapz --tap 'xc7a100t"; exec rm -rf /' probe
```

dies at the host with a clear error instead of executing arbitrary
TCL inside Vivado's xsdb session.

On `main` (unreleased), the `hw_server` host and port are checked the
same way, by `hw_server_url()`, both in the constructor and in the
target scan (`list_xilinx_hw_server_targets()`, behind the GUI's
**Scan** button and RPC `scan_targets`): the host must be a DNS name or
an IPv4 address (XSDB takes no IPv6 literal, so `::1` is refused; use
`localhost`), the port a whole number in `1..65535`, and the URL goes to
XSDB braced as one Tcl word.  A front end may apply its own host
allowlist first (the MCP server does); this check still applies after
it.  A target scan whose connect or `jtag targets` fails now raises
instead of returning an empty target list.

The unit tests in
[`tests/test_transport.py`](../tests/test_transport.py) cover
quotes, brackets, semicolons, backslashes, and a positive test for
real Windows paths.

## Adding a new transport

To support a new host link, implement the `Transport` ABC. The contract is in
[`specs/transport_api.md`](specs/transport_api.md) — required
methods, expected error types, what `select_chain` should do.

The following skeleton shows a JTAG implementation.

```python
from fcapz.transport import Transport

class MyTransport(Transport):
    DEFAULT_IR_TABLE: dict[int, int] = {1: 0x02, 2: 0x03, 3: 0x22, 4: 0x23}

    def __init__(self, ...):
        self.ir_table = dict(self.DEFAULT_IR_TABLE)
        self._active_chain = 1

    def connect(self) -> None:
        # open your cable, optionally program the FPGA, optionally do
        # the readiness wait
        ...

    def close(self) -> None:
        ...

    def select_chain(self, chain: int) -> None:
        if chain not in self.ir_table:
            raise ValueError(f"chain {chain} not in ir_table {self.ir_table}")
        self._active_chain = chain

    def raw_dr_scan(self, bits: int, width: int, *, chain: int | None = None) -> int:
        # do an irscan + drscan via your cable, return the captured value
        ...

    def read_reg(self, addr: int) -> int:
        # 49-bit DR frame: bits[31:0]=data, [47:32]=addr, [48]=rnw=0 for read
        # Send the frame, drain idle TCKs, send another frame, read back
        ...

    def write_reg(self, addr: int, value: int) -> None:
        ...

    def read_block(self, addr: int, words: int) -> list[int]:
        # abstract in the ABC: a plain loop is enough to start with
        return [self.read_reg(addr + 4 * i) for i in range(words)]

    # Optional override for throughput:
    def raw_dr_scan_batch(self, scans: list[tuple[int, int]], *, chain=None) -> list[int]:
        # default falls back to a loop of raw_dr_scan; override if your
        # cable supports batching multiple DR scans in one round trip
        return [self.raw_dr_scan(b, w, chain=chain) for b, w in scans]
```

Once that's done, your transport drops into any controller:

```python
t = MyTransport(...)
analyzer = Analyzer(t)
analyzer.connect()      # calls t.connect() itself; don't connect twice
```

A second controller on the same, already connected transport uses
`attach()` instead of `connect()`.

No controller changes.  The whole point of the ABC is that the
controllers don't care which cable they're talking through.  (To offer
the backend in the CLI, RPC or GUI as well, add it to their transport
factories.)

### Existing transport reference implementations

Look at [`host/fcapz/transport.py`](../host/fcapz/transport.py)
for the full implementations of:

- `OpenOcdTransport` — TCP socket to OpenOCD's TCL listener;
  ~150 LOC; the simplest reference impl
- `QuartusStpTransport` — subprocess + `quartus_stp` Tcl framing
  for Intel/Altera USB-Blaster access to `sld_virtual_jtag`
  instances via `device_virtual_ir_shift` / `device_virtual_dr_shift`
- `XilinxHwServerTransport` — subprocess + xsdb stdin/stdout
  framing with a `<<XSDB_DONE>>` sentinel; ~400 LOC; richer
  because it handles programming, readiness, error parsing
- `VendorStubTransport` — placeholder for future TCF / direct USB
  backends

The OpenOCD impl is the easier starting point if you're writing
something new.

### Common transport pitfalls

1. **Forgetting idle TCKs between read scans.** The ELA register logic
   needs clock edges between the scan that requests a read and the scan
   that captures the reply. See the backend's `READ_IDLE_CYCLES` for
   the delay used between scans.
2. **Not handling the 49-bit DR frame properly.**  The frame is
   `{rnw_bit, addr[15:0], data[31:0]}` (49 bits total, LSB first).
   Don't confuse the order; don't drop the rnw bit.
3. **Sharing state between controllers without `select_chain`.**
   The ELA controller needs its configured chain (default 1), EIO
   usually needs chain 3, and AXI/UART usually need chain 4.
   If your transport doesn't switch the IR opcode
   between calls, you'll silently scan against the wrong chain
   and read garbage.  The cooperating controller pattern only works
   if every scan after `select_chain(n)` reaches chain `n`: shift
   the IR right away, or (as the built-in transports may) remember
   the chain and shift its IR as part of the next operation.
4. **Not raising the right exceptions.**  The host stack and the
   tests assume:
   - `RuntimeError` if called before `connect()` or after `close()`
   - `ConnectionError` if the transport endpoint dies mid-call
   - `ValueError` for an unknown chain index
   - `OSError` / `TimeoutError` for cable-level errors
5. **Forgetting that `tap` and `fpga_name` are user input.**  If
   your transport interpolates them into shell or TCL commands,
   apply the same TCL-safe regex pattern as
   `XilinxHwServerTransport`, or sanitize differently for your
   target language.

## Latency and batching (illustrative)

Example wall-clock numbers on Arty A7-100T, FT2232H onboard JTAG,
TCK ~30 MHz, via `XilinxHwServerTransport`.  These are **per-call
or wall-clock examples**, not a spec — your adapter and host load
will differ.

| Operation | hw_server |
|---|---|
| `read_reg()` (single 32-bit) | ~1.5 ms / call |
| `read_block()` (16 words via `raw_dr_scan_batch`) | ~3 ms total |
| `burst_read()` (16 beats AXI) | uses batched DR where available |
| `Analyzer.capture()` of 1024 samples (256-bit burst) | ~50 ms |

**OpenOCD:** hardware-validated on Gowin BRS-100-GW1NR9 and the PolarFire
SoC Discovery Kit, but not yet
benchmarked with the same detail as the Arty A7 `hw_server` path. Expect it
to be slower than `hw_server` per scan (each batch is still one Tcl command
line), but the delta is not documented until somebody benchmarks it.

**Quartus USB-Blaster:** hardware probe/capture is validated on the
DE25-Nano (Agilex 5); see [`specs/transport_api.md`](specs/transport_api.md) for
the tested Quartus edition.  The DE0-Nano (Cyclone IV E) example added
after 0.5.2 (unreleased, PR #85) runs over it with Quartus II 13.1: its
contributor reported its 3 hardware tests (probe, capture, EIO) passing.  Latency depends heavily on Quartus Tcl
startup and USB-Blaster speed; `QuartusStpTransport` keeps one
`quartus_stp` process alive and batches composite reads under one
`device_lock` to avoid avoidable round trips.

The bottleneck on the measured path is JTAG round-trip latency through
the tooling, not the RTL.  The fastest measured AMD/Xilinx path today is
hw_server with batched scans.  A future raw-TCF transport (bypassing
xsdb) could cut per-scan overhead further on AMD/Xilinx boards.  See the
TODO roadmap.

## What's next

- [Chapter 09 — Python API](09_python_api.md): how the
  controllers use the transport
- [Chapter 12 — Desktop GUI](12_gui.md): the IR-table dropdown
  and how the GUI threads transport calls
- [Chapter 16 — Versioning](16_versioning_and_release.md): the
  per-core identity magic and how the readiness wait depends on
  it
- [`specs/transport_api.md`](specs/transport_api.md): the formal
  ABC contract you implement against
