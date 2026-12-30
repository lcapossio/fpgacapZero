# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""New parameters and ports of ``fcapz_ela`` come after the released ones.

A design can instantiate the core by position, and one inserted in the middle
gives every later connection another meaning, a positional BUILD_ID included.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The v0.5.2 order plus BUILD_ID.  Append new names to NEW_*, never here.
PARAMS = """
SAMPLE_W DEPTH TRIG_STAGES STOR_QUAL NUM_CHANNELS INPUT_PIPE DECIM_EN EXT_TRIG_EN
TIMESTAMP_W NUM_SEGMENTS PROBE_MUX_W STARTUP_ARM DEFAULT_TRIG_EXT REL_COMPARE
DUAL_COMPARE USER1_DATA_EN RLE_W WIDE_TRIG READBACK_RAM BUILD_ID
""".split()
PORTS = """
sample_clk sample_rst probe_in trigger_in trigger_out armed_out jtag_clk jtag_rst
jtag_wr_en jtag_rd_en jtag_addr jtag_wdata jtag_rdata burst_rd_active burst_rd_addr
burst_rd_data burst_rd_ts_data burst_start burst_timestamp burst_start_ptr
""".split()
VHDL_PORTS = """
sample_clk sample_rst probe_in trigger_in trigger_out armed_out jtag_clk jtag_rst
jtag_wr_en jtag_rd_en jtag_addr jtag_wdata jtag_rdata burst_rd_addr burst_rd_active
burst_rd_data burst_rd_ts_data burst_start burst_timestamp burst_start_ptr
""".split()
NEW_PARAMS = ["SEAM_RD_PIPE", "SPLIT_DATA_PORT"]
NEW_PORTS = ["data_rd_en", "data_addr", "data_rdata", "done_out"]
# The deep capture hooks (fcapz_ela_deep) exist only in the Verilog core.
VERILOG_PARAMS = ["EXT_ARM_EN"]
VERILOG_PORTS = ["ext_snapshot", "ext_stage", "ext_arm", "tap_sample", "tap_trigger"]


def test_verilog_order() -> None:
    text = re.sub(r"//.*", "", (ROOT / "rtl/fcapz_ela.v").read_text(encoding="utf-8"))
    head = text[text.index("module fcapz_ela") :]
    head = head[: head.index(");")]
    assert (re.findall(r"\bparameter\s+(?:\w+\s+)*?(\w+)\s*=", head)
            == PARAMS + NEW_PARAMS + VERILOG_PARAMS)
    ports = re.findall(r"^\s*(?:input|output)\b.*?(\w+)\s*,?\s*$", head, re.M)
    assert ports == PORTS + NEW_PORTS + VERILOG_PORTS


def test_vhdl_order() -> None:
    text = re.sub(r"--.*", "", (ROOT / "rtl/vhdl/core/fcapz_ela.vhd").read_text(encoding="utf-8"))
    head = text[text.index("entity fcapz_ela is") : text.index("end entity fcapz_ela;")]
    generics, ports = re.split(r"\bport\s*\(", head)
    names = r"^\s*(\w+)\s*:"
    assert re.findall(names, generics, re.M) == PARAMS + NEW_PARAMS
    assert re.findall(names, ports, re.M) == VHDL_PORTS + NEW_PORTS
