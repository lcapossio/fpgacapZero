# 10 — CLI reference

> [!NOTE]
> **Goal**: complete reference for the `fcapz` command-line tool.
> Every subcommand, every flag, with copy-pasteable examples.  The
> usage lines and option tables are generated from the CLI itself
> (`tools/gen_docs.py`), so they always match `fcapz --help`.
>
> [Chapter 03](03_first_capture.md) is a guided walkthrough that uses
> many of these commands.

## Invoking the CLI

After `pip install fpgacapzero`, two ways to invoke:

```bash
fcapz [global options] <subcommand> [options]
python -m fcapz.cli [global options] <subcommand> [options]   # equivalent
```

The console-script `fcapz` is registered by `pyproject.toml` and
should land on your `PATH` after install.  If it doesn't, see
[chapter 02](02_install.md) "Common install pitfalls".

## Global options

These come **before** the subcommand and apply to whichever
subcommand follows:

<!-- BEGIN GENERATED cli:global (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

| Option | Default | Description |
|---|---|---|
| `--gui-config PATH` | — | Path to gui.toml (default: per-user fpgacapzero config directory) |
| `--backend {openocd,hw_server,usb_blaster,ftdi,serial}` | `hw_server` | Transport to use (serial is the byte-stream TAP bridge, not a JTAG probe) |
| `--host HOST` | `127.0.0.1` | Transport host (hw_server or OpenOCD) |
| `--port PORT` | `6666` | Transport TCP port. Left at 6666, hw_server uses its own port 3121; usb_blaster ignores it |
| `--tap TAP` | `xc7a100t.tap` | OpenOCD TAP name, hw_server FPGA target, or Quartus device name (usb_blaster: auto, empty, or this default selects the first device; ftdi: this default detects the family from the IDCODE) |
| `--hardware NAME` | — | usb_blaster: Quartus hardware name (default: first USB-Blaster); ftdi: adapter channel description or serial, or usb:DESCRIPTION / usb:SERIAL for a libusb channel (default: the one FlashPro/Digilent/KV260 channel A found) |
| `--quartus-stp PATH` | — | usb_blaster only: path to quartus_stp executable (default: found on PATH) |
| `--tck-mhz MHZ` | `6.0` | ftdi only: JTAG clock in MHz (30 MHz / integer divisor; default 6) |
| `--serial-port PORT` | — | serial only: port of the TAP bridge, e.g. COM5 or /dev/ttyACM0 |
| `--baud BAUD` | `1000000` | serial only: baud rate of the TAP bridge (default 1000000) |
| `--two-chain-burst` | off | hw_server/openocd/ftdi: use legacy ELA builds with 256-bit burst reads on USER2 |
| `--burst` | off | openocd/ftdi: read captures by burst where the default is the register window (openocd bursts by default only for PolarFire; ftdi only for families whose wrapper builds a burst path) |
| `--no-burst` | off | hw_server/usb_blaster/openocd/ftdi: the bitstream has no burst readout path (e.g. SINGLE_CHAIN_BURST=0 with BURST_EN=0); read every capture through the register window. A failed burst is otherwise an error. |
| `--chain N` | `1` | ELA control BSCAN USER chain for probe, ela-list, arm, configure and capture |
| `--ela-instance N` | — | Core-manager capture slot on the selected chain (defaults to the first ELA, or the first AXI monitor if there are no ELAs) |
| `--program BITFILE` | — | hw_server: run fpga -file on this .bit before the command (slow); ftdi: configure an AMD/Xilinx 7-series FPGA with this .bit or .bin, or a Gowin GW1NR-9C's SRAM with this .fs, over JTAG. Omit to attach to the FPGA without reprogramming (already-loaded bitstream). |
| `--broker / --no-broker` | off | Run probe, capture, eio-* and axi-* through the per-user broker, which shares the cable and queues work per core so several programs can use one core safely (started on first use). Default: the FCAPZ_BROKER environment variable, else off |
| `--broker-wait SEC` | `30.0` | With --broker: how long to wait for another program's job on the same core before giving up (default 30) |

<!-- END GENERATED cli:global -->

Notes on the table above:

- **`--host` with `hw_server`** must be a host name or an IPv4 address
  (XSDB takes no IPv6 literal), and the port a whole number in
  `1..65535`; anything else is refused before XSDB runs (on `main`,
  unreleased).
- **Gowin `.fs` programming with `--backend ftdi`** is on `main`,
  unreleased (not in 0.5.2).  It loads a GW1NR-9C's SRAM (the flash is
  never written), and the FPGA must be the only device on the JTAG
  chain.

Examples:

```bash
# hw_server with explicit programming
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      --program my_design.bit \
      probe

# direct FTDI cable: configure an AMD/Xilinx 7-series FPGA over JTAG, no Vivado
fcapz --backend ftdi --tck-mhz 30 --program my_design.bit probe

# openocd with default port and tap
fcapz --backend openocd probe

# Override TAP name for a custom board
fcapz --backend openocd --tap my_custom_chip.tap probe

# Intel/Altera virtual JTAG through Quartus and USB-Blaster
fcapz --backend usb_blaster --tap auto probe

# Same, when quartus_stp is not on PATH
fcapz --backend usb_blaster --tap auto \
      --quartus-stp C:/altera_pro/26.1/quartus/bin64/quartus_stp.exe \
      probe
```

For `usb_blaster`, auto device selection chooses the first Quartus device whose
name starts with `@1`. The default AMD/Xilinx TAP values (`xc7a100t` and
`xc7a100t.tap`) are also treated as auto for USB-Blaster so old saved GUI/CLI
settings do not get passed to Quartus as literal device names. If the FPGA is
elsewhere in the JTAG chain, pass the exact Quartus device name with `--tap`.

### Serial (byte-stream TAP bridge)

Boards with no JTAG path to the fabric reach the host over a byte stream
instead ([chapter 14](14_transports.md)). There is no probe daemon, so
`--host`, `--port` and `--tap` do not apply and there is no IR table — chains
are addressed by index.

```bash
fcapz list-ports                       # what is attached (opens nothing)
fcapz --backend serial --serial-port COM5 probe
fcapz --backend serial --serial-port /dev/ttyACM0 --baud 2000000 capture --format vcd --out ramp.vcd
```

`list-ports` deliberately never opens a port: opening one asserts DTR/RTS,
which resets an RP2040/RP2350 and disturbs the JTAG probes and programmers that
also enumerate as serial ports.

Unlike the long-lived web session — where the analyzer holds the port and the
EIO/AXI/UART panels are refused — one CLI run builds exactly one transport, so
`eio-*`, `axi-*` and `uart-*` work over `serial` too.

## Subcommands at a glance

<!-- BEGIN GENERATED cli:subcommands (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

| Subcommand | What it does |
|---|---|
| `broker` | Show or stop the per-user broker (see --broker) |
| `list-ports` | List this machine's serial ports (for --backend serial) |
| `openocd-bridge` | Serve an FTDI JTAG adapter to OpenOCD (remote_bitbang), e.g. a FlashPro5 or Digilent cable on Windows; --hardware picks the adapter |
| `probe` | Read core identity registers |
| `ela-list` | Read the manager and probe all ELA and AXI monitor slots |
| `discover` | List every fcapz core on the JTAG session, chain by chain |
| `arm` | Arm capture without configuring (advanced) |
| `axi-mon` | Detect an AXI monitor; print its identity and probe map |
| `axi-decode` | Reassemble a saved AXI monitor capture into AXI4-Lite transactions |
| `configure` | Write capture configuration without arming |
| `capture` | Configure, arm, capture and export to a file |
| `stream` | Continuous capture on a segmented core: write every window to a JSON Lines file as it completes (Ctrl+C to stop) |
| `capture-profile` | Save, list, show or delete capture profiles (no board needed) |
| `eio-probe` | Read EIO core identity and widths |
| `eio-read` | Read EIO input probes |
| `eio-write` | Write EIO output probes |
| `axi-read` | Single AXI read via JTAG-to-AXI bridge |
| `axi-write` | Single AXI write via JTAG-to-AXI bridge |
| `axi-dump` | Read block of AXI words |
| `axi-fill` | Fill AXI memory with a pattern |
| `axi-load` | Load binary file into AXI memory |
| `uart-send` | Send data to UART TX via JTAG-to-UART bridge |
| `uart-recv` | Receive data from UART RX via JTAG-to-UART bridge |
| `uart-monitor` | Continuous UART receive (Ctrl+C to stop) |
| `dcb-probe` | Read the DCB's identity, geometry and settings |
| `dcb-status` | Read the DCB's status, and the results of a finished run |
| `dcb-arm` | Write ring settings and arm the DCB |
| `dcb-trigger` | Force the DCB's trigger |
| `dcb-abort` | End the DCB's run now (what it took is kept) |
| `dcb-read` | Read a finished DCB run from memory through the EJTAG-AXI bridge |
| `dcb-capture` | Arm the DCB (and the ELA that triggers it), wait for its run and save it |

<!-- END GENERATED cli:subcommands -->

## `list-ports`

List this machine's serial ports, for picking the `--serial-port` of the
[serial backend](#serial-byte-stream-tap-bridge). It needs no board and never
opens a port (see above).

<!-- BEGIN GENERATED cli:list-ports (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] list-ports`

No options of its own; the [global options](#global-options) apply.

<!-- END GENERATED cli:list-ports -->

## `openocd-bridge`

Serve an FTDI JTAG adapter to OpenOCD over its `remote_bitbang` protocol. On
Windows, the adapters that ship with a vendor driver (the PolarFire kits'
embedded FlashPro5, Digilent cables) are bound to FTDI's D2XX driver, which
OpenOCD's `ftdi` driver cannot open; replacing it with WinUSB (Zadig) breaks
the vendor tools.  The bridge opens the adapter through D2XX instead and
OpenOCD connects to it, so OpenOCD-based flows keep working next to Libero or
Vivado (one program at a time on the cable).  `--hardware` names the adapter
(description or serial, optionally prefixed with `usb:` for libusb); omit it
only when exactly one recognised adapter is attached.  The bridge
listens on `127.0.0.1` only, prints the OpenOCD adapter lines to use, and
exits when OpenOCD shuts down (or on Ctrl-C).

```sh
fcapz --hardware "Embedded FlashPro5 A" openocd-bridge
```

then, in the OpenOCD config, instead of the `ftdi` adapter lines:

```tcl
adapter driver remote_bitbang
remote_bitbang host 127.0.0.1
remote_bitbang port 3335
transport select jtag
```

TCK runs as fast as OpenOCD's bit stream crosses USB.  TRST drives the
FlashPro5's nTRST pin, so a `reset_config trst_only` config works there; other
adapters have no TRST here, and the bridge then prints `reset_config none`
with the adapter lines.  SRST is never driven.  An FT2232-compatible adapter
whose MPSSE pin commands do nothing (the BRS-100's) is served with clocked
commands instead; the bridge says so when it starts.  OpenOCD's
`remote_bitbang use_remote_sleep on` delays are honoured in order.  The pin
layouts are the ones `--backend ftdi` knows (FlashPro5, Digilent cables
wired like the Arty's: buffer enable on ADBUS7, and the KV260 carrier,
`ML Carrier Card`: ADBUS5 low); a Digilent JTAG-HS2 needs a
layout that is not there yet.  See
[OpenOCD on Windows](14_transports.md#openocd-on-windows-through-fcapz-openocd-bridge).

<!-- BEGIN GENERATED cli:openocd-bridge (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] openocd-bridge [--listen-port N] [--once]`

| Option | Default | Description |
|---|---|---|
| `--listen-port N` | — | TCP port to listen on, on 127.0.0.1 (default 3335) |
| `--once` | off | exit when the first OpenOCD session ends (default: serve until OpenOCD sends shutdown, or Ctrl-C) |

<!-- END GENERATED cli:openocd-bridge -->

## `probe`

Read the core's identity, version, and FEATURES registers:

<!-- BEGIN GENERATED cli:probe (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] probe`

No options of its own; the [global options](#global-options) apply.

<!-- END GENERATED cli:probe -->

```bash
fcapz --backend hw_server --port 3121 --tap xc7a100t probe
```

If the ELA wrapper was instantiated on another USER chain, pass `--chain`:

```bash
fcapz --backend hw_server --port 3121 --tap xc7a100t --chain 2 probe
```

For a managed multi-ELA design on one chain, list slots and select one:

```bash
fcapz --backend hw_server --port 3121 --tap xc7a100t ela-list
fcapz --backend hw_server --port 3121 --tap xc7a100t --ela-instance 1 probe
```

Output (formatted JSON to stdout):

```json
{
  "version_major": 0,
  "version_minor": 5,
  "core_id": 19521,
  "sample_width": 8,
  "depth": 1024,
  "num_channels": 1,
  "has_decimation": true,
  "has_ext_trigger": true,
  "has_timestamp": true,
  "timestamp_width": 32,
  "num_segments": 4,
  "probe_mux_w": 0
}
```

`core_id = 19521 = 0x4C41 = ASCII "LA"`.  If this is wrong, the
host raises `RuntimeError: ELA core identity check failed` — see
[chapter 17](17_troubleshooting.md).

## `ela-list`

Read the core manager on the selected `--chain` and probe every capture slot behind
it (example under [`probe`](#probe) above).

<!-- BEGIN GENERATED cli:ela-list (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] ela-list`

No options of its own; the [global options](#global-options) apply.

<!-- END GENERATED cli:ela-list -->

## `discover`

List every fcapz core on the JTAG session without naming a chain: ELAs, EIOs
(including one behind the register mux at `0x8000`), a core manager and each of
its slots, AXI monitors, and the EJTAG-AXI and EJTAG-UART bridges.  Each chain
is first read only at `0x0000`, which the bridges see as a NOP, and is read
further only once it answers as an ELA or EIO; see
[chapter 5](05_ela_core.md).  A manager's active slot is left as it was.
Captured samples of a deep ELA that happen to read as an EIO identity at
`0x8000` are not listed as one: an EIO reads 0 at `0x8001`, the ELA's DATA
window repeats the word there.

```bash
fcapz --backend hw_server --tap xc7a100t discover
fcapz --backend usb_blaster --tap auto discover --chains 1 2 5
```

Each entry has `type` (`ela`, `axi_mon`, `eio`, `manager`, `ejtag_uart`,
`ejtag_axi`, or `unknown` for a manager slot of another core), `name`,
`core_id`, `chain`, `base_addr`, `instance` (the manager slot, or `null`),
`version_major`/`version_minor` and a type-specific `info`.

<!-- BEGIN GENERATED cli:discover (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] discover [--chains N] [--no-bridges]`

| Option | Default | Description |
|---|---|---|
| `--chains N` | — | Chains (Intel: sld_virtual_jtag instances) to scan (default: USER1-4, or instances 1-8 on Intel) |
| `--no-bridges` | off | Do not send the EJTAG-AXI/UART identity reads to unanswered chains |

<!-- END GENERATED cli:discover -->

## `arm`

Arm the core with the configuration it already holds, for example after a
`configure`.

<!-- BEGIN GENERATED cli:arm (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] arm`

No options of its own; the [global options](#global-options) apply.

<!-- END GENERATED cli:arm -->

## `axi-mon`

Detect an AXI monitor and print its identity and probe map; see
[chapter 19](19_axi_monitor.md).

<!-- BEGIN GENERATED cli:axi-mon (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-mon [--write-probe-file PATH]`

| Option | Default | Description |
|---|---|---|
| `--write-probe-file PATH` | — | Write the matching .prob probe map to PATH (use with capture --probe-file) |

<!-- END GENERATED cli:axi-mon -->

## `capture` and `configure`

`capture` is the headline subcommand.  `configure` is the same
without arming or reading back — useful for one-shot pre-arm
setup.  Both take the same options.

### Options

<!-- BEGIN GENERATED cli:configure (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] configure [options]`

| Option | Default | Description |
|---|---|---|
| `--pretrigger N` | `8` | Samples to keep before the trigger |
| `--posttrigger N` | `16` | Samples to capture after the trigger |
| `--trigger-mode {value_match,edge_detect,both}` | `value_match` | Trigger comparator mode (see chapter 05) |
| `--trigger-value V` | `0` | Trigger compare value (hex or decimal) |
| `--trigger-mask M` | `0xff` | Trigger bit mask (hex or decimal) |
| `--sample-width N` | — | Bits per sample, must match the core (default: the probe file's, else the core's) |
| `--depth N` | — | Buffer depth in samples (default: read from the core) |
| `--sample-clock-hz HZ` | — | Sample clock rate, recorded in JSON exports; VCD time counts samples (default: the probe file's, else 100 MHz) |
| `--channel N` | `0` | Probe mux channel index |
| `--decimation N` | `0` | Sample decimation ratio (0=every cycle, N=every N+1); needs DECIM_EN=1 |
| `--ext-trigger-mode {disabled,or,and}` | `disabled` | Combine the external trigger input with the comparators; needs EXT_TRIG_EN=1 |
| `--probes SPEC` | — | Signal definitions: name:width:lsb,... (e.g. bus0:4:0,bus1:4:4) |
| `--probe-file FILE` | — | Load probe definitions, and the sample width and clock if given, from a .prob sidecar |
| `--allow-probe-layout-mismatch` | off | Allow capture with a stamped probe map that does not match the FPGA |
| `--trigger-sequence JSON` | — | JSON file path or inline JSON array of sequencer stages |
| `--probe-sel N` | `0` | Runtime probe mux slice index |
| `--stor-qual-mode N` | `0` | Storage qualification mode: 0=disabled, 1=store-when-match, 2=store-when-no-match |
| `--stor-qual-value V` | `0` | Storage qualification comparison value (hex or decimal) |
| `--stor-qual-mask M` | `0` | Storage qualification mask (hex or decimal) |
| `--startup-arm / --no-startup-arm` | off | Leave the ELA armed after reset / configuration recovery. Useful with bitstreams that want to begin capturing immediately after startup or after an explicit RESET. |
| `--trigger-holdoff N` | `0` | Ignore trigger hits for N sample-clock cycles after arm or segmented auto-rearm. Distinct from --trigger-delay, which moves the committed trigger sample later. |
| `--trigger-delay N` | `0` | Post-trigger delay in sample-clock cycles (0..65535). Shifts the committed trigger sample N cycles after the trigger event to compensate for upstream pipeline latency. |
| `--rle / --no-rle` | off | Run-length capture: store each run of a repeated sample once, with its length. Pre/post-trigger lengths then count runs. Needs a core built with RLE_W; not with decimation or storage qualification. |
| `--post-clocks N` | `0` | With --rle: also end the post-trigger window N sample clocks after the trigger, if --posttrigger runs have not ended it first (0 = no clock limit). |
| `--profile NAME` | — | Use named probe list from gui.toml section [probe_profiles.NAME] |
| <code>--capture-profile NAME&#124;FILE</code> | — | Start from a saved capture profile (gui.toml [capture_profiles.NAME] or a .json file); options given on the command line override it |

<!-- END GENERATED cli:configure -->

### `capture`-only options

<!-- BEGIN GENERATED cli:capture/configure (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Options `capture` has in addition to those of `configure`:

| Option | Default | Description |
|---|---|---|
| `--decode-axi` | off | Also print the capture as AXI4-Lite transactions (AXI monitor probe maps only) |
| `--timeout SEC` | `10.0` | Seconds to wait for the capture to complete (trigger and post-trigger samples) |
| `--out FILE` | required | Output file |
| `--format {json,csv,vcd}` | `json` | Export format (not inferred from the --out extension) |
| `--summarize` | off | Print LLM-friendly capture summary to stdout |
| `--open-in VIEWER` | — | After capture, open the dump in a waveform viewer (requires --format vcd). Names: gtkwave, surfer, wavetrace, custom (needs gui.toml custom_argv). |

<!-- END GENERATED cli:capture/configure -->

### Examples

```bash
# Simple value-match capture, JSON output
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 8 --posttrigger 16 \
        --trigger-value 0x42 \
        --probes counter:8:0 \
        --out capture.json

# VCD output with named lanes
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 4 --posttrigger 4 \
        --trigger-value 0x10 \
        --probes lo:4:0,hi:4:4 \
        --format vcd --out capture.vcd

# Same idea, but load lanes from a .prob sidecar
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 4 --posttrigger 4 \
        --trigger-value 0x10 \
        --probe-file design.prob \
        --format vcd --out capture.vcd

# Trigger delay (commit trigger 4 cycles after the cause)
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 2 --posttrigger 8 \
        --trigger-value 0x10 \
        --trigger-delay 4 \
        --probes counter:8:0 \
        --out delayed.json

# Decimation (every 4th sample)
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 2 --posttrigger 5 \
        --trigger-value 0x20 \
        --decimation 3 \
        --probes counter:8:0 \
        --out decim.json

# Storage qualification (only store samples where bit 0 is high).
# Needs a STOR_QUAL=1 build; the reference Arty bitstream is STOR_QUAL=0
# and fails with "storage qualification not present in this bitstream".
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 4 --posttrigger 16 \
        --trigger-value 0xFF --trigger-mask 0xFF \
        --stor-qual-mode 1 \
        --stor-qual-value 0x01 --stor-qual-mask 0x01 \
        --probes counter:8:0 \
        --out sparse.json

# Multi-stage trigger sequencer (inline JSON).
# Needs a build with TRIG_STAGES >= the number of stages (2 here) and,
# because stage 1 uses cmp_a 3 (GT), REL_COMPARE=1. The reference Arty
# bitstream is TRIG_STAGES=1 and fails with
# "sequence has 2 stages but hw supports only 1".
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 4 --posttrigger 16 \
        --trigger-sequence '[
          {"cmp_a":0,"value_a":"0x10","next_state":1,"is_final":false},
          {"cmp_a":3,"value_a":"0x80","mask_a":"0xFF","is_final":true}
        ]' \
        --probes counter:8:0 \
        --out sequenced.json

# Same, but loaded from a JSON file (same TRIG_STAGES / REL_COMPARE needs)
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --trigger-sequence my_sequence.json \
        --probes counter:8:0 \
        --out sequenced.json

# Capture + summary (great for LLM consumption)
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      capture \
        --pretrigger 4 --posttrigger 8 \
        --trigger-value 0x42 \
        --probes counter:8:0 \
        --summarize \
        --out cap.json
```

### The `--probes` syntax

`--probes` takes a comma-separated list of `name:width:lsb`
triples.  Each triple defines one named lane within the packed
sample word:

```
--probes addr:4:0,data:4:4
```

This says "the low 4 bits are `addr`, the next 4 bits are `data`".
The names show up as separate signals in the VCD export and as
keys in the JSON / summary.

Constraints (validated by the host):
- `width > 0`
- `lsb >= 0`
- `lsb + width <= sample_width`
- No overlapping bit ranges across probes

Without `--probes` you get one giant `sample` signal in the VCD —
useful for quick checks but ugly for waveform viewing.

### The `.prob` sidecar format

`.prob` files are JSON probe maps.  They are the preferred way to keep signal
names next to a bitstream, especially when the ELA probe bus is wider than a
few hand-written fields:

```json
{
  "format": "fpgacapzero.probes.v1",
  "core": "ela",
  "sample_width": 41,
  "sample_clock_hz": 100000000,
  "probes": [
    {"name": "axi_valid", "width": 1, "lsb": 0},
    {"name": "axi_ready", "width": 1, "lsb": 1},
    {"name": "axi_addr", "width": 32, "lsb": 2},
    {"name": "state", "width": 7, "lsb": 34}
  ]
}
```

That file describes this packed RTL bus:

```verilog
assign ela_probe = {
    state,       // bits 40:34
    axi_addr,    // bits 33:2
    axi_ready,   // bit 1
    axi_valid    // bit 0
};
```

`--probe-file` and `--probes` are mutually exclusive.  If the file includes
`sample_width` or `sample_clock_hz`, those become the capture defaults; explicit
CLI `--sample-width` or `--sample-clock-hz` values still override them.

### The `--trigger-sequence` JSON schema

Each stage is a JSON object with these fields, all optional (an
omitted `value_a` / `value_b` is 0):

```json
{
  "cmp_a":      0,           // 0..8 — compare mode A (default 0 = EQ)
  "cmp_b":      0,           // 0..8 — compare mode B (used when combine selects B)
  "combine":    0,           // 0=A, 1=B, 2=A&B, 3=A|B (default 0; nonzero needs DUAL_COMPARE=1)
  "next_state": 0,           // which stage to advance to (default 0)
  "is_final":   false,       // true on the final stage that fires the trigger
  "count":      1,           // advance after this many matches (default 1)
  "value_a":    "0x42",      // hex string or int (default 0)
  "mask_a":     "0xFFFFFFFF",
  "value_b":    "0",
  "mask_b":     "0xFFFFFFFF"
}
```

`value_*` and `mask_*` accept Python int literals (decimal or `0x`
prefix).  See [chapter 05](05_ela_core.md) for the compare modes.

## `stream`

Continuous capture on a segmented core (`NUM_SEGMENTS > 1`, one
that reports `COMPARE_CAPS` bit 23): the core keeps capturing, one window per segment,
into every segment the host has read, and `stream` writes each
window to a JSON Lines file as it completes, one `capture --format
json` export per line with a `stream` object (`seq`, `after_gap`,
`lost`) added.  It runs until `--count` windows or Ctrl+C, then
resets the core.  It takes every `configure` option; see
[chapter 05](05_ela_core.md#continuous-capture) for how the ring works.

<!-- BEGIN GENERATED cli:stream/configure (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Options `stream` has in addition to those of `configure`:

| Option | Default | Description |
|---|---|---|
| `--raw` | off | Raw blocks: every stored sample is a trigger, so the windows are consecutive (needs --pretrigger 0 and no trigger delay or holdoff; set --posttrigger to the segment depth - 1) |
| `--count N` | `0` | Stop after N windows (0 = until Ctrl+C) |
| `--timeout SEC` | `10.0` | Seconds to wait for each window |
| `--out FILE` | required | JSON Lines output, one capture export per window ('-' = stdout) |

<!-- END GENERATED cli:stream/configure -->

Some combinations pass the option parser and are refused when the stream
starts (`error: ...`, exit code 1):

- run-length capture (`--rle`) is not supported by any continuous capture;
- with `--raw`: `--pretrigger 0`, `--posttrigger` at least 1, no
  `--trigger-delay` or `--trigger-holdoff`, and no storage qualification
  (`--stor-qual-mode`).

Setting `--posttrigger` to the segment depth - 1 is not required; it gives
the largest, and so the fewest, windows.

```bash
# Triggered windows, one per trigger, for as long as it runs
fcapz --backend hw_server --port 3121 stream   --pretrigger 4 --posttrigger 11   --trigger-value 0xA5 --trigger-mask 0xFF --out windows.jsonl

# Raw blocks: consecutive samples, 256-sample segments, every 10th sample
fcapz --backend hw_server --port 3121 stream --raw   --pretrigger 0 --posttrigger 255 --decimation 9 --out blocks.jsonl
```

With `--raw` the windows join into one record: unless a line has
`after_gap` set, its first sample follows the previous line's last.
A window with `after_gap` comes after a wait: the host fell behind,
the core paused with every segment full, and `lost` counts what it
missed since the arm (stored samples with `--raw`, sample clocks
without).

## `capture-profile`

A capture profile is a whole capture setup saved under a name: the
trigger, the sequencer stages, pre/post-trigger lengths, storage
qualification, decimation, holdoff, delay, run-length capture, the
probes and the rest of the `configure` options.  Settings the core
reports itself (sample width, depth) are not saved.  A profile is
either a name, stored in `gui.toml` under `[capture_profiles.NAME]`
and shared with the desktop GUI, or a JSON file (any `NAME|FILE`
that ends in `.json` or contains a path separator), which you can
keep with a design.  `capture-profile` works without a board.

<!-- BEGIN GENERATED cli:capture-profile (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] capture-profile {save,list,show,delete} ...`

| Subcommand | What it does |
|---|---|
| `save` | Save the capture options given here as a profile |
| `list` | List the profiles in gui.toml |
| `show` | Print a profile as JSON |
| `delete` | Delete a profile from gui.toml |

<!-- END GENERATED cli:capture-profile -->

`save` takes every `configure` option:

<!-- BEGIN GENERATED cli:capture-profile.save/configure (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Options `capture-profile save` has in addition to those of `configure`:

| Option | Default | Description |
|---|---|---|
| <code>NAME&#124;FILE</code> | required | Profile name or .json file |

<!-- END GENERATED cli:capture-profile.save/configure -->

`configure`, `capture`, `stream` and `capture-profile save` load a
profile with `--capture-profile NAME|FILE`; every option given on the
same command line overrides the profile (`--no-rle` and
`--no-startup-arm` turn off a profile's `rle` and `startup_arm`).  The
profile's probes are not
used when `--probes`, `--probe-file` or `--profile` is given, nor its
sample clock with `--probe-file`.

```bash
# Save a setup once...
fcapz capture-profile save burst --pretrigger 16 --posttrigger 240     --trigger-mode edge_detect --trigger-value 0x1 --trigger-mask 0x1     --probes valid:1:0,data:8:1 --trigger-holdoff 100

# ...capture with it, changing only the post-trigger length
fcapz --backend hw_server --port 3121 capture --capture-profile burst     --posttrigger 100 --out burst.vcd --format vcd

# Copy it to a file to keep with the design, then check it
fcapz capture-profile save designs/burst.json --capture-profile burst
fcapz capture-profile show designs/burst.json
fcapz capture-profile list
fcapz capture-profile delete burst
```

The JSON file holds `{"format": "fcapz.capture.v1", "name": ...,
"capture": {...}}`, where `capture` has one key per setting, named
after the option (`--trigger-value` is `trigger_value`; `--probes` is
the same `name:width:lsb,...` text; `trigger_sequence` is the
[`--trigger-sequence`](#the---trigger-sequence-json-schema) array).  Value
and mask settings also accept `"0x..."` text.  A missing setting takes
the option's default, and an unknown key is an error.

## EIO subcommands

### `eio-probe`

<!-- BEGIN GENERATED cli:eio-probe (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] eio-probe [--chain N] [--instance N] [--base-addr ADDR]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | `3` | BSCANE2 USER chain |
| `--instance N` | — | Managed core slot on the selected chain |
| `--base-addr ADDR` | `0` | Register-bus mux offset for a shared-chain EIO (Gowin or PolarFire EIO_EN=1: 0x8000) |

<!-- END GENERATED cli:eio-probe -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t eio-probe
{
  "in_w": 8,
  "out_w": 8,
  "chain": 3
}
```

### `eio-read`

<!-- BEGIN GENERATED cli:eio-read (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] eio-read [--chain N] [--instance N] [--base-addr ADDR]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | `3` | BSCANE2 USER chain |
| `--instance N` | — | Managed core slot on the selected chain |
| `--base-addr ADDR` | `0` | Register-bus mux offset for a shared-chain EIO (Gowin or PolarFire EIO_EN=1: 0x8000) |

<!-- END GENERATED cli:eio-read -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t eio-read
0xA7
```

Always reads `probe_in`.

### `eio-write`

<!-- BEGIN GENERATED cli:eio-write (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] eio-write [--chain N] [--instance N] [--base-addr ADDR] VALUE`

| Option | Default | Description |
|---|---|---|
| `--chain N` | `3` | BSCANE2 USER chain |
| `--instance N` | — | Managed core slot on the selected chain |
| `--base-addr ADDR` | `0` | Register-bus mux offset for a shared-chain EIO (Gowin or PolarFire EIO_EN=1: 0x8000) |
| `VALUE` | required | Output value (hex or decimal) |

<!-- END GENERATED cli:eio-write -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t eio-write 0x55
wrote 0x55
```

`VALUE` accepts decimal or `0x` hex.

All three EIO subcommands take `--chain N` to override
the BSCANE2 USER chain. For mixed-manager designs where EIO shares USER1,
also pass `--instance N` to select the EIO slot before each register access.
For a **shared-chain** EIO that is address-muxed onto another core's chain
(e.g. Gowin `EIO_EN=1` at offset `0x8000`), pass `--base-addr` instead:

```bash
fcapz --backend hw_server --tap xc7a100t eio-probe --chain 1 --instance 2
fcapz --backend hw_server --tap xc7a100t eio-write --chain 1 --instance 2 0x11
fcapz --backend hw_server --tap xc7a100t eio-read --chain 1 --instance 2

# Gowin shared-chain EIO (chain 1, mux offset 0x8000):
fcapz --backend openocd --tap GW1NR-9C.tap eio-read  --chain 1 --base-addr 0x8000
fcapz --backend openocd --tap GW1NR-9C.tap eio-write --chain 1 --base-addr 0x8000 0x15
```

## AXI subcommands

### `axi-read`

<!-- BEGIN GENERATED cli:axi-read (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-read --addr ADDR [--chain N]`

| Option | Default | Description |
|---|---|---|
| `--addr ADDR` | required | AXI address (hex) |
| `--chain N` | `4` | BSCANE2 USER chain |

<!-- END GENERATED cli:axi-read -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t \
        axi-read --addr 0x40000000
0xDEADBEEF
```

### `axi-write`

<!-- BEGIN GENERATED cli:axi-write (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-write --addr ADDR --data DATA [--wstrb W] [--chain N]`

| Option | Default | Description |
|---|---|---|
| `--addr ADDR` | required | AXI address (hex) |
| `--data DATA` | required | Write data (hex) |
| `--wstrb W` | `0xf` | Write strobe (hex, default 0xf) |
| `--chain N` | `4` | BSCANE2 USER chain |

<!-- END GENERATED cli:axi-write -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t \
        axi-write --addr 0x40000000 --data 0x12345678
wrote 0x12345678 -> 0x40000000 (resp=0)
```

Pass `--wstrb 0x3` to write only the low 2 bytes, etc.

### `axi-dump`

<!-- BEGIN GENERATED cli:axi-dump (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-dump --addr ADDR --count N [--chain N] [--burst]`

| Option | Default | Description |
|---|---|---|
| `--addr ADDR` | required | Start address (hex) |
| `--count N` | required | Number of 32-bit words to read |
| `--chain N` | `4` | BSCANE2 USER chain |
| `--burst` | off | Use AXI4 burst transfers (split into FIFO_DEPTH-sized bursts) |

<!-- END GENERATED cli:axi-dump -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t \
        axi-dump --addr 0x40000000 --count 16
0x40000000: 0x12345678
0x40000004: 0x00000001
...
```

`--burst` switches from auto-increment block read to AXI4 burst
read. A count above the bridge's `FIFO_DEPTH` is split into several
bursts, none longer than 256 beats or crossing a 4 KiB boundary.

### `axi-fill`

<!-- BEGIN GENERATED cli:axi-fill (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-fill --addr ADDR --count N --pattern P [--chain N] [--burst]`

| Option | Default | Description |
|---|---|---|
| `--addr ADDR` | required | Start address (hex) |
| `--count N` | required | Number of 32-bit words to fill |
| `--pattern P` | required | Fill pattern (hex) |
| `--chain N` | `4` | BSCANE2 USER chain |
| `--burst` | off | Use AXI4 burst transfers |

<!-- END GENERATED cli:axi-fill -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t \
        axi-fill --addr 0x40000000 --count 64 --pattern 0xAA55AA55
filled 64 words @ 0x40000000
```

### `axi-load`

<!-- BEGIN GENERATED cli:axi-load (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-load --addr ADDR --file FILE [--chain N] [--burst]`

| Option | Default | Description |
|---|---|---|
| `--addr ADDR` | required | Start address (hex) |
| `--file FILE` | required | Binary file to load (little-endian 32-bit words; a partial last word is zero-padded) |
| `--chain N` | `4` | BSCANE2 USER chain |
| `--burst` | off | Use AXI4 burst transfers |

<!-- END GENERATED cli:axi-load -->

```bash
$ fcapz --backend hw_server --port 3121 --tap xc7a100t \
        axi-load --addr 0x10000000 --file firmware.bin
loaded 4096 words @ 0x10000000
```

### `axi-decode`

<!-- BEGIN GENERATED cli:axi-decode (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] axi-decode [options] CAPTURE`

| Option | Default | Description |
|---|---|---|
| `CAPTURE` | required | Capture JSON written by `capture --format json` |
| `--probe-file PROBE_FILE` | — | Probe map for the capture; inferred from its sample width when omitted |
| `--only-anomalies` | off | Show only transactions with a fault flag |
| `--kind {read,write}` | — | Show only reads or writes |
| `--limit LIMIT` | `0` | Show at most N transactions (0 = all) |
| `--json` | off | Emit the decode as JSON |

<!-- END GENERATED cli:axi-decode -->

Reassembles a capture JSON (written by `capture --format json`) into whole
AXI4-Lite transactions — address, data, byte strobes, response, latency and
protocol flags — instead of a per-cycle sample dump. Reads a file and touches
no hardware, so it needs no connection and no board.

```console
$ fcapz axi-decode cap.json --only-anomalies
3 transactions (2 write, 1 read), 1 error responses, 1 bus faults, 2 flagged
   #  kind  addr         data         strb  resp    lat  flags
--------------------------------------------------------------
   2  write 0x00002000   0x00000011   0x3   SLVERR    2  error_response,partial_write
```

The probe map comes from `--probe-file` if given, otherwise from the map the
capture records, otherwise it is guessed from the flattened sample width —
and the guess says so on stderr, because a width does not identify a
geometry (32/32 with the decode word is 160 bits, and so is 36/32 without
it). `fcapz axi-mon --write-probe-file P` writes a map.

`--only-anomalies` keeps only transactions the bus got wrong — an error
response or a misaligned address — not the ones clipped by the edges of the
capture window, which are flagged but legal. `--kind` keeps reads or writes,
`--limit` caps the rows, and `--json` emits the decode itself.

Two caveats go to stderr on every run. Pairing is first-in-first-out, so
addresses are only right if nothing was outstanding when the window opened;
a finite capture cannot prove that, and a window that opened mid-transaction
produces rows that read perfectly and are wrong. When a response *did* arrive
with no visible request, that assumption is disproved and the note becomes a
warning. A capture taken with decimation or storage qualification is refused
outright: it stored only selected cycles, and reassembly needs every one.

## UART subcommands

### `uart-send`

<!-- BEGIN GENERATED cli:uart-send (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] uart-send [--chain N] (--data TEXT | --file FILE | --hex HEX)`

| Option | Default | Description |
|---|---|---|
| `--chain N` | `4` | BSCANE2 USER chain |
| `--data TEXT` | — | String data to send |
| `--file FILE` | — | Binary file to send |
| `--hex HEX` | — | Hex-encoded bytes to send (e.g. 48656C6C6F) |

Exactly one of `--data`, `--file`, `--hex` is required.

<!-- END GENERATED cli:uart-send -->

Send a string, hex bytes, or a file:

```bash
# Bash: $'...' turns \n into a newline; inside "..." it stays a
# backslash and an n (two bytes)
fcapz --backend hw_server --port 3121 --tap xc7a100t \
      uart-send --data $'Hello, world!\n'

fcapz --backend hw_server --port 3121 --tap xc7a100t \
      uart-send --hex 48656C6C6F0A

fcapz --backend hw_server --port 3121 --tap xc7a100t \
      uart-send --file firmware.bin
```

### `uart-recv`

<!-- BEGIN GENERATED cli:uart-recv (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] uart-recv [--chain N] [--count N] [--timeout SEC] [--line]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | `4` | BSCANE2 USER chain |
| `--count N` | `0` | Number of bytes to receive (0=all available) |
| `--timeout SEC` | `1.0` | Idle timeout in seconds |
| `--line` | off | Receive until newline |

<!-- END GENERATED cli:uart-recv -->

```bash
# Get up to 64 bytes with 2 s idle timeout
fcapz uart-recv --count 64 --timeout 2.0

# Get one line (stops at \n)
fcapz uart-recv --line

# Get whatever is currently in the FIFO and exit (--count 0 returns as
# soon as a pop finds the FIFO empty; it does not wait for --timeout)
fcapz uart-recv --count 0
```

### `uart-monitor`

<!-- BEGIN GENERATED cli:uart-monitor (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] uart-monitor [--chain N] [--timeout SEC]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | `4` | BSCANE2 USER chain |
| `--timeout SEC` | `0.5` | Per-poll timeout in seconds |

<!-- END GENERATED cli:uart-monitor -->

```bash
fcapz uart-monitor               # runs forever, Ctrl+C to stop
```

## Deep capture buffer (DCB) subcommands

These drive `fcapz_dcb`, the deep capture buffer: it streams every
sample of its probe bus into a ring buffer in external memory through an AXI4
write master of its own, and an ELA built with `EXT_TRIG_EN=1` triggers it
through `trigger_out`. Its registers sit on a chain of their own (`--chain`,
default 2). `dcb-read` and `dcb-capture` read the ring back through the
EJTAG-AXI bridge (`--axi-chain`, default 4), with its streaming read where the
bridge has one. `examples/kv260_dcb` is a working design. None of these
run through the broker.

The ring is `--size` bytes (a power of two, at least one AXI burst) at
`--base` (aligned to `--size`). A run records until `--posttrigger` samples
after the trigger sample, so the ring then holds the last `size / (SAMPLE_W/8)`
samples, the trigger among them unless `--posttrigger` is that many or more.

A trigger that comes before the recorder is armed is not seen, so the ELA
must be armed after it. `dcb-capture` and `dcb-arm` do that themselves when
given `--ela-trigger-value` or `--ela-profile NAME|FILE` (every ELA setting,
from a [capture profile](#capture-profile)): they configure the ELA
(`--ela-chain`, default 1), drive it to a verified idle so a run armed earlier
cannot fire early, arm the recorder, and then arm the ELA. With neither a
profile nor `--ela-trigger-mask`, `--ela-trigger-value` matches every bit the
ELA's trigger compares: all the probe bits on an ELA built with `WIDE_TRIG`
and one trigger stage, else the low 32 (a wider value is refused). With a
profile, `--ela-trigger-value` keeps the profile's mask. A profile with a
trigger sequence takes no `--ela-trigger-*` overrides, since the sequencer
ignores the simple trigger. With the ELA on USER1 and the recorder on USER2:

```bash
fcapz dcb-capture --base 0x0 --size 0x40000 --posttrigger 100000 \
    --ela-trigger-value 0x1234 --out deep.vcd --pre 20000 --post 20000
```

`--wait-full` arms the ELA only once the ring has filled, so a whole ring of
history comes before the trigger. `--ela-out FILE` also saves the ELA's own
capture (its window is the profile's pre/post-trigger, one sample without a
profile); if the ELA cannot be read, the recorder's run is still saved and the
command exits 1. `--force-trigger-after` still works as a fallback for an ELA
trigger that never comes; it must be shorter than `--timeout`. The ring fill,
the force and `--timeout` all count from the moment the recorder's ARM is
written, and no TRIGGER is written once `--timeout` has passed.

The recorder counts its events in a 32-bit `SEQ` register (each settings
write, command, answer, result and reset edge; not a run's live flags, such
as triggered or ring full). To arm, `dcb-arm` and `dcb-capture` write the
settings and a random `OWNER` value, read them all back at the `SEQ` value
that `OWNER` write made, and write that value to `ARM_IF`: the
recorder launches the run only if `SEQ` has not moved since, so the run has
exactly the settings read back, and two controllers arming at once cannot
both succeed (the loser is refused with nothing armed). The run's number,
`RUN_GEN`, is that `SEQ` value plus one, unique until `SEQ` wraps after 2^32
events and never 0 (an ARM at `SEQ` 0xFFFFFFFF is refused), and the recorder
keeps it with the ring, settings and `OWNER` the ARM launched (`dcb-status`
shows them under `run`, read at one `SEQ` value with the status and
results). A run counts as armed only once the capture side has taken it
(busy, or ended); while an ARM is on its way there, `STATUS` shows none of
the previous run's flags (triggered, ring full and the rest), so they are
never taken for the new run's. An ARM never takes the `RUN_GEN` of the run
before it (after a `SEQ` wrap the host writes `OWNER` again first).
`cfg_err` describes the last ARM written: an ARM with good settings clears
it even when refused for another reason. The session's abort and forced
trigger name `RUN_GEN` (`ABORT_IF`, `TRIGGER_IF`), so they never end or
trigger a run another controller started meanwhile; before each such write
the host checks the run's `RUN_GEN` and `RUN_OWNER` again, and that the
connection has not been attached again since the run was armed (a handle
from before a reconnect, or from another process, is refused: the
bitstream may have been reloaded), and that `SEQ` has not come within
2^31 events of wrapping back round to the run's `RUN_GEN` (from then on a
new run could soon take that name, so the handle is refused with advice to
use a plain abort, or, once the run has ended, `dcb-read`). That relies on
fewer than 2^31 recorder events happening between that check and the write
reaching the core, a few register accesses apart. Those
checks tolerate other
controllers' settings writes, so busy neighbours cannot stop a session from
aborting its own run. A read takes its results at one `SEQ` value, checks
their `RUN_GEN` and `RUN_OWNER` are the run it armed, and checks again
after the samples are read, including that `RUN_COUNT` has not moved (once
`SEQ` has come round to its `RUN_GEN`, only that shows whether another run
of that name has ended since). `dcb-read` reads the ring the run was launched with, even if the
settings registers were rewritten since. Where the transport can lock the
scan chain (`hw_server`), it is locked from the settings writes to the
ARM's confirmation, never during the wait, and released if Ctrl-C comes
while the lock is being taken; an abort that a failed ARM calls for comes
after the unlock. If `dcb-capture` fails between the ARM and the run's end
(Ctrl-C too), it aborts its run, since nothing would read it. A forced
trigger is never issued once `--timeout` has passed, even if the link or
another thread of this process holds it up (see below for other clients on
the same cable), and a forced trigger whose write is lost on
the way is an error, never reported as forced. A run that ends untriggered
(an overflow, another controller's abort) after a force was written is not
reported as forced either: `dcb-capture` says it ended without a trigger,
saves what it recorded and warns about the overflow. A capture-side reset counts
over busy and done (busy can outlast its start by a sample clock), so a
reset is never taken for a run. `--abort-running` waits for a run that is
already ending (writing its last samples) to finish.

This protects the recorder's runs and memory only from controllers that use
it the same way. The deadline bounds when the host issues a write, not
when another client sharing the cable lets the scan out (a second
transport on the same FTDI channel, or another hw_server or OpenOCD
client). `dcb-trigger` and `dcb-abort` (plain commands) and
`--abort-running` act on whatever run is going; and the ELA that triggers
the recorder has no such guard, so another controller can still reconfigure
it.

A run already in progress is refused before the recorder's settings are
written, unless `--abort-running`, which aborts it once the ELA has accepted
its settings. If arming the ELA fails once the recorder's ARM is written (the
ring never fills, the link breaks, Ctrl-C), the recorder's run is aborted,
since nothing would trigger it; if the link is too broken for that, the error
says the run may still be going. A run seen to end before the ELA is armed (a
FIFO overflow, being flushed or finished) exits 1 with the ELA unarmed, and
`dcb-read` saves what it recorded; one that ends in the moment between that
look and the ELA's arm simply ends without the ELA's trigger. The recorder
marks the sample that caused the trigger, so an ELA `trigger_delay` does not
move it; `--align` must match the ELA's trigger latency,
`max(INPUT_PIPE, 1) + 2` sample clocks (3, the core's reset value, for
`INPUT_PIPE` up to 1). `fcapz_ela_tiny` has no `trigger_out`.

`dcb-read` saves a window of the run, by default 8192 samples each side of the
trigger; `--all` saves everything the ring holds, which takes a while on a deep
ring (about 1 MB/s with the streaming read). `bin` output streams the samples as
the recorder stored them (little-endian, `SAMPLE_W/8` bytes each), with the
run's metadata in `FILE.json` beside it. A run with an AXI write error exits 1
after saving: the ring may hold stale data. FIFO overflow, an abort or the
sample-count limit only warn.

### `dcb-probe`

<!-- BEGIN GENERATED cli:dcb-probe (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-probe [--chain N] [--deep-ela]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |

<!-- END GENERATED cli:dcb-probe -->

### `dcb-status`

<!-- BEGIN GENERATED cli:dcb-status (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-status [--chain N] [--deep-ela]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |

<!-- END GENERATED cli:dcb-status -->

Prints the STATUS flags and the settings, and when a run is done its results
(`trig_idx`, `end_idx`, `capacity`, `stored_first`, AXI error counts).

### `dcb-arm`

<!-- BEGIN GENERATED cli:dcb-arm (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-arm --base ADDR --size BYTES --posttrigger N [options]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |
| `--base ADDR` | required | Ring base address (aligned to --size) |
| `--size BYTES` | required | Ring size in bytes: a power of two of at least one burst |
| `--posttrigger N` | required | Samples to record after the trigger sample |
| `--align N` | — | Probe delay matching trigger_in (default: keep the core's, which matches an fcapz_ela on the same probes) |
| `--no-trigger-in` | off | Ignore trigger_in; only a forced TRIGGER starts the record |
| `--abort-running` | off | Abort a run in progress first (ARM is refused during one) |
| <code>--ela-profile NAME&#124;FILE</code> | — | ELA settings from a capture profile (gui.toml [capture_profiles.NAME] or a .json file): trigger, sequencer, pre/post-trigger of the ELA's own capture |
| `--ela-trigger-value V` | — | ELA trigger compare value (overrides the profile's) |
| `--ela-trigger-mask M` | — | ELA trigger mask (default: the profile's, else every probe bit) |
| `--ela-trigger-mode {value_match,edge_detect,both}` | — | ELA trigger mode (default: the profile's, else value_match) |
| `--ela-chain N` | — | ELA register chain (default 1; with --deep-ela, --chain); the global --ela-instance picks its core-manager slot |
| `--wait-full` | off | Take the trigger only once the ring has filled, so a whole ring of history precedes it (the ELA is armed then) |
| `--timeout SEC` | `10.0` | Seconds --wait-full waits for the ring to fill (default 10) |

<!-- END GENERATED cli:dcb-arm -->

### `dcb-trigger`

<!-- BEGIN GENERATED cli:dcb-trigger (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-trigger [--chain N] [--deep-ela]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |

<!-- END GENERATED cli:dcb-trigger -->

### `dcb-abort`

<!-- BEGIN GENERATED cli:dcb-abort (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-abort [--chain N] [--deep-ela]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |

<!-- END GENERATED cli:dcb-abort -->

### `dcb-read`

<!-- BEGIN GENERATED cli:dcb-read (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-read --out FILE [options]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |
| `--axi-chain N` | `4` | EJTAG-AXI bridge chain that reads the ring (default 4) |
| `--axi-offset ADDR` | `0` | Added to ring addresses when the bridge sees the memory at another address than the recorder (default 0) |
| `--out FILE` | required | Output file |
| `--format {bin,csv,vcd,json}` | — | Output format (default: from the extension, else bin). bin streams the samples as stored, with FILE.json beside it |
| `--pre N` | — | Samples before the trigger (default 8192) |
| `--post N` | — | Samples after the trigger (default 8192) |
| `--first IDX` | — | First run sample to save, instead of a window around the trigger |
| `--count N` | — | Samples to save from --first |
| `--all` | off | Save everything the ring holds (a deep ring is slow) |
| `--timeout SEC` | `0.0` | Wait up to SEC for the run to finish (default: don't) |

<!-- END GENERATED cli:dcb-read -->

### `dcb-capture`

<!-- BEGIN GENERATED cli:dcb-capture (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] dcb-capture --base ADDR --size BYTES --posttrigger N --out FILE [options]`

| Option | Default | Description |
|---|---|---|
| `--chain N` | — | Recorder register chain (BSCAN USER chain; default 2, or 1 with --deep-ela) |
| `--deep-ela` | off | The recorder is the one inside an fcapz_ela_deep on --chain (its registers at 0x7F00, the ELA beside it on the same chain) |
| `--axi-chain N` | `4` | EJTAG-AXI bridge chain that reads the ring (default 4) |
| `--axi-offset ADDR` | `0` | Added to ring addresses when the bridge sees the memory at another address than the recorder (default 0) |
| `--base ADDR` | required | Ring base address (aligned to --size) |
| `--size BYTES` | required | Ring size in bytes: a power of two of at least one burst |
| `--posttrigger N` | required | Samples to record after the trigger sample |
| `--align N` | — | Probe delay matching trigger_in (default: keep the core's, which matches an fcapz_ela on the same probes) |
| `--no-trigger-in` | off | Ignore trigger_in; only a forced TRIGGER starts the record |
| `--abort-running` | off | Abort a run in progress first (ARM is refused during one) |
| `--out FILE` | required | Output file |
| `--format {bin,csv,vcd,json}` | — | Output format (default: from the extension, else bin). bin streams the samples as stored, with FILE.json beside it |
| `--pre N` | — | Samples before the trigger (default 8192) |
| `--post N` | — | Samples after the trigger (default 8192) |
| `--first IDX` | — | First run sample to save, instead of a window around the trigger |
| `--count N` | — | Samples to save from --first |
| `--all` | off | Save everything the ring holds (a deep ring is slow) |
| <code>--ela-profile NAME&#124;FILE</code> | — | ELA settings from a capture profile (gui.toml [capture_profiles.NAME] or a .json file): trigger, sequencer, pre/post-trigger of the ELA's own capture |
| `--ela-trigger-value V` | — | ELA trigger compare value (overrides the profile's) |
| `--ela-trigger-mask M` | — | ELA trigger mask (default: the profile's, else every probe bit) |
| `--ela-trigger-mode {value_match,edge_detect,both}` | — | ELA trigger mode (default: the profile's, else value_match) |
| `--ela-chain N` | — | ELA register chain (default 1; with --deep-ela, --chain); the global --ela-instance picks its core-manager slot |
| `--wait-full` | off | Take the trigger only once the ring has filled, so a whole ring of history precedes it (the ELA is armed then) |
| `--ela-out FILE` | — | Also save the ELA's own capture (json, csv or vcd, from the extension; default json) |
| `--force-trigger-after SEC` | — | Force the trigger SEC seconds after the arm, unless the run has triggered by then (less than --timeout) |
| `--timeout SEC` | `10.0` | Seconds to wait for the run to end, from the arm; with --wait-full, for the ring to fill too (default 10) |

<!-- END GENERATED cli:dcb-capture -->

```bash
fcapz dcb-capture --base 0x0 --size 0x40000 --posttrigger 1000 \
    --no-trigger-in --force-trigger-after 0.5 --out forced.csv
```

## Broker

With `--broker` (or `FCAPZ_BROKER=1`), `probe`, `capture`, `eio-probe`,
`eio-read`, `eio-write` and the `axi-*` transfers run through the per-user
broker instead of opening the cable themselves, so several programs can use
one board, and one core, at once without corrupting each other's work.  The
first command starts the broker; a command whose core is busy waits for its
turn, printing what it waits behind, for up to `--broker-wait` seconds.  The
other subcommands that open a cable (`openocd-bridge` among them) refuse
`--broker` (exit code 2), as does `--program`: program the FPGA once without
the broker.  `list-ports`, `axi-decode` and `capture-profile` open none and
run as always.  Ctrl+C cancels the command's job
in the broker (exit code 130).  See [chapter 21](21_broker.md).

<!-- BEGIN GENERATED cli:broker (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] broker {status,stop} ...`

| Subcommand | What it does |
|---|---|
| `status` | Show the running broker, its clients and cores |
| `stop` | Stop the running broker |

<!-- END GENERATED cli:broker -->

<!-- BEGIN GENERATED cli:broker.status (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] broker status [--json]`

| Option | Default | Description |
|---|---|---|
| `--json` | off | Print JSON |

<!-- END GENERATED cli:broker.status -->

`status` exits with 1 when no broker is running (`--json` then prints
`{"running": false, "stopping": false}`; `"stopping": true` while a broker
that no longer answers is still closing its cables).

<!-- BEGIN GENERATED cli:broker.stop (tools/gen_docs.py from fcapz/cli.py; do not edit) -->

Usage: `fcapz [global options] broker stop [--force]`

| Option | Default | Description |
|---|---|---|
| `--force` | off | Stop even with jobs running (they are cancelled) or other programs connected (they lose the broker) |

<!-- END GENERATED cli:broker.stop -->

Neither starts a broker.  `stop` refuses while jobs are running or other
programs are connected unless given `--force`, and exits with 0 when none is
running.  It returns when the broker process has exited, also for a broker
that was already shutting down (exit code 1 if that takes more than 20
seconds).

```bash
# Two terminals capturing from the same ELA: the second waits its turn
fcapz --broker capture --out a.vcd --format vcd
fcapz --broker capture --out b.vcd --format vcd

fcapz broker status
fcapz broker stop
```

## Argument validation

Arguments are checked in three places, with different results.

**At parse time** (argparse prints its usage and an `error: ...` line, exit
code 2):

- `--port`: must be 1..65535
- `--timeout`: must be > 0
- `--count` (axi-dump, axi-fill): must be > 0
- `--count` (uart-recv, stream): must be >= 0
- `--trigger-delay`: must be 0..65535

**When the capture configuration is built and applied** (`configure`,
`capture`, `stream`; `error: ...` on stderr, exit code 1):

- `--probes`: each entry must be `name:width:lsb`; the geometry (width > 0,
  lsb >= 0, lsb + width <= sample width, no overlap) is checked by
  `Analyzer.configure()`
- `--trigger-sequence`: malformed JSON, an unreadable file or a value that
  is not a JSON array
- features the bitstream lacks: more stages than `TRIG_STAGES`, a
  relational compare without `REL_COMPARE=1`, a nonzero `combine` without
  `DUAL_COMPARE=1`, storage qualification or run-length capture the core
  was built without, a trigger above 32 bits without `WIDE_TRIG`, a
  nonzero `--trigger-delay` or `--trigger-holdoff` on a core without them
  (`fcapz_ela_tiny`; read back after the write, since no capability bit
  covers them).
  Decimation and the external-trigger mode are not checked; a core built
  without them ignores the writes

**By the transport**, with rules that depend on the backend: for example
`--tap`, `--program` and `--host` are checked before they reach an XSDB or
OpenOCD command.  A check made while the transport is constructed runs
before the commands' own error handling, so it can end in a Python
traceback rather than a one-line `error:` message; a failure while
connecting is reported as `error: ...` with exit code 1.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Runtime error (TimeoutError, RuntimeError, etc.) — message on stderr |
| `2` | Argument parse error, or a command that does not run through the broker |
| `130` | A `--broker` job interrupted with Ctrl+C (the job is cancelled) |

Ctrl+C is handled per command: `uart-monitor` prints `monitor stopped`,
`stream` resets the core and prints its summary, and `openocd-bridge`
prints `stopped`; all three then exit 0.  When the interrupt also ended the
connection (see [chapter 14](14_transports.md)), `stream` cannot reset the
core: it logs a warning, and the core keeps capturing until the next
`configure` or reset.  Other commands do not catch it,
so Python's default applies (a traceback; on Linux and macOS the shell
reports 130).

## What's next

- [Chapter 09 — Python API](09_python_api.md): the same operations
  programmatically.
- [Chapter 11 — JSON-RPC server](11_rpc_server.md): the same
  operations from another language / process.
- [Chapter 12 — Desktop GUI](12_gui.md): the same operations
  point-and-click.
