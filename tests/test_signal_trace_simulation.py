"""Real HDL evidence, deliberately independent of model calls and Neo4j."""
import shutil
import subprocess

import pytest

from zerorepo.rtl_impl.rtl_kg.structure import StructureIndex
from zerorepo.rtl_impl.debug_agent.signal_trace import TraceEngine


@pytest.mark.parametrize('fault', ['connection', 'logic', 'latency'])
def test_three_level_injected_fault_is_in_exact_instance(tmp_path, fault):
    VCDVCD = pytest.importorskip('vcdvcd').VCDVCD
    compiler = shutil.which('verilator')
    if not compiler:
        pytest.skip('Verilator unavailable')
    source = tmp_path / 'rtl'
    source.mkdir()
    actual_input = 'b' if fault == 'connection' else 'a'
    leaf_code = ('assign y = a | b;' if fault == 'logic' else
                 'reg delayed; always @(posedge clk) begin delayed <= a; y <= delayed; end' if fault == 'latency' else
                 'assign y = a;')
    (source / 'leaf.sv').write_text(f'''module leaf(input clk,a,b,output {'reg' if fault == 'latency' else 'wire'} y);
{leaf_code}
endmodule
''')
    (source / 'middle.sv').write_text(f'''module middle(input clk,a,b,output y,z);
leaf u_bad(.clk(clk),.a({actual_input}),.b(b),.y(y));
leaf u_twin(.clk(clk),.a(b),.b(a),.y(z));
endmodule
''')
    (source / 'top.sv').write_text('''module top(input clk,a,b,output y,z);
middle u_mid(.clk(clk),.a(a),.b(b),.y(y),.z(z));
endmodule
''')
    tb = tmp_path / 'tb.sv'
    tb.write_text('''module tb;
reg clk=0,a=0,b=0; wire y,z;
top dut(.clk(clk),.a(a),.b(b),.y(y),.z(z));
initial begin
  $dumpfile("wave.vcd"); $dumpvars(0,tb);
  #2; clk=1; #2; clk=0;
  #1; a=1; b=1; #1; clk=1;
  #1; clk=0; b=0;
  #3; $finish;
end
endmodule
''')
    built = subprocess.run([compiler, '--binary', '--timing', '--trace', '-Wno-fatal',
        '--top-module', 'tb', '--Mdir', str(tmp_path / 'obj'),
        *(str(p) for p in source.glob('*.sv')), str(tb)], cwd=tmp_path,
        capture_output=True, text=True, timeout=120)
    assert built.returncode == 0, built.stdout + built.stderr
    run = subprocess.run([str(tmp_path / 'obj' / 'Vtb')], cwd=tmp_path,
                         capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stdout + run.stderr
    vcd = VCDVCD(str(tmp_path / 'wave.vcd'))
    engine = TraceEngine(StructureIndex.build(source, 'top'), vcd)
    at = 7 if fault == 'connection' else 6
    golden = '0' if fault == 'logic' else '1'
    assert engine.sample('', 'y', at) != golden
    result = engine.trace('top', 'y', at, golden, mode='cone', max_depth=9)
    assert any(c['code_ref']['path'].endswith('leaf.sv') and c['hierarchy_path'] == 'u_mid.u_bad'
               for c in result['all_candidates'])
    assert not any(n['hierarchy_path'].startswith('u_mid.u_twin') for n in result['nodes'])
    assert {'child_output_boundary', 'local_rhs'} <= {e['relation'] for e in result['edges']}
    if fault == 'connection':
        assert any(n['signal'] == 'b' and n['hierarchy_path'] == 'u_mid' for n in result['nodes'])
    if fault == 'latency':
        assert any(n['time'] < at for n in result['nodes'])


def test_clock_reset_hold_and_branch_priority(tmp_path):
    VCDVCD = pytest.importorskip('vcdvcd').VCDVCD
    (tmp_path / 'top.sv').write_text('''module top(input clk,rst,en,d,output reg q);
always @(posedge clk or negedge rst) begin
 if (!rst) q <= 1'b0;
 else if (en) q <= d;
end
endmodule
''')
    wave = tmp_path / 'w.vcd'
    wave.write_text('''$timescale 1ns $end
$scope module tb $end
$scope module dut $end
$var wire 1 ! clk $end
$var wire 1 " rst $end
$var wire 1 # en $end
$var wire 1 $ d $end
$var wire 1 % q $end
$upscope $end
$upscope $end
$enddefinitions $end
#0
0!
1"
1#
1$
0%
#5
1!
1%
#7
0#
#10
0!
#15
1!
#17
0"
0%
''')
    engine = TraceEngine(StructureIndex.build(tmp_path, 'top'), VCDVCD(str(wave)))
    reset = engine.trace('top', 'q', 17)
    assert any(c['event'] == (17, 'rst', True) and c['guard_result'] is True
               and c['evaluated_rhs'] == '0' for c in reset['all_candidates'])
    held = engine.trace('top', 'q', 15)
    assert any(f['relation'] == 'previous_state' and f['time'] == 14 for f in held['frontier'])
    edge = engine.trace('top', 'q', 5, sampling_mode='edge_active')
    assert edge['observed_value'] == '0'
    assert any(c['classification'] == 'sampling_unresolved' for c in edge['all_candidates'])


def test_case_and_blocking_order_are_not_guessed(tmp_path):
    VCDVCD = pytest.importorskip('vcdvcd').VCDVCD
    (tmp_path / 'top.sv').write_text('''module top(input [1:0] s, input a,b,output reg y);
reg t;
always @* begin
 t=a;
 case(s)
  0,1: y=t;
  2: y=b;
  default: y=~t;
 endcase
end
endmodule
''')
    class Wave:
        signals = ['tb.dut.s', 'tb.dut.a', 'tb.dut.b', 'tb.dut.y', 'tb.dut.t']
        def __getitem__(self, signal):
            from types import SimpleNamespace
            return SimpleNamespace(tv=[(0, {'s': '11', 'a': '1', 'b': '1', 'y': '0', 't': '0'}[signal.rsplit('.', 1)[1]])])
    engine = TraceEngine(StructureIndex.build(tmp_path, 'top'), Wave())
    result = engine.trace('top', 'y', 1)
    active = [c for c in result['all_candidates'] if c['guard_result'] is True]
    assert len(active) == 1
    assert active[0]['evaluated_rhs'] == '0'  # t=a, not the deliberately stale sampled t
    assert active[0]['classification'] == 'lhs_matches_rhs_continue_upstream'
