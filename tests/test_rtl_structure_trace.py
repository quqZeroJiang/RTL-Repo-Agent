from pathlib import Path

from zerorepo.rtl_impl.rtl_kg.structure import StructureIndex
from zerorepo.rtl_impl.rtl_kg import KnowledgeGraphRTL
from zerorepo.rtl_impl.debug_agent.signal_trace import TraceEngine, InvestigationStore
from zerorepo.rtl_impl.debug_agent.expressions import evaluate, guards


def write_design(root):
    (root / 'top.sv').write_text('''module top(input [7:0] a,b, output y,z);
child u1(.x({a[3:0],b[3:0]}),.y(y)), u2(a,z);
endmodule
''')
    (root / 'child.sv').write_text('''module child(x,y);
input [7:0] x;
output y;
assign y = ^x;
endmodule
''')


def test_ast_connections_and_repeated_instances(tmp_path):
    write_design(tmp_path)
    index = StructureIndex.build(tmp_path, 'top')
    assert set(index.hierarchy) == {'', 'u1', 'u2'}
    inst = index.modules['top']['instances']
    assert len(inst) == 2
    assert inst[0]['connections'][0]['references'] == ['a', 'b']
    assert [c['p'] for c in index.connections('top', inst[1])] == ['x', 'y']
    graph = KnowledgeGraphRTL.build(tmp_path)
    connections = [e for e in graph.edges if e.type.value == 'CONNECTS']
    assert len(connections) == 4
    expr = next(e.target for e in connections if e.props['x'].startswith('{'))
    assert expr.kind().value == 'Expr'
    assert {e.target.node.name for e in graph.edges if e.source.uid == expr.uid} == {'a', 'b'}
    assert all(e.props['direction'] in {'input', 'output'} for e in connections)
    assert {e.props['p'] for e in connections} == {'x', 'y'}


def test_unresolved_elaboration_is_visible(tmp_path):
    (tmp_path / 'top.sv').write_text('''module top(input a, output y);
child #(.W(2)) u(a,y);
endmodule
module child #(parameter W=1)(input a,output y); assign y=a; endmodule
''')
    index = StructureIndex.build(tmp_path, 'top')
    assert index.diagnostics
    assert any('parameter_override' in d['reason'] for d in index.diagnostics)


def test_step_and_cone_preserve_exact_instance_and_bit_mapping(tmp_path):
    write_design(tmp_path)
    engine = TraceEngine(StructureIndex.build(tmp_path, 'top'))
    result = engine.trace('top', 'y', mode='cone', max_depth=5)
    assert any(n['hierarchy_path'] == 'u1' and n['signal'] == 'x' for n in result['nodes'])
    assert all(n['hierarchy_path'] != 'u2' for n in result['nodes'])
    assert any(n['signal'] == 'a' and n['bit_range'] == [3, 0] for n in result['nodes'])
    assert any(n['signal'] == 'b' and n['bit_range'] == [3, 0] for n in result['nodes'])
    assert result['editable_rtl_blocks'][0]['path'].endswith('child.sv')
    ambiguous = engine.trace('child', 'y')
    assert ambiguous['status'] == 'ambiguous_instance'
    step = engine.trace('top', 'y')
    assert step['next_frontier'][0]['hierarchy_path'] == 'u1'
    assert step['next_frontier'][0]['signal'] == 'y'


def test_budget_retains_frontier_and_all_drivers(tmp_path):
    (tmp_path / 'top.sv').write_text('module top(input a,b, output y); assign y=a; assign y=b; endmodule')
    engine = TraceEngine(StructureIndex.build(tmp_path, 'top'))
    result = engine.trace('top', 'y', mode='cone', max_nodes=1, max_candidates=1)
    assert len(result['all_candidates']) == 2
    assert len(result['driver_candidates']) == 1
    assert {n['signal'] for n in result['frontier']} == {'a', 'b'}
    assert result['nodes'][0]['driver_status'] == 'multiple_drivers'


def test_expression_and_guard_semantics():
    assert guards(['a || b'], {'a': '0', 'b': '1'}) is True
    assert evaluate('a ^ b', {'a': '1', 'b': '1'}).bits() == '0'
    assert evaluate('{a[1:0], b[1:0]}', {'a': '1101', 'b': '0010'}).bits() == '0110'
    assert evaluate('a + b', {'a': '1111', 'b': '0001'}, context_width=4).bits() == '0000'
    assert evaluate('a + b', {'a': 'xxxx', 'b': '0001'}) is None
    assert evaluate('f(a)', {'a': '1'}) is None
    assert evaluate('a[i]', {'a': '1010', 'i': '01'}) is None
    assert evaluate('a + b', {'a': '11', 'b': '01'}, signed={'a'}) is None


def test_investigation_merge_restore_and_stale_revision(tmp_path):
    write_design(tmp_path)
    engine = TraceEngine(StructureIndex.build(tmp_path, 'top'))
    store = InvestigationStore(tmp_path / 'private')
    first = store.save_trace(engine.trace('top', 'y'))
    identifier = first['investigation_id']
    second = store.save_trace(engine.trace('child', 'y', hierarchy_path='u1'), identifier)
    assert second['investigation_id'] == identifier
    saved = InvestigationStore(store.root).page(identifier)
    assert saved['totals']['nodes'] == 2
    assert len(saved['edges']) >= 2
    assert store.read('../../private')['status'] == 'not_found'
    changed = TraceEngine(engine.index, revision={'baseline_revision': 2})
    assert store.save_trace(changed.trace('top', 'y'), identifier)['status'] == 'stale_investigation'


def test_accepted_graph_wiring_requires_matching_source_hash(tmp_path):
    write_design(tmp_path)
    graph = KnowledgeGraphRTL.build(tmp_path)
    rows = []
    for module in (n for n in graph.nodes if n.kind().value == 'Module'):
        instances = []
        for edge in graph.edges:
            if edge.source.uid != module.uid or edge.type.value != 'INSTANTIATES':
                continue
            instances.append({'instance': edge.target.to_neo4j_node(), 'connections': [
                c.props for c in graph.edges if c.source.uid == edge.target.uid and c.type.value == 'CONNECTS']})
        rows.append({'module': module.node.name, 'code_hash': module.node.h, 'instances': instances})
    index = StructureIndex.build(tmp_path, 'top')
    index.bind_accepted_graph(rows)
    assert index.structure_source == 'accepted_kg'
    assert index.modules['top']['structure_source'] == 'accepted_kg'
    assert TraceEngine(index).trace('top', 'y')['next_frontier'][0]['hierarchy_path'] == 'u1'
    stale = StructureIndex.build(tmp_path, 'top')
    stale.bind_accepted_graph([{**row, 'code_hash': 'wrong'} for row in rows])
    assert stale.structure_source == 'revision_local_ast'
    assert all(edge.to_neo4j_edge()['type'] == edge.type.value for edge in graph.edges)


def test_lhs_slice_maps_to_rhs_local_lane(tmp_path):
    (tmp_path / 'top.sv').write_text('module top(input [7:0] a,output [15:0] y); assign y[15:8]=a; assign y[7:0]=0; endmodule')
    result = TraceEngine(StructureIndex.build(tmp_path, 'top')).trace('top', 'y', bit_range=[12, 10])
    assert len(result['driver_candidates']) == 1
    assert result['next_frontier'][0]['signal'] == 'a'
    assert result['next_frontier'][0]['bit_range'] == [4, 2]
    assert evaluate('~a', {'a': '1'}, context_width=8).bits() == '11111110'
    assert evaluate("{a + b, 1'b0}", {'a': '1', 'b': '1'}, context_width=8).bits() == '00'
