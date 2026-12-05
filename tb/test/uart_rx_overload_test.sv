class uart_rx_overload_test extends base_test;
  `uvm_component_utils(uart_rx_overload_test)

  localparam int BURST_FRAMES = 24;
  localparam int RETAINED_FRAMES = 17;
  localparam bit [7:0] FIRST_PAYLOAD = 8'h40;
  localparam bit [7:0] RECOVERY_SENTINEL = 8'hd3;

  function new(string name,uvm_component parent); super.new(name,parent); endfunction

  task scenario();
    env.sb.min_tx_checks=0;
    env.sb.min_rx_checks=RETAINED_FRAMES+1;
    expect_bits(5,1,0);
    env.sb.begin_rx_overload_burst();
    for(int i=0;i<BURST_FRAMES;i++) inject(FIRST_PAYLOAD+8'(i));
    env.sb.end_rx_overload_burst();
    if(env.sb.rx_overload_pin_frames!=BURST_FRAMES ||
       env.sb.rx_overload_drop_expected!=BURST_FRAMES-RETAINED_FRAMES ||
       env.sb.max_rx_pending!=RETAINED_FRAMES || env.sb.rx_checked!=0)
      `uvm_error("RX_OVERLOAD_COUNTS",$sformatf("pin_frames=%0d dropped_expected=%0d max_pending=%0d early_reads=%0d",
        env.sb.rx_overload_pin_frames,env.sb.rx_overload_drop_expected,env.sb.max_rx_pending,env.sb.rx_checked))

    // Check the known payload order independently of the monitor-driven queue.
    for(int i=0;i<RETAINED_FRAMES;i++) begin
      expect_bits(5,1,1);
      expect_bits(0,32'hffff_ffff,{24'b0,FIRST_PAYLOAD+8'(i)});
    end
    expect_bits(5,1,0);
    clocks(2*cfg.bit_cycles);
    expect_bits(5,1,0);

    inject(RECOVERY_SENTINEL);
    expect_bits(5,1,1);
    expect_bits(0,32'hffff_ffff,{24'b0,RECOVERY_SENTINEL});
    expect_bits(5,1,0);
    if(env.sb.rx_checked!=RETAINED_FRAMES+1)
      `uvm_error("RX_OVERLOAD_RECOVERY",$sformatf("expected %0d RX comparisons, actual=%0d",RETAINED_FRAMES+1,env.sb.rx_checked))
  endtask
endclass
