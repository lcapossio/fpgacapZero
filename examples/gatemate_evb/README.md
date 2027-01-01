# Olimex GateMateA1-EVB Reference Design

This example puts the fpgacapZero ELA on the
[Olimex GateMateA1-EVB](https://www.olimex.com/Products/FPGA/GateMate/GateMateA1-EVB/open-source-hardware),
a board with a Cologne Chip GateMate `CCGM1A1`. The build is all open source:
Yosys, nextpnr-himbaechel and gmpack (Project Peppercorn).

GateMate has no user JTAG in the fabric, so the design uses `fcapz_ela_uart`
(`fcapz_uart_tap` and `fcapz_tap_bridge`). The board's RP2040 runs
[pico-dirtyJtag](https://github.com/phdussud/pico-dirtyJtag), which loads the
FPGA over JTAG and also bridges a USB CDC serial port to the RP2040's UART0.
That UART is wired to two FPGA pins, so the one USB-C cable carries both the
bitstream and the fcapz link. No extra adapter is needed.

## Files

| File | Purpose |
| --- | --- |
| `gatemate_evb_top.v` | Top-level reference design |
| `gatemate_evb.ccf` | Pin constraints for nextpnr-himbaechel |
| `gatemate_evb.sdc` | Clock constraints for nextpnr |
| `gatemate_evb.prob` | Probe map; `build.py` stamps it with the layout ID |
| `sources.txt` | RTL source list |
| `build.py` | Yosys, nextpnr-himbaechel and gmpack build |
| `test_hw_integration.py` | Hardware tests over the serial transport |

## Design Summary

- Target part: `CCGM1A1`
- Clock: 10 MHz board oscillator, used directly as the sample clock and the
  UART bridge clock
- Host link: UART at 1 Mbaud (10 clocks per bit, exact)
- ELA: 16 bits x 1024 samples, one channel, external trigger enabled,
  burst readout over the bridge (`BURST_W=64`)
- `ADDR_BUILD_ID`: the layout ID of `gatemate_evb.prob`, set by `build.py`

| Probe bits | Signal |
| --- | --- |
| `[14:0]` | `counter`: free-running 15-bit counter |
| `[15]` | `button`: user button `FPGA_BUT`, high when pressed |

The button is also the ELA's `trigger_in`. The user LED is on while the ELA is
armed (`armed_out`).

## Board I/O

| Port | Pin | Board net | Source |
| --- | --- | --- | --- |
| `clk_10m` | `IO_SB_A8` | `CLK0`, 10 MHz oscillator (`SX5M10.000M`) | schematic |
| `btn_n` | `IO_SB_B7` | `FPGA_BUT`, 10k pull-up, low when pressed | schematic |
| `led_n` | `IO_SB_B6` | `FPGA_LED`, green LED to 2.5 V, on when low | schematic |
| `uart_rxd` | `IO_SA_A6` | `GPIO12\DBG-UART_TX`: RP2040 GPIO12, UART0 TX | schematic, pico-dirtyJtag |
| `uart_txd` | `IO_SA_B6` | `GPIO13\DBG-UART_RX`: RP2040 GPIO13, UART0 RX | schematic, pico-dirtyJtag |

Sources: the board schematic, `GateMateA1-EVB` Rev. C
([`GateMateA1-EVB_Rev_C.pdf`](https://github.com/OLIMEX/GateMateA1-EVB/blob/main/HARDWARE/GateMateA1-EVB-Rev.C/GateMateA1-EVB_Rev_C.pdf)),
in [OLIMEX/GateMateA1-EVB](https://github.com/OLIMEX/GateMateA1-EVB), and the
[pico-dirtyJtag README](https://github.com/phdussud/pico-dirtyJtag): its
default (`BOARD_PICO`) pins put UART0 TX on GPIO12 and RX on GPIO13, and
JTAG on GPIO16 to GPIO19, as this board wires them.

## Build

Use [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build/releases),
with `yosys`, `nextpnr-himbaechel` and `gmpack` on `PATH`. Tested with
OSS CAD Suite 2026-12-09: Yosys 0.71+220, nextpnr
`nextpnr-0.11.1-147-g4a262a28` and gmpack v1.15. From the repository root:

```sh
python examples/gatemate_evb/build.py
```

The build takes about a minute and writes `build/gatemate_evb/`:
`fcapz_gatemate_evb.bit`, the stamped `gatemate_evb.prob`, `routed.txt`,
`timing.json` and the tool logs. It stops if a clock misses its constraint.
`--seed N` picks another placer seed.

`build.py` passes the layout ID to Yosys as `-DFCAPZ_BUILD_ID=...`.
A generated `fcapz_build_id.vh` ahead of `rtl/` on the include path does not
work with Yosys `read_verilog`: it opens the copy next to the including file
(`rtl/`) first.

## Resources And Fmax

Default build (seed 1), from nextpnr's report:

| Resource | Used | Available |
| --- | ---: | ---: |
| `CPE_LT` (LUT trees) | 2,498 | 40,960 |
| `CPE_FF` (flip-flops) | 1,315 | 40,960 |
| `CPE_ADDF` / `CPE_ADDF2` (adders) | 16 / 258 | |
| `RAM_HALF` (half a `CC_BRAM_40K`) | 1 | 64 |
| GPIO | 5 | 162 |

The sample buffer is one `CC_BRAM_20K`. Yosys maps the design to 1,315
`CC_DFF`, 1,102 LUT cells (`CC_L2T4`, `CC_L2T5`, `CC_LUT1`, `CC_LUT2`) and
532 `CC_ADDF`.

Fmax for five placer seeds; both clocks are constrained at 10 MHz:

| Seed | `sample_clk` (`clk_10m`) | `jtag_clk` (bridge TCK) |
| ---: | ---: | ---: |
| 1 | 51.16 MHz | 24.56 MHz |
| 2 | 56.64 MHz | 25.51 MHz |
| 3 | 52.58 MHz | 25.46 MHz |
| 4 | 53.43 MHz | 24.62 MHz |
| 5 | 53.23 MHz | 23.64 MHz |

The bridge's TCK runs at most at half the fabric clock, 5 MHz here.

## Program And Connect

Load the bitstream into the FPGA's SRAM through the RP2040 with
[openFPGALoader](https://github.com/trabucayre/openFPGALoader):

```sh
openFPGALoader -b olimex_gatemateevb build/gatemate_evb/fcapz_gatemate_evb.bit
```

Then find the RP2040's CDC serial port and probe the ELA:

```sh
pip install -e ".[serial]"    # from the repository root
fcapz list-ports
fcapz --backend serial --serial-port /dev/ttyACM0 probe
```

`probe` reports core id `19521` (`0x4C41`, "LA"), 16 bits x 1024.

## Capture Examples

Trigger on counter value `0x1234` and save a VCD:

```sh
fcapz --backend serial --serial-port /dev/ttyACM0 capture \
    --pretrigger 8 --posttrigger 247 \
    --trigger-value 0x1234 --trigger-mask 0x7FFF \
    --sample-clock-hz 10000000 --format vcd --out counter.vcd
```

Pass `--probe-file build/gatemate_evb/gatemate_evb.prob` to name the probes
and check the layout ID against `ADDR_BUILD_ID` before the capture.

Trigger on the button: `--ext-trigger-mode and` with a value match on bit 15
(`button`) fires when the button is pressed. The capture waits until then.

```sh
fcapz --backend serial --serial-port /dev/ttyACM0 capture \
    --pretrigger 8 --posttrigger 247 \
    --trigger-value 0x8000 --trigger-mask 0x8000 \
    --ext-trigger-mode and \
    --sample-clock-hz 10000000 --timeout 30 --format vcd --out button.vcd
```

## Hardware tests

`test_hw_integration.py` connects over `SerialTapTransport`. Load the
bitstream, then:

```sh
FPGACAP_SERIAL_PORT=/dev/ttyACM0 python -m pytest examples/gatemate_evb/test_hw_integration.py -v
```

It covers the bridge identity (`CMD_INFO`), the ELA identity, the layout ID at
`ADDR_BUILD_ID` against the stamped `.prob`, captures with `+1` checks between
adjacent counter samples (including one that fills all 1024 samples), trigger
position, a register roundtrip and JSON/VCD export. Without
`FPGACAP_SERIAL_PORT`, or without a board answering, the tests skip.
`FPGACAP_SKIP_HW=1` skips them always. `FPGACAP_SERIAL_BAUD` and
`FPGACAP_PROBE_FILE` override the baud rate and the probe map.

The suite has not run on a board yet. It passes against a Verilator model of
this top, with the RTL and with the post-synthesis netlist, whose UART is
bridged to a pseudo-terminal.

## Notes

- `dpram.v` port B reads on the bridge's TCK, port A writes on the sample
  clock. With two clocks Yosys maps the buffer to one `CC_BRAM_20K` with no
  extra logic. On one shared clock, `synth_gatemate` would add read-first
  emulation logic, as GateMate block RAM has no read-first mode.

## More Detail

- Main README quick start: [`../../README.md`](../../README.md)
- RTL integration notes: [`../../docs/04_rtl_integration.md`](../../docs/04_rtl_integration.md)
- Transport notes: [`../../docs/14_transports.md`](../../docs/14_transports.md)
- Another board on the UART bridge: [`../forgix/README.md`](../forgix/README.md)
