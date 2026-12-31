# Deep ELA integration templates

`fcapz_ela_deep` is an ELA that records every sample into a ring buffer in
external memory (DDR, HBM, a large block RAM) instead of its own block RAM.
It is the ELA's trigger engine plus an `fcapz_dcb` recorder with its own
AXI4 write master. See
[Deep capture](../../docs/05_ela_core.md#deep-capture-fcapz_ela_deep) in the
ELA chapter for how a run works.

Unlike `fcapz_ela`, the deep ELA has **no per-vendor wrapper** such as
`fcapz_ela_deep_xilinx7`. You wire it up yourself in a few lines, and these
templates show how for each kind of part. Copy the template that matches
your part into your design and edit it.

## Why there is no vendor wrapper

Every fcapz core is controlled through the same small register bus. The
JTAG, UART, SPI and AXI-Lite front ends that already exist all drive that
bus, and the deep ELA takes it directly:

![A vendor JTAG TAP with jtag_reg_iface, the Gowin TAP with jtag_reg_iface_gowin, or fcapz_axil_regbus with REJECT_DATA_READS=0 drives the deep ELA's register bus. Inside fcapz_ela_deep the ELA trigger engine answers at 0x0000 and the fcapz_dcb recorder at 0x7F00; the recorder arms the ELA and writes the samples over AXI4 into a ring in DDR, HBM or block RAM, which another AXI master reads back.](../../docs/assets/diagrams/deep-ela-integration.svg)

A wrapper per vendor and per core would multiply as cores and links are
added. Keeping the register bus as the boundary means a new link works with
every core, and a new core works with every link. The existing `fcapz_ela_*`
wrappers are unchanged.

## Templates

| File | Front end | Parts |
| --- | --- | --- |
| [`ela_deep_jtag_top.v`](ela_deep_jtag_top.v) | `jtag_tap_xilinx7` + `jtag_reg_iface` | AMD 7-series. For UltraScale(+) use `jtag_tap_xilinxus`, for Intel/Altera `jtag_tap_intel`: same ports, only the module name changes |
| [`ela_deep_ecp5_top.v`](ela_deep_ecp5_top.v) | `jtag_tap_ecp5` + `jtag_reg_iface` | Lattice ECP5. The TAP takes `tdo_next`, not `tdo` |
| [`ela_deep_gowin_top.v`](ela_deep_gowin_top.v) | `jtag_tap_gowin` + `jtag_reg_iface_gowin` | Gowin. Fabric-clocked scan logic, JTAG pins as pads |
| [`ela_deep_axil_top.v`](ela_deep_axil_top.v) | `fcapz_axil_regbus` | Any part with a CPU or other AXI master. Needs `REJECT_DATA_READS=0` |

Each template exposes the probe, the core's `trigger_out` and `armed_out`,
and the AXI4 write master.

- `trigger_out` stays low unless you set `EXT_TRIG_EN`. With it set, it
  pulses on the ELA's trigger hit, before any `TRIG_DELAY`. An ABORT can
  leave the ELA armed, so it may still pulse after the run ended; the
  recorder ignores that trigger.
- `armed_out` is the recorder's: high while a run waits for its trigger,
  including the ring fill with `TRIG_CFG[1]`, before the ELA is armed.

The core's sources are listed under
`cores.ela_deep` in [`core.json`](../../core.json), and the top-level
`files` list holds everything a template needs.

## The register bus

| Signal | Width | Meaning |
| --- | --- | --- |
| `jtag_clk` | 1 | Bus clock: the front end's clock (TCK for JTAG, the AXI clock for AXI-Lite) |
| `jtag_rst` | 1 | Bus reset, active high, in the `jtag_clk` domain. Clears only sticky error flags: settings and results survive it |
| `jtag_wr_en`, `jtag_rd_en` | 1 | One-cycle access strobes |
| `jtag_addr` | 16 | Register byte offset |
| `jtag_wdata`, `jtag_rdata` | 32 | Whole 32-bit words only |

Rules for the bus:

- The core answers a read on the next `jtag_clk` and holds the value until
  the next read. Every existing front end samples it later than that.
- Clock the core from the TAP's clock net itself (`tap_tck`, or `clk` on
  Gowin), not from the adapter's `reg_clk` output. Without flattening, yosys
  can put a second clock buffer in series and reads fail (issue 108).
- The ELA's registers sit at `0x0000`, as in any ELA. The recorder's
  registers sit at `0x7F00` + offset. Writes to the ELA's `CTRL` (`0x0004`)
  are dropped, because the recorder owns the run.

## Clocks and resets

The sample clock, the bus clock and the AXI clock may all differ. The core
handles the clock crossings. Constrain them with
`set_max_delay -datapath_only`, as for the other fcapz clock crossings.
On Gowin the bus clock is the fabric `clk`, not TCK.

- `sample_rst` stops the capture. Bursts already started finish, then the
  FIFO and the AXI side reset. The JTAG templates also reset the register
  bus from it, through `reset_sync` on TCK.
- `axi_rst` resets the AXI master at once and abandons any transaction in
  flight. Use it only when the memory side is being reset too.
- The AXI-Lite template resets the bus from `s_axi_arst`, separately from
  `sample_rst`.

Bandwidth: `SAMPLE_W` × the sample rate must stay below what the memory
port sustains, and `FIFO_DEPTH` beats must cover the longest stall. If the
FIFO fills, the run ends at once with `STATUS.overflow`; the samples
before that point are all written.

## The memory side

The AXI4 master only writes (AW, W and B channels). It needs a path to the
memory: a DDR controller, a PS high-performance port (as on the KV260), or
an interconnect. The host picks the ring's base and size at run time
(`BASE_*` and `SIZE_*`). The size must be a power of two of at least one
burst (`BURST_LEN` × `AXI_DATA_W`/8 bytes), and the base aligned to the
size; the recorder refuses an ARM with other settings (`STATUS.cfg_err`).

Give the recorder a region that nothing else writes. On a Linux system,
reserve it first, for example from a CMA heap as
[`examples/kv260_dcb/board/dcb_buffer.py`](../kv260_dcb/board/dcb_buffer.py)
does. Keep it reserved until the run is over: a run that timed out on the
host is still writing. ABORT it and wait for `STATUS.done` before you free
the memory.

To read the ring back, use any master that reaches the same memory:
`fcapz_ejtagaxi` on another JTAG chain (the KV260 design uses USER4), a CPU,
or Linux. The templates do not include a bridge. `fcapz dcb-read` and
`dcb-capture` need one (`--axi-chain`, default 4), and bridge wrappers
exist only for AMD and Intel (`fcapz_ejtagaxi_xilinx7`, `_xilinxus`,
`_intel`). ECP5 and Gowin have only two user chains and no bridge wrapper,
so there use a CPU or another master, and the register-only `dcb-*`
commands.

## Gotchas

- **AXI-Lite: `REJECT_DATA_READS` must be 0.** `fcapz_ela_axi` sets it to 1
  because its samples come out on a separate port. With 1, the adapter
  refuses every read from `0x0100` to `0xFFF3`, and the recorder's
  registers at `0x7F00` are in that range.
  `tests/test_ela_deep_templates.py` checks this.
- **One JTAG primitive per device.** On ECP5 the deep ELA's chain cannot
  share a design with any other core that has its own `JTAGG`, such as
  `fcapz_ela_ecp5`. On Xilinx and Intel, give each core its own `CHAIN`.
- **Host discovery.** `fcapz discover` and `fcapz probe` show the deep
  ELA as an ordinary ELA. Use the `dcb-*` commands with `--deep-ela`, or
  `DeepCapture` from Python, to run captures. The plain ELA capture
  commands do not work: its ARM is dropped and it has no samples to read.
- **One controller at a time.** If two front ends must drive one core,
  the bus needs an arbiter and a clock crossing. The templates have one
  front end each.

## Parts not covered yet

- **PolarFire: not supported yet.** `fcapz_dcb` relies on register
  power-up values (`fcapz_dcb.v`, the handshake flops), and Libero ignores
  those on PolarFire. Its TAP (`jtag_tap_polarfire`) also needs the IR
  parameters and the JTAG pads.
- **Efinix:** `jtag_tap_efinix` takes the `user_*` signals of the
  device's JTAG block as ports from the top level. Wire it like
  `ela_deep_jtag_top.v`. There is no template and no test yet.
- **UART and SPI links:** `fcapz_uart_tap` gives TAP signals, so it needs
  `jtag_reg_iface`, and `fcapz_spi_reg_iface` drives the register bus
  directly. Neither is tested with the deep ELA.
- **VHDL:** `rtl/vhdl/core/fcapz_ela_deep.vhd` is the VHDL twin, with the
  same generics and ports. The templates here are Verilog only.
- **`fcapz_debug_multi`:** the deep ELA cannot be a slot in the core
  manager yet.

A standalone `fcapz_dcb` (no ELA) uses the same front ends, with its
registers at `0x0000`. Tie `seq_bump` low and leave the other hook outputs
open.

## Status

- All four templates elaborate in Icarus Verilog from `core.json`'s files,
  with simulation stubs for `BSCANE2` and `JTAGG`. Only the 7-series TAP is
  elaborated; the UltraScale and Intel TAPs are not swapped in.
- The AXI-Lite template is simulated. A CPU-side read reaches the ELA's
  `VERSION` ("LA"), `COMPARE_CAPS` bit 24 and the recorder's `VERSION`
  ("DC"), and a recorder register write reads back.
- The JTAG glue is the same as in
  [`examples/kv260_dcb/kv260_ela_deep_ps_top.v`](../kv260_dcb/kv260_ela_deep_ps_top.v),
  which is hardware-tested on the KV260 (UltraScale+, PS DDR). One
  difference: the template resets the register bus from `sample_rst`, as
  the vendor ELA wrappers do, where the KV260 design ties that reset off.
- No template has been through vendor synthesis or run on hardware.
