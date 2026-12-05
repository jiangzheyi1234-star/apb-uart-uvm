// SPDX-License-Identifier: MIT
class uart_rx_baud_tolerance_test extends base_test;
  `uvm_component_utils(uart_rx_baud_tolerance_test)

  localparam int PCLK_PS = 10000;
  localparam int MAX_OFFSET_PCT = 8;
  typedef enum {CORRECT, DATA_MISMATCH, FRAME_ERROR, NO_RX} outcome_t;
  int unsigned outcomes[4]='{default:0};
  int unsigned nominal_points=0, recoveries=0;
  local longint unsigned observed_start_ps;

  function new(string name, uvm_component parent);
    super.new(name,parent);
  endfunction

  task check_pin_frame(bit [7:0] payload, int phase_ps, int tx_ps);
    virtual uart_if pin=env.uart.rx_monitor.vif;
    bit verified=0;
    // Check each physical transition with a separate pin observer, rather than
    // asking the nominal-rate UART Monitor to decode an off-rate waveform.
    fork
      begin
        fork
          begin
            logic previous, next_value;
            longint unsigned observed_ps, expected_ps;
            @(negedge pin.rx);
            observed_start_ps=longint'($realtime / 1ps);
            if(observed_start_ps % PCLK_PS != phase_ps)
              `uvm_error("RX_BAUD_PIN",$sformatf("Unexpected phase: expected=%0d ps start=%0d ps",phase_ps,observed_start_ps))
            previous=0;
            for(int slot=1;slot<=9;slot++) begin
              next_value=(slot==9) ? 1'b1 : payload[slot-1];
              if(next_value!==previous) begin
                @(pin.rx);
                observed_ps=longint'($realtime / 1ps);
                expected_ps=observed_start_ps+longint'(slot)*tx_ps;
                if(pin.rx!==next_value || observed_ps!=expected_ps)
                  `uvm_error("RX_BAUD_PIN",$sformatf("slot=%0d expected=%b@%0d ps observed=%b@%0d ps",
                    slot,next_value,expected_ps,pin.rx,observed_ps))
              end
              previous=next_value;
            end
            verified=1;
          end
          clocks((10*tx_ps+PCLK_PS-1)/PCLK_PS+6);
        join_any
        disable fork;
      end
    join
    if(!verified)
      `uvm_fatal("RX_BAUD_PIN", "Timed transmitter did not complete the expected pin transitions")
  endtask

  task check_idle_rx();
    expect_bits(5,32'hffff_ffff,32'h60);
    expect_irq(0);
    if(env.sb.expected_rx.size()!=0)
      `uvm_error("RX_BAUD_IDLE", "Nominal scoreboard contains unexpected RX data")
  endtask

  task measure_point(int offset_pct, int phase_ps, bit [7:0] payload);
    int nominal_ps=int'(cfg.bit_cycles)*PCLK_PS;
    int baud_ratio=100+offset_pct;
    // Offset applies to baud rate. Positive offset has a shorter TX period.
    int tx_ps=(nominal_ps*100+baud_ratio/2)/baud_ratio;
    uart_send_seq seq=uart_send_seq::type_id::create("timed_rx");
    logic [31:0] lsr, rbr;
    outcome_t outcome;

    env.sb.begin_rx_baud_measurement();
    seq.value=payload;
    seq.start_phase_ps=phase_ps;
    seq.tx_bit_period_ps=tx_ps;
    fork
      seq.start(env.uart.sqr);
      check_pin_frame(payload,phase_ps,tx_ps);
    join
    // The drive sequence includes one idle bit. Two more nominal periods
    // allow the receiver and its monitor to settle before we record the LSR.
    clocks(2*cfg.bit_cycles);
    rd(5,lsr);
    rbr=0;
    if((lsr & 32'hffff_fff6)!==32'h60 || (lsr[3] && !lsr[0]))
      `uvm_error("RX_BAUD_STATUS",$sformatf("Invalid 8N1 status in this fixture: LSR=%08h",lsr))
    if(lsr[0]===1'b1) begin
      rd(0,rbr);
      if(lsr[3]) outcome=FRAME_ERROR;
      else if(rbr!=={24'b0,payload}) outcome=DATA_MISMATCH;
      else outcome=CORRECT;
    end else
      outcome=NO_RX;
    env.sb.end_rx_baud_measurement(lsr,rbr);
    if(offset_pct==0) begin
      nominal_points++;
      if(outcome!=CORRECT)
        `uvm_error("RX_BAUD_NOMINAL",$sformatf("phase_ps=%0d payload=%02h outcome=%s",phase_ps,payload,outcome.name()))
    end
    outcomes[outcome]++;
    `uvm_info("RX_BAUD_SAMPLE",$sformatf("bit_cycles=%0d nominal_ps=%0d tx_ps=%0d offset_pct=%0d phase_ps=%0d payload=%02h lsr=%02h rbr=%02h rbr_valid=%0d start_ps=%0d rbr_complete_ps=%0d outcome=%s",
      cfg.bit_cycles,nominal_ps,tx_ps,offset_pct,phase_ps,payload,lsr[7:0],rbr[7:0],lsr[0],
      observed_start_ps,env.sb.rx_baud_rbr_time_ps,outcome.name()),UVM_LOW)
    check_idle_rx();
  endtask

  task sweep_rate(int bit_cycles, bit [7:0] alternative_payload, bit [7:0] recovery_payload);
    int phases_ps[4]='{1500,4000,6500,9000};
    int unsigned before_recovery;
    logic [31:0] rbr;

    configure(8,0,1,bit_cycles-1);
    check_idle_rx();
    for(int offset_pct=-MAX_OFFSET_PCT;offset_pct<=MAX_OFFSET_PCT;offset_pct++)
      foreach(phases_ps[index]) begin
        measure_point(offset_pct,phases_ps[index],8'h55);
        measure_point(offset_pct,phases_ps[index],alternative_payload);
      end

    // Exercise the regular stimulus, Monitor and Scoreboard again after the
    // last excursion. This observation remains outside characterization.
    before_recovery=env.sb.rx_checked;
    inject(recovery_payload);
    expect_bits(5,32'hffff_ffff,32'h61);
    rd(0,rbr);
    if(rbr!=={24'b0,recovery_payload} || env.sb.rx_checked!=before_recovery+1)
      `uvm_error("RX_BAUD_RECOVERY",$sformatf("payload=%02h rbr=%08h",recovery_payload,rbr))
    check_idle_rx();
    recoveries++;
    `uvm_info("RX_BAUD_RECOVERY",$sformatf("bit_cycles=%0d payload=%02h rbr=%02h",bit_cycles,recovery_payload,rbr[7:0]),UVM_LOW)
  endtask

  task scenario();
    bit [7:0] alternative_payload=8'haa ^ (8'h01 << $urandom_range(6,1));
    int unsigned points;
    env.sb.min_tx_checks=0;
    env.sb.min_rx_checks=2;
    sweep_rate(32,alternative_payload,8'hd3);
    sweep_rate(48,alternative_payload,8'h3c);
    points=outcomes[CORRECT]+outcomes[DATA_MISMATCH]+outcomes[FRAME_ERROR]+outcomes[NO_RX];
    if(points!=272 || nominal_points!=16 || recoveries!=2 || env.sb.rx_checked!=2)
      `uvm_error("RX_BAUD_COUNTS", "Baud grid, zero-offset controls or nominal recovery counts differ")
    `uvm_info("RX_BAUD_SWEEP",$sformatf("points=%0d correct=%0d data_mismatch=%0d frame_error=%0d no_rx=%0d nominal=%0d recovery=%0d",
      points,outcomes[CORRECT],outcomes[DATA_MISMATCH],outcomes[FRAME_ERROR],outcomes[NO_RX],nominal_points,recoveries),UVM_LOW)
  endtask
endclass
