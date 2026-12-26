# AXI attachment for fpgacapZero

## ELA

Instantiate `fcapz_ela_axi` in Verilog or VHDL. It has AXI4-Lite control and
read-only AXI4 sample ports. For independent access, map each port to its own
64 KiB region, or connect the sample port directly to a DMA master as the
Arty examples do.

The control port uses the same [ELA register offsets](register_map.md#regmap-ela-user1)
as the JTAG and UART wrappers, including `STATUS` at `0x0008`. The AXI
wrapper also exposes the ownership registers when `LOCK_EN=1`. Control
accesses must be word aligned, and writes require all four byte strobes. Other
accesses return `SLVERR` and leave the registers unchanged.

The bare ELA core defaults to `SPLIT_DATA_PORT=0`, so the JTAG and UART
wrappers use the shared register bus for DATA window reads. `fcapz_ela_axi`
always sets `SPLIT_DATA_PORT=1` and serves the DATA window through its
separate sample port. A CPU or host bridge can read that port directly.
The control port answers a DATA window read with `SLVERR`, so a master that
was not given the sample port's address gets an error instead of zeros.
For control-only use, tie the sample interface inputs to idle values with
`ARVALID` held low. This leaves control and status accessible. Capture
readback still requires a master on the sample port.

The wrapper takes the core's build parameters except `RLE_W`, `WIDE_TRIG`,
`READBACK_RAM` and `BUILD_ID`, which keep the core's defaults: no run-length
capture, a trigger compare on the low 32 probe bits only, and as build ID the
one in `fcapz_build_id.vh` in Verilog and 0 in VHDL.

`AXI_ADDR_W` must be at least 8 to reach the control registers, and at least
16 with `LOCK_EN=1`, because the ownership registers end the 64 KiB aperture.
A smaller value stops the build, in VHDL also in Vivado, which skips VHDL
assertions by default.

Both AXI ports use `axi_clk`, and `sample_clk` clocks capture. Either reset
resets both sides of the capture logic. The AXI transaction state resets
only with `axi_rst`. A sample-only reset preserves responses already
presented and completes invalidated requests with `SLVERR`. New requests
wait until capture reset releases.

`sample_rst` may change at any time, but the AXI outputs change only on
`axi_clk` edges, so the control side enters reset two or three cycles after
`sample_rst` rises. The sample side follows one cycle later, once every sample
read in progress has been failed, so no read returns samples that the reset
overwrote as good data. A write answered `OKAY` before the control side enters
reset is lost, like one made just before `sample_rst`. After a reset, let the sample clock run for a few
cycles before writing `ARM` or `RESET`
(see [CTRL](register_map.md#regmap-ela-user1)).

### Clock constraints

With one clock for `axi_clk` and `sample_clk`, nothing is needed. With two,
only the control toggles and status bits cross through synchronizer flops. The
capture settings, and the counts and positions read back after a capture,
cross as multi-bit bundles: they hold still while a synchronized toggle
announces them, and must arrive before it does. Bound every path between the
two clocks to one period of the faster one, here 10 ns:

```tcl
set axi_clk    [get_clocks axi_clk]
set sample_clk [get_clocks sample_clk]
set_max_delay -datapath_only -from $axi_clk    -to $sample_clk 10.0
set_max_delay -datapath_only -from $sample_clk -to $axi_clk    10.0
```

`set_clock_groups -asynchronous` between the two clocks takes precedence over
these bounds and leaves the bundles untimed, so do not use both. The Arty
examples use clock groups only: their clocks are slow enough (100 MHz and 76.9 MHz)
that the routes stay well inside a period, but nothing in the build checks it.

The EIO wrapper has one clock. Its `probe_in` bits enter synchronizers, so
paths into them from other clocks can be false paths.

The active-high
`irq_out` signal mirrors STATUS done in `axi_clk`. ARM or RESET clears it.

### Sample readback

The sample port is read-only and the DATA window still starts at offset
`0x0100`. It accepts one aligned 32-bit AXI4 incrementing read burst at a time,
with up to 256 beats per burst. Each burst must stay within a 4 KiB page. The
slave echoes `ARID` on `RID`. Set `AXI_ID_W` to match the connecting master's
ID width. The sample port completes an unsupported request with one
`SLVERR` response per requested beat. It uses the existing capture RAM read
port. An interconnect that can reach the two ports independently lets
control transactions complete while the DMA master stalls a sample response.

Start DMA after the capture-complete interrupt. Keep `DATA_OFFSET`,
`SEG_SEL`, and the capture unchanged until the transfer completes. Use the
control port to select a new segment or data page between DMA requests.
Offsets `0xFFF4` through `0xFFFC` belong to the DATA window on the sample
port. Set `USER1_DATA_EN=1` to enable sample reads.

Run `python sim/run_cocotb_axil.py --hdl verilog` or `--hdl vhdl` for basic
capture and reset tests. Add `--wide` for timestamps, burst validation,
backpressure, and simultaneous control access. Use `--lock` for the ownership
registers, and `--minimal` for the reset tests on a build without decimation
or an external trigger. `--narrow` runs a 12-bit control port on a build
without the DATA window, and `--startup` repeats `sample_rst` during its own
release on a build that arms after reset. Add `--core eio` for the EIO wrapper, in either HDL.

### TODO

- [ ] Evaluate an AXI4-Stream sample output for a stream-to-memory DMA engine.
  Compare its LUT, flip-flop, and BRAM usage with the memory-mapped option.

- [ ] Add an AXI-accessible wrapper for `fcapz_axi_mon` using
  `fcapz_axil_regbus`. Keep the monitor's tap passive and expose trigger
  configuration, monitor status, and burst sample readout through the AXI slave
  port. If the port shares the observed bus, account for the monitor's own
  register traffic with an address filter or a separate access bus.

## Arty sample DMA

Each Arty AXI ELA has a dedicated DMA reader wired to its sample port.
`irq_out` starts a 16-word AXI4 burst into local on-chip RAM. The CPU and
JTAG-to-AXI bridge reach the AXI4-Lite control port independently of that
transfer.

![Arty AXI control, ELA sample DMA, and DATA window readback](../assets/axi-attachment.svg)

The Arty examples keep their existing 64 KiB ELA apertures. Control accesses
use the AXI4-Lite port and DATA reads use the DMA RAM. A DATA read accepted
before capture completion returns zeros. A read accepted after the capture
interrupt can wait for the copy to finish. `DATA_OFFSET` selects the read
position in the RAM and can be changed during the copy. ARM or RESET
invalidates the previous copy. If a read of that capture is pending, an
already presented beat remains stable and subsequent beats return `SLVERR`.
A read accepted in the cycle of the ARM or RESET also returns `SLVERR`.
Control register bursts are converted to single AXI4-Lite reads. Each burst
must stay within a control register range or the DATA window.
When `LOCK_EN=1`, offsets `0xFFF4` through `0xFFFC` select the ownership
registers.

The standalone EIO uses output bit 1 to pause DMA and input bits 14 and 15 to
report a stalled sample beat and a completed copy. The hardware smoke test
pauses a transfer, reads and writes ELA control, and then verifies the
samples in RAM.

## EIO control

Instantiate fcapz_eio_axil in Verilog or VHDL. Its AXI4-Lite offsets match
the [EIO register map](register_map.md). AXI writes drive EIO outputs
and AXI reads return probe inputs or output state. Unaligned accesses, and
writes without all four byte strobes, return `SLVERR` and leave the outputs
unchanged.

`AXI_ADDR_W` must reach the last output word: at least 9 bits, and more above
2,048 outputs. A smaller value stops the build, and so does an `OUT_W` above
522,240, whose words would pass the 64 KiB register map. AXI4-Lite has no `ARLEN`, so
tie `s_axi_arlen` to 0 behind an AXI4-Lite master. Left open, it can turn a
read into a burst.

The Arty A7 build script, examples/arty_a7/build_arty_axil.tcl, puts the
ELA at 0x0000_0000 and the EIO at 0x0001_0000 behind the USER4 EJTAG-AXI
bridge. EIO outputs loop back into the EIO, and output bit 0 drives the ELA
trigger. The EIO can also read the ELA's armed and completion signals.

## Python access

Pass an AxiAnalyzerTransport to Analyzer or EioController. The transport
uses an EjtagAxiController to reach the core's AXI base address. For
example, EioController(AxiAnalyzerTransport(axi, 0x0001_0000)) controls
the EIO in the Arty example. Allocate a transport per AXI address.
If the caller manages the bridge connection, pass owns_controller=False.
When the ELA ports have separate addresses, use `AxiAnalyzerTransport(axi, control_base,
sample_base=sample_base)`, with both bases pointing to the 64 KiB-aligned
start of their apertures. The host sends capture readback through the sample
port.
In the bare-metal C driver, use
`fcapz_ela_read_samples_from(control_base, sample_base, gen, ...)` for this
mapping. Use `fcapz_ela_read_samples(base, gen, ...)` for the combined Arty
aperture. `gen` is the value `fcapz_ela_arm(base, &gen)` stored, which identifies
the capture. On a core with `CAPTURE_GEN`, both return -1 if no finished capture
is held, or if another master armed or reset the core since that arm. Discard
the destination buffer then. Without `CAPTURE_GEN` they require `DONE`, and the
same `CAPTURE_LEN` and `SEG_START` before and after the read. They also return
-1 for more samples than `CAPTURE_LEN` (taken as the depth when it reads 0 or
more on a core without `CAPTURE_GEN`, and refused on one with it), and if
another master moved `DATA_OFFSET` or `SEG_SEL` during the read; one that also
put it back by the end goes unseen, so share a core through the lock. On a
segmented core they read segment 0. `fcapz_ela_arm()` itself returns -1 if another master armed or
reset the core at the same time, and, without arming, while the previous ARM or
RESET has not reached the sample clock.

The transport reaches one core, so `instance` can only be omitted or 0. The
bases must lie within the bridge's address width, or access raises `ValueError`.

Block reads use AXI bursts up to the bridge FIFO depth and split at 4 KiB
boundaries. With EJTAG streaming enabled, a block larger than one burst
can use stream_read. A bridge without a burst engine reads one word at
a time. The hardware smoke test lives in examples/arty_a7/hw_axil_smoke.py.

## MCP access

Use `fcapz_connect(core="ela", axi_base=control_base, sample_base=sample_base)`
for a separately mapped sample port, or omit `sample_base` for the Arty DMA
aperture. Use `fcapz_connect(core="eio", axi_base=eio_base)` to read and write
the AXI EIO with the normal MCP tools. See the
[MCP connection examples and write permissions](../20_mcp_server.md#axi-attached-ela-and-eio).
The MCP and RPC servers do not claim or check the
[ownership lock](#advisory-cpu-and-jtag-ownership). Do not use them on an ELA
that a CPU may be using at the same time.

## Interrupt-driven CPU capture

The Arty A7 MicroBlaze and VexRiscv designs use the shared bare-metal driver
in examples/common/fcapz_fw. Each CPU configures and arms two ELAs over AXI,
waits for each capture-complete interrupt, and copies data from the DMA RAM
into a shared mailbox read by the host over JTAG. Both tops use the same address map and
mailbox layout. The second core starts armed so the test exercises the
driver's force-idle sequence.

Build from the repository root with one of these commands.

~~~sh
vivado -mode batch -source examples/arty_a7/build_arty_mb_ela.tcl
python examples/arty_a7/build_arty_vex_ela.py
~~~

Use `examples/arty_a7/hw_mb_capture.py` against either bitstream. Add
`--irq-cut` to mask the firmware's completion interrupts for each request.
The test requires correct samples from the STATUS fallback, an
`ERR_IRQ_TIMEOUT` result, and an unchanged interrupt count. The script
clears `IRQ_CUT` on exit. The [Arty A7 README](../../examples/arty_a7/README.md#axi-attached-ela-and-eio)
shows the full hardware test sequence. The VexRiscv whole-SoC simulation
also exercises the masked-interrupt and recovery paths.

## Advisory CPU and JTAG ownership

Set LOCK_EN=1 on the ELA wrapper to enable the
[ownership registers](register_map.md#regmap-seam-lock). The C driver and
Python Analyzer both support claiming, checking, and releasing owner tokens.
In Python these are `lock_supported()`, `claim(token)`, `release(token)`,
`owned(token)`, a context manager that releases on exit, and
`claim_and_idle(token, config)`. `force_release()` breaks another client's claim. Use
it only when that client is gone.
Choose a token other than 0 or the force-release key `0x464F5243`. Hold
the claim from configuration through sample readout.
A hardware reset of the core frees the lock without telling its owner. The
Analyzer checks that it still owns the lock before it configures, resets or
arms, and before each write of a running `stream_segments()`, and raises
`LockLostError` if not. If it had to wait first, for an earlier command to
finish, it checks again right before the write. A lock lost between that check
and the write goes unnoticed. In C, call `fcapz_lock_held()` before configuring and
arming, and pass the token to `fcapz_ela_force_idle()`, which checks it before
every reset it sends, as both CPU examples do.
The lock coordinates clients that check ownership before configuring or
arming, so all masters sharing this ELA must follow that protocol. The MCP
and RPC servers do not: they configure and arm whether or not a CPU holds the
lock.

Both CPU examples enable the lock on ELA0. The contention check in
examples/arty_a7/hw_lock_contention.py exercises cooperative access from
the CPU and JTAG. The equivalent simulation uses
sim/run_cocotb_axil.py with --lock in either HDL.
