# 11 — JSON-RPC server

> [!NOTE]
> **Goal**: drive fpgacapZero from another language or process.
> By the end of this chapter you can spawn the RPC server, send
> JSON commands over its stdin, parse the JSON responses on its
> stdout, and integrate fcapz into a non-Python test harness or
> CI pipeline.

## Why RPC and not the Python API directly

The Python API is the **fastest** way to drive fcapz from Python.
The RPC server exists for everything else:

- A test runner written in Tcl, Go, Rust, Node, etc.
- A long-running test harness that wants to keep one xsdb session
  alive across many independent test scripts.
- A CI pipeline that wants to share one fcapz process between many
  short-lived test workers.
- A custom GUI or dashboard that wants language flexibility.
- An LLM agent that calls fcapz as a tool: spawn once, send JSON,
  read JSON, repeat.

If you are calling from Python, just `import fcapz` and use the
controllers directly — there is no benefit to going through RPC.

## Protocol

**Transport**: line-delimited JSON over the server process's
stdin and stdout.  One JSON object per line on each side, with no
framing or length prefix.  Requests run one at a time, in order,
and each gets one reply.  The exception is [`cancel`](#cancel): it
is answered at once, while the request it interrupts is still
running, so its reply can come first.  A request may carry a
`request_id` (a string or a number, unique per request); its reply
echoes it, which is how a client matches replies when a cancel is in
play.

**Request**:
```json
{"cmd":"connect","backend":"hw_server","port":3121,"tap":"xc7a100t"}
```

**Response on success**:
```json
{"ok":true,"schema_version":"1.2","session_epoch":1}
```

**Response on failure**:
```json
{"ok":false,"schema_version":"1.2","error":"...","type":"RuntimeError","trace":"RuntimeError: ...","session_epoch":1}
```

Every response carries `"schema_version"` so a stale client can
detect when it's talking to a newer server and update its
parser.  The current schema version is `"1.2"`.  Every response
also carries `"session_epoch"`, a number that goes up when a command
that starts or ends a session finishes (`connect`, `close`,
`eio_discover`, and the `eio_`/`axi_`/`uart_` connect and close
commands), and when a cancel ends a session; see [`cancel`](#cancel).
The shorter response examples below leave `session_epoch` out.

## Spawning the server

```bash
python -m fcapz.rpc
```

The server starts immediately, reads JSON lines from stdin, and
writes JSON responses to stdout.  It runs forever until either
stdin closes (EOF) or it receives a fatal exception.

From a host language, spawn it as a child process and grab its
stdin/stdout pipes.  Examples below.

### Python (just for testing the protocol)

```python
import json, subprocess

p = subprocess.Popen(
    ["python", "-m", "fcapz.rpc"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    text=True, bufsize=1,
)

def call(cmd, **kwargs):
    req = {"cmd": cmd, **kwargs}
    p.stdin.write(json.dumps(req) + "\n")
    p.stdin.flush()
    return json.loads(p.stdout.readline())

print(call("connect", backend="hw_server", port=3121, tap="xc7a100t"))
print(call("probe"))
print(call("close"))
p.stdin.close()
p.wait()
```

### Tcl

```tcl
set rpc [open "|python -m fcapz.rpc" r+]
fconfigure $rpc -buffering line

proc rpc_call {cmd args} {
    global rpc
    set req [dict create cmd $cmd]
    foreach {k v} $args { dict set req $k $v }
    puts $rpc [json::dict2json $req]
    return [json::json2dict [gets $rpc]]
}

rpc_call connect backend hw_server port 3121 tap xc7a100t
rpc_call probe
rpc_call close
close $rpc
```

### Node.js

```javascript
const { spawn } = require('child_process');
const readline = require('readline');

const proc = spawn('python', ['-m', 'fcapz.rpc']);
const rl = readline.createInterface({ input: proc.stdout });

function call(cmd, extra = {}) {
  proc.stdin.write(JSON.stringify({ cmd, ...extra }) + '\n');
  return new Promise(resolve => rl.once('line', l => resolve(JSON.parse(l))));
}

(async () => {
  console.log(await call('connect', { backend: 'hw_server', port: 3121, tap: 'xc7a100t' }));
  console.log(await call('probe'));
  console.log(await call('close'));
  proc.stdin.end();
})();
```

## Command reference

### Session management

#### `connect`

Open a transport, programs the FPGA if `program` is set, runs the
readiness wait.

```json
{
  "cmd": "connect",
  "backend": "hw_server",     // or "openocd" / "usb_blaster" / "ftdi" / "serial" / "udp"
  "host": "127.0.0.1",
  "port": 3121,
  "tap": "xc7a100t",          // hw_server target, openocd TAP, or Quartus device/auto
  "program": "my_design.bit"  // optional: hw_server, or ftdi (7-series .bit/.bin, GW1NR-9C .fs)
}
```

For Quartus USB-Blaster, use:

```json
{
  "cmd": "connect",
  "backend": "usb_blaster",
  "tap": "auto",
  "hardware": "DE25-Nano [USB-1]",
  "quartus_stp": "C:/altera_pro/26.1/quartus/bin64/quartus_stp.exe"
}
```

For the byte-stream TAP bridge ([chapter 14](14_transports.md)) there is no
probe daemon, so no `host`/`port`/`tap` and no IR table:

```json
{
  "cmd": "connect",
  "backend": "serial",
  "serial_port": "COM5",      // or "/dev/ttyACM0"; use list_serial_ports
  "baudrate": 1000000         // optional, defaults to 1 Mbaud
}
```

The serial session holds its port **exclusively**, so a side session that
needs a second transport alongside the analyzer's is refused on this backend
and reports so: `axi_connect`, `uart_connect`, and an `eio_connect` on another
chain without an `instance`.  An EIO the session's transport can reach itself
— `eio_discover` on the session's port, or `eio_connect` to a core-manager slot
or on the analyzer's chain — shares that transport and works.
The chain carrying the burst reader's data DR is also excluded from every core
sweep: it is a streaming interface, not a register one.

For the [UDP register link](specs/udp_register_link.md), `host` and `port` name
the board itself, not a probe daemon:

```json
{
  "cmd": "connect",
  "backend": "udp",
  "host": "192.168.137.200",
  "port": 64672,              // optional, defaults to 0xFCA0
  "takeover": false           // optional: take the board from another client
}
```

The board serves one session at a time and answers another client's connect
with BUSY until that session closes or times out; `takeover` takes it. The link
is one register bus, chain 1: `eio_connect` (chain 1 by default) and
`eio_discover` share the analyzer's session, while a side connection on its own
transport, `axi_connect`, `uart_connect` and `program` are refused (the JTAG
bridges need raw DR scans), and `ejtag_axi_probe` answers `present: false`.
Captures are read in blocks of up to 360 words per datagram.

If another client takes the board over, or a write's outcome becomes unknown,
the transport ends its session. The command that finds this fails (even one
that otherwise got by, such as a discovery probe that skipped the failed
read), the server closes every controller, and the client must `connect`
again. A failing stateless command (`scan_targets` and the like) never ends a
session.

Response: `{"ok": true, "schema_version": "1.2", "ir_table": "xilinx7", "transport_kind": "jtag", "link": null, "chain": 1, "instance": null, "device": null, "session_epoch": 1}`

`device` names the device the backend opened when it can tell (the FTDI
channel, or the Quartus JTAG device on `usb_blaster`), else `null`.

`transport_kind` is `"jtag"` for a link that reaches the fabric through a real
TAP, or `"bytestream"` for one that addresses chains directly by index. IR-table
semantics apply only to the former, which is why `ir_table` is **null** on a
`serial` session — there is no IR there to preset.

`link` describes what the session talks *through*, when the transport has
something to report: `{"kind", "channel", "proto_version", "num_chains",
"max_dr_bits"}` for the byte-stream bridge (plus `baudrate` over serial), and
`null` for a JTAG probe, which negotiates nothing.

For a direct FTDI cable (FlashPro5, Digilent, the KV260 carrier), use
`"backend": "ftdi"`. `hardware` optionally names the channel, by D2XX
description or serial, or as `usb:<description>` / `usb:<serial>` for a
libusb channel, and `tck_mhz` sets the clock
(default 6). `program` configures an AMD/Xilinx 7-series FPGA with a `.bit`
or `.bin`, or (unreleased, on `main`; the FPGA must be alone on the chain)
loads a Gowin GW1NR-9C's SRAM from a `.fs`, over JTAG first.
On `main` (unreleased) the web server refuses `program`, `quartus_stp` and
`probe_file`, and opens only listed serial ports (see
[chapter 18](18_web_interface.md#the-api-behind-it)).
On every backend, EIO, AXI and UART side
connects ignore `program`, so they never reprogram the FPGA under the session.
The IR table comes from the device IDCODE, and `ir_table` in
the response echoes the detected family:

```json
{"cmd": "connect", "backend": "ftdi", "hardware": "Embedded FlashPro5 A"}
```

The burst readout fields depend on the backend:

| Backend | `"burst"` (CLI `--no-burst` = `false`) | `"single_chain_burst": false` (CLI `--two-chain-burst`) |
| --- | --- | --- |
| `hw_server` | default `true` | honoured |
| `openocd` | default on for the PolarFire preset only; `true` opts other presets in | honoured |
| `ftdi` | default per detected family | honoured |
| `usb_blaster` | default `true` | ignored: Quartus picks its burst chain per core |
| `serial` | ignored | ignored |

`"burst": false` is for a bitstream with no burst readout path; on the
backends that take it, every capture is then read through the register
window. `"single_chain_burst": false` selects a legacy two-chain build on the
backends marked "honoured". The Python `SerialTapTransport` takes
`burst=False`, but RPC and the CLI pass a serial session only its port and
baud rate.

`ir_table` echoes the resolved IR-table preset. When the request omits it, the
server infers the preset from the tap name (the same mapping `discover_boards`
tries first): `gw*` → `gowin`, `mpf*` → `polarfire`, `xcku*`/`xcvu*`/`xcau*` →
`ultrascale`, `trion*`/`titanium*`/`efinix*` → `efinix`, `ecp5*`/`lfe5*` →
`ecp5`, else `xilinx7` — clients don't need their own copy of that mapping.
Three backends skip the tap-name inference: `ftdi` reads the family from the
device IDCODE and echoes it, `usb_blaster` reports `intel`, and `serial`
reports `null`.

`chain` echoes the BSCAN USER chain the session bound to. When the request
omits it, the server **autodetects**: it connects on chain 1 and, if no debug
core answers there, scans chain 2 and binds to the first core found (chains
3/4 are never scanned — bridges there speak a different DR protocol and must
not see stray shifts). Pass an explicit `"chain"` to skip the scan and pin the
session, e.g. to reach an AXI monitor directly.

`"instance"` binds the session to a core-manager slot: the analyzer selects
it before every access, so an EIO in another slot of the same hub cannot move
it. Without it the session prefers the first ELA slot and falls back to the
first AXI monitor slot. It never binds to
whichever slot the hub has active.  The response's `instance` is the slot the
session bound, or `null` for a core reached directly (a slot named for a chain
without a manager is ignored).

#### `list_serial_ports`

Enumerate the server machine's serial ports, for the `serial` backend's port
picker. Requires no connection and **never opens a port** — opening asserts
DTR/RTS, which resets an RP2040/RP2350 and disturbs the JTAG probes and
programmers that also appear in this list.

```json
{ "cmd": "list_serial_ports" }
```

Response: `{"ok": true, "ports": [{"device": "COM5", "description": "USB Serial Device (COM5)", "hwid": "USB VID:PID=2E8A:0009"}]}`,
sorted by device name, and empty if pyserial is not installed. On a web server
bound beyond loopback without a token, this and serial `connect` are refused for
remote clients (see [chapter 18](18_web_interface.md)).

#### `discover_boards`

Find fpgacapZero-compatible boards across running OpenOCD instances (OpenOCD
only). Lists each TCL port's taps (`jtag names`) and probes each for the ELA
identity, returning **only compatible** boards — so a caller fails only when
none are found. Requires no active connection.

```json
{
  "cmd": "discover_boards",
  "host": "127.0.0.1",
  "port": 6666,        // sweep base; each board is one OpenOCD instance
  "port_span": 4,      // example; default 1. Scans port .. port+span-1 (or pass "ports": [6666, 6667])
  "timeout": 5,        // per-step timeout (per port connect / per tap probe)
  "budget": 12         // optional: overall wall-clock cap for the whole sweep
}
```

`budget` bounds the total sweep time (per-step timeouts are clamped to the
remaining budget and unswept ports are skipped once it is spent). Set it below
your own request deadline: a client that aborts the HTTP request cannot cancel
the server-side sweep, which would otherwise keep the command lock busy.

Response (empty `boards` means nothing compatible was reachable):
```json
{
  "ok": true,
  "schema_version": "1.2",
  "backend": "openocd",
  "boards": [
    {
      "host": "127.0.0.1", "port": 6666,
      "tap": "GW1NR-9C.tap", "ir_table": "gowin",
      "identity": {"core_id": 19521, "sample_width": 8, "depth": 64, "num_channels": 6},
      "label": "GW1NR-9C.tap @ :6666 - 8-bitx64x6ch v0.4"
    }
  ]
}
```

#### `rebind`

Re-bind the connected session to a core on another BSCAN chain **without
reconnecting**. ELA and AXI-monitor cores sit on different USER taps, so
switching between them just needs a chain hop, not a fresh transport: `rebind`
keeps the live transport, points the session at the requested chain, and
re-probes. This is the cheap path behind the web UI's seamless ELA ↔ AXI
monitor switch — one short round-trip instead of `connect` (which tears down
and re-opens every session) plus `probe`.

Requires an active session; the target chain must present an ELA-style
identity window (a plain ELA or an AXI monitor). Side sessions (EIO/AXI/UART)
are left untouched.

```json
{"cmd": "rebind", "chain": 2}
```

`"instance"` selects a core-manager slot. On a managed chain, `null` binds the
first ELA slot or, if there is no ELA, the first AXI monitor slot. Left out, a
rebind to the same chain keeps the session's slot. A rebind to another managed
chain binds its first capture slot. With `instance` and no `chain`, the
session switches slots on its current chain. Rebinding requires an ELA or AXI
monitor target. Requests for EIO slots or empty chains leave the session
where it was:

```json
{"cmd": "rebind", "instance": 1}
```

Response: `{"ok": true, "schema_version": "1.2", "chain": 2, "instance": null, "probe": { ... }}`
— `instance` is the slot the session bound (`null` for a core reached
directly, even if the request named a slot), and `probe` is the newly-bound
core's identity (same shape as [`probe`](#probe)).

#### `close`

Releases the transport.

```json
{"cmd": "close"}
```

In the web interface, a `close` sent while another command holds the
session (a hung connect, a long capture) interrupts that command as
[`cancel`](#cancel) does, then closes.

#### `cancel`

Interrupts the command in flight, without waiting for it.  Sent while
another request is running, it is answered at once (on stdin, on a
WebSocket and over HTTP alike).

```json
{"cmd": "cancel", "target": "c1"}
```

- `target` (optional): the `request_id` of the request to interrupt.
  Running, it is interrupted; not started yet (queued behind another),
  it is refused with `RequestCancelled` when its turn comes; finished,
  nothing happens.  A request that finishes after the cancel arrived
  still fails with `RequestCancelled`: the session ends either way.
- `session_epoch` (optional): only act if this is still the session's
  epoch, so a late cancel cannot end a newer session.  The epoch moves
  when a `connect` finishes, so the epoch a client last saw still names
  a `connect` in flight.
- With neither, it interrupts every command running (a target scan
  included), and does nothing when the server is idle.

Response: `{"ok": true, "schema_version": "1.2", "cancelled": true}`,
or `"cancelled": false` with a `reason` (`"idle"`, `"request not
running"`, `"request finished"`, `"session ended"`).

Interrupting a session command cancels the session's transports, which
is what makes a blocked read return: the interrupted request fails
(often with `ConnectionError`), the server then closes the session, and
the client reconnects.  Interrupting a stateless command (`scan_targets`,
`openocd_start`, `openocd_status`, `list_serial_ports`) stops only what
that command opened, and leaves the session alone.  The cancel itself
scans nothing on the JTAG chain, so a core-manager `MGR_OWNER` claim the
session held stays set.

#### `scan_targets`

List JTAG targets before connecting (no active session needed). For
`backend: "hw_server"` it returns the XSDB `jtag targets` names; for
`backend: "openocd"` it returns the tap names (`jtag names`); for
`backend: "ftdi"` it returns the FTDI selectors: D2XX channel descriptions
and `usb:`-prefixed libusb ones. `discover_boards`
is the richer OpenOCD variant that also probes each tap for an fcapz ELA.

```json
{"cmd": "scan_targets", "backend": "openocd", "host": "127.0.0.1", "port": 6666}
```

Response: `{"ok": true, "backend": "openocd", "targets": ["GW1NR-9C.tap"]}`

For `hw_server` the address is checked before XSDB starts (unreleased, on
`main`): `host` must be a host name or an IPv4 address (XSDB does not parse
IPv6 literals) and `port` a whole number in 1..65535, and the two go to XSDB as
one braced `{tcp:host:port}` URL. The same check applies to a hw_server
`connect`. A scan whose XSDB connection fails returns an error rather than an
empty `targets` list.

### OpenOCD control (web, localhost only)

Start/stop OpenOCD **on the server host** so the browser UI can bring the board
online without a shell. Available only when `fcapz-web` has an `openocd` binary
(`--openocd`, `$FCAPZ_OPENOCD`, or found on `PATH`) plus at least one config
(`--openocd-cfg <cfg>` or every `*.cfg` in an `--openocd-cfg-dir <dir>`), and
restricted to loopback clients (a remote browser cannot spawn processes, even
with a valid token). The server only stops OpenOCD instances it started itself.

#### `openocd_status`

```json
{"cmd": "openocd_status"}
```

Response: `{"ok": true, "enabled": true, "configs": ["brs_100_gw1nr9_local"], "running": [...]}`.
`enabled` is `false` (and `configs` empty) when the feature was not configured.

#### `openocd_start`

Spawn `openocd -f <cfg>` on `port` (default 6666) and wait for its TCL port.
Idempotent — if the port is already open, nothing is spawned.

```json
{"cmd": "openocd_start", "name": "brs_100_gw1nr9_local", "port": 6666, "wait": 10}
```

`name` selects one of the configured configs (optional if only one). Response
includes `{"started": true, "port": 6666, "pid": ...}`, or an in-band error
(with the OpenOCD log tail) if it exits early or never opens the port.

#### `openocd_stop`

```json
{"cmd": "openocd_stop", "port": 6666}
```

Terminates the OpenOCD this server started on `port`; a no-op for a foreign one.

#### `openocd_discover`

Auto-discover compatible boards without the client picking a config. Reads each
allow-listed config's adapter `vid_pid` (`ftdi`, `ch347`, `cmsis_dap`, or a bare
form), keeps only the configs whose USB adapter is plugged in (best-effort — a
config that names no `vid_pid`, and every config when USB enumeration is
unavailable), then starts OpenOCD per surviving config from `port` (default 6666,
one port per config) and probes each for an fpgacapZero core.

```json
{"cmd": "openocd_discover", "port": 6666}
```

Response: `{"ok": true, "backend": "openocd", "boards": [...]}` — the same board
records as `discover_boards`, each with an added `config` (the config that
reached it) and a `port` left running for the client to connect to. Unproductive
instances are stopped. Loopback-only and requires the launcher configured, like
`openocd_start`.

### ELA (Analyzer)

#### `probe`

Read core identity, version, FEATURES.

```json
{"cmd": "probe"}
```

Response:
```json
{
  "ok": true,
  "schema_version": "1.2",
  "probe": {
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
}
```

#### `list_cores`

Enumerate the connected capture core and any discoverable EIO. The command
scans the other BSCAN USER chains (1, 2 and 5) for ELA and AXI monitor cores,
including capture slots behind managers. On the connected chain it also
lists the manager and all its slots. Each entry has
`type`, `name`, `core_id`, `chain`, `base_addr`, `instance` (the manager slot,
`null` for a core reached directly), `version_major`/`version_minor`, and a
type-specific `info` (the ELA probe dict, `{in_w, out_w}` for the EIO, the
manager's probe dict, or the monitor geometry `{proto, addr_w, data_w, decode,
sample_width}` for `axi_mon`). Bridges are not listed; use
[`discover`](#discover) for the transport's full chain sweep, bridge
identities included.

```json
{"cmd": "list_cores"}
```

Response:
```json
{
  "ok": true,
  "cores": [
    {"type": "ela", "name": "Embedded Logic Analyzer", "core_id": 19521,
     "chain": 1, "base_addr": 0, "instance": null, "version_major": 0,
     "version_minor": 5,
     "info": {"sample_width": 8, "depth": 64, "num_channels": 6}},
    {"type": "eio", "name": "Embedded I/O", "core_id": 18767,
     "chain": 1, "base_addr": 32768, "instance": null, "version_major": 0,
     "version_minor": 5,
     "info": {"in_w": 2, "out_w": 6}}
  ]
}
```

#### `discover`

List every fcapz core on the session, chain by chain, as
`fcapz.discovery.discover_cores()` does: register cores (ELA, EIO, AXI
monitor, a core manager and each of its slots) and the EJTAG-AXI and
EJTAG-UART bridges.  Each chain is read only at `0x0000` until it answers as
an ELA or EIO, which the bridges see as a NOP.  Optional `chains` narrows the
sweep.  The default comes from the backend: on `openocd` and `hw_server` the
chains its IR table defines (USER1-4 on the AMD/Xilinx presets, USER1-2 on the
others), `sld_virtual_jtag` instances 1-8 on `usb_blaster`, USER1-4 otherwise,
never including a byte-stream TAP bridge's burst data chain;
`"bridges": false` skips the bridge identity reads.  Entries have the
`list_cores` fields plus `instance` (manager slot or `null`); bridge `type`s
are `ejtag_axi` and `ejtag_uart`.  The session's chain is selected again
afterwards and a manager's active slot is left as it was.

```json
{"cmd": "discover", "chains": [1, 4]}
```

#### `axi_mon_probe`

Look for an [AXI monitor](19_axi_monitor.md) on the session's chain and
then on the other ELA-protocol chains (1, 2 and 5). The command searches
manager slots and returns the monitor's geometry and named probe map.
Pass the returned `chain` and `instance` to `rebind` to select it.
The session chain and previously active manager slots are restored after
the probe.

```json
{"cmd": "axi_mon_probe"}
```

Response: `{"ok": true, "schema_version": "1.2", "present": true, "chain": 2, "instance": null, "proto": "AXI4LITE", "addr_w": 32, "data_w": 32, "decode": true, "sample_width": 160, "probes": [{"name": "aw_hs", "width": 1, "lsb": 0}, {"name": "w_hs", "width": 1, "lsb": 1}, ...]}`
(the `probes` list is cut short here),
or `{"ok": true, "schema_version": "1.2", "present": false}` when no monitor answers.

#### `configure`

Write the trigger / pre-post / decimation / etc. registers.  Every
field is optional; an omitted one takes the default in the table below.

```json
{
  "cmd": "configure",
  "pretrigger": 8,
  "posttrigger": 16,
  "trigger_mode": "value_match",       // or "edge_detect" or "both"
  "trigger_value": 66,
  "trigger_mask": 255,
  "sample_width": 8,
  "depth": 1024,
  "sample_clock_hz": 100000000,
  "channel": 0,
  "probe_sel": 0,
  "decimation": 0,
  "ext_trigger_mode": 0,
  "stor_qual_mode": 0,
  "stor_qual_value": 0,
  "stor_qual_mask": 0,
  "trigger_delay": 0,
  "rle": false,
  "probes": [
    {"name": "counter", "width": 8, "lsb": 0}
  ]
}
```

| Field | Default | Notes |
| --- | --- | --- |
| `pretrigger` / `posttrigger` | `8` / `16` | `pretrigger + posttrigger + 1` must fit the depth (the segment depth on a segmented core) |
| `trigger_mode` | `"value_match"` | |
| `trigger_value` / `trigger_mask` | `0` / `0xFF` | |
| `sample_width` / `depth` | read from the core | see below |
| `sample_clock_hz` | the `probe_file`'s, else `100000000` | |
| `channel`, `probe_sel`, `decimation`, `ext_trigger_mode` | `0` | |
| `stor_qual_mode` / `stor_qual_value` / `stor_qual_mask` | `0` | mode `0` off, `1` store matching, `2` store non-matching |
| `trigger_delay`, `trigger_holdoff` | `0` | each `0`..`65535` |
| `startup_arm` | `false` | |
| `rle` / `post_clocks` | `false` / `0` | see below |
| `sequence` (alias `trigger_sequence`) | none | trigger sequencer stages, see below |

`depth` and `sample_width` must match the synthesized core; omit them to
read them from the connected core (a `probe_file`'s `sample_width` takes
precedence). An explicit value that disagrees is rejected.

`probe_sel` (int 0..255, default 0) picks the runtime probe mux slice on a
core that reports `probe_mux_w > 0` in `probe`. A slice the core does not
have reads as slice 0.

`rle` (bool, default `false`) turns on run-length capture on cores that
report `rle_width > 0` in `probe`. Capture replies then carry a
`run_lengths` list beside `samples`. `post_clocks` (int, default 0) also
ends the post-trigger window that many sample clocks after the trigger; it
needs `rle`.

`probes` can also be a string in the CLI `name:width:lsb,...` form.
Use `probe_file` with a `.prob` sidecar path to load the same information
from disk; `probes` and `probe_file` are mutually exclusive.

`trigger_value`, `trigger_mask`, `stor_qual_value`, and `stor_qual_mask` accept
a base-prefixed string (`"0x..."` or decimal) as well as an int, so bit vectors
wider than a JS-safe integer (53 bits) survive JSON transport unrounded.

`sequence` programs the hardware trigger sequencer: a JSON array (or a string
holding one) with one object per stage, each taking `cmp_mode_a`/`cmp_mode_b`
(default `0`), `value_a`/`value_b` (default `0`), `mask_a`/`mask_b` (default
`0xFFFFFFFF`), `combine` and `next_state` (default `0`), `count_target`
(default `1`) and `is_final` (default `false`). See the trigger sequencer in
[ELA core](05_ela_core.md).

#### `arm`

```json
{"cmd": "arm"}
```

#### `capture_status`

Read the capture status bits without transferring samples — how a client
shows "waiting for trigger" and then "reading back".

```json
{"cmd": "capture_status"}
```

Response: `{"ok": true, "schema_version": "1.2", "armed": true, "triggered": false, "done": false, "overflow": false}`

#### `capture_wait`

Wait on an **already-armed** capture and read it out. It uses the capture
the last `configure` (or `capture`) set up, and is refused if there is none.
It returns the same result shape and takes the same readout options as
`capture` (`timeout`, `format`, `summarize`, `segments`, `include_vcd`,
`include_csv`, `decode_axi`), but does not re-configure or re-arm. A
`CaptureNotReady` here just means "still waiting" and leaves the core
armed, so clients can hold one hardware arm across many short polls (this is
how the web UI waits for a trigger with no deadline). It subclasses
`TimeoutError`, so it is distinguishable from a transport that stopped
answering — which is *not* safe to retry against a still-armed core.

```json
{"cmd": "capture_wait", "timeout": 4.0, "include_vcd": true}
```

#### `disarm`

Soft-reset the capture FSM to a verified idle (`force_idle`), discarding any
in-flight capture — how a client's Stop button cancels an armed wait.

```json
{"cmd": "disarm"}
```

#### `capture`

Configure + arm + capture in one call, returning the result. It takes every
[`configure`](#configure) field plus the readout options below.

```json
{
  "cmd": "capture",
  "pretrigger": 8,
  "posttrigger": 16,
  "trigger_value": 66,
  "trigger_mask": 255,
  "probe_file": "design.prob",
  "format": "json",         // or "csv" or "vcd"
  "summarize": true,        // optional, returns LLM-friendly summary
  "timeout": 10.0
}
```

Response (format = "json"):
```json
{
  "ok": true,
  "schema_version": "1.2",
  "format": "json",
  "overflow": false,
  "sample_count": 25,
  "channel": 0,
  "result": { ... full export_json() output ... },
  "summary": { ... if summarize=true ... }
}
```

For `format=csv` or `format=vcd`, the response has `"content": "..."`
with the file body as a string instead of `result`.

Other options: `"immediate": true` rewrites the trigger to an always-true
condition, with `pretrigger` 0 and external trigger gating off, so the capture
fires at once (a configured trigger holdoff and delay still apply); `"include_vcd": true` and
`"include_csv": true` add `vcd` / `csv` text beside the chosen format;
`"decode_axi": true` adds an `axi` transaction decode when the probe names
look like an AXI monitor's (ignored otherwise). The capture's probe map, when
it has one, is echoed as `probes`. `timeout` defaults to 10 s.

With `"segments": true` the response carries one entry per segment under
`segments` (each shaped like a single-capture response in the requested
format); `include_vcd` returns **all** segments concatenated on the time axis
in one VCD, with a `segment` wire marking the boundaries.

All caller-supplied waits (`timeout` on `capture`/`scan_targets`/`uart_recv`,
`wait` on `openocd_start`, discovery `timeout`/`budget`) are clamped to 300 s:
on the web server each request holds a threadpool worker for its full wait, so
unbounded timeouts could starve all clients.

### EIO

The EIO, EJTAG-AXI and EJTAG-UART commands below all need an analyzer
session: send [`connect`](#connect) first, or they fail with
`NotConnectedError` (`"not connected"`). Their own connection fields still
pick the board for a side session that opens its own transport.

#### `eio_connect`

```json
{
  "cmd": "eio_connect",
  "backend": "hw_server",
  "port": 3121,
  "tap": "xc7a100t",
  "chain": 3
}
```

`chain` defaults to `3` and `base_addr` to `0`.

Response: `{"ok": true, "schema_version": "1.2", "in_w": 8, "out_w": 8, "chain": 3, "base_addr": 0, "instance": null}`

An EIO on the analyzer's own chain, for the same board, shares the analyzer's
transport even without an `instance`. With `"instance"` (an EIO in a
core-manager slot) the EIO shares the ELA session's transport, so the two
keep one lock and one cache of the hub's active slot, provided the request names the same board: connection fields it
leaves out are the session's, and any it names (`backend`, `host`, `port`,
`tap`, `hardware`) must match.  A request for another board opens its own
transport, with the session's values for the fields it leaves out.

#### `eio_discover`

Find the EIO without knowing its chain.  On the session's board (the
request's connection fields match, as for `eio_connect`), the server lists the
cores on the session's own connection and attaches the first EIO there,
standalone or in a core-manager slot, without opening a second connection; an
analyzer the connect could not bind is bound to its first capture slot, as
`eio_connect` does.  The
response carries the EIO's `instance` (`null` when standalone).  For another
board the server opens its own connection, taking the fields the request
leaves out from the session, and tries each chain in `"chains"` at base
addresses `0x0000` and `0x8000`.
Without `"chains"` it tries every chain in the transport's IR table, or, on
`usb_blaster` (no IR table), virtual-JTAG instances 1-3, where the Intel
wrappers put the ELA and EIO; the bridges on 4 and 5 are left alone.

```json
{"cmd": "eio_discover", "backend": "usb_blaster", "hardware": "DE25-Nano [USB-1]"}
```

Response: as `eio_connect`, plus `"discovered": true` and the `base_addr` found.

#### `eio_close`

```json
{"cmd": "eio_close"}
```

#### `eio_read`

```json
{"cmd": "eio_read"}
```

Response: `{"ok": true, "schema_version": "1.2", "value": 167, "value_hex": "0xa7"}`.
`value_hex` carries the full width losslessly for EIO wider than a JS-safe
integer (53 bits); `value` is the same value as a JSON number.

#### `eio_write`

```json
{"cmd": "eio_write", "value": 85}
```

`value` accepts a base-prefixed string (`"0x2a"`) as well as an int, so outputs
wider than 53 bits survive JSON transport unrounded.

### EJTAG-AXI

#### `ejtag_axi_probe`

Auto-detect an EJTAG-AXI bridge on the connected target without attaching. The
bridge sits on its own USER chain (default USER4) and speaks a different DR
protocol than the ELA, so this probes with the bridge's own **read-only** CONFIG
identity scan on the shared transport and restores the session's chain — the ELA
session is untouched. Requires an active session. `chains` (optional) overrides
the candidate set (default `[4]`).

```json
{"cmd": "ejtag_axi_probe", "chains": [4]}
```

Present → the bridge identity plus the `chain` it was found on; absent →
`{"present": false}`:
```json
{
  "ok": true, "schema_version": "1.2",
  "present": true, "chain": 4,
  "bridge_id": 19032, "core_id": 19032,
  "legacy_id": false, "legacy_raw_id": null,
  "version_major": 0, "version_minor": 5,
  "addr_w": 32, "data_w": 32, "fifo_depth": 16
}
```

The web UI calls this on connect and pre-fills the AXI tab's chain so attaching
is one click; `axi_connect` still opens the working session.

#### `axi_connect`

```json
{
  "cmd": "axi_connect",
  "backend": "hw_server",
  "port": 3121,
  "tap": "xc7a100t",
  "chain": 4
}
```

Response includes the cached `fifo_depth`:
```json
{
  "ok": true,
  "schema_version": "1.2",
  "bridge_id": 19032,
  "core_id": 19032,
  "legacy_id": false,
  "legacy_raw_id": null,
  "version": 346712,
  "version_major": 0,
  "version_minor": 5,
  "addr_w": 32,
  "data_w": 32,
  "fifo_depth": 16
}
```

#### `axi_close`

```json
{"cmd": "axi_close"}
```

#### `axi_read`

```json
{"cmd": "axi_read", "addr": "0x40000000"}
```

`addr` accepts a hex string (`"0x..."`) or a decimal int.

Response: `{"ok": true, "schema_version": "1.2", "value": "0xDEADBEEF"}`

#### `axi_write`

```json
{
  "cmd": "axi_write",
  "addr": "0x40000000",
  "data": "0x12345678",
  "wstrb": "0xF"
}
```

Response: `{"ok": true, "schema_version": "1.2", "resp": 0}`

`resp` is the AXI response code: 0 = OKAY, 2 = SLVERR, 3 = DECERR.
A non-OKAY response raises `AXIError` server-side, which becomes
`{"ok": false, "error": "...", "type": "AXIError"}`.

#### `axi_dump`

```json
{
  "cmd": "axi_dump",
  "addr": "0x40000000",
  "count": 16,
  "burst": false              // false = auto-inc, true = AXI4 burst
}
```

Response:
```json
{
  "ok": true,
  "schema_version": "1.2",
  "words": ["0x12345678", "0x00000001", "0x00000002", ...]
}
```

#### `axi_write_block`

```json
{
  "cmd": "axi_write_block",
  "addr": "0x40000000",
  "data": ["0xAA", "0xBB", "0xCC", "0xDD"],
  "burst": false
}
```

Response: `{"ok": true, "schema_version": "1.2", "count": 4}`

With `"burst": true`, `axi_dump` and `axi_write_block` split the transfer into
as many AXI4 bursts as it takes: each at most the bridge's `fifo_depth` and
256 beats, and none crossing a 4 KiB boundary. The total may exceed
`fifo_depth`; `count` must be positive (`data` non-empty), `addr`
must be word-aligned, and the range must end within the 32-bit address space.
The single-burst limits (one burst no longer than `fifo_depth`) apply only to
the Python `burst_read` / `burst_write` methods and the desktop GUI's AXI
panel, not to these RPC commands.

### EJTAG-UART

#### `uart_connect`

```json
{
  "cmd": "uart_connect",
  "backend": "hw_server",
  "port": 3121,
  "tap": "xc7a100t",
  "chain": 4
}
```

#### `uart_close`

```json
{"cmd": "uart_close"}
```

#### `uart_send`

`data` is a **base64-encoded** byte string (so binary payloads
survive the JSON line):

```python
import base64
print(base64.b64encode(b"Hello\n").decode())
# 'SGVsbG8K'
```

```json
{"cmd": "uart_send", "data": "SGVsbG8K"}
```

Response: `{"ok": true, "schema_version": "1.2", "bytes_sent": 6}`

#### `uart_recv`

```json
{"cmd": "uart_recv", "count": 64, "timeout": 1.0}
```

Response (`data` is base64-encoded):
```json
{
  "ok": true,
  "schema_version": "1.2",
  "data": "SGVsbG8gd29ybGQK",
  "bytes_received": 12
}
```

#### `uart_status`

```json
{"cmd": "uart_status"}
```

Response: returns the same dict as `EjtagUartController.status()`:
```json
{
  "ok": true,
  "schema_version": "1.2",
  "rx_ready": true,
  "tx_full": false,
  "rx_overflow": false,
  "frame_error": false,
  "tx_free": 250
}
```

## Schema versioning

Every response carries `"schema_version"`.  The current version is
`"1.2"` (1.2 added `cancel`, `request_id` and `session_epoch`).  When
the schema changes in a backwards-incompatible way
(adding required fields, removing keys, changing semantics) the
major number bumps; backwards-compatible additions bump the minor.

A robust client should:

1. Read `schema_version` on the first response after `connect`.
2. Compare against the version it was written for.
3. If the major doesn't match, abort or fall back gracefully.

## Error handling

On any exception, the response shape is:

```json
{
  "ok": false,
  "schema_version": "1.2",
  "error": "burst range: base_addr 0x40000002 is not word-aligned",
  "type": "ValueError",
  "trace": "ValueError: burst range: base_addr 0x40000002 is not word-aligned",
  "session_epoch": 3
}
```

`type` is the Python exception class name, useful for surfacing
meaningful errors back to the calling language.  `trace` is just
`Type: message`; the reply carries no traceback, so no source path
reaches a client.  The server logs the traceback at DEBUG on the
`fcapz.rpc` logger (the web interface logs it with its warning on
`fcapz.web`).  A request that carried a `request_id` gets it back in
its error reply too, and error replies carry `session_epoch` like
successful ones.

Common error types you should expect:

- `NotConnectedError` — `"not connected"`, for every subsystem
- `NotEnabledError` — the subsystem exists but was not enabled for this
  server
- `RpcError` — the base class of both, for refusals that are neither
- `RuntimeError` — `"ELA core identity check failed"`, `"xsdb not found"`,
  `"xsdb: no bit string in output"`
- `ConnectionError` — `"FPGA did not become ready within 2.0s"`,
  `"OpenOCD closed the connection"`
- `ValueError` — argument validation, unaligned or out-of-range AXI burst
  ranges, sequencer bound violations, probe overlaps
- `CaptureNotReady` — the trigger has not fired; the core is still armed
- `TimeoutError` — a wait expired for any other reason, including a
  transport that stopped answering
- `AXIError` — AXI slave returned SLVERR or DECERR

The first three subclass `RuntimeError` and `CaptureNotReady` subclasses
`TimeoutError`, so a handler that catches the base class is unaffected. A
client that compares the `type` **string** is not: refusals that used to
report `"RuntimeError"` now report `"NotConnectedError"` or
`"NotEnabledError"`, and a capture still waiting reports `"CaptureNotReady"`
instead of `"TimeoutError"`. Match on the base classes, or accept both
spellings.

## Worked example: a Tcl test harness

```tcl
package require Tcl 8.6
package require json
package require json::write

set rpc [open "|python -m fcapz.rpc" r+]
fconfigure $rpc -buffering line

proc rpc_call {req} {
    global rpc
    puts $rpc $req
    flush $rpc
    set line [gets $rpc]
    return [json::json2dict $line]
}

# Connect + probe
set resp [rpc_call {{"cmd":"connect","backend":"hw_server","port":3121,"tap":"xc7a100t"}}]
if {![dict get $resp ok]} { error "connect failed: [dict get $resp error]" }

set probe [dict get [rpc_call {{"cmd":"probe"}}] probe]
puts "ELA: v[dict get $probe version_major].[dict get $probe version_minor], depth=[dict get $probe depth]"

# Capture
set cap [rpc_call {{"cmd":"capture","pretrigger":8,"posttrigger":16,"trigger_value":66,"trigger_mask":255,"format":"json"}}]
if {[dict get $cap ok]} {
    puts "got [dict get $cap sample_count] samples"
} else {
    puts "capture failed: [dict get $cap error]"
}

# Close
rpc_call {{"cmd":"close"}}
close $rpc
```

## Limitations

- **One client per server**.  The protocol is strictly
  request/response and stateful.  Don't try to multiplex multiple
  clients onto one fcapz.rpc process — spawn one per client.
- **No streaming**.  `uart_recv` returns a complete buffer; for
  continuous monitoring use `uart_recv` in a loop.  A future
  schema version may add streaming subscriptions.
- **Cancelling ends the session**.  [`cancel`](#cancel) interrupts a
  call that never returns (a `capture` whose trigger never fires, a
  connect to a hung probe), but it closes the transports to do it, so
  the client reconnects afterwards.
- **stderr is not parsed**.  Anything the server writes to stderr
  (Python warnings, traceback context) is informational only —
  the client should not depend on it.

## What's next

- [Chapter 09 — Python API](09_python_api.md): the same operations
  in the same process.
- [Chapter 10 — CLI reference](10_cli_reference.md): the same
  operations one-shot from a shell.
- [Chapter 12 — Desktop GUI](12_gui.md): the same operations
  point-and-click.
