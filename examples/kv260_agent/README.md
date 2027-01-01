# KV260 FPGA debugging agent

The Cortex-A53 runs the agent and accesses fpgacapZero through HPM0. Tagent's
Bonsai 0.5B engine runs inference in the fabric on the same KV260. The engine
returns one masked action token based on the operator request, a fresh ELA
capture summary, and EIO endpoint status.

| HPM0 address | Device |
| --- | --- |
| `0xA0000000` | Tagent engine registers |
| `0xA0010000` | ELA AXI4-Lite control |
| `0xA0020000` | ELA AXI4 sample readout |
| `0xA0030000` | EIO status and fixture control |

The fixture exposes an AXI-Stream source, a consumer, and a transfer counter.
Its ELA trace records `TVALID` in bit 0, `TREADY` in bit 1, and the 16-bit
sequence number in bits 17:2. EIO input word 0 carries paused/stopped in bits
0/1 and the transfer counter in bits 31:16. In output word 0, bits 0/1 pause
the consumer or stop the source, bit 2 enables periodic backpressure, and bits
5:3 set the source pacing threshold.

## Simulate and fit

Run from the fpgacapZero checkout. Substitute the path to an existing Tagent
checkout with its Bonsai export and the board-tested `tc4` delta. The host
needs Icarus Verilog and Tagent's Python dependencies.

```powershell
$tagent = 'C:/Projects/Ternary/SLM-main'
$env:BONSAI_DIR = 'C:/Projects/Ternary/models/bonsai'
python examples/kv260_agent/simulate.py
python examples/kv260_agent/evaluate.py --tagent $tagent `
    --episodes build/kv260_agent/episodes.jsonl `
    --initial-delta "$tagent/docs/results/toolcall/bonsai/tc4_s0_delta.npz" `
    --out build/kv260_agent/qualified --updates 350 --threads 6
```

The simulator drives the real AXI slaves, captures 52 episodes across 13
workload variants, and verifies 26 post-recovery waveforms. Train, development,
and test variants have distinct capture runs and request wording. Four more
episodes replay the board's default request, 16-sample window and single-word
readout. The initial model and adapted model both use Tagent's exact integer
evaluator. Fine-tuning
updates four rows of the int8 output head. Checkpoint selection uses the
development episodes. A delta is exported when the selected model passes
every held-out and board-preset action and proposes zero unjustified writes.
The JSON report includes each predicted action.

## Build the combined design

Use the Tagent checkout that supplies `hw/vivado/board_bonsai3.tcl`
(`1f65002` was used for this example). The wrapper extends its SmartConnect
before block-design validation and runs Tagent's existing implementation and
timing checks. Its two HP DDR ports and model layout stay in the base design.

Generate Tagent's layout file, then build using Vivado with the KV260 board
files installed.

```powershell
$delta = 'build/kv260_agent/qualified/bonsai_debug_delta.npz'
python "$tagent/tools/bonsai3_stage.py" build/kv260_agent/stage --delta $delta
vivado -mode batch -source examples/kv260_agent/build.tcl -tclargs `
    $tagent build/kv260_agent/stage/generics.tcl build/kv260_agent/impl `
    1 Performance_ExplorePostRoutePhysOpt
```

Set `FCAPZ_AGENT_JOBS=2` to limit concurrent Vivado jobs on a machine with
limited memory.

The routed prototype met timing at 100, 125, and 250 MHz, with +0.128 ns
worst setup slack, +0.010 ns worst hold slack and zero critical CDC or
bus-skew violations. It used 27,042 CLB LUTs. The expanded SmartConnect
accounted for 6,097 LUTs and the debug block for 807 LUTs. Tagent's existing
25,000-LUT whole-design gate rejected this build before staging.

The prototype was separately staged and run on a physical KV260 using a
temporary RAM boot. The A53 agent passed all four fixture cases, verified both
recoveries with a fresh capture, and retried the conflicting case without
changing the fixture. Uncached Bonsai decisions took 2.057–2.087 s. The
supervisor restored the `arducam-imx477` application and reported a clean exit.

After a build passes that gate, use Tagent's `hw/board/stage.py` with the build directory, a fresh staging
directory, and `--tools --delta <absolute path to bonsai_debug_delta.npz>`.
Follow Tagent's KV260 supervisor instructions to start the staged image, then
copy `board_agent.py` and `evidence.py` to the board together.

## Run on the board

The runner expects the combined bitstream, the adapted model in the local
Tagent server, and root access to the demo's MMIO apertures. Run one session at
a time.

```bash
python3 board_agent.py --stage /tmp/tslm --socket /tmp/tslm/bonsai.sock --fault paused
python3 board_agent.py --stage /tmp/tslm --socket /tmp/tslm/bonsai.sock --fault stopped
python3 board_agent.py --stage /tmp/tslm --socket /tmp/tslm/bonsai.sock --fault both
python3 board_agent.py --stage /tmp/tslm --socket /tmp/tslm/bonsai.sock --fault healthy
```

## Physical capture with Bonsai 1.7B

The 1.7B integration uses `build_physical.tcl` with the Qwen3 dictionary-compressed
bn3 image and its matching generics. The PS HPM0 path keeps a single 128-to-32-bit
SmartConnect conversion, followed by the axiZero AXI-Lite decoder in
`kv260_agent_control.v`. Its four 64 KiB banks preserve the address map above.
The ELA sample bank accepts single 32-bit reads and returns DECERR for writes.
The original HP1/HP3 transport paths and 100/125/250 MHz clocks are unchanged.

The derived block-design shell retains the original bn3 engine hierarchy and
uses its original utilization, clock, timing, bus-skew and CDC gates. The
generated `axiZeroLite_agent.v` is based on `AxiZeroLite_1M4S` with 64 KiB
relative address banks.

```powershell
vivado -mode batch -source examples/kv260_agent/build_physical.tcl -tclargs `
    $tagent $qwen3Stage/generics.tcl build/kv260_agent/physical_impl `
    1 Performance_ExplorePostRoutePhysOpt
```

Stage the checked bitstream using the accelerator's `hw/board/stage.py` with
`--qwen-data $qwen3Stage`, including the matching integer reference cases. Run
its supervisor to pass model parity and speed checks before serving. The learned
head and browser harness execute on the A53. Deploy `debug_fpga_live.py` and its
dependencies alongside the policy NPZ and launch on the board with `--physical`:

```bash
python3 debug_fpga_live.py --stage /tmp/tslm-fcapz --policy policy-head.npz \
    --probe-policy probe-policy.npz --audit agent-audit.jsonl \
    --token-port 18567 --port 17470 --physical
```

The tokenizer API must be reachable at the configured loopback port. The
physical backend checks ELA/EIO identities, reads the capture memory over AXI,
and verifies the EIO output register after each approved change. The monitored
core is the synthesized numbered-beat AXI-Stream fixture. Its accepted-transfer
counts and sequence ordering come from the actual FPGA samples.

The physical shell enables `PROBE_MUX_W=64` with two 32-bit banks. Bank 0
contains AXI `TVALID`, `TREADY` and the 16-bit data sequence. Bank 1
contains the handshake, transfer, periodic gate, phase, endpoint control
bits and accepted-beat counter. The acquisition head selects named trigger
conditions and the capture bank using Bonsai's FPGA residual and prior
capture outcomes. The harness writes and verifies `PROBE_SEL`, `TRIG_MASK`,
`TRIG_VALUE`, and the pre/post-trigger window; checks the trigger sample;
and limits the investigation to three follow-up captures. EIO changes still
require operator approval.

Fit the acquisition head from the exact running FPGA model before deploying
it alongside the browser runtime:

```powershell
python examples/kv260_agent/train_probe_policy.py --host $kv260 `
    --stage /tmp/tslm-fcapz --out build/kv260_agent/probe-policy
```

With the console forwarded to the host on port 17470, verify the hardware
diagnostics and four approved recoveries through the same API as the browser:

```powershell
python examples/kv260_agent/verify_physical_live.py --report build/kv260_agent/fcapz-live-smoke.json
python examples/kv260_agent/verify_probe_live.py --report build/kv260_agent/fcapz-probe-smoke.json
```

`physical_control_tb.sv` tests the shared control aperture, including the
accelerator's upper register offsets, ELA/EIO IDs, response backpressure,
sample-write rejection, and fault/recovery captures.

The `--fault` option sets only the fixture. Every case sends the same default
request to Bonsai. The runner checks the selected write against the capture
and current EIO state before applying it. Successful recovery requires a
second capture with consecutive accepted packets. Conflicting evidence
produces `inspect_again`, which retries once and exits with status 2 if
the evidence stays inconclusive. The JSON lines include the
raw trace words, summary, selected action, and verification result.

## Browser demo

The browser agent uses Bonsai for both the next tool decision and the generated
reply. It carries the recent conversation and actual tool results into the next
call. The tool set includes live status, 16- or 32-cycle captures, saved traces,
and diagnosis. A model request to change the test fixture or recover the stream
creates a single-use browser approval. Recovery still requires a fresh capture
and the board runner’s EIO write check.

Fit the conversational head on the host and export it with Tagent. The trainer
supervises every reply token and tests complete generated replies on held-out
wording. The transformer and the four existing diagnostic head rows are frozen.

```powershell
python examples/kv260_agent/train_dialogue.py --tagent $tagent `
    --initial-delta build/kv260_agent/qualified/bonsai_debug_delta.npz `
    --out build/kv260_agent/dialogue
python "$tagent/tools/bonsai3_stage.py" build/kv260_agent/dialogue/stage --delta `
    build/kv260_agent/dialogue/bonsai_dialogue_delta.npz
```

The same trainer accepts `--refine-plan` or `--refine-answer` with an existing
dialogue delta as `--initial-delta`. The tool and reply token sets are disjoint,
so a tool refinement preserves generated replies and a reply refinement
preserves tool choices.

Stage the tuned model image and its matching golden, `dialogue_tokens.txt`,
`bonsai_dialogue.py`, `dialogue_harness.py`, `web_demo.py`, `web_demo.html`, and
`bard0-logo.png` next to the board runner. The web UI binds to the board’s
loopback interface. Forward the same port over SSH and open
`http://127.0.0.1:17462`.

The managed RAM boot bundle enables `fcapz-prototype.service` and
`fcapz-demo-web.service` at `multi-user.target`. It runs the golden model checks,
keeps the engine ready through inactivity, and exposes the browser as soon as
Bonsai is listening. The FPGA stays loaded with the demo while this service
runs, so the camera is paused during that time. The boot bundle is loaded via
the KV260 TFTP boot workflow.

For a development session that you manage manually, launch the UI and click
**Start demo**. To attach to a supervisor you started separately, set
`--log-start` to the byte size of its log before that run. Use `0` if the
supervisor is writing a fresh log.

```bash
python3 web_demo.py --stage /tmp/tslm --port 17462
```

Use the fixture buttons to pause the receiver, stop the sender, or reset both.
Ask a question in ordinary language and follow up using the evidence in the
conversation. **Details** shows the signal traces and the measured Bonsai rates.
In a manual session, **End demo** shuts down Bonsai so the supervisor restores
the camera.

Run the hardware conversation checks through the forwarded browser endpoint.
This pauses and stops the test stream, verifies that conversation alone leaves
the fixture unchanged, then checks an approved repair and its replay protection.

```powershell
python examples/kv260_agent/test_live_dialogue.py --out build/kv260_agent/dialogue/kv260-test.json
```

`retune_tools.py` pairs easily confused requests and replays cached planner
examples to limit regression. It selects a checkpoint on the validation sets
and then scores the untouched contrast holdout. Use the deployed delta as
`--initial` and the delta and cache from the earlier `--refine-plan` run as
`--replay-initial` and `--replay-cache`.

`test_tool_routes.py` scores the same 24 prompts through the physical Bonsai
socket and records the tool choices without executing them. Run it with
`--stage <board-stage> --out <result.json>`. Then run `test_live_dialogue.py`
with `--contrast-phrasing` to check capture, diagnosis, approval, and recovery
with the new wording on the fixture.

## Physical FPGA versus CPU-only comparison (Bonsai 1.7B)

Use the validated instrumented bn3 1.7B stage (100 MHz control, 125 MHz
compute, 250 MHz AXI transport, HP1/HP3). Train the CPU policy on the
existing training/dev splits and export the small NumPy checkpoint:

```powershell
python examples/kv260_agent/train_cpu_comparison.py --general $generalData --probe $probeData --counter $counterData --out cpu-comparison.npz
```

Here `$generalData` is the directory containing the general and supplement
policy rows, `$probeData` is the fixture probe dataset JSON, and
`$counterData` is the full-inference counter dataset JSON. The CPU baseline
uses word and character TF-IDF, a trained linear intent/action head, numeric
observations, probe history and the same allowed-tool masks as Bonsai.
It runs on the board without an LLM or scikit-learn.

Copy the comparison checkpoint and the Python/HTML console sources into the
validated stage. For the existing pinned-model supervisor and tokenizer
tunnel, start the agent on the KV260 with:

```bash
python3 debug_fpga_live.py --stage /tmp/tslm-reliable17 --policy policy-head.npz --probe-policy probe-policy.npz --accelerator-policy accelerator-policy.npz --cpu-comparison cpu-comparison.npz --audit audit.jsonl --physical --port 17470
```

The console opens in comparison mode and accepts arbitrary requests. A
comparison performs independent policy decisions on the same fixture.
Matching acquisitions reuse the exact raw capture and corresponding counter
snapshot within that request. Different acquisitions run on real hardware.
The accelerator workload can run on the FPGA even for the CPU-only agent;
its inference is the **debug target**, not the CPU's decision mechanism.
Each agent has its own conversation and trace history. Comparisons do
not apply repairs; switch comparison off to use the usual approval flow.
The latency displayed as decision time excludes the debug workload and
generated explanation.

Run a fresh labeled comparison against the forwarded endpoint:

```powershell
python examples/kv260_agent/verify_comparison_live.py --out comparison-live-results.json
```

The checked-in `comparison-live-summary.json` records the physical
comparison and `bonsai-general-policy-ablation.json` and
`bonsai-ddr-ablation.json` record the earlier held-out studies. Reproduce
the earlier ablations with `measure_general_ablation.py --data <general-dir>
--out <report>` and `measure_counter_ablation.py --data <counter-dir>
--out <report>`. The cached general residuals came from tuned CPU GGUF
inference; the counter residuals came from the KV260 FPGA. Probe accuracy
and first-route accuracy do not establish correctness of generated replies.

## Evidence-grounded explanation gain refinement

The explanation update trains the actual Bonsai output-normalization
weights used by greedy FPGA decoding. The existing ternary matrices,
accelerator architecture, tool-selection heads and CPU policy are frozen.
The training examples use separate physical FCAPZ acquisitions in each
split. Wording is also held out by split.

1. On the KV260, temporarily reserve the instrumented ELA/EIO and run
   `collect_reply_evidence.py --out reply-evidence.json`. It restores the
   original fixture control.
2. On the host, run `prepare_evidence_replies.py --evidence reply-evidence.json
   --out reply-rows.json` against the local tokenizer.
3. On the board, reserve the inference socket and run
   `collect_reply_residuals.py --socket <socket> --rows reply-rows.json
   --out evidence-residuals.bin --generations evidence-base-generations.json`.
   The collector uses the identical cached KV prefix and captures each
   teacher-forced hidden state from the FPGA. The baseline generations
   are held-out complete replies, separate from the training features.
4. On the host, run `train_evidence_gain.py` with the rows, residuals, the
   validated stage, its matching tuned GGUF, the checkpoint's gguf-py
   directory and the output directory. The optimizer changes 2048 signed
   Q11 gains; it simulates A8 activation quantization during training and
   selects using development loss only.
5. Run `stage_evidence_gain.py` with the same stage and checkpoint,
   the learned gain file, the matching integer-model calibration, the bn3
   repository and gguf-py directory. The stage verifies that exactly the
   4096-byte gain region may differ, validates all existing residual
   golden words, computes new greedy reference tokens, and generates an
   updated stage manifest.
6. Run the standard KV260 supervisor with the candidate stage. It must
   pass the residual, generation, stop/resume and speed tests. Reserve the
   inference socket for `generate_evidence_replies.py` to evaluate the
   same held-out complete replies. Use `review_evidence_replies.py` to
   decode the paired model outputs for factual review. The live
   `verify_evidence_tuning_live.py` runs a separate fresh set of requests
   against the CPU-only comparison agent.

Keep the baseline stage available for rollback. The fixed-point token
training metric is a teacher-forced approximation to complete reply
quality; review the free-running explanations against their physical
evidence before choosing a checkpoint for the public demo.

For the validated explanation-selection head, train on the same
physical residuals:

```powershell
python examples/kv260_agent/train_grounded_reply.py --rows reply-rows.json --residuals evidence-residuals.bin --out explanation-policy.npz
```

Copy `grounded_reply.py` and the matching head to the candidate stage,
then add `--explanation-policy explanation-policy.npz` when launching
`debug_fpga_live.py`. The head chooses a diagnosis, history interpretation,
or endpoint emphasis using Bonsai's actual hidden state. Diagnosis and
history also use the measured numeric evidence. The console validates the
chosen class against the measurement before formatting the explanation.
It retains the raw free-running generated output separately so the operator
can distinguish improvements to the neural model from evidence validation.

The complete measured results are in `evidence-reply-tuning-report.json`.
The report distinguishes teacher-forced token scores, manually reviewed
complete generated answers, learned explanation-selection accuracy and
the full live CPU-only comparison. A grounded response is a validated
rendering of measured evidence and does not establish that Bonsai's raw
generative explanation was correct.

## Raw generative vocabulary-projection refinement

A stronger experiment adapts actual output vocabulary rows while freezing
the transformer, input token embeddings, tool heads, FPGA logic, and scale
dictionary. It uses fresh physical acquisitions and a concise raw evidence
prompt (register states, handshake counts, trigger conditions and saved
transfer counts). The ground-truth diagnostic label is omitted from the
generation prompt.

1. Run `collect_raw_reply_evidence.py` on the instrumented board, and
   `prepare_raw_reply_rows.py` against the real tokenizer. The acquisition
   uses distinct train/dev/test wording and pacing settings.
2. Collect teacher-forced residuals only for training and development.
   Generate the prior model's complete replies on the identical new
   held-out prompts using `generate_evidence_replies.py`.
3. Run `train_vocab_projection.py` with the new training/dev residuals,
   prior training-only replay, the matching gain-stage checkpoint and the
   existing dictionary. It optimizes a subset of real vocabulary rows with
   ternary straight-through projection and existing dictionary scales.
   Development loss selects the patch.
4. Run `stage_vocab_projection.py`. The physical final head is separate
   from the raw input embeddings. The packer verifies the base head against
   its exact bytes, rewrites only changed output spans, retains the same
   image dimensions, and recomputes integer-reference generation using the
   independently patched head.
5. Start the candidate with the standard supervisor, then run
   `generate_evidence_replies.py` on the new held-out rows. Start the live
   console without `--explanation-policy` to present the raw output of the
   tuned model, and compare it to the CPU-only policy's evidence responses.

The vocabulary projection patch is an FPGA model-image artifact. The
original GGUF supplies the frozen embeddings and transformer and the
separate patch supplies the adapted output rows; the candidate's full
model is represented by the staged binary and the patch, rather than by
a modified tied-embedding GGUF alone.

The second prompt format includes the actual FCAPZ EIO control state
alongside raw TVALID/TREADY and accepted-beat counts. For diagnosis and
history it appends a generic "Diagnosis:" or "Comparison:" heading to the
assistant prefix; the factual content remains generated by the FPGA model.
Run `refine_raw_reply_format.py` to prepare the formatted rows and fresh
residual collection. Its merge function reuses exact unchanged status and
identity residuals. Pass `--prompt-format 2` to the projection stage packer
so the console uses the same format during live replies.

The measured results are in `raw-vocab-tuning-report.json`. In the final
held-out review, 6 of 16 raw responses were fully correct, including all
three history comparisons but none of the six diagnoses. The five fresh
live comparison requests yielded two correct raw Bonsai explanations and
five correct CPU-only explanations; both selected the expected tool five
times. Teacher-forced development token accuracy rose to 214/225, so it
is insufficient as a checkpoint acceptance metric for this task. The
raw vocabulary experiment should remain an experimental model until its
free-running diagnoses pass independent evidence evaluation.

## Quantization-aware decoder LoRA

The next experiment trains LoRA factors in the MLP down projections of
Qwen3 decoder blocks 26 and 27. The earlier 26-block prefix is cached by
`bonsai_decoder_features.cpp` using the existing Q2_0 llama.cpp runtime.
`train_decoder_qat.py` differentiates through both remaining blocks, using
the checkpoint's Q2_0 weights, simulated A8 activation and Q11 residual
quantization, calibrated KV scales and exact existing dictionary scales.
The effective LoRA weight is rounded to ternary codes during every forward
pass. Only the low-rank factors are optimized. The input embeddings, output
projection, layer gains and tool-policy heads are fixed during this run.

1. On the physical board run `collect_lora_evidence.py`. It collects separate
   train/dev/test FCAPZ windows with both probe banks and restores EIO state.
   Static disabled-endpoint cases use a measured untriggered bank-0 window
   and an independent state-bank capture.
2. Run `prepare_lora_rows.py` against the existing tokenizer; it produces
   the token rows and splits. Use `bonsai_decoder_features.cpp` to produce
   `frozen-prefix.bin` from `fit-tokens.txt` and the gain-tuned GGUF. Keep
   test prompts and outputs out of training and checkpoint selection.
3. Train with `train_decoder_qat.py`, supplying the frozen prefix, the deployed
   stage, checkpoint, calibration and separate vocabulary projection patch.
   It saves the LoRA factors and the projected ternary weights.
4. Stage candidate weights using `stage_decoder_qat.py`. It verifies the old
   packed matrices, rewrites only the four existing two-port down-projection
   spans and generates fresh integer-reference residuals and greedy tokens.
   `swap_decoder_spans.py` makes a small checksum-verified model delta for
   replacing a quiesced model image between candidates.
5. Compare complete raw answers on physical development prompts before
   selecting the candidate. Run the held-out questions only after selection;
   separately exercise the actual console and learned tools with
   `verify_decoder_qat_live.py`. `audit_decoder_alignment.py` compares
   simulator token predictions against exact board residuals and the two
   vocabulary projections on selected teacher-forced development prefixes.

The training simulation is an approximation of the physical integer
transformer. The exported candidate is validated by independent integer
reference parity on the FPGA; quality must be measured from free-running
physical replies. Teacher-forced token accuracy alone is insufficient.

The measured report is `decoder-qat-report.json`. The held-out benchmark
improved from 22/46 to 30/46 complete factual answers, including diagnoses
from 1/18 to 5/18. The two development candidates each got 7/24 diagnoses
correct; step 200 was selected because it solved one matched zero-transfer
triple. Neither solved a matched backpressure/pacing pair. On nine new live
requests, both systems selected all expected actions (eight learned routes
and one shared accelerator router); the eight raw-language replies yielded
5/8 for Bonsai and 8/8 for the deterministic CPU system. The selected model
is experimental. End the FFN sweeps. The next distinct experiment is attention
adaptation with matched equal-count and different-cause evidence.

## Matched-evidence attention LoRA

`collect_attention_pairs.py` acquires new independent FCAPZ parents for
matched questions. A group contains the six stream conditions and an
additional pacing count where available. The backpressure/pacing pair has
the same accepted count and window length, with opposite TVALID/TREADY
limitations. The paused/stopped/both triple has zero accepted transfers.
Both-disabled captures include the case where a pending AXI valid beat must
hold. Shorter windows are contiguous crops of separately captured parents;
their prompts contain the measured crop counts without claiming a cropped
trigger. The parent identities, control fields, and full captured words are
retained in the evidence file.

`prepare_attention_rows.py` creates disjoint question families and physical
capture splits using the existing format-2 diagnosis prompt. Cache the new
fit rows using `bonsai_decoder_features.cpp` and the gain-tuned checkpoint,
then invoke the preparation script with `--prior-rows` and `--prior-cache`
to merge non-diagnosis replay anchors from the prior fit cache.

`train_attention_qat.py` freezes the deployed FFN patch, output projection,
gain and all unselected attention matrices. It trains rank-16 Q/V LoRA in
layer 26 using the same ternary group-scale dictionary as the FPGA. The
objective combines weighted answer-token CE with a symmetric margin at the
first differing target token for identical-question positive pairs, the
zero-transfer triple, and same-cause count contrasts. The simulator records
V clipping and development group scores. `audit_attention_dev.py` compares
simulated baseline token decisions with the actual physical baseline using
the deployed FFN patch and the same head.

Use the original FFN-tuned stage for both training and export. To extend a
layer-26 checkpoint while retaining it exactly, pass `--layers 26 27`,
`--initial-patch <layer26/attention-lora.npz>` and `--freeze-warm` to the
trainer. Export the resulting composite attention patch against the same
original FFN-tuned stage.

`stage_attention_qat.py` verifies and rewrites only the Q/V spans for active
layers, preserves the earlier FFN changes, and generates the independent
integer parity reference. The existing `swap_decoder_spans.py` verifies
the complete image and individual spans during a quiesced model change.
Select a checkpoint from raw physical development replies before decoding
the sealed test. `verify_attention_live.py` repeats identical questions on
opposite root causes and exercises status, history, identity and the
self-accelerator inspection route.

The measured report is `attention-qat-report.json`. We collected 264 physical
parents with 490 matched probe windows, used 168 new training diagnoses and
64 prior replay examples, and selected layer 26 step 120 on physical
development replies. Layer 27's extension improved matched positive pairs
on development but reduced overall diagnosis quality and clean termination.
It was rejected before opening the holdout.

On 64 held-out questions the selected model improved from 24 to 43 correct
replies, including diagnoses from 16/54 to 35/54 and complete matched
backpressure/pacing pairs from 0/8 to 5/8. Correct accepted/total ratios rose
from 40/54 to 52/54. Zero-transfer triples remained at 1/8. The model still
misdiagnoses some healthy streams and short-window captures.

Ten new interactive requests produced 10/10 expected initial actions for
Bonsai and 8/10 for the CPU policy. Both scored 6/9 strict factual replies.
Bonsai captured opposite handshake conditions and selected distinct probes
when the CPU chose status on both requests. The raw receiver-backpressure
explanation was incorrect despite correct probe selection. The accelerator
counter snapshot is shared and separately verified. The selected image is
473,686,016 bytes with 414,967 changed bytes, and passed integer, decoding
and speed checks on the KV260 with the existing HP1/HP3 configuration and
100/125/250 MHz control, engine and transport clocks.
