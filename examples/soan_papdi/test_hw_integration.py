# SPDX-License-Identifier: Apache-2.0

"""Serial smoke test for a Soan Papdi already running the demo bitstream."""

import json
import os
from pathlib import Path

import pytest

from fcapz import cli

pytestmark = pytest.mark.hw
PORT = os.environ.get("FPGACAP_SOAN_PAPDI_PORT")
PROBES = Path(__file__).with_name("soan_papdi.prob")


@pytest.mark.skipif(not PORT or os.environ.get("FPGACAP_SKIP_HW") == "1",
                    reason="requires a programmed Soan Papdi and FPGACAP_SOAN_PAPDI_PORT")
def test_soan_papdi_serial(tmp_path, capsys):
    def run(*args):
        status = cli.main(["--backend", "serial", "--serial-port", PORT,
                           "--baud", "115200", "--no-broker", *args])
        output = capsys.readouterr()
        assert status == 0, output.err
        return output.out.strip()

    cores = json.loads(run("discover", "--chains", "1", "--no-bridges"))
    assert {(core["type"], core["instance"]) for core in cores} == {
        ("manager", None), ("ela", 0), ("eio", 1),
    }
    eio = ("--chain", "1", "--instance", "1")
    try:
        run("eio-write", *eio, "0x3")
        assert int(run("eio-read", *eio), 16) & 0x6 == 0x6
        run("eio-write", *eio, "0x1")
        assert int(run("eio-read", *eio), 16) & 0x6 == 0x2

        capture = tmp_path / "soan_papdi.json"
        run("--chain", "1", "--ela-instance", "0", "capture",
            "--trigger-mask", "0x1f", "--trigger-value", "0x1f",
            "--pretrigger", "8", "--posttrigger", "16",
            "--probe-file", str(PROBES), "--out", str(capture))
        samples = json.loads(capture.read_text(encoding="utf-8"))["samples"]
        assert [sample["value"] & 0xDF for sample in samples] == [
            0x40 | (value % 32) for value in range(23, 48)
        ]
    finally:
        run("eio-write", *eio, "0x0")
