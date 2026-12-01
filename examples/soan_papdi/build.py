#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Build the Soan Papdi demo with Yosys, nextpnr-ice40, and IceStorm."""

import argparse
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUT = HERE / "out"
RTL = ROOT / "rtl"
DEBUG_SOURCES = [HERE / "soan_papdi_debug.v"] + [
    RTL / f"{name}.v"
    for name in (
        "fcapz_tap_bridge", "jtag_reg_iface", "reset_sync",
        "fcapz_core_manager", "fcapz_eio", "fcapz_ela_tiny", "dpram",
    )
]
SOURCES = [HERE / "soan_papdi_top.v", RTL / "fcapz_uart_tap.v", *DEBUG_SOURCES]
USB_SOURCES = [
    HERE / "soan_papdi_usb_top.v", *DEBUG_SOURCES,
    *sorted((ROOT / "third_party" / "usb_cdc").glob("*.v")),
]


def find_tool(name):
    path = shutil.which(name) or shutil.which(f"yowasp-{name}")
    if path is None:
        raise SystemExit(f"Install {name} and add it to PATH.")
    return path


def parse_usb_id(value):
    try:
        vid, pid = (int(part, 16) for part in value.split(":"))
        if not (0 < vid <= 0xFFFF and 0 <= pid <= 0xFFFF):
            raise ValueError
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a hexadecimal VID:PID") from exc
    return vid, pid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usb-pcf", type=Path, help="verified board pin constraints for the USB image")
    parser.add_argument("--usb-id", type=parse_usb_id, help="USB CDC runtime VID:PID, in hex")
    args = parser.parse_args()
    if (args.usb_pcf is None) != (args.usb_id is None):
        parser.error("--usb-pcf and --usb-id are required together for the USB image")
    if args.usb_id == (0x1D50, 0x6146):
        parser.error("the CDC runtime image needs an ID distinct from the board's DFU device")
    if args.usb_pcf is not None and not args.usb_pcf.is_file():
        parser.error(f"USB pin constraints not found: {args.usb_pcf}")

    name = "soan_papdi"
    output = OUT
    source_paths = SOURCES
    parameters = ""
    if args.usb_pcf is not None:
        name = "soan_papdi_usb"
        output = OUT / "usb"
        source_paths = USB_SOURCES
        vid, pid = args.usb_id
        parameters = f"chparam -set USB_VID {vid} -set USB_PID {pid} {name}_top; "

    output.mkdir(parents=True, exist_ok=True)
    image = output / f"{name}.bin"
    image.unlink(missing_ok=True)
    yosys, nextpnr, icepack = map(find_tool, ("yosys", "nextpnr-ice40", "icepack"))

    # Relative paths keep the same arguments usable with native and WASM tools.
    sources = " ".join(path.relative_to(ROOT).as_posix() for path in source_paths)
    with TemporaryDirectory(prefix="build-", dir=output) as staging:
        work = Path(staging)
        out = work.relative_to(ROOT).as_posix()
        pcf_path = HERE / "soan_papdi.pcf"
        if args.usb_pcf is not None:
            pcf_path = work / "pins.pcf"
            pcf_path.write_text(
                args.usb_pcf.read_text(encoding="utf-8") + "\nset_frequency clk 12\n",
                encoding="utf-8",
            )
        pcf = pcf_path.relative_to(ROOT).as_posix()
        try:
            subprocess.run([
                yosys, "-Q", "-q", "-l", f"{out}/yosys.log", "-p",
                f"read_verilog -Irtl {sources}; {parameters}synth_ice40 -top {name}_top "
                f"-json {out}/{name}.json",
            ], cwd=ROOT, check=True)
            subprocess.run([
                nextpnr, "--up5k", "--package", "sg48", "--freq", "12",
                "--json", f"{out}/{name}.json", "--pcf", pcf,
                "--asc", f"{out}/{name}.asc", "--report", f"{out}/nextpnr.json",
                "-l", f"{out}/nextpnr.log",
            ], cwd=ROOT, check=True)
            subprocess.run([
                icepack, f"{out}/{name}.asc", f"{out}/{name}.bin",
            ], cwd=ROOT, check=True)
        finally:
            # Keep diagnostics even when routing fails. The build tools use
            # isolated intermediates, and only a successful pack publishes a BIN.
            for artifact in ("pins.pcf", "yosys.log", "nextpnr.log", "nextpnr.json",
                             f"{name}.json", f"{name}.asc"):
                path = work / artifact
                if path.is_file():
                    path.replace(output / artifact)
        candidate = work / image.name
        if candidate.stat().st_size == 0:
            raise RuntimeError(f"{icepack} wrote an empty bitstream")
        candidate.replace(image)
    print(f"Built {image}")


if __name__ == "__main__":
    main()
