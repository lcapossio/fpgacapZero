# Host–FPGA Register ABI

<a id="regmap-top"></a>

## Index

- **[Overview](#regmap-overview)** — register addressing and transport bindings.
  - [Decoded register ports](#regmap-decoded-ports)
  - [Register control scans](#regmap-control-scans)
- **ELA** (logic analyzer)
  - [Address map](#regmap-ela-user1)
  - [Tiny ELA differences](#regmap-tiny)
  - [Managers (multi-ELA and mixed active-slot)](#regmap-ela-manager)
  - [SEQ_STAGE_N_CFG encoding](#regmap-seq-cfg)
  - [Compare modes](#regmap-compare-modes)
  - [Bitfields](#regmap-bitfields) — [FEATURES](#regmap-features), [TRIG_MODE](#regmap-trig-mode)
  - [DATA window readout](#regmap-data-user1)
  - [Burst readout](#regmap-burst-user2)
- **EIO**
  - [Core register map](#regmap-eio) — [address table](#regmap-eio-addr), [clock domains](#regmap-eio-clk), [reset behaviour](#regmap-eio-rst)
- **[AXI monitor extensions](#regmap-axi-monitor)**
- **EJTAG-AXI** (default USER4)
  - [Bridge DR format](#regmap-ejtag-axi) — [shift-in](#regmap-ejtag-axi-in), [shift-out](#regmap-ejtag-axi-out), [command table](#regmap-ejtag-axi-cmd), [status bits](#regmap-ejtag-axi-status), [stream mode](#regmap-ejtag-axi-stream), [config registers (CMD_CONFIG)](#regmap-ejtag-axi-config)
- **EJTAG-UART** (its own USER chain; conflicts with AXI only when both are assigned the same chain)
  - [32-bit DR format](#regmap-ejtag-uart) — [commands](#regmap-ejtag-uart-cmd), [CONFIG byte map](#regmap-ejtag-uart-config), [shift-out status](#regmap-ejtag-uart-status)

---

<a id="regmap-overview"></a>
## Overview
ELA, EIO, the core manager and the AXI monitor expose a decoded register
interface. The address tables give per-core **byte offsets** on that
interface. Registers hold 32-bit values and consecutive words are four bytes
apart. Core selection (for example, a TAP chain or a manager slot) determines
which map an offset addresses.

The JTAG and UART TAP-bridge ELA wrappers reach the same registers using
control scans. The [AXI wrappers](axi_slave_attach.md) and the SPI register
adapter (`fcapz_spi_reg_iface`) map them to bus addresses. Any other bus
needs an adapter that drives the core's register ports and handles their
timing. See the [transport chapter](../14_transports.md) for chain
selection and UART framing.

The EJTAG-AXI and EJTAG-UART sections below describe the bridges' own scan
commands and configuration fields. The AXI address in an EJTAG-AXI command
targets the downstream SoC bus.

<a id="regmap-decoded-ports"></a>
### Decoded register ports

The RTL uses `jtag_clk` for the register clock, `jtag_addr[15:0]` for the
byte address, and 32-bit `jtag_wdata` and `jtag_rdata` signals. Assert
`jtag_wr_en` for one register clock edge with the write address and data
stable.

- **ELA.** Assert `jtag_rd_en` with the read address stable at the
  register clock edge. Scalar read data updates just after that edge.
  The DATA and auxiliary windows update on the following edge and
  return zero if a burst owns the RAM read port. With `SEAM_RD_PIPE=1`
  these two windows update one edge later.
  [ELA RTL](../../rtl/fcapz_ela.v)
- **EIO.** Read data follows the address combinationally. The core
  has a write enable and no read enable.
  [EIO RTL](../../rtl/fcapz_eio.v)
- **AXI monitor.** The capture registers follow ELA timing. The two
  monitor identification registers are sampled on a register clock edge
  with their address stable.
  [AXI monitor RTL](../../rtl/fcapz_axi_mon.v)

<a id="regmap-control-scans"></a>
### Register control scans

On JTAG and the UART TAP bridge, the 49-bit control command shifts
LSB-first. Bits `[47:32]` contain the byte address and `[31:0]` carry
write data or return read data. Bit `[48]` is 1 for a write and 0 for a
read. Update-DR issues the request. After the register logic has had time
to respond, Capture-DR on the next scan loads the read data. Discard the
first scan's output when starting a pipelined read sequence, and use a
final scan to collect the last result. The
[transport chapter](../14_transports.md#common-transport-pitfalls)
describes the idle clocks between scans.

[↑ Top](#regmap-top)

<a id="regmap-ela-user1"></a>
## ELA core — address map

| Address | Name | Access | Description |
|---------|------|--------|-------------|
| `0x0000` | VERSION | RO | Core identity and version: `[31:24]` major, `[23:16]` minor, `[15:0]` ASCII core ID `"LA"` (`0x4C41`). Hosts verify `VERSION[15:0]` before trusting any other ELA register. The 0.5.x releases report `0x0005_4C41` (the word carries major and minor only, not the patch level). |
| `0x0004` | CTRL | RW | Control register; see [CTRL](#regmap-ctrl). |
| `0x0008` | STATUS | RO | Capture status; see [STATUS](#regmap-status). |
| `0x000C` | SAMPLE_W | RO | Sample width in bits. |
| `0x0010` | DEPTH | RO | Total capture depth in samples. |
| `0x0014` | PRETRIG_LEN | RW | Pre-trigger sample count. |
| `0x0018` | POSTTRIG_LEN | RW | Post-trigger sample count. |
| `0x001C` | CAPTURE_LEN | RO | Captured sample count for the current or most recent run. On a segmented `RLE_W` core, for a capture with a clock limit (`RLE_POST_CLKS`), it is the length of the segment `SEG_SEL` selects (0 until that segment completes), because the limit can end segments at different lengths. |
| `0x0020` | TRIG_MODE | RW | Trigger mode; see [TRIG_MODE](#regmap-trig-mode). |
| `0x0024` | TRIG_VALUE | RW | Trigger comparator value. |
| `0x0028` | TRIG_MASK | RW | Trigger comparator mask. |
| `0x002C` | BURST_PTR | WO | Write to initiate burst readout from the capture or selected segment's start pointer. `bit[31]` selects source BRAM: `0` = sample data, `1` = timestamp data. On an `RLE_W` core, `bit[31:30]=2'b11` reads run counts on the auxiliary lane. See [Burst readout](#regmap-burst-user2) for scan width and chain selection. |
| `0x0030` | SQ_MODE | RW | Storage qualification mode, bits [3:0]. 0 = off; 1..9 select compare mode 0..8 (1 = EQ, 2 = NEQ, ... 9 = CHANGED); 10..15 = off. Active only when `STOR_QUAL=1`. Cores without `COMPARE_CAPS` bit 22 take the raw compare mode instead (1 = NEQ), so EQ is out of reach on them. |
| `0x0034` | SQ_VALUE | RW | Storage qualification match value. |
| `0x0038` | SQ_MASK | RW | Storage qualification match mask. |
| `0x003C` | FEATURES | RO | Build parameters: `[3:0]` = `TRIG_STAGES`, `[4]` = `STOR_QUAL`, `[5]` = `DECIM_EN`, `[6]` = `EXT_TRIG_EN`, `[7]` = timestamps present, `[15:8]` = `NUM_CHANNELS`, `[23:16]` = `NUM_SEGMENTS`, `[31:24]` = `TIMESTAMP_W`; see [FEATURES](#regmap-features). |
| `0x0040 + N*20 + 0` | SEQ_STAGE_N_CFG | RW | Sequencer stage N configuration; see [SEQ_STAGE_N_CFG encoding](#regmap-seq-cfg). |
| `0x0040 + N*20 + 4` | SEQ_STAGE_N_VALUE_A | RW | Sequencer stage N comparator A match value. |
| `0x0040 + N*20 + 8` | SEQ_STAGE_N_MASK_A | RW | Sequencer stage N comparator A mask. |
| `0x0040 + N*20 + 12` | SEQ_STAGE_N_VALUE_B | RW | Sequencer stage N comparator B match value. |
| `0x0040 + N*20 + 16` | SEQ_STAGE_N_MASK_B | RW | Sequencer stage N comparator B mask. |
| `0x0090` | RLE_POST_CLKS | RW | `RLE_W` cores only. Post-trigger clock limit for run-length captures: the post-trigger window also ends this many sample clocks after the trigger commit (clock 0), if `POSTTRIG_LEN` entries have not ended it first. `CAPTURE_LEN` then reports the entries stored. 0 = no limit (reset value). `min(32, clog2(DEPTH+1) + RLE_W)` bits wide; taken on arm; ignored while run-length capture is off. |
| `0x0094` | STREAM_CTRL | RW | `COMPARE_CAPS` bit 23 only. Bit 0 = ring: the segmented capture wraps to segment 0 after the last one instead of ending, writing only segments the host has released. Bit 1 = raw blocks (with bit 0): every stored sample is a trigger, so with `PRETRIG_LEN = 0`, `POSTTRIG_LEN >= 1`, `TRIG_DELAY = 0` and `TRIG_HOLDOFF = 0` the windows hold consecutive stored samples (a delay or holdoff skips samples between windows, unmarked; a one-sample window skips every other sample). Bits 0-1 are taken on arm; the core ignores the ring while run-length capture is on. Bits `[5:4]` select the `STREAM_DATA` field. Resets to 0. See [Continuous capture](../05_ela_core.md#continuous-capture). |
| `0x0098` | STREAM_RELEASE | RW | `COMPARE_CAPS` bit 23 only. Write `{session[7:0], seq[23:0]}` to release every window before `seq`; reads back the last write, also after a reset of `jtag_rst` alone (0 after a reset of both clock domains). Taken only while the ring runs, for the current session, and for `seq` from the released count up to the completed count; otherwise refused (`STREAM_STATUS[4]`). A write while `STREAM_STATUS[0]` is set is dropped. |
| `0x009C` | STREAM_DATA | RO | `COMPARE_CAPS` bit 23 only. Field `STREAM_CTRL[5:4]`: 0 = `{session[7:0], completed[23:0]}`, the windows completed since the arm (modulo 2^24); 1 = `[23:0]` the windows released; 2 = what waiting for a free segment has lost since the arm: stored samples in raw mode, sample clocks otherwise, saturating at 2^32 - 1; 3 = 0. Window `n` is in segment `n mod NUM_SEGMENTS`. A window counted here is complete in the buffer, and its `SEG_START` is published with it. |
| `0x00A0` | CHAN_SEL | RW | `NUM_CHANNELS > 1` only. `[7:0]` = probe channel to capture, taken on arm; a channel at or past `NUM_CHANNELS` captures channel 0. On a core with `PROBE_MUX_W > 0`, `PROBE_SEL` selects the slice instead. Reads 0 and ignores writes on single-channel cores. |
| `0x00A4` | NUM_CHAN | RO | `NUM_CHANNELS` parameter (1 on single-channel cores). |
| `0x00A8` | RLE_CTRL | RW | `RLE_W` cores only. Bit 0 = run-length capture enable, taken on arm (resets to 0). Bit 1 = the timestamp DATA window returns run counts instead of timestamps; arm and soft reset clear it. The core ignores bit 0 while decimation or storage qualification is on. See [Run-length capture](../05_ela_core.md#run-length-capture). |
| `0x00AC` | PROBE_SEL | RW | `PROBE_MUX_W > 0` only. `[7:0]` = probe-mux slice index (slice `i` is bits `[(i+1)*SAMPLE_W-1 : i*SAMPLE_W]` of the packed `probe_in`), taken on arm; a slice at or past `PROBE_MUX_W / SAMPLE_W` captures slice 0. Reads 0 and ignores writes otherwise. |
| `0x00B0` | DECIM | RW | `DECIM_EN=1` only. `[23:0]` = decimation ratio N: ordinary stores happen once every N+1 sample clocks (0 = every clock), taken on arm. The trigger still runs every clock, and the trigger sample is stored even on a non-store clock. Reads 0 and ignores writes otherwise. |
| `0x00B4` | TRIG_EXT | RW | `EXT_TRIG_EN=1` only. `[1:0]` = external trigger mode, taken on arm: 0 = disabled (internal trigger only), 1 = internal OR `trigger_in`, 2 = internal AND `trigger_in`, 3 = disabled. Resets to the `DEFAULT_TRIG_EXT` parameter. Reads 0 and ignores writes otherwise. |
| `0x00B8` | NUM_SEGMENTS | RO | `NUM_SEGMENTS` parameter (1 = unsegmented). |
| `0x00BC` | SEG_STATUS | RO | `[31]` = every segment of the capture is done; low `clog2(NUM_SEGMENTS)` bits = segments completed (wraps to 0 when the last one completes). Unsegmented cores read `0x8000_0000`. |
| `0x00C0` | SEG_SEL | RW | `NUM_SEGMENTS > 1` only. Segment selected for readout: `SEG_START`, the DATA and timestamp windows, `CAPTURE_LEN` (for clock-limited RLE captures), `STREAM_STATUS[5]` and the next `BURST_PTR` write all follow it. Reads 0 and ignores writes otherwise. |
| `0x00C4` | TIMESTAMP_W | RO | `TIMESTAMP_W` parameter (0 = no timestamps). |
| `0x00C8` | SEG_START | RO | Buffer start pointer of the completed window: of the `SEG_SEL` segment on segmented cores, of the capture otherwise. `BURST_PTR` latches this value as the burst start. |
| `0x00CC` | RLE_W | RO | Run-count width (`RLE_W` parameter). 0 = no run-length capture; this is also the capability bit. |
| `0x00D0` | PROBE_MUX_W | RO | `PROBE_MUX_W` parameter (0 = no probe mux). |
| `0x00D4` | TRIG_DELAY | RW | Post-trigger delay in sample-clock cycles (0..65535). When non-zero, the committed trigger sample shifts N cycles after the trigger event. |
| `0x00D8` | STARTUP_ARM | RW | Bit 0. When set, RESET leaves the core armed instead of idle. `STARTUP_ARM=1` in RTL changes this register's power-up default. |
| `0x00DC` | TRIG_HOLDOFF | RW | Trigger holdoff in sample-clock cycles (0..65535). Trigger hits are ignored for N cycles after ARM and after segmented auto-rearm. |
| `0x00E0` | COMPARE_CAPS | RO | Compare capability bitmask. Bits 0-8 report compare modes. Bit 16 reports comparator B / dual-combine support when bit 17 is set. Bit 17 marks the extended capability schema; older bitstreams omit bit 17 and should be treated as dual-compare capable. Bit 18 reports full-width comparator A (`WIDE_TRIG`, the `WIDE_SEL`/`WIDE_DATA` window). Bit 19 is always set: the timestamp window base is decoded at full width. Cores without it decode a base at or past `0x10000` at its low 16 bits, so hosts stop DATA window reads at that alias on them. Bit 20 reports `DATA_OFFSET` and the USER1 DATA window (set when `USER1_DATA_EN=1`). Bit 21 reports `CAPTURE_GEN`; `fcapz_ela` always sets it, independently of bit 20, so bit 21 without bit 20 means a core built with `USER1_DATA_EN=0`, which has no DATA window, and hosts refuse window reads of it. Cores older than bit 21 cannot say, and `fcapz_ela_tiny` sets neither bit: its DATA window is always built and never paged (see [tiny ELA differences](#regmap-tiny)). Bit 22 is always set: `SQ_MODE` holds the compare mode plus one. Bit 23 reports continuous capture (the `STREAM_*` registers; set when `NUM_SEGMENTS > 1`). Bit 24 marks an [`fcapz_ela_deep`](../05_ela_core.md#deep-capture-fcapz_ela_deep): its samples go to the `fcapz_dcb` recorder whose registers sit at `0x7F00` + offset on the same chain, the ELA keeps only a 16-sample stub buffer with no DATA window, and writes to `CTRL` are dropped (the recorder's ARM arms the ELA). Bit 31 is never set by the core: the [advisory seam lock](#regmap-seam-lock) ORs it in when it is present. |
| `0x00E4` | WIDE_SEL | RW | `WIDE_TRIG` only. Selects the target for the next `WIDE_DATA` write: `[0]` = mask (1) vs value (0), `[7:4]` = 32-bit word index. |
| `0x00F0` | PROBE_LAYOUT_ID / WIDE_DATA | RO / WO | Reads return the 32-bit probe-layout fingerprint, or zero for an unstamped ELA. A write on a WIDE_TRIG core loads the 32-bit word selected by `WIDE_SEL` into comparator A's value/mask, letting the host program the comparator across the full `SAMPLE_W` (word 0 also aliases `TRIG_VALUE`/`TRIG_MASK`). |
| `0x00F4` | DATA_OFFSET | RW | `USER1_DATA_EN` only (`COMPARE_CAPS` bit 20). Word offset added to every DATA and timestamp window read, so the windows can be read past the 16-bit address space or a core manager's `0xF000`. 0 after reset, and set to 0 by every `CTRL` write with bit 0 (arm) or bit 1 (reset), so an offset a host left behind cannot shift the next capture's reads. See [DATA window readout](#regmap-data-user1). |
| `0x00F8` | CAPTURE_GEN | RO | `COMPARE_CAPS` bit 21. `[15:0]` counts every `CTRL` write with bit 0 (arm) or bit 1 (reset) and every release of the core's register-side reset, also one that came and went while `jtag_clk` was stopped (as it is between UART scans; cores up to v0.5.2 miss those, and two with no `jtag_clk` edge between them count once): each can start a capture that overwrites the buffer. A release and such a write in the same cycle count two. Never reset (power-up 0 where the flow keeps initial values, arbitrary on PolarFire; the first `jtag_clk` after power-up counts as a release), wraps at 16 bits. `STARTUP_ARM` arms and segment re-arms are not counted: the second fill the segments of one capture, and the first follow a reset or power-up, so a capture that `sample_rst` alone started does not show here. (`0x00E8` is the AXI monitor's `AXI_MON_ID`.) A host reads it after its arm and around a readout to know that the samples it read are the capture it armed. |
| `0x00FC` | STREAM_STATUS | RO | `COMPARE_CAPS` bit 23 only. `[0]` a release is in flight; `[1]` the ring is on; `[2]` raw blocks; `[3]` waiting: every segment holds an unreleased window, and nothing is written; `[4]` a release was refused since the arm; `[5]` the `SEG_SEL` segment's window started after a wait; `[6]` the state shown (this register and `STREAM_DATA`) is from after the latest `CTRL` arm or reset write, cleared by such a write until its state reaches JTAG; `[15:8]` session, which advances on every arm and soft reset. A host takes its session from the first read with bit 6 set. After a reset with `STARTUP_ARM` set, or `CTRL = 3`, the core sends no state until its re-arm, so the first state with bit 6 set is from after the re-arm. |
| `0x0100 + word*4` | DATA | RO | Sample data window on the control interface. Present when `USER1_DATA_EN=1`; burst-only builds can disable the window, in which case it returns zero. The host raises `DataWindowError` when the core reports that its window is disabled (`COMPARE_CAPS` bit 21 without bit 20). Cores without bit 21 cannot report a disabled window. |

<a id="regmap-tiny"></a>
### Tiny ELA differences

[`fcapz_ela_tiny`](../../rtl/fcapz_ela_tiny.v) uses the address map above
with these differences; the host needs no setting for them.

- `FEATURES` reads `0x00010101` (one stage, channel and segment) and
  `COMPARE_CAPS` reads `0x004A01C3`: compare modes, bits 17, 19 and 22, and
  neither bit 20 nor bit 21.
- The DATA window at `0x0100` is always built and covers the whole buffer
  without paging (`DEPTH` is at most 8192). `DATA_OFFSET` and `CAPTURE_GEN`
  are absent, so the host reads the window and skips its capture-generation
  checks.
- `TRIG_DELAY` and `TRIG_HOLDOFF` ignore writes and read 0, and no
  capability bit says so: `Analyzer.configure` reads a nonzero setting back
  and raises `ValueError` when it was dropped.
- `CTRL` accepts commands and reads 0. `TRIG_MODE` keeps bits `[1:0]`,
  `TRIG_VALUE` and `TRIG_MASK` keep `SAMPLE_W` bits, `PRETRIG` and
  `POSTTRIG` keep `$clog2(DEPTH+1)` bits; the rest read 0.
- `NUM_CHAN` and `NUM_SEGMENTS` read 1, `SEG_STATUS` reads `0x80000000` and
  `SEG_START` the capture's start pointer.
- `PROBE_LAYOUT_ID` reads 0: the core takes no `BUILD_ID`.
- Every other register of the map ignores writes and reads 0.

[↑ Top](#regmap-top)

<a id="regmap-seam-lock"></a>
### Advisory seam lock (`LOCK_EN=1`)

`fcapz_ela_axi` built with `LOCK_EN=1` puts `rtl/fcapz_seam_lock.v` between
the AXI4-Lite control port and the core. Its three registers occupy the last
three words of the control aperture. Designs such as the Arty examples that
address both ports through one aperture route those words to the lock and end
DATA window reads at `0xFFF4` when the lock is enabled.

| Address | Name | Access | Description |
|---------|------|--------|-------------|
| `0xFFF4` | LOCK_CAPS | RO | `0x4C4B0001`: the lock's magic and version. |
| `0xFFF8` | LOCK | RW | Read: owner token, 0 = free. Write a token other than 0 or `0x464F5243` to claim. The write is ignored while someone else owns the lock. |
| `0xFFFC` | LOCK_REL | WO | Write the owner's token to release, or `0x464F5243` ("FORC") to revoke whoever holds it. Reads 0. |

A lock build reads back `COMPARE_CAPS` with bit 31 set, which distinguishes
an implemented lock from an absent one. The shim handles writes to these
addresses. The lock coordinates clients that check ownership before access.
A reset of the control port (`axi_rst` or `sample_rst`) frees the lock and does
not tell its owner, so check `LOCK` again before each step that changes the core.

<a id="regmap-seq-cfg"></a>
### SEQ_STAGE_N_CFG encoding
- `[3:0]`   comparator A mode
- `[7:4]`   comparator B mode
- `[9:8]`   combine (0=A only, 1=B only, 2=A AND B, 3=A OR B)
- `[11:10]` next_state: the stage to go to when this (non-final) stage's
  count target is reached. The hardware uses the low `clog2(TRIG_STAGES)`
  bits (bit 10 alone with 2 stages, both bits with 3 or 4).
- `[12]`    is_final (1 = this stage fires the trigger)
- `[15:13]` reserved
- `[31:16]` occurrence count target

<a id="regmap-compare-modes"></a>
### Compare modes (4 bits)
Modes 0, 1, 6, 7, and 8 are present in the default lightweight RTL build.
Modes 2-5 require the ELA `REL_COMPARE=1` parameter; otherwise they never
match.
Comparator B and combine modes 1-3 require `DUAL_COMPARE=1`; with
`DUAL_COMPARE=0`, hardware forces A-only comparison and the host rejects
B-combine sequencer configurations.

| Value | Mode | Operation |
|------:|------|-----------|
| 0 | EQ | `(probe & mask) == (value & mask)` |
| 1 | NEQ | `(probe & mask) != (value & mask)` |
| 2 | LT | `(probe & mask) <  (value & mask)` unsigned, requires `REL_COMPARE=1` |
| 3 | GT | `(probe & mask) >  (value & mask)` unsigned, requires `REL_COMPARE=1` |
| 4 | LEQ | `(probe & mask) <= (value & mask)` unsigned, requires `REL_COMPARE=1` |
| 5 | GEQ | `(probe & mask) >= (value & mask)` unsigned, requires `REL_COMPARE=1` |
| 6 | RISING | masked bits: all-zero → non-zero |
| 7 | FALLING | masked bits: non-zero → all-zero |
| 8 | CHANGED | any masked bit changed from previous sample |

[↑ Top](#regmap-top)

<a id="regmap-bitfields"></a>
## Bitfields
<a id="regmap-version"></a>
### VERSION
- [31:24] `major` (8-bit)
- [23:16] `minor` (8-bit)
- [15:0]  `core_id` — ASCII `"LA"` (`0x4C41`, Logic Analyzer) for the
  fcapz ELA core. Constant per-instance; never zero on a valid
  bitstream. Hosts use this as the core identity check.

<a id="regmap-ctrl"></a>
### CTRL
- [0] `arm` (write 1 to arm)
- [1] `reset` (write 1 to reset)
- [31:2] reserved

Writing both bits (`CTRL = 3`) resets and then arms, with the snapshot that
write takes, whatever `STARTUP_ARM` holds.

A write with `arm` or `reset` set snapshots the capture settings for that
capture (and, for `reset`, `STARTUP_ARM` for the re-arm). Settings written
after it apply from the next arm or reset.

Wait for `STATUS[4]` to clear before the next `ARM` or `RESET` write, also
after a reset of the core: a write made while a dropped command is still
crossing can be lost, or run the dropped one.
Wait until the sample clock has run for a few cycles after a reset before the
first `ARM` or `RESET` write.  The sample side drops a command that arrives
while its synchronizers settle, so with a sample clock much slower than the
register clock an earlier write is lost.

A `STARTUP_ARM` arm after a reset of the sample clock domain alone (the
JTAG side not reset) takes the trigger values and masks, the sequencer
stages and the storage qualifier's value and mask from the last `ARM` or
`RESET` write, and the other settings (trigger mode, lengths, probe select,
decimation, storage qualifier mode) from their reset values, so it captures
without storage qualification. Write `ARM` or `RESET` after such a reset to
get one consistent set.

A reset of one or both clock domains replays no command.  `STATUS[4]` clears
after each once the sample clock runs.  What it does to an `ARM`, a `RESET`
or a stream release still crossing to the sample side, and to `DONE`:

- **Both resets together** (what the supplied wrappers produce: `jtag_rst`
  asserts with `sample_rst` and releases after it; in `fcapz_ela_axi` it
  [asserts two or three `axi_clk` cycles later](axi_slave_attach.md) and the
  two overlap) drop it, even if no sample clock edge falls in the reset.  The two must overlap for at least
  the device's minimum reset pulse width.  `DONE` and
  `CAPTURE_LEN` read 0 until the next capture completes; the state of a
  capture that finished before the reset is dropped with it.
- **`sample_rst` alone** drops one that has entered the sample side's
  synchronizer.  One that only reaches it after the reset is taken: an
  `ARM` or `RESET` runs with the settings its write took, and a release is
  refused (`STREAM_STATUS[4]`), since the reset ended its session.  The
  buffer starts over: `DONE` and `CAPTURE_LEN` read 0 once that state has
  reached JTAG, which needs both clocks running.  Until then they can still
  describe the capture before the reset, whose samples may be overwritten.
- **`jtag_rst` alone** drops nothing: a command still crossing runs with the
  settings its write took, and a release with its session and sequence
  number.  `DONE` and `CAPTURE_LEN` read 0 until the next state reaches
  JTAG; the buffer still holds the last capture, so that state can show
  its `DONE` and `CAPTURE_LEN` again, with its samples.

Before the first reset, where the flow keeps initial values, every register
starts at its reset value, except the sequencer's value and mask tables,
which have no power-up value: with `TRIG_STAGES` > 1, write them or reset
the core before the first `ARM` or soft reset.  So with no reset and no
trigger register written, the core does what it does after a reset:

- The `STARTUP_ARM` capture at power-up compares with a mask of 0, not with
  `TRIG_MASK`, so it fires on its first sample.  With `EXT_TRIG_EN` = 1 and
  `DEFAULT_TRIG_EXT` = 2 (AND) it waits for `trigger_in`.
- An `ARM` waits for the default trigger, `TRIG_MODE` = EQ with
  `TRIG_VALUE` = 0 and `TRIG_MASK` all ones (0xFFFFFFFF, or `SAMPLE_W`
  ones in `fcapz_ela_tiny`; with `WIDE_TRIG` the probe bits above 31 are
  masked off), combined with `trigger_in` as `DEFAULT_TRIG_EXT` says if
  `EXT_TRIG_EN` = 1.  With `TRIG_STAGES` > 1 the sequencer's tables
  decide instead.
- A soft reset (`CTRL` bit 1) keeps the trigger registers, so the arm that
  follows it on a `STARTUP_ARM` core waits for that trigger too.

A flow that drops initial values (Libero on PolarFire) needs a reset
before use.

<a id="regmap-status"></a>
### STATUS
- [0] `armed`
- [1] `triggered`
- [2] `done`
- [3] `overflow`
- [4] `cmd_busy`: an `ARM` or `RESET` write has not yet reached the sample
  clock domain and come back, or a startup arm (after a reset, with
  `STARTUP_ARM`) has not happened yet. The host waits for it to clear before the next
  `ARM` or `RESET` write; a second write while it is set can arm with a mix of
  the two writes' settings. It stays set while the sample clock is stopped.
- [31:5] reserved

`armed`, `triggered` and `overflow` are live sample-side levels, two register
clocks late through a synchronizer, so they describe the latest command only once `cmd_busy` reads 0:
read them, and act on them, with bit 4 clear.  `done` comes from the
capture snapshot and counts only for the latest `ARM` or `RESET`.

<a id="regmap-features"></a>
### FEATURES
- [3:0]   `TRIG_STAGES` (1 = simple trigger, 2-4 = sequencer)
- [4]     `STOR_QUAL`
- [5]     `DECIM_EN`
- [6]     `EXT_TRIG_EN`
- [7]     timestamps present (`TIMESTAMP_W > 0`)
- [15:8]  `NUM_CHANNELS`
- [23:16] `NUM_SEGMENTS`
- [31:24] `TIMESTAMP_W`

Other build options are reported elsewhere: `COMPARE_CAPS` (compare modes,
comparator B, `WIDE_TRIG`, DATA window, continuous capture), `RLE_W`,
`PROBE_MUX_W`, `NUM_CHAN`, `NUM_SEGMENTS` and `TIMESTAMP_W`.

<a id="regmap-trig-mode"></a>
### TRIG_MODE
The simple trigger's comparator A mode. Used only when `TRIG_STAGES=1`; a
sequencer core ignores `TRIG_MODE`, `TRIG_VALUE` and `TRIG_MASK`. Resets to 1.
- [1:0] mode, compared with `TRIG_VALUE` under `TRIG_MASK`:
  - 0 or 1 = `value_match`: `(probe & mask) == (value & mask)` (EQ)
  - 2 = `edge_detect`: any masked bit changed from the previous sample
    (CHANGED; not a rising-edge detector)
  - 3 = both: EQ or CHANGED, with the same value and mask
- [31:2] reserved (read back as written on `fcapz_ela`; read 0 on `fcapz_ela_tiny`)

[↑ Top](#regmap-top)

<a id="regmap-data-user1"></a>
## DATA Window Readout (per word)
- For SAMPLE_W <= 32: read from `0x0100 + (index * 4)` returns sample `index`, zero-padded.
- For SAMPLE_W > 32: each sample spans `ceil(SAMPLE_W / 32)` consecutive 32-bit words.
  Read `0x0100 + (index * words_per_sample + chunk) * 4` for chunk 0..N-1.
  Chunk 0 = bits[31:0], chunk 1 = bits[63:32], etc.
- Sample order is oldest to newest within the captured window.
- The DATA words (`DEPTH * words_per_sample`) are followed by an auxiliary
  window starting at `0x0100 + DEPTH * words_per_sample * 4`. Its lane width
  is `TIMESTAMP_W` when timestamps are enabled and `RLE_W` otherwise. A
  nonzero lane width allocates `DEPTH * ceil(lane_width / 32)` words. Set
  `RLE_CTRL[1]` on an RLE-capable core to read run counts through this
  window. With that bit clear, the window returns timestamps, or zero
  on a core without timestamps.
- **Paging (`DATA_OFFSET`, `COMPARE_CAPS` bit 20).** Window address `A` reads
  word `(A - 0x0100) / 4 + DATA_OFFSET` of those DATA and auxiliary words, or
  0 past them.  A host that needs words the 16-bit address cannot reach (past
  `0xFFFF`, past `0xF000` behind a core manager, or past `0x7FFF` when the
  wrapper's `EIO_EN=1` puts an EIO at `0x8000`) sets `DATA_OFFSET` to the
  first word of a page, reads the page from `0x0100`, and sets it back to 0,
  unless `CAPTURE_GEN` shows that another controller has armed the core.
  No ELA register tells whether an EIO is there.  When the windows reach
  `0x8000` the host reads `0x8000` and `0x8001`: an ELA window returns the
  same word at both, an EIO its ID and then 0.
  Reads have no side effects, so a transport may repeat a read scan.

[↑ Top](#regmap-top)

<a id="regmap-ela-manager"></a>
## Managers (multi-ELA and mixed active-slot)

![The analyzer selects an ELA with MGR_ACTIVE and uses its native registers. A BURST_PTR write latches the active ELA as the burst owner. After reading capture data on the same USER chain, the host sends a command scan and idles before selecting another slot.](../assets/diagrams/core-manager-transactions.svg)

When multiple debug cores share one register interface, the manager owns
`0xF000..0xF0FF`. All other addresses retain the active core's native
register map at `0x0000` and are routed to the selected slot. A hub reset
selects slot 0, preserving legacy host behavior for designs whose first slot
is an ELA.

The manager identity is `0x434D`, ASCII `"CM"`, from `fcapz_core_manager`.
Slot descriptors distinguish ELA, EIO and AXI monitor slots even when they
share a control interface.

| Address | Name | Access | Description |
|---------|------|--------|-------------|
| `0xF000` | MGR_VERSION | RO | Manager identity: `[31:24]` major, `[23:16]` minor, `[15:0]` manager core ID `"CM"` (`0x434D`). |
| `0xF004` | MGR_COUNT | RO | Number of slots behind this manager. |
| `0xF008` | MGR_ACTIVE | RW | Active slot for non-manager register accesses. Burst readback latches the active slot when `BURST_PTR` is written, then routes burst control/data through that owner instead of the live `MGR_ACTIVE` value. |
| `0xF00C` | MGR_STRIDE | RO | `0` for active-slot mode; no fixed per-slot address windows are used. |
| `0xF010` | MGR_CAPS | RO | Capability bits. Bit 0 = active-slot select supported; bit 1 = slot descriptor registers supported; bit 2 = the manager raises the burst start on every `BURST_PTR` write. A manager with two or more slots and bit 2 clear predates that fix: it passes on the owner slot's own start toggle, which after a slot switch can equal the burst reader's last-seen copy, so the start is missed and the burst reads the new slot from the previous burst's pointer. On such a manager the host syncs the start first: after the `BURST_PTR` write it runs one burst scan, whose capture copies the new owner's toggle, then writes `BURST_PTR` again, a start the reader cannot miss. Bit 3 = `MGR_EPOCH`, `MGR_OWNER` and `MGR_SLOT_EPOCH` present; bit 4 = the priming scan of a burst carries the burst header (see [Burst header](#regmap-burst-header)); bit 5 = `MGR_CTRL` and `MGR_TLR_COUNT` present, and each slot resets alone; bit 6 = the TAP's Test-Logic-Reset also resets the burst protocol (`TLR_RESET_EN`); bit 7 = `MGR_SELECT_COUNT` present. |
| `0xF014` | MGR_DESC_INDEX | RW | Descriptor slot index for `MGR_DESC_*` and `MGR_SLOT_EPOCH` reads, and the slot `MGR_CTRL` bit 1 resets. Present when `MGR_CAPS[1]=1`. |
| `0xF018` | MGR_DESC_CORE | RO | Core ID for `MGR_DESC_INDEX`. ELA reports `"LA"` (`0x4C41`), EIO reports `"IO"` (`0x494F`), and the AXI monitor reports `"AM"` (`0x414D`). |
| `0xF01C` | MGR_DESC_CAPS | RO | Bit 0 is set when the slot supports the shared 256-bit burst readout. EIO, hubs without a burst engine, and ELA or AXI monitor slots whose sample width, depth, timestamp width or segment count does not match the engine report zero. ELA and AXI monitor slots with bit 0 clear use the register DATA window. |
| `0xF020` | MGR_EPOCH | RO | `[15:0]` is `{releases, held}` for the hub reset (`MGR_CTRL` bit 0, or the power-up reset): bit 0 is the reset's level, so the epoch is odd while it is held and even once it is released, and each reset adds 2. `[31:16]` read 0. Never reset. The release count powers up 0 where the flow keeps initial values, so a hub that came up normally reads 2; where it does not (PolarFire), it powers up at an arbitrary value, so a host compares epochs and tests their parity, never their value. Present when `MGR_CAPS[3]=1`. |
| `0xF024` | MGR_OWNER | RW | Owner token of the host session using the hub. Advisory: the hub never acts on it. The host writes a random nonzero token when it first selects a slot on the chain, warns if another nonzero token was there, and writes 0 when it closes. Cleared by the hub reset. Present when `MGR_CAPS[3]=1`. |
| `0xF028` | MGR_CTRL | WO | Reads 0. Bit 0 resets the hub (`MGR_ACTIVE`, `MGR_DESC_INDEX`, `MGR_OWNER` and the burst owner). Bit 1 resets the slot selected by `MGR_DESC_INDEX`. Bit 2 resets every slot. A slot reset resets the capture and register sides of an ELA or AXI monitor, or the output registers of an EIO. Present when `MGR_CAPS[5]=1`. |
| `0xF02C` | MGR_SLOT_EPOCH | RO | `[15:0]` is `{releases, held}` for the `MGR_DESC_INDEX` slot's reset (its sample reset, or `MGR_CTRL` bits 1/2), like `MGR_EPOCH`: odd while the slot is held in reset, and each reset adds 2. Never reset. Present when `MGR_CAPS[3]=1`. |
| `0xF030` | MGR_TLR_COUNT | RO | `[15:0]` counts entries of the TAP into Test-Logic-Reset. Never reset. Present when `MGR_CAPS[5]=1`. |
| `0xF034` | MGR_SELECT_COUNT | RO | `[15:0]` counts every `MGR_ACTIVE` write, from any controller, including writes the manager refuses. Never reset, wraps at 16 bits. Present when `MGR_CAPS[7]=1`. A host that counts its own `MGR_ACTIVE` writes learns from the difference that another controller selected a slot, even one that selected the host's slot back. |

Selection sequence:

1. Read `MGR_VERSION`; require manager core ID `"CM"`.
2. Read `MGR_COUNT`.
3. Optionally enumerate descriptors with `MGR_DESC_INDEX`.
4. Write slot index to `MGR_ACTIVE`.
5. Use the selected core's native registers at `0x0000+`.

Burst readback is valid only for ELA slots. If the active slot is EIO, the
mixed manager returns idle/zero burst controls.

<a id="regmap-manager-resets"></a>
### Resets (`MGR_CAPS[5]=1`)

Each slot resets alone. An ELA's `ela_sample_rst` (or `MGR_CTRL` bit 1/2)
resets that ELA's sample side and, synchronised to TCK, its register side; it
reaches no other slot, no EIO output and no manager register. The hub's own
reset is the power-up reset, which follows the slots' sample resets only until
it is first released, plus `MGR_CTRL` bit 0.  On PolarFire, whose flow drops
register initial values, the shell's `hub_por` input marks power-up instead
and resets the hub and every slot. Before per-slot resets, any ELA's
sample reset reset the whole hub: `MGR_ACTIVE`, every EIO output, and the
register side of every ELA, which made another ELA that had been armed once see
a phantom arm and re-arm over its capture.

Wrappers that enable `SYNC_SAMPLE_RST`, such as the BRS-100 core-manager
example, also hold board reset until two sample-clock edges after
`ela_sample_rst` is released. A slot reset from `MGR_CTRL` always waits for
sample-clock edges before it releases.

The burst protocol (the JTAG pipe and the manager's burst start) resets on the
power-up reset, and, when the hub is built with `TLR_RESET_EN=1` (`MGR_CAPS[6]`),
whenever the TAP passes through Test-Logic-Reset, so a host that restarts in
the middle of a burst cannot leave the pipe in burst mode.  Enable it only
when the JTAG server keeps the TAP out of Test-Logic-Reset between scans:
Xilinx `hw_server`/`xsdb` walks it through Test-Logic-Reset many times a second
while a session is open, which would cancel bursts.  The epochs and
`MGR_TLR_COUNT` are never reset, so a host compares them before and after an
operation to learn that a reset happened in between; because an epoch's bit 0
is the reset level, it also differs when a reset was asserted and not yet
released.
The Python host reads `MGR_ACTIVE` (an analyzer with an `instance` refuses
another slot there), that slot's epoch and `MGR_EPOCH` before and after
`configure()`, refuses to
configure a slot held in reset, and checks them again at `arm()`, when a wait
for the capture times out, and before and after the readout: a slot reset in
between puts the ELA back at its build defaults, so the capture is not the one
configured, and a hub reset during a readout sends the reads after it to slot
0.  On a hub with `MGR_CAPS[7]` it also reads `MGR_SELECT_COUNT` first and
subtracts its transport's own `MGR_ACTIVE` writes; a change across
`configure()`, `arm()`, `reset()` or a readout means another controller selected a slot
in between, and some accesses may have gone there, even when that controller
selected the analyzer's slot back.  Selects by other controllers between two
operations are expected and not reported: each operation selects its slot
again.  `EioController` does the same for each access of a managed EIO
(`Transport.held_manager_instance`): the select count, `MGR_ACTIVE`, the
access, `MGR_ACTIVE`, the select count.  The last `CAPTURE_GEN` and
`SEG_START` reads of `arm()` and of a readout come before its last slot check,
so the check covers them too.  A failed `configure()` leaves the analyzer unconfigured.  `SEG_START` is
also compared across the readout, and every burst header in it must carry the
same start pointer, so samples and timestamps come from one capture and one
segment.  On an ELA with `CAPTURE_GEN` (`COMPARE_CAPS[21]`, standalone or
behind a manager), `arm()` expects it to move by exactly one across its
`CTRL` write, the readout expects the value `arm()` left, and the value is
compared across the readout: a re-arm by another controller can leave
`SEG_START` where it was while new samples overwrite the buffer.  `arm()` also
reads the settings `configure()` wrote back each time, and does not arm if they
differ: the core may have been reset to its build defaults, which `CAPTURE_GEN`
does not always show.  A `reset()` with `startup_arm=True` arms too, so it
checks the same, and ties the readout to that capture.  A trigger wider than 32 bits
without the sequencer cannot be read back in full, so there a move the analyzer
did not make is enough to refuse.  A readout also requires `DONE` after its
first `CAPTURE_GEN` read, and again at the end, and refuses a `CAPTURE_LEN` of 0:
a reset of the sample side alone clears both and does not move `CAPTURE_GEN`.
Without `CAPTURE_GEN` it requires `DONE` at both ends
of the readout, and the same `CAPTURE_LEN` and `SEG_START`; a re-arm that also
finished with the same values cannot be told apart.  `DATA_OFFSET`,
`RLE_CTRL[1]` and `SEG_SEL` move what a readout returns but not `CAPTURE_GEN`.
At the start of a readout the host selects the segment and puts `DATA_OFFSET`
back to 0.  It reads all three back before and after each window read that
depends on them, `SEG_SEL` also around each burst (taken at its `BURST_PTR`
write) and the `CAPTURE_LEN` read (of the selected segment on a clock-limited
run-length core), and `SEG_SEL` again at the end.  A run-count select
(`RLE_CTRL[1]`) that another client left set is not cleared, since that
register also holds the run-length enable that client may have configured: it
fails the timestamp read.  To read run counts the host writes `RLE_CTRL` with
bit 0 as it reads it, and `arm()` reads bit 0 back after the ARM, for a
configure that lands in between.  These raise `CaptureChangedError`.  On a hub with
`MGR_CAPS[6]` it also compares `MGR_TLR_COUNT` across each burst and readout,
since a Test-Logic-Reset there cancels a burst after its header was checked.

[↑ Top](#regmap-top)

<a id="regmap-burst-user2"></a>
## Burst Readout

Scan-based wrappers use a wide data register (DR) for burst readout. The
standard JTAG burst width is 256 bits. A separate burst chain is
typically USER2 on JTAG (IR `0x03` on AMD/Xilinx 7-series and single-die
UltraScale). `SINGLE_CHAIN_BURST=1` keeps it on the active control chain
and is the default on AMD/Xilinx and PolarFire ELA wrappers. The UART ELA
wrapper uses logical chains 1 (control)
and 2 (burst) and a configurable `BURST_W` that defaults to 64 bits. See
the [UART transport binding](../14_transports.md#tapbridgetransport-and-serialtaptransport).
The Python TAP-bridge transport reads managed slots through the DATA window.
Build those capture slots with `USER1_DATA_EN=1` (exposed as the slot's
`ELA_USER1_DATA_EN` or `AXI_MON_USER1_DATA_EN` setting in manager wrappers).

- Write to `BURST_PTR` (`0x002C`) through the active ELA control interface to start a burst.
  - `data[29:0]` — ignored (start pointer is latched from the capture state machine).
  - `data[31]` — BRAM select: `0` = sample BRAM, `1` = timestamp BRAM.
  - `data[30]` — with `data[31]=1` on an `RLE_W` core, reads the run-count RAM
    instead of timestamps. Ignored otherwise.
- In managed multi-core designs, this `BURST_PTR` write captures the current
  active slot as the burst owner. Later `MGR_ACTIVE` writes do not redirect an
  in-flight burst; address, data, timestamp, and burst-active control stay
  routed to the captured owner until another burst owner is selected or reset.
- The manager ignores an `MGR_ACTIVE` write while the burst pipe is filling
  its staging register. On a single-chain build every capture in burst mode
  starts a fill of `256 / SAMPLE_W` TCKs, including the capture of the next
  command scan, so a select written straight after a burst is dropped on a
  lane of 4 bits or fewer. End a burst with a command scan (which ends burst
  mode), then idle at least `256 / SAMPLE_W + 2` TCKs before selecting.
  `XilinxHwServerTransport` ends every single-chain burst with an uncaptured
  `VERSION` read and 258 idle TCKs.
- **Sample mode** (`bit[31]=0`): each scan returns `floor(BURST_W / SAMPLE_W)`
  whole samples packed LSB-first at a stride of `SAMPLE_W` bits. The first scan after the
  `BURST_PTR` write is a priming scan that carries no samples, on the separate
  burst chain and on the single-chain pipe alike: read `1 + N` scans and
  discard the first to get `N × floor(BURST_W / SAMPLE_W)` samples. On the
  separate burst chain, first do a `BURST_PTR` write and one discarded scan,
  then write `BURST_PTR` again: the engine sees the start as a toggle, only
  during a burst-chain scan, so a write left without a scan would cancel the
  next one. The priming scan's
  Capture-DR starts the first staging fill, which ends during that scan. What
  the scan shifts out is unspecified, except on a manager with `MGR_CAPS[4]`
  (below): there it is the burst header, which the host checks.  Sample
  payloads carry no CRC. Reads through the DATA window use the control
  interface's register-read pipeline.
- **Timestamp mode** (`bit[31]=1`): each scan returns `floor(BURST_W / TIMESTAMP_W)` timestamps
  packed LSB-first.  The host uses `read_timestamp_block()` to retrieve timestamps
  via this path, with the same priming scan.  Whether the host reads timestamps
  by burst or through the DATA window depends on the transport and the core's
  capabilities and chain routing.
- **Run-count mode** (`bit[31:30]=2'b11`, `RLE_W` cores): same packing as timestamp
  mode. The lane is `TIMESTAMP_W` bits wide, or `RLE_W` bits on a core without
  timestamps. Each count sits in the low `RLE_W` bits.
- Read pointer auto-increments; staging buffer is pre-filled during the SHIFT phase.

<a id="regmap-burst-header"></a>
- **Burst header** (`MGR_CAPS[4]=1`): a core manager that sets this bit loads a
  160-bit header into the priming scan, so
  the host can check which burst it is about to read.  Bits `[255:160]` are 0.

  | Bits | Field |
  |------|-------|
  | `[15:0]` | Magic `0x4248` (ASCII `"BH"`) |
  | `[31:16]` | Burst owner slot |
  | `[63:32]` | Start pointer of the burst |
  | `[64]` | `BURST_PTR` bit 31: 1 = timestamp window |
  | `[79:65]` | 0 |
  | `[95:80]` | `MGR_EPOCH[15:0]` |
  | `[111:96]` | `MGR_SLOT_EPOCH[15:0]` of the owner slot |
  | `[143:112]` | `MGR_OWNER` |
  | `[159:144]` | The hub's burst `SAMPLE_W` |

  The host reads `SEG_START` (the pointer the `BURST_PTR` write latches) and
  `SAMPLE_W` just before the burst, and raises `BurstIntegrityError` when the
  priming scan is not a header for that slot, window, start pointer and sample
  width, when the slot epoch is odd (the slot is held in reset), and when
  `MGR_EPOCH` or the slot's `MGR_SLOT_EPOCH` read after the burst differ from
  the header's: the hub or the slot was reset under the burst.  A start
  pointer that moved means the capture was re-armed or another session
  changed `SEG_SEL` in between.  An `MGR_OWNER` other than 0 or the session's
  own token is logged as a warning, not refused (the token is advisory).
- Effective delivery rate depends on the host transport and link. A burst
  scan can return multiple samples to amortise round trips.

[↑ Top](#regmap-top)

<a id="regmap-eio"></a>
## EIO Core Register Map

In scan-based wrappers, EIO uses the same 49-bit control scan as ELA.
Standalone JTAG wrappers typically use USER3 (IR `0x22` on AMD/Xilinx
7-series and single-die UltraScale). In a mixed-manager design, select
the EIO slot via `MGR_ACTIVE` on the manager's control interface to
access the same EIO register offsets.

<a id="regmap-eio-addr"></a>
### Address Map

| Address | Name | Access | Description |
|---------|------|--------|-------------|
| `0x0000` | VERSION | RO | `{major[7:0], minor[7:0], core_id[15:0]}` where `core_id` is ASCII `"IO"` (`0x494F`). Same encoding scheme as ELA VERSION. Hosts verify `VERSION[15:0]`. The 0.5.x releases report `0x0005_494F`. |
| `0x0004` | EIO_IN_W | RO | Input probe width in bits. |
| `0x0008` | EIO_OUT_W | RO | Output probe width in bits. |
| `0x0010 + i*4` | IN[i] | RO | `probe_in` bits `[(i+1)*32-1 : i*32]`, synchronized to `jtag_clk` through a 2-FF synchronizer. |
| `0x0100 + i*4` | OUT[i] | RW | `probe_out` bits `[(i+1)*32-1 : i*32]`, stored in the `jtag_clk` domain. |

Number of IN words = `ceil(IN_W / 32)`; number of OUT words = `ceil(OUT_W / 32)`.

<a id="regmap-eio-clk"></a>
### Clock domains
- `probe_in` may be driven from any fabric clock. It passes through a 2-FF synchroniser into jtag_clk before being readable. For a debug/control tool this is acceptable.
- `probe_out` lives entirely in jtag_clk. If connecting to fast logic in a different clock domain, add a synchroniser stage after the `fcapz_eio` output.

<a id="regmap-eio-rst"></a>
### Reset behaviour
On `jtag_rst`: all OUT registers are cleared to zero. IN registers are not affected (they reflect the synchronised fabric value).

[↑ Top](#regmap-top)

<a id="regmap-axi-monitor"></a>
## AXI Monitor Extensions

The passive AXI monitor uses the ELA map for capture and adds the read-only
`AXI_MON_ID` at `0x00E8` and `AXI_GEOM` at `0x00EC`. The `VERSION`
register at `0x0000` reports the embedded ELA's `LA` identity. For a
managed monitor, `MGR_DESC_CORE` reports `AM`. Select the slot using
`MGR_ACTIVE` to access the same monitor registers.
See the [AXI monitor register map](axi_monitor.md#register-map) for field
encodings.

[↑ Top](#regmap-top)

<a id="regmap-ejtag-axi"></a>
## EJTAG-AXI Bridge DR Format (default USER4, CHAIN=4)

The EJTAG-AXI bridge uses a 72-bit DR. Each scan shifts in one command; on
Update-DR the bridge queues AXI work into an asynchronous command FIFO, and
every queued command produces exactly one response, pushed into a response
FIFO when the AXI side completes it. Completions are asynchronous to the
scans: a scan's Capture-DR shows the oldest queued response with
`prev_valid=1`, or no result (`prev_valid=0`, usually with `busy`) while it
is still owed. The host therefore submits commands and then drains
responses with wait scans (`NOP`, or `BURST_RDATA` during a burst read),
batched where the transport allows, until every queued command has
answered. `prev_valid` also marks burst words and `CONFIG` values, so the
host counts a burst read's data words and its one response separately.
`CONFIG` is a separate case: its value appears on the
next scan with `prev_valid=1` and leaves any queued AXI response for a
later scan. See [chapter 07](../07_ejtag_axi_bridge.md) for the host
sequences.

<a id="regmap-ejtag-axi-in"></a>
### Shift-in (host → FPGA), 72 bits LSB-first

| Bits | Field | Description |
|------|-------|-------------|
| `[31:0]` | addr | AXI address or config register address |
| `[63:32]` | payload | Write data or burst config |
| `[67:64]` | wstrb | AXI write strobes (byte enables) |
| `[71:68]` | cmd | Command code (see table below) |

<a id="regmap-ejtag-axi-out"></a>
### Shift-out (FPGA → host), 72 bits

| Bits | Field | Description |
|------|-------|-------------|
| `[31:0]` | rdata | Read data of the response or burst word this scan shows, or the `CONFIG` value |
| `[63:32]` | info | `[47:32]` = low 16 bits of the auto-increment address, `[55:48]` = low 8 bits of the burst-read FIFO occupancy (256 reads as 0; test `fifo_notempty` for empty), `[63:56]` = 0 |
| `[65:64]` | resp | AXI response code (OKAY=0, SLVERR=2, DECERR=3) |
| `[67:66]` | rsvd | Reserved |
| `[71:68]` | status | Status bits (see below) |

<a id="regmap-ejtag-axi-cmd"></a>
### Command table

| Code | Mnemonic | Description |
|-----:|----------|-------------|
| 0x0 | NOP | No operation; the scan still shows the oldest queued response, so NOPs are the wait scans |
| 0x1 | WRITE | Single AXI write: addr, payload = data, wstrb (a zero `wstrb` is ignored) |
| 0x2 | READ | Single AXI read at addr |
| 0x3 | WRITE_INC | Write at the auto-increment address, then add 4 |
| 0x4 | READ_INC | Read at the auto-increment address, then add 4 |
| 0x5 | SET_ADDR | Set auto-increment base address (no response) |
| 0x6 | BURST_SETUP | No response. addr = burst start address; payload `[7:0]` = AxLEN (beats − 1), `[10:8]` = AxSIZE, `[13:12]` = AxBURST |
| 0x7 | BURST_WDATA | Queue one beat (payload, wstrb) of the burst write set up by `BURST_SETUP`. The bridge collects all AxLEN+1 beats before raising AW; each beat gets a response (OKAY when stored, the last one the write's B) |
| 0x8 | BURST_RDATA | Request burst-read data: the next scan's Capture-DR shows the next burst FIFO word, or, when the FIFO is empty, the oldest queued response or no result. The word a scan shows is popped at that scan's Update-DR whatever command it shifts in (`RESET` flushes the FIFO instead), so the first `BURST_RDATA` after `BURST_RSTART` is a priming scan |
| 0x9 | BURST_RSTART | Queue the burst read set up by `BURST_SETUP` (its own addr field is not used). AR goes out only when all beats fit in the burst FIFO. A completed burst reports its first non-OKAY `RRESP`, or OKAY if every beat succeeds. The response can arrive after the last data word. A timeout reports SLVERR. |
| 0xA | STREAM_RSTART | Start a streaming read: addr = start (word aligned), payload = word count. Only with `STREAM_EN=1` (`FEATURES[24]`); otherwise a NOP (nothing is queued, no response). |
| 0xE | CONFIG | Latch config register `addr[15:0]` at Update-DR; the next scan shows it with `prev_valid=1`, and a queued AXI response stays queued for a later scan |
| 0xF | RESET | Reset the bridge: clears `error`, flushes the queues and the burst FIFO, and abandons AXI work safely (`CFG_AXI_STATUS`). Until the AXI side acknowledges it, scans show `busy` and no result, and new AXI commands are refused (setting `error`); poll with NOPs until `busy` clears |

<a id="regmap-ejtag-axi-status"></a>
### Status bits `[71:68]`

| Bit | Meaning |
|----:|---------|
| 0 | `prev_valid` — this scan carries a result: a queued AXI response, a burst word, or a `CONFIG` value |
| 1 | `busy` — work still pending: a RESET in flight, a full command queue, or AXI responses still owed. A scan that shows a result does not count owed responses; use `CFG_AXI_STATUS[5]` to know the bus is idle |
| 2 | `error` — sticky until `RESET`: an AXI response was not OKAY, or a command was refused (queue full, `RESET` in flight) |
| 3 | `fifo_notempty` — burst read FIFO has data available |

> [!NOTE]
> `TIMEOUT` is a no-progress timeout on the AXI bus: a write's wait
> restarts on every AW, W or B handshake (so it can expire between W
> beats), a burst read's on every accepted R beat. Collecting burst-write
> beats from JTAG is host-paced and has no timeout. A timed-out write
> still runs to its B and a timed-out AR stays up until accepted. Burst
> reads have a 1-scan FIFO pipeline delay — the host sends a priming
> `BURST_RDATA` before reading N words.
> A read that times out on `rvalid`, or that RESET cuts off after the
> slave accepted its address, is drained: the bridge holds `rready` high
> and discards the beats up to `rlast`, however late. Commands wait for
> the drain up to `TIMEOUT` cycles without a beat; then writes and CONFIG
> run, and reads answer SLVERR without issuing an AR until the drain ends.

<a id="regmap-ejtag-axi-stream"></a>
### Stream mode (`STREAM_RSTART`)

After `STREAM_RSTART` the DR stops decoding commands.  Every scan, of any
length, shifts out 33-bit slots `{data[31:0], valid}`, LSB first:

| Slot | `valid` | `data` |
|------|---------|--------|
| 0 (header) | 0 | words not yet delivered |
| 1… | 1 | next word of the range |
| 1… | 0 | FIFO empty, nothing consumed |

A word is delivered once all 33 bits of its slot are out; a scan that ends
inside a slot re-sends that word in the next scan.  TDI must be 0: a scan
that shifts in any 1 aborts the stream like `CMD_RESET`.  Stream mode ends
at the UPDATE of the first scan whose header reads 0, and the next normal
scan returns the range's AXI response (the first non-OKAY `rresp`) with
`prev_valid`.  The AXI side reads the range in INCR bursts of
`FIFO_DEPTH/4` beats that never cross 4 KB and start only when the burst
FIFO has room for the whole burst.

<a id="regmap-ejtag-axi-config"></a>
### Config registers (CMD_CONFIG)

| Address | Name | Value | Description |
|---------|------|-------|-------------|
| `0x0000` | VERSION | varies | `{major[7:0], minor[7:0], core_id[15:0]}` where `core_id` is ASCII `"JX"` (`0x4A58`). Hosts verify `VERSION[15:0]` before trusting the core. Legacy bitstreams that still return `"EJAX"` (`0x454A4158`) at this address are accepted with a warning. |
| `0x0004` | VERSION_ALIAS | same as `0x0000` | Mirror of VERSION for explorer-friendly reads at the old VERSION slot. |
| `0x002C` | FEATURES | varies | `[7:0]`=ADDR_W, `[15:8]`=DATA_W, `[23:16]`=`FIFO_DEPTH-1` (AXI4 awlen convention; host adds 1 to recover the true depth, so FIFO_DEPTH=256 fits as 0xFF). `[24]`=STREAM_ON (streaming read built in, `STREAM_EN=1`). `[25]`=bus-safe writes: whole bursts buffered before AW, VALIDs held to READY, B always taken, illegal bursts (4 KB crossing, bad FIXED/WRAP, size, type, write longer than `FIFO_DEPTH`) refused with SLVERR before the bus, and `CFG_AXI_STATUS`. The bridge cannot buffer bursts longer than `FIFO_DEPTH`; the host rejects oversized `burst_read`/`burst_write` requests. |
| `0x0030` | AXI_STATUS | varies | What the bridge still owes the slave (FEATURES[25]): `[0]` write engine busy, `[1]` it is finishing a write nobody waits for (timed out or RESET), `[2]` ARVALID held after a timeout or RESET, `[3]` beats of an abandoned read being drained, `[4]` burst write being collected, `[5]` anything on or owed to the bus as one AXI-side flop: `[0]`, `[2]`, `[3]`, or any read in flight (an ordinary single or burst read too, from ARVALID to its last beat). Each bit is 2-FF synchronized on its own, so `[0]`-`[4]` may all read 0 for a moment while an obligation passes between them; test `[5]` for idle. |

[↑ Top](#regmap-top)

<a id="regmap-ejtag-uart"></a>
## EJTAG-UART bridge — 32-bit DR (own USER chain)

Unlike the **ELA** and **EIO** cores, the UART bridge has **no memory-mapped
32-bit register file** addressed like `0x0004`, `0x0008`, ….  The host talks
to it through a **single 32-bit data register (DR)** per JTAG scan: a 4-bit
**command** plus an 8-bit **tx_byte** field on shift-in, and **status + FIFO
metadata + rx_byte** on shift-out.  That is the whole “register” interface.

Optional **identity / build parameters** are read with **`CMD_CONFIG`**: each
CONFIG scan selects one **byte address** (low nibble of `tx_byte`; `0x00`–`0x0F`).
The implementation is **pipelined** (like EJTAG-AXI): the byte returned on a
CONFIG scan is the result of the **previous** CONFIG address; the host issues
four CONFIG scans plus a trailing **NOP** to assemble one 32-bit value (see
`EjtagUartController._config_read_u32` in `host/fcapz/ejtaguart.py`).

The bridge sits on its own USER chain: `JTAG_CHAIN` on the AMD/Xilinx
wrappers (default 4), `CHAIN` on Intel (default instance 5). It conflicts
with EJTAG-AXI only when both are assigned the same chain; the KV260
example runs it on USER3 next to the AXI bridge on USER4.

See [chapter 08 — EJTAG-UART bridge](../08_ejtag_uart_bridge.md) for wiring,
FIFO behaviour, and the Python API.

<a id="regmap-ejtag-uart-cmd"></a>
### Shift-in (host → FPGA), 32 bits LSB-first

| Bits | Field | Description |
|------|-------|-------------|
| `[7:0]` | tx_byte | TX data for `TX_PUSH` / `TXRX`; **byte address** `[3:0]` for `CONFIG` (upper bits ignored) |
| `[27:8]` | reserved | Must be zero |
| `[31:28]` | cmd | Command code (table below) |

<a id="regmap-ejtag-uart-status"></a>
### Shift-out (FPGA → host), 32 bits

| Bits | Field | Description |
|------|-------|-------------|
| `[7:0]` | rx_byte | RX data (valid when `RX_VALID` set) or CONFIG byte (when `CONFIG` pipeline says so) |
| `[15:8]` | tx_free | Conservative lower bound of TX FIFO free space (bytes) |
| `[23:16]` | reserved | Zero |
| `[24]` | RX_READY | RX FIFO non-empty |
| `[25:27]` | reserved | Zero |
| `[28]` | RX_VALID | `rx_byte` holds a popped RX byte or a valid CONFIG byte |
| `[29]` | TX_FULL | TX FIFO full |
| `[30]` | RX_OVERFLOW | Sticky: RX FIFO overflow (cleared by `RESET`) |
| `[31]` | FRAME_ERR | Sticky: UART framing / parity error (cleared by `RESET`) |

### Command codes

| Code | Mnemonic | Description |
|-----:|----------|-------------|
| `0x0` | NOP | No FIFO action; read status / `tx_free` |
| `0x1` | TX_PUSH | Queue `tx_byte` into TX FIFO if not full |
| `0x2` | RX_POP | Pop one byte from RX FIFO; data appears on a **later** scan (pipelined) |
| `0x3` | TXRX | TX push and RX pop in one update |
| `0xE` | CONFIG | Select config byte `tx_byte[3:0]` for the **next** scan’s captured result |
| `0xF` | RESET | Reset bridge + flush FIFOs (host should follow with NOPs to clock reset) |

<a id="regmap-ejtag-uart-config"></a>
### CONFIG byte map (`CMD_CONFIG`, byte address in `tx_byte[3:0]`)

Byte addresses `0x0`–`0xF` decode a **16-byte** config window (aliases repeat
if more than 4 bits are set; RTL only uses the low nibble).  Four consecutive
bytes form one little-endian 32-bit word as read by the host stack:

| Byte addr | Assembled word | Name | Content |
|----------:|----------------|------|---------|
| `0x0`–`0x3` | word @ 0 | **VERSION** | `{major[7:0], minor[7:0], core_id[15:0]}` where `core_id` is ASCII **`JU`** (`0x4A55`). Hosts verify `VERSION[15:0]` before trusting the core. Legacy bitstreams that still return **`EJUR`** (`0x454A5552`) here are accepted with a warning. |
| `0x4`–`0x7` | word @ 4 | **VERSION_ALIAS** | Mirror of VERSION for explorer-friendly reads at the old VERSION slot. |
| `0x8`–`0xB` | word @ 8 | **FEATURES** | Packed build parameters from `fcapz_ejtaguart.v`: `[31:30]` = `PARITY` (0 none, 1 even, 2 odd); `[29:16]` = `TX_FIFO_DEPTH` (14 bits); `[15:2]` = `RX_FIFO_DEPTH` (14 bits); `[1:0]` = reserved (`2'b00`). Depths are the module parameters (power of 2). |
| `0xC`–`0xF` | word @ 12 | **BAUD_DIV** | Integer **uart_clk cycles per UART bit** (`CLK_HZ / BAUD_RATE` as synthesized). |

[↑ Top](#regmap-top)
