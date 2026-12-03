// SPDX-License-Identifier: MIT
`timescale 1ns/1ps

module tb_apb_peripheral_cdc;
    logic PCLK = 1'b0;
    logic PERIPH_CLK = 1'b0;
    logic RSTN = 1'b0;
    logic [11:0] PADDR = '0;
    logic [31:0] PWDATA = '0;
    logic PWRITE = 1'b0;
    logic PSEL = 1'b0;
    logic PENABLE = 1'b0;
    wire [31:0] PRDATA;
    wire PRESETN, PREADY, PSLVERR, tx_o, event_o;

    apb_peripheral_cdc_top dut (
        .PCLK(PCLK), .PERIPH_CLK(PERIPH_CLK), .RSTN(RSTN),
        .PADDR(PADDR), .PWDATA(PWDATA), .PWRITE(PWRITE), .PSEL(PSEL), .PENABLE(PENABLE),
        .PRESETN(PRESETN), .PRDATA(PRDATA), .PREADY(PREADY), .PSLVERR(PSLVERR),
        .rx_i(tx_o), .tx_o(tx_o), .event_o(event_o)
    );

    int src_half_ns = 5;
    int dst_half_ns = 7;
    int phase_ns = 2;
    bit configured = 1'b0;
    bit dst_clock_enabled = 1'b1;

    initial begin : configure_clocks
        string trace_path;
        if (!$value$plusargs("SRC_HALF_NS=%d", src_half_ns)) src_half_ns = 5;
        if (!$value$plusargs("DST_HALF_NS=%d", dst_half_ns)) dst_half_ns = 7;
        if (!$value$plusargs("PHASE_NS=%d", phase_ns)) phase_ns = 2;
        if (src_half_ns < 1 || dst_half_ns < 1 || phase_ns < 0)
            $fatal(1, "Clock half periods must be positive; phase must be nonnegative");
        if ($value$plusargs("TRACE=%s", trace_path)) begin
            $dumpfile(trace_path);
            $dumpvars(0, tb_apb_peripheral_cdc);
        end
        configured = 1'b1;
    end

    initial begin
        wait (configured);
        forever #(src_half_ns) PCLK = ~PCLK;
    end

    initial begin
        wait (configured);
        // Incorporate the phase into the first delay so +PHASE_NS=0 works.
        #(phase_ns + dst_half_ns) PERIPH_CLK = 1'b1;
        forever begin
            #(dst_half_ns);
            if (dst_clock_enabled) PERIPH_CLK = ~PERIPH_CLK;
        end
    end

    typedef struct packed {
        logic [11:0] address;
        logic [31:0] data;
        logic write;
    } request_t;

    request_t submitted_request, captured_request;
    bit request_live = 1'b0;
    bit target_in_access = 1'b0;
    int source_completed = 0;
    int source_errors = 0;
    int source_wait_cycles = 0;
    int target_setups = 0;
    int target_completed = 0;
    int target_wait_cycles = 0;
    int target_errors = 0;
    int aborted = 0;

    // Observe the actual target-side APB pins at the target's sampling edge.
    // Only one committed request may reach the peripheral per source access.
    always @(posedge PERIPH_CLK or negedge dut.peripheral_reset_n) begin : check_target_apb
        request_t observed;
        if (!dut.peripheral_reset_n) begin
            target_in_access = 1'b0;
        end else if (dut.peripheral_psel) begin
            observed = {dut.peripheral_paddr, dut.peripheral_pwdata, dut.peripheral_pwrite};
            if (!dut.peripheral_penable) begin
                if (target_in_access || !request_live || observed !== submitted_request)
                    $fatal(1, "Unexpected target SETUP address=0x%03h", observed.address);
                target_in_access = 1'b1;
                captured_request = observed;
                target_setups++;
            end else begin
                if (!target_in_access || observed !== captured_request)
                    $fatal(1, "Target ACCESS without a stable SETUP address=0x%03h", observed.address);
                if (dut.peripheral_pready) begin
                    target_in_access = 1'b0;
                    target_completed++;
                    if (dut.peripheral_pslverr) target_errors++;
                    if (target_completed > source_completed + 1)
                        $fatal(1, "Duplicate target transaction");
                end else begin
                    target_wait_cycles++;
                end
            end
        end else if (target_in_access) begin
            $fatal(1, "Target PSEL dropped during APB transaction");
        end
    end

    task automatic start_access(input logic [11:0] address,
                                input logic write,
                                input logic [31:0] value);
        @(negedge PCLK);
        submitted_request = {address, value, write};
        request_live = 1'b1;
        PADDR = address;
        PWDATA = value;
        PWRITE = write;
        PSEL = 1'b1;
        PENABLE = 1'b0;
        @(negedge PCLK);
        PENABLE = 1'b1;
    endtask

    task automatic transfer(input logic [11:0] address,
                            input logic write,
                            input logic [31:0] value,
                            input logic expected_error,
                            input bit hold_select,
                            output logic [31:0] response);
        begin : await_response
            start_access(address, write, value);
            for (int cycle = 0; cycle < 256; cycle++) begin
                @(posedge PCLK);
                if (PREADY) begin
                    if (target_completed != source_completed + 1)
                        $fatal(1, "Source completed before matching target transaction at 0x%03h", address);
                    if (PSLVERR !== expected_error)
                        $fatal(1, "Address 0x%03h: PSLVERR=%b, expected %b", address, PSLVERR, expected_error);
                    response = PRDATA;
                    source_completed++;
                    if (PSLVERR) source_errors++;
                    request_live = 1'b0;
                    if (!hold_select) begin
                        @(negedge PCLK);
                        PSEL = 1'b0;
                        PENABLE = 1'b0;
                    end
                    disable await_response;
                end
                source_wait_cycles++;
            end
            $fatal(1, "Timed out waiting for APB response at 0x%03h", address);
        end
    endtask

    task automatic write_apb(input logic [11:0] address,
                             input logic [31:0] value,
                             input logic expected_error,
                             input bit hold_select);
        logic [31:0] unused_response;
        transfer(address, 1'b1, value, expected_error, hold_select, unused_response);
    endtask

    task automatic read_check(input logic [11:0] address,
                              input logic [31:0] expected,
                              input logic expected_error,
                              input bit hold_select);
        logic [31:0] observed;
        transfer(address, 1'b0, 32'd0, expected_error, hold_select, observed);
        if (observed !== expected)
            $fatal(1, "APB read 0x%03h: got 0x%08h, expected 0x%08h", address, observed, expected);
    endtask

    task automatic wait_status(input logic [11:0] address,
                               input logic [31:0] mask,
                               input logic [31:0] expected,
                               input int max_polls,
                               output logic [31:0] status);
        begin : await_status
            for (int poll = 0; poll < max_polls; poll++) begin
                transfer(address, 1'b0, 32'd0, 1'b0, 1'b0, status);
                if ((status & mask) === expected) disable await_status;
            end
            $fatal(1, "Status polling timed out at 0x%03h, last value 0x%08h", address, status);
        end
    endtask

    task automatic check_source_reset_release;
        @(posedge PCLK);
        #1ps;
        if (PRESETN !== 1'b0) $fatal(1, "Source reset released before its second clock edge");
        @(posedge PCLK);
        #1ps;
        if (PRESETN !== 1'b1) $fatal(1, "Source reset did not release on its second clock edge");
    endtask

    task automatic abort_read_in_access;
        start_access(12'h100, 1'b0, 32'd0);
        // Stop after the target sampled SETUP and before the first ACCESS edge.
        for (int cycle = 0; cycle < 256 && dst_clock_enabled; cycle++) begin
            @(negedge PERIPH_CLK);
            if (dut.peripheral_psel && dut.peripheral_penable) dst_clock_enabled = 1'b0;
        end
        if (dst_clock_enabled || !target_in_access)
            $fatal(1, "Never reached the target ACCESS phase for reset test");
        repeat (4) begin
            @(posedge PCLK);
            if (PREADY || target_completed != source_completed)
                $fatal(1, "Outstanding read completed while the target clock was paused");
        end

        @(negedge PCLK);
        RSTN = 1'b0;
        PSEL = 1'b0;
        PENABLE = 1'b0;
        request_live = 1'b0;
        aborted++;
        #1ps;
        if (dut.peripheral_reset_n !== 1'b0 || PRESETN !== 1'b0)
            $fatal(1, "Reset did not assert asynchronously in both domains");
        repeat (4) @(negedge PCLK);
        RSTN = 1'b1;
        check_source_reset_release();
        repeat (2) @(negedge PCLK);
        if (dut.peripheral_reset_n !== 1'b0)
            $fatal(1, "Target reset released without target clock edges");

        dst_clock_enabled = 1'b1;
        @(posedge PERIPH_CLK);
        #1ps;
        if (dut.peripheral_reset_n !== 1'b0)
            $fatal(1, "Target reset released before its second clock edge");
        @(posedge PERIPH_CLK);
        #1ps;
        if (dut.peripheral_reset_n !== 1'b1)
            $fatal(1, "Target reset did not release on its second clock edge");
        repeat (2) @(negedge PERIPH_CLK);
        if (dut.peripheral_psel || target_completed != source_completed)
            $fatal(1, "Aborted request reappeared after reset");
    endtask

    initial begin : exercise_peripherals
        logic [31:0] status;
        repeat (5) @(negedge PCLK);
        RSTN = 1'b1;
        check_source_reset_release();
        repeat (4) @(negedge PERIPH_CLK);

        // Contiguous SETUP/ACCESS pairs keep PSEL high across target changes.
        write_apb(12'h100, 32'h0123_4567, 1'b0, 1'b1);
        write_apb(12'h1fc, 32'h89ab_cdef, 1'b0, 1'b1);
        read_check(12'h100, 32'h0123_4567, 1'b0, 1'b1);
        read_check(12'h1fc, 32'h89ab_cdef, 1'b0, 1'b1);
        write_apb(12'h003, 32'h0000_0083, 1'b0, 1'b1);
        write_apb(12'h000, 32'h0000_000f, 1'b0, 1'b1);
        write_apb(12'h001, 32'h0000_0000, 1'b0, 1'b1);
        read_check(12'h000, 32'h0000_000f, 1'b0, 1'b1);
        write_apb(12'h003, 32'h0000_0003, 1'b0, 1'b1);
        read_check(12'h003, 32'h0000_0003, 1'b0, 1'b0);

        read_check(12'h101, 32'd0, 1'b1, 1'b1);
        read_check(12'h200, 32'd0, 1'b1, 1'b1);
        write_apb(12'h084, 32'hffff_ffff, 1'b1, 1'b1);
        read_check(12'h080, 32'd0, 1'b1, 1'b0);

        // Start UART loopback and MBIST together, then independently check both.
        write_apb(12'h000, 32'h0000_00a6, 1'b0, 1'b1);
        write_apb(12'h080, 32'd1, 1'b0, 1'b1);
        read_check(12'h084, 32'd1, 1'b0, 1'b1);
        read_check(12'h100, 32'd0, 1'b1, 1'b1);
        write_apb(12'h080, 32'd1, 1'b1, 1'b0);
        wait_status(12'h005, 32'h0000_0001, 32'h0000_0001, 128, status);
        if ((status & 32'h0000_000c) !== 32'd0)
            $fatal(1, "Serial loopback produced unexpected framing/parity error: %h", status);
        read_check(12'h000, 32'h0000_00a6, 1'b0, 1'b0);
        wait_status(12'h084, 32'h0000_0002, 32'h0000_0002, 384, status);
        if (status !== 32'd2) $fatal(1, "MBIST did not finish cleanly: %h", status);
        read_check(12'h100, 32'd0, 1'b0, 1'b1);
        read_check(12'h1fc, 32'd0, 1'b0, 1'b0);

        write_apb(12'h100, 32'h5aa5_b84e, 1'b0, 1'b0);
        abort_read_in_access();
        read_check(12'h084, 32'd0, 1'b0, 1'b1);
        read_check(12'h100, 32'h5aa5_b84e, 1'b0, 1'b1);
        write_apb(12'h1fc, 32'hfedc_ba98, 1'b0, 1'b1);
        read_check(12'h1fc, 32'hfedc_ba98, 1'b0, 1'b0);

        repeat (5) @(negedge PERIPH_CLK);
        if (source_completed != target_completed || source_errors != target_errors ||
            target_setups != source_completed + aborted || aborted != 1 ||
            target_wait_cycles < 6 || source_wait_cycles <= target_wait_cycles)
            $fatal(1, "Mismatched source/target accounting or missing APB waits");
        $display("APB_CDC_TEST_PASS src_half_ns=%0d dst_half_ns=%0d phase_ns=%0d source_completed=%0d target_completed=%0d target_setups=%0d source_wait_cycles=%0d target_wait_cycles=%0d errors=%0d aborted=%0d uart_loopback=1 mbist_done=1",
                 src_half_ns, dst_half_ns, phase_ns, source_completed, target_completed,
                 target_setups, source_wait_cycles, target_wait_cycles, source_errors, aborted);
        $finish;
    end

    initial begin
        repeat (30000) @(posedge PCLK);
        $fatal(1, "APB CDC simulation watchdog expired");
    end
endmodule
