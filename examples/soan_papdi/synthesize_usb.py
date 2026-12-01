#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Prepare a Synplify Pro project with the upstream USB timing constraints."""

import argparse
import shutil
import subprocess
from pathlib import Path
from tempfile import mkdtemp

from build import HERE, OUT, ROOT, RTL, USB_SOURCES, parse_usb_id

TOP = "soan_papdi_usb_synplify_top"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usb-id", type=parse_usb_id, required=True, help="USB runtime VID:PID")
    parser.add_argument("--synplify", type=Path, help="run the project with this Synplify executable")
    args = parser.parse_args()
    if args.usb_id == (0x1D50, 0x6146):
        parser.error("the CDC runtime image needs an ID distinct from the board's DFU device")
    if args.synplify is not None and not args.synplify.is_file():
        parser.error(f"Synplify executable not found: {args.synplify}")

    OUT.mkdir(exist_ok=True)
    project_dir = Path(mkdtemp(prefix="usb-synplify-", dir=OUT))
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
    project = project_dir / "soan_papdi_usb.prj"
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
project -result_file impl/soan_papdi_usb.edf
project -log_file impl/soan_papdi_usb.srr
impl -active impl
project -run synthesis -clean
""", encoding="ascii",
    )
    print(f"Prepared {project}", flush=True)
    if args.synplify is not None:
        subprocess.run([str(args.synplify.resolve()), "-batch", project.name],
                       cwd=project_dir, check=True)


if __name__ == "__main__":
    main()
