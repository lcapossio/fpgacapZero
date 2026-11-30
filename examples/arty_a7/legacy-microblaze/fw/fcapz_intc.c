// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

#include "fcapz_intc.h"

static inline void intc_wr(uintptr_t base, uint32_t off, uint32_t val)
{
    *(volatile uint32_t *)(base + off) = val;
}

static inline uint32_t intc_rd(uintptr_t base, uint32_t off)
{
    return *(volatile uint32_t *)(base + off);
}

void fcapz_intc_init(uintptr_t base)
{
    intc_wr(base, FCAPZ_INTC_IER, 0u);           // everything masked to start
    intc_wr(base, FCAPZ_INTC_IAR, 0xFFFFFFFFu);  // clear any latched status
    // ME | HIE. HIE is write-once: once hardware interrupts are enabled they
    // cannot be turned off again through MER, which is why per-source masking
    // (IER/SIE/CIE) is the only lever the ISR has.
    intc_wr(base, FCAPZ_INTC_MER, FCAPZ_INTC_MER_ME | FCAPZ_INTC_MER_HIE);
}

void fcapz_intc_enable(uintptr_t base, uint32_t mask)
{
    intc_wr(base, FCAPZ_INTC_SIE, mask);
}

void fcapz_intc_disable(uintptr_t base, uint32_t mask)
{
    intc_wr(base, FCAPZ_INTC_CIE, mask);
}

void fcapz_intc_ack(uintptr_t base, uint32_t mask)
{
    intc_wr(base, FCAPZ_INTC_IAR, mask);
}

uint32_t fcapz_intc_pending(uintptr_t base)
{
    return intc_rd(base, FCAPZ_INTC_IPR);
}
