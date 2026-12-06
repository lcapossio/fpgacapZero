# 13 — Host–FPGA register ABI

> [!NOTE]
> The canonical [Host–FPGA Register ABI](specs/register_map.md)
> defines the core register tables and bridge command formats.

## What this document calls a “register map” (and “address map”)

The **register map** defines the byte offsets, 32-bit values and field
encodings that each core exposes on its decoded register interface.
Offsets such as `0x0004` are relative to the selected core.

The [transport](14_transports.md) defines how requests reach that interface.
JTAG and the UART TAP bridge use the same ELA register map. A direct SPI
adapter or AXI slave could use it too by driving the decoded register
interface. The EJTAG-AXI and EJTAG-UART bridges have their own scan
commands. An EJTAG-AXI command's address targets the downstream AXI bus.

## Why this chapter is a stub

Maintaining a register map in two places (a chapter and a spec) is
how documentation rots.  The spec at
[`specs/register_map.md`](specs/register_map.md) is the **single
source of truth** and is updated whenever the RTL changes; this
chapter is a navigation aid that points you at it.

That file begins with an **Index** of sections and subsections (HTML
fragment IDs so links work reliably on GitHub) and places **↑ Top**
after each major section for quick return to the title.

## What's in `specs/register_map.md`

The canonical spec covers the core register maps and bridge commands.

- **ELA core**
  - Identity / version registers (`VERSION` at `0x0000` with the
    `LA` core_id magic)
  - Control / status / trigger / pre-post-trigger registers
  - Storage qualification registers
  - Per-stage trigger sequencer registers (`SEQ_BASE = 0x0040`)
  - Channel mux / probe mux registers (`CHAN_SEL` `0x00A0`, `NUM_CHAN`
    `0x00A4`, `PROBE_SEL` `0x00AC`, `PROBE_MUX_W` `0x00D0`)
  - Decimation, external trigger, segmented memory and timestamp-width
    registers (`0x00B0`–`0x00C8`)
  - Run-length capture (`RLE_CTRL` `0x00A8`, `RLE_W` `0x00CC`)
  - **`TRIG_DELAY` at `0x00D4`** (added in v0.3.0)
  - Wide trigger, `DATA_OFFSET`, `CAPTURE_GEN` and continuous-capture
    (`STREAM_*`) registers
  - `FEATURES` and `COMPARE_CAPS` capability words
  - Sample data window and optional burst readout
- **EIO core**
  - `VERSION` at `0x0000` with the `IO` core_id magic
  - `IN_W` / `OUT_W` parameter registers
  - Input / output register banks
- **Core manager and AXI monitor** with slot selection, reset and
  identification registers
- **EJTAG-AXI bridge** (USER4 by default)
  - 72-bit DR shift format with all command codes; commands are queued
    and responses drained asynchronously
  - Config registers (`VERSION` with `JX` core_id, `FEATURES` with
    the `FIFO_DEPTH-1` AXI4 awlen encoding)
  - Status bits and error response codes
- **EJTAG-UART bridge** (its own USER chain; conflicts with AXI only
  when both are assigned the same chain)
  - 32-bit DR per scan (commands `NOP` … `RESET`); not a word-addressed
    map like ELA/EIO
  - **CONFIG** byte addresses `0x0`–`0xF`: `VERSION` (`JU` core_id),
    `FEATURES` (parity + TX/RX FIFO depth parameters), `BAUD_DIV`
  - Shift-out status / `tx_free` / pipelined RX and CONFIG behaviour

## Quick reference: where features live

| Feature | Where to look in the spec |
|---|---|
| **ELA VERSION encoding** (major / minor / `LA` core_id) | [ELA core — address map](specs/register_map.md#regmap-ela-user1) → row at `0x0000`; [VERSION](specs/register_map.md#regmap-version) |
| **Trigger sequencer per-stage layout** | [SEQ_STAGE_N_CFG encoding](specs/register_map.md#regmap-seq-cfg) |
| **Storage qualification mode bits** | [ELA core — address map](specs/register_map.md#regmap-ela-user1) → row at `0x0030` |
| **Channel, probe mux, decimation, external trigger, segment registers** | [ELA core — address map](specs/register_map.md#regmap-ela-user1) → rows `0x00A0`–`0x00D0` |
| **TRIG_DELAY** | [ELA core — address map](specs/register_map.md#regmap-ela-user1) → row at `0x00D4` |
| **FEATURES bitfield layout** | [FEATURES](specs/register_map.md#regmap-features) |
| **EIO VERSION encoding** (`IO` core_id) | [EIO address map](specs/register_map.md#regmap-eio-addr) → row at `0x0000` |
| **EJTAG-AXI 72-bit DR encoding** | [EJTAG-AXI Bridge DR Format](specs/register_map.md#regmap-ejtag-axi) |
| **EJTAG-AXI FIFO_DEPTH register encoding** | [Config registers (CMD_CONFIG)](specs/register_map.md#regmap-ejtag-axi-config) → `FEATURES` row |
| **EJTAG-UART DR + CONFIG map** | [EJTAG-UART bridge — 32-bit DR](specs/register_map.md#regmap-ejtag-uart) |

## When you actually need this

You need the spec when you are:

1. **Writing a non-Python host driver** (Tcl, Rust, C, ...) that
   bypasses `Analyzer` / `EioController` / `EjtagAxiController`
   / `EjtagUartController` and uses the core registers or bridge commands
   directly.
2. **Adding a new feature to a core** and need to find a free
   register address that doesn't collide.
3. **Debugging a wire trace** captured with a JTAG analyzer and
   trying to figure out what each scan was doing.
4. **Implementing a new transport** that maps host operations to the core
   interface. [Chapter 14](14_transports.md) describes the existing bindings.

For everything else — using fcapz from Python, the CLI, the RPC
server, the GUI — the host stack already speaks the protocol for
you.  You should not need to read the spec to **use** fcapz.

## Where the spec lives in git

[`docs/specs/register_map.md`](specs/register_map.md) — committed,
versioned, the single source of truth.

It's part of the user-facing tree (`docs/`) so it ships with every
release and shows up cleanly on GitHub.  If you find a discrepancy
between the spec and the actual RTL behavior, **file a bug against
the spec** — the spec is the contract.

## What's next

- [`specs/register_map.md`](specs/register_map.md) — go read it
- [Chapter 14 — Transports](14_transports.md): the
  `Transport` ABC and implementing a new backend
- [`specs/transport_api.md`](specs/transport_api.md): the
  Transport ABC contract
