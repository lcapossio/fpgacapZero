# 05 — ELA core

> [!NOTE]
> **Goal**: deep dive on the Embedded Logic Analyzer.  By the end of
> this chapter you will understand every trigger mode, every storage
> option, and how the runtime knobs (decimation, segments, probe mux,
> startup arm, trigger holdoff, trigger delay) interact with the basic
> capture flow.
>
> **Pre-reads**: [01_overview](01_overview.md),
> [03_first_capture](03_first_capture.md),
> [04_rtl_integration](04_rtl_integration.md).
>
> This chapter covers `fcapz_ela`.  The cut-down `fcapz_ela_tiny` keeps one
> comparator (value match, any change, or either), the pre/post-trigger
> windows and startup arm, and none of the other options below; see
> [the tiny ELA](04_rtl_integration.md#the-tiny-ela-fcapz_ela_tiny).

## The capture flow in one diagram

```mermaid
stateDiagram-v2
    direction LR
    state "ARMED: recording pre-trigger history" as ARMED
    state "TRIGGERED: counting post-trigger samples" as TRIGGERED
    state "DONE: buffer holds the capture" as DONE
    [*] --> ARMED: arm_pulse
    ARMED --> TRIGGERED: trigger_hit
    TRIGGERED --> DONE: posttrig_len samples stored
    DONE --> [*]: host reads buffer
```

The ELA is a circular buffer.  When you arm it, samples flow into a
dual-port BRAM continuously.  When the trigger fires, it captures
`posttrigger_len` more samples and stops.  The host then reads back
`pretrigger + 1 + posttrigger` samples — the pre-trigger window
shows what was happening *before* the trigger fired, the trigger
sample itself, and the post-trigger window.

In single-segment builds, pre-trigger history rolls even before `arm()`,
so a trigger that arrives immediately after arming can still return real
history. Segmented capture mode has separate per-segment bookkeeping and
does not use this rolling pre-arm path. That single-segment history is
not reset by `arm()`, so samples taken before the latest arm can legally
appear in the pre-trigger window — but only while they form one
unbroken run with the samples after it.  The history counts every sample
stored since the last reset or completed capture, up to the whole buffer,
so the first arm after either finds it whatever pre-trigger length the
previous arm used.  While a capture waits for its trigger, the count grows
only up to that capture's pre-trigger length: arming again with a longer
one waits for the difference, unless the history was already that long
before the first of the two arms.
After a reset it starts once the probe pipeline (`INPUT_PIPE`) has
refilled, so it never holds the pipeline's reset value.
Arms that break that run start the pre-trigger window afresh: one that
switches channel or probe slice, one with a decimation ratio set or that
ends a decimated capture still running (the idle history is stored at
every sample clock, and the decimator restarts on the arm), one with
storage qualification on or that turns it off, and one that restarts a
capture which had already triggered.

Sample writes stop while a completed capture is being read out, which
puts a hole in that history. The core therefore drops its pre-trigger
credit when a capture completes, and the next arm must accumulate
`pretrigger` fresh samples before a trigger can commit, so a readout no
longer splices two moments into one window. The cost is that a
one-shot trigger arriving within `pretrigger` stored samples of a
re-arm is not captured at all. If you need such a trigger caught,
configure a shorter `pretrigger`. The rolling writes also mean the BRAM
write port has idle sample-clock activity in single-segment builds.

An `ARM` (or soft reset) that arrives while a capture is still running
restarts it on the sample clock it lands: the running capture neither
commits a trigger, completes, nor advances a segment on that clock.
`STATUS.done` after an `ARM` describes only the capture that `ARM`
started; a capture that completed while the `ARM` was crossing into the
sample clock domain is not reported.

The `CTRL` write that arms or soft-resets takes a snapshot of every capture
setting (lengths, trigger, sequencer, decimation, external trigger, channel
and probe select, storage qualification, holdoff, delay, run-length enable
and clock limit, and `STARTUP_ARM` for the re-arm after a reset). That
capture uses exactly the settings written before its `ARM`, however slow
`sample_clk` is, and a setting written after the `ARM` waits for the next
one. The `ARM` reaches the capture about four sample clocks after its write.

On timing-sensitive builds, especially with `INPUT_PIPE=1`, the BRAM
write command is itself registered: write enable, address, sample data,
and timestamp data are captured together before they drive the inferred
RAM.  When `INPUT_PIPE>=1`, the core also enables an internal
`COMPARE_PIPE` stage that registers comparator hits.  This keeps wide
`REL_COMPARE=1` magnitude compares off the capture-control critical
path; the tradeoff is one extra sample-clock of trigger decision
latency.

`INPUT_PIPE` delays probe data before trigger/storage logic sees it. If
timestamps are enabled, the timestamp counter is not delayed by the same
number of stages; each timestamp marks the cycle when the pipelined sample
is written, not the original external `probe_in` cycle. In practice the
reported timestamp is later than the external probe event by `INPUT_PIPE`
sample-clock cycles, plus one for the registered compare stage when
`INPUT_PIPE>=1`.  A core with `EXT_TRIG_EN=1` and `INPUT_PIPE=0` behaves
as `INPUT_PIPE=1` (see External trigger I/O below).

The trigger sample sits at index `pretrigger` in the captured array
(0-indexed).  So if you `--pretrigger 8 --posttrigger 16`, you get
25 samples total, and `samples[8]` is the one that caused the
trigger decision to fire.

The diagram uses a shorter window with pre-trigger length 4 and
post-trigger length 3, on the first arm after FPGA configuration.

![On the first arm of this single-segment example, the ELA returns four pre-trigger samples, the trigger at index 4, and three post-trigger samples. Two returned samples predate the arm. After a completed capture, the next arm needs four fresh pre-trigger samples.](assets/diagrams/ela-capture-timing.svg)

## Simple trigger: value match, edge detect, both

The simplest trigger you can configure is a value match on the probe
bus:

```bash
fcapz capture \
    --trigger-mode value_match \
    --trigger-value 0x42 \
    --trigger-mask  0xFF \
    --pretrigger 8 --posttrigger 16 \
    ...
```

This fires the trigger when `(probe_in & trigger_mask) == (trigger_value & trigger_mask)`.
The mask lets you ignore bits — `--trigger-mask 0x0F` means "match
the low 4 bits, ignore the high 4 bits".

`edge_detect` mode triggers when the masked bits **change** between
two consecutive samples (any change, in either direction).  Use it
with `--trigger-mask 0x01` to trigger on the LSB toggling, etc.

`both` mode is the OR of the two: `value_match` OR `edge_detect`.
Useful when you want "trigger when this signal goes HIGH or LOW for
the first time".

These three modes map to the legacy `TRIG_MODE` register at `0x0020`
and use a single comparator (the "stage 0 simple trigger") inside
the ELA core.  Anything more complex needs the **trigger sequencer**.

## Trigger sequencer (TRIG_STAGES > 1)

When you build the ELA with `TRIG_STAGES=2..4`, the core gets a
multi-stage state machine where each stage has a comparator A and,
with `DUAL_COMPARE=1` (the default), a comparator B, each with a
selectable compare mode, and a combine rule between A and B.  A
`DUAL_COMPARE=0` build has comparator A only, so every stage must use
combine 0 (A only).

On such a core the hardware triggers only from the sequencer. A capture
configured with a plain `trigger` and no sequence still works: the host
programs it as a single final stage 0 (`value_match` as EQ, `edge_detect`
as CHANGED, `both` as EQ on A OR CHANGED on B, which needs `DUAL_COMPARE`).

The sequencer is the most powerful trigger feature in fcapz.  It
lets you say things like:

> "Wait for `addr == 0x4000_0000` to happen, then, on a later
> sample where `data > 0x80`, fire the trigger"

or

> "Wait until `start` has gone HIGH while `stall` is LOW, then fire
> on the 5th sample where `error` goes HIGH"

A stage counts **qualifying hits** (samples where its combined
condition is true), not clock cycles: it has no timer, so it cannot
express a fixed delay or a deadline such as "within 100 cycles".  For
a fixed delay after the trigger, use the
[trigger delay](#configurable-trigger-delay).

### Compare modes

The default RTL build keeps the timing-critical comparator lightweight:
EQ, NEQ, RISING, FALLING, and CHANGED are enabled. Relational modes
LT, GT, LEQ, and GEQ are available when the ELA is instantiated with
`REL_COMPARE=1`.

For higher-frequency builds with relational modes enabled, set
`INPUT_PIPE>=1`.  The ELA derives an internal `COMPARE_PIPE=1` from
that setting, registering the compare result before it feeds the
capture FSM.  This is usually the right trade for `REL_COMPARE=1`: one
sample-clock of decision latency in exchange for a much shorter
control path.

| Code | Mode | Operation |
|---|---|---|
| 0 | EQ | `(probe & mask) == (value & mask)` |
| 1 | NEQ | `(probe & mask) != (value & mask)` |
| 2 | LT | `(probe & mask) <  (value & mask)` (unsigned, requires `REL_COMPARE=1`) |
| 3 | GT | `(probe & mask) >  (value & mask)` (unsigned, requires `REL_COMPARE=1`) |
| 4 | LEQ | `(probe & mask) <= (value & mask)` (requires `REL_COMPARE=1`) |
| 5 | GEQ | `(probe & mask) >= (value & mask)` (requires `REL_COMPARE=1`) |
| 6 | RISING | masked bits transition from all-zero to non-zero |
| 7 | FALLING | masked bits transition from non-zero to all-zero |
| 8 | CHANGED | any masked bit changed from the previous sample |

Each stage's two comparators run in parallel, then combine via:

| Combine | Meaning |
|---|---|
| 0 | A only (B ignored) |
| 1 | B only (A ignored) |
| 2 | A AND B |
| 3 | A OR B |

Each stage also has an **occurrence count** — wait until the combined
condition has been true `count_target` times before advancing — and
a `next_state` field that says which stage to jump to when the
condition fires.  The final stage that fires the trigger sets
`is_final = 1`.  A `count_target` of 0 skips the count.  The stage's
hit counter is 16 bits and saturates at 65535: hits that an external
trigger in AND mode holds back keep counting, and the count stays met
until the stage fires.  (Bitstreams from fcapz 0.4.9 and earlier wrap the
counter instead, which can drop a met count after 65535 hits.)

### Configuring the sequencer from the host

The sequencer is a list of `SequencerStage` dataclass instances:

```python
from fcapz import Analyzer, CaptureConfig, TriggerConfig, SequencerStage

stage0 = SequencerStage(
    cmp_mode_a   = 0,           # EQ
    cmp_mode_b   = 0,
    combine      = 0,           # A only
    next_state   = 1,           # advance to stage 1 when this fires
    is_final     = False,
    count_target = 1,           # advance after one match
    value_a      = 0x4000_0000,
    mask_a       = 0xFFFF_FFFF,
)

stage1 = SequencerStage(
    cmp_mode_a   = 3,           # GT, requires REL_COMPARE=1 in RTL
    cmp_mode_b   = 0,
    combine      = 0,           # A only
    next_state   = 0,
    is_final     = True,        # firing this stage fires the overall trigger
    count_target = 1,
    value_a      = 0x80,
    mask_a       = 0xFF,
)

cfg = CaptureConfig(
    pretrigger  = 8,
    posttrigger = 16,
    trigger     = TriggerConfig(mode="value_match", value=0, mask=0xFF),
    sample_width= 32,
    depth       = 1024,
    sequence    = [stage0, stage1],   # ← the sequencer
)
analyzer.configure(cfg)
analyzer.arm()
result = analyzer.capture(timeout=10.0)
```

`Analyzer.configure()` writes each stage to the per-stage register
block at `ADDR_SEQ_BASE = 0x0040 + N * 20` and validates that
`len(sequence) <= hw_trig_stages` (read from FEATURES).  If you try
to write 5 stages to a `TRIG_STAGES=4` core you get a `ValueError`
at the API boundary, not a silent garbage write.

### Configuring the sequencer from the CLI

```bash
fcapz capture \
    --trigger-sequence '[{"cmp_a":0,"value_a":"0x40000000","next_state":1,"is_final":false},{"cmp_a":3,"value_a":"0x80","mask_a":"0xFF","is_final":true}]' \
    --pretrigger 8 --posttrigger 16 \
    ...
```

You can also pass a JSON file path instead of inline JSON:

```bash
fcapz capture --trigger-sequence my_sequence.json ...
```

See [chapter 10](10_cli_reference.md) for the full JSON schema.

## Storage qualification (`STOR_QUAL=1`)

The single-segment rolling pre-trigger buffer keeps storing while idle.
Only an arm with storage qualification and
decimation both off keeps that history: an arm with either on, or one
that turns either off, drops it and fills the pre-trigger window afresh,
so the window never mixes samples stored under two settings.

Sometimes you don't care about every sample — you only want to
record the ones where some condition is true.  Storage qualification
is a **secondary comparator** that gates whether each sample is
written into the buffer:

- Comparator hits → store this sample
- Comparator misses → skip this sample (buffer write disabled)

The trigger logic still runs every cycle (so you can still trigger
on the gated condition), but only "interesting" samples make it
into the buffer.  This effectively multiplies the buffer depth by
however sparse your interesting events are.

Configuration:

```python
cfg = CaptureConfig(
    ...
    stor_qual_mode  = 1,            # 1 = store when match
    stor_qual_value = 0x42,
    stor_qual_mask  = 0xFF,
)
```

Modes:

| `stor_qual_mode` | Behavior |
|---|---|
| 0 | Disabled — store every sample (default) |
| 1 | Store when `(probe & mask) == (value & mask)` |
| 2 | Store when `(probe & mask) != (value & mask)` |

The `SQ_MODE` register holds the compare mode plus one, so it can
also select the relational and edge modes (see the register map).
Cores older than `COMPARE_CAPS` bit 22 take the raw compare mode:
on them the host maps mode 2 to NEQ and rejects mode 1.

Cost: +21 LUTs in the RTL when `STOR_QUAL=1` is built in.  Free
when `STOR_QUAL=0`.

## Sample decimation (`DECIM_EN=1`)

Decimation captures every (N+1)-th sample instead of every sample,
extending the time window without growing the buffer.  Useful for
slow signals.

```python
cfg = CaptureConfig(
    ...
    decimation = 9,           # store every 10th sample
)
```

`decimation = 0` is the legacy "every cycle" behavior.  `decimation = 9`
means "every 10th cycle", so a 1024-sample buffer covers 10240 cycles
of real time.

The trigger logic still runs every cycle (not gated by decimation), so
you can still trigger on a single-cycle event even when storing every
10th sample.

When a trigger fires on a non-store cycle, the trigger sample is still
committed into the capture buffer at `samples[pretrigger]`.  That keeps
the host-visible capture shape stable: pre-trigger samples are the stored
history before the event, index `pretrigger` is the actual trigger-cycle
sample, and the post-trigger window starts after that sample.

The captured timestamps (if `TIMESTAMP_W > 0`) reflect the real cycle
counter, so a downstream tool can reconstruct the gaps between
samples accurately.

With `INPUT_PIPE>=1`, timestamps are aligned to the stored, pipelined sample
stream. Relative spacing between stored samples is still accurate, but the
absolute timestamp for an external `probe_in` event is offset by the input
pipeline depth plus the registered compare stage (`INPUT_PIPE + 1` clocks).

## External trigger I/O (`EXT_TRIG_EN=1`)

The ELA exposes `trigger_in` and `trigger_out` ports when built with
`EXT_TRIG_EN=1`.  These let you:

- **`trigger_out`** — pulse high for one cycle when the ELA's
  internal trigger fires.  With a trigger delay it pulses on the
  trigger event, not on the delayed commit, and hits during the
  countdown do not pulse it again.  Wire it to a pin / LED / another
  ELA's `trigger_in`.
- **`trigger_in`** — combine an external signal with the internal
  trigger logic.  Modes: disabled (default), OR, AND.

Use cases:

- **Cross-core triggering**: ELA on chip A's `trigger_out` →
  ELA on chip B's `trigger_in` for synchronised multi-chip capture.
- **Manual trigger**: a button on a pin → `trigger_in` with
  `ext_trigger_mode=1` (OR) → fires the trigger when you press the
  button regardless of the internal condition.
- **Conditional gating**: only allow the internal trigger to fire
  when an enable signal is high → `ext_trigger_mode=2` (AND).

Configuration:

```python
cfg = CaptureConfig(
    ...
    ext_trigger_mode = 1,         # 0=disabled, 1=OR, 2=AND
)
```

`trigger_in` passes through a 2-flop synchronizer, and the core matches
the probe path to it: a `trigger_in` pulse sampled on the same clock as a
probe value marks that value, and in AND mode the internal compare and
`trigger_in` refer to the same sample.  With `INPUT_PIPE>=1` the core
delays `trigger_in` further to match the deeper probe path.  With
`INPUT_PIPE=0` and `EXT_TRIG_EN=1` the core is built as `INPUT_PIPE=1`
(one probe input stage plus the registered compare, so the probe path is
as long as the synchronizer), at the cost of `SAMPLE_W` flops and that
setting's latency.  An asynchronous
`trigger_in` has an inherent one-clock uncertainty either way.

The reference Arty A7 design ties ELA0's `trigger_in` to EIO0
`probe_out[4]` (managed slot 2 on USER1), so you can manually fire the
trigger from the host without rebuilding the bitstream — try it from the
GUI or the CLI.  Start an AND-gated capture in one shell:

```bash
fcapz --backend hw_server --port 3121 --tap xc7a100t \
    capture \
    --pretrigger 8 --posttrigger 16 \
    --trigger-mode value_match \
    --trigger-value 0xFF --trigger-mask 0xFF \
    --ext-trigger-mode and \
    --probes counter:8:0 \
    --sample-clock-hz 150000000 \
    --timeout 30 \
    --out manual_trigger.json
```

While it waits, raise the external-trigger bit from a second shell, then
drop it again:

```bash
fcapz --backend hw_server --port 3121 --tap xc7a100t \
    eio-write --chain 1 --instance 2 0x10
fcapz --backend hw_server --port 3121 --tap xc7a100t \
    eio-write --chain 1 --instance 2 0x00
```

The counter passes `0xFF` every 256 sample clocks, so a value match on its
own (or `--ext-trigger-mode or`) fires almost as soon as you arm.  With
`and`, the capture fires on the first `0xFF` after `trigger_in` goes high.
`trigger_in` is level-sensitive, so clear bit 4 before the next capture or
it fires again at once.

## Per-sample timestamps (`TIMESTAMP_W=32` or `48`)

When built with `TIMESTAMP_W > 0`, the ELA captures a free-running
cycle counter alongside every sample.  The host stack reads them
back and exposes them as `result.timestamps: list[int]`.  In a VCD
export they place each sample at its sample-clock cycle, counted from
the first stored sample, and the raw counter is also dumped as a
`timestamp` signal.  The VCD axis counts cycles, not nanoseconds
(`$timescale` is always `1 ns`, one tick per cycle); divide by
`sample_clock_hz` for seconds.  See
[chapter 15](15_export_formats.md#vcd).

Use cases:

- **Cycle-accurate timing**: see exactly how many cycles between
  two events even when decimation is enabled.
- **Cross-correlation**: capture multiple ELAs on the same chip
  with their timestamp counters running off the same clock, then
  align the captures in post-processing.
- **Performance analysis**: measure inter-event distances on a
  bursty AXI bus, etc.

Cost: one extra BRAM the same depth as the sample BRAM.  Bigger
counters (`TIMESTAMP_W=48`) are only useful if you need more than
~43 seconds of run-time without wrapping (at 100 MHz).

Timestamp readback is width-aware.  A 48-bit timestamp is returned as
two 32-bit words, with the upper word zero-extended in bits `[31:16]`.
The same zero-extension rule applies to wide sample readback when the
last 32-bit chunk is only partially used.

**Timestamp readback can use the 256-bit burst path** instead of the
slow per-word USER1 register reads, when the core, the slot and the
transport all allow it.  Default single-chain builds keep those burst
scans on USER1; legacy two-chain builds use DATA_CHAIN. Writing
`BURST_PTR` (0x002C) with `bit[31]=1` switches the burst staging mux
from the sample BRAM to the timestamp BRAM; subsequent 256-bit DR scans
return `256 / TIMESTAMP_W` packed timestamps per scan.  The first scan
of a burst only primes the pipeline (on the single-chain pipe it can
carry a core-manager header instead) and the transport discards it.

The analyzer picks the readout path per capture:

- A wide core (`SAMPLE_W > 32`) with a burst path uses the transport's
  `read_timestamp_block_single_chain()`, on the chain its samples burst
  on.  So does a managed slot or a standalone AXI monitor that the
  two-chain burst cannot reach, on its control chain.
- Otherwise, if the slot has a burst path, the transport bursts the
  DATA window, and the timestamp is no wider than the transport's
  timestamp burst, it uses `transport.read_timestamp_block()`.  A
  transport can declare that width (`timestamp_burst_max_width`, as the
  byte-stream TAP bridge does); on the JTAG transports, which declare
  none, it is 32 bits, or the whole burst DR on a core that reports it
  has no window (built with `USER1_DATA_EN=0`, v0.5.0 and later).
- Everything else (no burst path, `--no-burst`, a 48-bit timestamp on
  a JTAG transport from a core with the window where the single-chain
  helper does not apply, a
  transport without these methods, or a burst the transport reports
  unavailable) reads the timestamp words through the
  USER1 DATA window (in `DATA_OFFSET` pages past the end of the
  16-bit window).  That is correct but significantly slower.  A core
  without the window has no such fallback: with burst off, or a timestamp
  the burst cannot carry, the read raises `DataWindowError`.  A v0.4.x
  core built with `USER1_DATA_EN=0` cannot report that it has no window,
  so its timestamps wider than 32 bits (with `SAMPLE_W <= 32`) are read
  from the window and come back as zeros; the host then raises or warns as
  [the transport guide](14_transports.md) describes.  On a session with
  two chains, a slot behind a core manager bursts on its control chain, and
  bursts them there; over a TAP bridge, which bursts only on its data
  chain, the analyzer reads such a slot through the window.

The host checks the priming scan of every burst to catch the common chain
configuration errors: single-chain mode on a core built with
`SINGLE_CHAIN_BURST=0`, and `--two-chain-burst` on a core built with
`SINGLE_CHAIN_BURST=1`.  Those raise `BurstIntegrityError` instead of
returning register replies or zeros as samples.  The check assumes the
burst scan width is the reader's `BURST_W` (always 256 bits on the JTAG
transports and behind a core manager); it does not establish that.

- On the control chain the pipe leaves the `BURST_PTR` write in the top 49
  bits of that scan, or a core manager loads its header there (one with a
  nonzero sample width, from a 256-bit scan: a hub's pipe is 256 bits).  A
  core built with `SINGLE_CHAIN_BURST=0` has only the register interface on
  that chain and returns a register reply.  The error names
  `--two-chain-burst`, and `--no-burst` for a build that also has
  `BURST_EN=0`.  Over a TAP bridge, a burst on the control chain needs a
  DR wider than 49 bits, which the pipe would otherwise take as commands;
  with a narrower one the bridge reads the window instead.  The DR must
  also equal the pipe's `BURST_W`, which the host cannot read.
- On a data chain of its own the host shifts a marker into the scan before
  the priming scan, and the burst reader returns it there.  A core built
  with `SINGLE_CHAIN_BURST=1` (the default), or with `SINGLE_CHAIN_BURST=0`
  and `BURST_EN=0`, has no reader on that chain.  The error says not to
  pass `--two-chain-burst`, or to pass `--no-burst`.  The last 72 bits of
  the marker scan are zeros, as before, so a shorter register on that chain
  (a register interface, an EJTAG-AXI or EJTAG-UART bridge) decodes a read
  of address 0 or a NOP.  An EJTAG-AXI bridge in the middle of a stream
  ends it on any 1 shifted in, so a session pointed at such a chain by
  mistake stops the stream before the error.

The marker is drawn new for each burst: the bits below the 72 zeros hold a
random low word of up to 32 bits and, in a wider scan, a random field
above it, neither ever zero.  How much that protects depends on the burst
width:

- 72 bits or fewer (the UART wrapper's default 64-bit data chain, for
  one): no room for a marker, not checked.
- 73 bits: the marker is always 1.  Zeros are caught; a reader that
  returns 1 passes.
- 74 to 104 bits: zeros are caught, and a marker left by an attempt cut
  short, or a reply that does not depend on the marker, passes with a
  chance of at most 1 in 2^(width - 72) - 1 per burst (1 in 2^32 - 1 at 104
  bits).
- 105 bits and more: as at 104 bits, and a 32-bit reply with zeros above
  it never passes.  Another core's single-chain pipe on the data chain
  keeps the marker's upper bits and loads its register reply into the low
  32, so it passes when that reply equals the marker's low word: a chance
  of at most 1 in 2^32 - 1 per burst.  At 256 bits a stale marker passes
  with a chance of about 1 in 2^184.

Outside those guarantees the check can miss a wrong setup.  A pipe whose
`BURST_W` is not the scan width can keep earlier register writes, a
`BURST_PTR` write left by an attempt cut short, or a hub header where the
check looks for the `BURST_PTR` write, and then return register data.
Another burst reader on the data chain whose samples happen to equal the
marker passes.  The analyzer bursts a slot behind a core manager on its
control chain whatever the session's chains, except over a TAP bridge,
which reads such a slot through the window.

<a id="run-length-capture"></a>
## Run-length capture (`RLE_W > 0`)

A slow or idle signal fills the buffer with copies of the same value.
With `RLE_W > 0` the ELA can store a repeated sample once, together with
how many sample clocks it held, so the same `DEPTH` covers far more time.
`RLE_W=0` (the default) builds none of it.

Build it in with the `RLE_W` parameter (1..16, the width of the run count).
It adds a `DEPTH x RLE_W` count RAM beside the sample RAM. One entry covers
up to `2^RLE_W` clocks; a longer run continues in the next entry. On a core
with timestamps, `RLE_W` must not exceed `TIMESTAMP_W`.

Turn it on per capture:

```python
from fcapz import CaptureConfig, expand_run_lengths

cfg = CaptureConfig(pretrigger=64, posttrigger=256, trigger=trig, rle=True)
analyzer.configure(cfg)
analyzer.arm()
result = analyzer.capture(timeout=5.0)
print(result.run_lengths)            # clocks per stored entry
samples = expand_run_lengths(result) # one sample per clock
```

```bash
fcapz capture --rle --pretrigger 64 --posttrigger 256 ...
```

The GUI and web interface show a **Run-length capture** checkbox on cores
that report `RLE_W`.

What changes when it is on:

- `pretrigger` and `posttrigger` count **entries**, not clocks. The trigger
  sample always starts a new entry, so its time is exact.
- `result.samples` holds the entries and `result.run_lengths` the clocks
  each one covers. The capture ends on the clock its last entry starts, so
  that entry reports 1 (unless a clock limit ends it; see below).
- VCD, the GUI preview and the web viewer place each entry at its start
  clock. CSV adds a `run_length` column and JSON a `run_lengths` list.
- Each segment starts with a new entry.
- It cannot be combined with decimation or storage qualification. The host
  refuses that config, and the core ignores the enable while either is on.

### Ending the post-trigger window after N clocks

An entry-based window can wait a long time on a quiet signal: 256
post-trigger entries of a bus that rarely changes may take minutes to fill.
`post_clocks` also ends the window N sample clocks after the trigger,
whichever comes first:

```python
cfg = CaptureConfig(pretrigger=64, posttrigger=256, trigger=trig,
                    rle=True, post_clocks=10_000)
```

```bash
fcapz capture --rle --posttrigger 256 --post-clocks 10000 ...
```

- The trigger is clock 0, so a limit of N covers clocks 0..N.
- The capture then holds fewer entries than `pre + post + 1`. `CAPTURE_LEN`
  and `len(result.samples)` report what was stored. On a segmented core
  each segment keeps its own length.
- The last entry keeps the clocks it covered up to the stop, so its run
  length can be more than 1.
- 0 (the default) turns the limit off. It needs `rle=True`; the host
  refuses `post_clocks` without it.
- The GUI and web interface show a **Post-trigger clock limit** field while
  the run-length box is checked.

Counts travel on the timestamp burst lane (`BURST_PTR[31:30]=2'b11`), so
they read back as fast as timestamps. Builds without a burst reader read
them through the USER1 timestamp window instead. Register details are in
[`specs/register_map.md`](specs/register_map.md); the design is in
[`specs/rle_capture.md`](specs/rle_capture.md).

## Multiple debug cores on one USER chain

Multi-ELA designs use the same generic core manager as mixed ELA/EIO designs.
The manager keeps the legacy ELA register map at `0x0000` and adds a small
directory/select block at `0xF000`. Slot 0 is active after reset, so an old
host still sees the first ELA exactly where it expects `VERSION`.

The active-slot model is deliberate: it avoids carving the 16-bit register
space into fixed windows that would conflict with deep DATA/timestamp windows,
and it lets the existing 256-bit burst pipe read from the same selected ELA
that was armed.

```verilog
fcapz_debug_multi_xilinx7 #(
    .NUM_ELAS(2),
    .NUM_EIOS(0),
    .SAMPLE_W(32),
    .TIMESTAMP_W(32),
    .CTRL_CHAIN(1),
    .DEPTH(1024)
) u_debug (
    .ela_sample_clk({clk_axi, clk_cpu}),
    .ela_sample_rst({rst_axi, rst_cpu}),
    .ela_probe_in({axi_state, cpu_state}),
    .ela_trigger_in(2'b00),
    .ela_trigger_out(),
    .ela_armed_out(),
    .eio_probe_in(1'b0),
    .eio_probe_out()
);
```

The hub is built in three layers, and only the outermost one is
vendor-specific:

| Layer | What it holds |
|---|---|
| `fcapz_debug_multi_core` | The manager and its ELA and EIO slots on the 49-bit register bus and burst bus. |
| `fcapz_debug_multi` | TAP-level signals in (`tck`, `tdi`, `capture`, `shift`, `update`, `sel`, `tlr`, `tdo` out): hub resets (`fcapz_hub_reset`), `jtag_pipe_iface`, then the core. |
| `fcapz_debug_multi_<vendor>` | One `jtag_tap_<vendor>` on `CTRL_CHAIN` feeding `fcapz_debug_multi`. |

For the AXI monitor slot, Verilog provides `fcapz_debug_multi_axi_core`,
`fcapz_debug_multi_axi`, and `fcapz_debug_multi_axi_<vendor>` in the same
source files. The VHDL entities use the names in the table and expose defaulted
AXI ports. See the [AXI monitor integration](19_axi_monitor.md#share-a-chain-with-ela-and-eio).

Packaged vendor shells (all share the parameter and port list shown above,
plus the extra ports noted):

| Wrapper | TAP | Chain selection | Differences |
|---|---|---|---|
| `fcapz_debug_multi_xilinx7` | `BSCANE2` | `CTRL_CHAIN`: USER chain 1..4 | |
| `fcapz_debug_multi_xilinxus` | `BSCANE2` (UltraScale/UltraScale+) | `CTRL_CHAIN`: USER chain 1..4 | |
| `fcapz_debug_multi_intel` | `sld_virtual_jtag` | `CTRL_CHAIN`: `sld_instance_index` | |
| `fcapz_debug_multi_ecp5` | `JTAGG` | `CTRL_CHAIN`: 1 = ER1, 2 = ER2 | No `TLR_RESET_EN`: the TAP adapter uses JTAGG's `JRSTN` only to clear its own chain select. |
| `fcapz_debug_multi_polarfire` | `UJTAG` | `IR_USER1` opcode (default `0x20`) instead of `CTRL_CHAIN` | JTAG pad ports `tck_pad_i`, `tms_pad_i`, `tdi_pad_i`, `trstb_pad_i`, `tdo_pad_o` to top-level ports; one UJTAG per device, so it cannot coexist with `fcapz_ela_polarfire` / `fcapz_eio_polarfire`.  A `hub_por` power-on reset input (see below).  No `TLR_RESET_EN`. |
| `fcapz_debug_multi_efinix` | Efinity JTAG User TAP (Interface Designer) | Whichever User TAP block the `jtag1_*` ports are wired to; no `CTRL_CHAIN` | `jtag1_*` ports to an Interface Designer JTAG User TAP block.  No `TLR_RESET_EN`. |
| `fcapz_debug_multi_gowin` | `GW_JTAG` | `CTRL_CHAIN`: 1 = ER1, 2 = ER2 | **Register-only** (see below); a `clk` input that oversamples the TAP, a `jtag_activity` output and the JTAG pad ports.  No `BURST_W` or `TLR_RESET_EN`. |

Each shell has a VHDL twin under `rtl/vhdl/` with the same generics.  The
ECP5, PolarFire and Efinix shells reuse `fcapz_debug_multi`, so their slots
burst on the hub's chain exactly as on Xilinx.  Gowin's TAP has separate
`shift_in`/`shift_out` strobes, which the shared pipe does not take, so
`fcapz_debug_multi_gowin` drives `fcapz_debug_multi_core` through the Gowin
register adapter with `BURST_EN=0`: every slot reports no burst
(`MGR_DESC_CAPS` = 0) and the host reads each capture through its register
window, which is slower than a burst.  Keep `USER1_DATA_EN=1` there.  Like
`fcapz_ela_gowin`, the Gowin hub needs `clk` to run well above TCK.  None of
these four hubs sees the TAP's Test-Logic-Reset, so their `MGR_TLR_COUNT`
keeps its power-up value: 0, except on PolarFire, where Libero drops
initial values and the count powers up arbitrary (it is never reset).

Libero ignores register initial values on PolarFire, so the hub cannot tell
its power-up from a later ELA reset by itself.  Drive the PolarFire shell's
`hub_por` high from power-up until the fabric is initialised, for example
from the inverted `FABRIC_POR_N` of `PF_INIT_MONITOR` (the Discovery Kit
example uses the `INIT` primitive it wraps); it resets the hub and every
slot.

The ECP5, PolarFire, Efinix and Gowin hubs pass the same simulations as the
others.  The PolarFire hub also passes on the PolarFire SoC Discovery Kit
(`examples/mpfs_disco_kit`, manager variant), and the Gowin hub on the
BRS-100 (`examples/brs_100_gw1nr9`, manager variant).  The ECP5 and Efinix
hubs have run in simulation only.  ECP5's `JTAGG` registers TDI on the
rising edge of TCK and TDO on the falling edge, so the ECP5 TAP adapter runs
the scan logic on the falling edge and feeds TDO from the `tdo_next`
lookahead of the shared JTAG interfaces; it also holds the chain select from
Capture-DR through Update-DR, because `JCE1`/`JCE2` are low again by
Update-DR.  The simulations model that timing; a board test still has to
confirm it.  UltraScale
reuses the Xilinx 7 TAP code; its board validation is recorded in the
[vendor support matrix](01_overview.md#vendor-support-matrix).  The lower-level
`fcapz_core_manager` is still available if you want to wire the manager and
`fcapz_ela` slots to custom plumbing yourself.

On Intel the hub reads bursts back through its own virtual JTAG instance.  The
USB-Blaster transport normally reads ELA bursts from a separate data instance,
so the host sends a managed slot's burst to the hub's instance instead; this is
automatic, as it is for a Xilinx session opened with `single_chain_burst=False`
(`--two-chain-burst`).  The DE25-Nano `manager` variant
(`python examples/de25_nano/build.py --variant manager`) is the hardware
reference: two ELAs and two EIOs on instance 1, EJTAG-AXI on instance 4.

Each managed ELA has its own `ela_sample_clk[i]` and `ela_sample_rst[i]`.
Use `{NUM_ELAS{clk}}` / `{NUM_ELAS{rst}}` when every ELA samples the same
domain, or pass different clocks and resets to capture unrelated fabric
domains behind one USER chain.  `ela_sample_rst[i]` resets ELA `i` alone:
its sample side, and its register side through a TCK synchroniser.  The shared
JTAG pipe and the manager reset at power-up and stay reset until the ELA
resets are first released; later ELA resets do not reach them.  With `TLR_RESET_EN=1` the shell
also resets the burst protocol whenever the TAP passes through
Test-Logic-Reset, so a host that restarts mid-burst cannot leave the pipe in
burst mode.  Enable it only behind a JTAG server that leaves the TAP out of
Test-Logic-Reset between scans, and check with `MGR_TLR_COUNT` first.  Quartus
`quartus_stp` does (the count stays put for a whole session); Xilinx
`hw_server`/`xsdb` does not: with a session open it walks the TAP through
Test-Logic-Reset many times a second between the host's scans (about 170 with
Vivado 2025.2), which would cancel bursts.  Leave `TLR_RESET_EN=0` on Xilinx
boards.  `MGR_TLR_COUNT` is 16 bits and wraps, so behind `hw_server` it only
says something across a short interval.  It counts the entries into
Test-Logic-Reset the manager sees happen: a TAP that is already in
Test-Logic-Reset when the FPGA finishes configuring is not counted.

Each ELA can also override the scalar/default wrapper settings with packed
per-slot parameter vectors.  For example, this keeps `SAMPLE_W=32` as the
maximum burst-pipe width while making core 0 a 16-bit ELA and core 1 a
32-bit ELA:

```verilog
fcapz_debug_multi_xilinx7 #(
    .NUM_ELAS(2),
    .NUM_EIOS(0),
    .SAMPLE_W(32),                 // max/default width
    .DEPTH(1024),                  // max/default depth
    .ELA_SAMPLE_WS({32'd32, 32'd16}),
    .ELA_DEPTHS({32'd1024, 32'd512}),
    .ELA_TIMESTAMP_WS({32'd32, 32'd0}),
    .ELA_NUM_SEGMENTS({32'd4, 32'd1})
) u_debug (...);
```

The scalar parameters remain the defaults for existing designs.  Each scalar
is widened to a 32-bit lane before it is replicated into the per-slot vectors,
so pass it as a plain integer or a literal no wider than 32 bits
(`.SAMPLE_W(8)` or `.SAMPLE_W(8'd8)`, not `.SAMPLE_W(64'd8)`).  Per-slot
vectors exist for ELA sample width, depth, trigger stages, storage
qualification, input pipe, channel count, decimation, external trigger,
timestamp width, segment count, probe mux width, startup arm, default external
trigger mode, relational compare, dual comparator, and USER1 DATA readout.

Fast 256-bit burst readout is available only for managed ELA slots whose
`SAMPLE_W`, `DEPTH`, `TIMESTAMP_W`, and `NUM_SEGMENTS` match the wrapper's
max/default burst-pipe shape.  Heterogeneous slots still work through the
normal 49-bit DATA window; the host checks the manager descriptor and falls
back automatically.  Such a slot is readable only through that window, so
elaboration fails if it sets `USER1_DATA_EN=0`.  Words past the manager
registers at `0xF000` (about 15k words in) are read in pages through
`DATA_OFFSET` (see the register map).  `BURST_W` must stay 256, the host's
burst scan width.

Manager registers:

| Address | Name | Access | Description |
|---|---|
| `0xF000` | MGR_VERSION | RO | Manager identity `{major, minor, "CM"}`. |
| `0xF004` | MGR_COUNT | RO | Number of slots. |
| `0xF008` | MGR_ACTIVE | RW | Active slot for non-manager register accesses. A `BURST_PTR` write binds the burst to the active slot; a later `MGR_ACTIVE` write, even one during a burst, moves register accesses only, and the burst stays on its owner until the next `BURST_PTR` write. Writes of a slot at or past `MGR_COUNT` are ignored. |
| `0xF00C` | MGR_STRIDE | RO | `0` for active-slot mode. |
| `0xF010` | MGR_CAPS | RO | Bit 0 set when active-slot selection is supported; bit 1 set when descriptor registers are present; bit 2 set when the burst start is raised on every `BURST_PTR` write; bit 3 epochs and `MGR_OWNER`; bit 4 burst header; bit 5 `MGR_CTRL` and per-slot resets; bit 6 Test-Logic-Reset resets the burst protocol; bit 7 `MGR_SELECT_COUNT` (see the register map). |
| `0xF014` | MGR_DESC_INDEX | RW | Slot index for descriptor and `MGR_SLOT_EPOCH` reads, and for `MGR_CTRL` bit 1. |
| `0xF018` | MGR_DESC_CORE | RO | Selected slot core ID (`"LA"` for ELA, `"IO"` for EIO, or `"AM"` for AXI monitor). |
| `0xF01C` | MGR_DESC_CAPS | RO | Bit 0 set when the slot supports burst readback. |
| `0xF020` | MGR_EPOCH | RO | Both edges of the hub reset (odd while held); never reset. |
| `0xF024` | MGR_OWNER | RW | Advisory owner token of the host session. |
| `0xF028` | MGR_CTRL | WO | Bit 0 resets the hub, bit 1 the `MGR_DESC_INDEX` slot, bit 2 every slot. |
| `0xF02C` | MGR_SLOT_EPOCH | RO | Both edges of the `MGR_DESC_INDEX` slot's reset (odd while held); never reset. |
| `0xF030` | MGR_TLR_COUNT | RO | TAP Test-Logic-Reset entries; never reset. |
| `0xF034` | MGR_SELECT_COUNT | RO | `MGR_ACTIVE` writes from any controller, refused ones too; never reset. |

Each slot resets alone: an ELA's `ela_sample_rst` resets that ELA only, and no
longer `MGR_ACTIVE`, the EIO outputs or the other ELAs.  `TLR_RESET_EN=1` on
the hub shell makes the TAP's Test-Logic-Reset also reset the burst protocol.
See [Resets](specs/register_map.md#regmap-manager-resets) in the register map.

Host-side, list what the hub holds, then select the ELA instance explicitly:

```bash
fcapz --backend hw_server --tap xc7a100t discover
fcapz --backend hw_server --tap xc7a100t ela-list
fcapz --backend hw_server --tap xc7a100t --ela-instance 1 probe
```

`discover` (and `fcapz.discovery.discover_cores()`, and the RPC `discover`
command) needs no chain.  It reads `VERSION` at `0x0000` on every USER chain
(on Intel, `sld_virtual_jtag` instances 1-8), and reads further only on a
chain that answers `"LA"` or `"IO"`.  That first read is safe on a chain
nobody has identified: a register read below `0x2000` lands as a NOP in the
command field of the EJTAG-AXI and EJTAG-UART bridges, while a read of
`0xF000` would be a burst command on the AXI bridge and a write of
`MGR_ACTIVE` its reset.  On a manager it lists every slot, whatever slot is
active, and leaves `MGR_ACTIVE` as it found it.  Chains that answer neither
get the bridges' own identity reads.  The host's slot selection follows the
same rule: it writes `MGR_ACTIVE` on a chain only after `0x0000` and the
manager block have answered.

`Analyzer.probe()` reads whatever slot is active and fails on an EIO.
`Analyzer.probe_optional()` does not: when the analyzer has no slot of its
own and the hub's active slot is not an ELA (an EIO left selected, say), it
selects the first ELA slot and keeps it.  The GUI connects to the first slot
the descriptors call an ELA.

```python
transport = XilinxHwServerTransport(fpga_name="xc7a100t")
manager = ElaManager(transport)
transport.connect()
print(manager.probe_all())

ela0 = Analyzer(transport, instance=0)
ela1 = Analyzer(transport, instance=1)
```

Multiple `Analyzer` objects can share one transport session; each analyzer
re-selects its configured manager slot before probe, configure, arm, status
polling, and readback. The host reads `MGR_ACTIVE` back after each switch and
raises when a manager does not take the slot, or the slot is past
`MGR_COUNT`.  It writes up to three times first: bitstreams built before this
release drop a switch that lands while the pipe refills after a burst.
After that first check, the select travels with every access, in one unit
no other program on the cable can split: one JTAG sequence on `hw_server`,
one `device_lock` on Quartus, one Tcl command line on OpenOCD.  Another
program moving `MGR_ACTIVE` cannot redirect it.
Moving an `Analyzer` to another slot with `select_instance()` drops its capture
configuration, so call `configure()` again.  Do not run captures from two
Python threads against the same transport at the same time. The transport
serializes low-level I/O, but capture workflows still share FPGA JTAG bandwidth
and should be sequenced deliberately.

Two processes can therefore drive different slots of one hub at once (two
CLI runs, or the GUI and a script), as long as each names its slot
(`instance=`).  They cannot share one slot: the core's own settings (its
configuration, `DATA_OFFSET`, the selected segment, EIO outputs) are state
in the hub, and the last writer wins.  Inside one process, share one
transport: the GUI and the RPC server already route a managed EIO through
the analyzer's transport.

`Analyzer.connect()` binds an analyzer without an `instance` to the first
ELA slot of its chain's manager (`bind_manager_slot()`).  Only an analyzer
built on a transport that is already connected has no slot until it is
probed or bound, and it reads whichever slot is active, so another
program's select does move it.  The host reports that instead of
using the wrong slot's data: `configure()`, `arm()`, `reset()` (and so
`force_idle()`) and every readout check that the slot stayed selected
(`MGR_SELECT_COUNT` on hubs with `MGR_CAPS[7]`, and `MGR_ACTIVE`) and raise
`ManagerResetError` when it did not.  Retry the operation; a write that
raised may have reached the other slot.  `status()` polls and the identity
reads of `probe()` are single reads and not checked: a status read from
another slot is caught by the checks at the start of the readout that
follows.  The hub-reset checks (slot and hub epochs, `CAPTURE_GEN`, the burst
header) apply to every analyzer.

Set `NUM_EIOS>0` when the same USER chain should host EIO slots as well.
ELA slots come first, followed by the EIO slots. With `AXI_MON_EN=1`,
the [AXI monitor](19_axi_monitor.md#share-a-chain-with-ela-and-eio) occupies
slot `NUM_ELAS + NUM_EIOS`. Each slot exposes its native register map at
`0x0000` when selected.

```verilog
fcapz_debug_multi_xilinx7 #(
    .NUM_ELAS(2),
    .EIO_EN(1),
    .NUM_EIOS(2),
    .SAMPLE_W(32),
    .TIMESTAMP_W(32),
    .EIO_IN_W(8),
    .EIO_OUT_W(16),
    .EIO_IN_WS({32'd12, 32'd8}),
    .EIO_OUT_WS({32'd16, 32'd4})
) u_debug (
    .ela_sample_clk({clk1, clk0}),
    .ela_sample_rst({rst1, rst0}),
    .ela_probe_in({probe1, probe0}),
    .ela_trigger_in(2'b00),
    .ela_trigger_out(),
    .ela_armed_out(),
    .eio_probe_in({gpio_status1, gpio_status0}),
    .eio_probe_out({gpio_control1, gpio_control0})
);
```

Host-side:

```python
manager = ElaManager(transport)
print(manager.probe())                   # num_slots, active, capabilities
print(manager.slot_info(2))              # EIO0: {"core_id": 0x494F, ...}
print(manager.slot_info(3))              # EIO1: {"core_id": 0x494F, ...}

ela1 = Analyzer(transport, instance=1)
eio = EioController(transport, chain=1, instance=2)
```

The Arty A7 reference design uses this pattern: two ELA slots and two EIO
slots share USER1, while EJTAG-AXI remains on USER4.

## Segmented memory (`NUM_SEGMENTS > 1`)

Segmented memory splits the buffer into N equal-sized segments and
**auto-rearms** after each segment fills.  One arm captures N
trigger events back-to-back, each with its own pre/post-trigger
window.

Reference Arty A7 design uses `NUM_SEGMENTS=4`, so a single capture
run records 4 trigger events into 4 × 256-sample segments.

```python
# Configure with NUM_SEGMENTS=4 in the bitstream
cfg = CaptureConfig(
    pretrigger  = 2,
    posttrigger = 3,             # 2 + 1 + 3 = 6 samples per segment, fits in 256
    trigger     = TriggerConfig(mode="value_match", value=0, mask=0xFF),
)
analyzer.configure(cfg)
analyzer.arm()

# Wait for all 4 segments to fill
analyzer.wait_all_segments_done(timeout=10.0)

# Read each segment independently
for seg in range(4):
    result = analyzer.capture_segment(seg)
    print(f"Segment {seg}: {result.samples}")
```

The host stack uses the `SEG_SEL` register to select which segment
to read back; `seg_start_ptr[seg_sel]` is the buffer offset for that
segment.  Plain `capture()` reads segment 0.

Constraints:

- `NUM_SEGMENTS` must be a power of 2 dividing `DEPTH` evenly.
- `pretrigger + posttrigger + 1` must fit in `DEPTH / NUM_SEGMENTS`
  (the segment size).  The host's `Analyzer.configure()` validates
  this and raises `ValueError: pre+post+1 exceeds segment depth` if
  you try to overflow a segment.

### Continuous capture

On a segmented core the capture can also run as a ring that never
ends (`COMPARE_CAPS` bit 23, every `NUM_SEGMENTS > 1` core).  After its
last segment the core wraps to segment 0 and keeps going, one window
per segment, while the host reads finished windows and releases their
segments.  The core counts the windows it completes, the host the
windows it has released, and the core writes only into released
segments.  When the host falls behind and every segment holds an
unread window, the core waits: it stores nothing and evaluates no
trigger until a segment is released.  It then counts what it misses,
marks the next window as following a wait, and starts that window
afresh, so no window is ever spliced across the pause.

```python
cfg = CaptureConfig(pretrigger=4, posttrigger=11,
                    trigger=TriggerConfig(mode="value_match", value=0xA5, mask=0xFF))
analyzer.configure(cfg)
for result in analyzer.stream_segments():     # arms the core itself
    print(result.seq, result.after_gap, result.samples)
```

Each `CaptureResult` is a triggered window as configured.  With
`raw=True` every stored sample is a trigger instead, and the windows
are consecutive blocks of the sampled signal.  Raw blocks need
`pretrigger=0`, `posttrigger >= 1` and no trigger delay or holdoff
(the host refuses anything else):

```python
seg_depth = 1024 // 4          # DEPTH / NUM_SEGMENTS
cfg = CaptureConfig(pretrigger=0, posttrigger=seg_depth - 1, decimation=9,
                    trigger=TriggerConfig(mode="value_match", value=0, mask=0))
analyzer.configure(cfg)
samples = []
for block in analyzer.stream_segments(count=100, raw=True):
    if block.after_gap:
        print(f"gap before block {block.seq}: {block.lost} samples lost so far")
    samples.extend(block.samples)
```

How fast the ring can run without waiting depends on the link: the
host must read a segment's window in the time the core takes to fill
the other segments.  Over JTAG that is tens to hundreds of kilobytes
per second, so raw blocks keep up with a slow or decimated signal, and
triggered windows with any trigger rate the readout can follow.
`fcapz stream` does the same from the command line (see
[chapter 10](10_cli_reference.md#stream)).

Run-length capture does not combine with the ring (the core runs
a normal segmented capture), and the host refuses raw blocks with
storage qualification.  The external trigger output does not pulse for
raw blocks.

## Runtime probe mux (`PROBE_MUX_W > 0`)

The runtime probe mux lets one ELA observe a wide bus and runtime-
select which `SAMPLE_W` slice to actually capture, **without
resynthesising the bitstream**.  Useful when you want to debug
several different signals at different times but don't have BRAM to
spare for one ELA per signal.

Build-time: set `PROBE_MUX_W` to the total bus width.

```verilog
wire [127:0] all_my_signals;   // 16 different 8-bit slices

fcapz_ela_xilinx7 #(
    .SAMPLE_W    (8),
    .DEPTH       (1024),
    .PROBE_MUX_W (128)
) u_ela (
    .sample_clk (clk),
    .sample_rst (rst),
    .probe_in   (all_my_signals),    // wide bus, 128 bits
    .trigger_in (1'b0),
    .trigger_out()
);
```

Runtime: set `probe_sel` in `CaptureConfig` to pick which 8-bit
slice to capture.  `0` means bits `[7:0]`, `1` means bits `[15:8]`,
... `15` means bits `[127:120]`.

```python
cfg = CaptureConfig(
    ...
    probe_sel = 5,    # capture bits [47:40] of the wide bus
)
```

## Startup arm and trigger holdoff

Two closely related knobs control **when the core is allowed to start
listening** for a trigger:

- `startup_arm`: if enabled, RESET leaves the core armed instead of idle.
  The RTL parameter `STARTUP_ARM=1` makes that behavior the power-up
  default, so a bitstream can come up ready to capture immediately after
  configuration.
- `trigger_holdoff`: ignore trigger hits for N sample-clock cycles after
  `ARM` and after each segmented auto-rearm.

`trigger_holdoff` is useful when the interesting trigger condition is
real, but the first few cycles after arming are noisy or guaranteed to
contain a false positive.

```python
cfg = CaptureConfig(
    ...,
    startup_arm=True,
    trigger_holdoff=8,
)
```

> [!IMPORTANT]
> **Host-initiated captures on a startup-armed bitstream.** Because
> `STARTUP_ARM=1` makes the core boot armed, it may already be armed — or even
> triggered/done — before your host code runs. A bare `configure(cfg); arm()`
> then races that power-up window and can read back a valid-but-unexpected
> capture (clean data, wrong window). Call `Analyzer.force_idle()` between
> `configure()` and `arm()` to reset the core and poll `STATUS` until it is
> verifiably idle:
>
> ```python
> a.configure(cfg)   # cfg.startup_arm defaults False -> clears STARTUP_ARM reg
> a.force_idle()     # discard the boot window; start from known idle
> a.arm()
> result = a.capture()
> ```
>
> `force_idle()` issues a soft reset and re-resets if the core comes back
> armed, as an older core can when the cleared `STARTUP_ARM` register has not
> yet crossed the clock domain, so a single call is enough. It
> is intentionally lossy — skip it when you *want* the from-boot capture (e.g.
> the `STARTUP_ARM` validation tests, which deliberately use raw
> `reset()`/`arm()`). For streaming, `capture_continuous(force_idle=True)`
> establishes idle once before the first arm.

What happens at runtime:

1. The core arms (explicit `ARM`, segmented auto-rearm, or RESET with
   `startup_arm` enabled).
2. Samples still flow into the circular buffer normally.
3. Trigger comparators and sequencer transitions are ignored for
   `trigger_holdoff` cycles.
4. After that window expires, normal trigger evaluation resumes.

This is intentionally different from `trigger_delay`: holdoff suppresses
*early trigger acceptance*, while delay accepts the trigger and moves the
*committed trigger sample* later.

Hardware validation status on the checked-in Arty A7 reference design:

- Configuration/GSR startup is validated by programming the Arty bitstream
  built with `STARTUP_ARM=1`, then reading `STATUS` before issuing any host
  reset/config write.  The reference bitstream uses `DEFAULT_TRIG_EXT=2`
  so the core remains `armed=1` while waiting for the EIO-driven external
  trigger input.
- `startup_arm` is validated deterministically by checking the ELA
  status register after `RESET`: with `startup_arm=True`, the core
  comes back `armed=1`; with `startup_arm=False`, it stays idle.
- `trigger_holdoff` is validated deterministically with an on-chip
  trigger-test hook that generates a known external-trigger stimulus
  a fixed number of sample clocks after the ELA enters `ARMED`.
  The hardware tests confirm that a pulse 2 cycles after arm is
  blocked by `trigger_holdoff=4`, while a stimulus beginning 8 cycles
  after arm is accepted normally.

## Configurable trigger delay

Sometimes the cause of a problem and the moment you want to look at
are **not the same cycle**.  Example: a state machine asserts an
error pulse, but the bug is upstream — you want to see the bus
inputs that caused it, which were a few cycles earlier.

The `trigger_delay` field shifts the **committed trigger sample** N
sample-clock cycles after the trigger event.  The pre-trigger window
counts back from the new trigger position, so you effectively see
"N cycles after the cause" with the same pre/post window structure.

```python
cfg = CaptureConfig(
    ...
    trigger_delay = 4,    # commit trig_ptr 4 cycles after trigger_hit
)
```

What happens at runtime:

1. The comparator fires (`trigger_hit` goes high).
2. Instead of latching `trig_ptr <- wr_ptr` immediately, the FSM
   enters a **delay countdown**: `trig_delay_count <- trigger_delay - 1`.
3. The buffer keeps recording for `trigger_delay` more sample
   clocks (the trigger logic does NOT re-evaluate during the
   countdown).
4. When the countdown reaches zero, `trig_ptr <- wr_ptr` is
   committed and the post-trigger countdown begins normally.

Verified end-to-end on Arty A7 silicon: trigger on ELA0 counter == 0x10
with `trigger_delay=4` → captured trigger sample = 0x14 (= cause + 4
counter ticks, since the reference design's ELA0 probe is a free-running
150 MHz counter). The same Arty manager bitstream also exposes ELA1 on a
separate 130 MHz sample clock with its own xored counter probe.

`trigger_delay = 0` (the default) reproduces the legacy zero-delay
behavior exactly.  Range is `0..65535`.

## Channel mux (`NUM_CHANNELS > 1`)

The channel mux is the **build-time** sibling of the runtime probe
mux.  It lets one ELA core observe N separate `SAMPLE_W`-bit buses,
switching between them at arm time (not on the fly).

```verilog
fcapz_ela_xilinx7 #(
    .SAMPLE_W     (8),
    .DEPTH        (1024),
    .NUM_CHANNELS (4)
) u_ela (
    .sample_clk (clk),
    .sample_rst (rst),
    .probe_in   ({chan_d, chan_c, chan_b, chan_a}),  // 4 × 8 = 32 bits
    .trigger_in (1'b0),
    .trigger_out()
);
```

Runtime: set `channel` in `CaptureConfig` to pick which 8-bit
channel to capture.

```python
cfg = CaptureConfig(
    ...
    channel = 2,    # capture chan_c
)
```

Difference vs `PROBE_MUX_W`:

| | `NUM_CHANNELS` | `PROBE_MUX_W` |
|---|---|---|
| Bus interpretation | N concatenated buses, one per channel | One wide bus, slice arbitrary positions |
| Channel switching | At arm time (latched on arm) | At arm time (also latched on arm) |
| Use case | Several distinct signals | One wide structured bus you want to observe pieces of |
| Cost | Mux N → 1 of `SAMPLE_W` bits | Same |

The two are alternative modes, not stackable: `probe_in` is
`PROBE_MUX_W` bits wide when the probe mux is built and
`NUM_CHANNELS * SAMPLE_W` otherwise.  If both are set, the probe mux
takes precedence and `channel` is ignored.  Pick the one that fits your
bus.

When an arm changes the selection, the probe pipeline still holds a few
samples of the old one.  For those clocks (the probe pipeline length plus
up to two) the core neither stores samples nor evaluates the trigger, an
external trigger included, so no old-selection sample is captured,
compared, or taken as the previous sample of an edge.  A single-segment
core also drops its pre-arm history and refills the pre-trigger window from
the new selection.  An arm that keeps the selection starts at once.

## Deep capture (`fcapz_ela_deep`)

`fcapz_ela_deep` is an ELA whose samples go to memory instead of block
RAM: the ELA's trigger engine (simple trigger, sequencer, delay,
holdoff, external trigger) in front of an `fcapz_dcb` recorder, which
streams every sample into a ring buffer in AXI memory (PL block RAM or
DDR) through its own AXI4 write master.  The ring is read back with the
EJTAG-AXI bridge, or from Linux.  The ELA is built with a 16-sample stub
buffer and no readout path, so it stores nothing of its own.

Both cores share one register seam: the ELA's registers where they always
are, the recorder's at `0x7F00` + offset.  The recorder owns the run:

- its ARM (`ARM_IF`) arms the ELA as well, with the ELA settings in place
  at that ARM; writes to the ELA's `CTRL` are dropped;
- every ELA register write (a dropped `CTRL` write too) steps the
  recorder's `SEQ`, as do the recorder's settings writes and commands, so
  another controller's write between a host's `SEQ` read and its `ARM_IF`
  refuses the ARM.  The guard starts at the `SEQ` read: the host writes
  the ELA first, so a write that lands between the host's ELA settings
  and its `SEQ` read is not caught.  An ARM with the right `SEQ` is still
  refused if the settings are bad or the recorder is busy
  (`STATUS.cmd_rejected`, and `cfg_err` for bad settings);
- the recorder marks the sample the ELA's trigger fired on (after
  `TRIG_DELAY`) at `TRIG_IDX`, and takes the trigger only from the ELA
  arm its own run made, so an aborted run's ELA cannot trigger the next;
- with `TRIG_CFG[1]` (wait for full) the recorder ignores the ELA's
  trigger until the ring has filled, and arms the ELA only then.  A
  forced trigger (`CTRL` TRIGGER or `TRIGGER_IF`) is taken at once either
  way.  With `TRIG_CFG[0]` clear the recorder never arms the ELA, and the
  run ends only on a forced trigger, an ABORT, an overflow or the sample
  limit.

What a finished run leaves:

- `TRIG_IDX` is the trigger sample's index in the run, counting from 0
  at the run's first sample, and is valid when `STATUS.triggered` is set.
  `END_IDX` is the number of samples the run stored, one past the last.
- Sample k is at byte offset (k × `SAMPLE_W`/8) mod `SIZE` from the
  ring's base.  The ring holds samples max(0, `END_IDX` − capacity) to
  `END_IDX` − 1, where capacity = `SIZE` / (`SAMPLE_W`/8): a short run
  fills only part of it, and a `POSTTRIG` of at least capacity overwrites
  the trigger sample itself.
- The results are valid once `STATUS.done` is set, after the last AXI
  write response.

The ring's `SIZE` must be a power of two of at least one burst
(`BURST_LEN` × `AXI_DATA_W`/8 bytes), and its base aligned to `SIZE`,
inside the AXI master's address space; an ARM with other settings is
refused (`STATUS.cfg_err`).  Keep the memory reserved until the run is
over.  When `capture_embedded()` times out it raises and leaves the run
going, so ABORT it (`fcapz dcb-abort --deep-ela`) and wait for
`STATUS.done` before freeing the memory.

v1 limits: one channel and one segment; no storage qualification,
decimation, timestamps, RLE, probe mux or startup arm.  `SAMPLE_W` is a
power of two from 8 to the smaller of 256 (the ELA's limit) and
`AXI_DATA_W`, and `FIFO_DEPTH` must hold at least two bursts.

![The host writes the trigger settings, each write stepping SEQ, then writes ARM_IF with the SEQ it read. A changed SEQ, bad settings or a busy recorder refuses the ARM. Otherwise the run starts, fills the ring once if TRIG_CFG[1] asks, arms the ELA, marks the ELA's trigger sample at TRIG_IDX, records POSTTRIG more samples and ends at END_IDX, and an AXI master reads up to SIZE bytes of samples from the ring. ABORT_IF ends a run early, and that run's late ELA trigger is ignored.](assets/diagrams/deep-ela-run-flow.svg)

Tested in simulation with a one-stage trigger; the sequencer
(`TRIG_STAGES > 1`) and a reset while the recorder is arming the ELA
are not yet covered by a test.

`COMPARE_CAPS` bit 24 tells a host it is talking to one.  From Python:

```python
from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig
from fcapz.dcb import DEEP_ELA_REG_BASE, DeepCapture, DeepCaptureConfig
from fcapz.ejtagaxi import EjtagAxiController

# KV260 deep design: the deep ELA on chain 1, the EJTAG-AXI bridge on 4

rec = DeepCapture(transport, chain=1, axi=EjtagAxiController(transport, chain=4),
                  reg_base=DEEP_ELA_REG_BASE)
rec.connect()
ela = Analyzer(transport, chain=1)
ela.attach()                       # shares the transport
res = rec.capture_embedded(
    DeepCaptureConfig(base=ring_base, size=4 << 20, posttrigger=100_000,
                      wait_full=True),
    ela, CaptureConfig(pretrigger=0, posttrigger=0,
                       sample_width=ela.probe()["sample_width"], depth=16,
                       trigger=TriggerConfig("value_match", 0x1234, 0xFFFF)),
    pre=1000, post=1000)
```

or `fcapz dcb-capture --deep-ela ... --ela-trigger-value 0x1234 --wait-full`.
`dcb-read` and `dcb-capture` read the ring through an `fcapz_ejtagaxi`
bridge on another chain (`--axi-chain`, default 4) that reaches the same
memory.  Bridge wrappers exist for AMD and Intel only; elsewhere, read the
ring with a CPU or another AXI master and use the register-only `dcb-*`
commands.
Both languages: the VHDL twins are `rtl/vhdl/core/fcapz_ela_deep.vhd`
and `rtl/vhdl/core/fcapz_dcb.vhd`, with the same generics and ports.  See [`examples/kv260_dcb`](../examples/kv260_dcb/README.md) for a
KV260 design that records into the PS DDR.

### Adding a deep ELA to a design

There is no `fcapz_ela_deep_<vendor>` wrapper.  The deep ELA's register
bus (`jtag_clk`, `jtag_rst`, `jtag_wr_en`, `jtag_rd_en`, `jtag_addr`,
`jtag_wdata`, `jtag_rdata`) is the same bus every fcapz front end
already drives, so you connect one of those front ends to it:

| Control link | Front end |
| --- | --- |
| JTAG, AMD and Intel | `jtag_tap_xilinx7`, `jtag_tap_xilinxus` or `jtag_tap_intel`, then `jtag_reg_iface` |
| JTAG, Lattice ECP5 | `jtag_tap_ecp5`, then `jtag_reg_iface` with its `tdo_next` output |
| JTAG, Gowin | `jtag_tap_gowin`, then `jtag_reg_iface_gowin` |
| CPU (AXI4-Lite) | `fcapz_axil_regbus` with `ADDR_W=16` and **`REJECT_DATA_READS=0`** |

![A vendor JTAG TAP with jtag_reg_iface, the Gowin TAP with jtag_reg_iface_gowin, or fcapz_axil_regbus with REJECT_DATA_READS=0 drives the deep ELA's register bus. Inside fcapz_ela_deep the ELA trigger engine answers at 0x0000 and the fcapz_dcb recorder at 0x7F00; the recorder arms the ELA and writes the samples over AXI4 into a ring in DDR, HBM or block RAM, which another AXI master reads back.](assets/diagrams/deep-ela-integration.svg)

The AXI4 write master goes to the memory that holds the ring.  Any other
AXI master on that memory reads the ring back: `fcapz_ejtagaxi` on
another JTAG chain, or a CPU.

Copy a template from [`examples/ela_deep`](../examples/ela_deep/README.md)
to start.  There is one per row of the table, and each one elaborates in
a test from the sources in `core.json`.  The templates' README covers the
bus timing rules, the memory side and the gotchas.  Two to know before
you start:

- Keep `REJECT_DATA_READS` at 0 on the AXI-Lite adapter.  `fcapz_ela_axi`
  sets it to 1, and with 1 the adapter refuses reads from `0x0100` to
  `0xFFF3`, which includes the recorder's registers at `0x7F00`.
- PolarFire is not supported yet: `fcapz_dcb` relies on register
  power-up values, which Libero ignores.

`fcapz discover` and `fcapz probe` list a deep ELA as an ordinary ELA.
Run captures with the
`dcb-*` commands and `--deep-ela`, or with `DeepCapture`.  The ordinary
ELA capture commands do not work on it.

## Reading the FEATURES register

When you call `Analyzer.probe()`, the host queries the `FEATURES`
register at `0x003C` to find out which features are compiled into
the bitstream:

```python
info = analyzer.probe()
# {
#   "version_major": 0,
#   "version_minor": 5,
#   "core_id": 0x4C41,
#   "sample_width": 8,
#   "depth": 1024,
#   "num_channels": 1,
#   "has_decimation": True,
#   "has_ext_trigger": True,
#   "has_timestamp": True,
#   "timestamp_width": 32,
#   "num_segments": 4,
#   "probe_mux_w": 0,
#   "compare_caps": 0xB01C3,
#   "compare_modes": [0, 1, 6, 7, 8],
#   "has_dual_compare": True,
#   "rle_width": 0,          # RLE_W; 0 = no run-length capture
# }
```

The bitfield layout in `FEATURES` and the `COMPARE_CAPS` capability mask at
`0x00E0` are documented in
[`specs/register_map.md`](specs/register_map.md), but you should
prefer reading them via `Analyzer.probe()` which returns the
decoded form.

## Resource usage

A small `SAMPLE_W=8`, `DEPTH=1024` ELA fits in about **596 slice LUTs +
0.5 BRAM** with simple USER1 readout, or **912 LUTs + 0.5 BRAM** with
single-chain fast readout (`SINGLE_CHAIN_BURST=1`) on xc7a100t. Enabling
dual comparators, storage qualification, the 4-stage sequencer, or wider
samples grows LUTs/FFs and sometimes BRAM.

The full per-configuration table — Slice LUTs, FFs, BRAM, and the
`arty_a7_top` placed reference rows — is the canonical resource reference in
[`specs/architecture.md`](specs/architecture.md#resource-usage-xc7a100t).

Against the AMD/Xilinx ILA at the same width, depth and trigger
features (ILA counted with its `dbg_hub`), the smallest fcapz build
takes 52-57% of the smallest ILA's LUTs.  Without the sequencer, fcapz
takes 2-4% more LUTs than the ILA for a simpler trigger.  With the
sequencer it takes 39% fewer LUTs at 8 bits and 24% fewer at 64 bits,
and fewer FFs at both.
See [the comparison](specs/architecture.md#against-the-amdxilinx-ila).

The [Arty reference design](../examples/arty_a7/arty_a7_top.v) enables
`DECIM_EN`, `EXT_TRIG_EN`, `TIMESTAMP_W=32`, and `NUM_SEGMENTS=4` together
with EIO and EJTAG-AXI — **post-place** that top-level uses about **2.4k
slice LUTs** (2,371) and **1.5 BRAM tiles** after the EJTAG-AXI FIFO trim
with `DEBUG_EN=0`; the 3,244-LUT figure in the same table is the
historical baseline from before bridge debug telemetry was made optional
(see [`specs/architecture.md`](specs/architecture.md#resource-usage-xc7a100t)).
Your tool and family will vary.

## What's next

- [Chapter 06 — EIO core](06_eio_core.md): the simpler sibling.
- [Chapter 09 — Python API](09_python_api.md): full `Analyzer` API
  reference with worked examples for every feature in this chapter.
- [Chapter 10 — CLI reference](10_cli_reference.md): every flag,
  every option.
- [`specs/register_map.md`](specs/register_map.md): the canonical
  register map if you ever need to hand-craft a non-host driver.
