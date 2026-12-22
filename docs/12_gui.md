# 12 — Desktop GUI (`fcapz-gui`)

> [!WARNING]
> **The desktop GUI is not actively maintained.**  It still ships and works,
> but new features and fixes go to the web interface,
> [`fcapz-web`](18_web_interface.md), which is the recommended graphical
> front-end.

> [!NOTE]
> **Goal**: install, launch, and use the PySide6 desktop GUI.  By
> the end of this chapter you will know what every panel does, how
> the embedded waveform preview interacts with external viewers
> like GTKWave, where settings are stored, and how to drive every
> fcapz core from a graphical front-end.
>
> All the same operations are also available via the CLI
> ([chapter 10](10_cli_reference.md)) and the Python API
> ([chapter 09](09_python_api.md)).  Prefer a browser, or need to
> reach the board from another machine? See the web interface
> ([chapter 18](18_web_interface.md)).

## What it is

`fcapz-gui` is a **desktop control panel** that wraps the existing
`fcapz` Python API with a PySide6 (Qt for Python) graphical front-end.
Every panel in the GUI is a thin wrapper around a controller — the
GUI never bypasses the API layer, so its behavior stays in lockstep
with the CLI and the JSON-RPC server.

The GUI is **optional**: it lives behind the `[gui]` extras in
`pyproject.toml`, so a headless install of fpgacapZero stays free
of the Qt dependency.

## Installation

```bash
pip install fpgacapzero[gui]
```

This adds **`PySide6`** and **`pyqtgraph`** and registers a second
console-script entry point:

```bash
fcapz-gui
```

Launch the GUI from any terminal.  No arguments — all configuration
is done in the GUI itself.

If `fcapz-gui` isn't on your `PATH` after install, see
[chapter 02](02_install.md) "Common install pitfalls".

### Headless / SSH installs

If you install `[gui]` on a headless machine for the unit tests
(the GUI tests use Qt's offscreen platform), you can still run
the test suite without a display.  The repo's `tests/conftest.py`
sets `QT_QPA_PLATFORM=offscreen` automatically:

```bash
QT_QPA_PLATFORM=offscreen pytest tests/test_gui_*.py
```

You only need an actual display when you run `fcapz-gui` itself.

## First launch

```bash
fcapz-gui
```

You will see a window with a top menu bar, a left-side connection
panel, and a tabbed area for the four cores plus a capture history
panel.  Nothing is connected yet — the panels are grayed out until
you click **Connect** on the connection panel.

The GUI **does not auto-connect** at startup.  This is deliberate:
it lets you change which board / bitstream / IR table you're using
without restarting the GUI.

## Panels

### Connection panel

The leftmost (or topmost, depending on layout) panel.  Holds:

| Field | What it does |
|---|---|
| **Backend** | Dropdown: `hw_server` (default), `openocd`, OpenOCD with an SWD probe (`openocd_swd`), `usb_blaster`, or FTDI (direct JTAG on a FlashPro5 or Digilent cable; no host, port or TAP) |
| **Host** | TCP host of the transport, default `127.0.0.1` |
| **Port** | TCP port, default `3121` for hw_server / `6666` for openocd and openocd_swd; ignored by USB-Blaster |
| **FPGA target / TAP** | hw_server target name (e.g. `xc7a100t`), OpenOCD TAP name (enter `auto` to use the first tap OpenOCD reports), OpenOCD `mem_ap` target name for SWD (`auto` takes the only one), or Quartus device name / `auto` for USB-Blaster |
| **Quartus hardware** / **FTDI adapter** | Optional Quartus hardware name for USB-Blaster (e.g. `DE25-Nano [USB-1]`), or FTDI channel description or serial (e.g. `Embedded FlashPro5 A`, or `usb:...` for a libusb channel); leave empty to auto-select: a USB-Blaster when exactly one is present, an FTDI channel A when exactly one recognised adapter (FlashPro, Digilent, KV260) is; name generic FTDI adapters |
| **quartus_stp** | Optional path to `quartus_stp` / `quartus_stp.exe` for USB-Blaster when Quartus is not on `PATH` |
| **[Scan]** | hw_server: lists XSDB JTAG targets. OpenOCD: lists tap names via `jtag names`, or `mem_ap` targets with an SWD probe. Click to fill the **TAP** field instead of typing it |
| **Bitfile** | Optional path to a `.bit` file, used when **Program on connect** is checked: hw_server runs `fpga -file <bitfile>` and waits for the readiness probe before declaring "connected"; FTDI configures an AMD/Xilinx 7-series FPGA over JTAG (a `.bit` or `.bin`), or, on `main` (unreleased, not in 0.5.2), loads a Gowin GW1NR-9C's SRAM from a `.fs` (the flash is not touched; the FPGA must be alone on the JTAG chain) |
| **IR table** | Dropdown: `AMD/Xilinx 7-series` (default), `UltraScale+`, `Gowin`, `Microchip PolarFire`, `Lattice ECP5`, or `Auto from IDCODE (FTDI)`, which the FTDI backend selects by itself.  Maps to the `IR_TABLE_*` presets in [chapter 14](14_transports.md) |
| **Burst readout** | The bitstream's burst path: single chain (default), two chain (legacy USER2) or none (register window).  OpenOCD reads by burst for the PolarFire preset only; FTDI follows the detected family |
| **[Connect] / [Disconnect]** | Open or close the underlying transport |

> [!NOTE]
> **Gowin boards** connect over the **OpenOCD** backend (the FTDI/Gowin cable
> driven by an already-running `openocd`): set Backend = `openocd`, Port `6666`,
> TAP = your tap name or `auto`, IR table = **Gowin**. The ELA tab
> works immediately, and **EIO is auto-discovered and attached** on connect (see
> the EIO panel below) — no USER chain or mux offset to enter. OpenOCD only
> attaches to an already loaded image. On `main` (unreleased), a GW1NR-9C can
> also be programmed directly: Backend = FTDI, a `.fs` as **Bitfile**, and
> **Program on connect** checked loads its SRAM (the FPGA must be alone on the
> JTAG chain; see [chapter 14](14_transports.md#ftdimpssetransport)).

> [!NOTE]
> **SWD probes** need a design with `fcapz_swd_reg_iface` and OpenOCD running
> with [`fcapz_swd.cfg`](../examples/swd/fcapz_swd.cfg): set Backend =
> `OpenOCD (SWD probe)` and Port `6666`. ELA and EIO work as usual. The AXI and
> UART tabs stay disabled, since those bridges need JTAG, and the IR table and
> burst settings do not apply. Tested in simulation only; see
> [chapter 14](14_transports.md#openocdswdtransport).

When you click **Connect**:

1. The GUI builds a `XilinxHwServerTransport`, `OpenOcdTransport`,
   `OpenOcdSwdTransport`, `QuartusStpTransport` or `FtdiMpsseTransport` with the field values.
2. Calls `transport.connect()`, which spawns `xsdb`, talks to
   OpenOCD, starts `quartus_stp` or opens the FTDI channel.  The GUI
   programs the FPGA only for the `hw_server` and FTDI backends (FTDI:
   AMD/Xilinx 7-series, and on `main`, unreleased, Gowin GW1NR-9C SRAM
   from a `.fs`), when **Program on connect** is checked and a bitfile
   is set.
3. Reads the USER1 register window with `Analyzer.probe_optional()`.
   If VERSION reports the fcapz ELA core id (`'LA'`), **ELA capture**
   and the probe summary are enabled.  If not (EIO-only / AXI-only
   designs, or USER1 unused), the session still **connects**: JTAG
   stays open so you can use **EIO**, **EJTAG-AXI**, and **UART** from
   their docks on the correct BSCAN chains; ELA toolbar actions and
   capture controls stay disabled.
4. If a USER1 core manager is present, the GUI also builds the JTAG
   hierarchy view, fills the **ELA core** selector from managed ELA
   slots, and fills the **EIO Core** selector from managed EIO slots.
5. On transport or readiness failure, an error dialog pops up with the
   underlying exception — typically a `ConnectionError` from the
   readiness wait.  See [chapter 17](17_troubleshooting.md).

The connection settings are persisted across runs in
`~/.config/fpgacapzero/gui.toml` (Linux/macOS) or
`%APPDATA%/fpgacapzero/gui.toml` (Windows) so you don't have to
re-type them every launch.

### Probe summary panel

After connecting **with** an ELA on USER1, this panel shows the live
`Analyzer.probe()` output for the selected ELA core:

```
ELA core v0.5
8-bit samples · depth 1024 · 1 channel(s)
Trigger sequencer stages: 4
Features: decimation, ext trigger, timestamp (32 b)
segments 4 · probe mux width 0
```

The full `probe()` dictionary is available as JSON under the
collapsible **Raw probe JSON** section of the same dock (titled
**ELA identity** in the window).

If USER1 does not present the ELA core id, the GUI still connects
and this panel explains that ELA capture is unavailable.  Managed
topologies are shown in the JTAG hierarchy dock so you can see each
detected chain and slot.  The CLI `fcapz` tool still
uses `Analyzer.probe()`, which **raises** on a missing ELA — same
magic check as [chapter 05](05_ela_core.md) "Identity check".

### ELA capture panel

The headline panel.  Form-driven: every field is a widget that
maps directly to a `CaptureConfig` field.

When a core manager exposes multiple ELA slots, the **ELA core** selector
appears at the top of the dock.  Choosing `core 0`, `core 1`, and so on
selects that managed ELA immediately; the adjacent identity panel updates
to the selected slot.  The Arty multi-core reference exposes ELA cores 0
and 1 on USER1.

Top section — **trigger**:

| Widget | CaptureConfig field |
|---|---|
| **Pretrigger** spinner (0..depth) | `pretrigger` |
| **Posttrigger** spinner (0..depth) | `posttrigger` |
| **Trigger mode** dropdown | `trigger.mode` (`value_match` / `edge_detect` / `both`) |
| **Trigger value** + radix (default **Hex**; also Dec / Oct / Bin) | `trigger.value` (parsed in the selected base) |
| **Trigger mask** hex input | `trigger.mask` |
| **Trigger holdoff** spinner (0..65535) | `trigger_holdoff` |
| **Trigger delay** spinner (0..65535) | `trigger_delay` |
| **Decimation** spinner | `decimation` |
| **Ext-trigger mode** dropdown | `ext_trigger_mode` |
| **Run-length capture** checkbox (only on `RLE_W` cores) | `rle` |
| **Post-trigger clock limit** spinner (enabled with the run-length box; 0 = off) | `post_clocks` |

Middle section — **storage qualification**:

| Widget | CaptureConfig field |
|---|---|
| **SQ mode** dropdown (off / store-when-match / store-when-no-match) | `stor_qual_mode` |
| **SQ value / mask** hex inputs | `stor_qual_value` / `stor_qual_mask` |

**Probes** subform: a small table where you add named
sub-signals.  Each row is a `name` / `width` / `lsb` triple that
becomes a `ProbeSpec` in the `CaptureConfig`.  The probe panel
validates as you type — overlapping bit ranges turn red.

The **Load .prob** button fills the same field from a probe sidecar, so
generated LiteX maps or hand-authored non-LiteX maps can be reused without
typing the lane list each time.

**Trigger sequencer table** (collapsible section below **Advanced**):
tick **Use trigger sequencer**, then **Add stage** / **Remove stage**
to edit up to `TRIG_STAGES` rows (the status line above the section
shows the depth the bitstream reports in FEATURES[3:0]).  Each row has
the columns `cmp_a`, `cmp_b`, `combine` (A only / B only / AND / OR),
`next`, `final`, `count`, `val_a`, `mask_a`, `val_b`, `mask_b` and
becomes one `SequencerStage` in `CaptureConfig.sequence`.  The section
is disabled when the bitstream reports `TRIG_STAGES=0`.  Picking an
entry from the **Trigger preset** dropdown (recent trigger settings)
also restores its sequencer stages.

**Capture profile** (row below **Trigger preset**): a whole capture
setup saved under a name.  **Save…** asks for a name and stores
every setting of the panel (trigger, sequencer stages, pre/post-trigger,
the **Advanced** options and the probes) in `gui.toml` under
`[capture_profiles.NAME]`; picking a profile fills the panel from it
again, and **Delete** removes the selected one.  The CLI uses the same
profiles with `--capture-profile NAME` and manages them with
`fcapz capture-profile` (see
[chapter 10](10_cli_reference.md#capture-profile)).  Unlike the
trigger presets, which keep the last ten captures by themselves,
profiles stay until you delete them.  The panel has no **startup arm**
setting, so a profile saved here has it off.

A profile loads exactly or not at all: the panel refuses one it cannot
show unchanged for the connected core, with a message saying why. That
covers startup arm on (a CLI profile saved with `--startup-arm`), a
feature the core lacks (decimation, external trigger, storage
qualification, run-length capture), more sequencer stages than it has,
and values outside a field's range. Names ending in `.json` or holding
`/` or `\` are refused on **Save…**, since the CLI reads them as files.
A profile in `gui.toml` that this version cannot read is skipped (with
a warning in the log) but kept in the file. **Save…** asks before it
replaces a profile of the same name, including one of these.

Main **toolbar** (always visible): **Connect**, **Disconnect**, **Configure**, **Arm**,
**Trigger Immediate**, **Stop**, **Auto re-arm** (checkbox beside **Stop**).

ELA dock — bottom **action buttons**:

| Control | What it does |
|---|---|
| **Arm** | Same as the toolbar: normal ELA capture — `configure` from the panel, `arm`, then `capture(timeout)` on a worker thread; wait for the selected trigger, read back, show in History. |
| **Trigger Immediate** | Same as the toolbar: immediate capture — always-true compare (`mask=0` value-match, plus a one-stage sequencer when the bitstream has `TRIG_STAGES>1`) so the core triggers as soon as the pre-trigger history is ready; external-trigger gating is cleared for that run. |
| **Stop** | Ends an auto re-arm loop (cancels the worker between captures). |
| **Configure** | Writes registers from the panel only (`analyzer.configure(cfg)`), without arming. |

**Auto re-arm** (toolbar checkbox): when checked, **Arm** or **Trigger Immediate** repeats in a loop (re-configure + arm + capture each time) until **Stop** — continuous / auto re-arm behaviour for either normal or immediate trigger.

The capture itself runs on a **`QThread` worker** so the GUI
stays responsive while waiting for the trigger.  Each finished
capture adds a row to the History panel.  A failed capture opens a
warning dialog with the error message.

After **Connect**, the **Advanced** block grays out options the
bitstream does not implement: **decimation** (FEATURES bit 5),
**external trigger** (bit 6), **storage qualification** (bit 4),
and **probe mux sel** when the mux is only one slice wide.  Tooltips
on disabled widgets explain why.  The **ELA identity** dock shows
the same capability flags in prose.

**First-connect pre/post defaults**: the first time the panel reads
hardware geometry in a session (the first successful connect with an
ELA), the GUI sets
`pretrigger = min(8, segment_depth - 1)` and
`posttrigger = segment_depth - 1 - pretrigger`, replacing whatever
the spinners held, including values typed before connecting.  This
gives a usable capture window immediately without the user having to
think about buffer sizing.  The values are set under a
`QSignalBlocker` so the panel does not emit spurious change signals.
Later connects in the same session (after Disconnect and re-Connect)
leave the user's values intact.

### Capture history panel

Shows a table of every capture from this session:

| # | Time | Core | Samples | Flags |
|---|---|---|---|---|
| 1 | 14:21:54 | `ela0` | 25 | OK |
| 2 | 14:21:58 | `ela1` | 25 | OK |

Click a row to make it the **active** capture.  Ctrl/Shift-click multiple
rows to compare captures from different ELA cores.  When more than one row is
selected, **Open selected in viewer** and **Export VCD** write one merged VCD
with a scope per capture (`fcapz.ela0.*`, `fcapz.ela1.*`, ...).  The merged
timeline aligns each capture at its committed trigger sample; this makes
different ELA domains easy to compare in Surfer or GTKWave while keeping the
per-ELA signals separate.

Right-side controls:

- **[Open in viewer ▾]** — dropdown of detected viewers (GTKWave,
  Surfer, WaveTrace, Custom command).  Click to spawn the viewer
  on the captured `.vcd`.  See "Waveform viewer integration" below.
- **[Export JSON]** / **[Export CSV]** / **[Export VCD]** — write
  the active capture to a file; multi-row VCD export writes the merged VCD.
- **[Quick preview ▾]** — toggle the embedded `pyqtgraph` preview
  pane (see next section).

### Embedded waveform preview (pyqtgraph)

Below the History table is an **embedded waveform preview**
rendered with `pyqtgraph`.  It's a small widget that shows the
captured `result.samples` directly, one row per `ProbeSpec`, with:

- Shared X axis (sample index by default; switches to time in
  seconds when the capture has timestamps or run lengths)
- Mouse wheel to zoom, drag a rectangle to zoom into it

This is **not** a full waveform viewer — it's a sanity-check pane.
It exists so you can verify "did the trigger fire on the right
value?" without launching an external tool.  For deep inspection
(search, decode, save layouts) use the **Open in viewer** button
to launch GTKWave or Surfer instead.

The preview reads `lanes_from_capture()` from
[`fcapz.gui.waveform_preview`](../host/fcapz/gui/waveform_preview.py),
which slices each `ProbeSpec` out of the packed sample word
according to its `lsb` and `width`.  Step plotting is used so
adjacent identical values render as a flat line, not a sawtooth.

### EIO panel

On connect the GUI **auto-discovers and attaches** the EIO core: it probes the
known locations — core-manager slots, then each USER chain at register offsets
`0x0000` and `0x8000` — and attaches the first that reports the EIO identity
(`'IO'`). You normally do not touch the controls below; they are a manual
override.

For managed designs, the **Core** selector lists detected EIO cores as
`core 2`, `core 3`, and so on, with the selected USER chain and manager
slot shown beside it.  Choosing a core attaches it immediately and shows
the EIO identity / bus widths.  The Arty multi-core reference uses chain
**1**, slots **2** and **3**.

For standalone or shared-chain EIO designs, the panel exposes manual
**JTAG chain**, optional **Managed slot**, and a **Base** offset.  A
**shared-chain** EIO — e.g. Gowin `EIO_EN=1`, which muxes EIO onto the ELA
chain — lives at chain **1**, Base **0x8000** (discovery fills that in for you).

For each input bit, **read-only checkboxes** update from
`EioController.read_inputs()` while **Poll inputs** is checked.
A small combo box next to the checkbox sets the poll period (presets
**25–1000 ms**, default **250 ms**).  For each output bit, a **clickable
toggle** calls `EioController.set_bit()` when its state changes.

Uncheck **Poll inputs** or disconnect to stop periodic JTAG reads.

### EJTAG-AXI bridge panel

Pick the bridge's **Chain** and click **Attach AXI**.  The info line
then shows the bridge version, `addr_w`, `data_w` and `fifo_depth`
(the last one explains why long bursts get rejected).

- **Address** + **Write data** + **WSTRB** inputs with **Read**
  (`axi_read()`) and **Write** (`axi_write()`) buttons.
- **Dump address** + **Word count** + **Dump** button →
  `read_block()`, or `burst_read()` when **Burst read** is ticked.
- **Load address** + **Load file…** button → file picker → the file
  is padded to a multiple of 4 bytes, split into little-endian
  32-bit words and written with `write_block()`, or `burst_write()`
  when **Burst write** is ticked.

Every result (read value, write response, dumped words, load
summary) is appended to the **Log** box at the bottom of the panel.
Errors, including `AXIError`, open a warning dialog.

### EJTAG-UART terminal panel

Pick the bridge's **Chain** and click **Attach UART**; the info line
shows the bridge id and version.  Below it:

- A read-only text area that shows received bytes decoded as
  UTF-8 (with replacement characters for invalid sequences).
- **Poll RX** checkbox: while ticked, a 100 ms timer calls
  `uart.recv(count=0, timeout=0.05)` and appends what arrives.  A
  receive error unticks it and opens a warning dialog.
- A single-line input and a **Send** button.  **Send** transmits
  the text exactly as typed, UTF-8 encoded, with no newline added,
  and echoes `>> sent N bytes` into the text area.  Pressing Enter
  in the input does not send.

For binary data, use the CLI (`fcapz uart-send --hex` /
`--file`) instead of the GUI — the terminal panel is for
human-readable streams.

## Waveform viewer integration

The "Open in viewer" dropdown in the History panel lists every
viewer the GUI detected at startup.  Detection is automatic via
[`viewer_registry.py`](../host/fcapz/gui/viewer_registry.py),
which calls `shutil.which()` for each known viewer.

Built-in viewer classes (in
[`viewers.py`](../host/fcapz/gui/viewers.py)):

| Class | Detects | Launch |
|---|---|---|
| `GtkWaveViewer` | `gtkwave` on PATH | `gtkwave <vcd> --save <gtkw>` |
| `SurferViewer` | `surfer` on PATH | `surfer --command-file <cmd> <vcd>` (generated command file adds the signals and a trigger marker) |
| `WaveTraceViewer` | `wavetrace` on PATH | `wavetrace <vcd>` |
| `CustomCommandViewer` | user-supplied argv template like `myviewer --wave {VCD}` | substitutes `{VCD}` and the optional `{SAVE}` sidecar path |

The GUI starts the viewer as a **separate process** (a `QProcess`)
in its own window.  It tracks the processes it started and stops
them when you close `fcapz-gui`.  See [chapter 15](15_export_formats.md)
"Embedding caveat" for why most external viewers cannot be
embedded inside the Qt window.

**Windows:** When you **minimize** the main `fcapz-gui` window, the GUI also
minimizes the largest top-level window of each **external viewer process it
started** (the same association used when tiling the viewer above the GUI).
When you restore `fcapz-gui` from the taskbar, those viewer windows are
restored too.  On Linux and macOS this coupling is not implemented — the viewer
stays in whatever state you left it.

When you click **Open in viewer (GTKWave)**, the GUI also writes
an **auto-generated `.gtkw` layout file** alongside the VCD.  The
layout file tells GTKWave to:

- Open the VCD
- Show the signals from your `ProbeSpec` list in the order you
  defined them
- Group multi-bit buses
- Set radix to hex for wide buses

This means GTKWave opens with a polished view of your capture
instead of the bare signal tree.  See
[`gtkw_writer.py`](../host/fcapz/gui/gtkw_writer.py) for the
generation logic.

### Viewer reuse and automatic opening

Two checkboxes in the History panel (also under **File → Settings… →
Viewers**) control what happens after each capture; both default to
on and are saved in `gui.toml`:

- **Open viewer after capture** opens the selected viewer on every
  new capture automatically.
- **Reuse external viewer (live wave folder)** keeps one viewer
  process when possible.  Each open overwrites `capture.vcd` (and its
  layout sidecar) in a `live-wave` folder next to `gui.toml` instead
  of using a per-capture temp folder.  If the same viewer is still
  running:
  - **Surfer** is told to reload over its WCP control socket (the GUI
    launches it with `--wcp-initiate`).  If WCP is unavailable, or
    the pre-trigger position changed (so the trigger marker must
    move), Surfer is restarted instead.
  - **Other viewers on Linux/macOS** are left running and rely on
    the viewer's own file watching; reload by hand if the view does
    not refresh.
  - **Other viewers on Windows** are closed and reopened on the new
    file.

With reuse off, each open replaces the running viewer with a new
instance on that capture's own VCD.

## Settings dialog

**File → Settings...** opens a dialog with three tabs:

1. **Appearance** — UI font size and the Log dock's monospace font
   size.
2. **Viewers** — default viewer (the one selected in the History
   panel's viewer dropdown), optional executable paths for GTKWave,
   Surfer and WaveTrace (in case they are not on `PATH`), the
   **Custom argv** template, and the **Open viewer after capture** /
   **Reuse external viewer** checkboxes.
3. **Probe profiles** — named `name:width:lsb,...` probe strings you
   can reuse across sessions (also usable as `--profile` in the
   CLI).  e.g. "uart-debug" maps to a specific probe layout you use
   a lot.

There is no Connection tab: the connection fields are saved from the
connection panel each time a **Connect** succeeds.

These settings are stored in TOML at
`~/.config/fpgacapzero/gui.toml` (or `%APPDATA%/fpgacapzero/gui.toml`).
The file is human-editable; the GUI reads it on startup and writes
it when a setting changes (successful Connect, **OK** in this
dialog, toggling a viewer checkbox).  **File → Open settings
folder** opens the directory that holds it.

## Threading model

Three operations run on a **`QThread` worker**
([`worker.py`](../host/fcapz/gui/worker.py)):

- **Capture** (`CaptureWorker`): configure, arm and
  `analyzer.capture(...)`, including the auto re-arm loop.  It emits
  `progress` / `finished` with each `CaptureResult` (the main thread
  adds it to History) or `failed` with an error message (the main
  thread shows a warning dialog).
- **Connect** (`ConnectWorker`): transport setup, optional FPGA
  programming and the readiness probe.
- **Scan** (`TargetScanWorker`): the connection panel's target / TAP
  scan.

So the window stays usable while a capture waits for its trigger:
you can browse the capture history and look at old captures.

Everything else runs on the GUI thread.  AXI reads, writes, dumps
and loads run inside the button handler, and EIO input polling and
UART RX polling run from `QTimer` callbacks, so a slow JTAG round
trip in those panels briefly freezes the window until it returns.

## Layout customisation

The main window uses Qt's docking layout, so you can:

- Drag a panel out to a separate floating window
- Snap two panels side by side
- Hide panels you don't need (**Window** menu → uncheck; **Show all
  panels** brings them back)
- Switch to a built-in arrangement (**Window → Layout presets**:
  Default, Minimal, Waveform focus, Diagnostics)
- Save and restore your own layouts (**Window → Save layout as…**,
  **Load user layout**, **Delete user layout**)

The window geometry and dock arrangement are saved automatically,
together with your named layouts, in `fcapz-gui-window.ini` in the
same directory as `gui.toml`, so the next launch reopens the same
arrangement.

## Limitations

- **No embedded GTKWave / Surfer / WaveTrace**.  The embedded
  preview is `pyqtgraph` only.  See [chapter 15](15_export_formats.md)
  for why and what the embedding constraints are for each viewer.
- **One transport at a time**.  The GUI manages one shared
  transport across all panels; you cannot have two simultaneous
  JTAG sessions to two different boards from one GUI
  instance.  Workaround: launch two `fcapz-gui` processes side
  by side.

## Worked example: a debug session

1. Launch `fcapz-gui` from a terminal.
2. Build the Arty reference image first (`python examples/arty_a7/build.py`,
   see [the Arty A7 example](../examples/arty_a7/README.md)); the `.bit`
   is a build output, not checked in.  In the **Connection** panel, set
   backend = `hw_server`, port = `3121`, target = `xc7a100t`, bitfile =
   `examples/arty_a7/arty_a7_vex_top.bit`, check **Program on connect**
   (off by default; without it the GUI attaches to whatever image is
   already loaded), then click **Connect**.
   For Intel/Altera, set backend = `usb_blaster`, target = `auto`,
   set **Quartus hardware** if more than one cable is connected, and
   set **quartus_stp** if Quartus is not on PATH.
3. Wait ~3-5 seconds (FPGA programming + readiness probe).  The
   probe summary panel populates.
4. Click the **ELA capture** tab.
5. Set Pretrigger=8, Posttrigger=16, Trigger mode=value_match,
   Trigger value=`0x42` (radix defaults to hex; you can enter `42` without the prefix),
   Trigger mask=`0xFF`.
6. In the **Probes** subform, add `name=counter, width=8, lsb=0`.
7. Click **Arm** (or use the toolbar).  Watch the spinner; when the
   counter matches `0x42`, the capture appears in the History panel.
   (Use **Trigger Immediate** for a forced trigger without waiting.)
8. Click the row, then click **[Quick preview ▾]** at the bottom
   to see the embedded waveform.  You should see the 8-bit
   counter incrementing past `0x42`.
9. Click **[Open in viewer ▾] → GTKWave**.  GTKWave opens in a
   separate window with the auto-generated `.gtkw` layout — your
   `counter` signal is already added and labelled.
10. Click the **EIO** tab and choose a managed EIO from the **Core**
    selector.  On the Arty reference bitstream, `core 2` and `core 3`
    are USER1 manager slots 2 and 3; selecting one attaches it
    immediately.  Turn on **Poll inputs** to refresh the **Inputs**
    checkboxes.  EIO0 mirrors `btn[3:0]` and the slow counter nibble;
    EIO1 mirrors `{counter_130[3:0], btn[3:0]}`.  Use the
    **Outputs** checkboxes to drive `probe_out`; on Arty, EIO0 bits
    **0-3** drive the four **green** LEDs (active high). **All outputs on** /
    **All outputs off** set every `probe_out` bit to all 1s or all 0s
    in one write each (full width, not only the visible grid).
11. Click the **EJTAG-AXI** tab, type `0x40000000` into the address
    field, click **Read**.
12. Done.  Disconnect from the Connection panel when you're
    finished.

This whole flow is what the desktop GUI is for: **fast iteration
on a real board without writing a single line of host code**.

## Tests

The GUI has its own test suite using Qt's offscreen platform
(no display required):

| Test | What it covers |
|---|---|
| `tests/test_gui_settings.py` | TOML round-trip, default config path |
| `tests/test_gui_viewers.py` | Each `WaveformViewer` subclass with mocked subprocess |
| `tests/test_gui_viewer_registry.py` | Auto-detect ordering and missing-binary handling |
| `tests/test_gui_capture_panel.py` | `CapturePanel` widget construction + `CaptureConfig` round-trip |
| `tests/test_gui_connection_panel.py` | `ConnectionPanel` field binding to `ConnectionSettings` |
| `tests/test_gui_main_window.py` | `MainWindow` smoke test |
| `tests/test_gui_transport_from_settings.py` | `ConnectionSettings → Transport` factory including `IR_TABLE_US` |
| `tests/test_gtkw_writer.py` | Auto-generated `.gtkw` content matches expected layout |
| `tests/test_waveform_preview.py` | `lanes_from_capture()` slicing for named probes, X-axis selection, step plotting edges |

Run them with:

```bash
QT_QPA_PLATFORM=offscreen pytest tests/test_gui_*.py tests/test_waveform_preview.py tests/test_gtkw_writer.py
```

The repo's `tests/conftest.py` sets `QT_QPA_PLATFORM=offscreen`
automatically so you can also just run:

```bash
pytest tests/
```

and the GUI tests run alongside everything else without popping
windows.

## What's next

- [Chapter 13 — Register map](13_register_map.md): the canonical
  register map.
- [Chapter 14 — Transports](14_transports.md): how the GUI's
  IR-table dropdown maps to the named presets.
- [Chapter 15 — Export formats](15_export_formats.md): the
  auto-generated `.gtkw` layout file format.
