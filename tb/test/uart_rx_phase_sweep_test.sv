// SPDX-License-Identifier: MIT
class uart_rx_phase_sweep_test extends base_test;
  `uvm_component_utils(uart_rx_phase_sweep_test)

  // tb_top runs a 10 ns PCLK. Phase zero references a falling PCLK edge.
  localparam int unsigned CLOCK_PS = 10000;
  int unsigned accepted, rejected, recovery;

  function new(string name, uvm_component parent);
    super.new(name, parent);
  endfunction

  task check_empty();
    expect_irq(0);
    expect_iir(8'hc1);
    expect_bits(5, 32'h0d, 0);
    if (env.sb.expected_rx.size() != 0)
      `uvm_error("RX_PHASE_PENDING", "Pin monitor has an unexpected queued frame")
  endtask

  task check_byte(bit [7:0] expected);
    logic [31:0] data;
    int unsigned before_read = env.sb.rx_checked;

    expect_irq(1);
    expect_iir(8'hc8);
    expect_bits(5, 32'h0d, 1);
    rd(0, data);
    if (data !== {24'b0, expected} || env.sb.rx_checked != before_read + 1)
      `uvm_error("RX_PHASE_DATA", $sformatf("Expected=%02h actual=%08h compare delta=%0d", expected,
                 data, env.sb.rx_checked - before_read))
    check_empty();
  endtask

  task check_sample(int unsigned phase_ps, int unsigned width_ps);
    uart_send_seq seq = uart_send_seq::type_id::create("phased_start");
    int unsigned first_sample_ps, low_samples;
    int unsigned before_stimulus = env.sb.rx_checked;
    bit should_accept, irq_seen = 0;

    // Count rising PCLK samples strictly inside the low pulse. At these even
    // bit periods the receiver's calibrated midpoint uses the next sample
    // after half a bit's worth of low samples. The synchronizer delays both
    // edges by the same number of clocks in this digital model.
    first_sample_ps = (CLOCK_PS / 2 + CLOCK_PS - phase_ps) % CLOCK_PS;
    low_samples = (width_ps - first_sample_ps + CLOCK_PS - 1) / CLOCK_PS;
    should_accept = (low_samples > cfg.bit_cycles / 2);

    seq.value = 8'hff; // A high tail prevents a second falling edge after rejection.
    seq.start_phase_ps = phase_ps;
    seq.start_low_ps = width_ps;
    fork
      seq.start(env.uart.sqr);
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

    if (should_accept) begin
      check_byte(8'hff);
      accepted++;
    end else begin
      if (irq_seen || env.sb.rx_checked != before_stimulus)
        `uvm_error("RX_PHASE_REJECT", "Rejected start caused an IRQ or a receive comparison")
      check_empty();
      rejected++;
    end
    `uvm_info("RX_PHASE_SAMPLE",
              $sformatf("bit_cycles=%0d phase_ps=%0d width_ps=%0d low_samples=%0d outcome=%s",
                        cfg.bit_cycles, phase_ps, width_ps, low_samples,
                        should_accept ? "ACCEPT" : "REJECT"), UVM_LOW)
  endtask

  task sweep_period(int unsigned bit_cycles);
    int unsigned phases_ps[4] = '{1500, 4000, 6500, 9000};
    int width_offsets_ps[5] = '{-5000, 0, 5000, 10000, 15000};
    int unsigned order[20];
    bit [7:0] sentinel;

    configure(8, 0, 1, bit_cycles - 1);
    wr(2, 0);
    wr(1, 5);
    check_empty();
    foreach (order[i])
      order[i] = i;
    for (int unsigned i = $size(order) - 1; i > 0; i--) begin
      int unsigned other = $urandom_range(i, 0);
      int unsigned tmp = order[i];
      order[i] = order[other];
      order[other] = tmp;
    end
    foreach (order[i]) begin
      int signed width_ps = int'(bit_cycles * CLOCK_PS / 2) + width_offsets_ps[order[i] % 5];
      check_sample(phases_ps[order[i] / 5], int'(width_ps));
    end
    // Use a normal start and exercise data edges after each pulse sweep.
    sentinel = {1'b0, 6'($urandom_range(63, 0)), 1'b1};
    inject(sentinel);
    check_byte(sentinel);
    recovery++;
    `uvm_info("RX_PHASE_RECOVERY", $sformatf("bit_cycles=%0d byte=%02h", bit_cycles, sentinel), UVM_LOW)
  endtask

  task scenario();
    env.sb.min_tx_checks = 0;
    sweep_period(32);
    sweep_period(48);
    if (accepted != 20 || rejected != 20 || recovery != 2 || env.sb.rx_checked != accepted + recovery)
      `uvm_error("RX_PHASE_COUNTS", "Pulse grid totals or scoreboard comparison count differ")
    `uvm_info("RX_PHASE_SWEEP", $sformatf("points=%0d accepted=%0d rejected=%0d recovery=%0d compared=%0d",
              accepted + rejected, accepted, rejected, recovery, env.sb.rx_checked), UVM_LOW)
  endtask
endclass
