`timescale 1ns/1ps
// Adaptation of Des/mips_16/mips_16_core_top/mips_16_core_top_tb_0.v:
// preserve test1/test2 program inputs; replace internal ROM loading with the
// specified program.hex input and internal register/RAM printing with software
// checking branches. Observe only the top-level pc, allowing execution stalls.
// The scoreboard and automatic verdict below are added evaluator code.
module tb;
    __chipverilog_tb_time test_time();
    logic clk=0, rst=0;
    always #5 clk=!clk;
    wire [7:0] pc;
    mips_16_core_top dut (.*);
    wire [7:0] pc_dut=pc;
    logic [7:0] pc_ref=0;
    logic [31:0] observed_value_dut=0, observed_value_ref=0;
    logic check_valid=0;
    integer check_index=0, failures=0, transitions_done=0, reset_checks=0;
    integer current_case=0, current_epoch=0, trace_index=0, current_cycle=0;
    integer count, fd, scanned, next_pc, reset_at, epochs, stall_cycles;
    logic [7:0] previous_pc;
    string trace_file;

    task automatic finish_run;
        $display("MIPS16_SUMMARY {\"checks\":%0d,\"failures\":%0d,\"transitions_done\":%0d,\"epochs\":%0d,\"reset_checks\":%0d,\"cycles\":%0d}",
            check_index,failures,transitions_done,current_epoch,reset_checks,current_cycle);
        if(failures==0) $display("MIPS16_TEST_PASS");
        $finish;
    endtask

    task automatic check_value(input string name,input logic [7:0] actual,input logic [7:0] expected);
        check_index++; check_valid=1;
        observed_value_dut={24'b0,actual};observed_value_ref={24'b0,expected};
        #0.001;
        if(actual!==expected) begin
            failures++;
            $display("MIPS16_FAILURE {\"case_id\":%0d,\"epoch\":%0d,\"trace_index\":%0d,\"cycle\":%0d,\"check_id\":\"%s\",\"signal\":\"pc\",\"time_tick\":%0d,\"actual\":\"%08x\",\"expected\":\"%08x\",\"mask\":\"000000ff\"}",
                current_case,current_epoch,trace_index,current_cycle,name,test_time.ticks(),observed_value_dut,observed_value_ref);
            repeat(3) @(posedge clk);
            finish_run();
        end
        check_valid=0;#0.001;
    endtask

    task automatic reset_core;
        @(negedge clk);#1;rst=1;
        #1;check_value("asynchronous_reset",pc,0);reset_checks++;
        repeat(3) begin
            @(posedge clk);#1;check_value("held_reset",pc,0);reset_checks++;
        end
        @(negedge clk);rst=0;
    endtask

    task automatic run_epoch(input integer wanted);
        fd=$fopen(trace_file,"r");
        if(!fd) begin $display("MIPS16_INPUT_ERROR trace open");$finish;end
        scanned=$fscanf(fd,"%d\n",next_pc);
        if(scanned!=1 || next_pc!=0) begin $display("MIPS16_INPUT_ERROR initial PC");$finish;end
        trace_index=0;previous_pc=0;stall_cycles=0;
        for(integer i=1;i<wanted;i++) begin
            trace_index=i;
            scanned=$fscanf(fd,"%d\n",next_pc);
            if(scanned!=1) begin $display("MIPS16_INPUT_ERROR short trace");$finish;end
            pc_ref=8'(next_pc);
            do begin
                @(posedge clk);#1;current_cycle++;
                if(pc==previous_pc) begin
                    stall_cycles++;
                    if(stall_cycles>32) check_value("forward_progress",pc,pc_ref);
                end else begin
                    check_value("fetch_path",pc,pc_ref);
                    transitions_done++;stall_cycles=0;
                end
                previous_pc=pc;
                @(negedge clk);#1;
                check_value("registered_pc",pc,previous_pc);
            end while(stall_cycles!=0);
        end
        $fclose(fd);
        $display("MIPS16_EPOCH_DONE %0d %0d %0d",current_case,current_epoch,wanted-1);
    endtask

    initial begin
        $timeformat(-12,0,"",1);$dumpfile("wave.vcd");$dumpvars(0,tb);
        if(!$value$plusargs("TRACE=%s",trace_file) || !$value$plusargs("COUNT=%d",count) ||
           !$value$plusargs("CASE=%d",current_case) || !$value$plusargs("RESET_AT=%d",reset_at)) begin
            $display("MIPS16_INPUT_ERROR arguments");$finish;
        end
        reset_core();
        if(reset_at>0) begin
            current_epoch=1;run_epoch(reset_at);
            reset_core();
            current_epoch=2;run_epoch(count);
        end else begin current_epoch=1;run_epoch(count);end
        finish_run();
    end
    initial begin #2000000;$display("MIPS16_INPUT_ERROR watchdog");$finish;end
endmodule

// Adapter-only clock: return raw VCD ticks without real-to-integer rounding.
module __chipverilog_tb_time;
    timeunit 1ps;
    timeprecision 1ps;
    function automatic time ticks();
        return $time;
    endfunction
endmodule
