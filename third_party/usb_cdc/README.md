# USB CDC-ACM device core

The eight Verilog files are the `usb_cdc/` RTL from upstream commit
`6798bf42d43be81368d4e5e2c26b262b41e9fb6a`, used by the Soan Papdi USB build.
The single-channel device descriptor sets `bDeviceSubClass` to `02` so Windows
can bind its built-in `usbser.sys` driver automatically. The local RTL also
stores CDC line coding, flushes queued data on USB reconfiguration, and
retransmits unacknowledged control IN packets from their original offset.
The files in `sim/` are USB host tasks from the same upstream revision.
`timing/usb_cdc.sdc` is the verbatim Synplify timing file from that revision.
The upstream MIT license is included. [Upstream source](https://github.com/ulixxe/usb_cdc/tree/6798bf42d43be81368d4e5e2c26b262b41e9fb6a) · [Windows USB serial driver](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/usb-driver-installation-based-on-compatible-ids)
