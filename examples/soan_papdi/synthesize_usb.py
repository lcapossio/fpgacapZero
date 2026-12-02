#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Build the USB demo with Synplify Pro and optionally iCEcube2 place-and-route."""

import argparse
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import mkdtemp

from build import HERE, OUT, ROOT, RTL, USB_SOURCES, parse_usb_id

TOP = "soan_papdi_usb_synplify_top"
DESIGN = "soan_papdi_usb"
BOARD_PINS = {"clk": 35, "a0": 6, "d0": 31}
USB_PORTS = {"usb_dp", "usb_dn", "usb_pullup"}
TARGET_MHZ = {"clk_app": 12.0, "clk_usb": 48.0, "clk_tap": 6.0}
CLOCK_CROSSINGS = (
    ("clk_app", "clk_usb"), ("clk_usb", "clk_app"),
    ("clk_app", "clk_tap"), ("clk_tap", "clk_app"),
)


def check_pin_map(pcf_text):
    required_ports = BOARD_PINS.keys() | USB_PORTS
    pins = {}
    for line in pcf_text.splitlines():
        fields = line.partition("#")[0].split()
        if len(fields) >= 3 and fields[0] == "set_io":
            port, pin = fields[-2:]
            if port in required_ports:
                if port in pins or not pin.isdecimal() or not 1 <= int(pin) <= 48:
                    raise ValueError(f"invalid or duplicate SG48 assignment for {port}")
                pins[port] = int(pin)
    if any(pins.get(port) != pin for port, pin in BOARD_PINS.items()):
        raise ValueError("PCF must assign clk to 35, a0 to 6, and d0 to 31")
    if USB_PORTS - pins.keys() or len(set(pins.values())) != len(pins):
        raise ValueError("PCF must assign distinct pins to usb_dp, usb_dn, and usb_pullup")


def configure_icecube2(install):
    sbt_dir = install / "sbt_backend"
    if not (sbt_dir / "tcl" / "sbt_backend_synpl.tcl").is_file():
        raise ValueError(f"iCEcube2 backend Tcl script not found under {install}")
    tclsh = shutil.which("tclsh")
    if tclsh is None:
        raise ValueError("install Tcl and put tclsh on PATH")

    env = dict(os.environ, SBT_DIR=str(sbt_dir), SYNPLIFY_PATH=str(install / "synpbase"))
    platform = "win32" if os.name == "nt" else "linux"
    wrapper_dir = sbt_dir / "bin" / platform / "opt" / "synpwrap"
    if os.name != "nt":
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            filter(None, (str(wrapper_dir), env.get("LD_LIBRARY_PATH")))
        )
    wrapper = wrapper_dir / ("synpwrap.exe" if os.name == "nt" else "synpwrap")
    return tclsh, wrapper, env


def timing_violations(report):
    contents = report.read_text(encoding="utf-8", errors="replace")
    clocks = {}
    for name, frequency, target in re.findall(
        r"(?m)^\s*Clock:\s+(\S+)\s*\|\s*Frequency:\s*(\d+(?:\.\d+)?)\s+MHz"
        r"\s*\|\s*Target:\s*(\d+(?:\.\d+)?)\s+MHz",
        contents,
    ):
        clocks[name] = (float(frequency), float(target))
    for name, expected_mhz in TARGET_MHZ.items():
        # iCEcube2 rounds the clock period to picoseconds before reporting MHz.
        if name not in clocks or abs(clocks[name][1] - expected_mhz) > 0.02:
            raise SystemExit(f"Timing report lacks the {expected_mhz:g} MHz {name} check: {report}")
    violations = [
        f"{name} reached {frequency:g} MHz against {target:g} MHz"
        for name, (frequency, target) in clocks.items() if frequency < target
    ]
    # Each row has a constraint and slack value for each launch/capture
    # edge pair. An untimed pair reports N/A or False path in both columns.
    relationships = {}
    header = re.search(r"Launch Clock[ \t]+Capture Clock[ \t]+Constraint\(R-R\)", contents)
    summary = contents[header.end():] if header else ""
    summary = summary.partition("End of Clock Relationship Summary")[0]
    for row in summary.splitlines():
        fields = re.split(r" {2,}|\t+", row.strip())
        pair = tuple(fields[:2])
        if pair in CLOCK_CROSSINGS:
            relationships[pair] = [
                int(slack) for constraint, slack in zip(fields[2::2], fields[3::2])
                if re.fullmatch(r"-?\d+", constraint) and re.fullmatch(r"-?\d+", slack)
            ]
    for launch, capture in CLOCK_CROSSINGS:
        slacks = relationships.get((launch, capture))
        if not slacks:
            raise SystemExit(f"Timing report lacks a timed {launch} to {capture} crossing: {report}")
        if min(slacks) < 0:
            violations.append(f"{launch} to {capture} has {min(slacks)} ps slack")
    if re.search(r"(?mi)^\s*Path slack\s*:\s*-\s*\d", contents):
        violations.append("the report contains negative path slack")
    return violations


def place_and_route(project_dir, tclsh, env, timing_allow_fail=False):
    implementation = project_dir / "impl"
    edif = implementation / f"{DESIGN}.edf"
    scf = edif.with_suffix(".scf")
    if not edif.is_file() or not edif.stat().st_size:
        raise SystemExit(f"Synplify did not produce {edif}")
    # The upstream SDC also uses a one-cycle exception to constrain clk_gate.
    if not scf.is_file() or not re.search(
        r"(?m)^[ \t]*set_multicycle_path[ \t]+(?:-setup[ \t]+)?[24]\b",
        scf.read_text(encoding="utf-8", errors="replace"),
    ):
        raise SystemExit(f"Synplify did not forward a two- or four-cycle path in {scf}")

    script = project_dir / "place_and_route.tcl"
    script.write_text(f"""source [file join $::env(SBT_DIR) tcl sbt_backend_synpl.tcl]
# The EDIF importer reads the matching .scf alongside the netlist.
run_sbt_backend_auto iCE40UP5K-SG48 {TOP} . impl {{:edifparser -y board.pcf}} {DESIGN}
""", encoding="ascii")

    subprocess.run([tclsh, script.name], cwd=project_dir, env=env, check=True)
    outputs = implementation / "sbt" / "outputs"
    bitmap = outputs / "bitmap" / f"{TOP}_bitmap.bin"
    report = outputs / "timer" / f"{TOP}_timing.rpt"
    for artifact in (bitmap, report):
        if not artifact.is_file() or not artifact.stat().st_size:
            raise SystemExit(f"iCEcube2 did not produce {artifact}")
    violations = timing_violations(report)
    if violations:
        message = f"Post-route timing failed ({', '.join(violations)}). See {report}"
        if not timing_allow_fail:
            raise SystemExit(message)
        print(f"Warning: {message}")
    image = project_dir / f"{DESIGN}.bin"
    shutil.copyfile(bitmap, image)
    print(f"Built {image}\nInspect post-route timing in {report}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usb-id", type=parse_usb_id, required=True, help="USB runtime VID:PID")
    parser.add_argument("--synplify", type=Path, help="standalone Synplify batch executable")
    parser.add_argument("--icecube2", type=Path, help="iCEcube2 installation directory")
    parser.add_argument("--usb-pcf", type=Path, help="verified board pins for the iCEcube2 build")
    parser.add_argument("--timing-allow-fail", action="store_true",
                        help="publish a diagnostic bitstream despite reported timing violations")
    args = parser.parse_args()
    if args.usb_id == (0x1D50, 0x6146):
        parser.error("the CDC runtime image needs an ID distinct from the board's DFU device")
    if args.synplify is not None and not args.synplify.is_file():
        parser.error(f"Synplify executable not found: {args.synplify}")
    if (args.icecube2 is None) != (args.usb_pcf is None):
        parser.error("--icecube2 and --usb-pcf are required together for a bitstream build")
    if args.timing_allow_fail and args.icecube2 is None:
        parser.error("--timing-allow-fail requires --icecube2")
    if args.icecube2 is not None:
        try:
            pcf_text = args.usb_pcf.read_text(encoding="utf-8-sig")
            check_pin_map(pcf_text)
            tclsh, wrapper, env = configure_icecube2(args.icecube2.resolve())
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if args.synplify is None and not wrapper.is_file():
            parser.error(f"Synplify wrapper not found at {wrapper}. Supply --synplify.")

    OUT.mkdir(exist_ok=True)
    project_dir = Path(mkdtemp(prefix="usb-synplify-", dir=OUT))
    if args.icecube2 is not None:
        (project_dir / "board.pcf").write_text(pcf_text, encoding="utf-8")
    for source in [*USB_SOURCES, RTL / "fcapz_version.vh", HERE / "usb_synplify.sdc",
                   ROOT / "third_party" / "usb_cdc" / "timing" / "usb_cdc.sdc"]:
        shutil.copyfile(source, project_dir / source.name)

    vid, pid = args.usb_id
    (project_dir / f"{TOP}.v").write_text(f"""module {TOP} (
    input wire clk, a0,
    output wire d0,
    inout wire usb_dp, usb_dn,
    output wire usb_pullup
);
    soan_papdi_usb_top #(.USB_VID(16'h{vid:04x}), .USB_PID(16'h{pid:04x})) u_board (
        .clk(clk), .a0(a0), .d0(d0),
        .usb_dp(usb_dp), .usb_dn(usb_dn), .usb_pullup(usb_pullup)
    );
endmodule
""", encoding="ascii")

    sources = [source.name for source in USB_SOURCES] + [f"{TOP}.v"]
    project = project_dir / f"{DESIGN}.prj"
    project.write_text(
        "\n".join(f'add_file -verilog -lib work "{name}"' for name in sources) + f"""
add_file -constraint -lib work "usb_synplify.sdc"
impl -add impl -type fpga
set_option -vlog_std v2001
set_option -project_relative_includes 1
set_option -technology SBTiCE40UP
set_option -part iCE40UP5K
set_option -package SG48
set_option -speed_grade {{}}
set_option -top_module "{TOP}"
set_option -frequency auto
set_option -fixgatedclocks 2
set_option -fixgeneratedclocks 0
set_option -createhierarchy 0
set_option -write_apr_constraint 1
project -result_format edif
project -result_file impl/{DESIGN}.edf
project -log_file impl/{DESIGN}.srr
impl -active impl
project -run synthesis -clean
""", encoding="ascii",
    )
    print(f"Prepared {project}", flush=True)
    if args.synplify is not None:
        subprocess.run([str(args.synplify.resolve()), "-batch", project.name],
                       cwd=project_dir, check=True)
    elif args.icecube2 is not None:
        subprocess.run([str(wrapper), "-prj", project.name, "-log", "synpwrap.log"],
                       cwd=project_dir, env=env, check=True)

    if args.icecube2 is not None:
        place_and_route(project_dir, tclsh, env, args.timing_allow_fail)


if __name__ == "__main__":
    main()
