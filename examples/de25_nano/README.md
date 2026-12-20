# DE25-Nano Reference Design

This example targets the Terasic DE25-Nano Agilex 5 board connected through
the onboard USB-Blaster III cable. It instantiates the fpgacapZero Intel ELA
and EIO wrappers, plus the Intel EJTAG-AXI wrapper, using `sld_virtual_jtag`.

![DE25-Nano host access over USB-Blaster III. Five virtual JTAG instances reach ELA control, ELA readback, EIO, EJTAG-AXI and the AXI monitor. The monitor selects observations from the separate bridge and generator test buses.](architecture.svg)

## Files

| File | Purpose |
| --- | --- |
| `de25_nano_top.v` | Top-level reference design (RTL traffic generator) |
| `de25_nano.qsf` | Quartus device, top-level, and pin assignments |
| `de25_nano.sdc` | Timing constraints |
| `build_de25_nano.tcl` | Quartus batch build script |
| `build.py` | Preferred build launcher |
| `axi4_traffic_gen.v` | Self-stimulating AXI master for the AXI monitor |
| `de25_nano_vex_top.v` | Top-level VexRiscv variant — same cores, open-source CPU |
| `vex/fw/main.c` | Free-running bus pattern firmware (board-local workload) |
| `build_de25_nano_vex.py` | Verify vendored core + build firmware + Quartus build launcher (VexRiscv top) |
| `build_de25_nano_vex.tcl` | Quartus batch build script used by `build_de25_nano_vex.py` |
| `run_hw_tests.py` | Build, program, probe, and optional capture runner |
| `test_hw_integration.py` | Pytest hardware integration regression tests (both tops; `FPGACAP_BITSTREAM_VARIANT=vex` targets the VexRiscv one) |
| `de25_nano_manager_top.v` | Core-manager variant: two ELAs and two EIOs behind one hub on instance 1 |
| `build_de25_nano_manager.tcl` | Quartus batch build script for the manager variant (`build.py --variant manager`) |
| `test_hw_manager.py` | Pytest hardware tests for the manager variant |

## JTAG Instances

| Instance | Core |
| --- | --- |
| 1 | ELA control/register path |
| 2 | ELA burst readout |
| 3 | EIO |
| 4 | EJTAG-AXI bridge |
| 5 | AXI monitor (taps the monitored AXI bus) |

## VexRiscv variant (open-source CPU)

![DE25-Nano VexRiscv variant. The USB-Blaster III reaches the ELA, EIO, bridge and monitor through virtual JTAG. The CPU and bridge share one AXI4 crossbar and test slave observed by the monitor.](architecture-vexriscv.svg)

A second top-level, `de25_nano_vex_top`, is a **drop-in** for the default design
— same debug cores — except the self-stimulating master on the monitored AXI bus
is an **open-source VexRiscv** (RV32I) instead of the RTL `axi4_traffic_gen`, so
the AXI monitor captures **real CPU bus traffic**. The CPU and the EJTAG-AXI
bridge are merged by the vendor-neutral `fcapz_axi_interconnect` (a generated
2×1 AXI4 crossbar shared with the Arty A7 example) onto one shared
`axi4_test_slave`, which the monitor taps directly (no bus mux). The CPU writes
the slave's high words (16/17) and the host's EJTAG tests use words 0..15, so
they never collide and the host can read CPU writes back over EJTAG-AXI.

Its firmware (`vex/fw/main.c`) is free-running (no host go flag): it continuously
issues clean write/write/read bursts to `0x4000_0000`, giving the monitor live
traffic to trigger on (`aw_hs`) with no host present, while never touching an
error/hang address (so it cannot forge an `any_err` event). Because the
observable bus contract matches the RTL generator, **the full
`test_hw_integration.py` suite runs unchanged against the vex bitstream**. The
CPU subsystem is shared, vendor-neutral RTL: `examples/common/vexriscv/vex_cpu.v`
wraps the vendored `VexRiscv_Lite.v` (`third_party/vexriscv/`, verified offline
by `examples/common/vexriscv/get_deps.py`) with a Wishbone→AXI bridge and a
64 KB `$readmemh` BRAM. Only this board's `vex/fw/main.c` workload is local; it
is the same shared subsystem the Arty A7 VexRiscv variant uses.

## Core-manager variant

![DE25-Nano core-manager variant. Virtual JTAG instance 1 reaches the four managed ELA and EIO slots, including burst readback. Instance 4 independently reaches the EJTAG-AXI bridge and test slave. The two ELAs sample at 50 MHz.](architecture-manager.svg)

`de25_nano_manager_top` puts four debug slots behind one
`fcapz_debug_multi_intel` hub on virtual JTAG instance 1, the Intel twin of the
Arty A7 USER1 hub. It uses the same vendor-free `fcapz_debug_multi` layers with
an `sld_virtual_jtag` shell instead of `BSCANE2`.

| Instance | Slot | Core |
| --- | --- | --- |
| 1 | 0 | ELA0: 8-bit up counter, 32-bit timestamps, 4 segments |
| 1 | 1 | ELA1: second counter XORed with `0xA5`, same options |
| 1 | 2 | EIO0: in `{SW, 1 Hz counter}`, out drives `LEDR` |
| 1 | 3 | EIO1: in `{counter[3:0], 2'b00, ~KEY}`, out is readback only |
| 4 | - | EJTAG-AXI bridge on an `axi4_test_slave` |

The hub reads bursts back through instance 1 itself, not a separate data
instance; the host routes managed bursts there on its own.

```sh
python examples/de25_nano/build.py --variant manager
quartus_pgm -c "DE25-Nano [USB-1]" -m jtag   -o "p;examples/de25_nano/output_files/de25_nano_manager_fcapz.sof@1"
FPGACAP_QUARTUS_HARDWARE="DE25-Nano [USB-1]"   python -m pytest examples/de25_nano/test_hw_manager.py -v
```

```python
from fcapz.analyzer import Analyzer, ElaManager
from fcapz.eio import EioController

manager = ElaManager(transport, chain=1)
ela1 = Analyzer(transport, chain=1, instance=1)
eio0 = EioController(transport, chain=1, instance=2)
```

## Board I/O

- `CLOCK1_50` drives the 50 MHz sample domain.
- `KEY[1:0]`, `SW[3:0]`, and counter bits are visible through EIO input probes.
- `LEDR[7:0]` are active-low and driven from EIO outputs, with `LEDR[0]`
  also showing a heartbeat.
- EIO output bits 4-6 feed the ELA external-trigger test hooks.
- ELA channel 0 is the free-running counter. Channel 1 is the same counter
  with its low 3 bits cleared, so each value holds for 8 clocks; the
  run-length capture test (`RLE_W=16`) uses it.
- EIO input bits 15:8 count the clocks the ELA `trigger_out` was high
  (saturating at 255); EIO output bit 7 clears the count. The hardware tests
  use it to check that `trigger_out` is one clock per trigger.

Pin assignments come from the Terasic DE25-Nano user manual:
`CLOCK1_50` is `PIN_V16`, `KEY[0]`/`KEY[1]` are `PIN_C8`/`PIN_C11`,
switches are `PIN_DK24`, `PIN_DD24`, `PIN_DD27`, `PIN_DF27`, and user LEDs
are `PIN_DF35`, `PIN_DJ32`, `PIN_DN22`, `PIN_DP23`, `PIN_DN25`, `PIN_DP25`,
`PIN_DJ27`, `PIN_DP30`.

## Build

```sh
python examples/de25_nano/build.py
```

The generated bitstream is:

```text
examples/de25_nano/output_files/de25_nano_fcapz.sof
```

### VexRiscv variant

The open-source variant needs a RISC-V GCC toolchain (for the firmware); the
VexRiscv core is vendored (`third_party/vexriscv/`), so no network is needed:

```sh
RISCV_PREFIX=riscv64-unknown-elf- python examples/de25_nano/build_de25_nano_vex.py
```

Set `RISCV_PREFIX` to your toolchain prefix. The build verifies the vendored
core, compiles the firmware into `vex/fw/fw.mem`, then runs Quartus and writes
`examples/de25_nano/output_files/de25_nano_vex_fcapz.sof`.

Program the board and run the hardware suite against it. The pytest suite does
not program the FPGA, so use the runner (it builds, programs, and pytests the
selected variant in one go):

```sh
python examples/de25_nano/run_hw_tests.py \
  --hardware "DE25-Nano [USB-1]" --variant vex --pytest
```

Or program it yourself and run pytest directly (it applies unchanged, so every
test runs):

```sh
quartus_pgm -c "DE25-Nano [USB-1]" -m jtag \
  -o "p;examples/de25_nano/output_files/de25_nano_vex_fcapz.sof@1"
FPGACAP_BITSTREAM_VARIANT=vex python -m pytest examples/de25_nano/test_hw_integration.py -v
```

## Build, Program, And Test

```sh
python examples/de25_nano/run_hw_tests.py \
  --hardware "DE25-Nano [USB-1]" \
  --jtagconfig \
  --capture
```

The runner programs the generated `.sof`, probes the ELA on instance 1,
smoke-tests EIO on instance 3, and optionally captures a short waveform.
The runner's `--capture` export does not pass the sample clock, so its
`sample_clock_hz` reads the CLI's 100 MHz default even though the ELA samples
the 50 MHz `CLOCK1_50`.  For a correctly timed capture, run the CLI yourself
with `--sample-clock-hz`:

```sh
fcapz --backend usb_blaster --tap auto --hardware "DE25-Nano [USB-1]" --chain 1 \
  capture --pretrigger 8 --posttrigger 16 \
  --trigger-value 0 --trigger-mask 0xff \
  --sample-clock-hz 50000000 \
  --out de25_nano_capture.json --format json
```

To reuse an already-built and programmed bitstream:

```sh
python examples/de25_nano/run_hw_tests.py \
  --hardware "DE25-Nano [USB-1]" \
  --no-build \
  --no-program \
  --capture
```

## Hardware Regression Tests

To run the pytest suite after building and programming:

```sh
python examples/de25_nano/run_hw_tests.py \
  --hardware "DE25-Nano [USB-1]" \
  --pytest
```

The pytest suite mirrors the Arty A7 hardware regression coverage where the
DE25-Nano design has equivalent Intel/Altera plumbing: ELA identity/registers,
captures, trigger delay, decimation, storage qualification, timestamps,
segmented capture, EIO
read/write, and EJTAG-AXI read/write/burst/error paths.

## Soak Test

For a 10-minute board soak, reuse the programmed bitstream and run repeated
ELA/EIO/AXI checks in one Quartus session:

```sh
python examples/de25_nano/run_hw_tests.py \
  --hardware "DE25-Nano [USB-1]" \
  --no-build \
  --no-program \
  --soak-seconds 600
```
