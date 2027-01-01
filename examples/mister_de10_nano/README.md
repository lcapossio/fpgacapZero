# MiSTer DE10-Nano logic analyzer

This example adds a 16-bit, 1,024-sample fcapz embedded logic analyzer to a
MiSTer core. The MiSTer menu loads the debug `.rbf`. A PC arms and reads the
analyzer through the DE10-Nano's onboard USB-Blaster II. Virtual JTAG instance
1 provides control and instance 2 provides burst readout.

## Build

Use Python 3.10+, Git, and Quartus Prime Standard or Lite with Cyclone V device
support. Both upstream projects target Quartus Prime 17.0.2. The MiSTer build
guide links to that release. Run from the fpgacapZero checkout.
[Compiling for MiSTer](https://mister-devel.github.io/MkDocs_MiSTer/developer/mistercompile/)

```sh
python examples/mister_de10_nano/build.py template
python examples/mister_de10_nano/build.py nes
```

Pass `--quartus-sh /path/to/quartus_sh` to select the Cyclone V installation
when several Quartus versions are installed. Each run stages a pinned
upstream revision in a fresh subdirectory of `out/` and logs the compiler
output to `quartus.log` there. It prints the paths to the built RBF and matching
`.prob` file. Use `--source /path/to/upstream/repo` to fetch the pin from a
local Git repository. Use `--prepare-only` to inspect the staged sources without
running Quartus.

On Quartus Lite 25.1, a synthesis optimizer failure stopped an NES debug
build. The build completed with `--no-auto-carry-chains`. Use the same setting
for debug and baseline builds when comparing timing or resources.

- `template` samples a free-running counter and video timing flags at 20 MHz.
- `nes` samples the emulated controller latch, read clocks, data, and reset in
  the NES clock domain. The probe map omits the clock rate because the NES PLL
  changes with the region. The default NTSC configuration runs at 21,477,272 Hz.

The NES integration streams samples from the capture RAM through a 16-bit
serializer. It uses the same 256-bit Virtual JTAG scans and retains the control
TAP's register-window readout (`--no-burst`). `build.py` selects the streaming
reader in the staged copy of the fcapz Intel wrapper for NES builds.

Pass `--hdmi-setup-margin` to add 0.20 ns to the setup uncertainty for paths
within the NES HDMI pixel-clock domain. The integration loads this constraint
after the MiSTer SDCs and keeps the pixel clock at its original frequency.
To reproduce the timing-validated NES build under Quartus Lite 25.1std, run
the following from the fpgacapZero checkout.

```sh
python examples/mister_de10_nano/build.py nes --no-auto-carry-chains --hdmi-setup-margin
```

After fitting, run `quartus_sta NES -c NES --multicorner=on` in the staged
build directory to check all four corners.

## Capture

Copy the debug `.rbf` to a cores directory on the MiSTer SD card and load it
from the menu. Keep the matching `.prob` on the PC. Connect the PC to the
DE10-Nano port marked USB-Blaster II. With the fcapz CLI installed and
`quartus_stp` on `PATH`, identify the board and start the Quartus Tcl shell.

```sh
jtagconfig
quartus_stp -s
```

List the full device names in the Tcl shell. For several cables, set `cable`
to the DE10-Nano's cable name in braces before listing its devices.

```tcl
set cable [lindex [get_hardware_names] 0]
foreach device [get_device_names -hardware_name $cable] { puts $device }
exit
```

Use the full name of the `5CSEBA6` FPGA in place of `<fpga-tap>` below. The
DE10-Nano chain can list the HPS first and the FPGA at `@2`.
[MiSTer DE10-Nano JTAG example](https://github.com/MiSTer-devel/Apple-Lisa_MiSTer/blob/main/progress_quartus_handover.md)

```sh
fcapz --backend usb_blaster --tap '<fpga-tap>' --chain 1 probe
```

The probe should report a 16-bit ELA with a depth of 1,024. When several cables
are attached, pass `--hardware` with the same cable name. Pass
`--quartus-stp /path/to/quartus_stp` if it isn't on `PATH`.

From the directory with `Template_fcapz.prob`, capture around a known counter
value. In the trace, check that the counter reaches `0x040` at the trigger
and increments by one each sample, wrapping at `0xfff`.

```sh
fcapz --backend usb_blaster --tap '<fpga-tap>' capture \
  --probe-file Template_fcapz.prob --trigger-mask 0xfff --trigger-value 0x040 \
  --pretrigger 16 --posttrigger 1007 --out template.vcd --format vcd
```

For NES, load an NTSC ROM that polls the controllers. Trigger on a controller
latch transition, then inspect the read clocks and data around it. Use the
matching sample frequency for other video regions when exporting time-based
data.

```sh
fcapz --backend usb_blaster --tap '<fpga-tap>' capture \
  --probe-file NES_fcapz.prob --sample-clock-hz 21477272 \
  --trigger-mode edge_detect --trigger-mask 0x1 \
  --pretrigger 64 --posttrigger 959 --out nes.vcd --format vcd
```

MiSTer replaces the FPGA design on a core switch. Return to the instrumented
core, reconnect any persistent fcapz session, and run `probe` before capturing
again. Use the probe map paired with the newly loaded image.

## Instrument another core

Add [the Intel ELA QIP](../../rtl/fcapz_intel.qip) to the debug project's
`files.qip` with a `QIP_FILE` assignment. Instantiate `fcapz_ela_intel` beside
the signals to observe, using one sample clock domain per analyzer. Reserve
distinct Virtual JTAG indices for its control and burst nodes across the
design. Use a power-on reset and a synchronized reset release for the sample
domain. If you need to capture an emulation reset, probe that signal and use a
separate analyzer reset so the capture can survive it.

Run the same example build with `--baseline` to omit fcapz. Compare the two
`output_files/*.fit.summary` and `*.sta.summary` files to measure resource use
and timing slack. A successful Quartus build generates the image. Loading it
through the MiSTer menu and reading a capture through USB-Blaster are separate
hardware checks.

## Validation

To compare the NES streaming reader with the original burst reader in Icarus
Verilog, run these commands from `examples/mister_de10_nano`. The test covers
all 1,024 samples, ring wraparound, pauses, and a restart at a new address.

```sh
iverilog -g2012 -s mister_fcapz_burst_read_tb -o burst_read_tb.vvp \
  mister_fcapz_burst_read_tb.sv mister_fcapz_burst_read.v ../../rtl/jtag_burst_read.v
vvp burst_read_tb.vvp
```

Quartus Prime Lite 25.1std built both debug images and retained Virtual JTAG
instances 1 and 2. Each capture buffer used two M10K blocks. The Template
debug build reported +0.544 ns worst setup slack. The Template baseline hit
an internal Quartus 25.1 synthesis error.

The NES streaming reader reduced the fitted analyzer from 646.1 to 517.9
ALMs and from 1,445 to 952 registers. All NES builds below used the pinned
revision, the upstream seed of 1, and `--no-auto-carry-chains`. TimeQuest
reported the following HDMI setup slack in nanoseconds.

| NES build | Slow 100 °C | Slow −40 °C | Fast 100 °C | Fast −40 °C |
| --- | ---: | ---: | ---: | ---: |
| Stock | +0.059 | +0.049 | +2.950 | +3.433 |
| Original analyzer | −0.069 | −0.065 | +2.859 | +3.441 |
| Streaming analyzer | +0.159 | **−0.138** | +3.097 | +3.549 |
| Streaming analyzer with 0.20 ns setup margin | +0.350 | +0.107 | +3.015 | +3.434 |

With `--hdmi-setup-margin`, all reported timing checks passed at all four
corners. The fitted analyzer used 498.2 ALMs, 952 registers, and two M10K
blocks. Loading the debug images from the MiSTer menu, capturing over
USB-Blaster II, and switching cores still need a DE10-Nano bench test.
