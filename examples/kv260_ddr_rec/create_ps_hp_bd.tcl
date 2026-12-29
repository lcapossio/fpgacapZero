# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# KV260 PS block design for the PS-DDR variant of the recorder design: the
# Zynq UltraScale+ PS with the board preset, pl_clk0, and one slave port,
# S_AXI_HP0_FPD, that reaches the PS DDR.  An AXI SmartConnect joins two
# masters from the PL top onto it:
#
#   S_AXI_REC  fcapz_ddr_rec, 128-bit, write only
#   S_AXI_BRG  fcapz_ejtagaxi, 32-bit (the SmartConnect widens it)
#
# Both see the low 2 GB of DDR (HP0_DDR_LOW) at its physical address and
# nothing else, so a stray address gets a DECERR instead of reaching a
# peripheral.  HP0 is 128 bits wide, the width most KV260 PL images set it
# to: the PS keeps the AFI width the last image's loader set, and loading
# this design over JTAG does not change it.
#
# Sourced by build.tcl after the project is created:
#   fcapz_create_ps_hp_bd kv260_ps_hp

proc fcapz_create_ps_hp_bd {bd_name} {
    create_bd_design $bd_name

    set ps [create_bd_cell -type ip -vlnv xilinx.com:ip:zynq_ultra_ps_e zynq_ps]
    apply_bd_automation -rule xilinx.com:bd_rule:zynq_ultra_ps_e \
        -config {apply_board_preset 1} $ps

    # PL0_REF_CTRL only sets the timing constraint: over JTAG the clock runs
    # at whatever the boot firmware or the last PL loader set.
    set_property -dict [list \
        CONFIG.PSU__FPGA_PL0_ENABLE {1} \
        CONFIG.PSU__CRL_APB__PL0_REF_CTRL__FREQMHZ {200} \
        CONFIG.PSU__USE__M_AXI_GP0 {0} \
        CONFIG.PSU__USE__M_AXI_GP1 {0} \
        CONFIG.PSU__USE__M_AXI_GP2 {0} \
        CONFIG.PSU__USE__S_AXI_GP0 {0} \
        CONFIG.PSU__USE__S_AXI_GP2 {1} \
        CONFIG.PSU__SAXIGP2__DATA_WIDTH {128} \
        CONFIG.PSU__USE__IRQ0 {0} \
    ] $ps

    create_bd_port -dir O -type clk pl_clk0
    connect_bd_net [get_bd_pins zynq_ps/pl_clk0] [get_bd_ports pl_clk0]

    # The PL top holds the reset (its own power-on reset, as in the
    # reference design) and drives it in here, active low.
    create_bd_port -dir I -type rst aresetn
    set_property CONFIG.POLARITY ACTIVE_LOW [get_bd_ports aresetn]

    set rec [create_bd_intf_port -mode Slave \
        -vlnv xilinx.com:interface:aximm_rtl:1.0 S_AXI_REC]
    set_property -dict [list \
        CONFIG.PROTOCOL AXI4 \
        CONFIG.READ_WRITE_MODE WRITE_ONLY \
        CONFIG.DATA_WIDTH 128 \
        CONFIG.ADDR_WIDTH 32 \
        CONFIG.ID_WIDTH 4 \
        CONFIG.HAS_REGION 0 \
        CONFIG.HAS_LOCK 1 \
        CONFIG.HAS_CACHE 1 \
        CONFIG.HAS_PROT 1 \
        CONFIG.HAS_QOS 1 \
        CONFIG.HAS_BURST 1 \
        CONFIG.MAX_BURST_LENGTH 16 \
        CONFIG.NUM_WRITE_OUTSTANDING 8 \
    ] $rec

    set brg [create_bd_intf_port -mode Slave \
        -vlnv xilinx.com:interface:aximm_rtl:1.0 S_AXI_BRG]
    set_property -dict [list \
        CONFIG.PROTOCOL AXI4 \
        CONFIG.READ_WRITE_MODE READ_WRITE \
        CONFIG.DATA_WIDTH 32 \
        CONFIG.ADDR_WIDTH 32 \
        CONFIG.ID_WIDTH 0 \
        CONFIG.HAS_REGION 0 \
        CONFIG.MAX_BURST_LENGTH 256 \
    ] $brg

    set_property CONFIG.ASSOCIATED_BUSIF {S_AXI_REC:S_AXI_BRG} [get_bd_ports pl_clk0]
    set_property CONFIG.ASSOCIATED_RESET {aresetn} [get_bd_ports pl_clk0]

    set sc [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect sc_hp0]
    set_property -dict [list CONFIG.NUM_SI {2} CONFIG.NUM_MI {1}] $sc

    connect_bd_intf_net [get_bd_intf_ports S_AXI_REC] [get_bd_intf_pins sc_hp0/S00_AXI]
    connect_bd_intf_net [get_bd_intf_ports S_AXI_BRG] [get_bd_intf_pins sc_hp0/S01_AXI]
    connect_bd_intf_net [get_bd_intf_pins sc_hp0/M00_AXI] \
                        [get_bd_intf_pins zynq_ps/S_AXI_HP0_FPD]

    connect_bd_net [get_bd_pins zynq_ps/pl_clk0] \
                   [get_bd_pins sc_hp0/aclk] \
                   [get_bd_pins zynq_ps/saxihp0_fpd_aclk]
    connect_bd_net [get_bd_ports aresetn] [get_bd_pins sc_hp0/aresetn]

    # Only the low DDR, for both masters.
    foreach space {S_AXI_REC S_AXI_BRG} {
        assign_bd_address -target_address_space [get_bd_addr_spaces $space] \
            [get_bd_addr_segs zynq_ps/SAXIGP2/HP0_DDR_LOW]
    }

    validate_bd_design
    save_bd_design
}
