// SPDX-License-Identifier: MIT
class uart_rx_concurrent_overload_test extends base_test;
  `uvm_component_utils(uart_rx_concurrent_overload_test)

  localparam int RETAINED_FRAMES = 17;
  localparam int ROUNDS = 2;
  localparam bit [7:0] FIRST_PAYLOAD = 8'h40;
  localparam bit [7:0] RECOVERY_SENTINEL = 8'hd3;
  uvm_tlm_analysis_fifo #(uart_seq_item) pin_observed;
  int unsigned pin_frames, observed_overlaps, drops_expected;

  function new(string name, uvm_component parent);
    super.new(name,parent);
    pin_observed=new("pin_observed",this);
  endfunction

  function void connect_phase(uvm_phase phase);
    super.connect_phase(phase);
    env.uart.rx_monitor.ap.connect(pin_observed.analysis_export);
  endfunction

  function uart_seq_item check_pin_frame(bit [7:0] payload);
    uart_seq_item observed;
    if(!pin_observed.try_get(observed) || observed==null)
      `uvm_fatal("RX_CONCURRENT_MONITOR",$sformatf("No passive RX frame for %02h",payload))
    if(observed.data!==payload || observed.parity_error || observed.framing_error || observed.aborted)
      `uvm_error("RX_CONCURRENT_MONITOR",$sformatf("expected=%02h observed=%02h parity=%b framing=%b aborted=%b",
        payload,observed.data,observed.parity_error,observed.framing_error,observed.aborted))
    pin_frames++;
    return observed;
  endfunction

  task send_and_check_pin(bit [7:0] payload);
    inject(payload);
    void'(check_pin_frame(payload));
  endtask

  task check_rbr(bit [7:0] expected);
    logic [31:0] observed;
    rd(0,observed);
    if(observed!=={24'b0,expected})
      `uvm_error("RX_CONCURRENT_RBR",$sformatf("expected=%02h observed=%08h",expected,observed))
  endtask

  task wait_pin_start();
    for(int i=0;i<cfg.bit_cycles;i++) begin
      @(posedge vif.clk);
      if(env.uart.rx_monitor.vif.rx===1'b0) return;
    end
    `uvm_fatal("RX_CONCURRENT_START","No falling RX start in the scheduled frame window")
  endtask

  task read_while_new_frame_is_received(int round, bit [7:0] payload, bit [7:0] rbr_expected);
    uart_seq_item observed;
    time rbr_time;
    int unsigned earlier_checks=env.sb.rx_checked;
    fork
      inject(payload);
      begin
        wait_pin_start();
        // Complete the RBR read in the incoming frame's data bits.
        clocks(2*cfg.bit_cycles);
        check_rbr(rbr_expected);
      end
    join
    observed=check_pin_frame(payload);
    rbr_time=env.sb.last_checked_rbr_time;
    if(env.sb.rx_checked!=earlier_checks+1 ||
       rbr_time<=observed.start_time || rbr_time>=observed.end_time)
      `uvm_error("RX_CONCURRENT_WINDOW",$sformatf("round=%0d start_ns=%0d rbr_ns=%0d stop_ns=%0d checked=%0d",
        round,observed.start_time,rbr_time,observed.end_time,env.sb.rx_checked-earlier_checks))
    else begin
      observed_overlaps++;
      `uvm_info("RX_CONCURRENT_OVERLAP",$sformatf("round=%0d frame=%02h rbr=%02h rx_start_ns=%0d rbr_complete_ns=%0d rx_stop_center_ns=%0d",
        round,payload,rbr_expected,observed.start_time,rbr_time,observed.end_time),UVM_LOW)
    end
  endtask

  task scenario();
    env.sb.min_tx_checks=0;
    env.sb.min_rx_checks=RETAINED_FRAMES+2*ROUNDS+1;
    expect_bits(5,1,0);
    for(int i=0;i<RETAINED_FRAMES;i++) send_and_check_pin(FIRST_PAYLOAD+8'(i));

    for(int i=0;i<ROUNDS;i++) begin
      env.sb.begin_rx_overload_burst(1);
      send_and_check_pin(8'h9b+8'(i));
      send_and_check_pin(8'ha5+8'(i));
      env.sb.end_rx_overload_burst();
      if(env.sb.rx_overload_pin_frames!=2 || env.sb.rx_overload_drop_expected!=2)
        `uvm_error("RX_CONCURRENT_DROP",$sformatf("round=%0d pin_frames=%0d expected_drops=%0d",
          i+1,env.sb.rx_overload_pin_frames,env.sb.rx_overload_drop_expected))
      drops_expected+=env.sb.rx_overload_drop_expected;

      // The dropped frames have ended and RX is high. This first idle read
      // releases the held byte before the next real start edge.
      expect_bits(5,1,1);
      check_rbr(FIRST_PAYLOAD+8'(2*i));
      clocks(cfg.bit_cycles);
      read_while_new_frame_is_received(i+1,8'hb1+8'(2*i),FIRST_PAYLOAD+8'(2*i+1));
      send_and_check_pin(8'hb2+8'(2*i));
    end

    for(int i=2*ROUNDS;i<RETAINED_FRAMES;i++) begin
      expect_bits(5,1,1);
      check_rbr(FIRST_PAYLOAD+8'(i));
    end
    for(int i=0;i<2*ROUNDS;i++) begin
      expect_bits(5,1,1);
      check_rbr(8'hb1+8'(i));
    end
    expect_bits(5,1,0);
    clocks(2*cfg.bit_cycles);
    expect_bits(5,1,0);
    send_and_check_pin(RECOVERY_SENTINEL);
    expect_bits(5,1,1);
    check_rbr(RECOVERY_SENTINEL);
    expect_bits(5,1,0);

    if(pin_observed.used()!=0 || pin_frames!=RETAINED_FRAMES+4*ROUNDS+1 || drops_expected!=2*ROUNDS ||
       env.sb.rx_checked!=RETAINED_FRAMES+2*ROUNDS+1 || observed_overlaps!=ROUNDS)
      `uvm_error("RX_CONCURRENT_COUNTS",$sformatf("pin_frames=%0d unconsumed=%0d rbr_checked=%0d dropped_expected=%0d overlaps=%0d",
        pin_frames,pin_observed.used(),env.sb.rx_checked,drops_expected,observed_overlaps))
    `uvm_info("RX_CONCURRENT_SUMMARY",$sformatf("pin_frames=%0d rbr_checked=%0d dropped_expected=%0d overlaps=%0d recovery=%02h",
      pin_frames,env.sb.rx_checked,drops_expected,observed_overlaps,RECOVERY_SENTINEL),UVM_LOW)
  endtask
endclass
