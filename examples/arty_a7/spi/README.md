# Arty A7 SPI adapter test

A hardware test of the [SPI register adapter](../../../docs/04_rtl_integration.md#using-an-spi-register-bus)
and its Python side, `SpiRegisterTransport`, on an Arty A7-100T. It needs only
the board's USB cable.

The FPGA is its own SPI host. The PC sends each SPI frame over JTAG to
`spi_test_master`, which drives the bus on the four slide-switch pins. Every
signal goes out through its pad's output buffer and comes back through the
same pad's input buffer to the adapter, which serves an ELA and an EIO behind a
core manager. SCK runs only during a transfer.

| Pin | Use |
| --- | --- |
| `sw[0]` (A8) | MOSI |
| `sw[1]` (C11, clock-capable) | SCK |
| `sw[2]` (C10) | CS# |
| `sw[3]` (A10) | MISO |
| `led[3:0]` | EIO outputs 3 to 0 |

The board has series resistors between the switches and the FPGA, so the
switches can stay in either position.

The test does not cover an external SPI host, a cable, or another device
sharing MISO.

## Files

| File | Purpose |
| --- | --- |
| `arty_a7_spi_top.v` | Top level: test master, pads, adapter, ELA, EIO |
| `spi_test_master.v` | SPI host controlled over JTAG |
| `arty_a7_spi.xdc` | Pins and the SPI timing constraints |
| `build_spi.py` / `build_spi.tcl` | Non-project Vivado build (`--hdl verilog` or `vhdl` picks the adapter) |
| `spi_link.py` | The SPI port that `SpiRegisterTransport` calls |
| `spi_checks.py` | The checks, shared by the board and the simulation |
| `test_hw_spi.py` | Hardware test |

## Build and run

From the repository root, with Vivado on `PATH` (or `--vivado PATH`) and
`hw_server` running:

```sh
python examples/arty_a7/spi/build_spi.py
python -m pytest examples/arty_a7/spi/test_hw_spi.py -v
```

For the VHDL adapter, build with `--hdl vhdl` and set `FPGACAP_SPI_HDL=vhdl`
for the test. The bitstream is loaded into SRAM only.

The build times every SPI signal to and from its pad at 25 MHz, and stops if a
path fails or if an SPI path was not timed. The test takes about
5 minutes and runs at 1, 5, 12.5 and 25 MHz:

- the first frame after configuration, which also releases the hub's reset
- core discovery
- writes and reads cut off at chosen clocks, an unknown opcode, extra clocks,
  and clocks with CS high
- random EIO words, read back over SPI and also over JTAG
- ELA captures by value and edge, a full-depth capture, and an ELA reset
- in every transfer, MISO driven during read replies and at no other time

Discovery, the full-depth capture and the reset run at 25 MHz only.

## Without a board

`python -m pytest tests/test_arty_spi_rtl.py` runs the same checks on the
design in Icarus Verilog, with smaller counts and without the full-depth
capture.
