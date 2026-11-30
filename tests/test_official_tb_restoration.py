"""Check restoration fidelity and reject the previously accepted late output."""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT=Path(__file__).resolve().parents[1]
TASKS={"cordic":"cordic", "fpu":"fpu", "i2c_master_top":"i2c_master"}


def load(task):
    path=ROOT/"rtl_dataset"/task/"verify_test"/(TASKS[task]+"_system_verify.py")
    spec=importlib.util.spec_from_file_location("restored_"+task,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("task",[*TASKS,"mips_16_core_top"])
def test_official_resources_match_recorded_bytes(task):
    directory=ROOT/"rtl_dataset"/task/"verify_test"
    data=json.loads((directory/"originals/manifest.json").read_text())
    for relative,expected in data["resources"].items():
        assert hashlib.sha256((directory/relative).read_bytes()).hexdigest()==expected
    assert not any(name in {"cordic.v","fpu_double.v","i2c_master_top.v","mips_16_core_top.v"} for name in data["sources"])


def test_fpu_original_stimulus_expected_values_and_delays_are_retained():
    d=ROOT/"rtl_dataset/fpu/verify_test"
    old=(d/"originals/fpu_TB.v").read_text();new=(d/"fpu_testbench.sv").read_text()
    assignment=r'^\s*(rst|enable|opa|opb|fpu_op|rmode)\s*=\s*([^;]+);'
    assert re.findall(assignment,old,re.M)==re.findall(assignment,new,re.M)
    expected=re.findall(r'if \(out==64\x27h([0-9a-fA-F]+)\)',old)
    assert expected==re.findall(r'record_check\("original_result","out",out,64\x27h([0-9a-fA-F]+)',new)
    assert len(expected)==50 and 'wait (ready' not in new
    assert new.count('#800000;')==old.count('#800000;')==50
    assert '`timescale 1ps / 1ps' in new


def test_cordic_table_and_nonblocking_stimulus_are_retained():
    d=ROOT/"rtl_dataset/cordic/verify_test"
    a=(d/"originals/tb_cordic.v").read_text();b=(d/"cordic_testbench.sv").read_text()
    pattern=r'([xyz])\[(\d+)\]\s*<=\s*17\x27d(\d+)'
    assert re.findall(pattern,a)==re.findall(pattern,b)
    assert len(re.findall(pattern,b))==273
    assert a.count('#1 clock <=')==b.count('#1 clock <=')
    assert '!(ex > 10)' in b and '!(ey > 10)' in b


def test_i2c_original_bus_operations_and_physical_environment_are_retained():
    d=ROOT/"rtl_dataset/i2c_master_top/verify_test"
    old=(d/"originals/tst_bench_top.v").read_text();new=(d/"i2c_master_testbench.sv").read_text()
    p=r'u0\.wb_(write|read|cmp)\s*\(([^;]+)\);'
    assert re.findall(p,old)==re.findall(p,new)
    assert len(re.findall(p,new))==61
    for clause in ["reg [7:0] mem [3:0]", "pullup p1(scl)", "force scl= 1'b0", "release scl", "(in => out) = (600,600)"]:
        assert clause in new
    assert "stretch_enable" not in new and "sda_low" not in new


@pytest.fixture(scope="module")
def official():
    p=Path.home()/"ChipVerilog/Src"
    if not p.is_dir():pytest.skip("optional local official checkout unavailable")
    return p


def source_copy(task, official, target):
    sets={
        "cordic":("verilog_cordic_core/rtl",["cordic.v"]),
        "fpu":("double_fpu/rtl/verilog",["fpu_double.v","fpu_add.v","fpu_sub.v","fpu_mul.v","fpu_div.v","fpu_round.v","fpu_exceptions.v"]),
        "i2c_master_top":("i2c/rtl/verilog",["i2c_master_top.v","i2c_master_byte_ctrl.v","i2c_master_bit_ctrl.v","i2c_master_defines.v","timescale.v"]),
    }
    folder,names=sets[task];target.mkdir()
    for name in names:shutil.copyfile(official/folder/name,target/name)
    return target


def evaluate(task, source, output):
    m=load(task)
    if not shutil.which(m.default_tool("iverilog")):pytest.skip("Icarus unavailable")
    return m.verify(argparse.Namespace(source_dir=source,output_dir=output,
        iverilog=m.default_tool("iverilog"),vvp=m.default_tool("vvp"),jobs=1,compile_timeout=60,timeout=30))


@pytest.mark.parametrize("task",TASKS)
def test_official_rtl_calibration_and_unchanged_sampling(task,official,tmp_path):
    source=source_copy(task,official,tmp_path/"rtl")
    result=evaluate(task,source,tmp_path/"result")
    assert result["checks_executed"]==result["checks_expected"]
    assert result["baseline_kind"]=="official_adapted"
    if task=="i2c_master_top":
        # The original source itself violates its own specify clauses. Do not
        # hide them to obtain a green positive control.
        assert result["status"]=="function_fail",result
        assert result["timing_complete"] and all(result["timing_rule_counts"].values())
        assert result["timing_failures"]==3
        assert all(f["comparison"]=="minimum_interval_ps" for f in result["failures"])
    else:
        assert result["status"]=="pass",result
        times=[o["time_tick"] for o in result["observations"]]
        assert times==([32000+i*2000 for i in range(91) for _ in range(2)] if task=="cordic"
                       else [840000+i*820000 for i in range(50)])


def test_cordic_error_beyond_original_tolerance_is_rejected(official,tmp_path):
    source=source_copy("cordic",official,tmp_path/"rtl")
    p=source/"cordic.v";text=p.read_text()
    old='assign x_o = x[`ITERATIONS-1];'
    assert old in text
    p.write_text(text.replace(old,'assign x_o = x[`ITERATIONS-1] + 17\'d64;'))
    result=evaluate("cordic",source,tmp_path/"result")
    assert result["status"]=="function_fail"
    assert any(f["check_id"]=="original_cos" for f in result["failures"])


def test_i2c_wrong_readback_is_rejected(official,tmp_path):
    source=source_copy("i2c_master_top",official,tmp_path/"rtl")
    p=source/"i2c_master_top.v";s=p.read_text()
    assert 'wb_dat_o <= #1 rxr;' in s
    p.write_text(s.replace('wb_dat_o <= #1 rxr;',"wb_dat_o <= #1 (rxr ^ 8'h01);"))
    result=evaluate("i2c_master_top",source,tmp_path/"result")
    assert result["status"]=="function_fail"
    assert any(f["check_id"]=="original_readback" for f in result["failures"])


def test_original_timing_conditions_execute_without_simulator_timing_checks(tmp_path):
    spec=importlib.util.spec_from_file_location("tb_builder",ROOT/"scripts/restore_chipverilog_testbenches.py")
    builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
    m=load("i2c_master_top")
    compiler=shutil.which(m.default_tool("iverilog"));runtime=shutil.which(m.default_tool("vvp"))
    if not compiler or not runtime:pytest.skip("Icarus unavailable")
    # Deliberately violate START setup only; all other measured windows meet
    # the original constants. The simulator's ignored $setup cannot mask it.
    text='''`timescale 1ns/1ps
module tb;
reg scl=0,sda=1,tst_sta=0,tst_sto=0;
__chipverilog_tb_time test_time();
integer failed=0;
task record_timing(input string id,input [63:0] elapsed_ps,minimum_ps);
begin
if(elapsed_ps<minimum_ps) begin failed=failed+1;$display("VIOLATION %s",id);end
end
endtask
'''+builder.timing_monitor()+'''
initial begin
#5000;scl=1;#4000;sda=0;tst_sta=1;#4100;scl=0;
#5000;scl=1;#4100;sda=1;#1000;tst_sto=1;#10;
$display("FAILURES %0d",failed);$finish;
end
endmodule
'''+builder.TIME_HELPER
    p=tmp_path/"tb.sv";p.write_text(text)
    c=subprocess.run([compiler,"-g2012","-s","tb","-o",str(tmp_path/"sim"),str(p)],capture_output=True,text=True)
    assert c.returncode==0,c.stderr
    r=subprocess.run([runtime,str(tmp_path/"sim")],capture_output=True,text=True,timeout=10)
    assert 'VIOLATION official_start_setup' in r.stdout and 'FAILURES 1' in r.stdout,r.stdout


def test_delayed_output_is_rejected_at_original_sampling_time(official,tmp_path):
    source=source_copy("fpu",official,tmp_path/"rtl")
    p=source/"fpu_double.v";p.write_text(p.read_text().replace('module fpu(', 'module fpu_official(',1))
    wrapper='''module fpu(input clk,rst,enable,input[1:0]rmode,input[2:0]fpu_op,
input[63:0]opa,opb,output reg[63:0]out,output reg ready,
output reg underflow,overflow,inexact,exception,invalid);
wire[63:0]raw_out;wire raw_ready,u,o,i,e,v;
reg previous_ready,previous_enable;integer remaining;
reg[63:0]saved;reg[4:0]flags;
fpu_official core(clk,rst,enable,rmode,fpu_op,opa,opb,raw_out,raw_ready,u,o,i,e,v);
always @(posedge clk) begin
if(rst) begin
out<=0;ready<=0;underflow<=0;overflow<=0;inexact<=0;exception<=0;invalid<=0;
previous_ready<=0;previous_enable<=0;remaining<=0;saved<=0;flags<=0;
end else begin
previous_ready<=raw_ready;previous_enable<=enable;
if(enable&&!previous_enable) begin ready<=0;remaining<=0;end
else if(raw_ready&&!previous_ready) begin remaining<=20;saved<=raw_out;flags<={u,o,i,e,v};end
else if(remaining>0) begin
remaining<=remaining-1;
if(remaining==1) begin out<=saved;{underflow,overflow,inexact,exception,invalid}<=flags;ready<=1;end
end
end
end
endmodule
'''
    (source/"wrapper.v").write_text(wrapper)
    result=evaluate("fpu",source,tmp_path/"restored")
    assert result["status"]=="function_fail",result
    assert result["first_failure"]["time_tick"]==840000
    # Compare with the actual formerly used adapter when the archived fixture
    # is available. Only the temporary DUT copy is mutated.
    old=ROOT/"rtl_experiments/_batches/20261117T060410Z_58eabc90/inputs/fpu/verify_test/fpu_testbench.sv"
    if old.is_file():
        m=load("fpu");binary=tmp_path/"old_sim"
        c=subprocess.run([m.default_tool("iverilog"),"-g2012","-s","tb","-o",str(binary),str(old),*[str(p) for p in source.glob('*.v')]],capture_output=True,text=True)
        assert c.returncode==0,c.stderr
        r=subprocess.run([m.default_tool("vvp"),str(binary)],cwd=tmp_path,capture_output=True,text=True,timeout=30)
        assert 'FPU_TEST_PASS' in r.stdout,r.stdout[-2000:]


def test_missing_tool_is_an_error_not_a_backend_fallback(tmp_path):
    source=tmp_path/"rtl";source.mkdir();(source/"fpu.v").write_text('module fpu;endmodule')
    m=load("fpu")
    r=m.verify(argparse.Namespace(source_dir=source,output_dir=tmp_path/"out",iverilog="/nonexistent/iverilog",vvp="/nonexistent/vvp"))
    assert r["status"]=="tool_error" and r["checks_executed"]==0
