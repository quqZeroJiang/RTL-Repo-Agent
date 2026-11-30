#!/usr/bin/env python3
"""Rebuild instrumented benches from the vendored official files, not DUT RTL."""
from pathlib import Path
import argparse
import difflib
import hashlib
import json
import re
import shutil

ROOT = Path(__file__).resolve().parents[1]
RESOURCES = {
    "cordic": {"tb_cordic.v": "Des/cordic_core/cordic/tb_cordic.v"},
    "fpu": {"fpu_TB.v": "Des/double_fpu/fpu/fpu_TB.v"},
    "i2c_master_top": {
        "tst_bench_top.v": "Src/i2c/bench/verilog/tst_bench_top.v",
        "wb_master_model.v": "Src/i2c/bench/verilog/wb_master_model.v",
        "i2c_slave_model.v": "Src/i2c/bench/verilog/i2c_slave_model.v",
        "timescale.v": "Src/i2c/rtl/verilog/timescale.v",
    },
    "mips_16_core_top": {
        "mips_16_core_top_tb_0.v": "Des/mips_16/mips_16_core_top/mips_16_core_top_tb_0.v",
        "test1.prog": "Des/mips_16/mips_16_core_top/test1.prog",
        "test2.prog": "Des/mips_16/mips_16_core_top/test2.prog",
        "test1.asm": "Des/mips_16/mips_16_core_top/test1.asm",
        "test2.asm": "Des/mips_16/mips_16_core_top/test2.asm",
    },
}
NAMES = {"cordic": "cordic_testbench.sv", "fpu": "fpu_testbench.sv",
         "i2c_master_top": "i2c_master_testbench.sv"}
PATCHES = {
    "cordic": ["Remove the include of DUT cordic.v; select the existing PIPELINE/ROTATE/RADIAN_16 configuration with compiler defines.",
               "Rename the testbench/DUT instance for diagnostics; preserve all nonblocking assignments, table entries, sampling positions and the original signed error comparison.",
               "Replace printing with zero-delay records and append finish/reporting after the original final clock sequence."],
    "fpu": ["Rename the testbench/DUT instance; retain the original 1ps timescale, all delays, input assignments and 50 comparisons.",
            "Replace result printing with zero-delay records; do not wait for ready. Replace the final finish with a checked summary."],
    "i2c_master_top": ["Fix missing parentheses, malformed replication, and duplicate task argument declarations.",
                       "Replace the two conflicting Wishbone ACK drivers with an address-selected ACK mux; leave all 61 bus accesses unchanged.",
                       "Retain resolved open-drain nets, pullups, force/release stretch, 600ns path delays and the four-byte slave array.",
                       "Record the original five functional comparisons without advancing simulation time.",
                       "Mirror the six existing slave specify checks procedurally because Icarus ignores timing checks. Preserve original event order, including the STA-to-STO order of the rule commented as tbuf."],
    "mips_16_core_top": ["Exception: retain the existing external-PC-cycle and corresponding software-result checks, not the original hierarchical state-printing bench.",
                          "Keep both original instruction images; retain the existing checking derivatives. No new extended programs are enabled."],
}


def change(text, old, new, count=1):
    assert text.count(old) == count, (old, text.count(old), count)
    return text.replace(old, new)


def recorder(prefix, expected, watchdog):
    return '''
// Diagnostic instrumentation: no delays in either comparison task.
reg [63:0] observed_value_dut=0, observed_value_ref=0;
integer checks_done=0, failures=0, timing_checks_done=0, timing_failures=0;
task automatic record_check(input string id, input string signal_name,
    input [63:0] actual, expected_value, mask, input integer tolerance,
    input passed);
begin
    checks_done=checks_done+1;
    observed_value_dut=actual & mask; observed_value_ref=expected_value & mask;
    $display("PREFIX_OBSERVATION {\\"check_index\\":%0d,\\"check_id\\":\\"%s\\",\\"signal\\":\\"%s\\",\\"time_tick\\":%0d,\\"actual\\":\\"%016h\\",\\"expected\\":\\"%016h\\"}", checks_done,id,signal_name,test_time.ticks(),actual,expected_value);
    if (passed !== 1'b1 || (^actual === 1'bx)) begin
        failures=failures+1;
        $display("PREFIX_FAILURE {\\"check_index\\":%0d,\\"case_id\\":1,\\"check_id\\":\\"%s\\",\\"signal\\":\\"%s\\",\\"time_tick\\":%0d,\\"actual\\":\\"%016h\\",\\"expected\\":\\"%016h\\",\\"mask\\":\\"%016h\\",\\"tolerance\\":%0d}",checks_done,id,signal_name,test_time.ticks(),actual,expected_value,mask,tolerance);
    end
    $display("PREFIX_CHECK_DONE %0d",checks_done);
end
endtask
task automatic record_timing(input string id, input [63:0] elapsed_ps, minimum_ps);
begin
    timing_checks_done=timing_checks_done+1;
    observed_value_dut=elapsed_ps; observed_value_ref=minimum_ps;
    $display("PREFIX_TIMING_OBSERVATION {\\"check_id\\":\\"%s\\",\\"time_tick\\":%0d,\\"elapsed_ps\\":%0d,\\"minimum_ps\\":%0d}",id,test_time.ticks(),elapsed_ps,minimum_ps);
    if (elapsed_ps < minimum_ps) begin
        failures=failures+1; timing_failures=timing_failures+1;
        $display("PREFIX_FAILURE {\\"check_index\\":%0d,\\"case_id\\":1,\\"check_id\\":\\"%s\\",\\"signal\\":\\"serial_timing\\",\\"time_tick\\":%0d,\\"actual\\":\\"%016h\\",\\"expected\\":\\"%016h\\",\\"mask\\":\\"ffffffffffffffff\\",\\"tolerance\\":0,\\"comparison\\":\\"minimum_interval_ps\\"}",checks_done,id,test_time.ticks(),elapsed_ps,minimum_ps);
    end
end
endtask
task automatic finish_run;
begin
    $display("PREFIX_SUMMARY {\\"checks\\":%0d,\\"failures\\":%0d,\\"timing_checks\\":%0d,\\"timing_failures\\":%0d}",checks_done,failures,timing_checks_done,timing_failures);
    if(checks_done==EXPECTED && failures==0) $display("PREFIX_TEST_PASS");
    $finish;
end
endtask
initial begin $dumpfile("wave.vcd"); $dumpvars(0,tb); end
initial begin #WATCHDOG; $display("PREFIX_INPUT_ERROR watchdog"); $finish; end
'''.replace("PREFIX", prefix).replace("EXPECTED", str(expected)).replace("WATCHDOG", str(watchdog))


TIME_HELPER = '''
module __chipverilog_tb_time;
    timeunit 1ps;
    timeprecision 1ps;
    function automatic time ticks(); ticks=$time; endfunction
endmodule
'''


def instrument(text, prefix, expected, watchdog):
    text = change(text, "module tb", "module tb", 1)
    # Insert immediately after the portless testbench declaration.
    text, n = re.subn(r"(module tb\s*(?:\(\s*\))?\s*;)",
                       r"\1\n  __chipverilog_tb_time test_time();", text, count=1)
    assert n == 1
    pos = text.index("endmodule")
    return text[:pos] + recorder(prefix, expected, watchdog) + text[pos:] + TIME_HELPER


def cordic(raw):
    s = change(raw, '`include "cordic.v"', '// DUT sources are compiled separately; configuration is supplied with -D.')
    s = change(s, 'cordic UUT', 'cordic dut')
    old = '''      if (ex > 10 || ey > 10)
        $display("Angle: %d  sin = %f  cos = %f        errors %d %d",j,ry,rx,ey,ex);    
      else
        $display("Angle: %d  sin = %f  cos = %f",j,ry,rx);    '''
    s = change(s, old, '''      record_check("original_cos","x_o",lx,x[j],64'h1ffff,10,!(ex > 10));
      record_check("original_sin","y_o",ly,y[j],64'h1ffff,10,!(ey > 10));''')
    s = change(s, '    #1 clock <= ~clock;\nend', '    #1 clock <= ~clock;\n  finish_run();\nend')
    return instrument(s, 'CORDIC', 182, 10000)


def fpu(raw):
    s = change(raw, 'module fpu_tb;', 'module tb;')
    s = change(s, 'fpu UUT', 'fpu dut')
    pattern = r'if \(out==64\x27h([0-9A-Fa-f]+)\)\s*\$display\([^;]+;\s*else\s*\$display\([^;]+;'
    s, n = re.subn(pattern, lambda m: 'record_check("original_result","out",out,64\'h'+m[1]+',64\'hffffffffffffffff,0,(out==64\'h'+m[1]+'));', s)
    assert n == 50
    s = change(s, '// end of paste\n$finish;', '// end of paste\nfinish_run();')
    return instrument(s, 'FPU', 50, 100000000)


def timing_monitor():
    # Same events/thresholds as the original slave specify block, not an I2C
    # standards checker. Specifically, do not reverse the original tbuf rule.
    return '''
// Equivalent observers for the six ORIGINAL specify timing checks.
time mon_scl_rise, mon_scl_fall, mon_start;
time mon_now;
reg mon_have_rise=0, mon_have_fall=0, mon_have_start=0;
reg mon_have_sta_pulse=0;
time mon_sta_pulse;
always @(posedge scl) begin
    mon_now=tb.test_time.ticks();
    if(mon_have_fall) tb.record_timing("official_scl_low",mon_now-mon_scl_fall,4700000);
    mon_scl_rise=mon_now; mon_have_rise=1;
end
always @(negedge scl) begin
    mon_now=tb.test_time.ticks();
    if(mon_have_rise) tb.record_timing("official_scl_high",mon_now-mon_scl_rise,4000000);
    if(mon_have_start) tb.record_timing("official_start_hold",mon_now-mon_start,4000000);
    mon_scl_fall=mon_now; mon_have_fall=1;
end
always @(negedge sda) if(scl===1'b1) begin
    mon_now=tb.test_time.ticks();
    if(mon_have_rise) tb.record_timing("official_start_setup",mon_now-mon_scl_rise,4700000);
    mon_start=mon_now; mon_have_start=1;
end
always @(posedge sda) if(scl===1'b1) begin
    mon_now=tb.test_time.ticks();
    if(mon_have_rise) tb.record_timing("official_stop_setup",mon_now-mon_scl_rise,4000000);
end
always @(posedge tst_sta) begin mon_sta_pulse=tb.test_time.ticks(); mon_have_sta_pulse=1; end
always @(posedge tst_sto) if(mon_have_sta_pulse)
    tb.record_timing("official_tbuf_sta_to_sto",tb.test_time.ticks()-mon_sta_pulse,4700000);
'''


def i2c(raw, wb, slave):
    s = change(raw, '`include "timescale.v"', '`include "originals/timescale.v"')
    s = change(s, 'module tst_bench_top();', 'module tb;')
    s = s.replace('tst_bench_top', 'tb')
    s = change(s, 'wb_master_model #(8, 32 u0 (', 'wb_master_model #(8, 32) u0 (')
    s = change(s, 'repeat(1 @(posedge clk);', 'repeat(1) @(posedge clk);')
    s = change(s, "{{8'd8}{stb0}}", '{8{stb0}}')
    s = change(s, "{{8'd8}{stb1}}", '{8{stb1}}')
    s = change(s, 'wire ack;', 'wire ack, ack0, ack1;\n\tassign ack=(stb0 & ack0) | (stb1 & ack1);')
    s = change(s, 'i2c_master_top i2c_top (', 'i2c_master_top dut (')
    assert s.count('.wb_ack_o(ack)') == 2
    s = s.replace('.wb_ack_o(ack)', '.wb_ack_o(ack0)', 1).replace('.wb_ack_o(ack)', '.wb_ack_o(ack1)', 1)
    for value in ['a5','5a']:
        pat = r'if\(qq !== 8\x27h'+value+r'\)\s*\$display\([^;]+;\s*else\s*\$display\([^;]+;'
        s, n = re.subn(pat, 'record_check("original_readback","wb_dat_o",qq,8\'h'+value+',255,0,(qq === 8\'h'+value+'));', s)
        assert n == 1
    s = change(s, 'if(!q[7])\n\t        $display("\\nERROR: Expected NACK, received ACK\\n");',
                'record_check("original_invalid_address_nack","wb_dat_o",q[7],1,1,0,(q[7] === 1\'b1));')
    s = change(s, '\t      $finish;', '\t      finish_run();')
    s = instrument(s, 'I2C', 5, 20000000)
    wb = change(wb, '`include "timescale.v"', '`include "originals/timescale.v"')
    wb = change(wb, 'input   delay;\n\tinteger delay;', 'input integer delay;', 3)
    wb = change(wb, 'if (d_exp !== q)\n\t\t\t$display("Data compare error. Received %h, expected %h at time %t", q, d_exp, $time);',
                'tb.record_check("original_register_read","wb_dat_o",q,d_exp,255,0,(d_exp === q));')
    slave = change(slave, '`include "timescale.v"', '`include "originals/timescale.v"')
    slave = change(slave, '(rw && (mem_adr <= 15 );', '(rw && (mem_adr <= 15 ));')
    slave = change(slave, 'endmodule', timing_monitor()+'\nendmodule')
    return s+'\n'+wb+'\n'+slave


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--import-from', type=Path, help='Import original TB resources from a ChipVerilog checkout (never imports DUT RTL).')
    args = parser.parse_args()
    for task, resources in RESOURCES.items():
        directory = ROOT/'rtl_dataset'/task/'verify_test'
        originals = directory/'originals'; originals.mkdir(exist_ok=True)
        if args.import_from:
            for name, relative in resources.items():
                shutil.copyfile(args.import_from/relative, originals/name)
        texts = {name: (originals/name).read_text() for name in resources}
        if task == 'cordic': adapted = cordic(texts['tb_cordic.v'])
        elif task == 'fpu': adapted = fpu(texts['fpu_TB.v'])
        elif task == 'i2c_master_top': adapted = i2c(texts['tst_bench_top.v'],texts['wb_master_model.v'],texts['i2c_slave_model.v'])
        else: adapted = None
        if adapted is not None:
            (directory/NAMES[task]).write_text(adapted)
            raw = '\n'.join(texts.values())
            diff = ''.join(difflib.unified_diff(raw.splitlines(True), adapted.splitlines(True), fromfile='official-resources', tofile=NAMES[task]))
            (originals/'adaptation.patch').write_text(diff)
        metadata = dict(baseline_kind='mips16_external_adapter' if adapted is None else 'official_adapted',
                        patch_version='official-tb-restore-v2', modifications=PATCHES[task],
                        sources={name:dict(path=relative,sha256=hashlib.sha256((originals/name).read_bytes()).hexdigest()) for name,relative in resources.items()})
        calibration = directory/'CALIBRATION.json'
        if calibration.is_file():
            data = json.loads(calibration.read_text())
            metadata['calibration'] = {key:data[key] for key in ['classification','status','failures']}
        protected = [*originals.glob('*')]
        protected = [p for p in protected if p.is_file() and p.name!='manifest.json']
        if adapted is not None: protected.append(directory/NAMES[task])
        if calibration.is_file(): protected.append(calibration)
        metadata['resources']={str(p.relative_to(directory)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(protected)}
        (originals/'manifest.json').write_text(json.dumps(metadata,indent=2)+'\n')
        doc = '# Testbench provenance\n\nBaseline: `'+metadata['baseline_kind']+'`. Patch version: `'+metadata['patch_version']+'`.\n\n'
        doc += 'Official files are preserved byte-for-byte under `originals/`; `manifest.json` records their hashes. No reference DUT RTL is included.\n\n'
        doc += '\n'.join('- '+p for p in PATCHES[task])+'\n'
        (directory/'PROVENANCE.md').write_text(doc)
        print(task, metadata['baseline_kind'])


if __name__ == '__main__':
    main()
