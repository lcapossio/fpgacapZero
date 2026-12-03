# SPDX-License-Identifier: Apache-2.0

"""Yosys, nextpnr-himbaechel and Apicula build for the BRS-100-GW1NR9."""

from __future__ import annotations

import hashlib
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
from importlib.resources import files
from pathlib import Path


EXAMPLE = Path(__file__).resolve().parent
ROOT = EXAMPLE.parents[1]
OUTPUT = ROOT / "build" / EXAMPLE.name
FAMILY = "GW1N-9C"
DEVICE = "GW1NR-LV9QN88PC7/I6"
TOPS = {
    "default": "brs_100_gw1nr9_top",
    "manager": "brs_100_gw1nr9_manager_top",
}


def cached_chipdb_path() -> Path:
    nextpnr_version = subprocess.check_output(
        ["nextpnr-himbaechel", "--version"], stderr=subprocess.STDOUT,
    )
    apicula_db = files("apycula").joinpath(f"{FAMILY}.msgpack.xz")
    fingerprint = hashlib.sha256(nextpnr_version)
    fingerprint.update(apicula_db.read_bytes())
    return OUTPUT / f"chipdb-{FAMILY}-{fingerprint.hexdigest()[:16]}.bin"


def generate_chipdb(nextpnr_source: Path, output: Path) -> None:
    from apycula import chipdb

    generator = nextpnr_source.resolve() / "himbaechel/uarch/gowin/gowin_arch_gen.py"
    if not generator.is_file():
        raise RuntimeError(f"nextpnr Gowin database generator not found: {generator}")
    bbasm = shutil.which("bbasm")
    if bbasm is None:
        raise RuntimeError("bbasm is required to generate the JTAG chip database")

    load_chipdb = chipdb.load_chipdb

    def load_with_jtag(path: Path):
        db = load_chipdb(path)
        # The GW1N-9C JtagIns/JtagOuts map ends at the R1C1 switch matrix.
        # The dedicated pads and pause_dr_o have no logic-fabric routing.
        db.extra_func.setdefault((0, 0), {}).setdefault("jtag", {
            "inputs": {
                "tck_pad_i": "DUMMY_JTAG_TCK_PAD",
                "tms_pad_i": "DUMMY_JTAG_TMS_PAD",
                "tdi_pad_i": "DUMMY_JTAG_TDI_PAD",
                "tdo_er1_i": "C1",
                "tdo_er2_i": "C2",
            },
            "outputs": {
                "tdo_pad_o": "DUMMY_JTAG_TDO_PAD",
                "tck_o": "Q6",
                "tdi_o": "Q5",
                "test_logic_reset_o": "Q3",
                "run_test_idle_er1_o": "Q4",
                "run_test_idle_er2_o": "F0",
                "shift_dr_capture_dr_o": "Q7",
                "pause_dr_o": "DUMMY_JTAG_PAUSE",
                "update_dr_o": "Q2",
                "enable_er1_o": "Q0",
                "enable_er2_o": "Q1",
            },
        })
        return db

    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        bba = Path(tmp) / "chipdb.bba"
        binary = Path(tmp) / output.name
        argv = sys.argv
        try:
            chipdb.load_chipdb = load_with_jtag
            sys.argv = [str(generator), "-d", FAMILY, "-o", str(bba)]
            runpy.run_path(str(generator), run_name="__main__")
        finally:
            chipdb.load_chipdb = load_chipdb
            sys.argv = argv
        subprocess.run([bbasm, "--le", str(bba), str(binary)], check=True)
        binary.replace(output)


def verify_route(route: Path, report: Path) -> None:
    routed = json.loads(route.read_text(encoding="utf-8"))
    module = routed["modules"]["top"]
    taps = [cell for cell in module["cells"].values() if cell["type"] == "GW_JTAG"]
    if len(taps) != 1 or not taps[0]["attributes"].get("NEXTPNR_BEL"):
        raise RuntimeError("nextpnr did not place the native GW_JTAG primitive")
    for port in ("tck_o", "tdi_o", "shift_dr_capture_dr_o", "update_dr_o",
                 "enable_er1_o", "tdo_er1_i"):
        if not taps[0]["connections"].get(port):
            raise RuntimeError(f"nextpnr left GW_JTAG.{port} disconnected")

    clocks = json.loads(report.read_text(encoding="utf-8"))["fmax"]
    for clock, target in (("i_sysclk", 60), ("i_jtagclk", 18)):
        timing = clocks.get(clock)
        if not timing or abs(timing["constraint"] - target) > 0.01:
            raise RuntimeError(f"nextpnr did not time {clock} at {target} MHz")
        if timing["achieved"] < timing["constraint"]:
            raise RuntimeError(f"nextpnr missed the {target} MHz constraint for {clock}")


def build(
    variant: str, bitname: str, nextpnr_source: Path | None, chipdb: Path | None
) -> int:
    for tool in ("yosys", "nextpnr-himbaechel"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} is missing from PATH")
    try:
        import apycula  # noqa: F401
    except ModuleNotFoundError as exc:
        raise RuntimeError("use the OSS CAD Suite Python with Apicula installed") from exc

    output_dir = OUTPUT / variant
    output_dir.mkdir(parents=True, exist_ok=True)
    chipdb = chipdb.resolve() if chipdb else cached_chipdb_path()
    if nextpnr_source:
        generate_chipdb(nextpnr_source, chipdb)
    if not chipdb.is_file():
        raise RuntimeError(f"{chipdb} is missing. Use --nextpnr-source or --chipdb.")

    top = TOPS[variant]
    sources = (EXAMPLE / "sources.txt").read_text(encoding="utf-8").split()
    sources.append((EXAMPLE / f"{top}.v").relative_to(ROOT).as_posix())

    with tempfile.TemporaryDirectory(dir=output_dir) as tmp:
        scratch = Path(tmp)
        synth_json = scratch / "synth.json"
        route_json = scratch / "routed.json"
        timing_json = scratch / "timing.json"
        bitfile = scratch / bitname
        cst = scratch / "pins.cst"
        # nextpnr's CST parser accepts // comments. Reuse the vendor pin table.
        pin_lines = (EXAMPLE / "brs_100_gw1nr9_loc.cst").read_text(encoding="utf-8")
        cst.write_text(
            "".join(line for line in pin_lines.splitlines(keepends=True)
                    if not line.lstrip().startswith("#")),
            encoding="utf-8",
        )
        synth_script = (
            f"read_verilog -sv -Irtl -DFCAPZ_GOWIN_OSS {' '.join(sources)}; "
            f"synth_gowin -top {top} -json {synth_json.relative_to(ROOT).as_posix()}"
        )
        subprocess.run(["yosys", "-Q", "-q", "-p", synth_script], cwd=ROOT, check=True)

        subprocess.run([
            "nextpnr-himbaechel", "--device", DEVICE, "--chipdb", str(chipdb),
            "--vopt", f"family={FAMILY}", "--vopt", f"cst={cst}",
            "--sdc", str(EXAMPLE / "brs_100_gw1nr9_oss_timing.sdc"),
            "--seed", "5" if variant == "manager" else "3",
            "--json", str(synth_json), "--write", str(route_json),
            "--report", str(timing_json),
        ], cwd=ROOT, check=True)
        verify_route(route_json, timing_json)
        subprocess.run([
            sys.executable, __file__, "-d", FAMILY, "--sspi_as_gpio", "--mspi_as_gpio",
            "-o", str(bitfile), str(route_json),
        ], cwd=ROOT, check=True)
        route_json.replace(output_dir / route_json.name)
        timing_json.replace(output_dir / timing_json.name)
        bitfile.replace(output_dir / bitname)

    print(f"[build.py] success: {output_dir / bitname}")
    return 0


if __name__ == "__main__":
    from apycula import gowin_pack

    if gowin_pack.GW1N_9C.get_GW_JTAG_fuses is gowin_pack.Device.get_GW_JTAG_fuses:
        # Both devices use the CFG table's JTAG_ER1/2 fields. Apicula already
        # records the GW1N-9C fuse coordinates in its device database.
        gowin_pack.GW1N_9C.get_GW_JTAG_fuses = gowin_pack.GW1NS_4.get_GW_JTAG_fuses
    gowin_pack.main()
