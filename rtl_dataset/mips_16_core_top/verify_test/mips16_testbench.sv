`timescale 1ns/1ps
// Exercise original programs and compare the specified execution timing using
// only top-level ports. Internal module partitioning and naming are unrestricted.
module tb;
    __chipverilog_tb_time test_time();
    logic clk=0, rst=0;
    always #5 clk=!clk;
    wire [7:0] pc;
    mips_16_core_top dut (.*);
    wire [7:0] pc_dut=pc;
    logic [7:0] pc_ref=0;
    logic [63:0] observed_value_dut=0, observed_value_ref=0;
    logic check_valid=0;
    integer check_index=0, failures=0, transitions_done=0, reset_checks=0;
    integer current_case=0, current_epoch=0, trace_index=0, current_cycle=0;
    integer count, fd, scanned, next_pc, reset_at, epochs, stall_cycles;
    integer pipeline_checks=0, pipeline_cycles=0;
    logic [7:0] previous_pc;
    string trace_file;

    task automatic finish_run;
        $display("MIPS16_SUMMARY {\"checks\":%0d,\"failures\":%0d,\"transitions_done\":%0d,\"epochs\":%0d,\"reset_checks\":%0d,\"cycles\":%0d,\"pipeline_checks\":%0d,\"pipeline_cycles\":%0d}",
            check_index,failures,transitions_done,current_epoch,reset_checks,current_cycle,pipeline_checks,pipeline_cycles);
        if(failures==0) $display("MIPS16_TEST_PASS");
        $finish;
    endtask

    task automatic check_word(input string name,input string signal_name,
                              input logic [63:0] actual,input logic [63:0] expected,
                              input logic [63:0] mask);
        check_index++; check_valid=1;
        observed_value_dut=actual&mask;observed_value_ref=expected&mask;
        #0.001;
        if((actual&mask)!==(expected&mask)) begin
            failures++;
            $display("MIPS16_FAILURE {\"case_id\":%0d,\"epoch\":%0d,\"trace_index\":%0d,\"cycle\":%0d,\"check_id\":\"%s\",\"signal\":\"%s\",\"time_tick\":%0d,\"actual\":\"%016x\",\"expected\":\"%016x\",\"mask\":\"%016x\"}",
                current_case,current_epoch,trace_index,current_cycle,name,signal_name,test_time.ticks(),observed_value_dut,observed_value_ref,mask);
            repeat(3) @(posedge clk);
            finish_run();
        end
        check_valid=0;#0.001;
    endtask

    task automatic check_value(input string name,input logic [7:0] actual,input logic [7:0] expected);
        check_word(name,"pc",{56'b0,actual},{56'b0,expected},64'hff);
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
        integer expected_cycles;
        scanned=$fscanf(fd,"%d\n",expected_cycles);
        if(scanned!=1 || expected_cycles<wanted-1 || expected_cycles>33*(wanted-1)) begin
            $display("MIPS16_INPUT_ERROR cycle count");$finish;
        end
        trace_index=0;previous_pc=0;
        for(integer i=0;i<expected_cycles;i++) begin
            scanned=$fscanf(fd,"%d\n",next_pc);
            if(scanned!=1) begin $display("MIPS16_INPUT_ERROR short cycle trace");$finish;end
            pc_ref=8'(next_pc);
            @(posedge clk);#1;current_cycle++;pipeline_cycles++;pipeline_checks++;
            check_value("pipeline_pc",pc,pc_ref);
            if(pc!=previous_pc) begin transitions_done++;trace_index++;end
            previous_pc=pc;
            @(negedge clk);#1;
            check_value("registered_pc",pc,previous_pc);
        end
        if(trace_index!=wanted-1) begin $display("MIPS16_INPUT_ERROR transition count");$finish;end
        $display("MIPS16_EPOCH_DONE %0d %0d %0d",current_case,current_epoch,wanted-1);
    endtask

    initial begin
        $timeformat(-12,0,"",1);$dumpfile("wave.vcd");$dumpvars(0,tb);
        if(!$value$plusargs("TRACE=%s",trace_file) || !$value$plusargs("COUNT=%d",count) ||
           !$value$plusargs("CASE=%d",current_case) || !$value$plusargs("RESET_AT=%d",reset_at)) begin
            $display("MIPS16_INPUT_ERROR arguments");$finish;
        end
        fd=$fopen(trace_file,"r");
        if(!fd) begin $display("MIPS16_INPUT_ERROR trace open");$finish;end
        reset_core();
        if(reset_at>0) begin
            current_epoch=1;run_epoch(reset_at);
            reset_core();
            current_epoch=2;run_epoch(count);
        end else begin current_epoch=1;run_epoch(count);end
        $fclose(fd);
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
