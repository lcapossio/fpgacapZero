# Arty A7-100T Reference Design

This example is the hardware-validation design for fpgacapZero on the
Digilent Arty A7-100T (`xc7a100tcsg324-1`). It instantiates the Xilinx
7-series wrappers for:

- two managed ELA slots on USER1
- two EIO slots on USER1
- an AXI monitor on USER2, tapping the shared AXI bus
- an open-source VexRiscv soft CPU on the shared bus (USER3 free — the legacy
  MicroBlaze variant instead puts its debug module there)
- one EJTAG-AXI bridge on USER4, with the streaming read (`STREAM_EN=1`):
  about 1.9 MB/s over `hw_server` and 2.8 MB/s over `--backend ftdi` at TCK
  30 MHz, the fastest the onboard cable runs and the rate the TCK
  constraint in `arty_a7.xdc` is timed for

The design is intentionally self-stimulating, so you can build it, program the
board, and exercise the debug cores without adding any external user logic.

![Arty A7 VexRiscv system. The host USB-JTAG connection reaches the FPGA TAP. USER1 reaches the core manager and four debug slots, USER2 reaches the AXI monitor, and USER4 reaches the EJTAG-AXI bridge. The diagram also shows the shared AXI4 bus, probe and LED wiring, and clock and reset inputs.](vexriscv_axi.svg)

### VexRiscv shared AXI bus (default)

The default top-level, `arty_a7_vex_top`, puts an **open-source VexRiscv**
(RV32I) CPU on the same AXI bus as the EJTAG-AXI bridge. The two masters are
merged by the vendor-neutral `fcapz_axi_interconnect` (a generated 2×1 AXI4
crossbar shared with the DE25-Nano example) onto one 32-word `axi4_test_slave`
that the AXI monitor passively taps, so the monitor captures **real CPU bus
traffic** as well as host traffic — with no proprietary CPU, licence, `mb-gcc`,
or vendor block design.

The whole AXI fabric runs on a dedicated 100 MHz clock (the counter-capture
ELAs stay at 150/130 MHz). The CPU subsystem is shared, vendor-neutral RTL:
`examples/common/vexriscv/vex_cpu.v` wraps the vendored `VexRiscv_Lite.v`
(`third_party/vexriscv/`) with a Wishbone→AXI bridge and a 64 KB `$readmemh`
BRAM; `vex/vex_sys.v` is the board's bus adapter. Its firmware
(`vex/fw/main.c`) is host-gated on the go flag (word 31): it writes a known
pattern (`0xCAFEF00D`/`0x1234ABCD`) to slave words 16/17 while the host raises
the flag, and otherwise just polls — so the CPU stays write-quiet during the
other hardware tests, which use slave words 0..15.

### Legacy MicroBlaze variant

The original top-level, `arty_a7_top.v`, keeps a small **MicroBlaze** subsystem
(block design under `legacy-microblaze/`, MDM on USER3, SmartConnect merge) as a
deprecated variant — it proves the fcapz cores drop into a proprietary-CPU
design. Build it with `--variant microblaze` (needs a MicroBlaze licence and
`mb-gcc`). Its firmware is behaviourally identical to the VexRiscv one, so it
presents the same observable bus contract.

## Files

Shared, vendor-neutral VexRiscv sources live outside this directory:
`third_party/vexriscv/` (the vendored core + MIT licence + provenance) and
`examples/common/vexriscv/` (the shared `vex_cpu.v`, `get_deps.py`, and firmware
`boot.S`/`link.ld`/`build_fw.py`). Only the board's `main.c` and `vex_sys.v`
stay here.

| File | Purpose |
| --- | --- |
| `arty_a7_vex_top.v` | **Default** top-level (open-source VexRiscv CPU) |
| `vex/vex_sys.v` | Board bus adapter: merges the CPU and EJTAG-AXI masters with `fcapz_axi_interconnect`, presenting the same `M_EJTAG`/`M_BUS` interface the legacy `mb_sys` did |
| `vex/fw/main.c` | Host-gated bus pattern-generator firmware (board-local workload) |
| `arty_a7_top.v` | Legacy top-level (proprietary MicroBlaze CPU) |
| `arty_a7_top.vhd` | Mixed-language VHDL top: VHDL cores + the Verilog VexRiscv subsystem |
| `legacy-microblaze/create_mb_bd.tcl` | Generates the legacy MicroBlaze block design (CPU + LMB + MDM@USER3 + SmartConnect) |
| `legacy-microblaze/build_fw.tcl` | Compiles the MicroBlaze firmware with the GCC shipped with Vivado |
| `legacy-microblaze/fw/` | MicroBlaze firmware source baked into the LMB BRAM |
| `arty_a7.xdc` | Arty A7-100T pin and clock constraints |
| `build.py` | Vivado build launcher / variant dispatcher (default `vex`; `--variant microblaze`/`vhdl`) |
| `build_arty_vex.py` / `build_arty_vex.tcl` | VexRiscv build (verify core + build firmware + Vivado) |
| `build_arty.tcl` | Vivado script for the legacy MicroBlaze top |
| `build_vhdl.py` / `build_arty_vhdl.tcl` | Mixed-language VHDL (VexRiscv) build |
| `openxc7/` | Open-source build of the VexRiscv top (yosys + nextpnr-xilinx, no Vivado) |
| `tiny/` | Smallest ELA example: `fcapz_ela_tiny_xilinx7` on a counter, Verilog and VHDL tops, its own build and hardware test |
| `spi/` | Hardware test of the SPI register adapter: the FPGA is its own SPI host through its I/O pads, so no wiring is needed |
| `arty_a7.cfg` | OpenOCD config for the onboard USB-JTAG adapter |
| `arty_a7_hs3.cfg` | OpenOCD config for an external Digilent HS3 cable |
| `test_hw_integration.py` | Hardware integration regression tests (default `vex`; `FPGACAP_BITSTREAM_VARIANT=verilog`/`vhdl`/`openxc7` for the other builds) |
| `arty_a7_vex_top.bit` | Generated/reference bitstream (default variant) |

## Board I/O

- `clk` uses the Arty A7 100 MHz oscillator.
- `btn[0]` resets the generated sample clock domains.
- `btn[3:0]` are visible through EIO probe inputs.
- `led[3:0]` are driven from EIO0 `probe_out[3:0]`.

The design generates independent 150 MHz and 130 MHz sample domains. ELA0
captures an 8-bit counter in the 150 MHz domain; ELA1 captures a separate
counter in the 130 MHz domain. EIO0 `probe_out[4]` also feeds the ELA external
trigger input, which lets host software create deterministic trigger edges.

## Build

From the repository root, the default build is the open-source VexRiscv design.
It needs a RISC-V GCC toolchain (for the firmware); the VexRiscv core itself is
vendored (no network needed):

```sh
RISCV_PREFIX=riscv64-unknown-elf- python examples/arty_a7/build.py
```

Set `RISCV_PREFIX` to your toolchain prefix (the launcher also probes common
prefixes on `PATH`). The build verifies the vendored core, compiles the firmware
into `vex/fw/fw.mem`, runs Vivado (outputs under `vivado/fpgacapZero_arty_vex/`),
and copies the bitstream to:

```text
examples/arty_a7/arty_a7_vex_top.bit
```

If `vivado` is not on `PATH`, pass it explicitly with `--vivado /path/to/vivado`.

### Other variants

`build.py` is a variant dispatcher:

```sh
python examples/arty_a7/build.py --variant microblaze   # legacy MicroBlaze top
python examples/arty_a7/build.py --variant vhdl         # mixed-language VHDL top
```

The `microblaze` variant needs a MicroBlaze licence and `mb-gcc` and writes
`arty_a7_top.bit`. The `vhdl` variant is the VHDL top with the same VexRiscv
subsystem (needs the RISC-V toolchain) and writes `arty_a7_top_vhdl.bit`.
Its ELA, EIO, AXI monitor and EJTAG-AXI bridge are the VHDL cores. The VHDL
bridge has no streaming read, so `stream_read` is not available on this image.

The VexRiscv top also builds without Vivado, with the open-source openXC7
flow; see [`openxc7/README.md`](openxc7/README.md). That bitstream passes the
same hardware suite.

### AXI-attached ELA and EIO

These examples expose ELA control through AXI4-Lite. Each ELA's completion
interrupt starts a dedicated DMA read over its separate AXI4 sample port.
The DMA copies samples into on-chip RAM while the CPU or JTAG host can
still access the control registers through the system bus.

Run the build commands from the repository root.

| Design | Build command | Bitstream in `examples/arty_a7/` |
|---|---|---|
| Standalone ELA and EIO over EJTAG-AXI | `vivado -mode batch -source examples/arty_a7/build_arty_axil.tcl` | `arty_a7_axil_top.bit` |
| MicroBlaze with two ELAs | `vivado -mode batch -source examples/arty_a7/build_arty_mb_ela.tcl` | `arty_a7_mb_ela_top.bit` |
| VexRiscv with two ELAs | `python examples/arty_a7/build_arty_vex_ela.py` | `arty_a7_vex_ela_top.bit` |

With the Arty connected and `hw_server` running, the standalone smoke test
checks ELA and EIO through JTAG, including simultaneous DMA and control.

```sh
python examples/arty_a7/hw_axil_smoke.py
```

Either CPU design uses the same mailbox and test scripts. Set `bitfile` to
the CPU image you built. The sequence verifies normal interrupts, captures
with completion interrupts masked, interrupt recovery without reprogramming,
and contention between the CPU and JTAG for ELA0's advisory lock.

```sh
bitfile=examples/arty_a7/arty_a7_vex_ela_top.bit
python examples/arty_a7/hw_mb_capture.py --bitfile "$bitfile"
python examples/arty_a7/hw_mb_capture.py --no-program --irq-cut
python examples/arty_a7/hw_mb_capture.py --no-program
python examples/arty_a7/hw_lock_contention.py
```

The [AXI attachment guide](../../docs/specs/axi_slave_attach.md) covers the
sample window, register map, and host and firmware APIs.

## Connect With hw_server

For Xilinx boards, `hw_server` is the most tested path:

```sh
hw_server -d
```

Program the bitstream and probe the debug cores:

```sh
fcapz --backend hw_server --port 3121 --tap xc7a100t \
  --program examples/arty_a7/arty_a7_vex_top.bit probe
```

Run a simple ELA capture:

```sh
fcapz --backend hw_server --port 3121 --tap xc7a100t \
  --program examples/arty_a7/arty_a7_vex_top.bit \
  capture --pretrigger 64 --posttrigger 191 \
  --trigger-value 66 --trigger-mask 0xff \
  --sample-clock-hz 150000000 \
  --out capture.json --format json
```

`--sample-clock-hz` records ELA0's 150 MHz sample clock in the export;
without it the CLI assumes 100 MHz.  ELA1 (`--ela-instance 1`) samples at
130 MHz.

Exercise the EIO LEDs:

```sh
fcapz --backend hw_server --port 3121 --tap xc7a100t \
  eio-write --chain 1 --instance 2 0x0f
fcapz --backend hw_server --port 3121 --tap xc7a100t \
  eio-read --chain 1 --instance 2
```

## Connect With OpenOCD

Start OpenOCD with the onboard adapter config:

```sh
openocd -f examples/arty_a7/arty_a7.cfg
```

Then use the OpenOCD backend from another terminal:

```sh
fcapz --backend openocd --host 127.0.0.1 --port 6666 \
  --tap xc7a100t.tap probe
```

For a Digilent HS3 cable, use `arty_a7_hs3.cfg` instead.

OpenOCD does not program the FPGA through the fpgacapZero transport, so program
`arty_a7_vex_top.bit` separately before running host commands.

## Connect With FTDI

The `ftdi` backend drives the onboard cable's JTAG channel directly through
FTDI's D2XX driver, with no `hw_server`, OpenOCD or Vivado. Close
`hw_server`, Vivado's Hardware Manager and OpenOCD first, since one program
owns the channel at a time. `--program` loads the bitstream over the same
cable (about 1.2 s at 30 MHz):

```sh
fcapz --backend ftdi --hardware "Digilent USB Device A" --tck-mhz 30   --program examples/arty_a7/arty_a7_vex_top.bit probe
```

Leave out `--program` to attach to the bitstream already loaded.
`--hardware` can be left out when the Arty is the only FTDI JTAG adapter
attached. TCK is 30 MHz divided by an integer (default 6 MHz).

The web interface (`fcapz-web`, see
[`docs/18_web_interface.md`](../../docs/18_web_interface.md)) connects the
same way: pick the `ftdi` backend and, if needed, enter
`Digilent USB Device A` as the FTDI adapter. It runs at 6 MHz and has no
bitstream field, so program the board with the CLI command above first.

## Hardware Tests

With an Arty A7 connected, the bitstream built, and `hw_server` running:

```sh
python -m pytest examples/arty_a7/test_hw_integration.py -v
```

To run the same tests through OpenOCD, start OpenOCD first and select that
backend:

```sh
openocd -f examples/arty_a7/arty_a7.cfg
FPGACAP_BACKEND=openocd python -m pytest examples/arty_a7/test_hw_integration.py -v
```

To run them on the onboard cable directly through FTDI's D2XX driver, with no
Vivado at all, close `hw_server`, Vivado's Hardware Manager and OpenOCD. The
suite programs the bitstream over FTDI at the start of the run (and the
startup-arm test programs it again), then runs in about 25 s:

```sh
FPGACAP_BACKEND=ftdi python -m pytest examples/arty_a7/test_hw_integration.py -v
```

TCK defaults to 30 MHz; `FPGACAP_FTDI_TCK_MHZ` sets it (30 MHz divided by an
integer), and `FPGACAP_FTDI_DEVICE` names the adapter channel (default
`Digilent USB Device A`). `FPGACAP_FTDI_PROGRAM=0` skips the programming at
the start and uses the bitstream already loaded.

The suite defaults to the **VexRiscv** bitstream (`arty_a7_vex_top.bit`). To run
it against the legacy **MicroBlaze** top, the **VHDL** top or the **openXC7** build instead, set the
variant (it selects the matching default bitfile and freshness sources):

```sh
FPGACAP_BITSTREAM_VARIANT=verilog python -m pytest examples/arty_a7/test_hw_integration.py -v
FPGACAP_BITSTREAM_VARIANT=vhdl python -m pytest examples/arty_a7/test_hw_integration.py -v
FPGACAP_BITSTREAM_VARIANT=openxc7 python -m pytest examples/arty_a7/test_hw_integration.py -v
```

To skip hardware tests in an environment without the board:

```sh
FPGACAP_SKIP_HW=1 python -m pytest examples/arty_a7/test_hw_integration.py -v
```

## More Detail

- Main README quick start: [`../../README.md`](../../README.md)
- First capture walkthrough: [`../../docs/03_first_capture.md`](../../docs/03_first_capture.md)
- Transport notes: [`../../docs/14_transports.md`](../../docs/14_transports.md)
- The same cores over the board's Ethernet port: [`eth/README.md`](eth/README.md)
