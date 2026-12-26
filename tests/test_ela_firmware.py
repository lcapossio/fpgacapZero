# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-compiled checks for the bare-metal ELA register interface."""

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path

import pytest


def test_separate_sample_aperture_and_reserved_lock_token(tmp_path: Path) -> None:
    cc = shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        pytest.skip("a host C compiler is required")
    driver = Path(__file__).resolve().parents[1] / "examples/common/fcapz_fw"
    hook = tmp_path / "hook.h"
    hook.write_text("#include <stdint.h>\nuint32_t test_read(uintptr_t addr);\n", encoding="utf-8")
    source = tmp_path / "readback.c"
    source.write_text(
        """
#include <assert.h>
#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"

static uint32_t reads_left;
static uint32_t moved;      // the selector another client writes, 0: it arms
static uint32_t moved_to;
static uint32_t arms_seen;  // what an ARM adds to CAPTURE_GEN
static uint32_t seg_len[4]; // CAPTURE_LEN of each segment; all 0: one for all
static uint32_t controls[FCAPZ_REG_APERTURE_END / 4u];
static uint32_t samples[FCAPZ_REG_APERTURE_END / 4u];

// Arm the core again, or move a selector, after a number of register reads.
uint32_t test_read(uintptr_t addr)
{
    if (controls[FCAPZ_ADDR_CTRL / 4u] != 0u) {
        controls[FCAPZ_ADDR_CTRL / 4u] = 0;
        controls[FCAPZ_ADDR_CAPTURE_GEN / 4u] =
            (controls[FCAPZ_ADDR_CAPTURE_GEN / 4u] + arms_seen) & 0xffffu;
    }
    if (reads_left != 0u && --reads_left == 0u) {
        if (moved != 0u) {
            controls[moved / 4u] = moved_to;
        } else {
            controls[FCAPZ_ADDR_CAPTURE_GEN / 4u]++;
            controls[FCAPZ_ADDR_DATA_OFFSET / 4u] = 0;
        }
    }
    if (addr == (uintptr_t)&controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] && seg_len[0] != 0u) {
        return seg_len[controls[FCAPZ_ADDR_SEG_SEL / 4u]];
    }
    return *(volatile uint32_t *)addr;
}

int main(void)
{
    uintptr_t control_base = (uintptr_t)controls;
    uintptr_t sample_base = (uintptr_t)samples;
    static uint32_t result[0x4000];
    uint32_t gen;
    controls[FCAPZ_ADDR_DEPTH / 4u] = 16;
    controls[FCAPZ_ADDR_SAMPLE_W / 4u] = 8;
    controls[FCAPZ_ADDR_COMPARE_CAPS / 4u] =
        FCAPZ_COMPARE_CAPS_SEAM_LOCK | FCAPZ_COMPARE_CAPS_DATA_OFFSET;
    controls[FCAPZ_ADDR_LOCK_CAPS / 4u] = FCAPZ_LOCK_CAPS_MAGIC;
    controls[FCAPZ_ADDR_DATA_OFFSET / 4u] = 2;
    controls[FCAPZ_ADDR_DATA_BASE / 4u] = 0x56;
    controls[FCAPZ_ADDR_DATA_BASE / 4u + 1u] = 0x78;
    samples[FCAPZ_ADDR_DATA_BASE / 4u] = 0x112;
    samples[FCAPZ_ADDR_DATA_BASE / 4u + 1u] = 0x234;
    // Without CAPTURE_GEN: only a finished capture too.
    assert(fcapz_ela_arm(control_base, &gen) == 0 && gen == FCAPZ_ELA_NO_GEN);
    assert(fcapz_ela_read_samples_from(control_base, sample_base, gen, result, 2, 0xff) == -1);
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_DONE;
    assert(fcapz_ela_read_samples_from(control_base, sample_base, gen, result, 2, 0xff) == 0);
    assert(result[0] == 0x12 && result[1] == 0x34);
    // Not put back: a client still reading its page must find that it moved.
    assert(controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 0);
    controls[FCAPZ_ADDR_DATA_OFFSET / 4u] = 2;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == 0);
    assert(result[0] == 0x56 && result[1] == 0x78);

    // No more than was captured, unless CAPTURE_LEN is implausible (0, as
    // above, or past the depth): then the depth is the limit.
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 1;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(fcapz_ela_read_samples(control_base, gen, result, 1, 0xff) == 0);
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 17;
    assert(fcapz_ela_read_samples(control_base, gen, result, 16, 0xff) == 0);
    assert(fcapz_ela_read_samples(control_base, gen, result, 17, 0xff) == -1);
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 2;
    // An arm during the read shows only in what it moves: DONE, the length,
    // where the segment starts.
    moved = FCAPZ_ADDR_STATUS;
    moved_to = 0;
    reads_left = 9;  // during the sample reads
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(reads_left == 0);
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_DONE;
    moved = FCAPZ_ADDR_CAPTURE_LEN;
    moved_to = 1;
    reads_left = 9;
    assert(fcapz_ela_read_samples(control_base, gen, result, 1, 0xff) == -1);
    assert(reads_left == 0);
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 2;
    moved = FCAPZ_ADDR_SEG_START;
    moved_to = 5;
    reads_left = 9;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(reads_left == 0);
    controls[FCAPZ_ADDR_SEG_START / 4u] = 0;
    moved = 0;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == 0);

    // With CAPTURE_GEN: only a finished capture, held for the whole read.
    controls[FCAPZ_ADDR_STATUS / 4u] = 0;
    controls[FCAPZ_ADDR_COMPARE_CAPS / 4u] |= FCAPZ_COMPARE_CAPS_CAPTURE_GEN;
    controls[FCAPZ_ADDR_CAPTURE_GEN / 4u] = 0xffff;
    arms_seen = 1;
    assert(fcapz_ela_arm(control_base, &gen) == 0 && gen == 0);
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_DONE | FCAPZ_STATUS_CMD_BUSY;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_DONE;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == 0);
    assert(controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 0);
    // A reset of the sample side alone does not move CAPTURE_GEN; it clears
    // DONE and CAPTURE_LEN, also during the read. A length of 0 is not taken
    // for one the core does not report, as without CAPTURE_GEN.
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 0;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 17;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 2;
    moved = FCAPZ_ADDR_STATUS;
    moved_to = 0;
    reads_left = 10;  // during the sample reads
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(reads_left == 0);
    moved = 0;
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_DONE;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == 0);

    // Another client armed and finished before the readout started: its
    // selectors are left alone.
    controls[FCAPZ_ADDR_DATA_OFFSET / 4u] = 2;
    controls[FCAPZ_ADDR_SEG_SEL / 4u] = 1;
    controls[FCAPZ_ADDR_CAPTURE_GEN / 4u]++;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 2);
    assert(controls[FCAPZ_ADDR_SEG_SEL / 4u] == 1);
    controls[FCAPZ_ADDR_SEG_SEL / 4u] = 0;
    // The caller can still ask for the capture that is there.
    gen = fcapz_ela_capture_gen(control_base);
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == 0);
    // An arm that did not count once is not this client's alone.
    arms_seen = 2;
    assert(fcapz_ela_arm(control_base, &gen) == -1);
    arms_seen = 0;
    assert(fcapz_ela_arm(control_base, &gen) == -1);
    // Nor is one sent while the last command is still crossing: it would
    // cancel that one, and count as an arm all the same.
    arms_seen = 1;
    uint32_t held = fcapz_ela_capture_gen(control_base);
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_CMD_BUSY;
    assert(fcapz_ela_arm(control_base, &gen) == -1 && gen == FCAPZ_ELA_NO_GEN);
    assert(controls[FCAPZ_ADDR_CTRL / 4u] == 0);
    assert(fcapz_ela_capture_gen(control_base) == held);
    controls[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_DONE;
    gen = held;

    reads_left = 10;  // during the sample reads
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(reads_left == 0);
    assert(controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 0);  // the new owner's

    // Paged: an arm during the first page leaves the new owner's offset alone.
    gen = fcapz_ela_capture_gen(control_base);
    controls[FCAPZ_ADDR_DEPTH / 4u] = 0x4000;
    controls[FCAPZ_ADDR_CAPTURE_LEN / 4u] = 0x4000;
    reads_left = 21;
    assert(fcapz_ela_read_samples_from(control_base, sample_base, gen, result, 0x4000, 0xff) == -1);
    assert(reads_left == 0);
    assert(controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 0);

    // A client that configures or reads the core moves a selector and not
    // CAPTURE_GEN. What it wrote stays.
    gen = fcapz_ela_capture_gen(control_base);
    moved = FCAPZ_ADDR_DATA_OFFSET;
    moved_to = 7;
    reads_left = 21;
    assert(fcapz_ela_read_samples_from(control_base, sample_base, gen, result, 0x4000, 0xff) == -1);
    assert(reads_left == 0 && controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 7);
    controls[FCAPZ_ADDR_DATA_OFFSET / 4u] = 0;
    moved = FCAPZ_ADDR_SEG_SEL;
    moved_to = 3;
    reads_left = 10;
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == -1);
    assert(reads_left == 0 && controls[FCAPZ_ADDR_SEG_SEL / 4u] == 3);
    // Moved before the read: segment 0 is selected again.
    assert(fcapz_ela_read_samples(control_base, gen, result, 2, 0xff) == 0);
    assert(controls[FCAPZ_ADDR_SEG_SEL / 4u] == 0);
    moved = 0;

    // Segments of different lengths (run-length capture): the length is that
    // of segment 0, whichever was selected.
    seg_len[0] = 2;
    seg_len[3] = 5;
    controls[FCAPZ_ADDR_SEG_SEL / 4u] = 3;
    assert(fcapz_ela_read_samples(control_base, gen, result, 5, 0xff) == -1);
    controls[FCAPZ_ADDR_SEG_SEL / 4u] = 3;
    assert(fcapz_ela_capture_len(control_base, 0x4000, 9) == 2);
    controls[FCAPZ_ADDR_SEG_SEL / 4u] = 3;
    assert(fcapz_ela_raw_capture_len(control_base) == 2);
    seg_len[0] = 0;

    // With the lock, a combined aperture's pages end at the lock registers;
    // a separate sample port has samples there.
    enum { LOCK_PAGE = (FCAPZ_ADDR_LOCK_CAPS - FCAPZ_ADDR_DATA_BASE) / 4u,
           FULL_PAGE = (FCAPZ_REG_APERTURE_END - FCAPZ_ADDR_DATA_BASE) / 4u };
    gen = fcapz_ela_capture_gen(control_base);
    controls[FCAPZ_ADDR_DATA_BASE / 4u] = 0x5a;
    samples[FCAPZ_ADDR_LOCK_CAPS / 4u] = 0x6b;
    samples[FCAPZ_ADDR_DATA_BASE / 4u] = 0x7c;
    assert(fcapz_ela_read_samples(control_base, gen, result, LOCK_PAGE + 1, 0xff) == 0);
    assert(result[LOCK_PAGE] == 0x5a);  // the second page's first word
    assert(fcapz_ela_read_samples_from(control_base, sample_base, gen, result,
                                       FULL_PAGE + 1, 0xff) == 0);
    assert(result[LOCK_PAGE] == 0x6b && result[FULL_PAGE] == 0x7c);
    // One word per sample: wider samples do not fit.
    controls[FCAPZ_ADDR_SAMPLE_W / 4u] = 33;
    assert(fcapz_ela_read_samples(control_base, gen, result, 1, 0xff) == -1);
    controls[FCAPZ_ADDR_SAMPLE_W / 4u] = 32;
    assert(fcapz_ela_read_samples(control_base, gen, result, 1, 0xff) == 0);

    assert(!fcapz_lock_held(control_base, 0x1234));
    assert(!fcapz_lock_held(control_base, 0));  // free is not held
    controls[FCAPZ_ADDR_LOCK / 4u] = 0x1234;
    assert(fcapz_lock_held(control_base, 0x1234));
    assert(!fcapz_lock_held(control_base, 0x1235));
    controls[FCAPZ_ADDR_LOCK / 4u] = 0;

    assert(fcapz_lock_claim(control_base, 0x1234, 0) == -1);
    assert(controls[FCAPZ_ADDR_LOCK_REL / 4u] == 0);
    assert(fcapz_lock_claim(control_base, FCAPZ_LOCK_FORCE_KEY, 1) == -1);
    assert(controls[FCAPZ_ADDR_LOCK / 4u] == 0);
    fcapz_lock_release(control_base, FCAPZ_LOCK_FORCE_KEY);
    assert(controls[FCAPZ_ADDR_LOCK_REL / 4u] == 0);
    fcapz_lock_force_release(control_base);
    assert(controls[FCAPZ_ADDR_LOCK_REL / 4u] == FCAPZ_LOCK_FORCE_KEY);
    return 0;
}
""",
        encoding="utf-8",
    )
    executable = tmp_path / "readback.exe"
    subprocess.run(
        [cc, "-std=c11", "-DFCAPZ_REG_RD=test_read", "-include", str(hook),
         "-I", str(driver), str(source), str(driver / "fcapz_ela.c"),
         "-o", str(executable)],
        check=True,
    )
    subprocess.run([str(executable)], check=True)


def test_force_idle_checks_the_lock_before_every_reset(tmp_path: Path) -> None:
    cc = shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        pytest.skip("a host C compiler is required")
    driver = Path(__file__).resolve().parents[1] / "examples/common/fcapz_fw"
    hook = tmp_path / "hook.h"
    hook.write_text("#include <stdint.h>\nuint32_t test_read(uintptr_t addr);\n", encoding="utf-8")
    source = tmp_path / "force_idle.c"
    source.write_text(
        """
#include <assert.h>
#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"

#define TOKEN 0x1234u
static uint32_t regs[FCAPZ_REG_APERTURE_END / 4u];
static uint32_t resets;        // RESET writes the core saw
static uint32_t idle_after;    // the RESET that brings it to idle
static uint32_t lost_after;    // the RESET after which another client owns it

uint32_t test_read(uintptr_t addr)
{
    uint32_t *ctrl = &regs[FCAPZ_ADDR_CTRL / 4u];
    if (*ctrl == FCAPZ_CTRL_RESET) {
        *ctrl = 0;
        ++resets;
        if (resets == idle_after) {
            regs[FCAPZ_ADDR_STATUS / 4u] = 0;
        }
        if (resets == lost_after) {
            regs[FCAPZ_ADDR_LOCK / 4u] = 0x5678;
        }
    }
    return *(volatile uint32_t *)addr;
}

static int run(uint32_t token, uint32_t owner, uint32_t idle, uint32_t lost)
{
    regs[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_ARMED;
    regs[FCAPZ_ADDR_LOCK / 4u] = owner;
    regs[FCAPZ_ADDR_CTRL / 4u] = 0;
    resets = 0;
    idle_after = idle;
    lost_after = lost;
    return fcapz_ela_force_idle((uintptr_t)regs, token, 3, 4);
}

int main(void)
{
    assert(run(TOKEN, TOKEN, 2, 0) == 0 && resets == 2);
    assert(run(TOKEN, TOKEN, 0, 0) == -1 && resets == 3);
    // Lost already, and lost while the first RESET was polled.
    assert(run(TOKEN, 0, 1, 0) == FCAPZ_ELA_LOCK_LOST && resets == 0);
    assert(run(TOKEN, TOKEN, 2, 1) == FCAPZ_ELA_LOCK_LOST && resets == 1);
    assert(regs[FCAPZ_ADDR_CTRL / 4u] == 0);
    // Without a lock the owner is not looked at.
    assert(run(0, 0x5678, 2, 0) == 0 && resets == 2);
    // A command that never crosses: no RESET at all.
    regs[FCAPZ_ADDR_STATUS / 4u] = FCAPZ_STATUS_CMD_BUSY;
    resets = 0;
    assert(fcapz_ela_force_idle((uintptr_t)regs, 0, 3, 4) == -1 && resets == 0);
    return 0;
}
""",
        encoding="utf-8",
    )
    executable = tmp_path / "force_idle.exe"
    subprocess.run(
        [cc, "-std=c11", "-Wall", "-DFCAPZ_REG_RD=test_read", "-include", str(hook),
         "-I", str(driver), str(source), str(driver / "fcapz_ela.c"),
         "-o", str(executable)],
        check=True,
    )
    subprocess.run([str(executable)], check=True)


def test_configure_writes_every_field_and_claim_takes_the_lock(tmp_path: Path) -> None:
    cc = shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        pytest.skip("a host C compiler is required")
    driver = Path(__file__).resolve().parents[1] / "examples/common/fcapz_fw"
    hook = tmp_path / "hook.h"
    hook.write_text("#include <stdint.h>\nuint32_t test_read(uintptr_t addr);\n", encoding="utf-8")
    source = tmp_path / "configure.c"
    source.write_text(
        """
#include <assert.h>
#include <string.h>
#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"

#define TOKEN 0x1234u
#define REG(name) regs[FCAPZ_ADDR_##name / 4u]
static uint32_t regs[FCAPZ_REG_APERTURE_END / 4u];
static uint32_t lock_reads;    // reads of LOCK so far
static uint32_t lands_at;      // the read that first sees the claim, 0: none does
static uint32_t other_owner;   // the client that holds the lock, 0: none

uint32_t test_read(uintptr_t addr)
{
    if (addr == (uintptr_t)&REG(LOCK)) {
        ++lock_reads;
        if (other_owner != 0u) {
            return other_owner;
        }
        if (lands_at == 0u || lock_reads < lands_at) {
            return 0;
        }
    }
    return *(volatile uint32_t *)addr;
}

static int claim(uint32_t lands, uint32_t other, uint32_t spins)
{
    REG(LOCK) = 0;
    REG(LOCK_REL) = 0;
    lock_reads = 0;
    lands_at = lands;
    other_owner = other;
    return fcapz_lock_claim((uintptr_t)regs, TOKEN, spins);
}

static void configure(uint32_t caps, uint32_t rle_w)
{
    static const fcapz_ela_config cfg = {
        .pretrigger = 1, .posttrigger = 2, .trig_mode = 3, .trig_value = 4,
        .trig_mask = 5, .channel = 6, .decimation = 7, .ext_trigger_mode = 8,
        .probe_sel = 9, .trigger_holdoff = 10, .trigger_delay = 11,
    };
    memset(regs, 0xff, sizeof regs);
    REG(COMPARE_CAPS) = caps;
    REG(RLE_W) = rle_w;
    fcapz_ela_configure((uintptr_t)regs, &cfg);
    assert(REG(PRETRIG) == 1 && REG(POSTTRIG) == 2 && REG(TRIG_MODE) == 3);
    assert(REG(TRIG_VALUE) == 4 && REG(TRIG_MASK) == 5 && REG(CHAN_SEL) == 6);
    assert(REG(DECIM) == 7 && REG(TRIG_EXT) == 8 && REG(PROBE_SEL) == 9);
    assert(REG(TRIG_HOLDOFF) == 10 && REG(TRIG_DELAY) == 11);
    assert(REG(STARTUP_ARM) == 0 && REG(SQ_MODE) == 0 && REG(SEG_SEL) == 0);
    assert(REG(CTRL) == 0xffffffffu);  // neither armed nor reset
}

int main(void)
{
    // What another client left set is cleared where the core has it.
    configure(FCAPZ_COMPARE_CAPS_DATA_OFFSET | FCAPZ_COMPARE_CAPS_STREAM, 16);
    assert(REG(DATA_OFFSET) == 0 && REG(STREAM_CTRL) == 0);
    // Run-length capture, which one word per sample cannot read.
    assert(REG(RLE_CTRL) == 0 && REG(RLE_POST_CLKS) == 0);
    configure(0, 0);
    assert(REG(DATA_OFFSET) == 0xffffffffu && REG(STREAM_CTRL) == 0xffffffffu);
    assert(REG(RLE_CTRL) == 0xffffffffu && REG(RLE_POST_CLKS) == 0xffffffffu);

    memset(regs, 0, sizeof regs);
    REG(LOCK_CAPS) = FCAPZ_LOCK_CAPS_MAGIC;
    assert(claim(1, 0, 4) == -1 && REG(LOCK) == 0);  // no lock in the core
    REG(COMPARE_CAPS) = FCAPZ_COMPARE_CAPS_SEAM_LOCK;
    assert(claim(1, 0, 4) == 0 && lock_reads == 1);
    assert(REG(LOCK) == TOKEN && REG(LOCK_REL) == 0);
    // Landed late, on the last try, and too late: then it is given back.
    assert(claim(4, 0, 4) == 0 && lock_reads == 4 && REG(LOCK_REL) == 0);
    assert(claim(5, 0, 4) == -1 && lock_reads == 4 && REG(LOCK_REL) == TOKEN);
    // Another client's: no second try, and nothing to give back.
    assert(claim(1, 0x5678, 4) == -1 && lock_reads == 1 && REG(LOCK_REL) == 0);
    return 0;
}
""",
        encoding="utf-8",
    )
    executable = tmp_path / "configure.exe"
    subprocess.run(
        [cc, "-std=c11", "-Wall", "-DFCAPZ_REG_RD=test_read", "-include", str(hook),
         "-I", str(driver), str(source), str(driver / "fcapz_ela.c"),
         "-o", str(executable)],
        check=True,
    )
    subprocess.run([str(executable)], check=True)


def test_mailbox_error_names_match_the_firmware() -> None:
    """hw_mb_capture.py names every error bit the CPU can report, and prints the rest."""
    examples = Path(__file__).resolve().parents[1] / "examples"
    header = (examples / "common/fcapz_fw/fcapz_mb.h").read_text(encoding="utf-8")
    bits = re.findall(r"#define FCAPZ_MB_ERR_(\w+)\s+\(1u << (\d+)\)", header)
    assert len(bits) >= 7
    spec = importlib.util.spec_from_file_location(
        "hw_mb_capture", examples / "arty_a7/hw_mb_capture.py"
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.ERR_NAMES == {1 << int(bit): name.lower() for name, bit in bits}
    assert script._err_str(0x60) == "lock_lost|readout"
    assert script._err_str(0x120) == "lock_lost|0x00000100"
    assert script._err_str(0) == "0x00000000"
