// SPDX-License-Identifier: MIT
class uart_rx_glitch_test extends base_test;
  `uvm_component_utils(uart_rx_glitch_test)

  function new(string name, uvm_component parent);
    super.new(name, parent);
  endfunction

  task check_short_start(int unsigned low_cycles);
    uart_send_seq seq = uart_send_seq::type_id::create("short_start");
    int unsigned frame_cycles;
    bit irq_seen = 0;

    seq.start_glitch_cycles = low_cycles;
    frame_cycles = (1 + cfg.data_bits + int'(cfg.parity_en) + cfg.stop_bits) * cfg.bit_cycles;
    fork
      begin
        seq.start(env.uart.sqr);
        // A falsely accepted start also gets enough time to reach the FIFO.
        clocks(frame_cycles);
      end
      begin
        forever begin
          @(posedge vif.clk);
          #1ps;
          if (env.uart.driver.vif.irq !== 1'b0)
            irq_seen = 1;
        end
      end
    join_any
    disable fork;

    if (irq_seen)
      `uvm_error("RX_GLITCH_IRQ", $sformatf("%0d-cycle pulse raised IRQ", low_cycles))
    expect_iir(8'hc1);
    expect_bits(5, 32'h0d, 0); // No RX data, parity error or framing error.
    if (env.sb.max_rx_pending != 0)
      `uvm_error("RX_GLITCH_FRAME", $sformatf("%0d-cycle pulse decoded as a frame", low_cycles))
  endtask

  task scenario();
    logic [31:0] data;
    localparam bit [7:0] SENTINEL = 8'ha6;

    env.sb.min_tx_checks = 0;
    wr(2, 0); // RX interrupt threshold is one byte.
    wr(1, 5); // Enable RX data and line-status interrupts.
    expect_irq(0);
    expect_iir(8'hc1);

    check_short_start(1);
    check_short_start(cfg.bit_cycles / 4);
    check_short_start(cfg.bit_cycles / 2 - 1);

    inject(SENTINEL);
    expect_irq(1);
    expect_iir(8'hc8);
    expect_bits(5, 32'h0d, 1);
    rd(0, data);
    if (data !== {24'b0, SENTINEL} || env.sb.rx_checked != 1 || env.sb.max_rx_pending != 1)
      `uvm_error("RX_GLITCH_RECOVERY", $sformatf("RBR=%08h compared=%0d pending_peak=%0d", data,
                 env.sb.rx_checked, env.sb.max_rx_pending))
    expect_irq(0);
    expect_iir(8'hc1);
    expect_bits(5, 32'h0d, 0);
    `uvm_info("RX_GLITCH_CHECKS", $sformatf("Pulse cycles: 1, %0d, %0d. Recovery byte: %02h",
              cfg.bit_cycles / 4, cfg.bit_cycles / 2 - 1, SENTINEL), UVM_LOW)
  endtask
endclass
