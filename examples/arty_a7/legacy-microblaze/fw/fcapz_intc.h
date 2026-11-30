// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Minimal bare-metal driver for the Xilinx AXI Interrupt Controller (axi_intc),
// enough for P2b: turn an ELA's level "capture complete" irq_out into a
// MicroBlaze interrupt instead of a STATUS poll.
//
// Level-sensitive sources need care. Writing IAR clears the controller's latched
// status, but if the source is still asserting -- and irq_out stays high until
// the capture state is cleared -- the interrupt immediately re-fires and the ISR
// spins forever. So the ISR MASKS the source (CIE) and the foreground code
// re-enables it (SIE) once it has cleared the ELA. That handshake is the whole
// reason this file exists rather than a bare IAR write.

#ifndef FCAPZ_INTC_H
#define FCAPZ_INTC_H

#include <stdint.h>

#define FCAPZ_INTC_ISR  0x00u // interrupt status (latched)
#define FCAPZ_INTC_IPR  0x04u // interrupt pending (status & enable)
#define FCAPZ_INTC_IER  0x08u // interrupt enable
#define FCAPZ_INTC_IAR  0x0Cu // interrupt acknowledge (write 1 to clear)
#define FCAPZ_INTC_SIE  0x10u // set interrupt enable (write 1 to set)
#define FCAPZ_INTC_CIE  0x14u // clear interrupt enable (write 1 to clear)
#define FCAPZ_INTC_IVR  0x18u // interrupt vector
#define FCAPZ_INTC_MER  0x1Cu // master enable

#define FCAPZ_INTC_MER_ME  (1u << 0) // master enable
#define FCAPZ_INTC_MER_HIE (1u << 1) // hardware interrupt enable (write-once)

// Start with every source masked and the controller enabled. Sources are then
// unmasked individually around an armed capture.
void fcapz_intc_init(uintptr_t base);

void fcapz_intc_enable(uintptr_t base, uint32_t mask);   // SIE
void fcapz_intc_disable(uintptr_t base, uint32_t mask);  // CIE
void fcapz_intc_ack(uintptr_t base, uint32_t mask);      // IAR
uint32_t fcapz_intc_pending(uintptr_t base);             // IPR

// MicroBlaze MSR[IE]. Defined in boot.S: this MicroBlaze is built with
// C_USE_MSR_INSTR=0, so msrset/msrclr are unavailable and MSR has to be
// read-modify-written through mfs/mts.
void fcapz_mb_enable_interrupts(void);
void fcapz_mb_disable_interrupts(void);

#endif // FCAPZ_INTC_H
