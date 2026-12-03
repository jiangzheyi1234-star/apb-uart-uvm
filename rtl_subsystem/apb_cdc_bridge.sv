// SPDX-License-Identifier: MIT
`timescale 1ns/1ps

// Single-outstanding APB3 bridge with a common reset and independent clocks.
// Keep the upstream master idle until S_PRESETN has released.
module apb_cdc_bridge #(
    parameter int ADDR_WIDTH = 12,
    parameter int DATA_WIDTH = 32
) (
    input  logic                  ARESETN,
    input  logic                  S_PCLK,
    output logic                  S_PRESETN,
    input  logic [ADDR_WIDTH-1:0] S_PADDR,
    input  logic [DATA_WIDTH-1:0] S_PWDATA,
    input  logic                  S_PWRITE,
    input  logic                  S_PSEL,
    input  logic                  S_PENABLE,
    output logic [DATA_WIDTH-1:0] S_PRDATA,
    output logic                  S_PREADY,
    output logic                  S_PSLVERR,
    input  logic                  M_PCLK,
    output logic                  M_PRESETN,
    output logic [ADDR_WIDTH-1:0] M_PADDR,
    output logic [DATA_WIDTH-1:0] M_PWDATA,
    output logic                  M_PWRITE,
    output logic                  M_PSEL,
    output logic                  M_PENABLE,
    input  logic [DATA_WIDTH-1:0] M_PRDATA,
    input  logic                  M_PREADY,
    input  logic                  M_PSLVERR
);
    typedef enum logic [1:0] {S_IDLE, S_WAIT_ACK, S_RESPOND} src_state_t;
    typedef enum logic [1:0] {M_IDLE, M_SETUP, M_ACCESS} dst_state_t;
    src_state_t s_state;
    dst_state_t m_state;

    (* ASYNC_REG = "TRUE" *) logic s_reset_meta, s_reset_sync;
    (* ASYNC_REG = "TRUE" *) logic m_reset_meta, m_reset_sync;
    (* ASYNC_REG = "TRUE" *) logic m_req_meta, m_req_sync;
    (* ASYNC_REG = "TRUE" *) logic s_ack_meta, s_ack_sync;
    logic req_toggle, ack_toggle;

    logic [ADDR_WIDTH-1:0] s_req_addr, m_req_addr;
    logic [DATA_WIDTH-1:0] s_req_wdata, m_req_wdata;
    logic s_req_write, m_req_write;
    logic [DATA_WIDTH-1:0] m_rsp_rdata, s_rsp_rdata;
    logic m_rsp_error, s_rsp_error;

    // Common asynchronous assertion, release after two edges in each domain.
    assign S_PRESETN = s_reset_sync;
    assign M_PRESETN = m_reset_sync;

    always_ff @(posedge S_PCLK or negedge ARESETN) begin
        if (!ARESETN) begin
            s_reset_meta <= 1'b0;
            s_reset_sync <= 1'b0;
        end else begin
            s_reset_meta <= 1'b1;
            s_reset_sync <= s_reset_meta;
        end
    end

    always_ff @(posedge M_PCLK or negedge ARESETN) begin
        if (!ARESETN) begin
            m_reset_meta <= 1'b0;
            m_reset_sync <= 1'b0;
        end else begin
            m_reset_meta <= 1'b1;
            m_reset_sync <= m_reset_meta;
        end
    end

    always_ff @(posedge M_PCLK or negedge M_PRESETN) begin
        if (!M_PRESETN) begin
            m_req_meta <= 1'b0;
            m_req_sync <= 1'b0;
        end else begin
            m_req_meta <= req_toggle;
            m_req_sync <= m_req_meta;
        end
    end

    always_ff @(posedge S_PCLK or negedge S_PRESETN) begin
        if (!S_PRESETN) begin
            s_ack_meta <= 1'b0;
            s_ack_sync <= 1'b0;
        end else begin
            s_ack_meta <= ack_toggle;
            s_ack_sync <= s_ack_meta;
        end
    end

    assign S_PREADY = S_PRESETN && (s_state == S_RESPOND) && S_PSEL && S_PENABLE;
    assign S_PRDATA = s_rsp_rdata;
    assign S_PSLVERR = S_PREADY && s_rsp_error;

    always_ff @(posedge S_PCLK or negedge S_PRESETN) begin
        if (!S_PRESETN) begin
            s_state <= S_IDLE;
            req_toggle <= 1'b0;
            s_req_addr <= '0;
            s_req_wdata <= '0;
            s_req_write <= 1'b0;
            s_rsp_rdata <= '0;
            s_rsp_error <= 1'b0;
        end else begin
            case (s_state)
                S_IDLE: if (S_PSEL && !S_PENABLE) begin
                    // Keep the entire bundle stable until this transfer completes.
                    s_req_addr <= S_PADDR;
                    s_req_wdata <= S_PWDATA;
                    s_req_write <= S_PWRITE;
                    req_toggle <= !req_toggle;
                    s_state <= S_WAIT_ACK;
                end
                S_WAIT_ACK: if (s_ack_sync == req_toggle) begin
                    s_rsp_rdata <= m_rsp_rdata;
                    s_rsp_error <= m_rsp_error;
                    s_state <= S_RESPOND;
                end
                S_RESPOND: if (S_PREADY) s_state <= S_IDLE;
                default: s_state <= S_IDLE;
            endcase
        end
    end

    assign M_PADDR = m_req_addr;
    assign M_PWDATA = m_req_wdata;
    assign M_PWRITE = m_req_write;
    assign M_PSEL = M_PRESETN && (m_state == M_SETUP || m_state == M_ACCESS);
    assign M_PENABLE = M_PRESETN && (m_state == M_ACCESS);

    always_ff @(posedge M_PCLK or negedge M_PRESETN) begin
        if (!M_PRESETN) begin
            m_state <= M_IDLE;
            ack_toggle <= 1'b0;
            m_req_addr <= '0;
            m_req_wdata <= '0;
            m_req_write <= 1'b0;
            m_rsp_rdata <= '0;
            m_rsp_error <= 1'b0;
        end else begin
            case (m_state)
                M_IDLE: if (m_req_sync != ack_toggle) begin
                    // Sample the held bundle only after the toggle synchronizer.
                    m_req_addr <= s_req_addr;
                    m_req_wdata <= s_req_wdata;
                    m_req_write <= s_req_write;
                    m_state <= M_SETUP;
                end
                M_SETUP: m_state <= M_ACCESS;
                M_ACCESS: if (M_PREADY) begin
                    // The response stays stable while its toggle crosses back.
                    m_rsp_rdata <= M_PRDATA;
                    m_rsp_error <= M_PSLVERR;
                    ack_toggle <= m_req_sync;
                    m_state <= M_IDLE;
                end
                default: m_state <= M_IDLE;
            endcase
        end
    end
endmodule
