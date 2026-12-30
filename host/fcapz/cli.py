# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from pathlib import Path

from .analyzer import (
    Analyzer,
    CaptureConfig,
    ElaManager,
    ProbeSpec,
    SequencerStage,
    TriggerConfig,
)
from .discovery import discover_cores
from .axi_decode import FAULT_FLAGS, decode_axi, looks_like_axi
from .axi_layout import PROBE_MAPS, axi_probes
from .axi_layout import sample_width as axi_sample_width
from .capture_profile import (
    capture_config_from_profile,
    capture_profile_from_config,
    is_profile_path,
    normalize_capture_profile,
    read_capture_profile_file,
    write_capture_profile_file,
)
from .dcb import STATUS_BITS as _DCB_STATUS_BITS
from .dcb import (
    DEEP_ELA_REG_BASE,
    DeepCapture,
    DeepCaptureConfig,
    DeepCaptureError,
    DeepCaptureRun,
    RunEndedError,
    decode_status,
    sidecar_path,
)
from .eio import EioController
from .ejtagaxi import EjtagAxiController
from .ejtaguart import EjtagUartController
from .events import ProbeDefinition, summarize
from .probes import load_probe_file
from .transport import (
    QUARTUS_AUTO_DEVICE_TAPS,
    OpenOcdTransport,
    QuartusStpTransport,
    SerialTapTransport,
    openocd_burst_default,
    XilinxHwServerTransport,
    hw_server_chain_shape_kwargs,
    list_serial_ports,
    validate_baudrate,
)


def _positive_int(value: str) -> int:
    """argparse type: strictly positive integer."""
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {n}")
    return n


def _non_negative_int(value: str) -> int:
    """argparse type: non-negative integer (>=0)."""
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {n}")
    return n


def _positive_float(value: str) -> float:
    """argparse type: strictly positive float."""
    f = float(value)
    if not f > 0:  # also refuses NaN
        raise argparse.ArgumentTypeError(f"must be > 0, got {f}")
    return f


def _seconds(value: str) -> float:
    """argparse type: a finite, strictly positive number of seconds."""
    f = float(value)
    if not 0 < f < float("inf"):  # also refuses NaN
        raise argparse.ArgumentTypeError(f"must be a finite number > 0, got {f}")
    return f


def _delay(value: str) -> float:
    """argparse type: a finite number of seconds, 0 or more."""
    f = float(value)
    if not 0 <= f < float("inf"):  # also refuses NaN
        raise argparse.ArgumentTypeError(f"must be a finite number >= 0, got {f}")
    return f


def _baud(value: str) -> int:
    """argparse type: a usable serial baud rate."""
    try:
        return validate_baudrate(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _tcp_port(value: str) -> int:
    """argparse type: valid TCP port (1-65535)."""
    n = int(value)
    if not (1 <= n <= 65535):
        raise argparse.ArgumentTypeError(f"port must be 1-65535, got {n}")
    return n


def _uint16(value: str) -> int:
    """argparse type: 16-bit unsigned integer (0..65535)."""
    n = int(value, 0)  # accept decimal or hex
    if not (0 <= n <= 0xFFFF):
        raise argparse.ArgumentTypeError(f"must be 0..65535, got {n}")
    return n


def _parse_probes(spec: str) -> list[ProbeSpec]:
    """Parse ``name:width:lsb,name:width:lsb,...`` into ProbeSpec list.

    Width and LSB are the last two ``:`` fields, so a name may hold ``:``.
    """
    probes = []
    for part in spec.split(","):
        fields = part.strip().rsplit(":", 2)
        if len(fields) != 3:
            raise argparse.ArgumentTypeError(
                f"invalid probe spec '{part}', expected name:width:lsb"
            )
        probes.append(
            ProbeSpec(name=fields[0].strip(), width=int(fields[1]), lsb=int(fields[2]))
        )
    return probes


def _parse_trigger_sequence(raw: str) -> list[SequencerStage]:
    """Parse a JSON file path or inline JSON string into SequencerStage list."""
    import os

    try:
        if os.path.isfile(raw):
            with open(raw, encoding="utf-8") as f:
                data = json.load(f)
        else:
            data = json.loads(raw)
    except (json.JSONDecodeError, OSError) as exc:
        raise argparse.ArgumentTypeError(f"--trigger-sequence: {exc}") from exc

    if not isinstance(data, list):
        raise argparse.ArgumentTypeError("--trigger-sequence must be a JSON array")

    stages: list[SequencerStage] = []
    for entry in data:
        stages.append(SequencerStage(
            cmp_mode_a=int(entry.get("cmp_a", 0)),
            cmp_mode_b=int(entry.get("cmp_b", 0)),
            combine=int(entry.get("combine", 0)),
            next_state=int(entry.get("next_state", 0)),
            is_final=bool(entry.get("is_final", False)),
            count_target=int(entry.get("count", 1)),
            value_a=int(str(entry.get("value_a", 0)), 0),
            mask_a=int(str(entry.get("mask_a", "0xFFFFFFFF")), 0),
            value_b=int(str(entry.get("value_b", 0)), 0),
            mask_b=int(str(entry.get("mask_b", "0xFFFFFFFF")), 0),
        ))
    return stages


def _build_config(args: argparse.Namespace) -> CaptureConfig:
    probe_file = None
    probe_file_path = getattr(args, "probe_file", None)
    if probe_file_path:
        probe_file = load_probe_file(probe_file_path)

    probes = list(probe_file.probes) if probe_file is not None else []
    probe_str = getattr(args, "probes", None)
    if probe_str:
        if probe_file is not None:
            raise argparse.ArgumentTypeError("--probes and --probe-file are mutually exclusive")
        probes = _parse_probes(probe_str)
    # Parse trigger sequence if provided
    sequence = None
    seq_raw = getattr(args, "trigger_sequence", None)
    if seq_raw:
        sequence = _parse_trigger_sequence(seq_raw)

    return CaptureConfig(
        pretrigger=args.pretrigger,
        posttrigger=args.posttrigger,
        trigger=TriggerConfig(
            mode=args.trigger_mode,
            value=args.trigger_value,
            mask=args.trigger_mask,
        ),
        sample_width=(
            args.sample_width
            if args.sample_width is not None
            else (
                probe_file.sample_width
                if probe_file is not None and probe_file.sample_width is not None
                else getattr(args, "hw_sample_width", None) or 8
            )
        ),
        depth=args.depth if args.depth is not None else (
            getattr(args, "hw_depth", None) or 1024
        ),
        sample_clock_hz=(
            args.sample_clock_hz
            if args.sample_clock_hz is not None
            else (
                probe_file.sample_clock_hz
                if probe_file is not None and probe_file.sample_clock_hz is not None
                else 100_000_000
            )
        ),
        probes=probes,
        probe_layout_id=probe_file.layout_id if probe_file is not None else None,
        allow_probe_layout_mismatch=getattr(args, "allow_probe_layout_mismatch", False),
        channel=args.channel,
        decimation=getattr(args, "decimation", 0),
        ext_trigger_mode={"disabled": 0, "or": 1, "and": 2}.get(
            getattr(args, "ext_trigger_mode", "disabled"), 0),
        sequence=sequence,
        probe_sel=getattr(args, "probe_sel", 0),
        stor_qual_mode=getattr(args, "stor_qual_mode", 0),
        stor_qual_value=getattr(args, "stor_qual_value", 0),
        stor_qual_mask=getattr(args, "stor_qual_mask", 0),
        startup_arm=getattr(args, "startup_arm", False),
        trigger_holdoff=getattr(args, "trigger_holdoff", 0),
        trigger_delay=getattr(args, "trigger_delay", 0),
        rle=getattr(args, "rle", False),
        post_clocks=getattr(args, "post_clocks", 0),
    )


def _chain_shape_kwargs(fpga_name: str) -> dict[str, object]:
    """Transport kwargs for *fpga_name*'s part family.

    See :func:`fcapz.transport.hw_server_chain_shape_kwargs`, which the GUI
    and RPC server share.
    """
    return hw_server_chain_shape_kwargs(fpga_name)


_DEFAULT_TAP = "xc7a100t.tap"


def _ir_table_for_tap(tap: str) -> dict[int, int] | None:
    """IR table preset implied by an OpenOCD TAP / device name prefix."""
    tap_name = tap.removesuffix(".tap").lower()
    if tap_name.startswith(("xcku", "xcvu", "xcau")):
        return OpenOcdTransport.IR_TABLE_US
    if tap_name.startswith("gw"):
        return OpenOcdTransport.IR_TABLE_GOWIN
    if tap_name.startswith("mpf"):
        return OpenOcdTransport.IR_TABLE_POLARFIRE
    if tap_name.startswith(("trion", "titanium", "efinix")):
        return OpenOcdTransport.IR_TABLE_EFINIX
    if tap_name.startswith(("ecp5", "lfe5")):
        return OpenOcdTransport.IR_TABLE_ECP5
    return None


def _make_transport(args: argparse.Namespace):
    if args.backend == "serial":
        # Byte-stream virtual TAP (rtl/fcapz_uart_tap.v): a serial port in place
        # of a probe daemon, so no host/port/tap and no IR table -- chains are
        # addressed by index.  Unlike the long-lived web session, one CLI run
        # builds exactly one transport, so eio-*/axi-*/uart-* work here: nothing
        # else is holding the port.
        if not args.serial_port:
            raise SystemExit(
                "error: --backend serial needs --serial-port "
                "(run 'fcapz list-ports' to see what is attached)"
            )
        return SerialTapTransport(args.serial_port, baudrate=args.baud)
    no_burst = getattr(args, "no_burst", False)
    want_burst = getattr(args, "burst", False)
    two_chain = getattr(args, "two_chain_burst", False)
    if args.backend == "openocd":
        ir_table = _ir_table_for_tap(args.tap)
        return OpenOcdTransport(
            host=args.host, port=args.port, tap=args.tap, ir_table=ir_table,
            burst=(openocd_burst_default(ir_table) or want_burst) and not no_burst,
            single_chain_burst=not two_chain,
        )
    if args.backend == "ftdi":
        from .ftdi_transport import FtdiMpsseTransport

        # The family (IR table, burst default) comes from the IDCODE unless
        # --tap names one explicitly.
        tap = getattr(args, "tap", _DEFAULT_TAP)
        ir_table = None if tap == _DEFAULT_TAP else _ir_table_for_tap(tap)
        return FtdiMpsseTransport(
            device=getattr(args, "hardware", None),
            ir_table=ir_table,
            tck_hz=getattr(args, "tck_mhz", 6.0) * 1e6,
            burst=False if no_burst else (True if want_burst else None),
            single_chain_burst=not two_chain,
            bitfile=getattr(args, "program", None),
        )
    if args.backend == "usb_blaster":
        device_name = None if args.tap in QUARTUS_AUTO_DEVICE_TAPS else args.tap
        return QuartusStpTransport(
            hardware_name=getattr(args, "hardware", None),
            device_name=device_name,
            quartus_stp_path=getattr(args, "quartus_stp", None),
            burst=not getattr(args, "no_burst", False),
        )
    fpga_name = args.tap.removesuffix(".tap") if hasattr(args, "tap") else "xc7a100t"
    port = args.port if args.port != 6666 else 3121
    bitfile = getattr(args, "program", None)
    return XilinxHwServerTransport(
        host=args.host, port=port, fpga_name=fpga_name, bitfile=bitfile,
        single_chain_burst=not getattr(args, "two_chain_burst", False),
        burst=not getattr(args, "no_burst", False),
        **_chain_shape_kwargs(fpga_name),
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fcapz", description="fpgacapZero host CLI")
    p.add_argument(
        "--gui-config",
        type=Path,
        default=None,
        metavar="PATH",
        help="Path to gui.toml (default: per-user fpgacapzero config directory)",
    )
    p.add_argument(
        "--backend",
        choices=["openocd", "hw_server", "usb_blaster", "ftdi", "serial"],
        default="hw_server",
        help="Transport to use (serial is the byte-stream TAP bridge, not a JTAG probe)",
    )
    p.add_argument(
        "--host", default="127.0.0.1", help="Transport host (hw_server or OpenOCD)"
    )
    p.add_argument(
        "--port",
        type=_tcp_port,
        default=6666,
        metavar="PORT",
        help=(
            "Transport TCP port. Left at 6666, hw_server uses its own port 3121; "
            "usb_blaster ignores it"
        ),
    )
    p.add_argument(
        "--tap",
        default=_DEFAULT_TAP,
        help=(
            "OpenOCD TAP name, hw_server FPGA target, or Quartus device name "
            "(usb_blaster: auto, empty, or this default selects the first device; "
            "ftdi: this default detects the family from the IDCODE)"
        ),
    )
    p.add_argument(
        "--hardware",
        default=None,
        metavar="NAME",
        help=(
            "usb_blaster: Quartus hardware name (default: first USB-Blaster); "
            "ftdi: adapter channel description or serial, or usb:DESCRIPTION / "
            "usb:SERIAL for a libusb channel (default: the one "
            "FlashPro/Digilent/KV260 channel A found)"
        ),
    )
    p.add_argument(
        "--quartus-stp",
        default=None,
        metavar="PATH",
        help="usb_blaster only: path to quartus_stp executable (default: found on PATH)",
    )
    p.add_argument(
        "--tck-mhz",
        type=float,
        default=6.0,
        metavar="MHZ",
        help="ftdi only: JTAG clock in MHz (30 MHz / integer divisor; default 6)",
    )
    p.add_argument(
        "--serial-port",
        default=None,
        metavar="PORT",
        help="serial only: port of the TAP bridge, e.g. COM5 or /dev/ttyACM0",
    )
    p.add_argument(
        "--baud",
        type=_baud,
        default=1_000_000,
        help="serial only: baud rate of the TAP bridge (default 1000000)",
    )
    p.add_argument(
        "--two-chain-burst",
        action="store_true",
        help=(
            "hw_server/openocd/ftdi: use legacy ELA builds with 256-bit burst "
            "reads on USER2"
        ),
    )
    p.add_argument(
        "--burst",
        action="store_true",
        help=(
            "openocd/ftdi: read captures by burst where the default is the "
            "register window (openocd bursts by default only for PolarFire; "
            "ftdi only for families whose wrapper builds a burst path)"
        ),
    )
    p.add_argument(
        "--no-burst",
        action="store_true",
        help=(
            "hw_server/usb_blaster/openocd/ftdi: the bitstream has no burst "
            "readout path (e.g. SINGLE_CHAIN_BURST=0 with BURST_EN=0); read "
            "every capture through the register window. A failed burst is "
            "otherwise an error."
        ),
    )
    p.add_argument(
        "--chain",
        type=int,
        default=1,
        metavar="N",
        help="ELA control BSCAN USER chain for probe, ela-list, arm, configure and capture",
    )
    p.add_argument(
        "--ela-instance",
        type=int,
        default=None,
        metavar="N",
        help="Core-manager capture slot on the selected chain "
        "(defaults to the first ELA, or the first AXI monitor if there are no ELAs)",
    )
    p.add_argument(
        "--program",
        metavar="BITFILE",
        default=None,
        help=(
            "hw_server: run fpga -file on this .bit before the command (slow); "
            "ftdi: configure an AMD/Xilinx 7-series FPGA with this .bit or .bin, "
            "or a Gowin GW1NR-9C's SRAM with this .fs, over JTAG. Omit to attach "
            "to the FPGA without reprogramming (already-loaded bitstream)."
        ),
    )
    p.add_argument(
        "--broker",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Run probe, capture, eio-* and axi-* through the per-user broker, "
            "which shares the cable and queues work per core so several "
            "programs can use one core safely (started on first use). "
            "Default: the FCAPZ_BROKER environment variable, else off"
        ),
    )
    p.add_argument(
        "--broker-wait",
        type=_positive_float,
        default=30.0,
        metavar="SEC",
        help=(
            "With --broker: how long to wait for another program's job on "
            "the same core before giving up (default 30)"
        ),
    )

    sub = p.add_subparsers(dest="cmd", required=True)

    broker = sub.add_parser(
        "broker", help="Show or stop the per-user broker (see --broker)"
    )
    broker_sub = broker.add_subparsers(dest="broker_cmd", required=True)
    broker_status = broker_sub.add_parser(
        "status", help="Show the running broker, its clients and cores"
    )
    broker_status.add_argument("--json", action="store_true", help="Print JSON")
    broker_stop = broker_sub.add_parser("stop", help="Stop the running broker")
    broker_stop.add_argument(
        "--force", action="store_true",
        help=(
            "Stop even with jobs running (they are cancelled) or other "
            "programs connected (they lose the broker)"
        ),
    )

    sub.add_parser(
        "list-ports",
        help="List this machine's serial ports (for --backend serial)",
    )
    bridge = sub.add_parser(
        "openocd-bridge",
        help=(
            "Serve an FTDI JTAG adapter to OpenOCD (remote_bitbang), e.g. a "
            "FlashPro5 or Digilent cable on Windows; --hardware picks the adapter"
        ),
    )
    bridge.add_argument(
        "--listen-port", type=int, default=None, metavar="N",
        help="TCP port to listen on, on 127.0.0.1 (default 3335)",
    )
    bridge.add_argument(
        "--once", action="store_true",
        help="exit when the first OpenOCD session ends (default: serve until "
             "OpenOCD sends shutdown, or Ctrl-C)",
    )
    sub.add_parser("probe", help="Read core identity registers")
    sub.add_parser("ela-list", help="Read the manager and probe all ELA and AXI monitor slots")
    discover = sub.add_parser(
        "discover",
        help="List every fcapz core on the JTAG session, chain by chain",
    )
    discover.add_argument(
        "--chains",
        type=int,
        nargs="+",
        default=None,
        metavar="N",
        help=(
            "Chains (Intel: sld_virtual_jtag instances) to scan "
            "(default: USER1-4, or instances 1-8 on Intel)"
        ),
    )
    discover.add_argument(
        "--no-bridges",
        action="store_true",
        help="Do not send the EJTAG-AXI/UART identity reads to unanswered chains",
    )
    sub.add_parser("arm", help="Arm capture without configuring (advanced)")

    p_axi_mon = sub.add_parser(
        "axi-mon", help="Detect an AXI monitor; print its identity and probe map"
    )
    p_axi_mon.add_argument(
        "--write-probe-file",
        metavar="PATH",
        help="Write the matching .prob probe map to PATH (use with capture --probe-file)",
    )

    axi_decode = sub.add_parser(
        "axi-decode",
        help="Reassemble a saved AXI monitor capture into AXI4-Lite transactions",
    )
    axi_decode.add_argument("capture", help="Capture JSON written by `capture --format json`")
    axi_decode.add_argument(
        "--probe-file",
        help="Probe map for the capture; inferred from its sample width when omitted",
    )
    axi_decode.add_argument(
        "--only-anomalies", action="store_true", help="Show only transactions with a fault flag"
    )
    axi_decode.add_argument("--kind", choices=["read", "write"], help="Show only reads or writes")
    axi_decode.add_argument(
        "--limit", type=int, default=0, help="Show at most N transactions (0 = all)"
    )
    axi_decode.add_argument("--json", action="store_true", help="Emit the decode as JSON")

    cfg = sub.add_parser("configure", help="Write capture configuration without arming")
    cap = sub.add_parser("capture", help="Configure, arm, capture and export to a file")
    cap.add_argument(
        "--decode-axi",
        action="store_true",
        help="Also print the capture as AXI4-Lite transactions (AXI monitor probe maps only)",
    )

    stream = sub.add_parser(
        "stream",
        help=(
            "Continuous capture on a segmented core: write every window to a "
            "JSON Lines file as it completes (Ctrl+C to stop)"
        ),
    )

    cprof = sub.add_parser(
        "capture-profile",
        help="Save, list, show or delete capture profiles (no board needed)",
        description=(
            "A capture profile holds every capture setting (trigger, sequencer, "
            "pre/post-trigger, storage qualification, decimation, probes, ...). "
            "NAME|FILE is a profile name in gui.toml [capture_profiles.NAME], or "
            "a JSON file if it ends in .json or contains a path separator. Use "
            "one with --capture-profile on configure, capture and stream."
        ),
    )
    cprof_sub = cprof.add_subparsers(dest="profile_cmd", required=True)
    cprof_save = cprof_sub.add_parser(
        "save",
        help="Save the capture options given here as a profile",
        description=(
            "Save the capture options on this command line (the same options as "
            "`capture`) as a profile. With --capture-profile, start from that "
            "profile and change only the options given."
        ),
    )
    cprof_save.add_argument("ref", metavar="NAME|FILE", help="Profile name or .json file")
    cprof_sub.add_parser("list", help="List the profiles in gui.toml")
    cprof_show = cprof_sub.add_parser("show", help="Print a profile as JSON")
    cprof_show.add_argument("ref", metavar="NAME|FILE", help="Profile name or .json file")
    cprof_del = cprof_sub.add_parser("delete", help="Delete a profile from gui.toml")
    cprof_del.add_argument("ref", metavar="NAME", help="Profile name")
    # Parsers that take the capture options, by command (see _apply_capture_profile).
    p.set_defaults(_capture_parsers={
        "configure": cfg, "capture": cap, "stream": stream, "capture-profile": cprof_save,
    })

    for parser in [cfg, cap, stream, cprof_save]:
        parser.add_argument(
            "--pretrigger", type=int, default=8, metavar="N",
            help="Samples to keep before the trigger",
        )
        parser.add_argument(
            "--posttrigger", type=int, default=16, metavar="N",
            help="Samples to capture after the trigger",
        )
        parser.add_argument(
            "--trigger-mode",
            choices=["value_match", "edge_detect", "both"],
            default="value_match",
            help="Trigger comparator mode (see chapter 05)",
        )
        parser.add_argument(
            "--trigger-value", type=lambda x: int(x, 0), default=0, metavar="V",
            help="Trigger compare value (hex or decimal)",
        )
        parser.add_argument(
            "--trigger-mask", type=lambda x: int(x, 0), default=0xFF, metavar="M",
            help="Trigger bit mask (hex or decimal)",
        )
        parser.add_argument(
            "--sample-width", type=int, default=None, metavar="N",
            help=(
                "Bits per sample, must match the core "
                "(default: the probe file's, else the core's)"
            ),
        )
        parser.add_argument(
            "--depth", type=int, default=None, metavar="N",
            help="Buffer depth in samples (default: read from the core)",
        )
        parser.add_argument(
            "--sample-clock-hz", type=int, default=None, metavar="HZ",
            help=(
                "Sample clock rate, recorded in JSON exports; VCD time counts samples "
                "(default: the probe file's, else 100 MHz)"
            ),
        )
        parser.add_argument(
            "--channel", type=int, default=0, metavar="N", help="Probe mux channel index"
        )
        parser.add_argument(
            "--decimation", type=int, default=0, metavar="N",
            help="Sample decimation ratio (0=every cycle, N=every N+1); needs DECIM_EN=1",
        )
        parser.add_argument(
            "--ext-trigger-mode", default="disabled",
            choices=["disabled", "or", "and"],
            help="Combine the external trigger input with the comparators; needs EXT_TRIG_EN=1",
        )
        parser.add_argument(
            "--probes",
            default=None,
            metavar="SPEC",
            help="Signal definitions: name:width:lsb,... (e.g. bus0:4:0,bus1:4:4)",
        )
        parser.add_argument(
            "--probe-file",
            default=None,
            metavar="FILE",
            help=(
                "Load probe definitions, and the sample width and clock if given, "
                "from a .prob sidecar"
            ),
        )
        parser.add_argument(
            "--allow-probe-layout-mismatch",
            action="store_true",
            help="Allow capture with a stamped probe map that does not match the FPGA",
        )
        parser.add_argument(
            "--trigger-sequence",
            default=None,
            metavar="JSON",
            help="JSON file path or inline JSON array of sequencer stages",
        )
        parser.add_argument(
            "--probe-sel",
            type=int,
            default=0,
            metavar="N",
            help="Runtime probe mux slice index",
        )
        parser.add_argument(
            "--stor-qual-mode",
            type=int,
            default=0,
            metavar="N",
            help="Storage qualification mode: 0=disabled, "
            "1=store-when-match, 2=store-when-no-match",
        )
        parser.add_argument(
            "--stor-qual-value",
            type=lambda x: int(x, 0),
            default=0,
            metavar="V",
            help="Storage qualification comparison value (hex or decimal)",
        )
        parser.add_argument(
            "--stor-qual-mask",
            type=lambda x: int(x, 0),
            default=0,
            metavar="M",
            help="Storage qualification mask (hex or decimal)",
        )
        parser.add_argument(
            "--startup-arm",
            action=argparse.BooleanOptionalAction,
            default=False,
            help=(
                "Leave the ELA armed after reset / configuration recovery. "
                "Useful with bitstreams that want to begin capturing immediately "
                "after startup or after an explicit RESET."
            ),
        )
        parser.add_argument(
            "--trigger-holdoff",
            type=_uint16,
            default=0,
            metavar="N",
            help=(
                "Ignore trigger hits for N sample-clock cycles after arm or "
                "segmented auto-rearm. Distinct from --trigger-delay, which "
                "moves the committed trigger sample later."
            ),
        )
        parser.add_argument(
            "--trigger-delay",
            type=_uint16,
            default=0,
            metavar="N",
            help=(
                "Post-trigger delay in sample-clock cycles (0..65535). "
                "Shifts the committed trigger sample N cycles after the "
                "trigger event to compensate for upstream pipeline latency."
            ),
        )
        parser.add_argument(
            "--rle",
            action=argparse.BooleanOptionalAction,
            default=False,
            help=(
                "Run-length capture: store each run of a repeated sample once, "
                "with its length. Pre/post-trigger lengths then count runs. "
                "Needs a core built with RLE_W; not with decimation or "
                "storage qualification."
            ),
        )
        parser.add_argument(
            "--post-clocks",
            type=_non_negative_int,
            default=0,
            metavar="N",
            help=(
                "With --rle: also end the post-trigger window N sample clocks "
                "after the trigger, if --posttrigger runs have not ended it "
                "first (0 = no clock limit)."
            ),
        )
        parser.add_argument(
            "--profile",
            default=None,
            metavar="NAME",
            help="Use named probe list from gui.toml section [probe_profiles.NAME]",
        )
        parser.add_argument(
            "--capture-profile",
            default=None,
            metavar="NAME|FILE",
            help=(
                "Start from a saved capture profile (gui.toml "
                "[capture_profiles.NAME] or a .json file); options given on the "
                "command line override it"
            ),
        )

    cap.add_argument(
        "--timeout", type=_positive_float, default=10.0, metavar="SEC",
        help="Seconds to wait for the capture to complete (trigger and post-trigger samples)",
    )
    cap.add_argument("--out", required=True, metavar="FILE", help="Output file")
    cap.add_argument(
        "--format", choices=["json", "csv", "vcd"], default="json",
        help="Export format (not inferred from the --out extension)",
    )
    cap.add_argument(
        "--summarize",
        action="store_true",
        help="Print LLM-friendly capture summary to stdout",
    )
    cap.add_argument(
        "--open-in",
        default=None,
        metavar="VIEWER",
        help=(
            "After capture, open the dump in a waveform viewer (requires "
            "--format vcd). Names: gtkwave, surfer, wavetrace, custom (needs "
            "gui.toml custom_argv)."
        ),
    )

    stream.add_argument(
        "--raw",
        action="store_true",
        help=(
            "Raw blocks: every stored sample is a trigger, so the windows are "
            "consecutive (needs --pretrigger 0 and no trigger delay or "
            "holdoff; set --posttrigger to the segment depth - 1)"
        ),
    )
    stream.add_argument(
        "--count", type=_non_negative_int, default=0, metavar="N",
        help="Stop after N windows (0 = until Ctrl+C)",
    )
    stream.add_argument(
        "--timeout", type=_positive_float, default=10.0, metavar="SEC",
        help="Seconds to wait for each window",
    )
    stream.add_argument(
        "--out", required=True, metavar="FILE",
        help="JSON Lines output, one capture export per window ('-' = stdout)",
    )

    # -- EIO subcommands ---------------------------------------------------
    eio_probe = sub.add_parser("eio-probe", help="Read EIO core identity and widths")
    eio_probe.add_argument(
        "--chain", type=int, default=3, metavar="N",
        help="BSCANE2 USER chain",
    )
    eio_probe.add_argument(
        "--instance",
        type=int,
        default=None,
        metavar="N",
        help="Managed core slot on the selected chain",
    )
    eio_probe.add_argument(
        "--base-addr",
        type=lambda x: int(x, 0),
        default=0,
        metavar="ADDR",
        help="Register-bus mux offset for a shared-chain EIO (Gowin or PolarFire EIO_EN=1: 0x8000)",
    )

    eio_read = sub.add_parser("eio-read", help="Read EIO input probes")
    eio_read.add_argument(
        "--chain", type=int, default=3, metavar="N",
        help="BSCANE2 USER chain",
    )
    eio_read.add_argument(
        "--instance",
        type=int,
        default=None,
        metavar="N",
        help="Managed core slot on the selected chain",
    )
    eio_read.add_argument(
        "--base-addr",
        type=lambda x: int(x, 0),
        default=0,
        metavar="ADDR",
        help="Register-bus mux offset for a shared-chain EIO (Gowin or PolarFire EIO_EN=1: 0x8000)",
    )

    eio_write = sub.add_parser("eio-write", help="Write EIO output probes")
    eio_write.add_argument(
        "--chain", type=int, default=3, metavar="N",
        help="BSCANE2 USER chain",
    )
    eio_write.add_argument(
        "--instance",
        type=int,
        default=None,
        metavar="N",
        help="Managed core slot on the selected chain",
    )
    eio_write.add_argument(
        "--base-addr",
        type=lambda x: int(x, 0),
        default=0,
        metavar="ADDR",
        help="Register-bus mux offset for a shared-chain EIO (Gowin or PolarFire EIO_EN=1: 0x8000)",
    )
    eio_write.add_argument(
        "value", type=lambda x: int(x, 0), metavar="VALUE",
        help="Output value (hex or decimal)",
    )

    # -- AXI subcommands ---------------------------------------------------
    axi_read = sub.add_parser("axi-read", help="Single AXI read via JTAG-to-AXI bridge")
    axi_read.add_argument(
        "--addr", type=lambda x: int(x, 0), required=True, metavar="ADDR",
        help="AXI address (hex)",
    )
    axi_read.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )

    axi_write = sub.add_parser("axi-write", help="Single AXI write via JTAG-to-AXI bridge")
    axi_write.add_argument(
        "--addr", type=lambda x: int(x, 0), required=True, metavar="ADDR",
        help="AXI address (hex)",
    )
    axi_write.add_argument(
        "--data", type=lambda x: int(x, 0), required=True, metavar="DATA",
        help="Write data (hex)",
    )
    axi_write.add_argument(
        "--wstrb", type=lambda x: int(x, 0), default=0xF, metavar="W",
        help="Write strobe (hex, default 0xf)",
    )
    axi_write.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )

    axi_dump = sub.add_parser("axi-dump", help="Read block of AXI words")
    axi_dump.add_argument(
        "--addr", type=lambda x: int(x, 0), required=True, metavar="ADDR",
        help="Start address (hex)",
    )
    axi_dump.add_argument(
        "--count", type=_positive_int, required=True, metavar="N",
        help="Number of 32-bit words to read",
    )
    axi_dump.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )
    axi_dump.add_argument(
        "--burst", action="store_true",
        help="Use AXI4 burst transfers (split into FIFO_DEPTH-sized bursts)",
    )

    axi_fill = sub.add_parser("axi-fill", help="Fill AXI memory with a pattern")
    axi_fill.add_argument(
        "--addr", type=lambda x: int(x, 0), required=True, metavar="ADDR",
        help="Start address (hex)",
    )
    axi_fill.add_argument(
        "--count", type=_positive_int, required=True, metavar="N",
        help="Number of 32-bit words to fill",
    )
    axi_fill.add_argument(
        "--pattern", type=lambda x: int(x, 0), required=True, metavar="P",
        help="Fill pattern (hex)",
    )
    axi_fill.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )
    axi_fill.add_argument("--burst", action="store_true", help="Use AXI4 burst transfers")

    axi_load = sub.add_parser("axi-load", help="Load binary file into AXI memory")
    axi_load.add_argument(
        "--addr", type=lambda x: int(x, 0), required=True, metavar="ADDR",
        help="Start address (hex)",
    )
    axi_load.add_argument(
        "--file", type=argparse.FileType("rb"), required=True, metavar="FILE",
        help="Binary file to load (little-endian 32-bit words; a partial last word is zero-padded)",
    )
    axi_load.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )
    axi_load.add_argument("--burst", action="store_true", help="Use AXI4 burst transfers")

    # -- UART subcommands -------------------------------------------------
    uart_send = sub.add_parser("uart-send", help="Send data to UART TX via JTAG-to-UART bridge")
    uart_send.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )
    uart_send_src = uart_send.add_mutually_exclusive_group(required=True)
    uart_send_src.add_argument("--data", type=str, metavar="TEXT", help="String data to send")
    uart_send_src.add_argument(
        "--file", type=argparse.FileType("rb"), metavar="FILE", help="Binary file to send"
    )
    uart_send_src.add_argument(
        "--hex", type=str, metavar="HEX",
        help="Hex-encoded bytes to send (e.g. 48656C6C6F)",
    )

    uart_recv = sub.add_parser(
        "uart-recv",
        help="Receive data from UART RX via JTAG-to-UART bridge",
    )
    uart_recv.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )
    uart_recv.add_argument(
        "--count", type=_non_negative_int, default=0, metavar="N",
        help="Number of bytes to receive (0=all available)",
    )
    uart_recv.add_argument(
        "--timeout", type=_positive_float, default=1.0, metavar="SEC",
        help="Idle timeout in seconds",
    )
    uart_recv.add_argument("--line", action="store_true", help="Receive until newline")

    uart_monitor = sub.add_parser("uart-monitor", help="Continuous UART receive (Ctrl+C to stop)")
    uart_monitor.add_argument(
        "--chain", type=int, default=4, metavar="N",
        help="BSCANE2 USER chain",
    )
    uart_monitor.add_argument(
        "--timeout", type=_positive_float, default=0.5, metavar="SEC",
        help="Per-poll timeout in seconds",
    )

    _add_dcb_parsers(sub)
    return p


def _int0(value: str) -> int:
    """argparse type: an integer in any base Python reads (0x.., 0b..)."""
    return int(value, 0)


def _add_dcb_parsers(sub) -> None:
    """``dcb-*``: the fcapz_dcb deep capture buffer."""
    def common(sp, *, reads: bool = False) -> None:
        sp.add_argument(
            "--chain", type=int, default=None, metavar="N",
            help="Recorder register chain (BSCAN USER chain; default 2, or 1 "
            "with --deep-ela)",
        )
        sp.add_argument(
            "--deep-ela", action="store_true",
            help="The recorder is the one inside an fcapz_ela_deep on --chain "
            "(its registers at 0x7F00, the ELA beside it on the same chain)",
        )
        if reads:
            sp.add_argument(
                "--axi-chain", type=int, default=4, metavar="N",
                help="EJTAG-AXI bridge chain that reads the ring (default 4)",
            )
            sp.add_argument(
                "--axi-offset", type=_int0, default=0, metavar="ADDR",
                help="Added to ring addresses when the bridge sees the memory "
                "at another address than the recorder (default 0)",
            )

    def settings(sp) -> None:
        sp.add_argument("--base", type=_int0, required=True, metavar="ADDR",
                        help="Ring base address (aligned to --size)")
        sp.add_argument("--size", type=_int0, required=True, metavar="BYTES",
                        help="Ring size in bytes: a power of two of at least one burst")
        sp.add_argument("--posttrigger", type=_int0, required=True, metavar="N",
                        help="Samples to record after the trigger sample")
        sp.add_argument("--align", type=_int0, default=None, metavar="N",
                        help="Probe delay matching trigger_in (default: keep the "
                        "core's, which matches an fcapz_ela on the same probes)")
        sp.add_argument("--no-trigger-in", action="store_true",
                        help="Ignore trigger_in; only a forced TRIGGER starts the record")
        sp.add_argument("--abort-running", action="store_true",
                        help="Abort a run in progress first (ARM is refused during one)")

    def ela(sp) -> None:
        g = sp.add_argument_group(
            "ELA trigger",
            "Arm an fcapz_ela (built with EXT_TRIG_EN=1, its trigger_out driving "
            "the recorder's trigger_in) together with the recorder: configured "
            "and idled first, armed once the recorder is.  --ela-profile or "
            "--ela-trigger-value turns this on.  With --deep-ela the ELA is the "
            "one beside the recorder: these set its trigger, and the recorder's "
            "ARM arms it.")
        g.add_argument("--ela-profile", default=None, metavar="NAME|FILE",
                       help="ELA settings from a capture profile (gui.toml "
                       "[capture_profiles.NAME] or a .json file): trigger, "
                       "sequencer, pre/post-trigger of the ELA's own capture")
        g.add_argument("--ela-trigger-value", type=_int0, default=None, metavar="V",
                       help="ELA trigger compare value (overrides the profile's)")
        g.add_argument("--ela-trigger-mask", type=_int0, default=None, metavar="M",
                       help="ELA trigger mask (default: the profile's, else every "
                       "probe bit)")
        g.add_argument("--ela-trigger-mode", default=None,
                       choices=["value_match", "edge_detect", "both"],
                       help="ELA trigger mode (default: the profile's, else value_match)")
        g.add_argument("--ela-chain", type=int, default=None, metavar="N",
                       help="ELA register chain (default 1; with --deep-ela, "
                       "--chain); the global --ela-instance picks its core-manager slot")
        g.add_argument("--wait-full", action="store_true",
                       help="Take the trigger only once the ring has filled, so a "
                       "whole ring of history precedes it (the ELA is armed then)")

    def window(sp) -> None:
        sp.add_argument("--out", required=True, metavar="FILE",
                        help="Output file")
        sp.add_argument(
            "--format", choices=("bin", "csv", "vcd", "json"), default=None,
            help="Output format (default: from the extension, else bin). bin "
            "streams the samples as stored, with FILE.json beside it",
        )
        sp.add_argument("--pre", type=_non_negative_int, default=None, metavar="N",
                        help="Samples before the trigger (default 8192)")
        sp.add_argument("--post", type=_non_negative_int, default=None, metavar="N",
                        help="Samples after the trigger (default 8192)")
        sp.add_argument("--first", type=_non_negative_int, default=None, metavar="IDX",
                        help="First run sample to save, instead of a window "
                        "around the trigger")
        sp.add_argument("--count", type=_positive_int, default=None, metavar="N",
                        help="Samples to save from --first")
        sp.add_argument("--all", action="store_true",
                        help="Save everything the ring holds (a deep ring is slow)")

    dcb_probe = sub.add_parser(
        "dcb-probe", help="Read the DCB's identity, geometry and settings")
    common(dcb_probe)
    dcb_status = sub.add_parser(
        "dcb-status", help="Read the DCB's status, and the results of a finished run")
    common(dcb_status)
    dcb_arm = sub.add_parser(
        "dcb-arm",
        help="Write ring settings and arm the DCB",
        description="Write the ring settings and start a run.  A trigger that "
        "comes before the arm is not seen: with an ELA trigger, give "
        "--ela-profile or --ela-trigger-value to arm the ELA too, after the "
        "recorder; dcb-read then saves the run.",
    )
    common(dcb_arm)
    settings(dcb_arm)
    ela(dcb_arm)
    dcb_arm.add_argument("--timeout", type=_seconds, default=10.0, metavar="SEC",
                         help="Seconds --wait-full waits for the ring to fill "
                         "(default 10)")
    dcb_trigger = sub.add_parser("dcb-trigger", help="Force the DCB's trigger")
    common(dcb_trigger)
    dcb_abort = sub.add_parser(
        "dcb-abort", help="End the DCB's run now (what it took is kept)")
    common(dcb_abort)
    dcb_read = sub.add_parser(
        "dcb-read",
        help="Read a finished DCB run from memory through the EJTAG-AXI bridge",
    )
    common(dcb_read, reads=True)
    window(dcb_read)
    dcb_read.add_argument("--timeout", type=_delay, default=0.0, metavar="SEC",
                          help="Wait up to SEC for the run to finish (default: don't)")
    dcb_capture = sub.add_parser(
        "dcb-capture",
        help="Arm the DCB (and the ELA that triggers it), wait for its run and save it",
        description="Arm, wait for the run to end, then read it back.  The "
        "trigger comes from trigger_in, from an ELA armed with it "
        "(--ela-profile or --ela-trigger-value), or from the recorder's own "
        "forced trigger (--force-trigger-after, also a fallback for an ELA "
        "trigger that never comes).",
    )
    common(dcb_capture, reads=True)
    settings(dcb_capture)
    window(dcb_capture)
    ela(dcb_capture)
    dcb_capture.add_argument("--ela-out", default=None, metavar="FILE",
                             help="Also save the ELA's own capture (json, csv or vcd, "
                             "from the extension; default json)")
    dcb_capture.add_argument("--force-trigger-after", type=_delay, default=None,
                             metavar="SEC",
                             help="Force the trigger SEC seconds after the arm, unless "
                             "the run has triggered by then (less than --timeout)")
    dcb_capture.add_argument("--timeout", type=_seconds, default=10.0, metavar="SEC",
                             help="Seconds to wait for the run to end, from the arm; "
                             "with --wait-full, for the ring to fill too (default 10)")


def _axi_probes_for_capture(data: dict, probe_file: str | None):
    """The probe map to read a saved AXI capture with.

    In order of trust: the map the user named, the map the capture itself
    records, and only then one guessed from the flattened sample width.
    Guessing is a last resort because the width does not identify a geometry:
    a 32/32 monitor with the decode word is 160 bits, and so is a 36/32 one
    without it. Captures written before the exporter recorded its probe map
    still land here, so the guess stays -- but it says so on stderr.
    """
    if probe_file:
        return load_probe_file(probe_file).probes
    recorded = data.get("probes")
    if recorded:
        return [
            ProbeSpec(
                name=str(entry["name"]),
                width=int(entry["width"]),
                lsb=int(entry.get("lsb", 0)),
            )
            for entry in recorded
        ]
    sample_width = data.get("sample_width")
    for (addr_w, data_w, decode) in PROBE_MAPS:
        if axi_sample_width(addr_w, data_w, decode) == sample_width:
            print(
                "warning: this capture records no probe map; assuming the "
                f"bundled addr_w={addr_w} data_w={data_w} "
                f"decode={'on' if decode else 'off'} geometry from its "
                f"{sample_width}-bit samples. Other geometries share that "
                "width -- pass --probe-file if the fields look shifted.",
                file=sys.stderr,
            )
            return axi_probes(addr_w, data_w, decode)
    raise ValueError(
        f"the capture records no probe map and no bundled AXI geometry has "
        f"sample_width={sample_width}; pass --probe-file "
        "(fcapz axi-mon --write-probe-file writes one)"
    )


def _stream_to_jsonl(analyzer: Analyzer, args: argparse.Namespace) -> int:
    """``fcapz stream``: one JSON export per window, flushed as it comes."""
    out = sys.stdout if args.out == "-" else open(args.out, "w", encoding="utf-8")
    windows = 0
    gaps = 0
    lost = 0
    stream = analyzer.stream_segments(args.count, raw=args.raw, timeout=args.timeout)
    try:
        for result in stream:
            out.write(json.dumps(analyzer.export_json(result), separators=(",", ":")))
            out.write("\n")
            out.flush()
            windows += 1
            gaps += int(result.after_gap)
            lost = result.lost
    except KeyboardInterrupt:
        pass
    finally:
        stream.close()
        if out is not sys.stdout:
            out.close()
    unit = "samples" if args.raw else "sample clocks"
    print(
        f"streamed {windows} windows -> {args.out}"
        + (f" ({gaps} after a wait, {lost} {unit} lost)" if gaps or lost else ""),
        file=sys.stderr if args.out == "-" else sys.stdout,
    )
    return 0


def _write_capture_outputs(writer, result, cfg: CaptureConfig, args: argparse.Namespace) -> int:
    """Write a capture as ``capture`` was asked to (file, summary, AXI
    decode, viewer).  *writer* exports it: the analyzer that took it, or an
    unconnected one for a broker capture."""
    if args.format == "json":
        writer.write_json(result, args.out)
    elif args.format == "csv":
        writer.write_csv(result, args.out)
    else:
        writer.write_vcd(result, args.out)

    print(f"captured {len(result.samples)} samples from channel {cfg.channel} -> {args.out}")
    if result.overflow:
        print("warning: overflow flag set", file=sys.stderr)

    if getattr(args, "summarize", False):
        probe_defs = None
        if cfg.probes:
            probe_defs = [
                ProbeDefinition(name=probe.name, width=probe.width, lsb=probe.lsb)
                for probe in cfg.probes
            ]
        print(json.dumps(summarize(result, probe_defs), indent=2))

    if getattr(args, "decode_axi", False):
        if not looks_like_axi(probe.name for probe in cfg.probes):
            print(
                "error: --decode-axi needs an AXI monitor probe map; run "
                "`fcapz axi-mon --write-probe-file P` and capture with "
                "--probe-file P",
                file=sys.stderr,
            )
            return 2
        _print_axi_transactions(
            decode_axi(
                result.samples,
                cfg.probes,
                decimation=cfg.decimation,
                storage_qualified=bool(cfg.stor_qual_mode),
                run_lengths=result.run_lengths or None,
            ),
            only_anomalies=False,
            kind=None,
            limit=0,
        )

    open_in = getattr(args, "open_in", None)
    if open_in:
        if args.format != "vcd":
            print("error: --open-in requires --format vcd", file=sys.stderr)
            return 2
        from pathlib import Path as _Path

        from .gui.gtkw_writer import write_gtkw_for_capture
        from .gui.surfer_command_writer import write_surfer_command_file_for_capture
        from .gui.settings import (
            default_gui_config_path,
            load_gui_settings,
            viewer_executable_override,
        )
        from .gui.viewers import GtkWaveViewer, SurferViewer, viewer_by_name

        vcd = _Path(args.out)
        gpath = args.gui_config if args.gui_config is not None else default_gui_config_path()
        st_gui = load_gui_settings(gpath)
        custom_argv = None
        if open_in.strip().lower() in ("custom", "customcommand"):
            custom_argv = list(st_gui.viewers.custom_argv)
            if not custom_argv:
                print(
                    "error: custom viewer requires viewers.custom_argv in gui.toml",
                    file=sys.stderr,
                )
                return 2
        try:
            viewer = viewer_by_name(open_in, custom_argv=custom_argv)
        except (KeyError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if isinstance(viewer, GtkWaveViewer):
            ovr = viewer_executable_override(st_gui, "gtkwave")
            if ovr is not None:
                viewer = GtkWaveViewer(executable=ovr)
        if isinstance(viewer, GtkWaveViewer):
            gtkw = vcd.with_suffix(".gtkw")
            try:
                write_gtkw_for_capture(result, vcd, gtkw)
            except OSError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            try:
                viewer.open(vcd, save_file=gtkw)
            except (OSError, ValueError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        elif isinstance(viewer, SurferViewer):
            ovr = viewer_executable_override(st_gui, "surfer")
            if ovr is not None:
                viewer = SurferViewer(executable=ovr)
            scmd = vcd.with_suffix(".surfer.txt")
            try:
                write_surfer_command_file_for_capture(result, scmd)
            except OSError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            try:
                viewer.open(vcd, save_file=scmd)
            except (OSError, ValueError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        else:
            try:
                viewer.open(vcd)
            except (OSError, ValueError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1

    return 0


def _print_axi_transactions(decoded: dict, *, only_anomalies: bool, kind, limit: int) -> None:
    if not decoded.get("decoded", True):
        print(f"cannot decode: {decoded['unavailable_reason']}", file=sys.stderr)
        return
    rows = [
        txn
        for txn in decoded["transactions"]
        if (not only_anomalies or FAULT_FLAGS.intersection(txn.get("flags") or ()))
        and (kind is None or txn["kind"] == kind)
    ]
    shown = rows[:limit] if limit > 0 else rows

    print(
        f"{decoded['transaction_count']} transactions "
        f"({decoded['write_count']} write, {decoded['read_count']} read), "
        f"{decoded['error_count']} error responses, "
        f"{decoded['anomaly_count']} bus faults, "
        f"{decoded['flagged_count']} flagged"
    )
    pre_window = decoded["pairing"]["pre_window_traffic_observed"]
    if pre_window:
        print(
            "warning: the capture opened with "
            f"{'/'.join(pre_window)} transactions already outstanding, so "
            "responses are paired with the wrong request from that point on",
            file=sys.stderr,
        )
    else:
        # Printed even when nothing looks wrong. An in-order pairing that
        # started misaligned produces rows that read perfectly; the only
        # place the reader can learn that is here.
        print(
            "note: addresses assume the bus was idle when the window opened "
            "(AXI4-Lite has no IDs, so responses pair first-in-first-out); "
            "a finite capture cannot prove it",
            file=sys.stderr,
        )
    if not shown:
        print("(no matching transactions)")
        return

    header = (
        f"{'#':>4}  {'kind':<5} {'addr':<12} {'data':<12} "
        f"{'strb':<5} {'resp':<6} {'lat':>4}  flags"
    )
    print(header)
    print("-" * len(header))
    for txn in shown:
        latency = txn.get("latency")
        print(
            f"{txn['index']:>4}  {txn['kind']:<5} "
            f"{txn.get('addr') or '-':<12} {txn.get('data') or '-':<12} "
            f"{txn.get('strb') or '-':<5} {txn.get('resp') or '-':<6} "
            f"{('-' if latency is None else latency):>4}  "
            f"{','.join(txn.get('flags') or []) or '-'}"
        )
    if len(shown) < len(rows):
        print(f"... {len(rows) - len(shown)} more (raise --limit)")


_DCB_EXT = {".csv": "csv", ".vcd": "vcd", ".json": "json"}


_DCB_ST_TRIGGERED = 1 << _DCB_STATUS_BITS.index("triggered")


def _dcb_status_dict(rec: DeepCapture) -> dict:
    # One SEQ snapshot: the flags, the run and its results are one run's.
    rep = rec.status_report()
    st = rep["status"]
    out: dict = {
        "status": st,
        "flags": [k for k, v in decode_status(st).items() if v],
        "settings": rep["settings"],
        "run": rep["run"],
    }
    if rep["result"] is not None:  # done: the result registers are valid
        res = rep["result"].metadata()
        for k in ("first", "count", "flags", "status", "run"):
            res.pop(k)
        out["result"] = res
    return out


def _dcb_progress(done: int, total: int) -> None:
    if total >= (1 << 20):
        print(f"\rread {done >> 10} / {total >> 10} KB", end="" if done < total else "\n",
              file=sys.stderr, flush=True)


def _dcb_save(rec: DeepCapture, args: argparse.Namespace,
              run: DeepCaptureRun | None = None) -> int:
    """Save a window of the finished run as ``dcb-read`` was asked to (with
    *run*, only if it is that run)."""
    res = rec.results(run=run)
    ring = {"base": res.run["base"], "size": res.run["size"]}
    if args.all:
        first, count = rec.window(res)
    elif args.first is not None or args.count is not None:
        first, count = rec.window(res, first=args.first, count=args.count)
    else:
        pre = 8192 if args.pre is None else args.pre
        post = 8192 if args.post is None else args.post
        first, count = rec.window(res, pre=pre, post=post)
    if count == 0:
        held = (f"the ring holds samples {res.stored_first}..{res.end_idx - 1}"
                if res.end_idx > res.stored_first else "the run recorded no samples")
        trig = "" if res.trig_idx is None else f"the trigger (sample {res.trig_idx}) and "
        print(f"error: nothing to save: {held}, and {trig}the window asked for are "
              "outside it (--all saves what it holds)", file=sys.stderr)
        return 1
    fmt = args.format or _DCB_EXT.get(Path(args.out).suffix.lower(), "bin")
    t0 = time.monotonic()
    res.first = first
    if fmt == "bin":
        rec.save_raw(args.out, first, count, progress=_dcb_progress, **ring)
        res.write_sidecar(args.out, count=count)
    else:
        res.samples = rec.read_samples(first, count, progress=_dcb_progress, **ring)
        getattr(res, f"write_{fmt}")(args.out)
    dt = time.monotonic() - t0
    try:
        rec.check_unchanged(res)
    except DeepCaptureError as exc:
        print(f"error: {exc}; {args.out} may hold them", file=sys.stderr)
        return 1
    trig = "no trigger" if res.trig_idx is None else f"trigger at sample {res.trig_idx}"
    print(f"saved samples {first}..{first + count - 1} ({count}, {trig}) -> "
          f"{args.out} in {dt:.2f} s")
    if res.trig_idx is not None and res.trig_idx < res.stored_first:
        print(f"warning: the trigger (sample {res.trig_idx}) is no longer in the "
              f"ring, which holds {res.stored_first}..{res.end_idx - 1}: "
              "--posttrigger is larger than the ring", file=sys.stderr)
    for problem in res.problems:
        print(f"warning: {problem}", file=sys.stderr)
    return 1 if res.axi_err else 0


def _dcb_save_ela(ela: Analyzer, args: argparse.Namespace, done: bool) -> int:
    """Save the paired ELA's own capture, if it completed (*done*)."""
    out = args.ela_out
    if not done:
        print("warning: the ELA's capture did not complete (it did not trigger, "
              f"or its post-trigger is still running): {out} not written",
              file=sys.stderr)
        return 1
    clash = _dcb_out_clash(args)   # now that --out exists: links, aliases
    if clash:
        print(f"error: {clash}: not written", file=sys.stderr)
        return 1
    result = ela.capture(timeout=2.0)
    fmt = {".csv": "csv", ".vcd": "vcd"}.get(Path(out).suffix.lower(), "json")
    getattr(ela, f"write_{fmt}")(result, out)
    print(f"saved the ELA's capture ({len(result.samples)} samples) -> {out}")
    return 0


def _dcb_ela_wanted(args: argparse.Namespace) -> bool:
    """Whether a dcb-arm / dcb-capture asks for an ELA trigger."""
    return (getattr(args, "ela_profile", None) is not None
            or getattr(args, "ela_trigger_value", None) is not None)


def _same_path(a: str, b: str) -> bool:
    """Whether two paths name one file: the same file once both exist (hard
    links included), else the same resolved path (links, junctions and
    Windows ``\\\\?\\`` forms resolved)."""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass

    def norm(path: str) -> str:
        if os.name == "nt":
            if path.startswith("\\\\?\\UNC\\"):
                path = "\\\\" + path[8:]
            elif path.startswith(("\\\\?\\", "\\\\.\\")):
                path = path[4:]
        return os.path.normcase(os.path.realpath(path))

    return norm(a) == norm(b)


def _dcb_out_clash(args: argparse.Namespace) -> str | None:
    """Why dcb-capture's --ela-out would overwrite what --out writes, or None."""
    ela_out = getattr(args, "ela_out", None)
    if not ela_out:
        return None
    fmt = args.format or _DCB_EXT.get(Path(args.out).suffix.lower(), "bin")
    written = [(args.out, "--out")]
    if fmt == "bin":
        written.append((str(sidecar_path(args.out)), "the metadata file beside --out"))
    for path, what in written:
        if _same_path(path, ela_out):
            return f"--ela-out {ela_out} is {what}"
    return None


def _dcb_ela_config(args: argparse.Namespace, info: dict,
                    profile: dict | None) -> CaptureConfig:
    """The ELA settings of a paired dcb-arm / dcb-capture, for an ELA that
    probes as *info*; raises ValueError for a trigger it cannot match."""
    width, depth = int(info["sample_width"]), int(info["depth"])
    # The simple trigger compares every probe bit only with WIDE_TRIG and no
    # sequencer (which compares the low 32); else the low 32.
    full = bool(info.get("has_wide_trigger")) and int(info.get("trig_stages", 1)) <= 1
    bits = width if full else min(width, 32)
    if profile is not None:
        cfg = capture_config_from_profile(profile, sample_width=width, depth=depth)
    else:
        cfg = CaptureConfig(pretrigger=0, posttrigger=0, sample_width=width, depth=depth,
                            trigger=TriggerConfig(mode="value_match", value=0,
                                                  mask=(1 << bits) - 1))
    trig = cfg.trigger
    if args.ela_trigger_value is not None:
        if args.ela_trigger_mask is None and args.ela_trigger_value >> bits:
            raise ValueError(
                f"--ela-trigger-value 0x{args.ela_trigger_value:X} is wider than the "
                f"{bits} bits this ELA's trigger compares")
        trig.value = args.ela_trigger_value
    if args.ela_trigger_mask is not None:
        trig.mask = args.ela_trigger_mask
    if args.ela_trigger_mode is not None:
        trig.mode = args.ela_trigger_mode
    return cfg


def _dcb_check_paired_args(args: argparse.Namespace, paired: bool
                           ) -> tuple[str | None, dict | None]:
    """Option errors of dcb-arm / dcb-capture found before any hardware is
    touched, and the ELA profile they name: ``(error, profile)``."""
    if not paired:
        given = [o for o, v in (("--ela-trigger-mask", args.ela_trigger_mask),
                                ("--ela-trigger-mode", args.ela_trigger_mode),
                                ("--ela-out", getattr(args, "ela_out", None)),
                                ("--ela-chain", args.ela_chain))
                 if v is not None]
        if args.wait_full and not args.deep_ela:
            given.append("--wait-full")
        if given:
            return (f"{', '.join(given)} need --ela-profile or --ela-trigger-value",
                    None)
        return None, None
    if args.no_trigger_in:
        return "an ELA trigger needs trigger_in: drop --no-trigger-in", None
    if args.deep_ela:
        if args.ela_chain is not None and args.ela_chain != args.chain:
            return (f"--deep-ela: the ELA is on the recorder's chain {args.chain}, "
                    f"not --ela-chain {args.ela_chain}"), None
        if getattr(args, "ela_out", None):
            return "--deep-ela: the ELA keeps no capture of its own (drop --ela-out)", None
    clash = _dcb_out_clash(args)
    if clash:
        return clash, None
    profile = None
    if args.ela_profile is not None:
        try:
            profile = _read_capture_profile_ref(args.ela_profile, args)
        except (ValueError, OSError) as exc:
            return f"cannot read capture profile {args.ela_profile}: {exc}", None
        overrides = [o for o, v in (("--ela-trigger-value", args.ela_trigger_value),
                                    ("--ela-trigger-mask", args.ela_trigger_mask),
                                    ("--ela-trigger-mode", args.ela_trigger_mode))
                     if v is not None]
        if overrides and profile.get("trigger_sequence"):
            return (f"{', '.join(overrides)} would set the simple trigger, which a "
                    f"sequencer ignores: profile {args.ela_profile} has a trigger "
                    "sequence (edit its stages instead)"), None
    return None, profile


def _run_dcb(transport, args: argparse.Namespace) -> int:
    """``dcb-*``: drive an fcapz_dcb recorder."""
    reads = args.cmd in ("dcb-read", "dcb-capture")
    arms = args.cmd in ("dcb-arm", "dcb-capture")
    paired = arms and _dcb_ela_wanted(args)
    profile = None
    if args.chain is None:
        args.chain = 1 if args.deep_ela else 2
    if arms:
        err, profile = _dcb_check_paired_args(args, paired)
        if (err is None and args.cmd == "dcb-capture"
                and args.force_trigger_after is not None
                and args.force_trigger_after >= args.timeout):
            err = (f"--force-trigger-after {args.force_trigger_after} must be shorter "
                   f"than --timeout ({args.timeout})")
        if err:
            print(f"error: {err}", file=sys.stderr)
            return 2
    axi = EjtagAxiController(transport, chain=args.axi_chain) if reads else None
    rec = DeepCapture(transport, chain=args.chain, axi=axi,
                      axi_offset=getattr(args, "axi_offset", 0),
                      reg_base=DEEP_ELA_REG_BASE if args.deep_ela else 0)
    try:
        rec.connect()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        if args.cmd == "dcb-probe":
            print(json.dumps(dict(rec.probe(), settings=rec.settings(),
                                  run=rec.run_settings()), indent=2))
            return 0
        if args.cmd == "dcb-status":
            print(json.dumps(_dcb_status_dict(rec), indent=2))
            return 0
        if args.cmd == "dcb-trigger":
            rec.trigger()
            print("triggered")
            return 0
        if args.cmd == "dcb-abort":
            rec.abort()
            print("aborted")
            return 0
        ela = None
        run = None
        if args.cmd in ("dcb-arm", "dcb-capture"):
            cfg = DeepCaptureConfig(
                base=args.base, size=args.size, posttrigger=args.posttrigger,
                align=args.align, trigger_in=not args.no_trigger_in,
                wait_full=bool(args.deep_ela and args.wait_full))
            if args.deep_ela and not rec.is_deep_ela():
                print(f"error: no fcapz_ela_deep on chain {args.chain}", file=sys.stderr)
                return 1
            ela_chain = args.chain if args.deep_ela else (
                1 if args.ela_chain is None else args.ela_chain)
            if paired:
                ela = Analyzer(transport, chain=ela_chain, instance=args.ela_instance)
                ela.attach()  # the transport is the recorder's: never close it here
                try:
                    ela_cfg = _dcb_ela_config(args, ela.probe(), profile)
                except ValueError as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 2
                try:
                    if args.deep_ela:
                        run = rec.arm_embedded(cfg, ela, ela_cfg,
                                               abort_running=args.abort_running)
                    else:
                        run = rec.arm_with_ela(cfg, ela, ela_cfg, wait_full=args.wait_full,
                                               timeout=args.timeout,
                                               abort_running=args.abort_running)
                except RunEndedError as exc:
                    print(f"error: {exc}: fcapz dcb-read saves it", file=sys.stderr)
                    return 1
            else:
                run = rec.start(cfg, abort_running=args.abort_running)
            try:
                # The waits count from the ARM, not from these lines; the ALIGN
                # is the one read back before the ARM (no register read here).
                align = run.settings.get("align", cfg.align)
                print(f"armed: ring 0x{args.base:X} + 0x{args.size:X}, "
                      f"{args.posttrigger} samples after the trigger, "
                      f"ALIGN {align}, run 0x{run.gen:08X}", flush=True)
                if paired:
                    t = ela_cfg.trigger
                    trig = (f"{len(ela_cfg.sequence)}-stage sequence" if ela_cfg.sequence
                            else f"{t.mode} 0x{t.value:X}/0x{t.mask:X}")
                    how = ("armed by the recorder" + (" once the ring is full"
                                                      if cfg.wait_full else "")
                           if args.deep_ela else "armed after it")
                    print(f"ELA on chain {ela_chain} {how}: {trig}", flush=True)
                if args.cmd == "dcb-arm":
                    return 0   # the run stays armed: that is the command
                ended, forced = rec.wait_run(args.timeout, run=run,
                                             force_trigger_after=args.force_trigger_after)
            except Exception as exc:
                if args.cmd == "dcb-arm":
                    raise
                # Nothing would trigger or read the run now: end it.
                print(f"error: {exc}; {rec.abandon(run)}", file=sys.stderr)
                return 1
            except BaseException:
                if args.cmd != "dcb-arm":
                    print(f"interrupted: {rec.abandon(run)}", file=sys.stderr)
                raise
            if forced is False:
                try:
                    st = rec.run_status(run)   # this run's, or raises
                    why = ("the run had already triggered" if st & _DCB_ST_TRIGGERED
                           else f"the run ended without a trigger (STATUS 0x{st:X})")
                except Exception:
                    why = "the run had already triggered or ended"
                print(f"{why}: not forced", flush=True)
        elif args.timeout > 0:
            ended = rec.wait_done(timeout=args.timeout)
        else:
            ended = True
        if not ended:
            tail = "" if ela is None else f"; {DeepCapture.ela_state(ela)}"
            # run_state reads STATUS with the run's identity, so a run
            # armed since cannot supply the explanation.
            state = (f"STATUS 0x{rec.status():X}: it is still going (fcapz dcb-abort "
                     "ends it)" if run is None else rec.run_state(run))
            print(f"error: the run did not end in {args.timeout} s: {state}{tail}",
                  file=sys.stderr)
            return 1
        # The recorder's run first: nothing the ELA does (a lost link that
        # retires the transport) may cost it.
        try:
            rc = _dcb_save(rec, args, run=run)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            rc = 1
        want_ela = ela is not None and bool(getattr(args, "ela_out", None))
        ela_done, ela_exc = False, None
        if want_ela:
            try:
                ela_done = bool(ela.wait_done(timeout=2.0))
            except Exception as exc:
                ela_exc = exc
        if ela_exc is not None:
            print(f"error: the ELA's capture could not be read "
                  f"({type(ela_exc).__name__}: {ela_exc}): {args.ela_out} not written",
                  file=sys.stderr)
            rc = max(rc, 1)
        elif want_ela:
            try:
                rc = max(rc, _dcb_save_ela(ela, args, ela_done))
            except Exception as exc:
                print(f"error: saving the ELA's capture failed ({exc})", file=sys.stderr)
                rc = max(rc, 1)
        return rc
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            rec.close()
        except Exception:
            pass  # don't mask the original error


def _run_axi_decode(args: argparse.Namespace) -> int:
    """Decode a saved capture. Touches no hardware."""
    try:
        data = json.loads(Path(args.capture).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    samples = [entry["value"] for entry in data.get("samples", [])]
    # A run-length export pairs each sample with the clocks it held.
    run_lengths = [entry["value"] for entry in data.get("run_lengths") or []] or None
    if not samples:
        print(f"error: {args.capture} carries no samples", file=sys.stderr)
        return 1
    try:
        probes = _axi_probes_for_capture(data, args.probe_file)
        decoded = decode_axi(
            samples,
            probes,
            # Recorded by the exporter. An older capture that predates that
            # records neither, and reads as contiguous -- which is what it
            # was, for every capture the previous default produced.
            decimation=int(data.get("decimation") or 0),
            storage_qualified=bool(data.get("stor_qual_mode") or 0),
            run_lengths=run_lengths,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(decoded, indent=2))
    else:
        _print_axi_transactions(
            decoded,
            only_anomalies=args.only_anomalies,
            kind=args.kind,
            limit=args.limit,
        )
    return 0


def _run_openocd_bridge(args: argparse.Namespace) -> int:
    """``fcapz openocd-bridge``: OpenOCD's remote_bitbang on an FTDI adapter."""
    from .ftdi_transport import FtdiMpsseTransport, trst_pin_for
    from .rbb_bridge import DEFAULT_PORT, openocd_config, serve

    port = DEFAULT_PORT if args.listen_port is None else args.listen_port
    if not 1 <= port <= 65535:
        print(f"--listen-port must be in 1..65535, got {port}", file=sys.stderr)
        return 2
    pins = FtdiMpsseTransport(device=getattr(args, "hardware", None))
    layout = pins.open_pins()
    try:
        # Without pin commands the bridge drives no TRST pin.
        trst = trst_pin_for(pins.adapter.description) if pins.gpio else 0

        def ready(bound: int) -> None:
            print(f"serving {pins.adapter.description!r} to OpenOCD on 127.0.0.1:{bound}"
                  + ("" if trst else " (no TRST pin: SRST/TRST are not driven)"))
            if not pins.gpio:
                print("this adapter has no MPSSE pin I/O: each TCK edge is sent "
                      "as a clocked command")
            print("OpenOCD adapter config:")
            print(openocd_config(bound, trst=bool(trst)), end="", flush=True)

        try:
            serve(pins, layout, trst=trst, port=port, once=args.once, ready=ready,
                  log=lambda m: print(m, flush=True), gpio=bool(pins.gpio))
        except KeyboardInterrupt:
            print("stopped")
        except OSError as exc:
            print(f"cannot serve on 127.0.0.1:{port}: {exc}", file=sys.stderr)
            return 1
    finally:
        pins.close()
    return 0


def _gui_config_path(args: argparse.Namespace) -> Path:
    from .gui.settings import default_gui_config_path

    return args.gui_config if args.gui_config is not None else default_gui_config_path()


def _read_capture_profile_ref(ref: str, args: argparse.Namespace) -> dict:
    """Load the profile a ``NAME|FILE`` reference names (raises ValueError)."""
    if is_profile_path(ref):
        try:
            return read_capture_profile_file(ref)
        except OSError as exc:
            raise ValueError(f"cannot read capture profile {ref}: {exc}") from None
    from .gui.settings import load_gui_settings

    gpath = _gui_config_path(args)
    profiles = load_gui_settings(gpath).capture_profiles
    if ref not in profiles:
        known = ", ".join(sorted(profiles)) or "(none)"
        raise ValueError(f"unknown capture profile {ref!r} in {gpath} (known: {known})")
    return profiles[ref]


def _apply_capture_profile(
    parser: argparse.ArgumentParser, args: argparse.Namespace, argv: list[str]
) -> argparse.Namespace:
    """Re-parse *argv* with the ``--capture-profile`` values as defaults.

    Options given on the command line keep their values.  The profile's probes
    are not used when --probes, --probe-file or --profile is given, nor its
    sample clock with --probe-file (the probe file brings its own).
    """
    profile = _read_capture_profile_ref(args.capture_profile, args)
    skip = ("probes", "sample_clock_hz", "trigger_sequence", "trigger_value_radix")
    defaults = {key: value for key, value in profile.items() if key not in skip}
    defaults["trigger_sequence"] = (
        json.dumps(profile["trigger_sequence"]) if profile["trigger_sequence"] else None
    )
    if args.probe_file is None:
        defaults["sample_clock_hz"] = profile["sample_clock_hz"]
        if args.probes is None and args.profile is None and profile["probes"]:
            defaults["probes"] = profile["probes"]
    # Only inherit the profile's clock limit if RLE is still enabled.
    # Preserve explicit --post-clocks (including zero) for normal validation.
    defaults["post_clocks"] = None
    args._capture_parsers[args.cmd].set_defaults(**defaults)
    parsed = parser.parse_args(argv)
    if parsed.post_clocks is None:
        parsed.post_clocks = profile["post_clocks"] if parsed.rle else 0
    return parsed


def _apply_named_probe_profile(args: argparse.Namespace) -> str | None:
    """``--profile NAME``: fill --probes from gui.toml; returns an error."""
    profile_name = getattr(args, "profile", None)
    if not profile_name:
        return None
    from .gui.settings import apply_probe_profile, load_gui_settings

    return apply_probe_profile(
        args,
        profile_name=profile_name,
        settings=load_gui_settings(_gui_config_path(args)),
    )


def _run_capture_profile(args: argparse.Namespace) -> int:
    """``fcapz capture-profile save|list|show|delete`` (offline)."""
    from .gui.settings import load_gui_settings, save_gui_settings

    gpath = _gui_config_path(args)
    if args.profile_cmd == "list":
        profiles = load_gui_settings(gpath).capture_profiles
        if not profiles:
            print(f"no capture profiles in {gpath}")
            return 0
        for name in sorted(profiles):
            prof = profiles[name]
            stages = len(prof["trigger_sequence"])
            print(
                f"{name}\t{prof['trigger_mode']} value=0x{prof['trigger_value']:X} "
                f"mask=0x{prof['trigger_mask']:X} pre={prof['pretrigger']} "
                f"post={prof['posttrigger']}"
                + (f" stages={stages}" if stages else "")
            )
        return 0
    if args.profile_cmd == "show":
        print(json.dumps(_read_capture_profile_ref(args.ref, args), indent=2))
        return 0
    if args.profile_cmd == "delete":
        if is_profile_path(args.ref):
            raise ValueError("delete takes a profile name, not a file")
        gui = load_gui_settings(gpath)
        found = gui.capture_profiles.pop(args.ref, None) is not None
        found |= gui.unreadable_capture_profiles.pop(args.ref, None) is not None
        if not found:
            known = ", ".join(sorted(gui.capture_profiles)) or "(none)"
            raise ValueError(f"unknown capture profile {args.ref!r} (known: {known})")
        save_gui_settings(gui, gpath)
        print(f"deleted capture profile {args.ref!r} from {gpath}")
        return 0

    # save
    if not args.ref.strip():
        raise ValueError("a capture profile needs a non-empty name")
    err = _apply_named_probe_profile(args)
    if err:
        raise ValueError(err)
    try:
        cfg = _build_config(args)
    except argparse.ArgumentTypeError as exc:
        raise ValueError(str(exc)) from None
    profile = normalize_capture_profile(capture_profile_from_config(cfg))
    if is_profile_path(args.ref):
        try:
            write_capture_profile_file(args.ref, profile, name=Path(args.ref).stem)
        except OSError as exc:
            raise ValueError(f"cannot write capture profile {args.ref}: {exc}") from None
        print(f"saved capture profile -> {args.ref}")
        return 0
    gui = load_gui_settings(gpath)
    gui.capture_profiles[args.ref] = profile
    gui.unreadable_capture_profiles.pop(args.ref, None)
    save_gui_settings(gui, gpath)
    print(f"saved capture profile {args.ref!r} -> {gpath}")
    return 0


# Commands that run through the broker; the rest refuse --broker for now.
_BROKER_CMDS = (
    "probe", "capture", "eio-probe", "eio-read", "eio-write",
    "axi-read", "axi-write", "axi-dump", "axi-fill", "axi-load",
)


def _use_broker(args: argparse.Namespace) -> bool:
    """``--broker`` / ``--no-broker``, else ``FCAPZ_BROKER``."""
    if args.broker is not None:
        return bool(args.broker)
    return os.environ.get("FCAPZ_BROKER", "").strip().lower() in ("1", "true", "yes", "on")


def _refuse_broker(args: argparse.Namespace) -> int:
    print(
        f"error: {args.cmd} does not run through the broker yet; run it "
        "without it (--no-broker, or unset FCAPZ_BROKER)",
        file=sys.stderr,
    )
    return 2


def _broker_target(args: argparse.Namespace):
    from .broker import TargetSpec

    spec = TargetSpec.from_args(args)
    if args.cmd.startswith("axi-"):
        # The axi commands' own --burst (AXI4 bursts) shadows the global
        # --burst (ELA readout), which does not apply to them.
        spec = dataclasses.replace(spec, burst=False)
    return spec


def _print_broker_status(st: dict) -> None:
    up = int(st.get("uptime", 0))
    print(
        f"broker {st['runtime_id']} (pid {st['pid']}, fcapz {st['version']}), "
        f"up {up} s, exits {st.get('idle_exit', 0):g} s after its last client"
    )
    print(f"  dir: {st.get('dir')}")
    clients = st.get("clients") or []
    print(f"  clients: {len(clients)}")
    for c in clients:
        print(f"    {c['id']}: pid {c.get('pid')} {c.get('name') or ''}".rstrip())
    for t in st.get("targets") or []:
        state = "connected" if t.get("connected") else "not connected"
        print(f"  target {t['target']} (connection {t['image_gen']}, {state}, {t['jobs']} job(s))")
        for core in t.get("cores") or []:
            ref = core["core"]
            slot = "" if ref.get("slot") is None else f" slot {ref['slot']}"
            holder = core.get("holder") or {}
            queued = ", ".join(f"job {j['job']} ({j['owner']})" for j in core.get("queued") or [])
            print(
                f"    {ref['kind']} chain {ref['chain']}{slot}: job {holder.get('job')} "
                f"{holder.get('kind')} (client {holder.get('owner')}, {holder.get('state')})"
                + (f"; queued: {queued}" if queued else "")
            )


def _run_broker_admin(args: argparse.Namespace) -> int:
    """``fcapz broker status|stop``: never starts a broker."""
    from .broker import BrokerError, BrokerNotRunning, BrokerSession

    try:
        session = BrokerSession.connect(autostart=False, name=f"fcapz broker {args.broker_cmd}")
    except BrokerNotRunning as exc:
        # A runtime that has withdrawn runtime.json may still be closing
        # its cables.
        stopping = BrokerSession.shutting_down()
        if args.broker_cmd == "stop":
            if stopping:
                deadline = time.monotonic() + 20.0
                while BrokerSession.shutting_down():
                    if time.monotonic() >= deadline:
                        print("error: the fcapz broker is still shutting down",
                              file=sys.stderr)
                        return 1
                    time.sleep(0.1)
                print("the fcapz broker was shutting down: it has stopped")
            else:
                print(str(exc))
            return 0
        if args.json:
            print(json.dumps({"running": False, "stopping": stopping}))
        elif stopping:
            print("the fcapz broker is shutting down (closing its cables)")
        else:
            print(str(exc))
        return 1
    except BrokerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    with session:
        try:
            if args.broker_cmd == "status":
                st = session.status()
                if args.json:
                    print(json.dumps({"running": True, **st}, indent=2))
                else:
                    _print_broker_status(st)
            else:
                if not session.stop(force=args.force):
                    print(
                        f"error: broker {session.runtime_id} (pid "
                        f"{session.runtime_pid}) is still shutting down",
                        file=sys.stderr,
                    )
                    return 1
                print(f"stopped broker {session.runtime_id} (pid {session.runtime_pid})")
        except BrokerError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    return 0


def _run_via_broker(args: argparse.Namespace) -> int:
    """Run *args.cmd* as broker jobs instead of on a transport of its own."""
    if args.cmd not in _BROKER_CMDS:
        return _refuse_broker(args)
    if getattr(args, "program", None):
        print(
            "error: --program does not run through the broker: program the "
            "FPGA once with --no-broker, then use --broker",
            file=sys.stderr,
        )
        return 2
    from .broker import BrokerSession

    spec = _broker_target(args)
    try:
        with BrokerSession.connect(name=f"fcapz {args.cmd}") as session:
            return _broker_command(session, spec, args)
    except KeyboardInterrupt:
        print("interrupted: the broker job was cancelled", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _broker_command(session, spec, args: argparse.Namespace) -> int:
    wait = args.broker_wait

    def report(ev: dict) -> None:
        if ev.get("event") == "queued":
            b = ev["behind"]
            print(
                f"waiting: queued behind job {b['job']} ({b['kind']}, client "
                f"{b['owner']}) on this core",
                file=sys.stderr,
            )

    if args.cmd == "probe":
        info = session.probe(spec, chain=args.chain, instance=args.ela_instance)
        info.pop("core", None)
        print(json.dumps(info, indent=2))
        return 0

    if args.cmd == "capture":
        err = _apply_named_probe_profile(args)
        if err:
            print(f"error: {err}", file=sys.stderr)
            return 2
        if args.depth is None or args.sample_width is None:
            hw = session.probe(spec, chain=args.chain, instance=args.ela_instance)
            args.hw_depth = int(hw["depth"])
            args.hw_sample_width = int(hw["sample_width"])
        cfg = _build_config(args)
        cap = session.capture(
            spec, cfg, chain=args.chain, instance=args.ela_instance,
            timeout=args.timeout, queue_timeout=wait, on_event=report,
        )
        return _write_capture_outputs(cap.exporter(), cap.result, cfg, args)

    if args.cmd.startswith("eio-"):
        kw = dict(chain=args.chain, instance=args.instance, base_addr=args.base_addr,
                  queue_timeout=wait, on_event=report)
        if args.cmd == "eio-probe":
            r = session.eio(spec, "probe", **kw)
            print(json.dumps({"in_w": r["in_w"], "out_w": r["out_w"],
                              "chain": args.chain, "instance": r["instance"]}, indent=2))
        elif args.cmd == "eio-read":
            print(f"0x{session.eio(spec, 'read', **kw)['value']:X}")
        else:
            session.eio(spec, "write", value=args.value, **kw)
            print(f"wrote 0x{args.value:X}")
        return 0

    kw = dict(chain=args.chain, queue_timeout=wait, on_event=report)
    if args.cmd == "axi-read":
        print(f"0x{session.axi(spec, 'read', addr=args.addr, **kw)['value']:08X}")
    elif args.cmd == "axi-write":
        r = session.axi(spec, "write", addr=args.addr, data=args.data, wstrb=args.wstrb, **kw)
        print(f"wrote 0x{args.data:08X} -> 0x{args.addr:08X} (resp={r['resp']})")
    elif args.cmd == "axi-dump":
        r = session.axi(spec, "dump", addr=args.addr, count=args.count, burst=args.burst, **kw)
        for i, w in enumerate(r["words"]):
            print(f"0x{args.addr + i * 4:08X}: 0x{w:08X}")
    elif args.cmd == "axi-fill":
        session.axi(spec, "write_block", addr=args.addr, words=[args.pattern] * args.count,
                    burst=args.burst, **kw)
        print(f"filled {args.count} words @ 0x{args.addr:08X}")
    else:
        raw = args.file.read()
        if len(raw) % 4 != 0:
            raw += b"\x00" * (4 - len(raw) % 4)
        words = [int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)]
        session.axi(spec, "write_block", addr=args.addr, words=words, burst=args.burst, **kw)
        print(f"loaded {len(words)} words @ 0x{args.addr:08X}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "capture_profile", None) is not None:
        try:
            args = _apply_capture_profile(parser, args, argv)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.cmd == "capture-profile":
        try:
            return _run_capture_profile(args)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if args.cmd == "axi-decode":
        # Offline: no transport, no board.
        return _run_axi_decode(args)

    if args.cmd == "openocd-bridge":
        # It opens the adapter itself: never beside a broker asked for.
        if _use_broker(args):
            return _refuse_broker(args)
        return _run_openocd_bridge(args)

    # Needs no transport, and deliberately opens nothing: opening a port
    # asserts DTR/RTS, which resets an RP2040/RP2350 and disturbs the JTAG
    # probes and programmers that also enumerate as serial ports.
    if args.cmd == "list-ports":
        ports = list_serial_ports()
        if not ports:
            print(
                "no serial ports found "
                "(pyserial installed? pip install 'fpgacapzero[serial]')",
                file=sys.stderr,
            )
            return 1
        for p in ports:
            detail = p["description"] or p["hwid"]
            print(f"{p['device']}	{detail}" if detail else p["device"])
        return 0

    if args.cmd == "broker":
        return _run_broker_admin(args)
    if _use_broker(args):
        return _run_via_broker(args)

    transport = _make_transport(args)

    # -- EIO commands ------------------------------------------------------
    if args.cmd in ("eio-probe", "eio-read", "eio-write"):
        eio = EioController(
            transport, chain=args.chain, instance=args.instance, base_addr=args.base_addr
        )
        try:
            eio.connect()
            if args.cmd == "eio-probe":
                print(json.dumps({
                    "in_w": eio.in_w,
                    "out_w": eio.out_w,
                    "chain": args.chain,
                    "instance": eio.instance,
                }, indent=2))
            elif args.cmd == "eio-read":
                print(f"0x{eio.read_inputs():X}")
            elif args.cmd == "eio-write":
                eio.write_outputs(args.value)
                print(f"wrote 0x{args.value:X}")
            return 0
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        finally:
            eio.close()

    # -- AXI commands ------------------------------------------------------
    if args.cmd in ("axi-read", "axi-write", "axi-dump",
                     "axi-fill", "axi-load"):
        axi = EjtagAxiController(transport, chain=args.chain)
        connected = False
        try:
            axi.connect()  # opens transport + selects chain
            connected = True
            if args.cmd == "axi-read":
                val = axi.axi_read(args.addr)
                print(f"0x{val:08X}")
            elif args.cmd == "axi-write":
                resp = axi.axi_write(args.addr, args.data, wstrb=args.wstrb)
                print(f"wrote 0x{args.data:08X} -> 0x{args.addr:08X} (resp={resp})")
            elif args.cmd == "axi-dump":
                if args.burst:
                    words = axi.burst_read_range(args.addr, args.count)
                else:
                    words = axi.read_block(args.addr, args.count)
                for i, w in enumerate(words):
                    print(f"0x{args.addr + i * 4:08X}: 0x{w:08X}")
            elif args.cmd == "axi-fill":
                data = [args.pattern] * args.count
                if args.burst:
                    axi.burst_write_range(args.addr, data)
                else:
                    axi.write_block(args.addr, data)
                print(f"filled {args.count} words @ 0x{args.addr:08X}")
            elif args.cmd == "axi-load":
                raw = args.file.read()
                if len(raw) % 4 != 0:
                    raw += b'\x00' * (4 - len(raw) % 4)
                words = [int.from_bytes(raw[i:i+4], 'little')
                         for i in range(0, len(raw), 4)]
                if args.burst:
                    axi.burst_write_range(args.addr, words)
                else:
                    axi.write_block(args.addr, words)
                print(f"loaded {len(words)} words @ 0x{args.addr:08X}")
            return 0
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        finally:
            if connected:
                try:
                    axi.close()  # sends RESET + closes transport
                except Exception:
                    pass  # don't mask the original error

    if args.cmd.startswith("dcb-"):
        return _run_dcb(transport, args)

    # -- UART commands -----------------------------------------------------
    if args.cmd in ("uart-send", "uart-recv", "uart-monitor"):
        uart = EjtagUartController(transport, chain=args.chain)
        connected = False
        try:
            uart.connect()
            connected = True
            if args.cmd == "uart-send":
                if args.data is not None:
                    payload = args.data.encode("utf-8")
                elif args.file is not None:
                    payload = args.file.read()
                else:
                    payload = bytes.fromhex(args.hex)
                uart.send(payload)
                print(f"sent {len(payload)} bytes")
            elif args.cmd == "uart-recv":
                if args.line:
                    data = uart.recv_line(timeout=args.timeout)
                    sys.stdout.write(data)
                else:
                    data = uart.recv(count=args.count, timeout=args.timeout)
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
            elif args.cmd == "uart-monitor":
                try:
                    while True:
                        data = uart.recv(count=0, timeout=args.timeout)
                        if data:
                            sys.stdout.buffer.write(data)
                            sys.stdout.buffer.flush()
                except KeyboardInterrupt:
                    print("\nmonitor stopped")
            return 0
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        finally:
            if connected:
                try:
                    uart.close()
                except Exception:
                    pass

    # -- Analyzer commands -------------------------------------------------
    analyzer = Analyzer(transport, chain=args.chain, instance=args.ela_instance)

    try:
        # Without --ela-instance, connect() binds the first capture slot behind a
        # manager: the active slot is whatever the last tool left, e.g. an EIO
        # after eio-write.
        analyzer.connect()
        if args.cmd == "ela-list":
            manager = ElaManager(transport, chain=args.chain)
            print(json.dumps(manager.probe_all(), indent=2))
            return 0

        if args.cmd == "discover":
            cores = discover_cores(
                transport, chains=args.chains, bridges=not args.no_bridges
            )
            print(json.dumps(cores, indent=2))
            return 0

        if args.cmd == "probe":
            print(json.dumps(analyzer.probe(), indent=2))
            return 0

        if args.cmd == "axi-mon":
            from .axi_monitor import AxiMonitor
            from .discovery import find_axi_monitor

            chains = (analyzer.bscan_chain,) if args.ela_instance is None else ()
            found = find_axi_monitor(analyzer, chains=chains)
            if found is None:
                print(json.dumps({"present": False}, indent=2))
                return 0
            monitor, geo = found
            pf = AxiMonitor(monitor).probe_map(geo)
            out = {
                "present": True,
                "instance": monitor.instance,
                "proto": geo.proto,
                "addr_w": geo.addr_w,
                "data_w": geo.data_w,
                "sample_width": geo.sample_width,
                "probes": [
                    {"name": pr.name, "width": pr.width, "lsb": pr.lsb} for pr in pf.probes
                ],
            }
            if args.write_probe_file:
                from .probes import probe_file_dict

                with open(args.write_probe_file, "w", encoding="utf-8") as fh:
                    json.dump(
                        probe_file_dict(
                            pf.probes, sample_width=geo.sample_width, core="axi_mon"
                        ),
                        fh,
                        indent=2,
                    )
                out["wrote"] = args.write_probe_file
            print(json.dumps(out, indent=2))
            return 0

        if args.cmd == "arm":
            analyzer.arm()
            print("armed")
            return 0

        if args.cmd in ("configure", "capture", "stream"):
            err = _apply_named_probe_profile(args)
            if err:
                print(f"error: {err}", file=sys.stderr)
                return 2

        if args.depth is None or args.sample_width is None:
            # Default to the selected core's real geometry rather than guessing.
            hw = analyzer.probe()
            args.hw_depth = int(hw["depth"])
            args.hw_sample_width = int(hw["sample_width"])
        cfg = _build_config(args)
        analyzer.configure(cfg)

        if args.cmd == "configure":
            print("configured")
            return 0

        if args.cmd == "stream":
            return _stream_to_jsonl(analyzer, args)

        analyzer.arm()
        result = analyzer.capture(timeout=args.timeout)
        return _write_capture_outputs(analyzer, result, cfg, args)

    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        analyzer.close()


if __name__ == "__main__":
    raise SystemExit(main())
