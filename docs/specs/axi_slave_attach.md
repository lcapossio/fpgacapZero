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
