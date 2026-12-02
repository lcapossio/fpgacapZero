# Soan Papdi Tiny ELA and EIO demo

This demo targets the original Soan Papdi with the iCE40UP5K-SG48 and onboard
12 MHz clock. The board's USB-C port supplies power and loads the bitstream
through DFU. The default image uses a 3.3 V USB-to-UART adapter for live debug
at 115200 baud, 8N1. The [native USB build](#native-usb-debug) exposes a
CDC-ACM serial port when built with the board's USB pin constraints.

| Slot on virtual chain 1 | Core | Signals |
| --- | --- | --- |
| 0 | Tiny ELA | 128 samples × 8 bits at 12 MHz. Bits `[4:0]` are the counter, bit 5 is DIP switch A0, bit 6 is LED D0, and bit 7 is pause. |
| 1 | EIO | Input bits `[2:0]` report pause, D0, and the raw A0 pin level. Output bit 0 drives D0 and bit 1 pauses the counter. |

D0 starts off and the counter runs from 0 to 31, then wraps. The host reads
ELA samples through the register window on the same chain. Tiny ELA uses one
masked value or change trigger and supports pre- and post-trigger samples.
The host rejects trigger delay and holdoff settings for this core.

## Build and program

From the repository root, with Yosys, nextpnr-ice40, and icepack on `PATH`, run:

```sh
python examples/soan_papdi/build.py
python -m pip install -e '.[serial]'
```

The build writes `examples/soan_papdi/out/soan_papdi.bin` and leaves the synthesis
log and 12 MHz timing report in the same directory. The bitstream was built with
OSS CAD Suite `20260810` using Yosys `0.68+40` and nextpnr `0.11-1-g62e659ed`.
The routed UART design meets the 12 MHz target and uses 1,564 logic cells, one block
RAM, and six global buffers.

Connect the board's USB-C port and enter DFU mode. Hold **PROG**, press and
release **RESET**, then release **PROG** after the white S0 LED goes out.
The board should appear in `dfu-util -l` as `1d50:6146`. Upload to alternate
setting 0, then press and release **RESET** to run the image.
[Board programming guide](https://pyjamacafe.com/posts/soanpapdi-setup/#uploading-bitstream-to-the-board) · [Official Apio programmer configuration](https://github.com/hardik1975/soan-papdi-examples/blob/c78a577c7ec8d118ae5bd8bc7c5ec284720e09b8/01-servo-sweep/_build/default/scons.params)

```sh
dfu-util -d 1d50:6146 -a 0 -D examples/soan_papdi/out/soan_papdi.bin
```

## Wire the debug adapter

Use a USB-to-UART adapter with **3.3 V logic**. Power the board through USB-C
and leave the adapter's VCC pin disconnected.

| USB-UART adapter | Soan Papdi header | FPGA pin |
| --- | --- | --- |
| TXD | IO0, FPGA receive | 28 |
| RXD | IO1, FPGA transmit | 27 |
| GND | GND | |

The demo also uses the onboard 12 MHz clock on pin 35, A0 on pin 6, and D0
on pin 31. [Board designer's pin assignments](https://github.com/streetdogg/icestudio/blob/3398b694f7d8eeda47fae37067a66f011ce22880/app/resources/boards/Soan-Papdi/pinout.pcf) · [Official board examples](https://github.com/hardik1975/soan-papdi-examples)

## Native USB debug

The native image uses the same USB-C cable for DFU and live debug. The FPGA
uses a PLL to sample USB at 48 MHz, then passes CDC-ACM bytes to the TAP
bridge at 12 MHz. Windows 10 and 11 bind `usbser.sys` to the runtime interface.
[Windows USB serial driver](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/usb-driver-installation-based-on-compatible-ids)

A complete PCF must contain the 12 MHz `clk` pin 35, `a0` pin 6, `d0` pin 31,
and verified assignments for `usb_dp`, `usb_dn`, and `usb_pullup`. The wrapper
drives the pull-up pad high to source D+ through an external 1.5 kΩ resistor
and leaves the pad high impedance when detached. Check that the board's
pull-up circuit matches this arrangement. The public board diagram omits the
three USB nets, so the build takes the PCF as an explicit input.
[Board pin diagram](https://github.com/hardik1975/soanpapdi-docs/blob/767474f3b6d60e3eae7cd2860965e5c1426e0f22/content/docs/hardware-overview-media/images/soan-papdi-pin-diagram.png)

USB descriptors and TAP replies passed in simulation. In a placement trial
on the UP5K-SG48, nextpnr reported a 48 MHz timing failure. The upstream CDC
core uses multicycle constraints that the current nextpnr flow cannot apply.
The build removes the previous image when it starts and publishes a new image
after packing succeeds.

Supply a USB VID:PID assigned for your use and distinct from the board's DFU
identity. `1209:0001` is shared and reserved for private testing.
[Test PID terms](https://pid.codes/1209/0001/)

### Build with Synplify Pro and iCEcube2

Install iCEcube2 with a license that supports the Synplify flow and put
`tclsh` on `PATH`. Set `LM_LICENSE_FILE` to your iCEcube2 license file or
server. Run this from the repository root with a verified board PCF using
`set_io <port> <pin>` assignments for the six ports listed above.
[iCEcube2 command-line guide](https://www.latticesemi.com/view_document?document_id=53168#page=177)

```sh
python examples/soan_papdi/synthesize_usb.py --icecube2 "/path/to/iCEcube2" --usb-pcf verified-board.pcf --usb-id 1209:0001
```

Use `--usb-pcf examples/soan_papdi/usb_bitsy_v0_trial.pcf` to reproduce
the Bitsy v0 pinout trial. Verify those USB connections on the Soan Papdi
board before programming an image built with that file.
[Nitro Bitsy v0 pin assignments](https://github.com/no2fpga/no2bootloader/blob/37dda02fba084f85f6da31ee228d3bbabbb91add/gateware/ice40/data/top-bitsy-v0.pcf#L7-L10)

The script uses the Synplify wrapper bundled with iCEcube2. To select a
standalone Synplify batch executable, also pass `--synplify`. Synplify
reads the upstream setup and hold constraints with the 48 MHz USB and
12 MHz application clocks. The iCEcube2 backend consumes the forwarded
`.scf` beside the EDIF and uses its multicycle exceptions for setup analysis.
The script prints the paths to the generated `soan_papdi_usb.bin` and
post-route timing report. It requires results for the 12 MHz application,
48 MHz USB, and 6 MHz TAP clocks, with timed crossings between the
application clock and both other clocks. Pass `--timing-allow-fail` to
publish a diagnostic bitstream with reported violations. Review setup and
hold timing before programming the board.
[Upstream timing constraints](https://github.com/ulixxe/usb_cdc/blob/6798bf42d43be81368d4e5e2c26b262b41e9fb6a/examples/common/synplifypro/usb_cdc.sdc)
· [iCEcube2 multicycle timing](https://www.latticesemi.com/api/document/download?id=44573#page=9)

To prepare the Synplify project only, run the script with just `--usb-id`.
Add `--synplify /path/to/synplify_pro` for standalone synthesis. Synplify
writes the objects matched by the upstream selectors to `mylog.txt`.

### Build and upload with nextpnr

Enter DFU using the buttons, then run the build and conditional upload. Use
this command in a POSIX shell.

```sh
python examples/soan_papdi/build.py --usb-pcf verified-board.pcf --usb-id 1209:0001 && \
  dfu-util -d 1d50:6146 -a 0 -D examples/soan_papdi/out/usb/soan_papdi_usb.bin
```

In PowerShell, check the command status before uploading.

```powershell
python examples/soan_papdi/build.py --usb-pcf verified-board.pcf --usb-id 1209:0001
if ($? -and $LASTEXITCODE -eq 0) {
    dfu-util -d 1d50:6146 -a 0 -D examples/soan_papdi/out/usb/soan_papdi_usb.bin
}
```

After **RESET**, use `fcapz list-ports` and select the board's virtual COM port.
The commands below work with that port. The baud setting is CDC line coding
for the USB image.
Physical USB enumeration still needs verification on the board.

## Drive D0, read A0, and capture the counter

Run `fcapz list-ports` and select the debug serial port. The commands below
use `port=/dev/ttyUSB0` in a POSIX shell. In PowerShell, set `$port = 'COM7'`
with your adapter's `COM` number and run the same `fcapz` commands.

```sh
port=/dev/ttyUSB0
fcapz --backend serial --serial-port "$port" --baud 115200 discover --chains 1 --no-bridges
fcapz --backend serial --serial-port "$port" --baud 115200 eio-write --chain 1 --instance 1 0x1
fcapz --backend serial --serial-port "$port" --baud 115200 eio-read --chain 1 --instance 1
```

Discovery lists the manager, ELA slot 0, and EIO slot 1. Writing `0x1`
lights D0. Toggle A0 and repeat the read to see bit 0 change between `0x2`
and `0x3`. Writing `0x3` leaves D0 lit and pauses the counter. Write `0x1`
again to resume before capturing.

```sh
fcapz --backend serial --serial-port "$port" --baud 115200 --chain 1 --ela-instance 0 capture --trigger-mask 0x1f --trigger-value 0x1f --pretrigger 8 --posttrigger 16 --probe-file examples/soan_papdi/soan_papdi.prob --format vcd --out examples/soan_papdi/out/soan_papdi.vcd
```

Open the VCD in a waveform viewer. The ninth of 25 samples has `counter=31`
and the next has `counter=0`. `led` stays high, `paused` stays low, and `a0`
shows the switch level.

## Verification

With Icarus Verilog and pytest, run
`python -m pytest tests/test_soan_papdi_demo.py tests/test_soan_papdi_usb_demo.py`.
The tests use the actual CLI and serial transport against the demo's simulated
UART pins. The first register read after reset runs at 115200 baud. Discovery,
A0 and D0, pause and resume, and ELA sample ordering use an accelerated UART
rate. The USB test drives simulated D+ and D− pins to verify line-coding
readback, control IN retransmissions, and queue resets. Decoder warnings
fail the simulation. The build tests cover timing, routing, and packing failures.

The board's DFU upload and live I/O still need physical verification. To run
the hardware smoke test after programming, set `FPGACAP_SOAN_PAPDI_PORT` to your
adapter port and run `python -m pytest -m hw examples/soan_papdi/test_hw_integration.py`.
