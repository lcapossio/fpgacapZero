// SPDX-License-Identifier: Apache-2.0

// Observe the test pattern and a running counter in the system clock domain.
mister_fcapz_ela u_fcapz (
    .sample_clk(clk_sys),
    .reset(RESET),
    .probes({VGA_DE, VSync, HSync, ce_pix, act_cnt[11:0]})
);
