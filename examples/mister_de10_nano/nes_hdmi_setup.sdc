# SPDX-License-Identifier: Apache-2.0

# Read after the MiSTer SDCs have derived the PLL clocks and uncertainty.
set fcapz_hdmi_pixel_clock [get_clocks {pll_hdmi|*|divclk}]
if {[get_collection_size $fcapz_hdmi_pixel_clock] != 1} {
    error "fcapz NES setup margin requires exactly one HDMI pixel clock"
}
set_clock_uncertainty -setup -add \
    -from $fcapz_hdmi_pixel_clock -to $fcapz_hdmi_pixel_clock 0.200
unset fcapz_hdmi_pixel_clock
