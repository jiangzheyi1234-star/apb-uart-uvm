// SPDX-License-Identifier: MIT
module apb_uart_rx_order_formal(input wire clk);
    reg reset_n = 0;
    always @(posedge clk) reset_n <= 1;

    // Generate legal APB read-only traffic, with arbitrary addresses, idle
    // cycles, and back-to-back transfers. DLAB remains at its reset value.
    (* anyseq *) reg start_read;
    (* anyseq *) reg [11:0] next_address;
    reg psel, penable;
    reg [11:0] paddr;
    wire [31:0] prdata;
    wire pready, pslverr;
    always @(posedge clk) begin
        if (!reset_n) begin
            psel <= 0;
            penable <= 0;
            paddr <= 0;
        end else if (!psel || (penable && pready)) begin
            psel <= start_read;
            penable <= 0;
            paddr <= next_address;
        end else if (!penable) begin
            penable <= 1;
        end
    end

    wire rx_valid, rx_ready, fifo_valid, fifo_read;
    wire [9:0] offered_frame;
    wire [4:0] fifo_count;
    wire [3:0] fifo_head, fifo_tail;
    wire [79:8] registers;
    wire [9:0] real_slot [0:15];
    apb_uart_rx_formal_dut dut (
        .CLK(clk), .RSTN(reset_n), .PADDR(paddr), .PWDATA(32'b0), .PWRITE(1'b0),
        .PSEL(psel), .PENABLE(penable), .PRDATA(prdata), .PREADY(pready),
        .PSLVERR(pslverr), .rx_i(1'b1), .tx_o(), .event_o(),
        .proof_rx_valid(rx_valid), .proof_rx_ready(rx_ready),
        .proof_frame_data(offered_frame[7:0]), .proof_parity(offered_frame[8]),
        .proof_framing(offered_frame[9]), .proof_fifo_valid(fifo_valid),
        .proof_fifo_read(fifo_read), .proof_count(fifo_count),
        .proof_registers(registers),
        .proof_head(fifo_head), .proof_tail(fifo_tail),
        .proof_slot_0(real_slot[0]), .proof_slot_1(real_slot[1]),
        .proof_slot_2(real_slot[2]), .proof_slot_3(real_slot[3]),
        .proof_slot_4(real_slot[4]), .proof_slot_5(real_slot[5]),
        .proof_slot_6(real_slot[6]), .proof_slot_7(real_slot[7]),
        .proof_slot_8(real_slot[8]), .proof_slot_9(real_slot[9]),
        .proof_slot_10(real_slot[10]), .proof_slot_11(real_slot[11]),
        .proof_slot_12(real_slot[12]), .proof_slot_13(real_slot[13]),
        .proof_slot_14(real_slot[14]), .proof_slot_15(real_slot[15])
    );

    reg [4:0] outstanding;
    reg [3:0] retired_index;
    wire [3:0] incoming_index = retired_index + outstanding[3:0];
    reg [9:0] accepted_frames [0:15];
    wire push = rx_valid && rx_ready;
    wire rbr_access = psel && penable && (paddr[2:0] == 0);
    wire pop = rbr_access && pready && (outstanding != 0);

    // The reference order advances solely on completed external RBR reads.
    // Indexing wraps at 16; the 5-bit outstanding count disambiguates full.
    always @(posedge clk) begin
        if (!reset_n) begin
            outstanding <= 0;
            retired_index <= 0;
        end else begin
            outstanding <= outstanding + {4'b0, push} - {4'b0, pop};
            if (pop)
                retired_index <= retired_index + 1'b1;
        end
    end

    for (genvar slot = 0; slot < 16; slot = slot + 1) begin : live_slots
        localparam [3:0] SLOT = slot;
        wire [3:0] distance = SLOT - retired_index;
        always @(posedge clk) begin
            if (!reset_n)
                accepted_frames[slot] <= 0;
            else if (push && incoming_index == SLOT)
                accepted_frames[slot] <= offered_frame;
            // Relate all pending data to accepted transactions for induction.
            if (reset_n && {1'b0, distance} < outstanding)
                assert(real_slot[slot] == accepted_frames[slot]);
        end
    end

    always @(posedge clk) begin
        if (reset_n) begin
            assert(pready && !pslverr);
            assert(!penable || psel);
            assert(!registers[31]); // LCR at byte three, bit seven is DLAB.
            assert(outstanding <= 16 && fifo_count == outstanding);
            assert(fifo_head == retired_index && fifo_tail == incoming_index);
            assert(rx_ready == (outstanding < 16));
            assert(fifo_valid == (outstanding != 0) && fifo_read == rbr_access);
            if (rbr_access)
                assert(prdata[31:8] == 0);
            if (pop)
                assert(prdata[7:0] == accepted_frames[retired_index][7:0]);
        end
    end

`ifdef COVER_CONCURRENT
    always @(posedge clk)
        cover(reset_n && push && pop && outstanding >= 2 &&
              offered_frame[7:0] != prdata[7:0]);
`elsif COVER_FULL_RECOVERY
    reg full_pop_seen;
    always @(posedge clk) begin
        if (!reset_n)
            full_pop_seen <= 0;
        else
            full_pop_seen <= outstanding == 16 && rx_valid && !rx_ready && pop;
        cover(reset_n && full_pop_seen && outstanding == 15 && push);
    end
`elsif COVER_DISTINCT_ORDER
    reg overlap_retired;
    reg [7:0] first_read;
    always @(posedge clk) begin
        if (!reset_n) begin
            overlap_retired <= 0;
            first_read <= 0;
        end else if (pop) begin
            overlap_retired <= outstanding == 2;
            first_read <= prdata[7:0];
        end
        cover(reset_n && overlap_retired && outstanding == 1 && pop &&
              prdata[7:0] != first_read);
    end
`elsif COVER_EMPTY_READ
    reg empty_read_seen;
    always @(posedge clk) begin
        if (!reset_n)
            empty_read_seen <= 0;
        else if (pop)
            empty_read_seen <= 0;
        else if (rbr_access && outstanding == 0 && push)
            empty_read_seen <= 1;
        cover(reset_n && empty_read_seen && outstanding == 1 && pop);
    end
`endif
endmodule
