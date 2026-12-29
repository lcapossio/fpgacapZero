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

`--vivado` only affects the build: the test also needs `xsdb`, from the same
folder as `vivado`, on `PATH`.

For the VHDL adapter, build with `--hdl vhdl` and set `FPGACAP_SPI_HDL=vhdl`
for the test. The bitstream is loaded into SRAM only.

The build times every SPI signal to and from its pad at 25 MHz, and limits the
delay of the crossings between unrelated clocks. It stops if setup, hold or
pulse width fails, or if one of these paths was not timed. The test takes a few
minutes and runs at 1, 5, 12.5 and 25 MHz:

- the first frame after configuration, which must show one release of the hub's
  reset
- core discovery
- writes and reads cut off at chosen clocks, an unknown opcode, extra clocks,
  and clocks with CS high
- random EIO words, read back over SPI and also over JTAG
- ELA captures by value and edge, a full-depth capture, and an ELA reset
- in every transfer, the adapter's MISO enable on during the read reply and at
  no other bit, and off again before the next transfer

The board test sees the enable signal, not the pad: a released MISO takes the
level of its slide switch. The simulation has a pull-up and checks the pad too.

Discovery, the full-depth capture and the reset run at 25 MHz only.

## Without a board

`python -m pytest tests/test_arty_spi_rtl.py` runs the same checks on the
design in Icarus Verilog, with the Verilog adapter at 25 and 10 MHz, smaller
counts and no full-depth capture. It also breaks the design in several ways and
requires the checks to notice.
