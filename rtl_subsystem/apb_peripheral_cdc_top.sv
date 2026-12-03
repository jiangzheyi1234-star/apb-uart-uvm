// SPDX-License-Identifier: MIT
`timescale 1ns/1ps

// Dual-clock variant of the UART and RAM/MBIST APB subsystem.
// PCLK drives the upstream APB interface. PERIPH_CLK drives all peripherals.
// Reset the upstream APB master with PRESETN. tx_o and event_o belong to PERIPH_CLK.
module apb_peripheral_cdc_top (
    input  logic        PCLK,
    input  logic        PERIPH_CLK,
    input  logic        RSTN,
    output logic        PRESETN,
    input  logic [11:0] PADDR,
    input  logic [31:0] PWDATA,
    input  logic        PWRITE,
    input  logic        PSEL,
    input  logic        PENABLE,
    output logic [31:0] PRDATA,
    output logic        PREADY,
    output logic        PSLVERR,
    input  logic        rx_i,
    output logic        tx_o,
    output logic        event_o
);
    logic peripheral_reset_n;
    logic [11:0] peripheral_paddr;
    logic [31:0] peripheral_pwdata, peripheral_prdata;
    logic peripheral_pwrite, peripheral_psel, peripheral_penable;
    logic peripheral_pready, peripheral_pslverr;

    apb_cdc_bridge bridge_i (
        .ARESETN(RSTN),
        .S_PCLK(PCLK), .S_PRESETN(PRESETN),
        .S_PADDR(PADDR), .S_PWDATA(PWDATA), .S_PWRITE(PWRITE),
        .S_PSEL(PSEL), .S_PENABLE(PENABLE),
        .S_PRDATA(PRDATA), .S_PREADY(PREADY), .S_PSLVERR(PSLVERR),
        .M_PCLK(PERIPH_CLK), .M_PRESETN(peripheral_reset_n),
        .M_PADDR(peripheral_paddr), .M_PWDATA(peripheral_pwdata),
        .M_PWRITE(peripheral_pwrite), .M_PSEL(peripheral_psel),
        .M_PENABLE(peripheral_penable), .M_PRDATA(peripheral_prdata),
        .M_PREADY(peripheral_pready), .M_PSLVERR(peripheral_pslverr)
    );

    apb_peripheral_top peripherals_i (
        .CLK(PERIPH_CLK), .RSTN(peripheral_reset_n),
        .PADDR(peripheral_paddr), .PWDATA(peripheral_pwdata), .PWRITE(peripheral_pwrite),
        .PSEL(peripheral_psel), .PENABLE(peripheral_penable),
        .PRDATA(peripheral_prdata), .PREADY(peripheral_pready), .PSLVERR(peripheral_pslverr),
        .rx_i(rx_i), .tx_o(tx_o), .event_o(event_o)
    );
endmodule
