// SPDX-License-Identifier: MIT
// Formal-only replacement for the serial RX decoder. Against the real APB
// receive path this permits any complete ready/valid byte and error flags.
module uart_rx (
    input  logic        clk_i, rstn_i, rx_i,
    input  logic [15:0] cfg_div_i,
    input  logic        cfg_en_i, cfg_parity_en_i,
    input  logic [1:0]  cfg_bits_i,
    output logic        busy_o, err_o, framing_err_o,
    input  logic        err_clr_i,
    output logic [7:0]  rx_data_o,
    output logic        rx_valid_o,
    input  logic        rx_ready_i
);
    (* anyseq *) logic offer;
    (* anyseq *) logic [9:0] next_frame;
    logic [9:0] frame;

    assign {framing_err_o, err_o, rx_data_o} = frame;
    assign busy_o = rx_valid_o;

    always @(posedge clk_i or negedge rstn_i) begin
        if (!rstn_i) begin
            frame <= 0;
            rx_valid_o <= 0;
        end else if (!rx_valid_o || rx_ready_i) begin
            frame <= next_frame;
            rx_valid_o <= offer;
        end
    end
endmodule
