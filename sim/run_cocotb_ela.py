#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Run shared cocotb ELA core tests against Verilog or VHDL implementations."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from _runner_utils import check_results, relaunch_in_wsl, running_in_wsl

ROOT = Path(__file__).resolve().parent.parent
RTL = ROOT / "rtl"
TB_COCOTB = ROOT / "tb" / "cocotb"
BUILD_ROOT = ROOT / "build" / "cocotb_ela"

VERILOG_SOURCES = [
    RTL / "reset_sync.v",
    RTL / "fcapz_ela.v",
    RTL / "dpram.v",
    RTL / "trig_compare.v",
]

BASE_PARAMETERS = {
    "SAMPLE_W": 8,
    "DEPTH": 16,
    "TRIG_STAGES": 1,
    "STOR_QUAL": 0,
    "NUM_CHANNELS": 1,
    "INPUT_PIPE": 0,
    "DECIM_EN": 0,
    "EXT_TRIG_EN": 0,
    "TIMESTAMP_W": 0,
    "NUM_SEGMENTS": 1,
    "PROBE_MUX_W": 0,
    "STARTUP_ARM": 0,
    "DEFAULT_TRIG_EXT": 0,
    "REL_COMPARE": 0,
    "DUAL_COMPARE": 1,
    "USER1_DATA_EN": 1,
    "RLE_W": 0,
}


@dataclass(frozen=True)
class CocotbTarget:
    name: str
    parameters: dict[str, int] = field(default_factory=dict)
    testcases: tuple[str, ...] = ()
    # Per-target toplevel / test module; None uses --top / --test-module.
    top: str | None = None
    test_module: str | None = None
    # Drives the Python host stack (host/fcapz): --suite host runs these
    # alone and --no-host leaves them out, so CI can run them on host/
    # changes without the rest of the RTL suite.
    drives_host: bool = False

    @property
    def merged_parameters(self) -> dict[str, int]:
        return {**BASE_PARAMETERS, **self.parameters}


CHANNEL_SWITCH_TESTS = (
    "channel_switch_ignores_old_channel_samples",
    "channel_switch_is_not_an_edge",
    "channel_switch_drops_old_prearm_history",
    "channel_switch_rearm_drops_old_credit",
)

SEQUENCER_TESTS = (
    "sequencer_count_target_one",
    "sequencer_final_stage_counts_to_target",
    "sequencer_counts_first_hit_after_holdoff",
    "sequencer_next_stage_ignores_previous_stage_match",
    "sequencer_matches_cycle_reference",
    "sequencer_mode9_never_fires",
)

RLE_TESTS = (
    "rle_registers",
    "rle_entries_expand_to_the_driven_clocks",
    "rle_changing_every_clock_then_holding",
    "rle_trigger_delay_splits_the_run",
    "rle_count_saturates_into_a_new_entry",
    "rle_off_stores_every_clock",
    "rle_counts_burst_on_the_timestamp_lane",
    "rle_clock_limit_ends_the_window",
    "rle_clock_limit_needs_rle",
    "arm_takes_the_settings_written_before_it",
)

# Resets of one clock domain alone, and the first arm after a reset
# (BUG-336); run on both cores.
RESET_DOMAIN_TESTS = (
    "sample_reset_alone_does_not_replay_an_arm",
    "jtag_reset_alone_does_not_replay_an_arm",
    "sample_reset_alone_clears_done",
    "first_arm_uses_the_idle_history",
    "ctrl_arm_and_reset_together_resets_then_arms",
    "ctrl_write_right_after_reset_is_kept",
    "jtag_reset_during_ctrl3_keeps_its_settings",
    "command_in_flight_at_sample_reset_is_dropped",
    "full_reset_between_sample_edges_drops_the_command",
    "sample_reset_between_edges_keeps_a_later_command",
    "no_snapshot_is_sent_during_a_sample_reset",
    "full_reset_drops_the_snapshot_in_flight",
    "jtag_reset_lets_a_crossing_arm_run",
    "handshakes_realign_after_a_full_reset",
    "first_arm_history_has_no_reset_padding",
)

TARGETS: tuple[CocotbTarget, ...] = (
    CocotbTarget(
        "base",
        {"DECIM_EN": 1, "EXT_TRIG_EN": 1},
        (
            "identity_registers",
            "features_registers",
            "register_roundtrip",
            "value_mask_registers_read_back_32_bits",
            "value_capture",
            "burst_active_blocks_user1_data_window",
            "randomized_value_capture",
            "edge_capture",
            "both_mode_fires_on_value_or_change",
            "ctrl_cmd_busy_clears_after_the_arm",
            "overflow_and_reset",
            "oversize_length_is_reported_not_truncated",
            "oversize_length_sum_still_reports_overflow",
            "posttrigger_at_depth_still_completes",
            "decimation_and_external_trigger",
            "decimation_zero_and_every4",
            "external_trigger_disabled",
            "trigger_out_pulse",
            "trigger_out_pulses_once_with_trigger_delay",
            "soft_reset_does_not_stall_decimated_prefill",
            "trigger_delay_startup_and_holdoff",
            "burst_start_register",
            "config_written_after_arm_does_not_reach_armed_capture",
            "arm_takes_the_settings_written_before_it",
            "startup_arm_written_just_before_reset_rearms",
            "rearm_mid_capture_restarts_cleanly",
            "capture_gen_counts_restarts",
            "capture_gen_counts_a_reset_with_the_register_clock_stopped",
            *RESET_DOMAIN_TESTS,
        ),
    ),
    CocotbTarget("timestamp32", {"DECIM_EN": 1, "TIMESTAMP_W": 32},
                 ("timestamp_capture", "timestamp_decimation_gap",
                  "data_offset_moves_the_window")),
    CocotbTarget("timestamp48", {"TIMESTAMP_W": 48}, ("timestamp_48_upper_word",)),
    CocotbTarget("segments4", {"NUM_SEGMENTS": 4},
                 ("segmented_capture", "segmented_windows_are_contiguous",
                  "segment_restart_keeps_the_first_sample",
                  "rearm_mid_capture_restarts_cleanly",
                  "capture_gen_counts_restarts",
                  "capture_gen_counts_a_reset_with_the_register_clock_stopped",
                  "soft_reset_clears_segment_metadata",
                  "sample_reset_alone_does_not_replay_a_release",
                  "release_in_flight_at_sample_reset_is_dropped",
                  "full_reset_between_sample_edges_drops_the_command",
                  "full_reset_drops_the_snapshot_in_flight",
                  "full_reset_drops_a_crossing_release",
                  "release_after_a_sample_reset_is_refused",
                  "jtag_reset_lets_a_crossing_arm_run",
                  "jtag_reset_lets_a_crossing_release_run",
                  "dropped_arm_leaves_a_current_stream_status",
                  "handshakes_realign_after_a_full_reset",
                  "jtag_reset_done_describes_the_buffer",
                  "no_snapshot_is_sent_during_a_sample_reset",
                  "ctrl3_stream_session_is_the_armed_one")),
    CocotbTarget("segments_first_arm_no_reset", {"NUM_SEGMENTS": 2},
                 ("first_segmented_arm_is_reported",)),
    *(
        CocotbTarget(f"startup_arm_few_clocks_{name}", {"STARTUP_ARM": 1, **params},
                     ("boot_capture_needs_few_sample_clocks",))
        for name, params in (
            ("pipe0", {}), ("pipe1", {"INPUT_PIPE": 1}), ("segments2", {"NUM_SEGMENTS": 2}),
        )
    ),
    *(
        CocotbTarget(name, params,
                     ("stream_caps_and_registers", "stream_raw_blocks_are_gapless",
                      "stream_waits_for_release_and_counts_loss",
                      "stream_waits_again_after_many_laps",
                      "stream_release_is_checked",
                      "stream_triggered_windows_keep_coming",
                      "stream_off_keeps_segments_terminal"))
        for name, params in (
            ("stream4", {"NUM_SEGMENTS": 4, "DEPTH": 32, "DECIM_EN": 1}),
            ("stream2_pipe1_ts", {"NUM_SEGMENTS": 2, "DEPTH": 32, "DECIM_EN": 1,
                                  "INPUT_PIPE": 1, "TIMESTAMP_W": 16}),
        )
    ),
    CocotbTarget("rearm_pipe0", {}, ("rearm_mid_capture_restarts_cleanly",)),
    CocotbTarget("both_single_compare_pipe1", {"DUAL_COMPARE": 0, "INPUT_PIPE": 1},
                 ("both_mode_fires_on_value_or_change", "edge_capture", "value_capture")),
    *(
        CocotbTarget(f"rearm_sq_pipe{pipe}", {"STOR_QUAL": 1, "INPUT_PIPE": pipe},
                     ("rearm_mid_capture_restarts_cleanly",))
        for pipe in (0, 1)
    ),
    CocotbTarget("reset_sq_pipe1", {"STOR_QUAL": 1, "INPUT_PIPE": 1, "DEPTH": 128},
                 ("soft_reset_drops_idle_prefill_credit",)),
    CocotbTarget("probe_mux", {"PROBE_MUX_W": 32}, ("probe_mux_slice_selection",)),
    *(
        CocotbTarget(
            f"channel_switch_mux_pipe{pipe}",
            {"PROBE_MUX_W": 32, "INPUT_PIPE": pipe},
            CHANNEL_SWITCH_TESTS,
        )
        for pipe in (0, 1, 2, 3)
    ),
    CocotbTarget("channel_switch_mux_ext", {"PROBE_MUX_W": 32, "EXT_TRIG_EN": 1},
                 CHANNEL_SWITCH_TESTS),
    *(
        CocotbTarget(
            f"channel_switch_chan2_pipe{pipe}",
            {"NUM_CHANNELS": 2, "INPUT_PIPE": pipe},
            CHANNEL_SWITCH_TESTS,
        )
        for pipe in (0, 1)
    ),
    CocotbTarget(
        "input_pipe",
        {"DEPTH": 1024, "DECIM_EN": 1, "EXT_TRIG_EN": 1,
         "TIMESTAMP_W": 32, "NUM_SEGMENTS": 4, "INPUT_PIPE": 1},
        ("input_pipe_captures", "input_pipe_holdoff_late_ext_pulse",
         "segment_restart_keeps_the_first_sample", "rearm_mid_capture_restarts_cleanly"),
    ),
    CocotbTarget("full_depth", {"DEPTH": 8}, ("full_depth_capture",)),
    CocotbTarget("startup_arm_boot", {"STARTUP_ARM": 1},
                 ("boot_startup_arm_holds_status4", "boot_done_survives_a_late_jtag_reset",
                  "boot_done_survives_a_dropped_command",
                  "boot_done_survives_a_dropped_snapshot")),
    # The startup arm of a sequencer build fires from the reset values.
    CocotbTarget("startup_arm_boot_seq2", {"STARTUP_ARM": 1, "TRIG_STAGES": 2},
                 ("boot_done_survives_a_late_jtag_reset",)),
    # Alone in their simulation: they need time 0 without a reset.
    *(
        CocotbTarget(name + suffix, {"STARTUP_ARM": 1, **params},
                     (test,))
        for suffix, test in (("", "boot_capture_without_reset_reads_back"),
                             ("_clk_stops", "boot_capture_outlives_sample_clk"))
        for name, params in (
            ("startup_arm_no_reset", {}),
            ("startup_arm_no_reset_wide64", {"SAMPLE_W": 64, "WIDE_TRIG": 1}),
            ("startup_arm_no_reset_seq2", {"TRIG_STAGES": 2}),
            ("startup_arm_no_reset_pipe1", {"INPUT_PIPE": 1}),
            ("startup_arm_no_reset_pipe2", {"INPUT_PIPE": 2}),
        )
    ),
    *(
        CocotbTarget(name, params, ("power_up_state_is_the_reset_state",))
        for name, params in (
            ("power_up_is_reset", {}),
            ("power_up_is_reset_features",
             {"SAMPLE_W": 40, "WIDE_TRIG": 1, "TRIG_STAGES": 2, "INPUT_PIPE": 2,
              "STARTUP_ARM": 1, "STOR_QUAL": 1, "DECIM_EN": 1, "EXT_TRIG_EN": 1,
              "TIMESTAMP_W": 32, "NUM_SEGMENTS": 2, "DEFAULT_TRIG_EXT": 1}),
            ("power_up_is_reset_ext3",
             {"SAMPLE_W": 64, "TRIG_STAGES": 3, "DUAL_COMPARE": 0, "EXT_TRIG_EN": 1,
              "DEFAULT_TRIG_EXT": 3, "RLE_W": 8}),
            ("power_up_is_reset_ext2_w1",
             {"SAMPLE_W": 1, "TRIG_STAGES": 4, "EXT_TRIG_EN": 1, "DEFAULT_TRIG_EXT": 2}),
        )
    ),
    CocotbTarget("startup_arm_ext_and_no_reset",
                 {"STARTUP_ARM": 1, "EXT_TRIG_EN": 1, "DEFAULT_TRIG_EXT": 2},
                 ("boot_capture_waits_for_the_external_trigger",)),
    CocotbTarget("burst_start_no_reset", {}, ("burst_start_without_reset",)),
    *(
        CocotbTarget(f"reset_flush_pipe{pipe}", {"INPUT_PIPE": pipe},
                     ("first_arm_history_has_no_reset_padding",))
        for pipe in (1, 3)
    ),
    CocotbTarget("decim_anchor", {"DECIM_EN": 1},
                 ("decimated_trigger_anchor", "early_pretrigger_waits_for_fill")),
    *(
        CocotbTarget(
            f"sequencer{stages}" + (f"_pipe{pipe}" if pipe else ""),
            {"TRIG_STAGES": stages, "INPUT_PIPE": pipe},
            SEQUENCER_TESTS,
        )
        for stages in (2, 4)
        for pipe in (0, 1, 2, 3)
    ),
    CocotbTarget("sequencer2_single_compare", {"TRIG_STAGES": 2, "INPUT_PIPE": 1,
                                                "DUAL_COMPARE": 0},
                 ("sequencer_matches_cycle_reference",
                  "value_mask_registers_read_back_32_bits")),
    *(
        CocotbTarget(f"cfg_readback_seq4_sq_ram{ram}",
                     {"TRIG_STAGES": 4, "STOR_QUAL": 1, "READBACK_RAM": ram},
                     ("value_mask_registers_read_back_32_bits",))
        for ram in (0, 1)
    ),
    CocotbTarget("wide48", {"SAMPLE_W": 48, "DEPTH": 8}, ("wide_sample_readback",)),
    CocotbTarget("wide48_seq", {"SAMPLE_W": 48, "DEPTH": 16, "TRIG_STAGES": 2,
                                 "INPUT_PIPE": 1, "REL_COMPARE": 1},
                 ("narrow_comparators_ignore_upper_bits",
                  "value_mask_registers_read_back_32_bits")),
    # 3-, 5- and 7-word samples: the data window divides by a constant that is
    # not a power of two; 1- and 2-word timestamps for the timestamp window.
    CocotbTarget("datawin96", {"SAMPLE_W": 96, "DEPTH": 16, "TIMESTAMP_W": 48},
                 ("data_window_sweep",)),
    CocotbTarget("datawin160", {"SAMPLE_W": 160, "DEPTH": 16, "TIMESTAMP_W": 32},
                 ("data_window_sweep",)),
    CocotbTarget("datawin224", {"SAMPLE_W": 224, "DEPTH": 8}, ("data_window_sweep",)),
    # 256 x 2048: the timestamp window base (0x10100) is past 0xFFFF.
    CocotbTarget("deep_wide_timestamp", {"SAMPLE_W": 256, "DEPTH": 2048, "TIMESTAMP_W": 32},
                 ("deep_timestamp_base_does_not_alias_data",
                  "data_offset_reaches_deep_timestamps")),
    CocotbTarget("wide_trig", {"SAMPLE_W": 48, "DEPTH": 8, "WIDE_TRIG": 1},
                 ("wide_trigger_upper_bit",)),
    CocotbTarget(
        "segmented_ext_rearm",
        {"DEPTH": 1024, "EXT_TRIG_EN": 1, "TIMESTAMP_W": 32, "NUM_SEGMENTS": 4, "INPUT_PIPE": 1},
        ("segmented_single_pulse_stalls", "segmented_rearm_pulses_complete"),
    ),
    CocotbTarget(
        "rolling_prehistory",
        {"EXT_TRIG_EN": 1, "INPUT_PIPE": 1},
        (
            "rolling_prehistory_and_rearm",
            "input_pipe_depth_sets_capture_latency",
            "input_pipe_keeps_the_write_queued_at_arm",
            "config_written_after_arm_does_not_reach_armed_capture",
        ),
    ),
    CocotbTarget(
        "input_pipe2",
        {"EXT_TRIG_EN": 1, "INPUT_PIPE": 2},
        ("input_pipe_depth_sets_capture_latency", "input_pipe_keeps_the_write_queued_at_arm"),
    ),
    CocotbTarget(
        "input_pipe3",
        {"EXT_TRIG_EN": 1, "INPUT_PIPE": 3},
        ("input_pipe_depth_sets_capture_latency", "input_pipe_keeps_the_write_queued_at_arm"),
    ),
    # pipe0 checks the INPUT_PIPE=0 parameter with EXT_TRIG_EN, which the core
    # builds as one probe stage; unpipelined RTL is covered by the
    # EXT_TRIG_EN=0 targets (sequencer2/4, timestamp32, config_min, ...).
    *(
        CocotbTarget(
            f"trigger_align_pipe{pipe}",
            {"STOR_QUAL": 1, "DECIM_EN": 1, "EXT_TRIG_EN": 1, "INPUT_PIPE": pipe},
            ("trigger_marks_the_matched_sample", "input_pipe_depth_sets_capture_latency"),
        )
        for pipe in (0, 1, 2, 3)
    ),
    # Run-length capture: counts on their own lane, on the timestamp lane,
    # through the input pipe, with decimation built in, and with segments.
    CocotbTarget("rle8", {"RLE_W": 8, "DEPTH": 32}, RLE_TESTS + ("rle_prearm_history_is_entries",)),
    CocotbTarget("rle3_pipe1_decim", {"RLE_W": 3, "DEPTH": 32, "INPUT_PIPE": 1, "DECIM_EN": 1},
                 RLE_TESTS),
    CocotbTarget("rle16_ts32_pipe1", {"RLE_W": 16, "DEPTH": 32, "TIMESTAMP_W": 32,
                                      "INPUT_PIPE": 1},
                 RLE_TESTS + ("rle_prearm_history_is_entries",)),
    CocotbTarget("rle4_ts48_seg4", {"RLE_W": 4, "DEPTH": 64, "TIMESTAMP_W": 48,
                                    "NUM_SEGMENTS": 4},
                 ("rle_registers", "rle_segments_start_new_entries",
                  "rle_clock_limit_per_segment",
                  "rle_segment_lengths_need_the_clock_limit")),
    CocotbTarget(
        "config_min",
        {"TRIG_STAGES": 1, "STOR_QUAL": 0, "DECIM_EN": 0, "EXT_TRIG_EN": 0, "DUAL_COMPARE": 0},
        ("config_minimal",),
    ),
    CocotbTarget("config_nouser1", {"USER1_DATA_EN": 0}, ("config_user1_disabled",)),
    CocotbTarget(
        "config_rel",
        {"TRIG_STAGES": 2, "INPUT_PIPE": 1, "REL_COMPARE": 1, "DUAL_COMPARE": 0},
        ("config_rel_compare", "config_rel_compare_modes"),
    ),
    CocotbTarget(
        "config_combo",
        {"TRIG_STAGES": 2, "STOR_QUAL": 1, "INPUT_PIPE": 1,
         "NUM_SEGMENTS": 4, "REL_COMPARE": 1, "DUAL_COMPARE": 1},
        ("config_combo_sq_segments",),
    ),
)

SMOKE_TARGETS = (TARGETS[0],)

# ---- fcapz_ela_tiny ---------------------------------------------------------
# The tiny core takes only these HDL parameters; the tests still read the
# full-core parameter set from ELA_PARAM_*, set to the fcapz_ela build the
# tiny core stands for (every option off, no comparator B).
TINY_HDL_PARAMETERS = (
    "SAMPLE_W", "DEPTH", "STARTUP_ARM", "CLK_HZ", "BAUD_RATE", "RX_TIMEOUT_US",
)
TINY_BASE_PARAMETERS = {"DUAL_COMPARE": 0}

# Shared fcapz_ela tests whose behaviour the tiny core must match exactly.
TINY_SHARED_TESTS = (
    "identity_registers",
    "features_registers",
    "value_capture",
    "burst_active_blocks_user1_data_window",
    "randomized_value_capture",
    "edge_capture",
    "both_mode_fires_on_value_or_change",
    "ctrl_cmd_busy_clears_after_the_arm",
    "overflow_and_reset",
    "oversize_length_is_reported_not_truncated",
    "oversize_length_sum_still_reports_overflow",
    "posttrigger_at_depth_still_completes",
    "burst_start_register",
    "arm_takes_the_settings_written_before_it",
    "startup_arm_written_just_before_reset_rearms",
    "rearm_mid_capture_restarts_cleanly",
    *RESET_DOMAIN_TESTS,
)
TINY_OWN_TESTS = (
    "tiny_identity_and_caps",
    "tiny_unbuilt_registers_read_zero",
    "tiny_config_readback_keeps_used_bits",
    "tiny_window_reads_zero_past_capture",
)
TINY_DIFF_TESTS = (
    "tiny_matches_full_core_at_power_up",
    "tiny_matches_full_core",
    "tiny_matches_full_core_slow_sample",
)

TINY_TARGETS: tuple[CocotbTarget, ...] = (
    CocotbTarget("tiny_base", {}, TINY_SHARED_TESTS + TINY_OWN_TESTS,
                 top="fcapz_ela_tiny"),
    CocotbTarget("tiny_prefill", {"DEPTH": 128}, ("soft_reset_drops_idle_prefill_credit",),
                 top="fcapz_ela_tiny"),
    CocotbTarget("tiny_startup_arm_no_reset", {"STARTUP_ARM": 1},
                 ("boot_capture_without_reset_reads_back",), top="fcapz_ela_tiny"),
    CocotbTarget("tiny_startup_arm_no_reset_clk_stops", {"STARTUP_ARM": 1},
                 ("boot_capture_outlives_sample_clk",), top="fcapz_ela_tiny"),
    CocotbTarget("tiny_startup_arm_few_clocks", {"STARTUP_ARM": 1},
                 ("boot_capture_needs_few_sample_clocks",), top="fcapz_ela_tiny"),
    CocotbTarget("tiny_burst_start_no_reset", {}, ("burst_start_without_reset",),
                 top="fcapz_ela_tiny"),
    CocotbTarget("tiny_power_up_is_reset_w32_sa1", {"SAMPLE_W": 32, "STARTUP_ARM": 1},
                 ("power_up_state_is_the_reset_state",), top="fcapz_ela_tiny"),
    CocotbTarget("tiny_full_depth", {"DEPTH": 8}, ("full_depth_capture",),
                 top="fcapz_ela_tiny"),
    CocotbTarget("tiny_startup_arm_boot", {"STARTUP_ARM": 1},
                 ("boot_startup_arm_holds_status4", "boot_done_survives_a_late_jtag_reset",
                  "boot_done_survives_a_dropped_command",
                  "boot_done_survives_a_dropped_snapshot",
                  "tiny_identity_and_caps",
                  "tiny_sample_reset_startup_arms_from_reset_values"),
                 top="fcapz_ela_tiny"),
    # Alone in their simulation: they read the state before any reset.
    *(
        CocotbTarget(f"tiny_power_up_{name}_sa{sa}", {"STARTUP_ARM": sa}, (test,),
                     top="fcapz_ela_tiny")
        for name, test in (("values", "tiny_power_up_values"),
                           ("is_reset", "power_up_state_is_the_reset_state"))
        for sa in (0, 1)
    ),
    CocotbTarget("tiny_w1_d4", {"SAMPLE_W": 1, "DEPTH": 4},
                 ("identity_registers", "tiny_config_readback_keeps_used_bits",
                  "tiny_window_reads_zero_past_capture"),
                 top="fcapz_ela_tiny"),
    CocotbTarget("tiny_w32", {"SAMPLE_W": 32, "DEPTH": 16},
                 ("identity_registers", "randomized_value_capture",
                  "tiny_config_readback_keeps_used_bits"),
                 top="fcapz_ela_tiny"),
    # Both cores side by side on the same stimulus, compared every clock.
    *(
        CocotbTarget(f"tiny_diff_w{w}_d{d}_sa{sa}", {"SAMPLE_W": w, "DEPTH": d, "STARTUP_ARM": sa},
                     TINY_DIFF_TESTS, top="fcapz_ela_tiny_diff",
                     test_module="ela_tiny_diff_test")
        for w, d, sa in ((8, 16, 0), (4, 8, 1), (32, 32, 0), (1, 4, 0))
    ),
    # The unchanged host (Analyzer + SerialTapTransport) over UART bytes into
    # fcapz_ela_tiny_uart.
    CocotbTarget("tiny_uart_host",
                 {"SAMPLE_W": 8, "DEPTH": 32, "CLK_HZ": 4_000_000, "BAUD_RATE": 1_000_000},
                 ("host_captures_through_tiny_uart",), top="fcapz_ela_tiny_uart",
                 test_module="ela_tiny_uart_host_test", drives_host=True),
)


def parse_parameter(text: str) -> tuple[str, int]:
    if "=" not in text:
        raise argparse.ArgumentTypeError("parameter must be NAME=VALUE")
    name, value = text.split("=", 1)
    try:
        return name, int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer parameter value: {text}") from exc


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdl", choices=("verilog", "vhdl"), default="verilog")
    parser.add_argument("--core", choices=("full", "tiny"), default="full",
                        help="fcapz_ela (full) or fcapz_ela_tiny and its differential test")
    parser.add_argument("--suite", choices=("all", "smoke", "manual", "host"), default="all",
                        help="host: only the targets that drive host/fcapz "
                             "(needs --core tiny --hdl verilog)")
    parser.add_argument("--no-host", action="store_true",
                        help="leave out the targets that drive host/fcapz")
    parser.add_argument("--sim", default=None)
    parser.add_argument("--runner", choices=("auto", "native", "wsl"), default="auto")
    parser.add_argument("--top", default=None,
                        help="toplevel (default: fcapz_ela, or fcapz_ela_tiny with --core tiny)")
    parser.add_argument("--test-module", default="ela_core_test")
    parser.add_argument("--testcase", action="append", default=[])
    parser.add_argument("--vhdl-source", action="append", type=Path, default=[])
    parser.add_argument("--parameter", action="append", type=parse_parameter, default=[])
    parser.add_argument("--waves", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--clean", action="store_true")
    return parser.parse_args()


def resolve_sources(args: argparse.Namespace) -> tuple[list[Path], list[Path]]:
    if args.hdl == "verilog":
        if args.core == "tiny":
            return VERILOG_SOURCES + [
                RTL / "fcapz_ela_tiny.v",
                TB_COCOTB / "fcapz_ela_tiny_diff.v",
                RTL / "jtag_reg_iface.v",
                RTL / "fcapz_tap_bridge.v",
                RTL / "fcapz_uart_tap.v",
                RTL / "fcapz_ela_tiny_uart.v",
            ], []
        return VERILOG_SOURCES, []

    vhdl_sources = args.vhdl_source
    if not vhdl_sources:
        core_file = "fcapz_ela_tiny.vhd" if args.core == "tiny" else "fcapz_ela.vhd"
        default_sources = [
            RTL / "vhdl" / "pkg" / "fcapz_pkg.vhd",
            RTL / "vhdl" / "pkg" / "fcapz_util_pkg.vhd",
            RTL / "vhdl" / "core" / "fcapz_dpram.vhd",
            RTL / "vhdl" / "core" / core_file,
        ]
        if all(source.exists() for source in default_sources):
            vhdl_sources = default_sources
        else:
            raise SystemExit(
                "No complete VHDL ELA source set was found. Pass --vhdl-source for "
                "each VHDL file needed to run the same cocotb tests against VHDL."
            )
    return [], vhdl_sources


def selected_targets(args: argparse.Namespace) -> tuple[CocotbTarget, ...]:
    overrides = dict(args.parameter)
    if args.suite == "manual":
        return (
            CocotbTarget(
                "manual",
                overrides,
                tuple(args.testcase) if args.testcase else ("identity_registers", "value_capture"),
            ),
        )
    if args.parameter or args.testcase:
        raise SystemExit("--parameter and --testcase are only supported with --suite manual")
    if args.suite == "host":
        if args.no_host:
            raise SystemExit("--suite host and --no-host select nothing together")
        if args.core != "tiny" or args.hdl != "verilog":
            raise SystemExit("--suite host needs --core tiny --hdl verilog")
        return tuple(t for t in TINY_TARGETS if t.drives_host)
    if args.core == "tiny":
        targets = TINY_TARGETS
        if args.hdl == "vhdl":
            # The differential harness reads fcapz_ela internals by Verilog
            # hierarchy, and the UART wrapper exists in Verilog only: the VHDL
            # core runs the shared and tiny-only tests.
            targets = tuple(t for t in targets if t.top == "fcapz_ela_tiny")
        targets = targets if args.suite == "all" else targets[:1]
    else:
        targets = TARGETS if args.suite == "all" else SMOKE_TARGETS
    if args.no_host:
        targets = tuple(t for t in targets if not t.drives_host)
    if not targets:
        raise SystemExit("no cocotb targets left to run")
    return targets


def merge_coverage(build_dir: Path, targets: tuple[CocotbTarget, ...]) -> Path:
    merged: dict[str, int] = {}
    total_bins = 0
    for target in targets:
        coverage_path = build_dir / target.name / "functional_coverage.json"
        if not coverage_path.exists():
            continue
        payload = json.loads(coverage_path.read_text())
        for name, count in payload["bins"].items():
            merged[name] = merged.get(name, 0) + int(count)
        total_bins = max(total_bins, int(payload["total_bins"]))

    covered = sum(1 for count in merged.values() if count)
    out = build_dir / "functional_coverage_merged.json"
    out.write_text(
        json.dumps(
            {
                "covered_bins": covered,
                "total_bins": total_bins,
                "percent": round((covered / total_bins) * 100.0, 2) if total_bins else 0.0,
                "bins": merged,
            },
            indent=2,
        )
        + "\n"
    )
    return out


def cocotb_test_filter(testcases: tuple[str, ...]) -> str:
    return "|".join(rf".*\.{re.escape(case)}$" for case in testcases)


def main() -> None:
    args = parse_args()
    if os.name == "nt" and not running_in_wsl() and args.runner in ("auto", "wsl"):
        raise SystemExit(relaunch_in_wsl(ROOT, sys.argv))

    try:
        from cocotb_tools.runner import get_runner
    except ModuleNotFoundError:
        try:
            from cocotb.runner import get_runner
        except ModuleNotFoundError as exc:
            raise SystemExit("cocotb is not installed in this Python environment") from exc

    sim = args.sim or ("icarus" if args.hdl == "verilog" else "ghdl")
    verilog_sources, vhdl_sources = resolve_sources(args)
    targets = selected_targets(args)
    core_tag = "" if args.core == "full" else f"_{args.core}"
    build_dir = BUILD_ROOT / f"{args.hdl}_{sim}_{args.suite}{core_tag}"
    runner = get_runner(sim)
    if str(TB_COCOTB) not in sys.path:
        sys.path.insert(0, str(TB_COCOTB))

    for target in targets:
        target_dir = build_dir / target.name
        results_xml = target_dir / "results.xml"
        coverage_json = target_dir / "functional_coverage.json"
        parameters = target.merged_parameters
        top = target.top or args.top or ("fcapz_ela_tiny" if args.core == "tiny" else "fcapz_ela")
        test_module = target.test_module or args.test_module
        hdl_parameters = parameters
        if args.core == "tiny":
            parameters = {**BASE_PARAMETERS, **TINY_BASE_PARAMETERS, **target.parameters}
            hdl_parameters = {k: v for k, v in parameters.items() if k in TINY_HDL_PARAMETERS}

        runner.build(
            sources=verilog_sources if args.hdl == "verilog" else vhdl_sources,
            includes=[RTL],
            parameters=hdl_parameters,
            hdl_toplevel=top,
            build_dir=target_dir,
            clean=args.clean,
            always=True,
            waves=args.waves,
            verbose=args.verbose,
            timescale=("1ns", "1ps"),
            build_args=["-Wall"] if args.hdl == "verilog" else ["--std=08"],
        )
        runner.test(
            test_module=test_module,
            hdl_toplevel=top,
            hdl_toplevel_lang=args.hdl,
            test_filter=cocotb_test_filter(target.testcases),
            build_dir=target_dir,
            test_dir=target_dir if args.hdl == "vhdl" else TB_COCOTB,
            results_xml=results_xml,
            test_args=["--std=08"] if args.hdl == "vhdl" else [],
            waves=args.waves,
            verbose=args.verbose,
            extra_env={
                "COCOTB_RESOLVE_X": "ZEROS",
                "ELA_COCOTB_COVERAGE_JSON": str(coverage_json),
                "ELA_COCOTB_RUN": target.name,
                "ELA_CORE": args.core,
                **{f"ELA_PARAM_{name}": str(value) for name, value in parameters.items()},
            },
        )
        check_results(results_xml, target.testcases)

    merged = merge_coverage(build_dir, targets)
    print(f"cocotb ELA {args.hdl} suite complete: {build_dir.relative_to(ROOT)}")
    print(f"Merged functional coverage: {merged.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
