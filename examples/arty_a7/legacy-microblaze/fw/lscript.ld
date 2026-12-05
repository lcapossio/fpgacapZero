/* SPDX-License-Identifier: Apache-2.0
 * Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
 *
 * Linker script for the Arty MicroBlaze firmware.  Everything lives in the
 * 32 KB dual-port LMB BRAM at 0x0 (matches the block design's local memory
 * aperture).  The reset vector is forced to 0x0 so the CPU boots into _start.
 */

ENTRY(_start)

MEMORY
{
    LMB (rwx) : ORIGIN = 0x00000000, LENGTH = 0x00008000  /* 32 KB */
}

_STACK_SIZE = 0x800;

SECTIONS
{
    /* MicroBlaze fixed vectors. The interrupt vector MUST land at 0x10 -- the
     * CPU jumps there unconditionally, so a misplaced entry is an immediate
     * runaway rather than a degraded mode. The explicit '. = 0x10' is what
     * guarantees it regardless of how long the reset branch assembles to. */
    .vectors 0x00000000 :
    {
        KEEP(*(.vectors.reset))
        . = 0x10;
        KEEP(*(.vectors.interrupt))
        . = 0x30;
        KEEP(*(.vectors*))
    } > LMB

    .text :
    {
        *(.text.boot)
        *(.text)
        *(.text.*)
    } > LMB

    .rodata :
    {
        *(.rodata)
        *(.rodata.*)
    } > LMB

    .data :
    {
        *(.data)
        *(.data.*)
        *(.sdata)
        *(.sdata.*)
    } > LMB

    .bss (NOLOAD) :
    {
        . = ALIGN(4);
        _bss_start = .;
        *(.bss)
        *(.bss.*)
        *(.sbss)
        *(.sbss.*)
        *(COMMON)
        . = ALIGN(4);
        _bss_end = .;
    } > LMB

    . = ALIGN(16);
    _stack_end = .;
    . += _STACK_SIZE;
    . = ALIGN(16);
    __stack = .;
}
