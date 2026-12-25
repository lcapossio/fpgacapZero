/* SPDX-License-Identifier: Apache-2.0
 * Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
 *
 * Minimal MicroBlaze reset/boot + interrupt entry for the Arty fpgacapZero
 * firmware.  Avoids the standalone BSP.
 *
 * MicroBlaze fixed vector addresses (the linker script pins this section at 0):
 *   0x00  reset
 *   0x08  user exception
 *   0x10  interrupt          <- completion
 *   0x18  break
 *   0x20  hardware exception
 *
 * Base-ISA only, little-endian (must match the MicroBlaze C_ENDIANNESS).
 */

    .section .vectors.reset, "ax"
    .global _start
_start:
    brai    _boot            /* 0x00: absolute branch, no delay slot */

    .section .vectors.interrupt, "ax"
    .global _interrupt_vector
_interrupt_vector:
    brai    _isr_entry       /* 0x10: interrupt */

    .section .text.boot, "ax"
    .global _boot
_boot:
    addik   r1, r0, 0x7FF0   /* stack pointer = top of 32 KB LMB, 16-byte aligned */

    /* zero .bss: for (p = _bss_start; p != _bss_end; p += 4) *p = 0 */
    addik   r5, r0, _bss_start
    addik   r6, r0, _bss_end
1:  rsubk   r18, r5, r6      /* r18 = _bss_end - p */
    beqi    r18, 2f          /* p == end -> done */
    swi     r0, r5, 0        /* *p = 0 */
    brid    1b               /* loop (delay-slot branch) */
    addik   r5, r5, 4        /* p += 4 (in delay slot) */
2:
    brlid   r15, main        /* call main() (delay-slot branch-and-link) */
    nop
3:  bri     3b               /* main returned: spin */

/* ---------------------------------------------------------------------------
 * Interrupt entry.
 *
 * On an interrupt the CPU puts the return address in r14 and clears MSR[IE].
 * We save the ABI-volatile registers (r3-r12), r15 (clobbered by brlid) and
 * r18 (the assembler's and compiler's temporary, which no callee preserves),
 * call the C handler, restore, and return with rtid -- which re-enables
 * interrupts as it returns.
 * ------------------------------------------------------------------------- */
    .global _isr_entry
_isr_entry:
    addik   r1, r1, -48
    swi     r15, r1, 0
    swi     r3,  r1, 4
    swi     r4,  r1, 8
    swi     r5,  r1, 12
    swi     r6,  r1, 16
    swi     r7,  r1, 20
    swi     r8,  r1, 24
    swi     r9,  r1, 28
    swi     r10, r1, 32
    swi     r11, r1, 36
    swi     r12, r1, 40
    swi     r18, r1, 44

    brlid   r15, fcapz_isr
    nop

    lwi     r18, r1, 44
    lwi     r12, r1, 40
    lwi     r11, r1, 36
    lwi     r10, r1, 32
    lwi     r9,  r1, 28
    lwi     r8,  r1, 24
    lwi     r7,  r1, 20
    lwi     r6,  r1, 16
    lwi     r5,  r1, 12
    lwi     r4,  r1, 8
    lwi     r3,  r1, 4
    lwi     r15, r1, 0
    addik   r1, r1, 48
    rtid    r14, 0           /* return from interrupt, re-enabling MSR[IE] */
    nop

/* ---------------------------------------------------------------------------
 * MSR[IE] control.  This core is built with C_USE_MSR_INSTR=0, so msrset/msrclr
 * do not exist and MSR must be read-modify-written via mfs/mts.
 * MSR bit 1 (0x2) = IE.
 * ------------------------------------------------------------------------- */
    .global fcapz_mb_enable_interrupts
fcapz_mb_enable_interrupts:
    mfs     r3, rmsr
    ori     r3, r3, 2
    mts     rmsr, r3
    rtsd    r15, 8
    nop

    .global fcapz_mb_disable_interrupts
fcapz_mb_disable_interrupts:
    mfs     r3, rmsr
    andi    r3, r3, -3       /* clear bit 1 */
    mts     rmsr, r3
    rtsd    r15, 8
    nop
