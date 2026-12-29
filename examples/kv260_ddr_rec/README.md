# KV260 DDR-recorder bring-up

Hardware check for `fcapz_ddr_rec`, the deep-capture recorder, on the AMD
Kria KV260 (Zynq UltraScale+ `xck26`). A 256 KB block RAM in the PL stands
in for external memory, so the board's PS DDR, which belongs to whatever
runs on the PS, is never touched. The recorder, the interconnect and the
readback path are the same ones a DDR design uses; only the memory slave
differs.

| Chain | Core |
| --- | --- |
| USER1 | `fcapz_ela`, 16-bit, `EXT_TRIG_EN=1`: its `trigger_out` triggers the recorder |
| USER2 | `fcapz_ddr_rec` register seam (16-bit samples, 32-bit AXI, 16-beat bursts, XPM FIFO) |
| USER4 | `fcapz_ejtagaxi`: reads the ring back with its streaming read |

The recorder (master s0) and the bridge (master s1) share the block RAM
through `fcapz_axi_interconnect`. Every clock is `pl_clk0`; the probe is a
free-running 16-bit counter that the ELA and the recorder both see, so every
stored sample can be checked.

## Files

| File | Purpose |
| --- | --- |
| `kv260_ddr_rec_top.v` | Top level: PS clock, ELA, recorder seam, bridge |
| `ddr_rec_demo_core.v` | Recorder, interconnect and block RAM (simulates as is) |
| `axi4_bram.v` | AXI4 slave over one block RAM |
| `ddr_rec_demo_sim.v` | Simulation top: the real ELA driving the core |
| `kv260_ddr_rec.xdc` | BSCAN TCK clock and clock groups |
| `build.tcl` | Vivado batch build; fails if timing is not met |
| `test_hw_ddr_rec.py` | Hardware test |

The PS block design is the KV260 reference design's
(`examples/kv260/create_ps_bd.tcl`).

## Simulate

```bash
python sim/run_cocotb_ddr_rec_demo.py
```

The test arms the recorder, triggers the ELA on a counter value, and checks
that the sample stored at `TRIG_IDX` is that value (the recorder's
`ALIGN_DEFAULT=3` against a real ELA), before and after the ring wraps.

## Build and run

```bash
vivado -mode batch -source examples/kv260_ddr_rec/build.tcl
PYTHONPATH=host python examples/kv260_ddr_rec/test_hw_ddr_rec.py
```

The test programs the bitstream through `hw_server`, then runs three
recordings, reading each ring back over JTAG:

1. ELA-triggered, over the whole 256 KB: consecutive samples, and the
   sample at `TRIG_IDX` equals the ELA's trigger value.
2. A 4 KB ring at a nonzero base, ended by a forced `TRIGGER`: the words
   just outside the ring are unchanged.
3. An aborted run: the flushed samples are consecutive.

Loading this bitstream replaces the PL image of whatever the board was
running.
