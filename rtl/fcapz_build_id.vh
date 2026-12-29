// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Default probe layout ID. fcapz_ela and fcapz_ela_uart include this file.
// This copy stays 0. To stamp a build, define FCAPZ_BUILD_ID on the command
// line (-DFCAPZ_BUILD_ID=<id>, the number tools/gen_fcapz_build_id.py
// prints) or set the BUILD_ID parameter (ELA_BUILD_IDS on a managed hub,
// which ignores this define). A stamped copy of this file ahead
// of rtl/ on the include path is not enough for Yosys, which looks next to
// the including file first. See docs/04_rtl_integration.md.

`ifndef FCAPZ_BUILD_ID
`define FCAPZ_BUILD_ID 32'h0000_0000
`endif
