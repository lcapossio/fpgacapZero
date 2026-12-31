# 01 — Overview

## What fpgacapZero is

fpgacapZero is an **open-source, vendor-agnostic FPGA debug suite**:
a small set of RTL cores you drop into your own design plus a Python
host stack that talks to them over JTAG. Apache-2.0 licensed, no
strings attached.

The project is built around a simple goal: make signal capture, signal
drive, and debug bus access available from normal RTL and normal host
software, without tying the workflow to one FPGA family, one GUI, or
one closed project database.

## The five cores

Every fpgacapZero design uses one or more of these five cores.  They
all live under [`../rtl/`](../rtl/), and they all speak to the host
PC through the FPGA's JTAG TAP via the BSCANE2 (or vendor-equivalent)
primitive.

### 1. ELA — Embedded Logic Analyzer

The ELA core is a **circular sample buffer** with a configurable
trigger.  You connect it to a bus of fabric signals; it captures
samples on every sample-clock edge into a dual-port BRAM; when the
trigger fires it captures `posttrigger` more samples and stops; the
host then reads the buffer back over JTAG.

Headline features (every one is parameter-gated, so the smallest
configuration uses zero overhead for unused features):

- Sample width 1–256 bits per channel.
- Buffer depth 16 samples to 16 M samples (limited by available BRAM).
- **One or two comparators per trigger stage** with lightweight default
  compare modes (`==`, `!=`, rising, falling, changed), optional relational
  modes (`<`, `>`, `<=`, `>=`), and AND/OR combine when comparator B is
  enabled.
- Optional **multi-stage trigger sequencer** (2-4 states with
  occurrence counters and inter-state transitions).
- Optional **storage qualification** — only store samples that match
  a secondary condition; effectively multiplies buffer depth on sparse
  signals.
- **Sample decimation** — capture every N+1 cycles instead of every
  cycle, extending the time window without growing the buffer.
- **Per-sample timestamp counter** (32 or 48 bit) — exported into VCD
  for cycle-accurate timing even with decimation enabled.
- **Run-length capture** (new in v0.5.0) — store a repeated sample once
  with how many clocks it held, so idle or slow signals cover far more
  time in the same buffer.
- **Segmented memory** — auto-rearm after each segment fills, so a
  single capture run can record 4, 8, or 16 separate trigger events.
- **Continuous capture** (new in v0.5.2) — a segmented ELA can run as a
  ring that wraps and refills each segment once the host has read it,
  so the host streams window after window.
- **Runtime probe mux** — observe a wide bus and runtime-select which
  `SAMPLE_W` slice gets captured, without resynthesising.
- **External trigger I/O** — `trigger_in` / `trigger_out` ports with
  OR/AND combine modes for cross-core or cross-chip synchronisation.
- **Configurable trigger delay** (new in v0.3.0) — shifts the
  committed trigger sample N sample-clock cycles after the trigger
  event to compensate for upstream pipeline latency between the
  cause signal and its visible effect on the probe bus.

The ELA's full feature deep-dive is in [chapter 05](05_ela_core.md).

For parts where every logic cell counts, the separate
[tiny ELA](04_rtl_integration.md#the-tiny-ela-fcapz_ela_tiny)
(`fcapz_ela_tiny`) keeps one comparator, the pre/post-trigger windows and
startup arm, with the same register map and host: 1–32-bit probes and
power-of-two depths from 4 to 8192.  It has run on hardware on the
[Arty A7](../examples/arty_a7/tiny/README.md) (JTAG) and the
[Forgix board](../examples/forgix/README.md#tiny-ela-build) (UART).

### 2. EIO — Embedded I/O

The EIO core gives the host **runtime read/write access to fabric
signals**.  You define an input bus (fabric → host) and an output
bus (host → fabric); the host can poll the inputs and drive the
outputs over JTAG, without resynthesising the bitstream.

It is the simplest of the five cores — just a register file with
clock-domain-crossing synchronisers — but it is enormously useful for
runtime configuration, manual reset/enable bits, on-the-fly tuning,
and quick "is this signal stuck high?" checks.  See
[chapter 06](06_eio_core.md).

### 3. EJTAG-AXI — JTAG-to-AXI4 Master Bridge

This bridge gives the host PC **memory-mapped AXI4 master access** to
your design, over JTAG.  Single read/write transactions, sequential
auto-increment blocks, and full AXI4 burst transfers (read and write,
up to 256 beats).  You can poke registers in your CSRs, dump and
load DDR memory, read back BRAM contents, drive AXI peripherals
without booting a CPU, and keep the debug path under your own source
control.

Each 72-bit pipelined DR scan carries one AXI command; its response
comes back on a later scan, so even a single read polls until the
bridge reports the transaction complete.  The host side caches the
bridge's `FIFO_DEPTH` from the FEATURES register and rejects oversized
bursts at the API boundary so a buggy host can never overflow the
on-chip read FIFO.  Since 0.5.2 the bridge also keeps the AXI bus legal
when a transfer times out or the host sends `CMD_RESET`: it keeps
servicing the bus work already started (VALIDs held to READY, a started
write burst finished, a timed-out read drained), advertised as
`safe_writes` (the `has_safe_writes` property), with `axi_status()` reporting what
is still outstanding.  Hardware-validated on Arty A7-100T with the
batched-scan transport.  Full chapter:
[chapter 07](07_ejtag_axi_bridge.md).

### 4. EJTAG-UART — JTAG-to-UART Bridge

This bridge gives the host PC a **bidirectional UART** to your design
over JTAG, with TX and RX async FIFOs.  You can use it as a debug
console, a printf-over-JTAG sink, a firmware uploader, or a generic
byte stream — without burning a physical UART pin or wiring up a USB
serial adapter.

Use cases that just work:

- A small softcore (PicoRV32, Ibex, NEORV32, etc.) prints to the
  bridge instead of a physical UART pin; the host streams it with
  `fcapz uart-recv`.
- The host uploads a small firmware image into BRAM via the bridge,
  then resets the CPU and watches the debug output stream back.
- Two FPGAs talk over JTAG through the host (`fcapz uart-recv` /
  `fcapz uart-monitor` on one, `fcapz uart-send` on the other), no
  UART wires.

Full chapter: [chapter 08](08_ejtag_uart_bridge.md).  The bytes once
dropped on back-to-back internal-loopback traffic at 115200 baud
(BUG-002) were a host-side bug, fixed without a bitstream change; the
Arty A7 loopback stress test has not been re-run since the fix.  See
chapter 08 for details.

### 5. AXI monitor — passive AXI4-Lite tap

The AXI monitor (`fcapz_axi_mon`) watches an AXI4-Lite interface
without driving it: the five AXI channels are flattened into one sample
vector and fed to an embedded ELA, so arming, triggering, readout and
the host `Analyzer` are the ELA's.  An optional decode layer adds
transaction events (handshakes, error responses) to trigger on, and the
host decodes the capture into named AXI fields and transactions.
Wrappers exist for AMD/Xilinx, Intel, ECP5, PolarFire, Efinix and Gowin;
the AMD/Xilinx wrapper defaults to USER1 (`CTRL_CHAIN=1`), and the Arty
A7 reference design places it on USER2.  Full chapter:
[chapter 19](19_axi_monitor.md).

## How the cores fit together

By default, each core uses a **separate JTAG USER chain** (USER1 through
USER4 on AMD/Xilinx 7-series / UltraScale, equivalent on other vendors), so
multiple cores can coexist in the same bitstream and the host stack can
talk to all of them in one xsdb / OpenOCD session.  The AXI monitor is the
exception: a standalone monitor also defaults to USER1, so choose another
chain (`CTRL_CHAIN`) when sharing a device with a standalone ELA. A core
manager can share a single chain among multiple ELA and EIO slots and an
[optional AXI monitor slot](19_axi_monitor.md#share-a-chain-with-ela-and-eio).
The
`fcapz_debug_multi_<vendor>` hubs (`xilinx7`, `xilinxus`, `intel`, `ecp5`,
`polarfire`, `efinix`, `gowin`) share one vendor-free core and differ only in
the TAP adapter.

| Core | Default chain | Default IR (7-series and single-die UltraScale, 6-bit IR) |
|------|---------------|-----------------------------------------------------------|
| ELA control | USER1 | `0x02` |
| ELA burst data | USER1 by default; USER2 for legacy dual-chain burst | `0x02` / `0x03` |
| EIO | USER3 | `0x22` |
| EJTAG-AXI / EJTAG-UART | USER4 | `0x23` |
| AXI monitor | USER1 (`CTRL_CHAIN`; USER2 on the Arty A7 reference) | `0x02` (`0x03` on the Arty A7) |

Multi-die UltraScale(+) parts (KU085, KU115, most Virtex UltraScale+) and
Zynq UltraScale+ have a longer IR with other codes.  You don't have to look
any of them up: on UltraScale(+) the `hw_server` backend uses xsdb's
register-IR mode, which finds each part's USER instructions itself, and the
transports ship named presets for raw-opcode backends — see
[chapter 14](14_transports.md).

ELA and EIO are independent cores, but they may be hosted either on
separate chains or in managed slots on one chain.  The two bridges (AXI
and UART) can share USER4 by being instantiated at the same time only if
you arbitrate them externally; in practice you pick one bridge per
bitstream.  The reference Arty A7 design includes a USER1 manager with
2x ELA and 2x EIO, an AXI monitor on USER2 and the AXI bridge on USER4,
and a separate "uart loopback"
bitstream includes ELA + EIO + UART.

## The host stack

Everything talks to a Python package called `fcapz`.  After
`pip install fpgacapzero` you get:

- **`fcapz` console command** — the CLI for one-shot operations:
  probe, capture, configure, AXI read/write/dump, UART send/recv,
  EIO read/write, continuous capture (`fcapz stream`) and saved
  capture profiles (`--capture-profile`, `fcapz capture-profile`).
  Documented in [chapter 10](10_cli_reference.md).
- **`fcapz` Python package** — programmatic API.  `Analyzer`,
  `EioController`, `EjtagAxiController`, `EjtagUartController`,
  plus transports and a small `events` module for LLM-friendly
  capture summaries.  Documented in [chapter 09](09_python_api.md).
- **JSON-RPC server** (`python -m fcapz.rpc`) — line-delimited
  JSON over stdin/stdout for integration with other languages or
  long-running test harnesses.  Documented in
  [chapter 11](11_rpc_server.md).
- **`fcapz-web` web interface** (install with
  `pip install "fpgacapzero[web]"`) — the recommended graphical
  front-end: a browser UI with an embedded Surfer waveform viewer,
  reachable locally or across the network with a bearer token.
  Documented in [chapter 18](18_web_interface.md).
- **`fcapz-mcp` MCP server** (install with
  `pip install "fpgacapzero[mcp]"`) — gives coding agents the lab
  controls (capture, paging and search, AXI transaction decode, EIO,
  AXI and UART access); programming, EIO and AXI writes and UART sends
  need opt-in safety flags.  Documented in
  [chapter 20](20_mcp_server.md).
- **Broker** (opt-in, `fcapz --broker` or `FCAPZ_BROKER=1`) — lets
  several CLI or Python (`fcapz.broker.BrokerSession`) programs share
  one board, one job per core at a time.  The RPC server, GUIs and MCP
  server do not use it yet.
  Documented in [chapter 21](21_broker.md).
- **`fcapz-gui` desktop app** (optional, install with
  `pip install fpgacapzero[gui]`; not actively maintained, so prefer the
  web interface, `fcapz-web`) — PySide6 control panel that wraps
  every controller with a graphical front-end, including an embedded
  `pyqtgraph` waveform preview and one-click "open in GTKWave /
  Surfer / WaveTrace" for the captured `.vcd`.  Documented in
  [chapter 12](12_gui.md).

The host stack is the **supported** way to talk to the cores.  This is
by design: every controller validates input, decodes the core_id magic
automatically, applies the readiness wait after programming the FPGA,
and surfaces protocol errors with actionable messages.  Bypassing it
loses all of that.

## JTAG transports

The host stack supports four JTAG transports out of the box, plus a serial
TAP bridge for boards with no JTAG to the fabric:

- **AMD/Xilinx hw_server / XSDB** — the default for AMD/Xilinx boards.
  Driven by Vivado's `hw_server` (running on `localhost:3121` by
  default).  Programs the FPGA, talks to BSCANE2, hardware-validated
  on Arty A7-100T, Arty S7-25 and the Kria KV260 (Zynq UltraScale+ MPSoC), no
  extra software to install if you already have Vivado.  On MPSoC parts
  the chain mode is picked from the tap name (see
  [chapter 14](14_transports.md)).
- **OpenOCD** — cross-platform, works with any OpenOCD-supported JTAG
  adapter (FTDI, WCH CH347, CMSIS-DAP, J-Link, …) on any board.  Slower
  than hw_server but vendor-neutral.  Talks to OpenOCD's TCL listener
  (default `localhost:6666`) and uses raw `irscan` / `drscan` commands.
  fpgacapZero only speaks to the TCL listener, so it never touches the
  USB adapter directly — any adapter OpenOCD can drive works.  (The
  Connect auto-discovery filters candidates by their config `vid_pid`;
  FTDI/CH347/CMSIS-DAP are recognised, and adapters without a parseable
  `vid_pid` are simply probed.)
- **Quartus USB-Blaster / `quartus_stp`** - Intel/Altera virtual
  JTAG access through Quartus Prime.  Uses `sld_virtual_jtag`
  instance indices from the Intel RTL wrapper `CHAIN` parameters.
  Hardware-validated on the DE25-Nano (Agilex 5) and the DE0-Nano
  (Cyclone IV E); see [`specs/transport_api.md`](specs/transport_api.md)
  for the tested Quartus editions.
- **Direct FTDI (`ftdi`)** — drives an FTDI MPSSE cable (the FlashPro5
  on Microchip boards, Digilent cables, the Kria KV260 carrier, or any
  FT2232H/FT4232H) through FTDI's D2XX library or libusb, with no OpenOCD
  or vendor server.  The IR table comes from the device IDCODE.  On a
  chain of several devices (the KV260's ARM DAP and FPGA) it picks the
  one device whose family it recognises, provided every IR length can be
  worked out, and keeps the others in BYPASS; anything ambiguous needs the Python API's `tap=` / `ir_lengths=`, which the CLI, RPC, MCP, GUI and web interface do not expose.  Programs AMD/Xilinx 7-series
  FPGAs, and (on `main`, unreleased) loads a Gowin `.fs` into the SRAM
  of a GW1NR-9C that is alone on its chain.  Hardware-validated over D2XX
  on the PolarFire SoC Discovery Kit, the Arty A7 and the Kria KV260.
  libusb (`pip install "fpgacapzero[usb]"`) and multi-device chains
  shipped in 0.5.2; libusb is validated for raw JTAG scans only, not
  yet a full session.
- **Serial TAP bridge (`serial`)** — for boards with no JTAG to the
  fabric.  The design instantiates `fcapz_ela_uart`, which rebuilds the
  TAP contract from a byte stream on two pins, and the host talks to it
  over a serial port.  Hardware-validated on the Forgix board (Efinix
  Trion T8F49).  See [chapter 14](14_transports.md).
- **UDP over Ethernet (`udp`)** — for designs with an Ethernet port.
  The design instantiates `fcapz_udp_reg_iface` behind its MAC, and the
  host sends register requests as UDP datagrams (`--udp HOST[:PORT]` in
  the CLI).  Lost packets are resent, and a write runs at most once.
  Hardware-validated on the Arty A7 at about 10 MB/s of register reads.
  Verilog only for now.  See [chapter 14](14_transports.md#direct-udp-register-access)
  and the [UDP register link spec](specs/udp_register_link.md).

All transports implement the same `Transport` abstract base class,
so the rest of the host stack does not care which one you use.  To
add another backend (e.g. raw TCF for lower per-scan overhead or a
direct USB stack), implement the ABC and the Python API (`Analyzer`
and the controllers) works with it unchanged; exposing it in the CLI,
RPC server and the front-ends built on them also takes registering it
as a backend in their transport factories.  See [chapter 14](14_transports.md) and
[`specs/transport_api.md`](specs/transport_api.md).

## Vendor support matrix

| Vendor | TAP primitive | RTL wrapper | Hardware-validated |
|--------|--------------|-------------|---------------------|
| AMD/Xilinx 7-series (Artix-7, Kintex-7, Virtex-7, Spartan-7, Zynq-7000) | `BSCANE2` (unisim) | [`fcapz_*_xilinx7.v`](../rtl/) | ✅ |
| AMD/Xilinx UltraScale / UltraScale+ | `BSCANE2` (unisim) | [`fcapz_*_xilinxus.v`](../rtl/) (thin shims over `_xilinx7`) | ✅ Kria KV260 (Zynq UltraScale+ MPSoC); Kintex UltraScale KU035 on a proprietary board; standalone UltraScale+ not board-validated |
| Lattice ECP5 | `JTAGG` | [`fcapz_*_ecp5.v`](../rtl/) | ❌ |
| Intel / Altera | `sld_virtual_jtag` | [`fcapz_*_intel.v`](../rtl/) | ✅ DE25-Nano (Agilex 5) / USB-Blaster |
| Gowin GW1N / GW2A | Gowin `GW_JTAG` primitive | [`fcapz_*_gowin.v`](../rtl/) | ✅ BRS-100-GW1NR9 |
| Microchip PolarFire / PolarFire SoC | `UJTAG` | [`fcapz_*_polarfire.v`](../rtl/) | ✅ PolarFire SoC Discovery Kit (MPFS095T) |
| Efinix Trion / Titanium | Efinity JTAG User TAP (×2, Interface Designer) | [`fcapz_ela_efinix.v`](../rtl/), [`fcapz_debug_multi_efinix.v`](../rtl/), [`fcapz_axi_mon_efinix.v`](../rtl/) | ⏳ Wrapper synthesized, placed and routed in Efinity (T20F256, Ti60F225); its hardware validation is pending. Efinix parts already run on hardware through the UART TAP bridge (✅ Forgix, next row) |
| Any FPGA without fabric JTAG | none: UART TAP bridge on two pins | [`fcapz_ela_uart.v`](../rtl/) | ✅ Forgix (Efinix Trion T8F49) |
| AMD/Xilinx Versal (XCVM/VC/VP/VE/VH) | Different TAP primitive (CIPS / `BSCANE2_INST`) | **Not supported** | — |

The tiny ELA's wrappers (`fcapz_ela_tiny_<vendor>`, `fcapz_ela_tiny_uart`)
cover the same rows, but only `_xilinx7` (Arty A7) and `_uart` (Forgix) have
run on hardware; the others are lint- and simulation-checked.

The wrappers are all single-instantiation: pick the one for your
vendor, set parameters, connect your probes, and you are done.  See
[chapter 04](04_rtl_integration.md) for the full instantiation
walkthrough.

## What's next

- If you want to **see it work end-to-end** before learning anything
  else, jump to [chapter 03 — first capture in 10 minutes](03_first_capture.md).
- If you want to **install the host stack first**, read
  [chapter 02 — installation](02_install.md).
- If you want to **integrate it into your own design now**, read
  [chapter 04 — RTL integration](04_rtl_integration.md).
- If you want the **deep dive** on each core, chapters 05-08.

The recommended first read for a new user is `01 → 02 → 03 → 04`,
then dip into 05-08 for whichever cores you actually plan to use.
