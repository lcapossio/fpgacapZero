# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>
#
# Generate the MicroBlaze block design used by the Arty A7 reference build so
# the AXI monitor has real CPU-generated bus traffic to capture.
#
# Built entirely by hand (no apply_bd_automation: the MicroBlaze block-
# automation rule fails headless with nsMap/pcMap errors).  Contents of BD
# "mb_sys":
#   microblaze_0     minimal soft CPU (no cache, JTAG debug, M_AXI_DP master)
#   dlmb/ilmb_v10    local-memory buses
#   d/ilmb_cntlr     LMB->BRAM controllers
#   lmb_bram         32 KB dual-port BRAM (firmware lives here)
#   mdm_1            MicroBlaze Debug Module pinned to BSCAN USER3
#                    (USER1=debug-multi, USER2=axi-mon, USER4=ejtag-axi)
#   rst_ps           proc_sys_reset
#   smartconnect_0   2 slaves -> 1 master crossbar
#       S00 = microblaze M_AXI_DP
#       S01 = external slave  M_EJTAG  (EJTAG-AXI bridge master, wired at top)
#       M00 = external master M_BUS    (drives the test slave + AXI-mon tap)
#
# Exposes external ports: Clk (100 MHz), reset (active-high), plus interfaces
# M_EJTAG (slave) and M_BUS (master).  M_BUS is mapped full-range so the test
# slave still decodes ERROR/HANG addresses exactly as before.

proc _bd_conn {a b} {
    # connect two scalar pins, reporting instead of aborting on a name miss
    if {[catch {connect_bd_net [get_bd_pins $a] [get_bd_pins $b]} e]} {
        puts "  CONN-FAIL net $a <-> $b : $e"
    }
}
proc _bd_iconn {a b} {
    if {[catch {connect_bd_intf_net [get_bd_intf_pins $a] [get_bd_intf_pins $b]} e]} {
        puts "  CONN-FAIL intf $a <-> $b : $e"
    }
}

# with_ela = 0 (default): the original monitor BD -- one external master M_BUS.
# with_ela = 1: external masters
#     M_ELA  0x4000_0000  the ELA-AXIL slave (STARTUP_ARM=0)
#     M_MB   0x4001_0000  the CPU<->host mailbox
#     M_ELA2 0x4003_0000  a second ELA that boots ALREADY ARMED (STARTUP_ARM=1)
#   plus an in-BD axi_intc at 0x4002_0000 whose two level inputs are the two
#   cores' irq_out (external ports ela1_irq/ela2_irq) and whose irq drives the
#   MicroBlaze Interrupt pin -- that is what makes this build interrupt-driven rather
#   than polled. All slaves are reachable from the CPU (M_AXI_DP) and the EJTAG
#   bridge (M_EJTAG). Use a distinct bd_name so the variants never collide.
proc fcapz_build_mb_bd {{bd_name mb_sys} {with_ela 0}} {
    puts "fcapz: creating block design $bd_name (manual, with_ela=$with_ela)"
    create_bd_design $bd_name

    # ---- Cells ----------------------------------------------------------
    set mb  [create_bd_cell -type ip -vlnv xilinx.com:ip:microblaze microblaze_0]
    set_property -dict [list \
        CONFIG.C_USE_ICACHE {0} CONFIG.C_USE_DCACHE {0} \
        CONFIG.C_DEBUG_ENABLED {1} CONFIG.C_AREA_OPTIMIZED {1} \
        CONFIG.C_D_AXI {1} CONFIG.C_ENDIANNESS {1} \
        CONFIG.C_USE_BARREL {0} CONFIG.C_USE_DIV {0} \
        CONFIG.C_USE_HW_MUL {0} CONFIG.C_USE_FPU {0} \
        CONFIG.C_USE_MSR_INSTR {0} CONFIG.C_USE_PCMP_INSTR {0} \
        CONFIG.C_NUMBER_OF_PC_BRK {1} CONFIG.C_NUMBER_OF_RD_ADDR_BRK {0} \
        CONFIG.C_NUMBER_OF_WR_ADDR_BRK {0} \
    ] $mb
    # with_ela needs the Interrupt input; harmless (tied off) in the with_ela=0 BD,
    # but only enabled there to keep that variant bit-identical.
    if {$with_ela} {
        set_property CONFIG.C_USE_INTERRUPT {1} $mb
    }

    create_bd_cell -type ip -vlnv xilinx.com:ip:lmb_v10 dlmb_v10
    create_bd_cell -type ip -vlnv xilinx.com:ip:lmb_v10 ilmb_v10
    create_bd_cell -type ip -vlnv xilinx.com:ip:lmb_bram_if_cntlr dlmb_cntlr
    create_bd_cell -type ip -vlnv xilinx.com:ip:lmb_bram_if_cntlr ilmb_cntlr
    set bram [create_bd_cell -type ip -vlnv xilinx.com:ip:blk_mem_gen lmb_bram]
    set_property -dict [list \
        CONFIG.Memory_Type {True_Dual_Port_RAM} \
        CONFIG.use_bram_block {BRAM_Controller} \
        CONFIG.EN_SAFETY_CKT {false} \
    ] $bram

    set mdm [create_bd_cell -type ip -vlnv xilinx.com:ip:mdm mdm_1]
    set_property CONFIG.C_JTAG_CHAIN {3} $mdm

    create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset rst_ps
    set vcc [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconstant vcc]
    set_property -dict [list CONFIG.CONST_WIDTH {1} CONFIG.CONST_VAL {1}] $vcc

    set sc [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect smartconnect_0]
    # with_ela: M00=M_ELA, M01=M_MB, M02=axi_intc (internal), M03=M_ELA2
    set num_mi [expr {$with_ela ? 4 : 1}]
    set_property -dict [list CONFIG.NUM_SI {2} CONFIG.NUM_MI $num_mi] $sc

    if {$with_ela} {
        set intc [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_intc axi_intc_0]
        # LEVEL-sensitive inputs: the ELAs' irq_out are level "capture complete"
        # signals, not pulses, so edge detection would miss them.
        set_property -dict [list \
            CONFIG.C_KIND_OF_INTR {0x00000000} \
            CONFIG.C_IRQ_IS_LEVEL {1} \
            CONFIG.C_HAS_FAST {0} \
        ] $intc
        # C_NUM_INTR_INPUTS is read-only: it follows the width of whatever drives
        # intr. Vivado does NOT propagate that width from a plain external port
        # (it stays 1), so the two irqs are gathered through an xlconcat, which
        # does propagate -- that is what actually makes the INTC 2-input.
        set cat [create_bd_cell -type ip -vlnv xilinx.com:ip:xlconcat irq_concat]
        set_property CONFIG.NUM_PORTS {2} $cat
    }

    # ---- External ports -------------------------------------------------
    create_bd_port -dir I -type clk -freq_hz 100000000 Clk
    create_bd_port -dir I -type rst reset
    set_property CONFIG.POLARITY ACTIVE_HIGH [get_bd_ports reset]
    if {$with_ela} {
        create_bd_port -dir I ela1_irq
        create_bd_port -dir I ela2_irq
    }

    # ---- Interface connections ------------------------------------------
    _bd_iconn microblaze_0/DLMB      dlmb_v10/LMB_M
    _bd_iconn microblaze_0/ILMB      ilmb_v10/LMB_M
    _bd_iconn dlmb_v10/LMB_Sl_0      dlmb_cntlr/SLMB
    _bd_iconn ilmb_v10/LMB_Sl_0      ilmb_cntlr/SLMB
    _bd_iconn dlmb_cntlr/BRAM_PORT   lmb_bram/BRAM_PORTA
    _bd_iconn ilmb_cntlr/BRAM_PORT   lmb_bram/BRAM_PORTB
    _bd_iconn microblaze_0/DEBUG     mdm_1/MBDEBUG_0
    _bd_iconn microblaze_0/M_AXI_DP  smartconnect_0/S00_AXI

    # ---- Clock / reset nets ---------------------------------------------
    foreach p {microblaze_0/Clk dlmb_v10/LMB_Clk ilmb_v10/LMB_Clk \
               dlmb_cntlr/LMB_Clk ilmb_cntlr/LMB_Clk \
               rst_ps/slowest_sync_clk smartconnect_0/aclk} {
        _bd_conn Clk $p
    }
    _bd_conn reset rst_ps/ext_reset_in
    foreach p {dlmb_v10/SYS_Rst ilmb_v10/SYS_Rst dlmb_cntlr/LMB_Rst ilmb_cntlr/LMB_Rst} {
        _bd_conn rst_ps/bus_struct_reset $p
    }
    _bd_conn rst_ps/mb_reset             microblaze_0/Reset
    _bd_conn rst_ps/interconnect_aresetn smartconnect_0/aresetn
    _bd_conn mdm_1/Debug_SYS_Rst         rst_ps/mb_debug_sys_rst
    _bd_conn vcc/dout                    rst_ps/dcm_locked

    if {$with_ela} {
        _bd_iconn smartconnect_0/M02_AXI axi_intc_0/s_axi
        _bd_conn  Clk                    axi_intc_0/s_axi_aclk
        _bd_conn  rst_ps/interconnect_aresetn axi_intc_0/s_axi_aresetn
        _bd_conn  ela1_irq               irq_concat/In0
        _bd_conn  ela2_irq               irq_concat/In1
        _bd_conn  irq_concat/dout        axi_intc_0/intr
        _bd_conn  axi_intc_0/irq         microblaze_0/Interrupt

        # A debugger's system reset (mdm_1/Debug_SYS_Rst) resets the crossbar.
        # Everything on it outside this design must take the same reset, or a
        # transaction cut short leaves the other side waiting forever.
        create_bd_port -dir O -type rst sys_rst
        set_property CONFIG.POLARITY ACTIVE_HIGH [get_bd_ports sys_rst]
        _bd_conn  rst_ps/peripheral_reset sys_rst
    }

    # ---- Export the shared-bus interfaces -------------------------------
    catch {make_bd_intf_pins_external -name M_EJTAG [get_bd_intf_pins smartconnect_0/S01_AXI]} e1
    puts "export M_EJTAG: $e1"
    if {$with_ela} {
        catch {make_bd_intf_pins_external -name M_ELA [get_bd_intf_pins smartconnect_0/M00_AXI]} e2
        puts "export M_ELA: $e2"
        catch {make_bd_intf_pins_external -name M_MB  [get_bd_intf_pins smartconnect_0/M01_AXI]} e3
        puts "export M_MB: $e3"
        catch {make_bd_intf_pins_external -name M_ELA2 [get_bd_intf_pins smartconnect_0/M03_AXI]} e4
        puts "export M_ELA2: $e4"
    } else {
        catch {make_bd_intf_pins_external -name M_BUS [get_bd_intf_pins smartconnect_0/M00_AXI]} e2
        puts "export M_BUS: $e2"
    }

    # ---- Address map ----------------------------------------------------
    # CPU: 32 KB LMB at 0x0 (firmware).
    assign_bd_address -offset 0x00000000 -range 32K \
        -target_address_space [get_bd_addr_spaces microblaze_0/Data] \
        [get_bd_addr_segs dlmb_cntlr/SLMB/Mem]
    assign_bd_address -offset 0x00000000 -range 32K \
        -target_address_space [get_bd_addr_spaces microblaze_0/Instruction] \
        [get_bd_addr_segs ilmb_cntlr/SLMB/Mem]

    if {$with_ela} {
        # All slaves reachable from the CPU and the EJTAG bridge:
        #   M_ELA      @ 0x4000_0000 (64 KB -> ELA-AXIL 16-bit aperture)
        #   M_MB       @ 0x4001_0000 (64 KB -> mailbox scratch)
        #   axi_intc_0 @ 0x4002_0000 (64 KB -> interrupt controller)
        #   M_ELA2     @ 0x4003_0000 (64 KB -> the boots-already-armed ELA)
        set elaseg  [get_bd_addr_segs M_ELA/Reg]
        set mbseg   [get_bd_addr_segs M_MB/Reg]
        set ela2seg [get_bd_addr_segs M_ELA2/Reg]
        set intcseg [get_bd_addr_segs axi_intc_0/S_AXI/Reg]
        foreach space {microblaze_0/Data M_EJTAG} {
            assign_bd_address -offset 0x40000000 -range 64K \
                -target_address_space [get_bd_addr_spaces $space] $elaseg
            assign_bd_address -offset 0x40010000 -range 64K \
                -target_address_space [get_bd_addr_spaces $space] $mbseg
            assign_bd_address -offset 0x40020000 -range 64K \
                -target_address_space [get_bd_addr_spaces $space] $intcseg
            assign_bd_address -offset 0x40030000 -range 64K \
                -target_address_space [get_bd_addr_spaces $space] $ela2seg
        }
    } else {
        # Single test-slave window at 0x4000_0000.
        set busseg [get_bd_addr_segs M_BUS/Reg]
        assign_bd_address -offset 0x40000000 -range 1G \
            -target_address_space [get_bd_addr_spaces microblaze_0/Data] $busseg
        # EJTAG bridge reaches the whole map so the slave still decodes its
        # ERROR/HANG addresses (0xFFFF_FFFC/F8) exactly as in the direct design.
        # (The 4G aperture overlapping the CPU's local LMB is a benign
        #  cross-master "same network" critical warning.)
        assign_bd_address -offset 0x00000000 -range 4G \
            -target_address_space [get_bd_addr_spaces M_EJTAG] $busseg
    }

    validate_bd_design -force
    # proc_sys_reset ext_reset polarity is inferred from the connected port;
    # it must end up active-high to match the top-level rst_100.
    set ehi [get_property CONFIG.C_EXT_RESET_HIGH [get_bd_cells rst_ps]]
    puts "fcapz: rst_ps C_EXT_RESET_HIGH = $ehi (expect 1 = active-high)"
    if {$ehi ne "1"} {
        error "fcapz: proc_sys_reset external reset is not active-high ($ehi); MB reset polarity would be inverted"
    }
    puts "fcapz: block design $bd_name validated"
    return $bd_name
}

if {[info exists ::mb_autobuild] && $::mb_autobuild} {
    fcapz_build_mb_bd
}
