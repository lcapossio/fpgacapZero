# Contributing to fpgacapZero

Thank you for your interest in contributing! This document covers the expected
workflow, code conventions, and — most importantly — how to run and extend the
test suite, including the OpenOCD backend which needs more real-hardware
coverage.

## Contents

- [Getting started](#getting-started)
- [Branch and commit rules](#branch-and-commit-rules)
- [Code style](#code-style)
- [Testing](#testing)
  - [Unit and integration tests (pytest)](#unit-and-integration-tests-pytest)
  - [RTL simulation](#rtl-simulation)
  - [Hardware tests — hw_server backend](#hardware-tests--hw_server-backend)
  - [GUI + hardware (opt-in)](#gui--hardware-opt-in)
  - [Hardware tests — OpenOCD backend](#hardware-tests--openocd-backend)
- [Adding new tests](#adding-new-tests)
  - [Where OpenOCD coverage is most needed](#where-openocd-coverage-is-most-needed)
- [Testing on other vendors and boards](#testing-on-other-vendors-and-boards)
  - [Validation status](#validation-status)
  - [Adding a new board example](#adding-a-new-board-example)
  - [Lattice ECP5](#lattice-ecp5)
  - [Intel / Altera](#intel--altera)
  - [Gowin](#gowin)
  - [Reporting a new board result](#reporting-a-new-board-result)
- [Pre-push checklist](#pre-push-checklist)
- [Reporting bugs](#reporting-bugs)
- [License](#license)

---

## Getting started

```bash
git clone https://github.com/lcapossio/fpgacapZero.git
cd fpgacapZero
pip install -e ".[dev]"
```

Python 3.10 or later is required. pip installs the only runtime
dependencies, `tomli-w` and (on Python 3.10) `tomli`. OpenOCD and
Vivado/XSDB are optional and only needed for hardware tests.

---

## Branch and commit rules

- All work targets the `main` branch directly. Feature branches are fine for
  development but PRs must merge into `main`.
- Commits must not include build artifacts (`.bit`, `.xpr`, Vivado log files,
  compiled simulation files).
- Commit messages must not reference AI tooling or agent names.
- The repository must remain runnable from a clean checkout at all times.
- Update `README.md` (and any relevant section) before your PR is ready for
  review. Do not merge documentation-free feature commits.
- Update the **user manual** when user-visible behaviour changes: the manual
  lives under `docs/` (chapter index: `docs/README.md`). Touch the chapters that
  describe what you changed (workflows, CLI, registers, GUI, transports, …).
- Chapter 10's option tables and `docs/specs/python_api.md` are generated from
  the CLI parser and the `fcapz` docstrings. After changing either, run
  `python tools/gen_docs.py`; CI fails if they are out of date. Only
  Markdown that GitHub renders belongs in `docs/`: `mkdocs build --strict`
  (see `mkdocs.yml`) rejects site-only syntax and broken links.
- `tests/test_docs_sync.py` checks the hand-written examples in the
  top-level manual pages (`docs/*.md`) and the root `README.md`: Verilog
  snippets must only use parameters and ports the `rtl/` module has,
  `fcapz ...` commands in shell blocks must parse (lines with placeholder
  syntax such as `<file>` or `...` are skipped), and version-register
  values, `version_major`/`version_minor`/`version_patch` fields and
  `FCAPZ_VERSION_*` excerpts must match `VERSION`. It does not read
  `CONTRIBUTING.md`, `docs/specs/` or the example READMEs, and a bare
  version string such as `0.5.2` is not checked, so update those by hand.
  Mark an example that is deliberately not current (a past measurement, an
  illustration) with `<!-- docs-sync: skip (why) -->` on the line before
  it.

---

## Code style

### File headers

Every source file must carry an SPDX header on the first two lines:

**Python / TCL / XDC / CFG:**
```
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
```

**Verilog / SystemVerilog:**
```
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
```

### Python

- Lint with `ruff check .` (config is in `pyproject.toml`).
- Line length target: 100 characters.
- No absolute paths anywhere — use `Path(__file__).resolve().parent` anchoring.
- Python is the only scripting language for host-side code.

### RTL

- All tools must be found on `PATH`; no hardcoded install paths.
- Vendor-specific primitives (BSCANE2, JTAG_USER_CODE, …) belong in the
  wrapper files under `rtl/`, not in the portable core.
- New RTL features must have a corresponding testbench under `tb/` and a
  simulation entry added to `sim/run_sim.py`.

---

## Testing

### Unit and integration tests (pytest)

```bash
pytest tests/ -v
```

These tests run against a `FakeTransport` (no hardware required) and cover the
CLI, RPC server, event-extraction helpers, EJTAG-AXI, and EJTAG-UART layers.
They must pass before any push.

The default suite also contains host-side regressions for JTAG readback
pipeline behavior.  In particular, `tests/test_transport.py` verifies that
USER1 block reads and USER2 burst reads discard their priming captures, and
`tests/test_host_stack.py` verifies that unstable timestamp blocks are re-read
before the GUI/VCD path sees them.  CI runs those tests explicitly after the
full default suite so stale readback words cannot quietly become a viewer issue
again.

**Default pytest filter:** `[tool.pytest.ini_options]` in `pyproject.toml` sets
`addopts` to include `-m "not hw"`, so tests marked `@pytest.mark.hw` are
**not selected** when you run `pytest tests/ -v`. That keeps CI and machines
without boards green. To collect `hw`-marked tests as well, override the option
(for example `--override-ini='addopts=-p no:cacheprovider'`). The GUI+hardware
module still **skips at runtime** unless you set `FPGACAP_GUI_HW=1`; see
[GUI + hardware (opt-in)](#gui--hardware-opt-in).

Install **GUI test dependencies** for the full suite (CI uses `pip install -e ".[dev,gui,mcp]"`):

```bash
pip install -e ".[dev,gui]"
```

**Markers:** default pytest excludes `@pytest.mark.hw` (see `pyproject.toml`). GUI-related tests under `tests/` are marked `@pytest.mark.gui` so you can run `pytest -m gui` or `pytest -m "not gui"` as needed. GUI tests use `pytest-qt` (`qtbot`); they do not require a visible display when CI uses an offscreen platform plugin. Pure helpers (e.g. `tests/test_connect_errors.py` for connect error text) run with the default suite and are not GUI-marked. `tests/test_surfer_integration_smoke.py` is skipped unless `surfer` is on `PATH` (checks `surfer --help` for CLI stability / embed feasibility).

Window state for `fcapz-gui` is persisted in `fcapz-gui-window.ini` beside `gui.toml` (same config directory as in the README). When adding UI that must survive restarts, extend that INI via `QSettings` rather than inventing a new path.

### RTL simulation

```bash
python sim/run_sim.py              # run RTL lint, then all testbenches
python sim/run_sim.py --lint-only  # run only the shared iverilog -Wall lint set
python sim/run_sim.py fcapz_ela    # lint, then one testbench
```

Requires [Icarus Verilog](https://steveicarus.github.io/iverilog/) (`iverilog`
and `vvp`) on PATH. The default regression always runs `iverilog -Wall`
before simulation.  CI runs the same command in its RTL lint job, so a
testbench added to `DEFAULT_TESTBENCHES` in `sim/run_sim.py` runs there too.
A testbench must end with `$fatal` on a failure or a timeout: the runner goes by
the exit code.

### Hardware tests — hw_server backend

Requires an Arty A7-100T connected via USB and Vivado 2022.2+ on PATH.

```bash
# programs the FPGA automatically, then runs all hw integration tests
pytest examples/arty_a7/test_hw_integration.py -v

# skip if no hardware attached
FPGACAP_SKIP_HW=1 pytest examples/arty_a7/test_hw_integration.py -v
```

Set `FPGACAP_SKIP_HW=1` in CI or when no board is available; the suite will
skip gracefully.

The Kria KV260 (Zynq UltraScale+ MPSoC) suite runs the same way over its
on-board USB-JTAG. Over `hw_server` it programs the board once, through RPC
`connect`:

```bash
pytest examples/kv260/test_hw_integration.py -v
```

It also runs over the carrier card's FTDI channel directly, through D2XX
(`FPGACAP_FTDI_DEVICE` defaults to `ML Carrier Card A`,
`FPGACAP_FTDI_TCK_MHZ` to 15). FTDI does not program a Zynq UltraScale+, so
load the bitstream first (a `hw_server` run of the suite does), then stop
`hw_server`:

```bash
FPGACAP_BACKEND=ftdi pytest examples/kv260/test_hw_integration.py -v
```

### GUI + hardware (opt-in)

`tests/test_gui_hw_capture.py` exercises **fcapz-gui** (`MainWindow`) against
real JTAG: connect from the UI, then single and continuous captures with the
same Arty-style counter sanity checks as the integration suite. Tests are
marked `@pytest.mark.gui` and `@pytest.mark.hw`.

For the Arty reference counter, the hardware and GUI+hardware tests require
every adjacent captured sample to increment by +1 when decimation is disabled.
This is intentionally stricter than checking for a long valid prefix: a stale
or partially primed burst word near the end of the capture must fail the test.

They are **skipped** unless `FPGACAP_GUI_HW` is set to `1`, `true`, or `yes`.
If `FPGACAP_SKIP_HW` is set, they skip (same convention as
`test_hw_integration.py`). Full environment contract and optional variables
(`FPGACAP_BACKEND`, `FPGACAP_BITFILE`, ports, tap, `FPGACAP_CONTINUOUS_CAPTURES`,
…) are documented in the module docstring at the top of that file.

Because of the default `-m "not hw"` in `pyproject.toml`, pass an override when
you want pytest to collect this module:

```bash
# Linux / macOS
FPGACAP_GUI_HW=1 python -m pytest tests/test_gui_hw_capture.py -v --tb=short \
  --override-ini='addopts=-p no:cacheprovider'
```

```powershell
# Windows PowerShell
$env:FPGACAP_GUI_HW = '1'
python -m pytest tests/test_gui_hw_capture.py -v --tb=short `
  --override-ini='addopts=-p no:cacheprovider'
```

### Hardware tests — OpenOCD backend

> **This area needs the most help.** The OpenOCD transport is implemented but
> has limited real-hardware validation. Contributions of test reports, bug
> fixes, and new test cases for the OpenOCD path are especially welcome.

**Setup**

1. Install [OpenOCD](https://openocd.org/) with FTDI support and ensure the
   `openocd` binary is on PATH.
2. Connect your JTAG adapter. The Arty A7 onboard FT2232H is supported
   out of the box:

```bash
openocd -f examples/arty_a7/arty_a7.cfg
# OpenOCD now listens on port 6666
```

For other adapters, copy `examples/arty_a7/arty_a7.cfg` and adjust `ftdi
vid_pid`, `ftdi channel`, and the IDCODE to match your device.

**Manual smoke test**

```bash
# In a second terminal (OpenOCD must already be running):
fcapz --backend openocd --port 6666 probe
fcapz --backend openocd --port 6666 capture --pretrigger 0 --posttrigger 63 --trigger-mask 0 --sample-clock-hz 150000000 --out /tmp/out.json
```

**Running the hardware suite against the OpenOCD backend**

The integration test file selects its transport from the `FPGACAP_BACKEND`
environment variable. OpenOCD does not program the FPGA, so load the Arty
reference bitstream first (for example with Vivado's Hardware Manager, or a
`hw_server` run of the suite), then start OpenOCD and run:

```bash
FPGACAP_BACKEND=openocd FPGACAP_OPENOCD_PORT=6666 \
    pytest examples/arty_a7/test_hw_integration.py -v
```

`FPGACAP_OPENOCD_TAP` overrides the TAP name (default `xc7a100t.tap`). The
test that needs programming on connect (`TestStartupArmGsr`) skips over
OpenOCD, and the UART tests need their separate loopback bitstream.

**Reporting an OpenOCD result**

When you run a test (pass or fail) against a real board, please open an issue
or PR with:

- OpenOCD version (`openocd --version`)
- Adapter and board (vendor, model, JTAG speed used)
- FPGA device and IDCODE
- Which test(s) passed or failed
- Full OpenOCD log if a test failed

---

## Adding new tests

### Where OpenOCD coverage is most needed

The Arty suite already runs its probe, register, capture, EIO, EJTAG-AXI
and AXI-monitor tests over OpenOCD with `FPGACAP_BACKEND=openocd` (see
above); what is scarce is reported runs on real boards. OpenOCD is
hardware-validated on the Gowin BRS-100 and the PolarFire SoC Discovery Kit,
and the AMD/Xilinx path is less exercised than `hw_server`. Contributions
in any of these areas are warmly welcomed:

| Area | File to look at | What to add |
|------|-----------------|-------------|
| Arty A7 over OpenOCD | `examples/arty_a7/test_hw_integration.py` | A full run with `FPGACAP_BACKEND=openocd`, reported as below |
| EJTAG-UART TX/RX | same (`TestEjtagUartLoopback`, `FPGACAP_UART_HW=1`) | A run over OpenOCD with the UART loopback bitstream |
| Other boards | the board's `examples/<board>/test_hw_integration.py` | Runs over OpenOCD on boards not yet reported |
| Non-Xilinx adapters | new file | A `.cfg` + test for any supported adapter |

When adding hardware tests that can work with either backend, parametrize on
the transport rather than duplicating test logic:

```python
import pytest

@pytest.fixture(params=["hw_server", "openocd"])
def transport(request):
    if request.param == "hw_server":
        ...
    else:
        ...
```

### General test guidelines

- Unit tests go in `tests/`. They must use `FakeTransport` or mocks and must
  not require any hardware or network connectivity.
- Hardware tests go alongside the example they exercise
  (e.g. `examples/arty_a7/test_hw_integration.py`). The **opt-in** GUI+hardware
  module `tests/test_gui_hw_capture.py` is an exception: it is gated by
  `FPGACAP_GUI_HW` and `@pytest.mark.hw` and must not run in default CI.
- New RTL modules must have a testbench in `tb/` and a sim entry in
  `sim/run_sim.py`.  Add them to the lint target list too if they should be
  elaborated by the shared `iverilog -Wall` regression.
- When a Verilog test has a translated VHDL peer, add matching one-line
  `PARITY_*` marker output for shared scenarios. Use stable scalar `key=value`
  fields on the marker line so `sim/run_hdl_parity.py` can compare observed
  behavior across simulators.
- New Python modules must have at least basic unit test coverage in `tests/`.
- All new test files must carry the SPDX header described above.

---

## Testing on other vendors and boards

RTL wrappers exist for several vendor families.  The table shows which have
been hardware-validated, and on which boards; the rest are **implemented but
unvalidated** — which means a contributor with the right hardware can make a
meaningful impact without writing a single line of host Python.

### Validation status

| Vendor | RTL wrapper | JTAG TAP | Verilog top | VHDL top | HW validated |
|--------|-------------|----------|-------------|----------|--------------|
| Xilinx 7-series / UltraScale | `fcapz_ela_xilinx7.v` | `jtag_tap_xilinx7.v` | yes | yes | **yes** (Arty A7-100T, Arty S7-25) |
| Lattice ECP5 | `fcapz_ela_ecp5.v` | `jtag_tap_ecp5.v` | — | yes | **needed** |
| Intel / Altera | `fcapz_ela_intel.v` | `jtag_tap_intel.v` | yes | yes | **yes** (DE25-Nano, DE0-Nano) |
| Gowin | `fcapz_ela_gowin.v` | `jtag_tap_gowin.v` | yes | yes | **yes** (BRS-100-GW1NR9) |
| Microchip PolarFire | `fcapz_ela_polarfire.v` | `jtag_tap_polarfire.v` | yes | yes | **yes** (PolarFire SoC Discovery Kit) |
| Efinix Trion / Titanium | `fcapz_ela_efinix.v` | `jtag_tap_efinix.v` | — | yes | **needed** |

The table is for the ELA. EIO is validated separately: the standalone
`fcapz_eio_xilinx7.v` on the Arty A7-100T and Arty S7-25, `fcapz_eio_intel.v`
on the DE0-Nano, and the EIO built into the ELA wrapper (`EIO_EN=1`) on the
Arty A7, DE25-Nano, Kria KV260 and BRS-100. `fcapz_eio_gowin.v` is a
placeholder that drives its outputs low; use `fcapz_ela_gowin` with `EIO_EN=1`.
The EJTAG-AXI and EJTAG-UART bridges are validated on the Arty A7 and Kria
KV260.

### Adding a new board example

Use the Arty A7 example as a template. A minimal contribution consists of:

```
examples/<board_name>/
    <board_name>_top.v       # top-level: instantiate fcapz_ela_<vendor>
    <board_name>.xdc/.lpf/.qsf/.cst  # pin constraints
    build_<board_name>.tcl   # (or .py / Makefile) — vendor build script
    <board_name>.cfg         # OpenOCD config (if OpenOCD supports the adapter)
    test_hw_integration.py   # copy from examples/arty_a7, adapt transport
    README.md                # prerequisites, build command, tested toolchain version
```

Key rules when writing the top-level:

- Instantiate only `fcapz_ela_<vendor>` (or the matching EIO / EJTAG variant)
  — do not instantiate vendor primitives directly in the top file.
- Probe a free-running counter so the testbench can verify incrementing data
  without any external stimulus.
- Keep parameters in `localparam` at the top so reviewers can see the
  configuration at a glance.
- All files must carry the SPDX header (see [Code style](#code-style)).

### Lattice ECP5

Relevant RTL files: `rtl/fcapz_ela_ecp5.v`, `rtl/jtag_tap/jtag_tap_ecp5.v`,
`rtl/vhdl/fcapz_ela_ecp5.vhd`.

The ECP5 JTAG primitive is `JTAGG`. Lattice does not document its timing:
`JTDI` is TDI registered on the rising edge of TCK, the state outputs
(`JSHIFT`, `JCE1`/`JCE2`, `JUPDATE`) change on the rising edge, and `JTDO1`/`JTDO2`
are registered on the falling edge. `jtag_tap_ecp5` therefore runs the scan
logic on the falling edge and takes `tdo_next` (the interface's TDO after the
next edge) instead of `tdo`; `sim/jtagg_stub.v` models this timing, and the
cocotb bench drives it through a full TAP walk. OpenOCD has built-in ECP5
support via the `jlink` or `ftdi` adapter drivers. A typical OpenOCD config
skeleton:

```tcl
# examples/ulx3s/ulx3s.cfg  (adjust VID/PID and IDCODE for your board)
adapter driver ftdi
ftdi vid_pid 0x0403 0x6015    # FT231X on ULX3S
ftdi channel 0
transport select jtag
adapter speed 6000

set _CHIPNAME LFE5U-85F
set _IDCODE   0x41113043

jtag newtap $_CHIPNAME tap -irlen 8 -expected-id $_IDCODE
init
```

Boards known to carry an ECP5: **ULX3S** (various densities), **OrangeCrab**,
**ECP5 Evaluation Board**, **Colorlight i5/i9**.

Suggested toolchain: [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build)
(`yosys` + `nextpnr-ecp5` + `ecppack`). The build script can be a simple
Python script using `subprocess` to call these tools — model it after
`sim/run_sim.py` for consistency.

### Intel / Altera

Relevant RTL files: `rtl/fcapz_ela_intel.v`, `rtl/jtag_tap/jtag_tap_intel.v`,
`rtl/fcapz_ejtagaxi_intel.v`, `rtl/fcapz_ejtaguart_intel.v`,
`rtl/vhdl/fcapz_ela_intel.vhd`.

The Intel JTAG primitive is `sld_virtual_jtag`. OpenOCD supports Intel FPGAs
via the `intel_fpga` target or through an FTDI-based USB Blaster clone. A
typical config skeleton:

```tcl
# examples/de10nano/de10nano.cfg
adapter driver ftdi
ftdi vid_pid 0x09fb 0x6010    # USB Blaster II
transport select jtag
adapter speed 6000

set _CHIPNAME 5cseba6u23i7
set _IDCODE   0x02d020dd

jtag newtap $_CHIPNAME tap -irlen 10 -expected-id $_IDCODE
init
```

Candidate boards for the OpenOCD path, not yet validated there:
**DE10-Nano** (Cyclone V), **DE0-Nano** (Cyclone IV), **Terasic DE1-SoC**,
**Arrow Deca** (MAX 10). The DE0-Nano is hardware-validated over the
`quartus_stp` (USB-Blaster) backend with Quartus II 13.1
(`examples/de0_nano/`), not over OpenOCD. Quartus Prime (free Lite edition)
can be used to build Cyclone IV/V and MAX 10 designs.

> Intel does not officially support OpenOCD for Quartus-based JTAG, so the
> `jtag_tap_intel.v` USER opcode mechanism may need adjustment depending on
> the USB Blaster firmware version. Hardware reports are especially useful here.

### Gowin

Relevant RTL files: `rtl/fcapz_ela_gowin.v`, `rtl/jtag_tap/jtag_tap_gowin.v`,
`rtl/vhdl/fcapz_ela_gowin.vhd`.

The Gowin JTAG primitive is `GW_JTAG` (`rtl/jtag_tap/jtag_tap_gowin.v`).
OpenOCD supports Gowin devices via the `ftdi` driver or the Gowin USB cable.

Boards known to carry Gowin FPGAs: **Tang Nano 9K / 20K**, **Tang Primer 25K**.
The free **Gowin EDA** toolchain can be used for synthesis and place-and-route.

A minimal OpenOCD config skeleton for Tang Nano 9K:

```tcl
# examples/tang_nano_9k/tang_nano_9k.cfg
adapter driver ftdi
ftdi vid_pid 0x0403 0x6010
ftdi channel 0
transport select jtag
adapter speed 5000

set _CHIPNAME GW1NR-9C
set _IDCODE   0x0900281b

jtag newtap $_CHIPNAME tap -irlen 8 -expected-id $_IDCODE
init
```

### Reporting a new board result

Whether the test passes or fails, open an issue or PR with:

- Board name, FPGA part number, and IDCODE
- Toolchain used (Vivado / Quartus / nextpnr / Gowin EDA) and version
- OpenOCD version and adapter (onboard FT2232 / USB Blaster / J-Link / …)
- `fcapz probe` output (or error)
- FPGA resource usage from the synthesis report (LUTs, FFs, BRAM)
- `test_hw_integration.py` results (pass/fail per test)

If the test passes and you include the above, the README support table will be
updated and your board added to the validated list.

---

## Pre-push checklist

Before pushing to a remote or opening a PR, confirm all of the following:

- [ ] `pytest tests/ -v` passes with zero failures (default config excludes
      `@pytest.mark.hw`; run [GUI + hardware](#gui--hardware-opt-in) locally
      when you change that path)
- [ ] `python sim/run_sim.py` passes RTL lint and all testbenches
- [ ] `ruff check .` reports no errors
- [ ] `examples/arty_a7/test_hw_integration.py` passes on a connected board,
      or `FPGACAP_SKIP_HW=1` with justification in the PR description (GUI+hardware
      tests in `tests/test_gui_hw_capture.py` are optional and opt-in via
      `FPGACAP_GUI_HW=1`)
- [ ] All new / modified source files have the SPDX header
- [ ] No build artifacts or absolute paths introduced
- [ ] `README.md` updated if behaviour, CLI flags, or resource usage changed
- [ ] User manual (`docs/`, see `docs/README.md`) updated if workflows, CLI,
      register maps, GUI, or other end-user documentation should reflect your
      changes; generated parts refreshed with `python tools/gen_docs.py`
- [ ] CHANGELOG.md entry added for user-visible changes

---

## Reporting bugs

For public bug reports, open a GitHub issue with:

- A minimal reproduction (board / adapter / command / output)
- OpenOCD or Vivado version, Python version
- Whether the issue is backend-specific (OpenOCD vs hw_server)

---

## License

By contributing you agree that your changes will be released under the
[Apache-2.0](LICENSE) license that covers this project.
