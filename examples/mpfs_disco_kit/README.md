# PolarFire SoC Discovery Kit example

fpgacapZero on the Microchip **PolarFire SoC Discovery Kit** (MPFS-DISCO-KIT,
MPFS095T-1FCSG325E), reached through the device's UJTAG user TAP from the
on-board FlashPro5: directly (`--backend ftdi`) or through OpenOCD.
The design uses the FPGA fabric only; the MSS (the RISC-V processor subsystem)
is left unconfigured.

| Core | Where | What it sees |
|------|-------|--------------|
| ELA, 8-bit × 1024 | UJTAG USER1 (IR `0x20`): registers and burst data | free-running 8-bit counter on the 50 MHz reference clock |
| EIO, 2 in / 6 out | USER1, register offset `0x8000` | in: SWITCH1 / SWITCH2 pressed; out: LED1..LED6 |

LED7 blinks at about 1.5 Hz once the fabric is configured. Holding SWITCH1
resets the sample domain.

Built with Libero SoC 2025.2: about 1,700 4LUTs + 1,400 DFFs (under 2 %) and one
LSRAM, with timing met at 50 MHz.

![FlashPro5 reaches the PolarFire SoC Discovery Kit through UJTAG USER1 (IR 0x20). USER1 carries ELA control, ELA burst readback and EIO registers at 0x8000. USER2 is unused in this build. The EIO reads two switches and drives LED1 through LED6.](architecture.svg)

## Quick start

1. **Build and program** (Libero SoC, ~3 min build plus ~1.5 min programming):

   ```bash
   python examples/mpfs_disco_kit/build.py --program
   ```

   Libero is found on `PATH`, through `$LIBERO_DIR` / `$ACTEL_SW_DIR`, or in
   the usual install folders; `--libero PATH` overrides that. Synthesis needs
   the Synplify licence. If Synplify reports `synplifypro_actel` as unavailable,
   point it at your licence server, for example
   `SNPSLMD_LICENSE_FILE=1702@localhost`.

   Programming goes through the on-board (embedded) FlashPro5. Nothing else may
   hold its JTAG channel at that moment: while fcapz or OpenOCD is attached,
   Libero stops with "No programmer is connected".

2. **Capture** directly through the FlashPro5, with no OpenOCD (Windows or
   Linux, see [Host access](#host-access)):

   ```bash
   fcapz --backend ftdi probe
   fcapz --backend ftdi capture \
       --pretrigger 8 --posttrigger 23 --trigger-value 0x40 --trigger-mask 0xFF \
       --out ramp.vcd --format vcd
   ```

   The ELA samples the board's 50 MHz reference clock.  A VCD's time axis
   counts samples, so the rate does not change it; for a JSON export
   (`--out ramp.json`) add `--sample-clock-hz 50000000`, or the file records
   the 100 MHz default.

   The transport reads the PolarFire IDCODE and picks the IR table and burst
   readout itself. With other FTDI adapters plugged in (an Arty, say), name the
   channel: `--hardware "Embedded FlashPro5 A"`.

   Or through OpenOCD, started with the board config:

   ```bash
   openocd -f examples/mpfs_disco_kit/mpfs_disco_kit.cfg
   fcapz --backend openocd --tap MPFS095T.tap probe
   ```

   A tap name starting with `MPF` selects the PolarFire IR table
   (`OpenOcdTransport.IR_TABLE_POLARFIRE`) and burst readout. In Python:

   ```python
   from fcapz import FtdiMpsseTransport
   from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
   from fcapz.eio import EioController

   t = FtdiMpsseTransport()   # or OpenOcdTransport(tap="MPFS095T.tap",
                              #   ir_table=OpenOcdTransport.IR_TABLE_POLARFIRE, burst=True)
   a = Analyzer(t, chain=1)
   a.connect()
   a.configure(CaptureConfig(pretrigger=8, posttrigger=23, sample_width=8, depth=1024,
                             sample_clock_hz=50_000_000,
                             trigger=TriggerConfig(mode="value_match", value=0x40, mask=0xFF)))
   a.arm()
   print([s & 0xFF for s in a.capture(timeout=10.0).samples])

   eio = EioController(t, chain=1, base_addr=0x8000)
   eio.attach()
   eio.write_outputs(0x15)       # LED1, LED3, LED5
   a.close()
   ```

3. **Hardware tests**, directly or with OpenOCD running:

   ```bash
   FPGACAP_BACKEND=ftdi python -m pytest examples/mpfs_disco_kit/test_hw_integration.py -v
   python -m pytest examples/mpfs_disco_kit/test_hw_integration.py -v   # OpenOCD
   ```

## Host access

The on-board FlashPro5 is an FTDI FT4232H, with JTAG on its channel A
("Embedded FlashPro5 A").

- **`--backend ftdi`** (`FtdiMpsseTransport`) drives channel A through FTDI's
  D2XX library. On Windows that is the driver Microchip already installs for
  the FlashPro5, so fcapz and Libero share the programmer, one at a time:
  disconnect fcapz before programming. On Linux, install FTDI's D2XX library
  and detach `ftdi_sio` from the adapter.
- **OpenOCD:** `mpfs_disco_kit.cfg` uses OpenOCD's stock `ftdi` driver and
  `interface/microchip/embedded_flashpro5.cfg` (OpenOCD 0.12 or later). On
  Linux, OpenOCD opens channel A directly. On Windows, Microchip's FlashPro
  driver owns channel A, so OpenOCD's `ftdi` driver cannot open it ("unable
  to open ftdi device"). Replacing the channel-A driver with WinUSB (for
  example with Zadig) lets OpenOCD in, but then Libero and FlashPro Express
  no longer see the programmer until the Microchip driver is restored.
  Instead, run `fcapz --hardware "Embedded FlashPro5 A" openocd-bridge` and
  point OpenOCD at it: replace the `ftdi` adapter lines of
  `mpfs_disco_kit.cfg` with `adapter driver remote_bitbang`,
  `remote_bitbang host 127.0.0.1` and `remote_bitbang port 3335` (see
  [`openocd-bridge`](../../docs/10_cli_reference.md#openocd-bridge)).

**Validation status:** all 11 hardware tests pass on this board directly over
`--backend ftdi` (in about 2 s), and over OpenOCD through
`fcapz openocd-bridge` on Windows (in about 3 s; the probe's version check
needs a bitstream built from the same release as the host). `mpfs_disco_kit.cfg` itself, OpenOCD's `ftdi` path, has
not yet been run on hardware. Both transports read captures by single-chain
burst: 256-bit scans on IR `0x20` after a `BURST_PTR` write. The wrapper's other
options (`SINGLE_CHAIN_BURST=0`, `EXT_TRIG_EN`, `DECIM_EN` and the rest) are
covered in simulation (`tb/fcapz_ela_polarfire_tb.sv`) but not built for this
board.

## Core-manager variant

![PolarFire SoC Discovery Kit core-manager variant. UJTAG USER1 feeds two ELA slots and two EIO slots. EIO0 drives six LEDs, and EIO1 uses an output loopback.](architecture-manager.svg)

`mpfs_disco_kit_manager_top.v` puts four slots behind one
`fcapz_debug_multi_polarfire` hub on USER1:

| Slot | Core | What it sees |
|------|------|--------------|
| 0 | ELA, 8-bit x 1024, 32-bit timestamps, 4 segments | free-running 8-bit counter |
| 1 | ELA, same shape | that counter XOR `0xA5` |
| 2 | EIO, 8 in / 8 out | in: SWITCH2, SWITCH1, a slow counter; out: LED1..LED6 |
| 3 | EIO, 8 in / 8 out | its own outputs, looped back |

Both ELAs read back through the hub's single-chain burst.

```bash
python examples/mpfs_disco_kit/build.py --variant manager --program
FPGACAP_BACKEND=ftdi python -m pytest examples/mpfs_disco_kit/test_hw_manager.py -v
```

The variant builds as its own Libero project (`libero/mpfs_disco_kit_manager_fcapz/`),
with timing met at about 4,100 logic elements (4 %), and all 10 of its hardware
tests pass over `--backend ftdi`.

## Things to know about PolarFire

- **One UJTAG per device.** The ELA and EIO cannot each have their own
  wrapper; set `EIO_EN=1` on `fcapz_ela_polarfire` and the EIO shares USER1 at
  offset `0x8000`, as this design does.
- **JTAG pins go to top-level ports.** `fcapz_ela_polarfire` has
  `tck_pad_i` / `tms_pad_i` / `tdi_pad_i` / `trstb_pad_i` / `tdo_pad_o`. Wire
  them to top-level ports named for the pins (`TCK`, `TMS`, `TDI`, `TRSTB`,
  `TDO`). Libero binds them to the dedicated JTAG pins, so the PDC leaves them
  out.
- **User IRs.** UJTAG passes IRs 0x10..0x7F to the fabric. On PolarFire SoC
  the MSS debug module answers at 0x10 / 0x11, so the wrappers default to
  0x20 / 0x21. Microchip's CoreJTAGDebug uses 0x55..0x64. The OpenOCD config
  declares the TAP only, with no RISC-V target, so OpenOCD never scans the MSS
  IRs.
- **eNVM.** Programming this fabric-only design replaces whatever the device
  held before, including MSS firmware in eNVM.
- **Readback speed.** A full 1024-sample window reads back in about 3 ms over
  `--backend ftdi`. Over OpenOCD it depends on the adapter path: about
  0.06 s through a `remote_bitbang` bridge on the FlashPro5, against about
  41 s through the register window before burst readout.
- **No initial values.** Libero ignores register initial values on PolarFire
  (Synplify warns "User-specified initial value ... is being ignored"), so
  registers that rely on them power up random. The tops therefore take their
  power-on reset from the `INIT` primitive's `FABRIC_POR_N` (what
  `PF_INIT_MONITOR` wraps), and the manager top also drives the hub's
  `hub_por` from it: without it the hub cannot tell power-up from a later
  SWITCH1 reset, and could start with garbage in `MGR_OWNER`, `MGR_ACTIVE`
  and the burst state. The manager's epochs keep their meaning (odd while a
  reset is held) whatever they power up to.
- **Second chain.** The wrapper keeps burst data on USER1
  (`SINGLE_CHAIN_BURST=1`, the default). IR `0x21` (USER2) is used only by a
  `SINGLE_CHAIN_BURST=0` build.

## Files

| File | Purpose |
|------|---------|
| `mpfs_disco_kit_top.v` | top level: counter probe, ELA + shared-chain EIO, LEDs, JTAG pins |
| `mpfs_disco_kit_io.pdc` | pins and bank voltages, from Microchip's Discovery Kit reference design |
| `mpfs_disco_kit.sdc` | 50 MHz reference clock, 6 MHz TCK, asynchronous clock groups |
| `build_mpfs_disco_kit.tcl` | Libero batch flow (project under `libero/`, git-ignored) |
| `program_mpfs_disco_kit.tcl` | programs the last build through FlashPro |
| `build.py` | finds Libero and runs the two scripts |
| `mpfs_disco_kit.cfg` | OpenOCD: embedded FlashPro5, MPFS095T TAP only |
| `test_hw_integration.py` | hardware tests (skipped with `FPGACAP_SKIP_HW=1`) |
| `mpfs_disco_kit_manager_top.v` | core-manager variant: two ELAs and two EIOs behind one hub |
| `test_hw_manager.py` | hardware tests for the core-manager variant |
