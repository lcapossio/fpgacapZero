# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""The deep ELA integration templates build from core.json's sources alone.

Each template in examples/ela_deep wires an existing register-bus front end
to fcapz_ela_deep.  They elaborate here from the manifest's files (plus the
vendor primitive's simulation stub), and the AXI-Lite one is simulated: a CPU
must reach both the ELA's registers and the recorder's page at 0x7F00.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "examples" / "ela_deep"

# Template -> simulation stub for its vendor primitive (None: in the manifest).
TOPS = {
    "ela_deep_jtag_top": ROOT / "sim" / "bscane2_stub.v",
    "ela_deep_ecp5_top": ROOT / "sim" / "jtagg_stub.v",
    "ela_deep_gowin_top": None,
    "ela_deep_axil_top": None,
}

# AXI-Lite reads of the ELA VERSION, COMPARE_CAPS and the recorder VERSION,
# and one register write.  Prints one line per access for the test to parse.
AXIL_TB = r"""
`timescale 1ns/1ps
module tb;
    reg clk = 1'b0;
    always #5 clk = ~clk;
    reg rst = 1'b1;

    reg  [15:0] awaddr = 16'd0, araddr = 16'd0;
    reg  [31:0] wdata = 32'd0;
    reg         awvalid = 1'b0, wvalid = 1'b0, arvalid = 1'b0;
    wire        awready, wready, bvalid, arready, rvalid;
    wire [1:0]  bresp, rresp;
    wire [31:0] rdata;

    ela_deep_axil_top #(.SAMPLE_W(16), .AXI_DATA_W(32)) dut (
        .sample_clk(clk), .sample_rst(rst), .probe_in(16'h1234),
        .trigger_out(), .armed_out(),
        .s_axi_aclk(clk), .s_axi_arst(rst),
        .s_axi_awaddr(awaddr), .s_axi_awvalid(awvalid), .s_axi_awready(awready),
        .s_axi_wdata(wdata), .s_axi_wstrb(4'hF),
        .s_axi_wvalid(wvalid), .s_axi_wready(wready),
        .s_axi_bresp(bresp), .s_axi_bvalid(bvalid), .s_axi_bready(1'b1),
        .s_axi_araddr(araddr), .s_axi_arvalid(arvalid), .s_axi_arready(arready),
        .s_axi_rdata(rdata), .s_axi_rresp(rresp), .s_axi_rvalid(rvalid),
        .s_axi_rready(1'b1),
        .axi_clk(clk), .axi_rst(rst),
        .m_axi_awid(), .m_axi_awaddr(), .m_axi_awlen(), .m_axi_awsize(),
        .m_axi_awburst(), .m_axi_awlock(), .m_axi_awcache(), .m_axi_awprot(),
        .m_axi_awqos(), .m_axi_awvalid(), .m_axi_awready(1'b1),
        .m_axi_wdata(), .m_axi_wstrb(), .m_axi_wlast(), .m_axi_wvalid(),
        .m_axi_wready(1'b1),
        .m_axi_bid(4'd0), .m_axi_bresp(2'd0), .m_axi_bvalid(1'b0),
        .m_axi_bready()
    );

    integer n;

    task rd(input [15:0] a);
        begin
            @(negedge clk); araddr = a; arvalid = 1'b1;
            n = 0;
            while (!arready && n < 100) begin @(negedge clk); n = n + 1; end
            @(negedge clk); arvalid = 1'b0;
            n = 0;
            while (!rvalid && n < 100) begin @(negedge clk); n = n + 1; end
            $display("RD %04h %08h %0d", a, rdata, rresp);
        end
    endtask

    task wr(input [15:0] a, input [31:0] d);
        begin
            @(negedge clk); awaddr = a; wdata = d; awvalid = 1'b1; wvalid = 1'b1;
            n = 0;
            while (!(awready && wready) && n < 100) begin @(negedge clk); n = n + 1; end
            @(negedge clk); awvalid = 1'b0; wvalid = 1'b0;
            n = 0;
            while (!bvalid && n < 100) begin @(negedge clk); n = n + 1; end
            $display("WR %04h %0d", a, bresp);
        end
    endtask

    initial begin
        repeat (20) @(posedge clk);
        rst = 1'b0;
        repeat (40) @(posedge clk);
        rd(16'h0000);
        rd(16'h00E0);
        rd(16'h7F00);
        wr(16'h7F18, 32'h0000_1000);
        rd(16'h7F18);
        $finish;
    end
endmodule
"""


@unittest.skipUnless(shutil.which("iverilog"), "iverilog not on PATH")
class ElaDeepTemplateTests(unittest.TestCase):
    def setUp(self):
        manifest = json.loads((ROOT / "core.json").read_text(encoding="utf-8"))
        self._tmp = tempfile.TemporaryDirectory(prefix="ela-deep-tpl-")
        self.tmpdir = Path(self._tmp.name)
        # Stage only the manifest's files, so a template cannot pick up a
        # module or header that core.json leaves out.
        staged = self.tmpdir / "src"
        for rel in manifest["files"]:
            dest = staged / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, dest)
        self.include_args = [
            arg
            for d in sorted({str((staged / rel).parent) for rel in manifest["files"]})
            for arg in ("-I", d)
        ]
        self.verilog = [str(staged / rel) for rel in manifest["files"] if rel.endswith(".v")]

    def tearDown(self):
        self._tmp.cleanup()

    def _compile(self, top: str, extra: list[str], out: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["iverilog", "-g2012", "-s", top, "-o", str(out)]
            + self.include_args + extra + self.verilog,
            capture_output=True, text=True,
        )

    def test_every_template_is_tested(self):
        found = sorted(p.stem for p in TEMPLATES.glob("*.v"))
        self.assertEqual(found, sorted(TOPS))

    def test_templates_elaborate_from_manifest_sources(self):
        for top, stub in TOPS.items():
            with self.subTest(top=top):
                extra = ([str(stub)] if stub else []) + [str(TEMPLATES / f"{top}.v")]
                result = self._compile(top, extra, self.tmpdir / f"{top}.vvp")
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("vvp"), "vvp not on PATH")
    def test_axil_template_reaches_ela_and_recorder_registers(self):
        tb = self.tmpdir / "tb_axil.v"
        tb.write_text(AXIL_TB, encoding="utf-8")
        vvp = self.tmpdir / "tb_axil.vvp"
        result = self._compile("tb", [str(TEMPLATES / "ela_deep_axil_top.v"), str(tb)], vvp)
        self.assertEqual(result.returncode, 0, result.stderr)
        run = subprocess.run(["vvp", "-n", str(vvp)], capture_output=True, text=True,
                             timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        reads = {}
        writes = {}
        for line in run.stdout.splitlines():
            parts = line.split()
            if parts[:1] == ["RD"]:
                reads[int(parts[1], 16)] = (int(parts[2], 16), int(parts[3]))
            elif parts[:1] == ["WR"]:
                writes[int(parts[1], 16)] = int(parts[2])
        self.assertEqual(len(reads), 4, run.stdout)
        # Every access answers OKAY: REJECT_DATA_READS=1 would refuse 0x7F00.
        self.assertTrue(all(resp == 0 for _, resp in reads.values()), run.stdout)
        self.assertEqual(writes, {0x7F18: 0}, run.stdout)
        self.assertEqual(reads[0x0000][0] & 0xFFFF, 0x4C41, "ELA VERSION is not 'LA'")
        self.assertTrue(reads[0x00E0][0] & (1 << 24), "COMPARE_CAPS bit 24 (deep) clear")
        self.assertEqual(reads[0x7F00][0] & 0xFFFF, 0x4443, "recorder VERSION is not 'DC'")
        self.assertEqual(reads[0x7F18][0], 0x0000_1000, "recorder register write lost")


if __name__ == "__main__":
    unittest.main()
