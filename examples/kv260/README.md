# Kria KV260 Reference Design

This example targets the AMD Kria KV260 Vision AI Starter Kit (K26 SOM,
Zynq UltraScale+ MPSoC `xck26`) through the kit's on-board USB-JTAG. It is
the hardware check for fpgacapZero on UltraScale+ silicon: every BSCANE2
USER chain carries a core, and the host reaches them through `hw_server`
in xsdb's `-register userN` mode, the MPSoC chain shape (PL TAP plus the
ARM DAP).

![KV260 USB-JTAG access through the MPSoC PL TAP. USER1 reaches the four-slot core manager, USER2 the AXI monitor, USER3 the UART loopback, and USER4 the AXI bridge and test slave. The PS supplies pl_clk0 for the fabric.](architecture.svg)

## Files

| File | Purpose |
| --- | --- |
| `kv260_top.v` | Top-level reference design (self-stimulating, no PL I/O) |
| `create_ps_bd.tcl` | Minimal PS block design: exports `pl_clk0` only |
| `kv260.xdc` | BSCAN TCK clock, clock groups, bitstream compression |
| `build_kv260.tcl` | Vivado batch build; fails if timing is not met |
| `build.py` | Preferred build launcher |
| `test_hw_integration.py` | Pytest hardware integration tests |

## JTAG chains

| Chain | Core |
| --- | --- |
| USER1 | `fcapz_debug_multi_xilinx7`: ELA slots 0-1, EIO slots 2-3 |
| USER2 | `fcapz_axi_mon_xilinx7` (`DECODE_EN=1`) on the bridge's AXI bus |
| USER3 | `fcapz_ejtaguart_xilinxus`, TX looped back to RX |
| USER4 | `fcapz_ejtagaxi_xilinxus` driving `tb/axi4_test_slave.v` |

| USER1 slot | Core | Probe |
| --- | --- | --- |
| 0 | ELA, 8-bit x 1024, decimation, external trigger, 32-bit timestamps, 4 segments | free-running 8-bit counter |
| 1 | ELA, two 8-bit channels, 4-stage trigger sequencer, storage qualification, relational compares | ch0 `counter[7:0] ^ 0xA5`, ch1 `counter[15:8]` |
| 2 | EIO, 8 in / 8 out | in: slow counter and ELA armed flags; out[4] is ELA slot 0 `trigger_in` |
| 3 | EIO, 32 in / 8 out | in: free-running `pl_clk0` counter |

## Clock and reset

The KV260 has no PL oscillator. `pl_clk0` comes from the PS, and when the
bitstream is loaded over JTAG it runs at whatever rate the board's boot
firmware programmed. The block design only sets the timing constraint
(200 MHz), and the tests measure the real rate from EIO slot 3 and fail if
the clock is stopped or faster than the constraint.

`pl_resetn0` is not used. Unless Linux brings up the PL, that EMIO GPIO is
never output-enabled and would hold the design in reset. The PL resets
itself from a power-on shift register instead.

## Build

Needs Vivado with the KV260 SOM board files (`kv260_som`, from the Vivado
board store).

```bash
python examples/kv260/build.py
```

The project is created under `vivado/fpgacapZero_kv260/` and the bitstream
is copied to `examples/kv260/kv260_top.bit`.

## Test

Power the kit, connect its USB-JTAG, and leave `hw_server` reachable on
the default port. With `hw_server` (the default backend) the tests program
the bitstream once, through the RPC `connect` command with a `program`
field, sent straight to `RpcServer.handle()` (the dispatcher behind the
stdio RPC server, the web UI and the MCP server):

```bash
python -m pytest examples/kv260/test_hw_integration.py -v
```

That one-time programming step is `hw_server` only, and it is not
something a web client can repeat: on `main` (unreleased), the web
endpoints refuse a non-null `program` field.  Program the board from the
CLI or a local RPC session instead.

The suite also runs directly over the carrier card's FTDI channel A
(D2XX), scanning the PL TAP past the ARM DAP that shares the chain.  FTDI
does not program a Zynq UltraScale+, so load the bitstream first (a
`hw_server` run of this suite, or the CLI command below), stop `hw_server`
so it releases the cable, then run:

```bash
FPGACAP_BACKEND=ftdi python -m pytest examples/kv260/test_hw_integration.py -v
```

The FTDI run attaches to the image already loaded.  It defaults to the
channel named `ML Carrier Card A` at 15 MHz TCK; override them with
`FPGACAP_FTDI_DEVICE` and `FPGACAP_FTDI_TCK_MHZ`.

Program or connect by hand with the CLI. The tap name `xck26` selects the
MPSoC chain shape, and `--program` loads the PL through the PS TAP:

```bash
fcapz --backend hw_server --tap xck26 --program examples/kv260/kv260_top.bit probe
```
