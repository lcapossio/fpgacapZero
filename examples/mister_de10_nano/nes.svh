// SPDX-License-Identifier: Apache-2.0

// Keep the analyzer running across emulation resets to observe their effects.
mister_fcapz_ela u_fcapz (
    .sample_clk(clk),
    .reset(RESET | ~clock_locked),
    .probes({reset_nes, joypad2_data, joypad1_data, joypad_clock, joypad_out})
);
