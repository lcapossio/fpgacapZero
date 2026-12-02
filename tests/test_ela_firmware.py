# SPDX-License-Identifier: Apache-2.0

"""Host-compiled checks for the bare-metal ELA register interface."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_separate_sample_aperture_and_reserved_lock_token(tmp_path: Path) -> None:
    cc = shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        pytest.skip("a host C compiler is required")
    driver = Path(__file__).resolve().parents[1] / "examples/common/fcapz_fw"
    source = tmp_path / "readback.c"
    source.write_text(
        """
#include <assert.h>
#include "fcapz_ela.h"
#include "fcapz_ela_regs.h"

static uint32_t controls[FCAPZ_REG_APERTURE_END / 4u];
static uint32_t samples[FCAPZ_REG_APERTURE_END / 4u];

int main(void)
{
    uintptr_t control_base = (uintptr_t)controls;
    uintptr_t sample_base = (uintptr_t)samples;
    uint32_t result[2];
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
    assert(fcapz_ela_read_samples_from(control_base, sample_base, result, 2, 0xff) == 0);
    assert(result[0] == 0x12 && result[1] == 0x34);
    assert(controls[FCAPZ_ADDR_DATA_OFFSET / 4u] == 2);
    assert(fcapz_ela_read_samples(control_base, result, 2, 0xff) == 0);
    assert(result[0] == 0x56 && result[1] == 0x78);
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
        [cc, "-std=c11", "-I", str(driver), str(source), str(driver / "fcapz_ela.c"),
         "-o", str(executable)],
        check=True,
    )
    subprocess.run([str(executable)], check=True)
