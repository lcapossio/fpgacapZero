# fpgacapZero User Manual

This is the canonical user manual for **fpgacapZero**, the open-source,
vendor-agnostic FPGA debug suite.  It assumes you are a junior FPGA
developer who is comfortable with Vivado, basic SystemVerilog, and the
JTAG / AXI4 concepts you have already met in any introductory FPGA
course — but does **not** assume you have used fpgacapZero before.

The manual is split into focused chapters so each topic stays
reviewable on its own.  Read them in order the first time, then come
back to individual chapters as you need them.

> [!TIP]
> This manual is in addition to the project README, which is
> a short overview and quick tour.  When in doubt the manual is more
> accurate; it is updated with every release.

---

## Chapters

| # | Chapter | When to read |
|---|---------|--------------|
| 01 | [Overview](01_overview.md) | Start here. What fpgacapZero is, the five cores, the vendor matrix, and how the pieces fit together. |
| 02 | [Installation](02_install.md) | Install the Python package, the optional GUI extras, and the JTAG transport prerequisites (OpenOCD, Vivado hw_server, or Quartus USB-Blaster). |
| 03 | [First capture in 10 minutes](03_first_capture.md) | A guided end-to-end walkthrough on the Arty A7-100T reference design: build the bitstream, capture first from the web interface, then repeat/export from the CLI. |
| 04 | [RTL integration](04_rtl_integration.md) | How to instantiate fcapz cores in your own design. The vendor wrappers, every parameter explained, and the role of `fcapz_version.vh`. |
| 05 | [ELA core](05_ela_core.md) | The Embedded Logic Analyzer in depth: trigger sequencer, comparator modes, storage qualification, decimation, external trigger, timestamps, segmented memory, runtime probe mux, and the new `trigger_delay`. |
| 06 | [EIO core](06_eio_core.md) | The Embedded I/O core: read fabric signals, drive fabric signals, clock domains, host API. |
| 07 | [EJTAG-AXI bridge](07_ejtag_axi_bridge.md) | The JTAG-to-AXI4 master bridge: architecture, FIFO_DEPTH guard rails, single vs auto-increment vs burst transfers, and the AXI4 subset supported. |
| 08 | [EJTAG-UART bridge](08_ejtag_uart_bridge.md) | The JTAG-to-UART bridge: TX/RX async FIFOs, baud rate selection, host stream API, and the dropped-byte fix (BUG-002). |
| 09 | [Python API](09_python_api.md) | Complete reference for the `fcapz` Python package: `Analyzer`, `EioController`, `EjtagAxiController`, `EjtagUartController`, transports, events module, with worked examples. |
| 10 | [CLI reference](10_cli_reference.md) | Every `fcapz` subcommand, every flag, with copy-pasteable examples. |
| 11 | [JSON-RPC server](11_rpc_server.md) | Driving fpgacapZero from another language or process: the line-delimited JSON-RPC protocol, full schema, and all commands. |
| 12 | [Desktop GUI (`fcapz-gui`)](12_gui.md) | Not actively maintained; prefer the web interface (chapter 18). The PySide6 GUI: panels, settings, the embedded `pyqtgraph` preview, viewer integration with GTKWave / Surfer / WaveTrace, the auto-generated `.gtkw` layout, and the headless install path. |
| 13 | [Register map](13_register_map.md) | The full register map for all four cores. Stub chapter that links straight to the canonical reference at [`specs/register_map.md`](specs/register_map.md). |
| 14 | [Transports](14_transports.md) | OpenOCD, AMD/Xilinx hw_server, Quartus USB-Blaster, direct FTDI (D2XX or libusb, multi-device chains), the serial TAP bridge, the named AMD/Xilinx `IR_TABLE_*` presets, the readiness wait, and how to add a new transport backend. |
| 15 | [Export formats](15_export_formats.md) | JSON, CSV, VCD; what each format contains; the auto-generated `.gtkw` waveform-viewer layout file; integration with GTKWave / Surfer / WaveTrace. |
| 16 | [Versioning and release](16_versioning_and_release.md) | How the project version flows from the `VERSION` file through `tools/sync_version.py` into the RTL `fcapz_version.vh`, the per-core `core_id` magic registers, and the procedure for cutting a new release. |
| 17 | [Troubleshooting](17_troubleshooting.md) | Common errors, what they mean, and how to fix them. |
| 18 | [Web interface (`fcapz-web`)](18_web_interface.md) | The browser front-end: install and run, local vs. network access with a bearer token, the dockable panel layout, the embedded Surfer viewer, and the shared JSON-RPC API with its web-only limits (the web UI never programs the FPGA; on `main`, unreleased, the server also refuses the `program`, `quartus_stp` and `probe_file` fields). |
| 19 | [AXI monitor](19_axi_monitor.md) | Capture and trigger on an AXI4-Lite interface over JTAG — a portable, vendor-agnostic AXI bus monitor. Passive tap over the ELA, named AXI fields, and a decode layer for triggering on transaction events (handshakes, error responses). |
| 20 | [MCP server](20_mcp_server.md) | Agent-facing MCP server (`fcapz-mcp`) over stdio or bearer-token HTTP: the ELA/EIO/AXI/UART tools, capture paging and search, AXI transaction decode, resources, safety flags, backend fields, and large-capture handling. |
| 21 | [Broker](21_broker.md) | Opt-in per-user broker (`fcapz --broker`, `FCAPZ_BROKER=1`) so several programs share one board: one job per core in arrival order, `CoreBusy` instead of interference, cancellation of a crashed client's jobs, reconnects as new image generations, and `fcapz broker status|stop`. |

## Reference specs

The chapters above link into a small set of canonical reference
documents in [`specs/`](specs/).  These are the ground truth — when a
chapter and a spec disagree, the spec wins, and the chapter is wrong
and should be corrected.

| Spec | Purpose |
|------|---------|
| [`specs/architecture.md`](specs/architecture.md) | Block diagram, parameter list, resource usage, clock domains. |
| [`specs/register_map.md`](specs/register_map.md) | Full register map for ELA, EIO, EJTAG-AXI, EJTAG-UART. Opens with an **Index** (anchor links); each major section ends with **↑ Top**. |
| [`specs/transport_api.md`](specs/transport_api.md) | The `Transport` ABC contract — required to implement when adding a new backend. |
| [`specs/python_api.md`](specs/python_api.md) | Every public `fcapz` name with its signature and docstring, generated from the code by `tools/gen_docs.py`. |
| [`specs/waveform_schema.md`](specs/waveform_schema.md) | JSON / CSV / VCD export formats, field-by-field. |
| [`specs/axi_slave_attach.md`](specs/axi_slave_attach.md) | AXI ELA and EIO wrappers, split sample readback and DMA, Arty A7 examples, host and firmware access, and advisory ownership. |
| [`specs/axi_monitor.md`](specs/axi_monitor.md) | **Partly implemented** (AXI4-Lite, see chapter 19). Design plan for `fcapz_axi_mon` — a portable, vendor-agnostic passive AXI monitor built as an AXI front-end over the ELA capture/trigger engine. |

## Conventions used in this manual

- **`fcapz`** (lowercase) is the command-line tool, the importable
  Python package, and the prefix on every RTL identifier.
- **`fpgacapZero`** (mixed case) is the project name and the GitHub
  repository name.
- Code blocks tagged ```bash``` are shell commands; ```python``` are
  Python snippets; ```verilog``` are RTL.
- File paths in the running text use `code formatting`. When a file
  path appears as a clickable link it always points at the file in
  this repository (a relative path; in the HTML build, the file's
  page on GitHub).
- "**HIGH / MEDIUM / LOW**" priority labels reflect maintainer triage
  and may evolve between releases.
- "**BREAKING**" is used to flag a change that requires user action
  on upgrade. Every BREAKING change has a migration recipe in
  [`../CHANGELOG.md`](../CHANGELOG.md).

## What's not in this manual

- Hardware bring-up for vendor wrappers beyond the validated boards:
  AMD/Xilinx 7-series (Arty A7, Arty S7-25), Zynq UltraScale+ MPSoC
  (Kria KV260), Kintex UltraScale (KU035, on a proprietary board),
  Intel / Altera (DE25-Nano, DE0-Nano), Gowin (BRS-100), PolarFire
  (Discovery Kit) and the
  serial TAP bridge on an Efinix Trion (Forgix). The shared core RTL is
  covered by simulation, and the remaining vendor wrappers are
  lint-elaborated, but ECP5 and standalone UltraScale+ board-level smoke
  tests are still future work. See the
  [vendor support matrix](01_overview.md#vendor-support-matrix) for
  validation levels.
- Internal design discussions for features that have shipped. Those
  live in git history and the merged PRs; this manual describes the
  *current* behavior, not the design rationale.

## Reading the manual as HTML

The same Markdown builds into a searchable HTML site with
[MkDocs](https://www.mkdocs.org/) and the Material theme.  From the
repository root:

```bash
pip install -e ".[docs]"
mkdocs serve            # live preview on http://127.0.0.1:8000
mkdocs build --strict   # static site in site/
```

CI runs the strict build on every pull request, so a broken link or
anchor anywhere in the manual fails the check.

Both renderings come from the same Markdown, so the manual uses only
what GitHub renders too: GitHub alerts (`> [!NOTE]`) and `mermaid`
diagrams are styled in both, and site-only syntax fails the build.
Chapter 10's option tables and the
[Python API reference](specs/python_api.md) are generated from the code
by `tools/gen_docs.py`; edit the CLI help or the docstrings and rerun it,
never the generated text.

## Project resources

- **README**: [`../README.md`](../README.md) — top-level overview and
  quick tour.
- **CHANGELOG**: [`../CHANGELOG.md`](../CHANGELOG.md) — every release
  with breaking changes called out.
- **CONTRIBUTING**: [`../CONTRIBUTING.md`](../CONTRIBUTING.md) — how
  to contribute, especially around testing and OpenOCD validation
  for new vendor boards.
- **License**: Apache-2.0, see [`../LICENSE`](../LICENSE).
