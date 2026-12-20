# 17 — Troubleshooting

> [!NOTE]
> **Goal**: a single page you can grep when something breaks.  Each
> entry is **symptom → cause → fix**, ordered roughly by how often
> we've seen it in practice.

## Connection / identity

### `RuntimeError: ELA core identity check failed at VERSION[15:0]: expected 0x4C41 ('LA'), got 0x0000`

**Cause**: the FPGA isn't programmed, the wrong bitstream is
loaded, or the JTAG chain selected the wrong device.

**Fix**:
1. Confirm the transport sees the board: `xsdb -eval "connect; targets"`
   for `hw_server`, or `jtagconfig` / `fcapz --backend usb_blaster --tap auto
   probe` for Quartus USB-Blaster.
2. Pass `bitfile=` to the transport so `connect()` programs it for you.
3. Check `fpga_name` matches the actual part (`xc7a100t` vs `xc7a35t`).
4. If you have multiple devices on the chain, use a more specific
   `fpga_name` filter.

See [chapter 16](16_versioning_and_release.md) for why this magic
check exists.

### Quartus USB-Blaster: `ERROR: The specified device is not found`

**Cause**: Quartus found the cable but the device name passed to
`open_device` did not match any device on that cable.  This often
happens if a saved GUI/CLI config still contains an AMD/Xilinx target name
such as `xc7a100t`.

**Fix**:
- Use `--tap auto` / GUI target `auto` for the common single-FPGA chain.
- Run `jtagconfig` to see the Quartus hardware and device names.
- If your FPGA is not the first `@1` device, pass the exact Quartus
  device name with `--tap`.
- If Quartus is not on PATH, set the GUI **quartus_stp** field or pass
  `--quartus-stp C:/altera_pro/26.1/quartus/bin64/quartus_stp.exe`.

### `RuntimeError: EIO core identity check failed ... expected 0x494F ('IO')`

Same root cause as the ELA case — wrong bitstream or unprogrammed
FPGA.  Same fixes.

### `ConnectionError: FPGA did not become ready within 2.0s after program()`

**Cause**: this wait runs only when `connect()` programs the FPGA
(`bitfile=` / `--program`) and `ready_probe_addr` is set (default
`0x0000`).  After `fpga -file` the transport polls that register on the
active chain (USER1 by default) and accepts any nonzero value; it timed
out reading zero.  Either the bitstream silently failed to start, or
your design has nothing on that chain that reads nonzero at that
address.  (The wait checks no core identity; `Analyzer.probe()` does
that separately.  An attach-only connect without a bitfile never runs
it, and fails instead at target selection or at the identity check.)

**Fix**:
- Check that the bitstream is the one you meant and that it loads
  (DONE goes high in Vivado's Hardware Manager).
- If your design has no register that reads nonzero at that address on
  that chain, pass `ready_probe_addr=None` to disable the wait.
- Bump `ready_probe_timeout` if you're on a slow USB hub.

### `ConnectionError: no configuration target for 'xck26' -- nothing would be programmed`

`--program` / the GUI's Bitfile field could not find a debug target to load the
bitstream into. xsdb has two target trees and configuration uses `targets`, not
`jtag targets` — see [chapter 14](14_transports.md). Run

```tcl
connect -url tcp:127.0.0.1:3121
puts [targets]
```

and check that a node exists for your board: a part-named node on a standalone
FPGA, or `PS TAP` on Zynq UltraScale+ MPSoC. If the part name in `--tap` does
not match the one xsdb reports for the device, fix that first — the filter is
scoped by it so the right board is chosen when several are attached.

If you are on a part family fcapz has not seen (Versal, for instance), the two
filters it tries are printed in the error; report which node name that family
actually uses.

> Before this was fixed the situation was **silent** on MPSoC: the filter matched
> nothing, `fpga -file` loaded nothing, and the capture ran against whatever
> was already in the FPGA. If you captured from a Kria or ZCU board with
> `--program` on an older version, the data may not be from the bitstream you
> thought you loaded.

### `ValueError: bitfile path contains unsafe characters for TCL`

**Cause**: TCL injection guard tripped.  Each input the hw_server
transport puts into an xsdb script has its own check and its own
error, so the message tells you which one to fix:

- `bitfile path contains unsafe characters for TCL` — the `bitfile=` /
  `--program` path contains `"`, `;`, `{`, `}`, `[`, `]`, or another
  metacharacter.
- `fpga_name contains unsafe characters for TCL` — the `fpga_name=` /
  `--tap` target filter does.
- `hw_server host is not a host name or IPv4 address` or
  `hw_server port must be ...` (on `main`, unreleased) — the `host` /
  `--host` must be a host name or IPv4 address (no IPv6 literal) and the
  port a whole number in 1..65535.

**Fix**: rename the file/path, or correct the target name or host.
Don't disable the checks — they exist because xsdb will happily
execute arbitrary TCL otherwise.  See [chapter 14](14_transports.md)
"TCL injection prevention".

### xsdb error: `no bit string in output` / empty stdout

**Cause**: xsdb died mid-command, or the parser saw a frame with
no hex payload.  Often **hw_server lost the cable**, but the same
symptom appeared when **two threads talked to one xsdb session at
once** (e.g. EIO **Poll inputs** on a `QTimer` while the ELA capture
worker runs).  The host stack now serializes XSDB and OpenOCD socket
I/O with a lock so those paths cannot interleave.

**Fix**: unplug/replug the JTAG USB cable, restart `hw_server`,
retry.  Recent commits include captured xsdb stderr in the
parser error message — read it for the real reason.  If you still
see empty stdout on an older build, turn off EIO polling while
capturing.

## Build / RTL

### `DEPTH must be a power of 2`

**Cause**: the ELA wrapper enforces power-of-2 depths because the
address counter wraps with a mask.  You passed `DEPTH=1000`.

**Fix**: round to `1024`.

### `NUM_SEGMENTS must divide DEPTH evenly`

**Cause**: segmented memory splits `DEPTH` into equal slices.

**Fix**: pick `NUM_SEGMENTS ∈ {1, 2, 4, 8, ...}` such that
`DEPTH % NUM_SEGMENTS == 0`.

### Vivado orphan `xelab` / `xsim` processes after a failed build

**Cause**: `examples/arty_a7/build.py` was killed mid-run and left
Vivado children orphaned.

**Fix**: kill them by name (`taskkill /im xelab.exe /f` on Windows,
`pkill -f xelab` on Linux), then re-run `build.py`.  On Windows the
build launcher also kills orphaned Vivado helpers itself before it
starts (only those whose parent process is gone; `hw_server` is never
touched).

### `python tools/sync_version.py --check` fails in CI

**Cause**: you bumped `VERSION` but didn't regenerate the HDL
version constants.

**Fix**: `python tools/sync_version.py` (no `--check`), commit
both regenerated files, `rtl/fcapz_version.vh` and
`rtl/vhdl/pkg/fcapz_pkg.vhd`.  See
[chapter 16](16_versioning_and_release.md).

## EJTAG-AXI bridge

### `Bad EJTAG-AXI VERSION[15:0]: 0x0000` on Arty / `hw_server` even though USER4 is present

**Cause**: on the Arty A7 reference setup, isolated USER4 raw scans
through `xsdb` / `hw_server` were observed to return all-zero TDO.
The bridge itself was fine; the same USER4 traffic worked when the
host kept it inside one batched raw-scan sequence.

**Fix**:
- Use a recent host build where `EjtagAxiController` batches USER4
  scan sequences internally.
- If you are debugging at the transport layer, prefer
  `raw_dr_scan_batch()` over standalone `raw_dr_scan()` for USER4
  traffic on this setup.
- If you still see this after updating, confirm the bitstream really
  contains the USER4 bridge and that the chain number matches the RTL
  wrapper (`CHAIN=4` on the Arty reference top).

### `ValueError: burst_read: count 32 exceeds bridge FIFO_DEPTH (16)`

**Cause**: the bridge was synthesized with `FIFO_DEPTH=16`, so a
burst can carry at most 16 beats (AXI4 `awlen`/`arlen` = beats − 1,
so up to 15).  You asked for 32.  `burst_write()` raises the same
error with `burst_write:` in front.

**Fix**: use `burst_read_range()` / `burst_write_range()`, which split
the transfer into bursts of at most `FIFO_DEPTH` (and 256) beats that
never cross a 4 KB boundary; `burst_read()` and `burst_write()` are
single AXI bursts and do not chunk.  The CLI and RPC burst commands
already split.  Or re-synthesize the bridge with a deeper FIFO.  See [chapter 07](07_ejtag_axi_bridge.md).

### AXI access raises `AXIError` (`SLVERR` / `DECERR`)

**Cause**: the AXI slave returned an error response (`SLVERR` /
`DECERR`), or the bridge timed out waiting for the slave and answered
`SLVERR` itself.  The bridge returns the response code with each
transaction; the controller raises `fcapz.AXIError` (a plain
`Exception` subclass, not `RuntimeError`) with that code.  Judge
failures by the response, not by the data: `0xDEADBEEF` or all-ones
can be perfectly valid read data.

**Fix**: check your address is mapped, the slave is out of reset,
and the burst doesn't cross a 4 KB boundary.  In Python, catch
`AXIError`.

## EJTAG-UART bridge

### Loopback test drops bytes at 115200 baud

**Cause**: **BUG-002**, fixed on the host.  An older host read each
pop result in a separate JTAG operation, and a JTAG update it did not
issue could discard the byte in between.  No framing error or
overflow is reported for these losses.  See
[chapter 08](08_ejtag_uart_bridge.md).

**Fix**: update the host package; no bitstream change is needed.

## Capture / runtime

### `Analyzer.capture()` raises `CaptureNotReady`

**Cause**: the trigger condition never fired.  The core is still
armed, waiting.  `CaptureNotReady` subclasses `TimeoutError`, so older
`except TimeoutError` code still catches it — but a *plain* `TimeoutError`
here means something different (see the next entry), and only this one is
safe to retry against the still-armed core.

**Fix**:
- Check your `trigger_value` and `trigger_mask` actually match
  your data.
- Try `mode="value_match"` with `mask=0` (matches everything) to
  prove the capture path works end-to-end.
- Bump the `timeout=` argument if your trigger is genuinely rare.

### `trigger_delay=N not supported: this core has no trigger_delay`

**Cause**: the core does not keep a trigger delay or holdoff.
`fcapz_ela_tiny` has neither, and no capability bit says so, so
`Analyzer.configure` reads a nonzero setting back after writing it and
raises `ValueError` (`trigger_holdoff=N ...` for the holdoff) rather than
capture at the undelayed trigger.

**Fix**: set `trigger_delay` / `trigger_holdoff` (`--trigger-delay`,
`--trigger-holdoff`) to 0, or build the full `fcapz_ela` if you need them.
Over a core manager, a slot reset that clears the setting before it is read
back raises `ManagerResetError` instead; configure again.

### A plain `TimeoutError`, or every command afterwards refused

**Cause**: the transport stopped answering — not the trigger.  `xsdb` can
stay alive and go silent (hw_server losing the cable is the usual reason),
and a read with no deadline on that never returns, taking the thread
driving it with it.  The XSDB transport therefore reads through a queue
with a deadline (`$FCAPZ_XSDB_TIMEOUT`, default 60 s; `fpga -file` gets a
much longer one).  When it expires the `xsdb` process is killed and the
transport refuses further use, because the unread reply would otherwise be
paired with the next request.

Under `fcapz-mcp` the same event shows as `watchdog_timeout` followed by
`session_state: poisoned`; the session aborts the stuck transport and
returns to `ready` on its own, typically within a second.  Reconnect before
retrying.

**Fix**: reconnect.  If it recurs, unplug/replug the JTAG cable and restart
`hw_server`.  Raise `FCAPZ_XSDB_TIMEOUT` only if a legitimate command on
your board genuinely takes longer than the default — a large bitstream is
already excluded from it.

### Capture returns all zeros

**Cause**: usually means the channel mux is pointing at an
unconnected probe input, or the source signal is genuinely zero.

**Fix**:
- Verify `channel=` in `CaptureConfig` selects a connected slice of
  the wrapper's packed `probe_in` bus (channel N is
  `probe_in[N*SAMPLE_W +: SAMPLE_W]`).
- Free-run with `mask=0` and look at the values — if still zero,
  the RTL upstream is the problem, not fcapz.

### Capture returns sensible data but the trigger sample is wrong index

**Cause**: you read `samples[0]` expecting the trigger.  The
trigger sample is at `samples[pretrigger]`.

**Fix**: `result.samples[result.config.pretrigger]`.

### Capture returns valid data but not the window you armed (intermittent, passes on rerun)

**Cause**: the bitstream was built with the `STARTUP_ARM=1` RTL parameter,
so the core boots already armed — it may be armed, or even triggered/done,
before your host code runs.  A bare `configure(); arm()` then races that
power-up window and reads back a clean-but-unexpected capture.
Reprogramming or rerunning often "fixes" it because the timing shifts.

**Fix**: call `force_idle()` between `configure()` and `arm()` to reset the
core and poll `STATUS` until it is verifiably idle:

```python
a.configure(cfg)
a.force_idle()
a.arm()
result = a.capture()
```

For streaming, use `capture_continuous(force_idle=True)`.  See
[chapter 5](05_ela_core.md#startup-arm-and-trigger-holdoff).

## GUI

### `qt.qpa.plugin: Could not load the Qt platform plugin "xcb"`

**Cause**: headless host, no display.

**Fix**: `export QT_QPA_PLATFORM=offscreen` for tests, or run with
a real display / X forwarding for interactive use.  See
[chapter 12](12_gui.md).

### "Open in viewer (GTKWave)" is grayed out

**Cause**: `gtkwave` not on `PATH`.

**Fix**: install GTKWave, or set the path explicitly in
**Settings → Viewers**.

## Install

### `fcapz.__version__ == "0+unknown"`

**Cause**: both version sources failed.  `_version.py` first reads
the repo `VERSION` file relative to itself, then falls back to the
installed package metadata.  Usually because you're importing a
copy of `fcapz` that sits outside the repo and was never installed,
so neither is found.

**Fix**: `pip install -e .` from the repo root.

### `ModuleNotFoundError: No module named 'fcapz'` after `pip install -e .`

**Cause**: stale `*.egg-info` from a previous install with the
old `host.fcapz` package layout.

**Fix**:
```bash
find . -name "*.egg-info" -exec rm -rf {} +
pip install -e .
```

## When all else fails

1. Re-read the relevant chapter — the error message usually quotes
   a specific term that maps to a section heading.
2. Run the unit tests: `pytest tests/` — if those fail, the issue
   is in the host stack, not your setup.
3. Run the RTL testbenches: `python sim/run_sim.py` — if those
   fail, the issue is in the RTL, not the host stack.
4. File an issue at
   https://github.com/lcapossio/fpgacapZero/issues with: the exact
   error, your `fcapz.__version__`, your board, and the bitstream
   commit hash if you built it yourself.

## What's next

You're at the end of the manual.  From here:

- [`../CHANGELOG.md`](../CHANGELOG.md) — release history
- [`specs/register_map.md`](specs/register_map.md) — bit-level
  reference for every core
