# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Priming scans for fake transports, as the RTL returns them.

On a correct build the priming scan of a burst on the control chain holds the
BURST_PTR write in its top 49 bits (``jtag_pipe_iface``), and on a data chain
of its own the marker the scan before it shifted in (``jtag_burst_read``).
The transports check both, so a fake that returns zeros there fails.
"""

from __future__ import annotations

import re

_Q_PTR = re.compile(r"-length 49 .*?-dr_value ([01]{49})")
_Q_WIDE = re.compile(r"-length 256 .*?-dr_value ([01]{256})")


def quartus_primed(script: str, out: str) -> str:
    """Put in *out* the priming scan the RTL returns for *script*: the marker
    a data-chain sync scan shifted in, else the pipe's register as the last
    BURST_PTR write left it (that frame in its top 49 bits)."""
    tokens = out.split()
    syncs = [int(v, 2) for v in _Q_WIDE.findall(script) if int(v, 2)]
    if syncs:
        prime = syncs[-1]
    else:
        ptrs = [int(f, 2) for f in _Q_PTR.findall(script) if int(f, 2) >> 32 & 0xFFFF == 0x2C]
        prime = ptrs[-1] << (256 - 49)
    return " ".join([f"{prime:0256b}", *tokens[1:]])


_X_DRSHIFT = re.compile(r"drshift -state DRUPDATE -bits (\d+) ([01]+)")


def xsdb_primed(t, send):
    """Wrap a fake xsdb *send* so a burst's priming scan is what the RTL
    returns: the marker a data-chain sync scan shifted in, else the pipe's
    register as the last BURST_PTR write left it (that frame in its top 49
    bits).  The scans come from every send since ``[jtag sequence]``."""
    tcls: list[str] = []

    def wrapped(tcl, *args, **kwargs):
        if "[jtag sequence]" in tcl:
            tcls.clear()
        tcls.append(tcl)
        out = send(tcl, *args, **kwargs)
        if "run -bits" not in tcl or not out:
            return out
        off = t._dr_data_offset()
        frame = prime = None
        for m in _X_DRSHIFT.finditer(" ".join(tcls)):
            bits = m.group(2)
            n = len(bits) - t.dr_extra_bits
            value = int(bits[off:off + n][::-1], 2)
            if n == 49 and value >> 48 == 1 and value >> 32 & 0xFFFF == 0x2C:
                frame = value
            elif n == 256 and value:
                prime = value
        if prime is None:
            prime = frame << (256 - 49)
        tokens = out.split()
        tokens[0] = t._pad_dr("".join("1" if prime >> i & 1 else "0" for i in range(256)))
        return " ".join(tokens)

    return wrapped

