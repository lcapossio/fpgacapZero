# Icey rev‑1 ELA and EIO demo

Use Icey’s programming USB‑C port (`USB2`) for both SRAM loading and debug.
Both use FT2232H channel A and the same four SPI traces. After loading, fcapz
uses SPI mode 0 at 1 MHz. The debug cores share logical chain 1.

| SPI signal | FT2232H channel A | FPGA pin |
| --- | --- | --- |
| SCK | ADBUS0 | 15 |
| MOSI | ADBUS1 | 17 |
| MISO | ADBUS2 | 14 |
| CS# | ADBUS3 | 16 |

The onboard W25Q128JV flash shares CS# and MISO. On connect, fcapz checks CDONE
with the FTDI pins set to inputs before driving SPI. It then checks the flash
ID, puts the flash into deep power-down, and verifies that it
releases MISO before attempting a debug read. The FPGA drives MISO only during
a debug read reply. Closing the session wakes the flash. This sequence uses no
flash erase or program commands. [Icey wiring](https://github.com/darshg321/Icey/blob/1a545b1980492242ea84fb85fbb3549ea370b5a1/firmware/README.md#board-notes-from-bring-up) · [W25Q128JV datasheet](https://www.mouser.com/catalog/specsheets/Winbond-Electronics-Corporation_W25Q128JV_Series.pdf#page=45)

| Slot | Core | Signals |
| --- | --- | --- |
| 0 | Tiny ELA (`fcapz_ela_tiny`) | 128 × 8-bit samples at a nominal 12 MHz. Bits `[4:0]` are the counter, bit 5 is SW2 pressed, bit 6 is LED1, and bit 7 is counter pause. |
| 1 | EIO | Input bits `[2:0]` are pause, LED1, and SW2 pressed. Output bit 0 drives LED1, and bit 1 pauses the counter while high. |

The counter advances once per sample and wraps from 31 to 0. Both EIO outputs
power up clear, so the counter starts running with the LED off. The ELA reads
its samples back through the register window on the same chain. The tiny core
supports a single trigger stage with value matching and edge detection.

## Build and load

Run from the fpgacapZero worktree root with Yosys, nextpnr-ice40, and icepack
on `PATH`. The corresponding YoWASP commands also work.

```sh
python examples/icey/build.py
python -m pip install -e '.[spi]'
```

The build writes `examples/icey/out/icey.bin` and leaves the synthesis and
timing reports in the same directory. The design uses the UP5K-SG48's internal
12 MHz oscillator and the rev‑1 SPI, SW2, and LED1 pins. [Icey rev‑1 pinout](https://github.com/darshg321/Icey/blob/1a545b1980492242ea84fb85fbb3549ea370b5a1/firmware/icey.pcf)

The routed demo with the tiny ELA uses 1,062 of 5,280 logic cells, one block
RAM, and six of eight global buffers. The sample clock meets the 12 MHz target.

Plug into Icey's programming port (`USB2`). With the upstream Icey repository
cloned at `../Icey`, set up its Python programmer and USB permissions, then load
the image into SRAM. On Linux, the upstream `firmware/tools/setup.sh` installs
the programmer environment and a udev rule. [Icey firmware setup and programming notes](https://github.com/darshg321/Icey/blob/1a545b1980492242ea84fb85fbb3549ea370b5a1/firmware/README.md#quick-start-linux)

```sh
~/.local/share/icey/venv/bin/python ../Icey/firmware/tools/iceyprog.py sram examples/icey/out/icey.bin
```

The programmer reports `CDONE = 1 -> configured`. Reload SRAM after power-off
or pressing SW3. Rev 1 requires the Icey-specific FTDI pin mapping, and its
flash boot wiring prevents loading this image at power-up. [Icey rev‑1 programming notes](https://github.com/darshg321/Icey/blob/1a545b1980492242ea84fb85fbb3549ea370b5a1/firmware/README.md)

## Read SW2, drive LED1, and capture a waveform

Load this demo's `icey.bin` and wait for the programmer to exit before opening
`icey-spi`. Other Icey bitstreams can drive the shared SPI pins as a master.
CDONE reports that configuration completed. The backend can identify the
demo only after it enables the FTDI SPI outputs. End the debug session before
loading another image or pressing the FPGA reset button (SW3).

The backend opens the FTDI device through PyFtdi and libusb. On Windows,
channel A needs a libusb-compatible driver binding. With multiple FT2232H
devices, use `--spi-url` to select the same channel A URL you supplied to
`iceyprog.py`. In PowerShell, put the last command on one line.

```sh
fcapz --backend icey-spi --no-broker discover --chains 1 --no-bridges
fcapz --backend icey-spi --no-broker eio-write --chain 1 --instance 1 0x1
fcapz --backend icey-spi --no-broker eio-read --chain 1 --instance 1
```

Discovery reports the two managed slots. The write turns on LED1. With SW2
released, the read prints `0x2`. Hold SW2 and repeat the read to get `0x3`.
Writing `0x3` leaves LED1 on and pauses the counter. Write `0x1` again to resume
before running the capture.

```sh
fcapz --backend icey-spi --no-broker --chain 1 --ela-instance 0 capture \
  --trigger-mask 0x1f --trigger-value 0x1f --pretrigger 8 --posttrigger 16 \
  --probe-file examples/icey/icey.prob --format vcd --out examples/icey/out/icey.vcd
```

Open `icey.vcd` in a waveform viewer. The 25 samples show the counter reaching
31 at the ninth sample, wrapping to 0 immediately after. `led` stays high and
`paused` stays low. The probe file assigns signal names to the captured bits.

## Verify without a board

With Icarus Verilog and pytest installed, run `python -m pytest tests/test_icey_demo.py`.
The test drives the RTL SPI pins through the production backend and CLI. It
models the shared flash, checks that it releases MISO during debug, and verifies
EIO and ELA readback across the physical RAM boundary.
