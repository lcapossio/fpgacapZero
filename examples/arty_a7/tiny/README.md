# Arty A7 tiny ELA example

The tiny ELA on an Arty A7-100T, with burst readout:
[`fcapz_ela_tiny_xilinx7`](../../../rtl/fcapz_ela_tiny_xilinx7.v) with its
default parameters, watching a free-running 8-bit counter.  One BSCANE2
USER1 chain carries both the registers and the burst readout, so the host
connects to it as it connects to `fcapz_ela_xilinx7`.  See
[The tiny ELA](../../../docs/04_rtl_integration.md#the-tiny-ela-fcapz_ela_tiny)
for what the tiny core keeps and drops.

| Pin | Use |
| --- | --- |
| `clk` (E3) | 100 MHz sample clock |
| `btn[0]` | Reset (the counter and the ELA) |
| `led[0]` | ELA armed |
| `led[3]` | Heartbeat |

## Files

| File | Purpose |
| --- | --- |
| `arty_a7_tiny_top.v` | Verilog top |
| `arty_a7_tiny_top.vhd` | The same top with the VHDL wrapper |
| `build_tiny.py` / `build_tiny.tcl` | Non-project Vivado build (`--hdl verilog` or `vhdl`) |
| `test_hw_tiny.py` | Hardware test |

The pin and clock constraints are the main example's
[`arty_a7.xdc`](../arty_a7.xdc).

## Build

From the repository root, with Vivado on `PATH` (or `--vivado PATH`):

```sh
python examples/arty_a7/tiny/build_tiny.py
python examples/arty_a7/tiny/build_tiny.py --hdl vhdl
```

The bitstreams land in `build/arty_a7_tiny/` (`arty_a7_tiny_top.bit`,
`arty_a7_tiny_top_vhdl.bit`), with the utilization and timing reports.  The
build stops before writing a bitstream if the worst setup slack is negative;
check hold and pulse width in the timing report.

Size on the XC7A100T (Vivado 2025.2, 8 bits x 1024 samples, Verilog top):

| Build | LUTs | FFs | BRAM |
| --- | --- | --- | --- |
| `fcapz_ela_tiny_xilinx7`, defaults | 468 | 882 | 1 RAMB18 |
| of which `fcapz_ela_tiny` | 179 | 301 | 1 RAMB18 |
| of which `jtag_pipe_iface` (single-chain burst) | 282 | 579 | 0 |
| `fcapz_ela_xilinx7`, defaults, same top | 759 | 1,291 | 1 RAMB18 |

Both builds meet 100 MHz with about 4 ns of slack.  Most of what is left is
the burst engine: a build with `SINGLE_CHAIN_BURST=0, BURST_EN=0` drops it
and reads samples through the register window (connect with `--no-burst`).

## Connect

Program and probe over the onboard cable with `hw_server` running:

```sh
fcapz --program build/arty_a7_tiny/arty_a7_tiny_top.bit probe
fcapz capture --pretrigger 16 --posttrigger 100 --trigger-value 0x40 --trigger-mask 0xff --out capture.json
```

Or over FTDI, with `hw_server` not holding the cable:

```sh
fcapz --backend ftdi --hardware "Digilent USB Device A" --tck-mhz 15 --program build/arty_a7_tiny/arty_a7_tiny_top.bit probe
```

`probe` reports one trigger stage and no optional features.  The host needs
no tiny-specific option.

## Hardware test

```sh
python -m pytest examples/arty_a7/tiny/test_hw_tiny.py -v
FPGACAP_TINY_HDL=vhdl python -m pytest examples/arty_a7/tiny/test_hw_tiny.py -v
FPGACAP_BACKEND=ftdi python -m pytest examples/arty_a7/tiny/test_hw_tiny.py -v
```

It programs the bitstream once, then checks the core's identity and runs a
value-match capture, a full 1024-sample capture and a one-bit edge trigger,
and checks that a trigger delay is refused.  It runs every check once with
burst readout and once through the register window.  On an Arty A7-100T all
10 tests pass for both the Verilog and the VHDL build over FTDI, and for
the Verilog build over `hw_server`.
