# 04 — RTL integration

> [!NOTE]
> **Goal**: by the end of this chapter you can drop fcapz cores into
> your own design.  You will know which wrapper to instantiate, what
> every parameter does, how `fcapz_version.vh` fits in, and how to
> tie the cores into your existing fabric clock domain.

## The wrappers vs the cores

Choose a wrapper based on how your host or SoC will access the core.

| Flavor | Files | Use when |
|---|---|---|
| **Vendor wrapper** | `rtl/fcapz_*_xilinx7.v`, `_xilinxus.v`, `_ecp5.v`, `_intel.v`, `_gowin.v`, `_polarfire.v`, `_efinix.v` (not every core exists for every vendor; Efinix has the ELA, the core-manager hub and the AXI monitor) | **Almost always.** Single instantiation, bundles the TAP primitive + register interface + core internally.  No JTAG knowledge required. |
| **AXI wrapper** | `fcapz_ela_axi`, `fcapz_eio_axil` (Verilog and VHDL) | For memory-mapped ELA and EIO control on an AXI bus. The ELA also exposes a read-only AXI4 sample port and completion interrupt. See the [AXI attachment guide](specs/axi_slave_attach.md). |
| **Vendor-agnostic core** | `rtl/fcapz_ela.v`, `fcapz_ela_tiny.v`, `fcapz_eio.v`, `fcapz_ejtagaxi.v`, `fcapz_ejtaguart.v` | For custom integration. `fcapz_ejtagaxi` and `fcapz_ejtaguart` take TAP signals directly. `fcapz_ela`, `fcapz_ela_tiny` and `fcapz_eio` expose [decoded register ports](specs/register_map.md#regmap-decoded-ports). [`jtag_reg_iface`](../rtl/jtag_reg_iface.v) handles the 49-bit control scan, with [`jtag_burst_read`](../rtl/jtag_burst_read.v) for optional ELA burst scans on another chain. [`jtag_pipe_iface`](../rtl/jtag_pipe_iface.v) handles both on one chain. [The SPI register adapter](#using-an-spi-register-bus) and [the UDP register adapter](#using-an-ethernet-link) also connect to the decoded register ports. |

This chapter focuses on the vendor wrappers. The portable cores are
documented in chapters 05–08 alongside the features they expose.

## Picking the right wrapper for your FPGA

| Vendor / family | Wrapper suffix |
|---|---|
| AMD/Xilinx Artix-7, Kintex-7, Virtex-7, Spartan-7, Zynq-7000 | `_xilinx7` |
| AMD/Xilinx Kintex / Virtex UltraScale | `_xilinxus` |
| AMD/Xilinx Zynq UltraScale+ MPSoC | `_xilinxus` |
| AMD/Xilinx Artix / Kintex / Virtex UltraScale+ (standalone) | `_xilinxus` |
| Lattice ECP5 | `_ecp5` |
| Intel / Altera (Cyclone, Arria, Stratix, Agilex) | `_intel` |
| Gowin GW1N / GW2A | `_gowin` |
| Microchip PolarFire / PolarFire SoC | `_polarfire` |
| Microchip SmartFusion2 / IGLOO2 | `_polarfire` |
| Efinix Trion / Titanium | `_efinix` |
| Any FPGA without fabric JTAG | `fcapz_ela_uart` (UART TAP bridge, see [chapter 14](14_transports.md)) |
| Any FPGA without fabric JTAG, smallest build | `fcapz_ela_tiny_uart` (see [The tiny ELA](#the-tiny-ela-fcapz_ela_tiny) below) |
| Any of the above, smallest ELA | `fcapz_ela_tiny_<suffix>` (see [Tiny vendor wrappers](#tiny-vendor-wrappers) below) |
| AMD/Xilinx Versal (XCVM/VC/VP/VE/VH) | **none** (not supported: Versal uses a different TAP primitive) |

Which boards each wrapper has been validated on is in the
[vendor support matrix](01_overview.md#vendor-support-matrix).  If your
vendor isn't on the list, see [chapter 14](14_transports.md) "Adding a new
transport / vendor wrapper" for the porting guide.

### Validation Levels

The ELA core is shared across vendors, so the behavioral simulation suite
exercises the same feature gates used by every wrapper. `python sim/run_sim.py`
includes the ELA configuration matrix for small/scalable builds:
`DUAL_COMPARE=0`, `USER1_DATA_EN=0`, disabled feature registers, and
`REL_COMPARE=1` with `INPUT_PIPE=1`.

Wrapper coverage is currently lighter than core coverage. The lint target
elaborates the vendor wrappers and catches parameter/port drift, while the
Arty A7 hardware test validates the AMD/Xilinx 7-series reference bitstream and
the BRS-100 smoke/stress path validates the Gowin wrapper. The DE25-Nano
test validates the Intel wrapper, and the PolarFire SoC Discovery Kit test
validates the PolarFire wrapper. The Kria KV260 test
([`examples/kv260`](../examples/kv260/)) validates Zynq UltraScale+ MPSoC: the
`_xilinxus` JTAG-UART and AXI bridge, and the `_xilinx7` multi-core manager
(4-stage sequencer, storage qualification, relational compares) and AXI
monitor, all on `xck26` over hw_server's `-register` mode. Two contributed
board examples on `main` (unreleased) add ELA/EIO results: the Arty S7-25
([`examples/arty_s7`](../examples/arty_s7/)) for the `_xilinx7` wrapper over
`hw_server`, and the DE0-Nano ([`examples/de0_nano`](../examples/de0_nano/))
for the `_intel` wrapper over Quartus II 13.1 and the onboard USB-Blaster;
their READMEs record the reported runs. For the
remaining families (ECP5, standalone UltraScale / UltraScale+) see the
[vendor support matrix](01_overview.md#vendor-support-matrix); a family with
no board result there is RTL-implemented and lint-clean only.

> [!NOTE]
> **Why the UltraScale wrapper is a "thin shim"**: AMD's BSCANE2
> primitive is byte-identical between 7-series, UltraScale, and
> UltraScale+.  The `_xilinxus` files are 33-88 LOC each and
> instantiate the corresponding `_xilinx7` module verbatim.  This
> means any future fix to the 7-series wrapper auto-applies to the
> UltraScale path.  Your `set_property top` and Vivado source-file
> list still get a clean per-vendor entry point.

## Probe-layout verification

The Vivado post-synthesis insertion flow stamps each analyzer and its `.prob` file
from the same packed probe mapping. The CLI and RPC host check stamped maps before
configuring a capture. A zero or mismatched hardware stamp stops capture unless
explicitly allowed (`--allow-probe-layout-mismatch` on the CLI). Legacy maps
continue to work without a layout check.

A custom build can run `tools/gen_fcapz_build_id.py --probe-file MAP --output-probes MAP`
on the map it uses to wire the analyzer. The tool prints the ID as a decimal number.
Where the ID goes depends on what you instantiate:

- **`fcapz_ela` or `fcapz_ela_uart` (Verilog), or a VHDL vendor ELA wrapper
  (`fcapz_ela_xilinx7`, `fcapz_ela_intel`, ...):** set the `BUILD_ID` parameter
  or generic. Set it per analyzer when an image has more
  than one probe layout.
- **A managed hub (`fcapz_debug_multi*`):** set `ELA_BUILD_IDS`, with slot 0 in
  bits 31:0. The hub sets every slot's `BUILD_ID` from it, so it ignores
  `FCAPZ_BUILD_ID` even with one ELA.
- **A Verilog vendor ELA wrapper (`fcapz_ela_xilinx7`, `fcapz_ela_intel`, ...):**
  these have no `BUILD_ID` parameter. Use the define below; the `fcapz_ela`
  inside takes its default from it. For several layouts, use a managed hub, or a
  wrapper of your own that passes `BUILD_ID` through. The Verilog AXI wrapper
  (`fcapz_ela_axi`) is the same; the VHDL one keeps the ID at 0.

A Verilog build with one layout can define `FCAPZ_BUILD_ID` on the command line,
with the printed number as it is: `read_verilog -DFCAPZ_BUILD_ID=<id>` in Yosys,
`-DFCAPZ_BUILD_ID=<id>` for iverilog. A sized hex literal such as
`-DFCAPZ_BUILD_ID=32'hDEADBEEF` also works (quote the `'` for your shell).
`rtl/fcapz_build_id.vh` sets it to 0 only when it is not already defined, and
`fcapz_ela` and `fcapz_ela_uart` take their `BUILD_ID` default from it. The
define has to reach every file that includes the header. In Yosys, a `-D` on
one `read_verilog` does not carry to the next, and `fcapz_ela_uart` passes its
own default down to `fcapz_ela`. Read `fcapz_ela.v` and `fcapz_ela_uart.v` with
the same define, most simply in one `read_verilog` for all the sources.

The tool can also write that header with the ID in it (`--header DIR/fcapz_build_id.vh`).
That copy only counts if the compiler finds it before the one in `rtl/`. iverilog
searches the `-I` directories in order, so `-I DIR` ahead of `-I rtl` works.
Yosys looks in the including file's own directory first, which is `rtl/`: it
reads the unstamped copy, and the ID stays 0 with no warning. With Yosys, use
the define, or the parameter where the module has one.

## The version header (`fcapz_version.vh`)

Every version-bearing Verilog core (`fcapz_ela.v`, `fcapz_eio.v`,
`fcapz_ejtagaxi.v`, `fcapz_ejtaguart.v`, `fcapz_axi_mon.v` and
`fcapz_core_manager.v`) starts with:

```verilog
`include "fcapz_version.vh"
```

The wrappers and helper modules do not include it themselves, but the
cores they instantiate do, so the build still needs it (see below).  The
VHDL sources use the generated
package [`rtl/vhdl/pkg/fcapz_pkg.vhd`](../rtl/vhdl/pkg/fcapz_pkg.vhd) instead.

This is an **auto-generated** Verilog header at
[`../rtl/fcapz_version.vh`](../rtl/fcapz_version.vh).  It exposes
the project version and per-core ASCII identifiers as `\`define`s:

```verilog
`define FCAPZ_VERSION_MAJOR   8'h00
`define FCAPZ_VERSION_MINOR   8'h05
`define FCAPZ_VERSION_PATCH   8'h02
`define FCAPZ_VERSION_STRING  "0.5.2"
`define FCAPZ_ELA_CORE_ID     16'h4C41   // "LA" — Logic Analyzer
`define FCAPZ_EIO_CORE_ID     16'h494F   // "IO" — Embedded I/O
`define FCAPZ_ELA_VERSION_REG {`FCAPZ_VERSION_MAJOR, `FCAPZ_VERSION_MINOR, `FCAPZ_ELA_CORE_ID}
`define FCAPZ_EIO_VERSION_REG {`FCAPZ_VERSION_MAJOR, `FCAPZ_VERSION_MINOR, `FCAPZ_EIO_CORE_ID}
```

The header is **regenerated** from the canonical
[`../VERSION`](../VERSION) file by
[`../tools/sync_version.py`](../tools/sync_version.py).  When you
bump the version you edit `VERSION` and re-run the script; the
header, the Python `fcapz.__version__`, the RTL `VERSION` registers,
and the ELA testbench all stay in lockstep automatically.  CI fails
the build if the header has drifted from `VERSION`.  See
[chapter 16](16_versioning_and_release.md) for the full story.

**Your build flow must make the header visible** to the RTL; don't
rely on the tool finding it on its own.  In Vivado, add `rtl/fcapz_version.vh` to the project with the other
sources, set its file type to "Verilog Header" and mark it
`is_global_include = true` so every source file sees it; the reference
[`build_arty_vex.tcl`](../examples/arty_a7/build_arty_vex.tcl) does exactly
this.  For iverilog, pass `-I rtl`.  `fcapz_ela.v` and `fcapz_ela_uart.v`
also include `rtl/fcapz_build_id.vh`, which supplies the default probe-layout
ID (see [Probe-layout verification](#probe-layout-verification)); add it to
the project as a Verilog header too.  See
[Forgetting to add `fcapz_version.vh`](#forgetting-to-add-fcapz_versionvh-in-your-build-flow)
for the error you get otherwise.

## Minimal instantiation: ELA only

The smallest useful `fcapz_ela` design — capture an 8-bit bus into a
1024-sample buffer, no advanced features.  For a smaller, cut-down core, see
[the tiny ELA](#the-tiny-ela-fcapz_ela_tiny):

```verilog
fcapz_ela_xilinx7 #(
    .SAMPLE_W (8),
    .DEPTH    (1024)
) u_ela (
    .sample_clk  (clk_100mhz),
    .sample_rst  (rst),
    .probe_in    (my_8bit_signal),
    // External trigger ports — tie off if not used
    .trigger_in  (1'b0),
    .trigger_out ()
);
```

That's it.  No TAP primitive instantiation, no JTAG plumbing, no
register file declarations.  The wrapper takes care of:

- Instantiating one or two `BSCANE2` primitives. The default uses USER1
  for both control and fast burst readback; `SINGLE_CHAIN_BURST=0`
  enables the legacy separate DATA_CHAIN burst path.
- Instantiating `jtag_reg_iface` (the 49-bit DR register protocol) or
  `jtag_pipe_iface` (mixed 49-bit register / 256-bit burst packets)
- Instantiating `jtag_burst_read` for legacy two-chain burst builds
- Instantiating `fcapz_ela` (the actual capture core)
- Wiring everything together

The wrapper does not pull in its submodules by itself.  For this example,
add these files from `rtl/` to your Vivado project (the paths are relative
to the repository root):

```tcl
add_files [list \
    rtl/fcapz_version.vh \
    rtl/fcapz_build_id.vh \
    rtl/fcapz_ela_xilinx7.v \
    rtl/jtag_tap/jtag_tap_xilinx7.v \
    rtl/reset_sync.v \
    rtl/jtag_pipe_iface.v \
    rtl/jtag_reg_iface.v \
    rtl/jtag_burst_read.v \
    rtl/fcapz_regbus_mux.v \
    rtl/fcapz_eio.v \
    rtl/fcapz_ela.v \
    rtl/trig_compare.v \
    rtl/dpram.v \
]
set_property file_type "Verilog Header" [get_files rtl/fcapz_version.vh]
set_property is_global_include true     [get_files rtl/fcapz_version.vh]
set_property file_type "Verilog Header" [get_files rtl/fcapz_build_id.vh]
```

`jtag_reg_iface`, `jtag_burst_read`, `fcapz_regbus_mux` and `fcapz_eio` are
only instantiated for `SINGLE_CHAIN_BURST=0` or `EIO_EN=1`; keeping them in the
list lets you change those parameters without editing the file list, and the
unused ones cost nothing.  `fcapz_ela_xilinxus` needs the same list plus
`fcapz_ela_xilinxus.v`.  The LiteX helper's `ela_rtl_sources()` returns a
superset of this list (it adds the `fcapz_debug_multi_*` hub files) for each
vendor.

Resource usage: ~912 slice LUTs + 0.5 BRAM on xc7a100t (Vivado 2025.2
synthesis) for an 8b x 1024 single-comparator, single-chain fast-readout
configuration.  Simple USER1 register-readout builds are ~596 LUTs.  See
[`specs/architecture.md`](specs/architecture.md) for the full table —
sequencer, storage qualification, width/depth scaling, and the
`arty_a7_top` reference build.

## Using an SPI register bus

The SPI register adapter connects an SPI host to a fpgacapZero register bus.
Use [Verilog](../rtl/fcapz_spi_reg_iface.v) or
[VHDL-2008](../rtl/vhdl/core/fcapz_spi_reg_iface.vhd). Your FPGA
top level drives the MISO pad through a tri-state output buffer, with
`spi_miso` as data and `spi_miso_oe` as active-high output enable. The host
needs a [driver for the SPI register frames](14_transports.md#direct-spi-register-access).

Use mode 0, MSB first, and one access per CS assertion. The address and data
bytes are big-endian. `CMD_READ` and `CMD_WRITE` must differ. In VHDL, set
them as integer byte values from 0 to 255.

| Operation | SPI request | Register timing |
| --- | --- | --- |
| Read (`CMD_READ` defaults to `0x00`) | Opcode, 2 address bytes, 1 dummy byte, then 4 byte times for the reply | `reg_rd_en` is sampled on the first rising edge of the dummy byte. `reg_rdata` must meet setup at its last rising edge, seven SCK periods later. |
| Write (`CMD_WRITE` defaults to `0x80`) | Opcode, 2 address bytes, 4 data bytes, then 1 padding byte | The first rising edge of the padding byte commits the write. Raising CS before that edge discards the incomplete write. |

The target uses SCK as `reg_clk`. It must tolerate pauses and rising edges
with CS high. Keep CS high at startup and between frames for the adapter's
asynchronous-reset minimum pulse width. Allow reset recovery from CS falling
to the first SCK edge. Before raising CS, meet the target's hold time after
the last sampled edge, including when sending only the first padding bit of
a write.

During a reply, MISO and its enable update on falling edges. The SCK low
pulse must cover output, board, and host setup delays. Raising CS releases MISO
even when SCK is stopped. Deselecting after a register strobe leaves that
access in effect. Extra clocks beyond the first eight bytes are ignored, as
are unknown opcodes.

### Wiring the target core

Use the following connections for a bare ELA, EIO, or
[`fcapz_debug_multi_core`](../rtl/fcapz_debug_multi_core.v). The
`jtag_*` port names identify the decoded bus. The target samples the
enables on rising edges of SCK. Clock it from the same net that drives
`spi_sck`, and leave the adapter's `reg_clk` output open: in an unflattened
build, a yosys flow that inserts clock buffers puts a second one in series on
a target clocked from `reg_clk`, and register accesses can then fail.

| SPI adapter | Target |
| --- | --- |
| the `spi_sck` net | `jtag_clk` |
| `reg_wr_en` | `jtag_wr_en` |
| `reg_rd_en` | `jtag_rd_en` on ELA and the managed core. Leave this adapter output open on EIO. |
| `reg_addr`, `reg_wdata` | `jtag_addr`, `jtag_wdata` |
| `reg_rdata` | `jtag_rdata` from the target |

Supply a separate target reset so register state survives CS transitions.
For a standalone ELA, derive `jtag_rst` from its `sample_rst` with
[`reset_sync`](../rtl/reset_sync.v) clocked by SCK. For EIO,
synchronize the design reset to SCK the same way. Reset release
requires SCK edges. Supply startup clocks with CS high after releasing the
reset source, or allow the address and opcode clocks to release the reset
before the first register strobe.

For a standalone ELA, keep `USER1_DATA_EN=1` and tie `burst_rd_active`
and `burst_rd_addr` low to read samples through the DATA window. For a
managed design, set `BURST_EN=0`, keep `USER1_DATA_EN=1` for each ELA,
and leave `HEADER_EN` and `TLR_RESET_EN` at zero. Tie `burst_rd_active`,
`burst_rd_addr`, and `tlr` low. Use [`fcapz_hub_reset`](../rtl/fcapz_hub_reset.v)
with `tck` on the SCK net, the OR of the ELA sample resets on `any_sample_rst`,
and the design's power-on reset on `hub_por` where required by the FPGA.
Connect its `por_rst` and `proto_rst` to `jtag_rst` and `proto_rst`
on the managed core. Each ELA still takes its own sample clock and reset.
A manager reset command advances with SCK, so its reset request remains
asserted if SCK stops immediately after the write commit edge.

### Clock and I/O constraints

Route SCK through a clock-capable input and the FPGA clock network. Use
`create_clock` at the fastest supported SCK rate with a waveform that
accounts for the shortest high and low pulses. Constrain MOSI and MISO with
`set_input_delay` and `set_output_delay` using the host and board delays.
Mode 0 samples MOSI on the rising edge, launches MISO on the falling edge,
and samples MISO at the next rising edge. Check both the internal
rising-to-falling paths and the external falling-to-rising path, including
MISO output enable when sharing the bus. Check the CS pulse width, setup,
hold, and reset recovery on the board. For an independent ELA sample clock,
apply the design's CDC constraints between the sample and register domains.
Use asynchronous clock groups where the crossing design allows a blanket
exception and preserve any path-specific delay bounds on bundled CDC data.

The [Arty A7 SPI test](../examples/arty_a7/spi/README.md) is a complete
managed design with these constraints for one host.
The [SPI testbench](../tb/fcapz_spi_reg_iface_tb.sv) includes standalone
and managed-core wiring examples. Run the SPI regression with
`python sim/run_sim.py --skip-lint fcapz_spi_reg_iface`.
Run the shared cocotb protocol test against both languages with
`python sim/run_cocotb.py --hdl both fcapz_spi_reg_iface fcapz_spi_reg_iface_custom`.

## Using an Ethernet link

The UDP register adapter connects a host on the network to a fpgacapZero
register bus. It comes in two modules, each in Verilog and VHDL
(`rtl/vhdl/core/`, VHDL-2008, same names, generics and ports):

- [`fcapz_udp_reg_iface`](../rtl/fcapz_udp_reg_iface.v) takes the UDP
  payload of each received datagram, runs the register requests in it and
  builds the replies. It owns the sessions, the reply cache that keeps a
  retried write from running twice, and the window of requests in flight.
- [`fcapz_udp_tx_frame`](../rtl/fcapz_udp_tx_frame.v) wraps each reply in
  Ethernet, IPv4 and UDP headers, as an 8-bit AXI-Stream frame for your MAC.

Neither module includes a MAC or an IPv4/UDP receive parser. Your design
provides them, and feeds the adapter the payload bytes with the sender's
MAC, IP and port. The [Arty A7 Ethernet example](../examples/arty_a7/eth/README.md)
uses [emacZero](https://github.com/lcapossio/emacZero) for both, plus its
ARP and ping responders.

Connect the adapter's register bus to a bare ELA, EIO or
[`fcapz_debug_multi_core`](../rtl/fcapz_debug_multi_core.v) as in the
[SPI wiring table](#wiring-the-target-core), but drive the target's `jtag_clk`
from the adapter's clock: the adapter has no `reg_clk` output, and runs on one
free-running clock. Each core's own crossings handle its sample clock, so keep
their constraints. Set `RD_WAIT` to 2, or to 3 for an ELA built
with `SEAM_RD_PIPE=1`, which wide ELAs on a fast clock need. `WINDOW` (1, 2,
4 or 8, default 4) sets how many requests a host keeps in flight. Each one
costs 2 KiB of block RAM. `PACKED_EN=1` (the default) adds `READ_PACKED`,
which sends only the bytes each sample uses; `STREAM_EN=1` adds `STREAM_READ`,
one request for a whole window (2 KiB more block RAM), and `BATCH_EN=1`
adds `BATCH`, several register accesses in one request (the request queue
moves to block RAM). The
[UDP register link spec](specs/udp_register_link.md#udp-rtl) lists every
parameter and port, and the resources they cost.

The link has no authentication: anyone who can send it packets can read and
write every register behind it. Use it on a direct cable or an isolated
network.

On the host, connect with `fcapz --udp HOST[:PORT]` or `UdpRegisterTransport`
([chapter 14](14_transports.md#direct-udp-register-access)). Run the adapter's
regression with `python sim/run_sim.py --skip-lint fcapz_udp_reg_iface`, and
the same vectors on both languages with
`python sim/run_cocotb.py --hdl both fcapz_udp_reg_iface fcapz_udp_tx_frame`.

## LiteX integration

LiteX designs can instantiate the same JTAG-accessible ELA wrapper through
the optional Python helper in `fcapz.litex`.  Install LiteX in your SoC
environment, then add the module to your design:

```python
from migen import ClockSignal, ResetSignal
from fcapz.litex import FcapzELA

soc.submodules.ela = FcapzELA(
    platform,
    vendor="xilinx7",
    sample_clk=ClockSignal("sys"),
    sample_rst=ResetSignal("sys"),
    probes={
        "bus_we": bus.we,
        "bus_adr": bus.adr,
        "bus_dat_w": bus.dat_w,
        "fsm_state": fsm_state,
    },
    depth=1024,
)

soc.ela.write_probe_file("build/ela.prob", sample_clock_hz=int(sys_clk_freq))
```

`probes` are packed with normal Migen `Cat` ordering: the first named signal
occupies the low bits of `probe_in`, and `FcapzELA.probe_fields` records each
field's name, width, and bit offset for capture metadata.  The helper also
adds the required RTL files to the LiteX platform, including the generated
`fcapz_version.vh` header and the selected vendor TAP wrapper.

The generated `.prob` sidecar can be passed directly to the host:

```bash
fcapz capture --probe-file build/ela.prob --format vcd --out capture.vcd
```

This first integration path keeps capture control on the existing JTAG
transport.  It does not consume LiteX CSRs or Wishbone address space.  Use
the normal `fcapz` CLI, GUI, or Python API against the programmed bitstream.
The high-level `FcapzELA` wrapper currently targets the AMD/Xilinx 7-series and
UltraScale-style ELA wrappers; lower-level source manifests for the other RTL
wrappers are available through `ela_rtl_sources()` for custom integration.

## Without RTL changes: insertion after synthesis (Vivado)

For AMD 7-series and UltraScale(+) designs built in Vivado, the cores can be
added to the synthesized netlist instead of the RTL, as for Vivado's own
ILA.  Mark the nets to capture with `mark_debug`, synthesize as usual, then
run `fcapz::insert` between synthesis and `opt_design`, in the non-project
flow:

```verilog
(* mark_debug = "true" *) reg [7:0]  count;
(* mark_debug = "true" *) reg [15:0] lfsr;
```

```tcl
source tools/fcapz_insert_vivado.tcl
fcapz::insert -in post_synth.dcp -out instrumented.dcp -rtl rtl \
    -prob design.prob
# the instrumented design is left open: opt_design, place_design, ...
```

![Mark ELA probe nets in RTL, synthesize to a checkpoint, and run fcapz::insert before implementation. The hub connects one JTAG USER chain to a core manager, ELA slots grouped by inferred clock, and optional EIO. The host uses the bitstream and probe map to capture over JTAG.](assets/diagrams/post-synthesis-insertion.svg)

The script opens checkpoints and synthesizes the debug block in an
in-memory project of its own, closing whatever design or project is open.
Run it in a Vivado Tcl session of its own, or between the steps of a
non-project script as the demos do.  It refuses to run with a project on
disk open, as in the GUI or in a run's hook script (`STEPS.OPT_DESIGN.TCL.PRE`):
in a project flow, write the synthesized checkpoint and run the insertion
and implementation from a non-project script.

It adds one [`fcapz_debug_multi`](#adding-more-cores-in-the-same-design)
block on one USER chain: an ELA per sample clock, and an optional EIO,
behind the core manager.  The sample clock of a net is the clock of the
flip-flop that drives it; each clock gets its own ELA, named after its
clock net.  ELA *n* is the core manager's slot *n* (`fcapz --ela-instance n`),
and the EIO is the slot after the last ELA (`fcapz eio-read --instance N`).

| Option | Meaning |
| --- | --- |
| `-prob <file>` | Probe map. One ELA writes `<file>`; several write `<root>_ela<n>.prob`. Also writes `<root>.insert.json`, the manifest: each ELA's instance, clock, depth and probes, and the EIO's bits. |
| `-depth <n>`, `-depths {ela n ...}` | Samples per ELA (1024), for all or per ELA. |
| `-group {{name {globs} ?clock?} ...}` | A list of groups: nets whose names match a group's globs form an ELA of their own, named `name`; its clock is inferred or given. One group is still a list of one: `-group {{fast {count*} clk}}`. The globs are Tcl `string match` patterns, where `[...]` is a character set: `count[*]` does not match `count[3]`; write `count\[*\]` or `count*`. |
| `-clock <net>` | Sample every ungrouped net on this clock, in one ELA. |
| `-default_clock <net>` | The clock of nets not driven by a flip-flop (a LUT, a RAM, a DSP). |
| `-clock_hz <hz>` or `{ela hz ...}` | The sample rate written to the `.prob`; by default taken from the timing clock on the net. |
| `-eio_in {nets}` | Nets the EIO reads, in any clock (synchronized inside). |
| `-eio_out {nets}` | Nets the EIO drives. Each net's own driver is cut off, so give it a placeholder: a register that holds a constant, kept with `dont_touch`. A net tied straight to a constant is refused, since Vivado shares constants between nets. EIO outputs change in the JTAG clock; synchronize them where the design uses them. |
| `-trigger_in {ela net ...}` | A design net into an ELA's external trigger. The ELA samples it as a level in its own clock: a pulse must last more than two of its cycles. |
| `-trigger_out {ela net ...}` | An ELA's trigger pulse (one sample clock) onto a design net, timed in that clock. |
| `-armed_out {ela net ...}` | An ELA's armed level onto a design net, timed in the ELA's clock. A net takes one output: naming it in two of `-eio_out`, `-trigger_out` and `-armed_out` is refused. |
| `-cross_trigger {dst src ...}` | ELA `src`'s trigger starts ELA `dst`, between any two clocks: a toggle crosses, and the destination turns it back into one pulse per trigger. |
| `-chain` | The USER chain, 1 to 4, 1 by default. It must be free. |
| `-tck_mhz` | The TCK constraint, 10 MHz by default. Set it to the speed your cable runs at. |
| `-cell`, `-part` | The instance name (`u_fcapz`), the part. |

An option that names an ELA takes its name (its group, or its clock net) or
its instance number.  The host captures as from any other build, with the
`.prob` for the ELA's signal names:

```bash
fcapz --ela-instance 1 capture --probe-file design_ela1.prob --format vcd --out slow.vcd
```

Constraints: the BSCANE2 TCK gets a clock of `-tck_mhz`, and every path
between it and a sample clock gets `set_max_delay -datapath_only` of one
period of the faster clock, which keeps the ELAs' multi-bit settings and
readback bundles timed.  The EIO's nets, the `-trigger_in` nets and the
cross-trigger toggles enter a synchronizer, or are levels that change under
host control, and get `set_false_path`.  So do the paths into a probe
from clocks other than its ELA's, as happens with `-clock`,
`-default_clock` or a group's clock: the ELA samples such a probe
asynchronously, and the script warns, naming the nets.  Paths from the
ELA's own clocks stay timed.  `-trigger_out` and `-armed_out`
leave in the ELA's sample clock and stay timed: a net in another clock must
be synchronized by the design.  Sample clocks must be constrained, or the
script warns that their crossings are not timed.

A `set_clock_groups -asynchronous` in the design's constraints takes
precedence over these bounds.  Name both sides with `-group`, never one:
`-group [get_clocks sys_clk]` alone makes `sys_clk` asynchronous to every
other clock, the TCK clock the script adds included, and leaves the
debug block's settings and readback crossings with no bound.  The script
stops when it finds such a group covering a TCK crossing.

Limits:

- AMD 7-series and UltraScale(+) only.
- The USER chain must be free: the script stops if a BSCANE2 in the netlist
  uses it, or if the checkpoint holds Vivado debug cores whose hub will
  take it at `opt_design`.  An ILA instantiated as IP in the RTL is not
  detected.
- At most 256 probe bits per ELA; split a wider clock's nets with `-group`.
- One EIO, and no burst-chain options. ELAs with the largest sample width
  and depth read out through the core manager's single-chain burst; a
  smaller one (such as the 512-sample ELA in the demos) reads through the
  register window, which is slower.

Demos, each with a `build.tcl` and a `capture.py` that checks every
inserted core:
[`examples/arty_a7_insert`](https://github.com/lcapossio/fpgacapZero/tree/main/examples/arty_a7_insert)
(Artix-7, two clocks from an MMCM; hardware-checked) and
[`examples/kv260_insert`](https://github.com/lcapossio/fpgacapZero/tree/main/examples/kv260_insert)
(Zynq UltraScale+, the PS clock and a divided copy; hardware-checked).

## Adding more cores in the same design

The reference Arty A7 design ([`arty_a7_vex_top.v`](../examples/arty_a7/arty_a7_vex_top.v))
uses one USER1 debug manager, an AXI monitor on USER2 and the EJTAG-AXI bridge
on USER4.  The ELAs sample at 150 and 130 MHz; the whole AXI fabric runs on a
separate 100 MHz clock.  Trimmed to the wiring:

```verilog
// 1. Managed USER1 debug chain: ELA0, ELA1, EIO0, EIO1.
fcapz_debug_multi_xilinx7 #(
    .NUM_ELAS(2),
    .EIO_EN(1),
    .NUM_EIOS(2),
    .SAMPLE_W(8),
    .DEPTH(1024),
    .EIO_IN_W(8),
    .EIO_OUT_W(8)
) u_debug (
    .ela_sample_clk({clk_130mhz, clk_150mhz}),
    .ela_sample_rst({rst_130mhz, rst_150mhz}),
    .ela_probe_in({counter_130 ^ 8'hA5, counter_150}),
    .ela_trigger_in(2'b00),
    .ela_trigger_out(),
    .ela_armed_out(),
    .eio_probe_in({eio1_in, eio0_in}),
    .eio_probe_out({eio1_out, eio0_out})
);

// 2. AXI monitor on USER2, tapping the AXI4-Lite signals of the shared AXI4 bus
fcapz_axi_mon_xilinx7 #(
    .ADDR_W     (32),
    .DATA_W     (32),
    .DEPTH      (256),
    .CTRL_CHAIN (2)
) u_axi_mon (
    .ACLK    (clk_100mhz),
    .ARESETN (~rst_100mhz),
    // ... AW/W/B/AR/R signals of the bus being observed ...
);

// 3. EJTAG-AXI bridge on USER4
fcapz_ejtagaxi_xilinx7 #(
    .ADDR_W     (32),
    .DATA_W     (32),
    .FIFO_DEPTH (16)
) u_axi (
    .axi_clk      (clk_100mhz),
    .axi_rst      (rst_100mhz),
    // ... 30 AXI signals connected to your AXI slave or interconnect ...
);
```

The checked-in [Arty top](../examples/arty_a7/arty_a7_vex_top.v) enables more
ELA options (`DECIM_EN`, `EXT_TRIG_EN`, `TIMESTAMP_W`, `NUM_SEGMENTS`) and
ties `trigger_in` to an EIO-controlled fabric signal for hardware tests.
In that reference top:

- `probe_out[4]` is a manual external-trigger bit
- `probe_out[5]` requests an early one-shot trigger 2 sample clocks
  after the ELA enters `ARMED`
- `probe_out[6]` requests a late trigger source beginning 8 sample
  clocks after the ELA enters `ARMED`

That deterministic trigger-test plumbing is specific to the Arty
reference design, not a requirement of the generic wrappers.

Each core uses a different USER chain so they don't collide.  The
default chain assignments are:

| Core | Default chain | Default IR (7-series) |
|---|---|---|
| ELA control + default burst data | USER1 | `0x02` |
| ELA legacy burst data (`SINGLE_CHAIN_BURST=0`) | USER2 | `0x03` |
| EIO | USER3 | `0x22` |
| EJTAG-AXI / EJTAG-UART | USER4 | `0x23` |
| AXI monitor (control + burst) | USER1 | `0x02` |

The AXI monitor's default collides with the ELA's, which is why the Arty
reference sets its `CTRL_CHAIN` to 2 (USER2).

If you need different chains (e.g. you have another debug core
already on USER1), every wrapper has `CHAIN` parameters you can
override at instantiation:

```verilog
fcapz_ela_xilinx7 #(
    .SAMPLE_W   (8),
    .DEPTH      (1024),
    .CTRL_CHAIN (2)      // ELA control + single-chain burst on USER2
) u_ela (
    ...
);
```

Then point the host at that chain: `fcapz --chain 2 capture ...` on the CLI,
or `Analyzer(transport, chain=2)` from Python.  The `ir_table` does not need
to change: it maps every USER chain number to its IR opcode, so the
[preset](14_transports.md#ir-table-presets) for your part already covers
USER1..USER4.  hw_server's named-register mode (`use_register_ir=True`)
ignores `ir_table` altogether and selects `user<N>` directly.

Moving the legacy two-chain burst (`SINGLE_CHAIN_BURST=0`) is more limited:
`XilinxHwServerTransport` always issues those bursts on USER2, so keep
`DATA_CHAIN=2` for hw_server.  `OpenOcdTransport` and the TAP-bridge
transports take a `burst_data_chain=` argument for a different chain.  See
[chapter 14](14_transports.md).

## ELA wrapper parameter reference

```verilog
module fcapz_ela_xilinx7 #(
    parameter SAMPLE_W     = 8,      // probe width per channel
    parameter DEPTH        = 1024,   // sample buffer depth
    parameter TRIG_STAGES  = 1,      // 1=simple, 2..4=sequencer
    parameter STOR_QUAL    = 0,      // storage qualification 0/1
    parameter INPUT_PIPE   = 0,      // input register stages 0..N
    parameter NUM_CHANNELS = 1,      // number of probe channels for the channel mux
    parameter DECIM_EN     = 0,      // sample decimation 0/1
    parameter EXT_TRIG_EN  = 0,      // external trigger I/O 0/1
    parameter TIMESTAMP_W  = 0,      // 0=off, 32 or 48
    parameter NUM_SEGMENTS = 1,      // number of memory segments
    parameter PROBE_MUX_W  = 0,      // total bus width for runtime probe mux (0=off)
    parameter STARTUP_ARM  = 0,      // 1=come up armed after reset/configuration
    parameter DEFAULT_TRIG_EXT = 0,  // reset/default external trigger mode
    parameter BURST_W      = 256,    // burst DR width (don't change)
    parameter BURST_EN     = 1,      // 0=omit legacy DATA_CHAIN burst path
    parameter SINGLE_CHAIN_BURST = 1, // 1=fast burst readout on CTRL_CHAIN
    parameter CTRL_CHAIN   = 1,      // BSCANE2 USER chain for control
    parameter DATA_CHAIN   = 2,      // BSCANE2 USER chain for burst data
    parameter REL_COMPARE  = 0,      // 1=enable <, >, <=, >= trigger modes
    parameter DUAL_COMPARE = 1,      // 0=A-only compare, 1=enable comparator B
    parameter USER1_DATA_EN = 1,     // 0=disable slow USER1 DATA window readback
    parameter RLE_W        = 0       // 0=off, 1..16=run-length capture count width
) ( ... );
```

| Parameter | Type | Range | Effect |
|---|---|---|---|
| `SAMPLE_W` | int | 1..256 | Width of each probe sample.  Costs FFs proportionally; default 8 is small. |
| `DEPTH` | int | 16..16M, **power of 2** | Buffer depth.  Stored in dual-port BRAM; ~512 LUTs at depth=1024.  Larger means more BRAM. |
| `TRIG_STAGES` | int | 1..4 | Number of trigger sequencer stages.  `1` = single-stage simple trigger; `2..4` = multi-stage state machine.  Each extra stage adds sequencer state and comparator configuration. |
| `STOR_QUAL` | bit | 0/1 | Storage qualification: filter which samples get stored based on a comparator.  +21 LUTs.  Up to ~10× effective depth on sparse signals. |
| `INPUT_PIPE` | int | 0..N | Pipeline registers between `probe_in` and the comparators.  Use this if your fabric has tight timing on the probe path; each stage adds 1 cycle of latency.  With `INPUT_PIPE>=1`, the ELA also registers the BRAM write command and internally enables a one-cycle `COMPARE_PIPE`, so wide relational compares do not sit on the capture-control critical path. With `EXT_TRIG_EN=1`, `INPUT_PIPE=0` is built as `1` so `trigger_in` (2-FF synchronized) lines up with the probe. |
| `NUM_CHANNELS` | int | 1..256 | Channel mux: lets one ELA observe `N` separate buses, one selected at arm time.  Probe input width becomes `SAMPLE_W * NUM_CHANNELS` bits. |
| `DECIM_EN` | bit | 0/1 | Enables the `--decimation` runtime option.  +24-bit divider.  Free if disabled. |
| `EXT_TRIG_EN` | bit | 0/1 | Enables `trigger_in` / `trigger_out` ports.  Free if disabled. |
| `TIMESTAMP_W` | int | 0, 32, 48 | Per-sample timestamp counter width.  `0` = off (no timestamps in capture results); `32` or `48` enable a parallel timestamp BRAM the same depth as the sample BRAM.  +1 BRAM.  The wrapper propagates `TIMESTAMP_W` into the burst read engine so it knows how many timestamps fit per 256-bit scan and can serve timestamp bursts when `BURST_PTR[31]=1`. |
| `RLE_W` | int | 0, 1..16 | Run-length capture: a parallel count RAM (`DEPTH x RLE_W`) lets one buffer entry hold a sample and how many clocks it repeated, up to `2^RLE_W`. `0` (default) builds none of it. With timestamps, `RLE_W` must not exceed `TIMESTAMP_W`; the counts share the timestamp burst lane. The post-trigger clock limit adds about 5 x `min(32, clog2(DEPTH+1) + RLE_W)` flip-flops, plus 3 x `NUM_SEGMENTS` x `clog2(DEPTH+1)` with segments. See [Run-length capture](05_ela_core.md#run-length-capture). |
| `NUM_SEGMENTS` | int | 1..16, **power of 2 dividing DEPTH** | Splits the buffer into N segments and auto-rearms after each segment fills.  Useful for capturing multiple trigger events in one run. |
| `PROBE_MUX_W` | int | 0 or N×SAMPLE_W | Runtime probe mux: connect a wide bus and runtime-select a SAMPLE_W slice via the `PROBE_SEL` register.  `0` disables the feature. |
| `STARTUP_ARM` | bit | 0/1 | Power-up default for the `STARTUP_ARM` register. When `1`, the core leaves reset already armed, which is handy for captures that need to begin immediately after configuration. |
| `DEFAULT_TRIG_EXT` | int | 0..3 | Power-up/reset default for `TRIG_EXT`. Useful with `STARTUP_ARM=1` when you want the bitstream to come up armed but wait for an external trigger condition instead of immediately matching the default internal comparator. |
| `REL_COMPARE` | bit | 0/1 | Enables relational trigger modes `<`, `>`, `<=`, and `>=`. Default `0` keeps the comparator path smaller and faster; EQ/NEQ/rising/falling/changed remain available. For high-frequency `REL_COMPARE=1` builds, use `INPUT_PIPE>=1`; that automatically registers compare hits for timing at the cost of one additional sample-clock decision latency. |
| `DUAL_COMPARE` | bit | 0/1 | Enables comparator B plus B-only/AND/OR trigger combinations. Default `1` preserves the full trigger sequencer. Set `0` for a smaller single-comparator ELA build; the host reports `has_dual_compare=False` and rejects B-combine sequences. |
| `USER1_DATA_EN` | bit | 0/1 | Enables the slow USER1 `DATA`/timestamp readback window. Default `1` preserves compatibility and supports fallback reads. Set `0` in minimal AMD/Xilinx builds that rely on fast burst readout to remove the sample-clock USER1 data CDC and part of the readback mux. Such a core can only be read by burst: when a capture would need the window (no burst on the transport, `--no-burst`, or a manager slot the transport's burst cannot reach), the host raises `DataWindowError` rather than returning the zeros the core answers. |
| `WIDE_TRIG` | bit | 0/1 | Not a parameter of the ELA vendor wrappers or the `fcapz_debug_multi_*` hubs: only the bare `fcapz_ela` core (default `0`) and the AXI monitor (`fcapz_axi_mon` and its vendor wrappers, default `1`) expose it. Makes comparator A's value/mask programmable across the full `SAMPLE_W` via the `WIDE_SEL`/`WIDE_DATA` indexed-word window, instead of only the low 32 bits (upper bits masked to 0). Default `0` keeps the register path minimal and is bit-identical to prior builds. Set `1` on wide-sample cores (e.g. the AXI monitor) that need to trigger on fields above bit 31; `COMPARE_CAPS` bit 18 advertises it. Only meaningful when `SAMPLE_W > 32`. |
| `READBACK_RAM` | bit | 0/1 | Not a parameter of the ELA vendor wrappers: the bare `fcapz_ela` core and the `fcapz_debug_multi` / `fcapz_debug_multi_core` hubs take it (default `1`), and the Efinix wrappers set it to `0`. With the sequencer (`TRIG_STAGES > 1`) and `SAMPLE_W < 32`, the comparator value/mask registers keep their readback-only upper bits (the bits above `SAMPLE_W`, which no comparator uses) in one small inferred memory instead of flip-flops: on a 4-stage 8-bit build about 450 fewer FFs on Artix-7 and 460 fewer FFs and 740 fewer LUT4s on ECP5. Reads return the same values either way. Set `0` on a family without asynchronous-read LUT RAM (iCE40, Efinix), where the memory turns back into flip-flops plus a read mux and costs more than it saves. |
| `BURST_W` | int | 256 | Burst DR width.  Don't change unless you know exactly what you're doing. |
| `BURST_EN` | bit | 0/1 | AMD/Xilinx and PolarFire wrapper option to instantiate the legacy DATA_CHAIN (PolarFire: `IR_USER2`) burst read engine when `SINGLE_CHAIN_BURST=0`. Default `1` keeps that compatibility path available only when selected. |
| `SINGLE_CHAIN_BURST` | bit | 0/1 | AMD/Xilinx and PolarFire wrapper option to keep fast 256-bit burst readout on `CTRL_CHAIN` (PolarFire: `IR_USER1`) instead of using a second USER chain. Default `1`: one USER chain carries both 49-bit register packets and 256-bit data packets. Set `0` only for legacy two-chain builds, and construct the host transport with `single_chain_burst=False`. |
| `CTRL_CHAIN` | int | 1..4 | BSCANE2 USER chain for the control register interface. |
| `DATA_CHAIN` | int | 1..4 | BSCANE2 USER chain for the burst data readback. |
| `IR_USER1` / `IR_USER2` | 8-bit | `0x10..0x7F` | PolarFire wrappers only, in place of `CTRL_CHAIN` / `DATA_CHAIN`: the `UJTAG` IR opcodes of the two chains. Default `0x20` / `0x21`, clear of the PolarFire SoC MSS debug module at `0x10` / `0x11`. |
| `EIO_EN` | bit | 0/1 | When `1`, the ELA wrapper also instantiates an EIO core and muxes it onto `CTRL_CHAIN` via an address decoder — ELA registers live at `0x0000..0x7FFF`, EIO registers at `0x8000..0xFFFF`.  Lets you use both cores on a single USER chain when you want to conserve BSCAN primitives or share a chain for deployment reasons.  A standalone `fcapz_eio_xilinx7` / `_xilinxus` can still sit on a different, unused USER chain, but not on `CTRL_CHAIN`. |
| `NUM_EIOS` | int | 0..N | `fcapz_debug_multi_*` wrappers only. Number of managed EIO slots after the ELA slots. Defaults to `EIO_EN` for one-EIO compatibility; `NUM_ELAS=0` with `NUM_EIOS>0` builds an EIO-only hub. |
| `EIO_IN_W` | int | 1..N | EIO input bus width when `EIO_EN=1`. |
| `EIO_OUT_W` | int | 1..N | EIO output bus width when `EIO_EN=1`. |

**Migration note:** older AMD/Xilinx bitstreams may have been built with
`SINGLE_CHAIN_BURST=0`, where 256-bit burst scans live on `DATA_CHAIN`.
The current host default expects single-chain burst on `CTRL_CHAIN`. If a
legacy bitstream's capture fails with a burst error that names
`--two-chain-burst`, use that CLI option or construct
`XilinxHwServerTransport(single_chain_burst=False)`. A build with neither
burst path (`SINGLE_CHAIN_BURST=0`, `BURST_EN=0`) is opened with
`--no-burst` (`burst=False`) and read through the register window.

**Startup defaults:** on a flow that keeps register initial values, the core
needs no reset before use: it powers up in its reset state, except the trigger
sequencer's value and mask tables (see the
[register map](specs/register_map.md)). `STARTUP_ARM` and `DEFAULT_TRIG_EXT` rely on the FPGA
and synthesis flow preserving register initial values at configuration time
(for example, AMD/Xilinx GSR/INIT behavior). If a target family or flow does not
guarantee those initial values, configure the registers from the host after
programming instead of relying on power-up auto-arm behavior. Libero on
PolarFire is such a flow: it ignores register initial values, so give the
design a real power-on reset (`PF_INIT_MONITOR`'s `FABRIC_POR_N`, or
`CORERESET_PF`) for the sample resets, and drive the PolarFire hub's
`hub_por` from it; without `hub_por` the hub's registers (`MGR_OWNER`, the
burst owner) can power up with garbage. The manager's epochs stay correct
either way: their bit 0 is the reset level, not a count.

The default config is intentionally small and single-chain, while still
keeping compatibility features such as comparator B and USER1 fallback
readout enabled. The reference Arty A7 design builds its two ELAs through
the debug manager with these overrides (both slots share them):

```verilog
fcapz_debug_multi_xilinx7 #(
    .NUM_ELAS         (2),
    .EIO_EN           (1),
    .NUM_EIOS         (2),
    .SAMPLE_W         (8),
    .DEPTH            (1024),
    .INPUT_PIPE       (1),
    .DECIM_EN         (1),
    .EXT_TRIG_EN      (1),
    .TIMESTAMP_W      (32),
    .NUM_SEGMENTS     (4),
    .STARTUP_ARM      (1),
    .DEFAULT_TRIG_EXT (2),
    .EIO_IN_W         (8),
    .EIO_OUT_W        (8)
) u_debug ( ... );
```

Everything else stays at the defaults: `TRIG_STAGES=1`, `STOR_QUAL=0`,
`REL_COMPARE=0`, `DUAL_COMPARE=1`, `USER1_DATA_EN=1`, `NUM_CHANNELS=1`,
`PROBE_MUX_W=0`, and no run-length capture.  This is the configuration the
Arty hardware integration tests exercise; the sequencer, storage
qualification and relational compares are covered by the KV260 test
instead.  See [chapter 05](05_ela_core.md) for what each feature actually
does at runtime.

### Combining ELA + EIO on a single USER chain (`EIO_EN=1`)

Two cases to use this mode:

1. **Resource-constrained parts** with only one spare USER chain (ECP5
   designs with heavy logic, small Lattice / Gowin parts, etc.).
2. **Zynq UltraScale+ MPSoC (xck26 / xczu*) without named-register
   IR mode.**  Through xsdb, raw hex IR opcodes reach only USER1 on
   these parts (USER2..USER4 alias to USER1 or put the TAP in BYPASS).
   The hw_server transport's named-register mode
   (`use_register_ir=True`, which a tap named `xck…` / `xczu…`
   selects automatically in the CLI, GUI, RPC server and MCP server) reaches all four USER chains, so a standalone
   `fcapz_eio_xilinxus` works there — see [chapter 14 "Zynq UltraScale+
   MPSoC — how the JTAG chain works with xsdb"](14_transports.md#zynq-ultrascale-mpsoc--how-the-jtag-chain-works-with-xsdb).
   Only when you drive the PL TAP without that mode, set `EIO_EN=1` on
   the ELA wrapper, drop the standalone `fcapz_eio_xilinxus` instance
   from your top level, and EIO will ride along on USER1.

The wrapper adds a
[`fcapz_regbus_mux`](../rtl/fcapz_regbus_mux.v) on the USER1 49-bit
register bus that splits the 16-bit address space:

| Host-side address | Routed to |
|---|---|
| `0x0000..0x7FFF` | ELA control (VERSION, CTRL, trigger regs, …) |
| `0x8000..0xFFFF` | EIO (bit 15 stripped, EIO sees `0x0000..0x7FFF`) |

```verilog
fcapz_ela_xilinxus #(
    .SAMPLE_W(32), .DEPTH(2048), .NUM_CHANNELS(2),
    .TIMESTAMP_W(32),
    .EIO_EN(1), .EIO_IN_W(1), .EIO_OUT_W(1)
) u_ela (
    .sample_clk   (sys_clk),
    .sample_rst   (~aresetn),
    .probe_in     (ela_channels),
    .trigger_in   (1'b0),
    .trigger_out  (),
    .eio_probe_in (1'b0),
    .eio_probe_out(cam_power)     // e.g. camera power-enable GPIO
);
```

Host-side, pass `base_addr=0x8000` when constructing the EIO
controller so every register access gets bit 15 OR'd in:

```python
from fcapz import EioController
eio = EioController(transport, chain=1, base_addr=0x8000)
eio.connect()    # reads VERSION at host address 0x8000 → mux routes to EIO 0x0000
eio.write_outputs(0x1)
```

**Limits:**
- With the default `SINGLE_CHAIN_BURST=1`, the 256-bit burst readback
  shares USER1 too, so the whole ELA + EIO pair uses one chain.  Only a
  legacy `SINGLE_CHAIN_BURST=0` build keeps burst readback on its own
  `DATA_CHAIN` (USER2 by default).
- A standalone `fcapz_eio_xilinx7` / `_xilinxus` must not reuse the same
  USER chain (two BSCANE2s on one chain).  On another unused chain, such
  as USER3, it works alongside the shared one.
- The EIO takes the upper half of the ELA's register window, which leaves
  8128 words (samples, then timestamps) below `0x8000`.  The host reads the
  rest in `DATA_OFFSET` pages.  A core without `DATA_OFFSET` cannot page, so
  a larger capture needs burst readout there; the host raises
  `DataWindowError` otherwise.
- For multiple ELAs plus EIO on one chain, prefer the
  `fcapz_debug_multi_<vendor>` hub (`xilinx7`, `xilinxus`, `intel`, `ecp5`,
  `polarfire`, `efinix`, `gowin`); it uses
  the descriptor-capable `"CM"` active-slot manager instead of the older fixed
  `0x8000` EIO address window.

## The tiny ELA (`fcapz_ela_tiny`)

For parts where every logic cell counts (an iCE40UP5K, a small Trion),
[`fcapz_ela_tiny`](../rtl/fcapz_ela_tiny.v) is a separate, cut-down core.
It is `fcapz_ela` built with every option off, rewritten without the
logic those options leave behind.  It keeps:

- one comparator: value match, any-bit change, or either (`TRIG_MODE`
  1, 2 or 3, with `TRIG_VALUE` / `TRIG_MASK`);
- pre/post-trigger windows with rolling pre-arm history;
- `STARTUP_ARM`, both the build-time parameter and the runtime register;
- the complete ARM / RESET protocol (`STATUS[4]`, generation-tagged
  `DONE`), so a capture behaves exactly as on `fcapz_ela`;
- readout through the `DATA` register window and the burst-read ports.

It drops the trigger sequencer, comparator B, relational compares, storage
qualification, decimation, the external trigger, timestamps, segments,
channels, the probe mux, run-length capture, wide triggers, trigger
delay/holdoff and `DATA_OFFSET` paging.  The register map is the same, and
the core reports what it has in `FEATURES` / `COMPARE_CAPS`, so the host
needs no option or flag (one host check was added, below): `fcapz probe` shows one trigger stage and no
optional features.  Registers of features that are not built ignore writes
and read 0, as does `CTRL`; `NUM_CHAN` and `NUM_SEGMENTS` read 1,
`SEG_STATUS` `0x80000000` and `SEG_START` the capture's start pointer, as on
a one-channel, one-segment `fcapz_ela`.  Configuration registers read back
only the bits the core uses.  The [register map](specs/register_map.md#regmap-tiny)
lists the differences.
No capability bit covers trigger delay and holdoff, so `Analyzer.configure`
reads them back when they are nonzero and raises `ValueError` on this core
instead of capturing at the undelayed trigger.

The tiny core takes no `BUILD_ID`, so `PROBE_LAYOUT_ID` (`0x00F0`) reads 0.
Use a probe map without a layout stamp, or allow the mismatch
(`--allow-probe-layout-mismatch`), with a stamped one; see
[probe-layout verification](#probe-layout-verification) above.

Limits: `SAMPLE_W` 1..32 and `DEPTH` a power of two from 4 to 8192.  The
ports match `fcapz_ela` (`trigger_in` is ignored, `trigger_out` and
`burst_timestamp` read 0), so in a design of your own it can take the place
of `fcapz_ela` behind `jtag_reg_iface`, and `jtag_burst_read` built without
timestamps.

### Tiny vendor wrappers

Each ELA vendor wrapper has a tiny counterpart,
`fcapz_ela_tiny_<vendor>` (`_xilinx7`, `_xilinxus`, `_intel`, `_ecp5`,
`_gowin`, `_polarfire`, `_efinix`, Verilog and VHDL).  It is the vendor
wrapper with `fcapz_ela_tiny` in place of `fcapz_ela`: the same TAP
primitive, chains and readout path, and the host
drives it with the same transport settings as the full wrapper.  It drops the core options and the
EIO (`EIO_EN`): the tiny core has no `DATA_OFFSET` paging, so EIO at
`0x8000` would overlap the sample window of an 8192-deep capture.  It keeps
`SAMPLE_W`, `DEPTH`, `STARTUP_ARM` and the vendor's chain and readout
parameters (`BURST_W`, `BURST_EN`, `SINGLE_CHAIN_BURST`, `CTRL_CHAIN`,
`DATA_CHAIN`, `IR_USER1` / `IR_USER2`, `CHAIN`), and its ports are
`sample_clk`, `sample_rst`, `probe_in` and `armed_out`: the full wrapper's
less `trigger_in`, `trigger_out` and the EIO ports.  On ECP5 and Gowin, whose
full wrappers have neither, the tiny wrapper adds `armed_out` and the
`STARTUP_ARM` parameter:

```verilog
fcapz_ela_tiny_xilinx7 #(
    .SAMPLE_W (8),
    .DEPTH    (1024)
) u_ela (
    .sample_clk (clk),
    .sample_rst (rst),
    .probe_in   (probe),
    .armed_out  (armed)
);
```

An ECP5 has one `JTAGG` site, so `fcapz_ela_ecp5` and
`fcapz_ela_tiny_ecp5` instantiate the primitive once: registers and burst
readout share `CTRL_CHAIN` (1 = ER1, the default, or 2 = ER2) through
`jtag_pipe_iface`, the single-chain burst `OpenOcdTransport` uses by
default.  Neither has a `DATA_CHAIN`.  On the tiny wrapper `BURST_EN=0`
keeps registers only.

The saving is the core's: the readout engine (`jtag_pipe_iface` or
`jtag_burst_read`) is the full wrapper's.  For the smallest JTAG build, set
`SINGLE_CHAIN_BURST=0, BURST_EN=0` on `_xilinx7` / `_xilinxus` /
`_polarfire`, or `BURST_EN=0` on `_ecp5`, and connect with `--no-burst`: samples then come back through
the register window, one 32-bit word per sample.  The Gowin wrapper always reads
that way, as `fcapz_ela_gowin` does.  The wrappers are lint- and
simulation-checked (`_xilinx7` end to end through its BSCANE2 model, in
both readout modes, Verilog and VHDL).  `_xilinx7` has also run on hardware:
[`examples/arty_a7/tiny/`](../examples/arty_a7/tiny/README.md) builds it on
an Arty A7 and tests it with burst and register-window readout.  The other
wrappers have not run on hardware yet.

### Tiny UART wrapper

[`fcapz_ela_tiny_uart`](../rtl/fcapz_ela_tiny_uart.v) puts it behind a
single-chain UART TAP bridge for boards with no fabric JTAG.  It is the
smallest complete fcapz analyzer:

```verilog
fcapz_ela_tiny_uart #(
    .CLK_HZ   (24_000_000),
    .SAMPLE_W (8),
    .DEPTH    (1024)
) u_ela (
    .sample_clk (clk),
    .sample_rst (rst),
    .probe_in   (probe),
    .armed_out  (armed),
    .uart_rxd   (uart_rx),
    .uart_txd   (uart_tx)
);
```

On an iCE40UP5K (yosys + nextpnr, 8 bits x 1024 samples, 24 MHz) that is
1,288 logic cells and 2 EBR, with the sample clock closing at about 36 MHz.
On the same part, `fcapz_ela` with every option off behind the same
single-chain bridge takes about 2,080 cells, and `fcapz_ela_uart` with its
default parameters (comparator B, burst chain) 2,348, closing at about 27 MHz.

The cost is readback speed.  With no burst chain, samples come back through
the register window.  The serial transport reads each one with two 49-bit
scans and an IDLE command between them, about 48 bytes on the wire against
about one for the burst.  On the Forgix board at 1 Mbaud a 1024-sample
capture takes about 1.07 s from arm to samples, against about 16 ms of
burst readback for `fcapz_ela_uart`
([measurements](../examples/forgix/README.md#tiny-ela-build)).  The host
picks the window by itself, because the bridge reports a single chain.

The tiny core runs the applicable part of the `fcapz_ela` cocotb suite and
tests of its own.  A differential test runs it next to the equivalent
`fcapz_ela` build on random stimulus and checks that their capture state and
register reads match cycle for cycle, masking the readback bits tiny drops by
design.  Another drives the host's `Analyzer` and `SerialTapTransport`
through `fcapz_ela_tiny_uart` over simulated UART bytes (`python sim/run_cocotb_ela.py --core tiny`).  The VHDL mirror is
`rtl/vhdl/core/fcapz_ela_tiny.vhd`; the UART wrapper is Verilog only, like
the rest of the UART path.

## EIO wrapper parameter reference

```verilog
module fcapz_eio_xilinx7 #(
    parameter IN_W  = 32,    // input bus width  (fabric → host)
    parameter OUT_W = 32,    // output bus width (host → fabric)
    parameter CHAIN = 3      // BSCANE2 USER chain (default USER3)
) ( ... );
```

| Parameter | Range | Effect |
|---|---|---|
| `IN_W` | 1..N | Width of `probe_in` bus.  Adds N FFs for the 2-FF synchroniser. |
| `OUT_W` | 1..N | Width of `probe_out` bus.  Adds N FFs for the output register. |
| `CHAIN` | 1..4 | Which BSCANE2 USER chain to attach to. |

That's all there is to EIO.  See [chapter 06](06_eio_core.md) for
the runtime API.

## EJTAG-AXI wrapper parameter reference

```verilog
module fcapz_ejtagaxi_xilinx7 #(
    parameter ADDR_W     = 32,
    parameter DATA_W     = 32,
    parameter FIFO_DEPTH = 16,
    parameter CMD_FIFO_DEPTH  = FIFO_DEPTH * 2,
    parameter RESP_FIFO_DEPTH = FIFO_DEPTH * 2,
    parameter TIMEOUT    = 4096,
    parameter DEBUG_EN   = 0,
    parameter STREAM_EN  = 0,
    parameter CMD_FIFO_MEMORY_TYPE   = "auto",
    parameter RESP_FIFO_MEMORY_TYPE  = "auto",
    parameter BURST_FIFO_MEMORY_TYPE = "auto",
    parameter ASYNC_FIFO_IMPL = 1,
    parameter CHAIN      = 4
) ( ... );
```

| Parameter | Range | Effect |
|---|---|---|
| `ADDR_W` | 32 | AXI address width.  Only 32 is supported: the JTAG command DR carries a 32-bit address field (`[31:0]`) and the host masks every address to 32 bits.  The parameter accepts a wider value, but nothing above bit 31 is host-reachable: the set-address and burst-setup paths zero-extend the 32-bit field, and the direct read/write path part-selects past it.  Wider builds are untested. |
| `DATA_W` | 32 | AXI data width.  Only 32 is supported today. |
| `FIFO_DEPTH` | 1..256, **power of 2** | Async FIFO depth for burst reads.  Limits the maximum burst length the host can request — the host caches this from `FEATURES[23:16]` and rejects oversized requests at the API boundary.  See [chapter 07](07_ejtag_axi_bridge.md). |
| `CMD_FIFO_DEPTH` | power of 2 | TCK-to-AXI command queue depth. The wrapper default follows the core (`2*FIFO_DEPTH`) for compatibility; AMD/Xilinx XPM FIFO builds require at least 16. |
| `RESP_FIFO_DEPTH` | power of 2 | AXI-to-TCK response queue depth. The wrapper default follows the core (`2*FIFO_DEPTH`) for compatibility; AMD/Xilinx XPM FIFO builds require at least 16. |
| `TIMEOUT` | int | No-progress timeout in `axi_clk` cycles.  The counter restarts on every handshake, so it covers each `arready`/`rvalid` wait, the write engine's waits between W handshakes and for `bvalid`, and the gap before each further R beat of a burst read.  On expiry the bridge answers `SLVERR`; the AXI activity it started is still finished or drained in the background (a raised `VALID` stays up until its handshake, late read beats are discarded), so the slave may see it complete after the error. |
| `DEBUG_EN` | 0, 1 | Enables the 256-bit debug buses and debug CONFIG capture records. Defaults off to let synthesis prune debug-only storage and counters. |
| `STREAM_EN` | 0, 1 | Builds the streaming read (`CMD_STREAM_RSTART`, `FEATURES[24]`): up to 16383 words per long DR scan instead of one per scan.  About 200 LUTs and 200 FFs, no BRAM; needs `DATA_W=32`.  Verilog wrappers only for now.  See [chapter 07](07_ejtag_axi_bridge.md#streaming-read). |
| `CMD_FIFO_MEMORY_TYPE` | `"auto"`, `"block"`, `"distributed"` | AMD/Xilinx XPM storage selector for the command queue. Ignored by the portable behavioral FIFO. |
| `RESP_FIFO_MEMORY_TYPE` | `"auto"`, `"block"`, `"distributed"` | AMD/Xilinx XPM storage selector for the response queue. Ignored by the portable behavioral FIFO. |
| `BURST_FIFO_MEMORY_TYPE` | `"auto"`, `"block"`, `"distributed"` | AMD/Xilinx XPM storage selector for the burst read FIFO. Ignored by the portable behavioral FIFO. |
| `ASYNC_FIFO_IMPL` | 0, 1 | Clock-crossing FIFO implementation: `1` (the `_xilinx7` default) uses AMD/Xilinx XPM FIFOs, `0` the portable behavioral FIFO. |
| `CHAIN` | 1..4 | BSCANE2 USER chain. |

## EJTAG-UART wrapper parameter reference

```verilog
module fcapz_ejtaguart_xilinx7 #(
    parameter JTAG_CHAIN    = 4,
    parameter CLK_HZ        = 100_000_000,
    parameter BAUD_RATE     = 115200,
    parameter TX_FIFO_DEPTH = 256,
    parameter RX_FIFO_DEPTH = 256,
    parameter PARITY        = 0
) ( ... );
```

| Parameter | Range | Effect |
|---|---|---|
| `JTAG_CHAIN` | 1..4 | BSCANE2 USER chain. |
| `CLK_HZ` | int | Frequency of `uart_clk`.  Used to compute the baud divider. |
| `BAUD_RATE` | int | Target UART baud rate.  Common values 9600 / 115200 / 921600. |
| `TX_FIFO_DEPTH` | power of 2 | TX async FIFO depth in bytes. |
| `RX_FIFO_DEPTH` | power of 2 | RX async FIFO depth in bytes. |
| `PARITY` | 0/1/2 | 0=none, 1=even, 2=odd. |

## Common pitfalls

### Probe width must match SAMPLE_W

```verilog
fcapz_ela_xilinx7 #(.SAMPLE_W(16), .DEPTH(1024)) u_ela (
    .sample_clk (clk),
    .sample_rst (rst),
    .probe_in   (my_8bit_signal),   // ❌ width mismatch!
    ...
);
```

Vivado will tell you `Width mismatch ... probe_in expected 16 bits, got 8`.
Either widen your probe (`{8'h0, my_8bit_signal}`) or set
`SAMPLE_W=8`.

### Only sample bits [31:0] can trigger without `WIDE_TRIG`

Without `WIDE_TRIG=1`, comparator A's value and mask are 32 bits wide, so
an ELA wider than 32 bits can trigger only on sample bits `[31:0]`.  The
limit shows up only at `configure()` time, as "trigger value/mask exceed 32
bits".  The ELA vendor wrappers and the `fcapz_debug_multi_*` hubs build
without `WIDE_TRIG` and have no parameter to turn it on, so put the signals
you want to trigger on in the low 32 bits of `probe_in`.  `WIDE_TRIG=1` is
available only on the bare `fcapz_ela` core and on the AXI monitor, where it
is on by default.  `probe()` reports `has_wide_trigger`.

### DEPTH must be a power of 2

```verilog
fcapz_ela_xilinx7 #(.SAMPLE_W(8), .DEPTH(1000)) u_ela ( ... );
```

Simulation reports `$error("fcapz_ela: DEPTH must be a power of 2 ...")`,
and elaboration fails on `SEG_DEPTH_must_be_power_of_two` — a
deliberate compile-time trap inside the core that checks the segment
depth (`DEPTH / NUM_SEGMENTS`, which is `DEPTH` itself when
unsegmented).  The next power of 2 (1024 here) is what you want.  See
[chapter 17](17_troubleshooting.md) for the full list of
parameter-validation traps.

### NUM_SEGMENTS must divide DEPTH

```verilog
fcapz_ela_xilinx7 #(.DEPTH(1024), .NUM_SEGMENTS(3)) u_ela ( ... );
```

`1024 / 3` is not an integer.  Pick `NUM_SEGMENTS = 1, 2, 4, 8, ...`
that divides `DEPTH` evenly.  Simulation reports a `$error`, and the
non-power-of-2 segment depth trips the same `SEG_DEPTH_must_be_power_of_two`
trap as above.

### TIMESTAMP_W must be 0, 32, or 48

```verilog
fcapz_ela_xilinx7 #(.TIMESTAMP_W(16)) u_ela ( ... );
```

Only `0` (off), `32`, or `48` are supported; other widths, including
`64`, are outside the supported and tested configurations.

### Forgetting to add `fcapz_version.vh` in your build flow

If you `add_files rtl/fcapz_ela.v` without also adding `fcapz_version.vh`,
Vivado synthesis dies with:

```
ERROR: [Synth 8-403] could not find file fcapz_version.vh
```

The fix is to add the header and the two `set_property` lines from the
[minimal file list](#minimal-instantiation-ela-only) (the same pattern
[`build_arty_vex.tcl`](../examples/arty_a7/build_arty_vex.tcl) uses).  iverilog needs `-I rtl` on the command line; the
project's [`sim/run_sim.py`](../sim/run_sim.py) already does this.

## Vendor wrapper differences

The wrappers share the same fabric-side ports (`sample_clk`,
`sample_rst`, `probe_in`, ...), but the port lists are not identical
across vendors:

- `_xilinx7` and `_xilinxus` have identical ports and parameters; only the
  module name differs.
- `fcapz_ela_intel` matches them for an ELA-only design, but has no
  integrated EIO (`EIO_EN` / `EIO_IN_W` / `EIO_OUT_W` are not parameters
  there) and none of the Xilinx burst options (`BURST_EN`,
  `SINGLE_CHAIN_BURST`): burst data always uses its second virtual JTAG
  instance (`DATA_CHAIN`).  For EIO on Intel, instantiate the separate
  [`fcapz_eio_intel`](../rtl/fcapz_eio_intel.v) wrapper (or use the
  `fcapz_debug_multi_intel` hub).
- `fcapz_ela_ecp5` has no external-trigger ports (`trigger_in` /
  `trigger_out` / `armed_out`); `fcapz_ela_tiny_ecp5` has `armed_out`.
  `fcapz_ela_ecp5` also has no `DATA_CHAIN`, `BURST_EN` or `SINGLE_CHAIN_BURST`: registers
  and burst share its one `JTAGG`, on `CTRL_CHAIN`.
- `_gowin` and `_polarfire` need top-level JTAG pad connections
  (`*_pad_i` / `tdo_pad_o`); Gowin also takes a `clk` input and drives a
  `jtag_activity` output.
- `_efinix` exposes two groups of TAP signals (`jtag1_*`, `jtag2_*`) that
  you connect to the JTAG User TAP blocks set up in Efinity's Interface
  Designer.

So only the AMD/Xilinx 7-series to UltraScale(+) switch is a one-line
change to your top-level:

```diff
-fcapz_ela_xilinx7 #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
+fcapz_ela_xilinxus #(.SAMPLE_W(8), .DEPTH(1024)) u_ela (
     .sample_clk (clk),
     .sample_rst (rst),
     .probe_in   (signals),
     .trigger_in (1'b0),
     .trigger_out()
 );
```

The host stack does not need to change — the same
`Analyzer.connect()` call works against either bitstream.  On UltraScale(+)
use xsdb's register-IR mode, which looks up each part's USER instructions
(the CLI, GUI, web UI and MCP pick it from the part name):

```python
from fcapz import XilinxHwServerTransport
transport = XilinxHwServerTransport(
    port=3121,
    fpga_name="xcku040",
    use_register_ir=True,
)
```

Single-die UltraScale parts also answer the 7-series raw opcodes
(`USER1..USER4 = 0x02, 0x03, 0x22, 0x23`); multi-die parts (KU085, KU115,
most Virtex UltraScale+) have a longer IR.

See [chapter 14](14_transports.md).

## What's next

- [Chapter 05 — ELA core](05_ela_core.md): the deep dive on every
  ELA feature, what each parameter does at runtime, and how to use
  them from the host.
- [Chapter 06 — EIO core](06_eio_core.md): EIO read/write,
  clock domain handling, host API.
- [Chapter 07 — EJTAG-AXI bridge](07_ejtag_axi_bridge.md): the AXI4
  bridge architecture and host API.
- [Chapter 08 — EJTAG-UART bridge](08_ejtag_uart_bridge.md): the UART
  bridge architecture and host API.
