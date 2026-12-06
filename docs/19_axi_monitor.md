# 19 — AXI monitor

> [!NOTE]
> **Goal**: capture and trigger on an AXI4-Lite interface over JTAG —
> a portable, vendor-agnostic AXI bus monitor. By the end
> of this chapter you will know how to instantiate the monitor, what it
> captures, how the host shows named AXI fields, and how the optional
> decode layer lets you trigger on transaction events such as error
> responses.

## What it is

The **AXI monitor** (`fcapz_axi_mon`) is a **passive tap** on an AXI4-Lite
interface. Every AXI port on the core is an *input* wired in parallel with the
real bus — it never drives a `*VALID`/`*READY`, so it cannot perturb the
transaction it is watching. It flattens the five AXI channels into one capture
vector and feeds that to an embedded [ELA](05_ela_core.md) capture/trigger
engine. Everything downstream — arming, triggering, segmented memory, burst
readback, the host `Analyzer`, the waveform viewer — is the ELA's, reused
unchanged.

Because the capture/trigger engine *is* the ELA, the monitor is driven over the
same JTAG register protocol and appears to the host as an ELA whose `0x0000`
`VERSION` register reports `"LA"`. An extra **identity register** distinguishes
it (see [Detecting it](#detecting-it)).

The whole thing is vendor-agnostic, the source is yours
([`../rtl/fcapz_axi_mon.v`](../rtl/fcapz_axi_mon.v)), and the design rationale
lives in [`specs/axi_monitor.md`](specs/axi_monitor.md).

## Instantiate it

Drop the wrapper onto the AXI4-Lite interface you want to watch:

```verilog
fcapz_axi_mon_xilinx7 #(
    .ADDR_W(32), .DATA_W(32),
    .DEPTH(1024),        // capture depth (ELA)
    .TRIG_STAGES(1),     // trigger sequencer stages (ELA); 1 for the address presets
    .DECODE_EN(1)        // P2: add the transaction-events word (see below)
) u_mon (
    .ACLK(aclk), .ARESETN(aresetn),
    .AWADDR(s_awaddr), .AWPROT(s_awprot), .AWVALID(s_awvalid), .AWREADY(s_awready),
    .WDATA(s_wdata), .WSTRB(s_wstrb), .WVALID(s_wvalid), .WREADY(s_wready),
    .BRESP(s_bresp), .BVALID(s_bvalid), .BREADY(s_bready),
    .ARADDR(s_araddr), .ARPROT(s_arprot), .ARVALID(s_arvalid), .ARREADY(s_arready),
    .RDATA(s_rdata), .RRESP(s_rresp), .RVALID(s_rvalid), .RREADY(s_rready)
);
```

Wire the same signals the slave sees. The wrapper bundles the vendor TAP, the
register/burst pipe, and the monitor core. Most ELA parameters
(`STOR_QUAL`, `NUM_SEGMENTS`, `TIMESTAMP_W`, `INPUT_PIPE`, …) pass straight
through — see [chapter 05](05_ela_core.md).

Every vendor has a wrapper with the same parameters and AXI ports, plus the
TAP ports and chain selection noted here. Each has a VHDL twin under
`rtl/vhdl/` with the same generics.

| Wrapper | TAP | Chain selection | Differences |
|---|---|---|---|
| `fcapz_axi_mon_xilinx7` | `BSCANE2` | `CTRL_CHAIN`: USER chain 1..4 | |
| `fcapz_axi_mon_intel` | `sld_virtual_jtag` | `CTRL_CHAIN`: `sld_instance_index` | |
| `fcapz_axi_mon_ecp5` | `JTAGG` | `CTRL_CHAIN`: 1 = ER1, 2 = ER2 | Only fcapz core on the device (see below). |
| `fcapz_axi_mon_polarfire` | `UJTAG` | `IR_USER1` opcode (default `0x20`) instead of `CTRL_CHAIN` | JTAG pad ports `tck_pad_i`, `tms_pad_i`, `tdi_pad_i`, `trstb_pad_i`, `tdo_pad_o` to top-level ports. Libero drops register initial values, so hold `ARESETN` low until the fabric is up. Only fcapz core on the device. |
| `fcapz_axi_mon_efinix` | Efinity JTAG User TAP (Interface Designer) | Whichever User TAP block the `jtag1_*` ports are wired to | `jtag1_*` ports to an Interface Designer JTAG User TAP block. The other User TAP block stays free for another fcapz core. |
| `fcapz_axi_mon_gowin` | `GW_JTAG` | `CTRL_CHAIN`: 1 = ER1, 2 = ER2 | **Register-only**: no `BURST_W`, and the host reads each 152-bit sample as five register reads, so keep `DEPTH` modest. A `clk` input that oversamples the TAP (at least ~10x TCK), a `jtag_activity` output and the JTAG pad ports. Only fcapz core on the device. |

### Share a chain with ELA and EIO

Set `AXI_MON_EN=1` on `fcapz_debug_multi_axi_<vendor>` in Verilog or
`fcapz_debug_multi_<vendor>` in VHDL to add one passive AXI4-Lite monitor.
Each Verilog source file provides both hub modules. The original module
keeps its ELA/EIO port list, including support for positional connections.
Hierarchical constraints on internals of the original Verilog hub must
account for the new `u_hub` level.
The hub appends the monitor at slot
`NUM_ELAS + NUM_EIOS`. This lets ECP5, PolarFire, and Gowin share their one
TAP primitive between ELA, EIO, and AXI capture. Set `NUM_ELAS=0` and
`NUM_EIOS=0` for a monitor-only hub, and tie its unused ELA inputs low.

```verilog
fcapz_debug_multi_axi_xilinx7 #(
    .NUM_ELAS(1), .NUM_EIOS(1), .SAMPLE_W(8),
    .AXI_MON_EN(1), .AXI_MON_DECODE_EN(1)
) u_debug (
    .ela_sample_clk(probe_clk), .ela_sample_rst(probe_rst),
    .ela_probe_in(probe_bus), .ela_trigger_in(1'b0),
    .eio_probe_in(eio_in), .eio_probe_out(eio_out),
    .axi_aclk(aclk), .axi_aresetn(aresetn),
    .axi_awaddr(s_awaddr), .axi_awprot(s_awprot), .axi_awvalid(s_awvalid), .axi_awready(s_awready),
    .axi_wdata(s_wdata), .axi_wstrb(s_wstrb), .axi_wvalid(s_wvalid), .axi_wready(s_wready),
    .axi_bresp(s_bresp), .axi_bvalid(s_bvalid), .axi_bready(s_bready),
    .axi_araddr(s_araddr), .axi_arprot(s_arprot), .axi_arvalid(s_arvalid), .axi_arready(s_arready),
    .axi_rdata(s_rdata), .axi_rresp(s_rresp), .axi_rvalid(s_rvalid), .axi_rready(s_rready),
    .axi_trigger_in(1'b0)
);
```

`AXI_ADDR_W` and `AXI_DATA_W` default to 32. Set
`AXI_MON_DEPTH`, `AXI_MON_TIMESTAMP_W`, `AXI_MON_NUM_SEGMENTS`, or
`AXI_MON_TRIG_STAGES` to override the corresponding hub default. The
monitor uses the hub's `EXT_TRIG_EN` setting for its optional external
trigger ports. For a manual source list, include `rtl/fcapz_axi_mon.v`,
or analyze `rtl/vhdl/core/fcapz_axi_mon.vhd` after `fcapz_pkg.vhd` and
`fcapz_ela.vhd` and before `fcapz_debug_multi_core.vhd`.
On Gowin, `SYNC_SAMPLE_RST=1` synchronizes the release of the monitor's
reset to `axi_aclk`.

The monitor advertises `AM` in `MGR_DESC_CORE` and exposes its usual
`VERSION`, `AXI_MON_ID`, and `AXI_GEOM` registers in its slot. Readback
uses burst mode when the monitor's sample width, depth, timestamp width,
and segment count all match the shared burst engine. Other configurations
use the paged register window, including the 160-bit monitor on the 8-bit
hub above and all Gowin hubs. Set `AXI_MON_USER1_DATA_EN=0` only when the
monitor slot supports burst readback.

With one ELA and one EIO, the monitor is slot 2. Use
`fcapz --chain 1 --ela-instance 2` for commands that arm or read its
capture, or select the monitor in the web Cores panel. `fcapz axi-mon`
can find it on the selected chain and reports its slot in `instance`.

## What gets captured

The five channels are flattened **LSB-first** into the capture vector. For
`ADDR_W=DATA_W=32` the width is **152 bits** (`DECODE_EN=0`):

| Field | Width | LSB |
|-------|------:|----:|
| `awaddr` | 32 | 0 |
| `awprot` | 3 | 32 |
| `awvalid` / `awready` | 1 / 1 | 35 / 36 |
| `wdata` | 32 | 37 |
| `wstrb` | 4 | 69 |
| `wvalid` / `wready` | 1 / 1 | 73 / 74 |
| `bresp` | 2 | 75 |
| `bvalid` / `bready` | 1 / 1 | 77 / 78 |
| `araddr` | 32 | 79 |
| `arprot` / `arvalid` / `arready` | 3 / 1 / 1 | 111 / 114 / 115 |
| `rdata` | 32 | 116 |
| `rresp` / `rvalid` / `rready` | 2 / 1 / 1 | 148 / 150 / 151 |

A **probe map** names every field at these offsets, so captures and VCD show
`awaddr`, `wdata`, `bresp`, … instead of one opaque `sample` word. At run time
the host builds it from the geometry the monitor reports
(`AxiMonitor.probe_map()`), for the reported `ADDR_W` / `DATA_W`. Two
sidecars generated from the same layout also ship as convenience files for
the 32/32 geometry: `fcapz/probes/axi4lite_32.prob` and
`axi4lite_32_decode.prob`.

## Detecting it

The monitor answers two read-only registers in the free config gap (the ELA owns
`0x0000–0x00FF` for config and exposes captured samples at `0x0100+`):

| Address | Reg | Contents |
|---------|-----|----------|
| `0x00E8` | `AXI_MON_ID` | `[31:16]` = `"AM"` (`0x414D`), `[15:8]` = `PROTO` (1 = AXI4-Lite), `[7:0]` = capability flags (bit0 = `DECODE_EN`). |
| `0x00EC` | `AXI_GEOM` | `[7:0]` `ADDR_W`, `[15:8]` `DATA_W`, `[19:16]` `ID_W`, `[24:20]` `CAP_CHANNELS`. |

The host checks the `"AM"` magic to recognise a monitor, and builds the probe
map from `AXI_GEOM` and the `DECODE_EN` flag.

## From Python

```python
from fcapz import Analyzer, AxiMonitor

an = Analyzer(transport, chain=1)
an.connect()
mon = AxiMonitor(an)

if mon.present:
    geo = mon.geometry()                       # AxiGeometry(addr_w=32, data_w=32, decode=…)
    cfg = mon.write_addr_capture_config(0x4000_0000)   # trigger on a write address
    an.configure(cfg)
    an.arm()
    result = an.capture()
    print(mon.decode_sample(result.samples[0]))        # {'awaddr': …, 'awvalid': …, …}
```

`write_addr_capture_config` builds the trigger at `awaddr`'s real bit offset and,
by default, also requires `awvalid` — so it fires when a master presents a valid
write address, not on a stale address the bus is parked on while `awvalid` is low.
It does not look at `awready`, so it can fire on a cycle the slave has not yet
accepted. To trigger only on the completed handshake, also set the `awready`
bit (from `mon.probe_map().probes`) in `cfg.trigger.value` and
`cfg.trigger.mask` before `configure`. `read_addr_capture_config` is the
read-channel mirror (`araddr` plus `arvalid`, same caveat for `arready`).
It works on **both** `DECODE_EN` builds (the address is reached wherever it lands
in the sample, not just the low 32 bits — see *Full-width triggering* below),
but needs `TRIG_STAGES=1`: its mask reaches above bit 31 (the `VALID` bit,
and on a decode build the address too), and a sequencer stage compares
only the low 32 bits, so `Analyzer.configure` refuses it on a multi-stage
build (the wrapper default is 4).

## Full-width triggering (`WIDE_TRIG`)

The trigger comparators are `SAMPLE_W`-wide in silicon, but historically the
register path only let the host set the **low 32 bits** of comparator A's
value/mask, so most of a 160-bit AXI sample was un-triggerable. The monitor now
builds the ELA with `WIDE_TRIG=1`, which adds an indexed-word window
(`WIDE_SEL` at `0x00E4`, `WIDE_DATA` at `0x00F0`) that programs comparator A
across the entire sample. `COMPARE_CAPS` bit 18 advertises the capability, and
`Analyzer.configure` uses it automatically whenever a trigger's value/mask exceed
32 bits — so you can trigger on any field: a VALID-qualified full write address, a
`bresp` code in the upper bits, etc. The storage qualifier and sequencer stages
remain low-32 for now.

## Compressing to transaction beats

A passive tap samples **every** `ACLK`, so a mostly-idle bus fills the buffer
with idle repeats. On a `DECODE_EN` build, `event_capture_config(...,
store_on_beats=True)` enables the ELA storage qualifier (no-match-vs-zero over the
handshake bits) so only cycles where a channel handshakes are stored — the buffer
holds transaction beats around the trigger instead of idle. It needs a monitor
built with both `DECODE_EN=1` and the ELA's storage qualifier (`STOR_QUAL=1`);
`Analyzer.configure` refuses it on a `STOR_QUAL=0` build.

## The decode layer (`DECODE_EN=1`)

With `WIDE_TRIG` (on a `TRIG_STAGES=1` build), one value-match mask can
already combine bits from several fields (that is how
`write_addr_capture_config` matches `awaddr` plus `awvalid`), but it is still one AND-of-bits match. The decode layer prepends
an **8-bit transaction-events word** at bit 0 so handshake/response events
are triggerable as a group (e.g. "any error", pre-ORed in hardware). The
events (each one combinational, one sample wide) are:

| Bit | Event | Asserted when |
|----:|-------|---------------|
| 0 | `aw_hs` | `AWVALID & AWREADY` |
| 1 | `w_hs` | `WVALID & WREADY` |
| 2 | `b_hs` | `BVALID & BREADY` |
| 3 | `ar_hs` | `ARVALID & ARREADY` |
| 4 | `r_hs` | `RVALID & RREADY` |
| 5 | `b_err` | `BVALID & BRESP[1]` (SLVERR/DECERR) |
| 6 | `r_err` | `RVALID & RRESP[1]` |
| 7 | `any_err` | <code>b_err &#124; r_err</code> |

![AWVALID stays high during address backpressure. The monitor reports aw_hs and w_hs on address and data handshakes. A valid SLVERR response asserts b_err and any_err. The b_hs event also requires BREADY, which is held high in this example.](assets/diagrams/axi-monitor-write-timing.svg)

With `DECODE_EN=1` the capture width grows to **160 bits** (events + the 152-bit
channel block shifted up by 8), `CAP_FLAGS` bit0 reads back `1`, and the host's
probe map includes the events word automatically. Trigger on an error response:

```python
cfg = mon.event_capture_config("any_err")   # value=mask=0x80 over the events byte
an.configure(cfg); an.arm()
```

With `WIDE_TRIG`, `write_addr_capture_config` works on decode builds too (the
address is matched at its real offset, above the events word), so you can combine
a write-address match with `awvalid` qualification on either build. `DECODE_EN`
is still the choice for triggering on handshake/response *events* as a group.

## From the CLI

```bash
fcapz axi-mon                              # print identity, geometry, probe map
fcapz axi-mon --write-probe-file axi.prob  # dump the matching probe map
fcapz capture --probe-file axi.prob ...    # capture with named AXI fields
fcapz capture --probe-file axi.prob --decode-axi ...   # ... and print transactions
fcapz axi-decode cap.json --only-anomalies             # decode a saved capture
```

`--decode-axi` and `axi-decode` reassemble the per-cycle trace into whole
AXI4-Lite transactions (address, data, strobes, response, latency, protocol
flags), which is usually what you actually wanted to read. Capture with
`--decimation 0` and no storage qualification: reassembly needs every bus
cycle, and a capture that stored only some of them is refused rather than
decoded onto the wrong addresses. See
[`axi-decode`](10_cli_reference.md#axi-decode).

## From the web UI

See [chapter 18](18_web_interface.md) for the web server itself, including
what it refuses from a browser.  On `main` (unreleased) a web request that
names a `probe_file` is refused, since it would make the server read a file:
load a `.prob` in the browser and send its probe definitions inline as
`probes`.  The monitor's own probe map needs no file at all.

Just **Connect** — chains are invisible plumbing. The server autodetects
which BSCAN chain hosts a debug core and scans the others, so `axi_mon_probe`
returns the monitor's full identity no matter which core the session landed
on. If a monitor exists anywhere on the target:

- the **Connection** panel's cores list shows an **AXI Monitor** card
  (protocol, address/data widths, decode layer, sample width) with a
  **Use this core** button when it isn't the session's core;
- the **AXI Mon** tab is fully functional immediately. On `DECODE_EN=1`
  builds, tick the transaction events to trigger on (`any_err`, `b_hs`, …)
  and **Apply event trigger** — the trigger fires when all selected events
  assert in the same cycle. On `DECODE_EN=0` builds it offers a
  **write-address trigger** (`awaddr` match) instead. Applying anything
  **switches the session to the monitor automatically** if it wasn't there
  already — each core remembers its own trigger/probe setup, so hopping
  between the monitor and a plain ELA doesn't clobber either;
- the **AXI Txn** tab shows the last capture as AXI4-Lite transactions
  rather than as a waveform — one row per transaction with address, data,
  strobes, response and latency, faulty rows highlighted and one checkbox
  away. The server attaches the decode to the capture, so the tab does no
  bus work of its own. The pairing caveat is shown above the table on every
  capture, not only when something looked wrong;
- once the monitor is the session's core, its probe map is **auto-applied**
  to the ELA tab's named signals, so captures render `awaddr`, `wdata`,
  `bresp`, … in the monitor's **own viewer tab** ("Viewer: AXI Mon") — every
  capture core gets one, so bus captures never overwrite the plain ELA's
  waveform. The builder just fills the shared ELA trigger value/mask — field
  positions come from the probe map the server returned, and arming stays in
  the **Run** tab.

Captures behave like any wide ELA capture: above 53 bits the UI automatically
uses the lossless VCD/CSV paths (JSON download is disabled to avoid rounding).

## Limitations and roadmap

- **AXI4-Lite only** so far. AXI4 (full) — IDs, bursts, `*LAST` — and AXI4-Stream
  are planned; the flatten and probe map are structured to extend.
- **Trigger reach.** On a `WIDE_TRIG` core the **Trigger** tab now lists **every**
  captured field (`awaddr`, `wdata`, `bresp`, all channels) as a triggerable
  signal, not just the low-32 window — a single value-match (`==`) or any-change
  row reaches comparator A's full sample width. The `!=`/second-comparator and
  sequencer paths still zero-extend from 32 bits, so those combinations on fields
  above bit 32 are refused with a clear message rather than silently matching the
  low word. Runtime address-range/ID match filters and a protocol checker are the
  next phases.
- **Bundled probe-map files** ship for `ADDR_W=DATA_W=32` only. Other
  geometries need no file at run time (`probe_map()` builds the map from the
  monitor's geometry); to use a CLI `--probe-file` or a saved `.prob`, export
  the matching map with `fcapz axi-mon --write-probe-file axi.prob` (the layout is in
  [What gets captured](#what-gets-captured)).

The design rationale, register-map plans, and phasing are in
[`specs/axi_monitor.md`](specs/axi_monitor.md).
