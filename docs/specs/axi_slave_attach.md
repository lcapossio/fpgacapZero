# AXI attachment for fpgacapZero

## ELA control

Instantiate `fcapz_ela_axil` in Verilog or VHDL and map a 64 KiB aperture to its
AXI4-Lite port. The byte offsets match the
[ELA register map](register_map.md), so `base + 0x08` reads STATUS. The
wrapper accepts full 32-bit writes. With `USER1_DATA_EN=1`, the DATA window
returns captured sample words.

`axi_clk` clocks the control interface and `sample_clk` clocks capture. Both
resets assert together when either input is high and release synchronized to
their respective clocks. `irq_out` is an active-high level in the AXI clock
domain and mirrors the STATUS done bit. ARM or RESET clears it.

Run `python sim/run_cocotb_axil.py --hdl verilog` or `--hdl vhdl` to check
register access, sample readback, completion interrupts and coherent reset.

## AXI sample readback

Connect AXI4 ARLEN and RLAST to the ELA wrapper for burst reads. Tie ARLEN
low when using an AXI4-Lite master. Bursts use 32-bit incrementing beats
within the DATA window and must fit the 64 KiB aperture and a 4 KiB AXI
boundary. Reads of registers outside the DATA window should use one beat.
The data-window address pipeline adds one AXI clock to readback.

### TODO

- [ ] Add an optional dedicated sample interface for DMA transfers to memory.
  Evaluate a read-only AXI4 slave port for a memory-to-memory DMA engine and an
  AXI4-Stream output for a stream-to-memory DMA engine. Keep control and status
  accessible on the existing port during sample transfers. Compare the added
  LUT, flip-flop, and BRAM usage of each option with the shared-port design.

- [ ] Add an AXI-accessible wrapper for `fcapz_axi_mon` using
  `fcapz_axil_regbus`. Keep the monitor's tap passive and expose trigger
  configuration, monitor status, and burst sample readout through the AXI slave
  port. If the port shares the observed bus, account for the monitor's own
  register traffic with an address filter or a separate access bus.

## EIO control

Instantiate fcapz_eio_axil in Verilog or VHDL. Its AXI4-Lite offsets match
the [EIO register map](register_map.md). AXI writes drive EIO outputs
and AXI reads return probe inputs or output state.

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

Block reads use AXI bursts up to the bridge FIFO depth and split at 4 KiB
boundaries. With EJTAG streaming enabled, a block larger than one burst
can use stream_read. A bridge without a burst engine reads one word at
a time. The hardware smoke test lives in examples/arty_a7/hw_axil_smoke.py.

## Interrupt-driven CPU capture

The Arty A7 MicroBlaze and VexRiscv designs use the shared bare-metal driver
in examples/common/fcapz_fw. Each CPU configures and arms two ELAs over AXI,
waits for each capture-complete interrupt, and copies the samples into a shared
mailbox read by the host over JTAG. Both tops use the same address map and
mailbox layout. The second core starts armed so the test exercises the
driver's force-idle sequence.

Build from the repository root with one of these commands.

~~~sh
vivado -mode batch -source examples/arty_a7/build_arty_mb_ela.tcl
python examples/arty_a7/build_arty_vex_ela.py
~~~

Use examples/arty_a7/hw_mb_capture.py against either bitstream. The VexRiscv
whole-SoC simulation runs the real firmware, including a test that masks
interrupt delivery and checks that each capture reports a timeout.

## Advisory CPU and JTAG ownership

Set LOCK_EN=1 on the ELA wrapper to enable the
[ownership registers](register_map.md#regmap-seam-lock). The C driver and
Python Analyzer both support claiming a nonzero owner token, checking it,
and releasing it. Hold the claim from configuration through sample readout.
The lock coordinates clients that check ownership before configuring or
arming, so all masters sharing this ELA must follow that protocol.

Both CPU examples enable the lock on ELA0. The contention check in
examples/arty_a7/hw_lock_contention.py exercises cooperative access from
the CPU and JTAG. The equivalent simulation uses
sim/run_cocotb_axil.py with --lock in either HDL.
