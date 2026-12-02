# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Hardware smoke test: an ELA and an EIO reached over AXI on a real Arty A7-100T.

Programs arty_a7_axil_top.bit, then drives both cores entirely over the AXI path
(host -> JTAG -> EJTAG-AXI master -> ELA control, DMA RAM, and EIO)
using the same AxiAnalyzerTransport an application would use:

    ELA: probe -> configure(value trigger on the on-chip counter) -> arm
              -> wait STATUS.done -> read the sample window back over AXI
    EIO: identity -> out->in loopback -> trigger the ELA from EIO probe_out[0]
    bus: an address past the decoded window must answer DECERR

The on-chip probe is a free-running 8-bit counter, so a value trigger captures a
known, contiguous sequence [value-pre .. value+post] that this script verifies.
The EIO-triggered capture is checked twice: it must stay armed while out[0] is
low, then capture consecutive counter values once out[0] rises.

Usage (Arty connected, Vivado/xsdb on PATH):
    python examples/arty_a7/hw_axil_smoke.py
    python examples/arty_a7/hw_axil_smoke.py --bitfile <path>   # override .bit
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_EXAMPLE_DIR = Path(__file__).resolve().parent
_ROOT = _EXAMPLE_DIR.parents[1]
# Use the in-repo fcapz, not any stale site-packages install.
sys.path.insert(0, str(_ROOT / "host"))

from fcapz.analyzer import Analyzer, CaptureConfig, TriggerConfig  # noqa: E402
from fcapz.eio import EIO_CORE_ID, EioController  # noqa: E402
from fcapz.ejtagaxi import AXIError, AxiAnalyzerTransport, EjtagAxiController  # noqa: E402
from fcapz.transport import XilinxHwServerTransport  # noqa: E402

FPGA = "xc7a100t"
PORT = 3121

# ELA parameters baked into arty_a7_axil_top.
SAMPLE_W = 8
DEPTH = 16

# Register offsets (byte address, 1:1 with the AXI slave).
ADDR_VERSION = 0x0000
ADDR_CTRL = 0x0004
ADDR_STATUS = 0x0008
ADDR_CAPTURE_LEN = 0x001C
ADDR_TRIG_VALUE = 0x0024
ADDR_DATA_OFFSET = 0x00F4
ADDR_DATA_BASE = 0x0100
STATUS_ARMED, STATUS_TRIGGERED, STATUS_DONE = 0x1, 0x2, 0x4

# EIO as wired in arty_a7_axil_top.
EIO_BASE = 0x0001_0000
EIO_IN_W, EIO_OUT_W = 16, 8
EIO_IN_ELA_ARMED = 1 << 12
EIO_IN_ELA_IRQ = 1 << 13
EIO_IN_DMA_STALLED = 1 << 14
EIO_IN_DMA_DONE = 1 << 15
EIO_DMA_PAUSE_BIT = 1
UNMAPPED_ADDR = 0x0002_0000  # first address past the demux window


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bitfile", default=str(_EXAMPLE_DIR / "arty_a7_axil_top.bit"))
    ap.add_argument("--base", type=lambda s: int(s, 0), default=0x0)
    ap.add_argument("--eio-base", type=lambda s: int(s, 0), default=EIO_BASE)
    ap.add_argument("--no-program", action="store_true",
                    help="assume the board is already configured")
    ap.add_argument("--iterations", type=int, default=1,
                    help="re-arm/capture cycles at varying trigger phases "
                         "(CDC stress across the async axi/sample clocks)")
    args = ap.parse_args()

    bitfile = None if args.no_program else str(Path(args.bitfile).resolve())
    if bitfile and not Path(bitfile).exists():
        print(f"FAIL: bitfile not found: {bitfile}")
        return 1

    print(f"[hw] programming + connecting ({FPGA})"
          + (f" with {bitfile}" if bitfile else " (no reprogram)"))
    transport = XilinxHwServerTransport(port=PORT, fpga_name=FPGA, bitfile=bitfile)
    ctrl = EjtagAxiController(transport, chain=4)
    axi = AxiAnalyzerTransport(ctrl, base=args.base)
    analyzer = Analyzer(axi)
    eio = EioController(AxiAnalyzerTransport(ctrl, base=args.eio_base, owns_controller=False))

    failures: list[str] = []
    try:
        analyzer.connect()
        eio.attach()
        # An already configured board may still have DMA paused.
        eio.set_bit(EIO_DMA_PAUSE_BIT, 0)

        # 1) Identity / features over AXI.
        info = analyzer.probe()
        print(f"[hw] probe: core_id=0x{info['core_id']:04X} "
              f"v{info['version_major']}.{info['version_minor']} "
              f"sample_w={info['sample_width']} depth={info['depth']} "
              f"decim={info['has_decimation']} ext_trig={info['has_ext_trigger']}")
        if info["core_id"] != 0x4C41:
            failures.append(f"core_id 0x{info['core_id']:04X} != 0x4C41 ('LA')")
        if info["sample_width"] != SAMPLE_W:
            failures.append(f"sample_width {info['sample_width']} != {SAMPLE_W}")
        if info["depth"] != DEPTH:
            failures.append(f"depth {info['depth']} != {DEPTH}")

        # The upstream guard serializes control bursts onto AXI4-Lite.
        expected_control = [axi.read_reg(ADDR_VERSION), axi.read_reg(ADDR_CTRL)]
        control = axi.read_block(ADDR_VERSION, len(expected_control))
        if control == expected_control:
            print("[hw] two-beat control register read verified")
        else:
            failures.append(f"control burst returned {control}, expected {expected_control}")

        # 2-3) Value-triggered captures on the free-running counter, read back
        # over AXI. Repeated with a walking trigger value so the arm toggle
        # crosses the config/arm CDC at many different sample-clock phases --
        # this is the on-silicon stress of the config-settled qualifier across
        # the async axi/sample clocks.
        pre, post = 2, 3
        mask = (1 << min(SAMPLE_W, 32)) - 1
        cap_len_exp = pre + post + 1
        iters = max(1, args.iterations)
        passes = 0
        for i in range(iters):
            value = (0x40 + i * 7) & mask   # walk the trigger phase
            cfg = CaptureConfig(
                pretrigger=pre,
                posttrigger=post,
                trigger=TriggerConfig(mode="value_match", value=value, mask=mask),
                sample_width=SAMPLE_W,
                depth=DEPTH,
            )
            analyzer.reset()
            analyzer.configure(cfg)
            analyzer.arm()
            if not analyzer.wait_done(timeout=5.0):
                status = axi.read_reg(ADDR_STATUS)
                failures.append(f"iter {i} (value=0x{value:02X}): capture did not "
                                f"complete (STATUS=0x{status:08X})")
                break
            status = axi.read_reg(ADDR_STATUS)
            cap_len = axi.read_reg(ADDR_CAPTURE_LEN)
            raw = axi.read_block(ADDR_DATA_BASE, cap_len_exp)
            samples = [w & mask for w in raw]
            expected = [((value - pre + j) & mask) for j in range(cap_len_exp)]
            ok = (status & STATUS_DONE) and cap_len == cap_len_exp and samples == expected
            if ok:
                passes += 1
            else:
                failures.append(
                    f"iter {i} (value=0x{value:02X}): STATUS=0x{status:08X} "
                    f"cap_len={cap_len} samples={[hex(s) for s in samples]} "
                    f"expected={[hex(s) for s in expected]}"
                )
                break
        print(f"[hw] captures verified: {passes}/{iters} "
              f"(pre={pre} post={post}, walking trigger value, "
              f"axi_clk 100MHz vs sample_clk ~76.9MHz)")

        if not failures:
            _check_data_offset(axi, expected, failures)
            _check_dma_concurrency(eio, analyzer, axi, failures)
            _check_eio(eio, analyzer, axi, args.eio_base, iters, failures)
            _check_decerr(ctrl, failures)
    finally:
        try:
            analyzer.close()
        except Exception as exc:  # noqa: BLE001
            print(f"[hw] warning: close failed: {exc}")

    return _report(failures)


def _check_data_offset(axi, expected: list[int], failures: list[str]) -> None:
    """Exercise valid and saturated DATA_OFFSET on the completed capture."""
    try:
        axi.write_reg(ADDR_DATA_OFFSET, 2)
        shifted = axi.read_window_block(ADDR_DATA_BASE, len(expected) - 2)
        if shifted != expected[2:]:
            failures.append(f"DATA_OFFSET=2 returned {shifted}, expected {expected[2:]}")
        axi.write_reg(ADDR_DATA_OFFSET, 0xFFFF_FFFF)
        if axi.read_reg(ADDR_DATA_OFFSET) != 0xFFFF_FFFF or axi.read_reg(ADDR_DATA_BASE) != 0:
            failures.append("DATA_OFFSET=0xFFFFFFFF did not read back raw and saturate the window")
    finally:
        axi.write_reg(ADDR_DATA_OFFSET, 0)
    if not failures:
        print("[hw] DATA_OFFSET: shifted samples and saturated readback verified")


def _wait_eio(eio, flag: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if eio.read_inputs() & flag:
            return True
    return False


def _check_dma_concurrency(eio: EioController, analyzer, axi, failures: list[str]) -> None:
    """Hold a sample beat while accessing ELA control, then verify DMA RAM."""
    eio.write_outputs(0)
    eio.set_bit(EIO_DMA_PAUSE_BIT, 1)
    try:
        analyzer.reset()
        analyzer.configure(CaptureConfig(
            pretrigger=2, posttrigger=3, sample_width=SAMPLE_W, depth=DEPTH,
            trigger=TriggerConfig(mode="value_match", value=0x40, mask=0xFF),
        ))
        analyzer.arm()
        if not analyzer.wait_done(timeout=5.0) or not _wait_eio(eio, EIO_IN_DMA_STALLED):
            failures.append("DMA did not present a stalled sample beat after the capture IRQ")
            return

        status = axi.read_reg(ADDR_STATUS)
        length = axi.read_reg(ADDR_CAPTURE_LEN)
        axi.write_reg(ADDR_TRIG_VALUE, 0xA9)
        axi.write_reg(ADDR_DATA_OFFSET, 2)
        dma_status = eio.read_inputs()
        if (
            not status & STATUS_DONE or length != 6
            or axi.read_reg(ADDR_TRIG_VALUE) != 0xA9
            or axi.read_reg(ADDR_DATA_OFFSET) != 2
            or not dma_status & EIO_IN_DMA_STALLED or dma_status & EIO_IN_DMA_DONE
        ):
            failures.append("ELA control did not remain responsive during the paused DMA burst")
            return

        eio.set_bit(EIO_DMA_PAUSE_BIT, 0)
        if not _wait_eio(eio, EIO_IN_DMA_DONE):
            failures.append("DMA did not complete after the sample port was unpaused")
            return
        shifted = axi.read_window_block(ADDR_DATA_BASE, 4)
        if shifted != [0x40, 0x41, 0x42, 0x43]:
            failures.append(f"DMA RAM returned unexpected shifted samples: {shifted}")
            return
        print("[dma] verified control reads and writes during an IRQ-triggered burst to RAM")
    finally:
        eio.set_bit(EIO_DMA_PAUSE_BIT, 0)
        axi.write_reg(ADDR_DATA_OFFSET, 0)


def _check_eio(eio: EioController, analyzer, axi, eio_base: int, iters: int,
               failures: list[str]) -> None:
    """EIO over AXI: identity, out->in loopback, and triggering the ELA from it.

    The bridge session is shared with the ELA (owns_controller=False), so this
    never reopens or closes it.
    """
    print(f"[eio] core_id=0x{eio.core_id:04X} in_w={eio.in_w} out_w={eio.out_w} "
          f"@0x{eio_base:08X}")
    if (eio.core_id, eio.in_w, eio.out_w) != (EIO_CORE_ID, EIO_IN_W, EIO_OUT_W):
        failures.append(f"EIO identity: core_id=0x{eio.core_id:04X} in_w={eio.in_w} "
                        f"out_w={eio.out_w}, expected 0x{EIO_CORE_ID:04X}/"
                        f"{EIO_IN_W}/{EIO_OUT_W}")
        return

    # Loopback: probe_out[7:0] is wired back to probe_in[7:0].
    patterns = [0x00, 0xFF, 0xA5, 0x5A] + [1 << b for b in range(EIO_OUT_W)]
    for pat in patterns:
        eio.write_outputs(pat)
        out_rb = eio.read_outputs()
        in_lo = eio.read_inputs() & 0xFF
        if out_rb != pat or in_lo != pat:
            failures.append(f"EIO loopback 0x{pat:02X}: OUT reads 0x{out_rb:02X}, "
                            f"IN[7:0] reads 0x{in_lo:02X}")
            break
    else:
        print(f"[eio] loopback verified: {len(patterns)} patterns, OUT readback and "
              f"IN[7:0] both match")
    eio.write_outputs(0)
    if failures:
        return

    # Trigger the ELA from the EIO. The comparator matches every sample
    # (mask 0) and ext_trigger_mode=2 ANDs it with trigger_in, so the capture
    # can only fire when the host raises EIO probe_out[0].
    pre, post = 2, 3
    cap_len_exp = pre + post + 1
    cfg = CaptureConfig(
        pretrigger=pre, posttrigger=post,
        trigger=TriggerConfig(mode="value_match", value=0, mask=0),
        sample_width=SAMPLE_W, depth=DEPTH,
        ext_trigger_mode=2,
    )
    passes = 0
    for i in range(iters):
        eio.write_outputs(0)
        analyzer.reset()
        analyzer.configure(cfg)
        analyzer.arm()
        time.sleep(0.05)
        status = axi.read_reg(ADDR_STATUS)
        eio_in = eio.read_inputs()
        # Negative control: armed and waiting, because trigger_in is low.
        if not (status & STATUS_ARMED) or status & (STATUS_TRIGGERED | STATUS_DONE):
            failures.append(f"ext-trig iter {i}: fired with EIO out[0] low "
                            f"(STATUS=0x{status:08X})")
            break
        if not eio_in & EIO_IN_ELA_ARMED or eio_in & EIO_IN_ELA_IRQ:
            failures.append(f"ext-trig iter {i}: EIO sees armed/irq = "
                            f"{bool(eio_in & EIO_IN_ELA_ARMED)}/"
                            f"{bool(eio_in & EIO_IN_ELA_IRQ)}, expected True/False")
            break
        eio.set_bit(0, 1)
        done = analyzer.wait_done(timeout=2.0)
        eio.write_outputs(0)
        status = axi.read_reg(ADDR_STATUS)
        if not done:
            failures.append(f"ext-trig iter {i}: no capture after EIO out[0] rose "
                            f"(STATUS=0x{status:08X})")
            break
        cap_len = axi.read_reg(ADDR_CAPTURE_LEN)
        samples = [w & 0xFF for w in axi.read_block(ADDR_DATA_BASE, cap_len_exp)]
        contiguous = all(((samples[j] + 1) & 0xFF) == samples[j + 1]
                         for j in range(len(samples) - 1))
        eio_in = eio.read_inputs()
        if cap_len != cap_len_exp or not contiguous:
            failures.append(f"ext-trig iter {i}: cap_len={cap_len} "
                            f"samples={[hex(s) for s in samples]} (expected "
                            f"{cap_len_exp} consecutive counter values)")
            break
        if eio_in & EIO_IN_ELA_ARMED or not eio_in & EIO_IN_ELA_IRQ:
            failures.append(f"ext-trig iter {i}: after DONE, EIO sees armed/irq = "
                            f"{bool(eio_in & EIO_IN_ELA_ARMED)}/"
                            f"{bool(eio_in & EIO_IN_ELA_IRQ)}, expected False/True")
            break
        passes += 1
    print(f"[eio] ELA triggered from EIO: {passes}/{iters} (stayed armed with "
          f"out[0] low, captured {cap_len_exp} consecutive samples once it rose)")


def _check_decerr(ctrl, failures: list[str]) -> None:
    """Addresses past the decoded window must fault, not alias onto a core."""
    for kind, op in (("read", lambda: ctrl.axi_read(UNMAPPED_ADDR)),
                     ("write", lambda: ctrl.axi_write(UNMAPPED_ADDR, 0x1234_5678))):
        try:
            resp = op()
        except AXIError as exc:
            if "resp=3" not in str(exc):
                failures.append(f"unmapped {kind} @0x{UNMAPPED_ADDR:08X}: {exc} "
                                f"(expected DECERR, resp=3)")
            continue
        if kind == "write" and resp == 3:
            continue
        failures.append(f"unmapped {kind} @0x{UNMAPPED_ADDR:08X} completed "
                        f"without an error (returned {resp!r})")
    if not failures:
        print(f"[hw] unmapped 0x{UNMAPPED_ADDR:08X}: read and write both DECERR")


def _report(failures: list[str]) -> int:
    if failures:
        print("\nRESULT: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nRESULT: PASS  (ELA and EIO driven end-to-end over AXI on hardware)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
