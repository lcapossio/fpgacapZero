# KV260 deep capture buffer bring-up

Hardware check for `fcapz_dcb`, the deep capture buffer, on the AMD
Kria KV260 (Zynq UltraScale+ `xck26`). A 256 KB block RAM in the PL stands
in for external memory, so the board's PS DDR, which belongs to whatever
runs on the PS, is never touched. The recorder, the interconnect and the
readback path are the same ones a DDR design uses; only the memory slave
differs.

| Chain | Core |
| --- | --- |
| USER1 | `fcapz_ela`, 16-bit, `EXT_TRIG_EN=1`: its `trigger_out` triggers the recorder |
| USER2 | `fcapz_dcb` register seam (16-bit samples, 32-bit AXI, 16-beat bursts, XPM FIFO) |
| USER4 | `fcapz_ejtagaxi`: reads the ring back with its streaming read |

The recorder (master s0) and the bridge (master s1) share the block RAM
through `fcapz_axi_interconnect`. Every clock is `pl_clk0`; the probe is a
free-running 16-bit counter that the ELA and the recorder both see, so every
stored sample can be checked.

## Files

| File | Purpose |
| --- | --- |
| `kv260_dcb_top.v` | Top level: PS clock, ELA, recorder seam, bridge |
| `dcb_demo_core.v` | Recorder, interconnect and block RAM (simulates as is) |
| `axi4_bram.v` | AXI4 slave over one block RAM |
| `dcb_demo_sim.v` | Simulation top: the real ELA driving the core |
| `kv260_dcb.xdc` | BSCAN TCK clock and clock groups |
| `build.tcl` | Vivado batch build; fails if timing is not met |
| `test_hw_dcb.py` | Hardware test |
| `kv260_dcb_ps_top.v` | PS-DDR variant: the ring in the PS DDR, through HP0 |
| `create_ps_hp_bd.tcl` | PS block design of the PS-DDR variant |
| `kv260_ela_deep_ps_top.v` | Deep-ELA variant: one `fcapz_ela_deep` recording into the PS DDR |
| `test_hw_ela_deep.py` | Hardware test of the deep-ELA variant |
| `ps_init_jtag.tcl` | Starts the PS over JTAG, with no SD card or Linux, for the PS-DDR variants |
| `kv260_ps_hp_psu_init.tcl` | Written by `build.tcl`: Vivado's PS setup for the PS-DDR block design |
| `board/dcb_buffer.py` | With Linux: holds a CMA buffer for the ring |
| `board/dcb_check.py` | With Linux: checks the ring from the Linux side |

The PS block design is the KV260 reference design's
(`examples/kv260/create_ps_bd.tcl`).

## Simulate

```bash
python sim/run_cocotb_dcb_demo.py
```

The test arms the recorder, triggers the ELA on a counter value, and checks
that the sample stored at `TRIG_IDX` is that value (the recorder's
`ALIGN_DEFAULT=3` against a real ELA), before and after the ring wraps.

## Build and run

```bash
vivado -mode batch -source examples/kv260_dcb/build.tcl
PYTHONPATH=host python examples/kv260_dcb/test_hw_dcb.py
```

The test programs the bitstream through `hw_server`, then records,
reading each ring back over JTAG:

1. ELA-triggered, over the whole 256 KB: consecutive samples, the sample at
   `TRIG_IDX` equals the ELA's trigger value, and the ELA's own capture
   matches the recorder's samples around it.
2. At least ten runs into a 4 KB ring at a nonzero base, alternately ended
   by a forced `TRIGGER` and by `ABORT`. The ring is filled with a poison
   pattern before each run, so only fresh samples pass; the words just
   outside the ring stay unchanged, `RUN_COUNT` steps by one, the run's
   `RUN_GEN`, `RUN_OWNER` and launched ring read back as armed, and runs of
   both kinds must end on a partly filled bus beat.
3. An `ARM_IF` at a `SEQ` value a settings write has passed is refused and
   starts nothing; then an aborted run over the whole ring, after an
   `ABORT_IF` naming another run was refused: the flushed samples are
   consecutive.

Loading this bitstream replaces the PL image of whatever the board was
running.

## Resource use

`fcapz_dcb` itself, from the routed builds (Vivado 2025.2), including its
async FIFO but not its register seam (`jtag_reg_iface`, about 215 LUTs):

| Image | Samples | AXI port | LUTs | FFs | Block RAM |
|---|---|---|---|---|---|
| PL BRAM ring | 16-bit, 100 MHz | 32-bit | 1049 | 1547 | 1 RAMB18 |
| PS DDR (HP0) | 16-bit, 100 MHz | 128-bit | 1247 | 1825 | 2 RAMB36 |

The PS-DDR image also carries Vivado's SmartConnect to the HP port, about
3500 LUTs, which is bigger than the recorder. Capture uses about an eighth
of the 128-bit port at these settings; reading the ring back over JTAG
(about 0.9 MB/s) is the slow part.

## Starting the PS without Linux

The PS-DDR and deep-ELA variants put the ring in the PS DDR, so the PS has
to be running and the ring has to sit in memory nothing else uses.
`ps_init_jtag.tcl` does both with only a KV260, its USB cable and Vivado:
no SD card, boot firmware or Linux. With `hw_server` running:

```bash
vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs deep
xsdb examples/kv260_dcb/ps_init_jtag.tcl
```

The script switches the boot mode to JTAG and resets the PS, so the boot
ROM loads nothing. Then it runs the design's own `psu_init` (written by
`build.tcl`): the PLLs, `pl_clk0` at the 200 MHz the design is built for,
the DDR, and HP0's 128-bit width. It removes the PS-PL isolation, and
checks a word of DDR. The CPUs stay in reset, so no software and no cache
touches the DDR: the ring can sit anywhere in the low 2 GB the HP port
maps, for example 4 MB at `0x10000000`. Program the PL afterwards; the
tests do it.

The script acts only on the PS of the cable whose chain holds an `xck26`,
so other boards on the same `hw_server` are left alone. With more than
one KV260, set `JTAG_CABLE_SERIAL`. Whatever the board was running is
gone until its next power cycle.

Status: tested this way on a KV260. Both hardware tests below pass with a
4 MB ring at `0x10000000`, and so does the deep-ELA CLI example.

## PS-DDR variant

Status: hardware-tested on a KV260 in two ways:

- after `ps_init_jtag.tcl`, with no Linux and `pl_clk0` at 200 MHz: all
  checks of the test pass;
- under Linux 6.12, with `pl_clk0` at 100 MHz (set by the boot firmware):
  a 4 MB ring in CMA took 16-bit samples at a nominal 200 MB/s through the
  128-bit HP0 port, with no overflow and no AXI write error, and was read
  back at about 930 KB/s over EJTAG-AXI. All checks of the test pass,
  including the Linux-side ones below.

`kv260_dcb_ps_top.v` keeps the same cores but puts the ring in the PS
DDR. The recorder writes 128-bit beats (16-beat bursts, up to 8 in flight)
into `S_AXI_HP0_FPD` through an AXI SmartConnect, and the bridge reads the
ring back over the same port. Both masters see only the low 2 GB of DDR, at
its physical addresses.

| Chain | Core |
| --- | --- |
| USER1 | `fcapz_ela`, as above |
| USER2 | `fcapz_dcb` (16-bit samples, 128-bit AXI, XPM FIFO) |
| USER4 | `fcapz_ejtagaxi`, reading the DDR |

The recorder writes wherever it is told to, so the ring has to sit in
memory nothing else uses. After `ps_init_jtag.tcl` that is any DDR below
2 GB:

```bash
vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs ddr
xsdb examples/kv260_dcb/ps_init_jtag.tcl
PYTHONPATH=host python examples/kv260_dcb/test_hw_dcb.py \
    --ddr --mem-base 0x10000000 --mem-size 4M
```

### With Linux running

To keep the board's Linux, let it lend the memory instead.
`board/dcb_buffer.py` takes that memory from a CMA DMA heap (`/dev/dma_heap/...`), finds its physical address,
and holds it until it is stopped. It needs no reboot and no device-tree
change, only a kernel with a CMA heap. Copy it to the board and run it as
root, detached so a dropped SSH session cannot free the memory; it prints
the ring's `base` and `size`:

```bash
sudo setsid python3 dcb_buffer.py --size 4M --json /tmp/dcb.json &
```

The HP port is not coherent with the CPU caches, and the heap does no cache
maintenance for a buffer no device uses. Otherwise a dirty line evicted
later could land on recorded data. The helper writes a marker into the
first 16 bytes of every page, evicts the caches by reading a scratch buffer
many times their size, and checks through `/dev/mem` (uncached) that every
marker, and the kernel's zero fill around it, has reached DRAM. That also
tells it where the buffer is. The eviction is a workaround, checked but not
guaranteed: a production design should let the kernel own the buffer
through a driver that does the cache maintenance. The helper also refuses
to run unless HP0's AFI width reads 128 bits (see below).

Then, with the helper still running:

```bash
vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs ddr
PYTHONPATH=host python examples/kv260_dcb/test_hw_dcb.py \
    --ddr --mem-base <base> --mem-size 4M
```

The bridge reads the ring through the same SmartConnect and HP port the
recorder writes through, so a write to the wrong physical address could
still read back right. To rule that out, copy `board/dcb_check.py` to
the board as well and give the test the command that runs it there:

```bash
PYTHONPATH=host python examples/kv260_dcb/test_hw_dcb.py --ddr \
    --board-cmd "ssh root@<board> python3 /tmp/dcb_check.py --json /tmp/dcb.json"
```

The ring then comes from the helper's JSON. Before recording, the test reads
the helper's page markers through the PL, at one address per address bit
and per 128 KB (the counter's period); after the ELA run, Linux reads the
whole ring through `/dev/mem` and compares every sample. Start the helper
afresh for each such run: the first recording overwrites its markers.

The `dcb-*` CLI commands take the same ring: `--base` is the `base` in the
helper's JSON (it changes from one start of the helper to the next), and
`--size` its `size`, in bytes. For example, an ELA-triggered run that
saves 1000 samples each side of the trigger:

```bash
fcapz --tap xck26 dcb-capture --base <base> --size <size> \
    --posttrigger 100000 --ela-trigger-value 0x1234 --wait-full \
    --out deep.vcd --pre 1000 --post 1000
```

Without Linux, use any free DDR instead, for example `--base 0x10000000
--size 0x400000`.

Stop the
helper only once the recorder is idle (`dcb-abort` if needed): after that the
kernel may hand the memory to anyone.

Under Linux the PS keeps the HP port's AFI width that the last PL loader
set, and loading a bitstream over JTAG does not change it. This design
assumes 128 bits, which is what most KV260 PL images use; the helper reads
the width registers and stops if they say otherwise. `ps_init_jtag.tcl`
sets 128 bits itself.

Loading this bitstream replaces the PL image of whatever the board was
running. Stop anything that uses the PL, and its DMA, first.

## Deep-ELA variant

Status: hardware-tested on a KV260. `test_hw_ela_deep.py` and a
`dcb-capture --deep-ela --wait-full` from the CLI both passed in two ways:
after `ps_init_jtag.tcl`, with no Linux and `pl_clk0` at 200 MHz, and under
Linux, with `--board-cmd` and `pl_clk0` at 100 MHz (set by the boot
firmware). The build (Vivado 2025.2) meets timing with WNS +0.791 ns
against its 200 MHz `pl_clk0` constraint.

`kv260_ela_deep_ps_top.v` is the PS-DDR design with one core where that
has two: [`fcapz_ela_deep`](../../docs/05_ela_core.md#deep-capture-fcapz_ela_deep),
an ELA trigger engine whose samples go only to its built-in recorder.
Both answer on USER1, the ELA at its usual registers and the recorder at
`0x7F00`; the recorder's ARM arms the ELA, and the recorder marks the
sample the ELA's trigger fired on.  To put a deep ELA in your own design,
start from the templates in [`examples/ela_deep`](../ela_deep/README.md).

![KV260 deep capture design. hw_server reaches the PL TAP over the carrier's USB-JTAG. USER1 carries the fcapz_ela_deep register bus, and USER4 the fcapz_ejtagaxi bridge. The deep ELA records a 16-bit counter and writes 128-bit bursts through a SmartConnect and S_AXI_HP0_FPD into the PS DDR, where the ring sits in any free DDR after ps_init_jtag.tcl has started the PS without Linux, or in a CMA buffer that Linux lends; the bridge reads it back over the same path. The probe, the capture side and the AXI side run on pl_clk0, 200 MHz after ps_init_jtag.tcl and 100 MHz in the Linux test; the register buses run on TCK.](architecture.svg)

The box at the bottom of the diagram lists the other two builds.

| Chain | Core |
| --- | --- |
| USER1 | `fcapz_ela_deep` (16-bit samples, 128-bit AXI, XPM FIFO) |
| USER4 | `fcapz_ejtagaxi`, reading the DDR |

Routed, the whole core takes 1530 LUTs, 2429 FFs and 2 RAMB36 (the
recorder's FIFO). Its ELA part takes 287 LUTs and 603 FFs, and no block
RAM or LUTRAM, and nothing in it is readable sample storage. Most of
those flops are the trigger settings, their clock-crossing copies and the
delay and holdoff counters, and about 60 are the stub window's pointers
and counts. The edge trigger keeps the previous sample to compare with.

```bash
vivado -mode batch -source examples/kv260_dcb/build.tcl -tclargs deep
xsdb examples/kv260_dcb/ps_init_jtag.tcl
PYTHONPATH=host python examples/kv260_dcb/test_hw_ela_deep.py \
    --mem-base 0x10000000 --mem-size 4M
```

With Linux running, start the same CMA helper as for the PS-DDR variant
and pass `--board-cmd "ssh root@<board> python3 /tmp/dcb_check.py --json
/tmp/dcb.json"` instead of `--mem-base` and `--mem-size`. The test checks
the following. The ELA has no window of its own to compare with,
so each check is against the trigger condition:

- a value-match trigger taken only once the ring is full
  (`--wait-full`) marks the trigger value after a whole ring of history,
  and the ring counts up without a gap (read back over the bridge, and
  with `--board-cmd` also by Linux);
- a trigger delay marks the value plus the delay;
- an edge trigger marks a sample where the bit changed;
- back-to-back runs each mark their own trigger value;
- an ELA write after a controller read `SEQ` refuses its `ARM_IF`, and
  ELA `CTRL` writes are dropped.

From the CLI:

```bash
fcapz --tap xck26 dcb-capture --deep-ela --base 0x10000000 --size 0x400000 \
    --posttrigger 100000 --ela-trigger-value 0x1234 --wait-full \
    --out deep.vcd --pre 1000 --post 1000
```

Under Linux, `--base` and `--size` are the helper's `base` and `size`.
