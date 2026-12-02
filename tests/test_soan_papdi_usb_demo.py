# SPDX-License-Identifier: Apache-2.0

import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "examples" / "soan_papdi" / "build.py"


@pytest.mark.skipif(not (shutil.which("iverilog") and shutil.which("vvp")),
                    reason="requires Icarus Verilog")
def test_soan_papdi_usb_session_and_line_coding(tmp_path):
    sources = runpy.run_path(str(BUILD))["USB_SOURCES"]
    simulation = tmp_path / "soan_papdi_usb.vvp"
    subprocess.run([
        "iverilog", "-g2012", "-s", "soan_papdi_usb_link",
        "-I", str(ROOT / "rtl"), "-I", str(ROOT / "third_party" / "usb_cdc" / "sim"),
        "-o", str(simulation), str(ROOT / "tb" / "soan_papdi_usb_link.sv"),
        *map(str, sources),
    ], check=True, timeout=30)
    result = subprocess.run(["vvp", str(simulation)], check=True, timeout=60,
                            capture_output=True, text=True)
    assert "Soan Papdi CDC session and line coding passed" in result.stdout


@pytest.mark.parametrize("failure", ["nextpnr-ice40", "icepack", None])
def test_usb_build_only_publishes_successful_pack(tmp_path, monkeypatch, failure):
    main = runpy.run_path(str(BUILD))["main"]
    env = main.__globals__
    out = tmp_path / "out"
    image = out / "usb" / "soan_papdi_usb.bin"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"old bitstream")
    pcf = tmp_path / "board.pcf"
    pcf.write_text("set_io clk 35\n", encoding="ascii")
    monkeypatch.setitem(env, "ROOT", tmp_path)
    monkeypatch.setitem(env, "OUT", out)
    monkeypatch.setitem(env, "USB_SOURCES", [tmp_path / "soan_papdi_usb_top.v"])
    monkeypatch.setitem(env, "find_tool", lambda name: name)
    monkeypatch.setattr(sys, "argv", ["build.py", "--usb-pcf", str(pcf), "--usb-id", "1209:0001"])

    def run_tool(args, *, cwd, check):
        assert not image.exists()
        tool = args[0]
        if tool == "nextpnr-ice40":
            (cwd / args[args.index("-l") + 1]).write_text("route report", encoding="ascii")
        if tool == "icepack":
            (cwd / args[-1]).write_bytes(b"packed data")
        if tool == failure:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "run", run_tool)
    if failure is None:
        main()
        assert image.read_bytes() == b"packed data"
    else:
        with pytest.raises(subprocess.CalledProcessError):
            main()
        assert not image.exists()
    assert (image.parent / "nextpnr.log").read_text(encoding="ascii") == "route report"
    assert not list(image.parent.glob("build-*"))


@pytest.mark.parametrize("frequency,crossing,allow_failure,expected_error", [
    ("51.15", "20830     300", False, None),
    ("23.98", "20830     300", True, None),
    ("23.98", "20830     300", False, "Post-route timing failed"),
    ("N/A", "20830     300", True, "Timing report lacks the 48 MHz"),
    ("51.15", "False path     False path", True, "lacks a timed clk_app to clk_usb crossing"),
    ("51.15", "20830     -300", False, "clk_app to clk_usb has -300 ps slack"),
])
def test_icecube2_bitstream_publication(tmp_path, monkeypatch, frequency, crossing,
                                      allow_failure, expected_error):
    monkeypatch.syspath_prepend(str(BUILD.parent))
    flow = runpy.run_path(str(BUILD.with_name("synthesize_usb.py")))
    top = flow["TOP"]
    design = flow["DESIGN"]
    implementation = tmp_path / "impl"
    outputs = implementation / "sbt" / "outputs"
    bitmap = outputs / "bitmap" / f"{top}_bitmap.bin"
    report = outputs / "timer" / f"{top}_timing.rpt"
    bitmap.parent.mkdir(parents=True)
    report.parent.mkdir()
    bitmap.write_bytes(b"routed bitstream")
    (implementation / f"{design}.edf").write_text("netlist", encoding="ascii")
    (implementation / f"{design}.scf").write_text(
        "set_multicycle_path 4 -setup -from [get_cells {endpoint_q}]\n", encoding="ascii",
    )
    report.write_text(
        "Clock: clk_app | Frequency: 80.84 MHz | Target: 12.00 MHz |\n"
        f"Clock: clk_usb | Frequency: {frequency} MHz | Target: 48.01 MHz |\n"
        "Clock: clk_tap | Frequency: 16.82 MHz | Target: 6.00 MHz |\n"
        "Launch Clock   Capture Clock   Constraint(R-R)   Slack(R-R)\n"
        f"clk_app      clk_usb      {crossing}\n"
        "clk_usb      clk_app      20830       300\n"
        "clk_app      clk_tap      83330       1200\n"
        "clk_tap      clk_app      83330       1000\n"
        "End of Clock Relationship Summary\n",
        encoding="ascii",
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    image = tmp_path / f"{design}.bin"
    if expected_error:
        with pytest.raises(SystemExit, match=expected_error):
            flow["place_and_route"](tmp_path, "tclsh", {}, allow_failure)
        assert not image.exists()
    else:
        flow["place_and_route"](tmp_path, "tclsh", {}, allow_failure)
        assert image.read_bytes() == bitmap.read_bytes()
