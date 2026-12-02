// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
//
// Default bitstream id. fcapz_ela and fcapz_ela_uart include this file.
// tools/gen_fcapz_build_id.py writes a per-bitstream copy; put that
// directory ahead of rtl/ on the include path. This copy stays 0.

`ifndef FCAPZ_BUILD_ID
`define FCAPZ_BUILD_ID 32'h0000_0000
`endif
