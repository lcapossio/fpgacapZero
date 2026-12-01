# Icey rev‑1 ELA and EIO demo

Use Icey’s programming USB‑C port to load the demo and debug it. The FT2232H’s
channel A loads FPGA SRAM. Channel B carries the fpgacapZero serial TAP at
115200 baud, 8N1. Both debug cores share virtual chain 1.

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
python -m pip install -e '.[serial]'
```

The build writes `examples/icey/out/icey.bin` and leaves the synthesis and
timing reports in the same directory. The design uses the UP5K-SG48's internal
12 MHz oscillator and four pins from the rev‑1 constraints. [Icey rev‑1 pinout](https://github.com/darshg321/Icey/blob/1a545b1980492242ea84fb85fbb3549ea370b5a1/firmware/icey.pcf)

The routed demo with the tiny ELA uses 1,575 of 5,280 logic cells, one block
RAM, and six of eight global buffers. Both routed clocks meet the 12 MHz target.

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

Run `fcapz list-ports` and use the FT2232H **channel B** port. It is often
`/dev/ttyUSB1` on Linux and a `COM` port on Windows. The example uses a POSIX
shell. In PowerShell, set `$port = 'COM7'` with your board's port and put the
last command on one line.

```sh
port=/dev/ttyUSB1
fcapz --backend serial --serial-port "$port" --baud 115200 discover --chains 1 --no-bridges
fcapz --backend serial --serial-port "$port" --baud 115200 eio-write --chain 1 --instance 1 0x1
fcapz --backend serial --serial-port "$port" --baud 115200 eio-read --chain 1 --instance 1
```

Discovery reports the two managed slots. The write turns on LED1. With SW2
released, the read prints `0x2`. Hold SW2 and repeat the read to get `0x3`.
Writing `0x3` leaves LED1 on and pauses the counter. Write `0x1` again to resume
before running the capture.

```sh
fcapz --backend serial --serial-port "$port" --baud 115200 --chain 1 --ela-instance 0 capture \
  --trigger-mask 0x1f --trigger-value 0x1f --pretrigger 8 --posttrigger 16 \
  --probe-file examples/icey/icey.prob --format vcd --out examples/icey/out/icey.vcd
```

Open `icey.vcd` in a waveform viewer. The 25 samples show the counter reaching
31 at the ninth sample, wrapping to 0 immediately after. `led` stays high and
`paused` stays low. The probe file assigns signal names to the captured bits.

## Verify without a board

With Icarus Verilog and pytest installed, run `python -m pytest tests/test_icey_demo.py`.
The test drives the RTL UART pins through the production serial backend and CLI,
checks the first register read after reset, and verifies EIO and ELA readback.
