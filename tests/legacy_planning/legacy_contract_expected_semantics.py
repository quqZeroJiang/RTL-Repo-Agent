"""Code-independent temporal scopes, packed layouts and complete child bindings."""
import json
import shutil
from types import SimpleNamespace

import pytest

from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import (
    BehaviorRelation, ElementPermutation, ExpectedFragmentContract, ModuleContractBundle,
    PackedLayout, RefinementWorkState, SymbolBinding,
)
from zerorepo.rtl_impl.module_planner.utils.contract_behavior import permutation_expression, run_behavior_checks
from zerorepo.rtl_impl.module_planner.utils.contract_expectations import check_expected_consistency
from zerorepo.rtl_impl.module_planner.utils.contract_refinement import consume_bindings, consume_relations
from zerorepo.rtl_impl.module_planner.utils.generation_contracts import specification_context, load_bundle, _seal


def temporal_bundle():
    symbols = [SymbolBinding(name=n, width=str(w), direction=d) for n,w,d in [
        ('clk',1,'input'),('rst',1,'input'),('load',1,'input'),('advance',1,'input'),
        ('d',8,'input'),('next_d',8,'input'),('q',8,'output')]]
    common = dict(kind='state_update', target='q', clock='clk', edge='posedge',
                  reset='rst', reset_active=0, reset_kind='asynchronous', reset_value="8'h00")
    relations = [BehaviorRelation(id='reset', obligation_id='RESET', expression="8'h00", applies_when='!rst', **common),
        BehaviorRelation(id='load', obligation_id='LOAD', expression='d', applies_when='rst && load', **common),
        BehaviorRelation(id='advance', obligation_id='ADVANCE', expression='next_d', applies_when='rst && !load && advance', **common),
        BehaviorRelation(id='hold', obligation_id='HOLD', expression='q', guard="1'b0", applies_when='rst && !load && !advance', **common)]
    return ModuleContractBundle(module='storage', source_fingerprint='spec', symbols=symbols,
        tasks=[ExpectedFragmentContract(task_id='T', relations=relations)])


real = pytest.mark.skipif(not shutil.which('verilator'), reason='Verilator unavailable')


@real
def test_real_expected_consistency_catches_old_reset_hold_conflict(tmp_path):
    b=temporal_bundle()
    old=b.tasks[0].relations[:2]
    old[0].applies_when="1'b1"
    old[0].guard='!rst'
    old[1].applies_when="1'b1"
    old[1].guard='rst && load'
    conflicts,evidence=check_expected_consistency(b,old,tmp_path/'conflict',vectors=16)
    assert conflicts == [['reset','load']], evidence
    assert not evidence['tool_errors']
    b=temporal_bundle()
    conflicts,evidence=check_expected_consistency(b,b.tasks[0].relations,tmp_path/'compatible',vectors=16)
    assert not conflicts and not evidence['tool_errors']
    assert all(p['result']['status']=='pass' for p in evidence['pairs'])


@real
def test_real_partial_reset_load_advance_hold_and_wrong_hold(tmp_path):
    b=temporal_bundle()
    code='''module storage(input clk,rst,load,advance,input [7:0] d,next_d,output reg [7:0] q);
    always @(posedge clk or negedge rst)
      if (!rst) q<=0; else if (load) q<=d; else if (advance) q<=next_d;
    endmodule'''
    results,errors=run_behavior_checks(b,code,tmp_path/'good',phase='test',vectors=16,cycles=32)
    assert not errors and all(i.status=='pass' for i in results), [i.model_dump() for i in results]
    results,errors=run_behavior_checks(b,code.replace('q<=next_d;',"q<=next_d; else q<=8'hff;"),
                                      tmp_path/'bad_hold',phase='test',vectors=16,cycles=32)
    assert not errors
    assert next(i for i in results if i.id=='hold').status=='fail'
    assert all(i.status=='pass' for i in results if i.id!='hold')


@real
def test_real_never_applicable_rule_is_unknown(tmp_path):
    b=temporal_bundle()
    b.tasks[0].relations=[b.tasks[0].relations[1]]
    b.tasks[0].relations[0].applies_when="1'b0"
    code='module storage(input clk,rst,load,advance,input [7:0] d,next_d,output reg [7:0] q); always @(posedge clk or negedge rst) if(!rst) q<=0; else q<=d; endmodule'
    items,errors=run_behavior_checks(b,code,tmp_path,phase='test',vectors=4,cycles=4)
    assert not errors and items[0].status=='unknown' and '0 checks' in items[0].message


def matrix_bundle(rows=4,columns=4,bits=8):
    layout=PackedLayout(rows=rows,columns=columns,element_bits=bits,order='column_major',first_element='msb',
        source_refs=['G0001'],evidence=[{'block_id':'G0001','quote':'column-major MSB first'}])
    symbols=[SymbolBinding(name=n,width=str(rows*columns*bits),direction=d,layout=layout,driver_owner='T' if d=='output' else '')
             for n,d in [('a','input'),('y','output')]]
    r=BehaviorRelation(id='R',obligation_id='O',kind='combinational',target='y',expression='',
        permutation=ElementPermutation(source='a',axis='rows',offsets=list(range(rows))))
    b=ModuleContractBundle(module='matrix',source_fingerprint='s',symbols=symbols,
        tasks=[ExpectedFragmentContract(task_id='T',obligation_ids=['O'],may_write=['y'],relations=[r])])
    r.expression=permutation_expression(r,b)
    return b,r


def test_column_major_permutation_uses_coordinates_instead_of_contiguous_rows():
    b,r=matrix_bundle()
    slices=r.expression.strip('{}').split(', ')
    # Output byte 1 = (row=1,column=0) comes from byte 5 = (row=1,column=1).
    assert slices[:4]==['a[127:120]','a[87:80]','a[47:40]','a[7:0]']
    assert len(set(slices))==16
    _,r=matrix_bundle(2,3,4)
    assert r.expression=='{a[23:20], a[11:8], a[15:12], a[3:0], a[7:4], a[19:16]}'


@real
def test_real_column_major_permutation_rejects_row_major_candidate(tmp_path):
    b, _ = matrix_bundle(2, 3, 4)
    # Independent six-element fixture: [r0c0,r1c0,r0c1,r1c1,r0c2,r1c2].
    correct = '{a[23:20], a[11:8], a[15:12], a[3:0], a[7:4], a[19:16]}'
    wrong = '{a[23:20], a[19:16], a[15:12], a[7:4], a[3:0], a[11:8]}'
    code = 'module matrix(input [23:0] a,output [23:0] y); assign y=EXPRESSION; endmodule'
    items, errors = run_behavior_checks(b, code.replace('EXPRESSION', correct), tmp_path/'correct',
                                        phase='layout', vectors=16)
    assert not errors and items[0].status == 'pass'
    items, errors = run_behavior_checks(b, code.replace('EXPRESSION', wrong), tmp_path/'wrong',
                                        phase='layout', vectors=16)
    assert not errors and items[0].status == 'fail'
    assert 'first sample:' in items[0].message


def test_permutation_rejects_handwritten_wrong_word_mapping_but_keeps_other_relation():
    b,r=matrix_bundle()
    t=b.tasks[0]
    specs={'blocks':[{'block_id':'S1','text':'rotate rows left by row index'}],
           'context_blocks':[{'block_id':'G0001','text':'column-major MSB first'}]}
    base={'kind':'combinational','target':'y','permutation':r.permutation.model_dump(),
          'source_refs':['S1','G0001'],'evidence':[{'block_id':'S1','quote':'rotate rows left by row index'},
          {'block_id':'G0001','quote':'column-major MSB first'}]}
    state=RefinementWorkState(input_fingerprint='s')
    consume_relations({'obligations':[{'obligation_id':'O','relations':[{'key':1,**base},
        {'key':2,**base,'expression':'a'}]}]},state,b,t,SimpleNamespace(spec_refs=['S1']),specs)
    assert len(state.accepted['relations'])==1 and len(state.pending['relations'])==1
    assert 'layout-derived' in state.issues[0].message


def test_layout_grounding_and_shape_are_checked_item_by_item():
    b,r=matrix_bundle()
    b.symbols[1].driver_owner='T'
    specs={'context_blocks':[{'block_id':'G0001','text':'column-major MSB first'}]}
    a=b.symbols[0].model_dump()
    bad={**b.symbols[1].model_dump(),'width':'64'}
    state=RefinementWorkState(input_fingerprint='s')
    consume_bindings({'symbols':[a,bad]},state,b,specs)
    assert 'a' in state.accepted['symbols'] and 'y' in state.pending['symbols']
    assert any('layout shape' in i.message for i in state.issues)


def test_child_control_output_cannot_disappear_behind_complete_confirmation():
    b=ModuleContractBundle(module='parent',source_fingerprint='s',
        tasks=[ExpectedFragmentContract(task_id='INST',process_kind='instance')],
        child_interfaces=[{'module':'child','ports':[{'name':'control','width':'1','direction':'output'}]}])
    state=RefinementWorkState(input_fingerprint='s')
    consume_bindings({'symbols':[],'tasks':[{'task_id':'INST','binding_complete':True}]},state,b)
    assert any(i.code=='missing_child_connection' for i in state.issues)
    consume_bindings({'symbols':[{'name':'child_control','width':'1','direction':'internal',
        'declaration_owner':'INST','driver_owner':'INST'}], 'connections':[
        {'module':'child','port':'control','signal':'child_control','task_id':'INST'}]},state,b)
    assert not state.issues and len(state.accepted['connections'])==1


def test_skeleton_owned_port_declarations_are_canonical_without_granting_permission():
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import apply_bindings
    b = ModuleContractBundle(module='ports',source_fingerprint='s',
        tasks=[ExpectedFragmentContract(task_id='T')],symbols=[SymbolBinding(name='a',direction='input')])
    state = RefinementWorkState(input_fingerprint='s')
    consume_bindings({'symbols':[{'name':'a','direction':'input','width':'1','declaration_owner':'T'}],
        'tasks':[{'task_id':'T','binding_complete':True}]}, state, b)
    apply_bindings(b,state)
    assert not state.issues and b.tasks[0].binding_complete
    assert not b.tasks[0].may_declare and not b.tasks[0].may_write
    assert any(e.get('normalization')=='port_declaration_owner' for e in state.events)


def test_single_named_port_ast_ambiguity_is_resolved_only_with_child_boundary():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    code='module parent; wire net; child u(.o(net)); endmodule'
    unknown=analyze_rtl(code,full_module=True)
    assert not unknown.complete and any('ambiguity' in d for d in unknown.diagnostics)
    known=analyze_rtl(code,full_module=True,child_interfaces={'child':[{'name':'o','width':'1','direction':'output'}]})
    assert known.complete and known.instances[0]['ports']=={'o':'net'}
    assert known.writes==['net'] and known.assignments[0].line==1


def test_original_context_is_available_without_modifying_planning(tmp_path):
    source=tmp_path/'spec.md'
    source.write_text('Local operation.\n\nGlobal column-major MSB first.')
    specs={'source_spec_file':str(source),'blocks':[{'block_id':'S1','text':'Local operation.'}]}
    enriched=specification_context(specs)
    assert 'context_blocks' not in specs
    assert enriched['context_blocks'][1]['text']=='Global column-major MSB first.'


def test_old_fingerprint_remains_verifiable_without_silently_upgrading_evidence(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint
    raw={'module':'old','source_fingerprint':'old-inputs','symbols':[],'tasks':[]}
    raw['contract_fingerprint']=fingerprint(raw)
    path=tmp_path/'old.json'
    path.write_text(json.dumps(raw))
    b=load_bundle(path)
    assert b.contract_fingerprint==raw['contract_fingerprint']
    assert _seal(b).contract_fingerprint!=raw['contract_fingerprint']


def test_expected_conflicts_repair_as_group_without_discarding_legal_entry(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import refine_incrementally
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import GenerationContractConfig
    from zerorepo.rtl_impl.module_planner.utils import contract_expectations
    b = temporal_bundle()
    t = b.tasks[0]
    t.obligation_ids = ['RESET', 'LOAD', 'EXTRA']
    b.symbols.append(SymbolBinding(name='y', width='8', direction='output'))
    raw_relations = [r.model_dump(exclude={'id', 'obligation_id'}) for r in t.relations[:2]]
    t.relations = []
    for raw in raw_relations:
        raw.update(key=1, source_refs=['S1'], evidence=[{'block_id':'S1','quote':'reset and load'}])
    raw_relations[0]['applies_when'] = "1'b1"
    initial = {'obligations': [
        {'obligation_id': oid, 'relations': [raw]} for oid, raw in zip(['RESET','LOAD'], raw_relations)] + [
        {'obligation_id':'EXTRA', 'relations':[{'key':1,'kind':'combinational','target':'y','expression':'d',
          'source_refs':['S1'],'evidence':[{'block_id':'S1','quote':'reset and load'}]}]}]}
    corrected = json.loads(json.dumps(initial))
    corrected['obligations'][0]['relations'][0]['applies_when'] = '!rst'
    corrected['obligations'] = corrected['obligations'][:2]
    replies = [
        {'symbols':[{'name':n,'width':'8','direction':'output','driver_owner':'T'} for n in ['q','y']],
         'tasks':[{'task_id':'T','binding_complete':True}]}, initial, corrected]
    calls = []
    def complete(**kw):
        calls.append(kw)
        return replies.pop(0)
    def check(bundle, relations, root, **options):
        ids = {r.obligation_id:r.id for r in relations}
        conflict = next(r for r in relations if r.obligation_id=='RESET').applies_when == "1'b1"
        return ([[ids['RESET'],ids['LOAD']]] if conflict else []), {'pairs':[], 'unverified':[], 'tool_errors':[]}
    monkeypatch.setattr(contract_expectations, 'check_expected_consistency', check)
    result = refine_incrementally(SimpleNamespace(complete=complete),tmp_path,b,
        SimpleNamespace(subtasks=[SimpleNamespace(id='T',spec_refs=['S1'])]),{},
        {'blocks':[{'block_id':'S1','text':'reset and load'}]},GenerationContractConfig(relation_refinement_attempts=2))
    assert len(result.tasks[0].relations)==3 and len(calls)==3
    repair_context = json.loads(calls[-1]['user']) if 'user' in calls[-1] else str(calls[-1])
    assert 'expected_conflict' in str(repair_context) and 'EXTRA' in str(repair_context)


def test_conditional_invariant_cannot_discharge_unconditional_assumption():
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ContractAssumption
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import assumption_matches
    a = ContractAssumption(id='A',description='always',expression='rst')
    r = BehaviorRelation(id='R',obligation_id='O',kind='invariant',expression='rst',applies_when='load')
    assert not assumption_matches(a,r)


def test_fixed_child_bindings_are_checked_after_merge_and_aliasing(tmp_path):
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ChildPortConnection, CompositionPlan
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import check_observed, binding_view
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    b = ModuleContractBundle(module='parent',source_fingerprint='s',symbols=[SymbolBinding(name='net')],
        tasks=[ExpectedFragmentContract(task_id='I')],connections=[ChildPortConnection(
            module='child',port='o',task_id='I',signal='net',instance='u')])
    _seal(b)
    code='module parent; wire net,wrong; child u(.o(wrong)); endmodule'
    observed=analyze_rtl(code,full_module=True,child_interfaces={'child':[{'name':'o','width':'1','direction':'output'}]})
    assert any(i.id=='child_connection' and i.status=='fail' for i in check_observed(b,observed).items)
    layout=ArtifactLayout(tmp_path)
    path=layout.composition_plan('parent')
    path.parent.mkdir(parents=True)
    path.write_text(CompositionPlan(module='parent',contract_fingerprint=b.contract_fingerprint,
        fragments_fingerprint='f',renames={'net':'renamed'}).model_dump_json())
    physical,_=binding_view(layout,b)
    assert physical.connections[0].signal=='renamed'


def test_refinement_reading_view_preserves_unique_facts_and_all_evidence():
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import refinement_reading_view
    obligation={'obligation_id':'O','required_effect':'exact requirement '*800,'source_refs':[{'evidence_ref':'EV1'}]}
    unique={'obligation_id':'UNIQUE','required_effect':'unshared fact'}
    candidate={'name':'x','width':'1','driver_owner':'BAD'}
    context={'tasks':[{'planning':{'obligations':[obligation]}}],
        'skeleton':{'behavioral_obligations':[obligation,unique],'module_frame':'module boundary;'},
        'evidence':{'EV1':{'quote':'complete original source'}},
        'unresolved':{'symbols':{'x':candidate}},'issues':[{'actual':candidate}]}
    view=refinement_reading_view(context)
    assert len(json.dumps(view)) < len(json.dumps(context))*0.65
    assert context['skeleton']['behavioral_obligations'][0]==obligation
    assert view['tasks'][0]['planning']['obligations'][0]==obligation
    assert view['skeleton']['behavioral_obligations'][1]==unique
    assert view['evidence']==context['evidence']
    assert view['issues'][0]['actual']['defined_in']=='unresolved.symbols.x'


def test_source_quotes_allow_only_whitespace_representation_changes():
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import _evidence, source_quote
    blocks={'G1':'column-major\nMSB first'}
    raw={'source_refs':['G1'],'evidence':[{'block_id':'G1','quote':'column-major MSB first'}]}
    _evidence(raw,{'G1'},blocks)
    assert source_quote(raw['evidence'][0]['quote'],blocks['G1'])==blocks['G1']
    with pytest.raises(ValueError, match='not EV'):
        _evidence({**raw,'source_refs':['EV_ROW_SHIFTS']},{'G1'},blocks)
    with pytest.raises(ValueError, match='Exact supporting quote'):
        _evidence({**raw,'evidence':[{'block_id':'G1','quote':'column-major LSB first'}]},{'G1'},blocks)


def test_expected_cannot_require_a_state_read_forbidden_to_its_rtl_task():
    b, _ = matrix_bundle(2,3,4)
    b.symbols[0].state_id = 'STATE'
    t=b.tasks[0]
    state=RefinementWorkState(input_fingerprint='s')
    raw={'key':1,'kind':'combinational','target':'y','expression':'a','source_refs':['S1'],
         'evidence':[{'block_id':'S1','quote':'copy input'}]}
    consume_relations({'obligations':[{'obligation_id':'O','relations':[raw]}]},state,b,t,
        SimpleNamespace(spec_refs=['S1']),{'blocks':[{'block_id':'S1','text':'copy input'}]})
    assert not state.accepted['relations'] and any('fixed task access roles' in i.message for i in state.issues)
    # Supporting obligation prose does not grant access; only inherited roles do.
    from zerorepo.rtl_impl.module_planner.schemas.planning import StateAccess
    t.planning.state_accesses=[StateAccess(state_id='STATE',role='read')]
    consume_relations({'obligations':[{'obligation_id':'O','relations':[raw]}]},state,b,t,
        SimpleNamespace(spec_refs=['S1']),{'blocks':[{'block_id':'S1','text':'copy input'}]})
    assert not state.issues and len(state.accepted['relations'])==1


def test_request_failure_keeps_pending_semantic_issues(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import run_work, issue
    calls=[]
    def complete(**kw):
        calls.append(kw)
        if len(calls)>1:
            raise TimeoutError('provider failed')
        return {'candidate':True}
    def consume(raw,state):
        state.accepted={'valid':True}
        state.pending={'relations':{'R':{'obligation_id':'O','relation':{'invalid':True}}}}
        state.issues=[issue('relation','R','bad source')]
    state=run_work(SimpleNamespace(complete=complete),tmp_path,'toy','task',{},'schema',0,consume)
    assert state.attempts==3 and any(i.code=='relation' for i in state.issues)
    assert len([i for i in state.issues if i.code=='request_or_payload'])==1


def test_stage5_conditions_instance_agent_on_fixed_port_bindings(tmp_path, monkeypatch):
    from test_planner_local_repair import stage5_inputs
    from test_rtl_module_planner import QueueBackend, make_stage5_code_payload
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ChildPortConnection
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    task, output, inputs, subtasks=stage5_inputs(tmp_path,count=1)
    inputs['stage2']={'modules':[{'module':'toy','children':['child']}]}
    child=ArtifactLayout(output).rtl/'child.v'
    child.parent.mkdir(parents=True)
    child.write_text('module child(input i,output o); assign o=i; endmodule')
    b=ModuleContractBundle(module='toy',source_fingerprint='s',refinement_status='complete',
        symbols=[SymbolBinding(name='a',direction='input',consumers=['B1']),
                 SymbolBinding(name='y',direction='output',driver_owner='B1')],
        tasks=[ExpectedFragmentContract(task_id='B1',binding_complete=True,process_kind='instance',may_write=['y'])],
        connections=[ChildPortConnection(module='child',port=p,signal=s,task_id='B1',instance='fixed_instance')
                     for p,s in [('i','a'),('o','y')]])
    _seal(b)
    monkeypatch.setattr('zerorepo.rtl_impl.module_planner.agents.stage5_agent.refine_bundle',lambda *a,**kw:b)
    backend=QueueBackend([make_stage5_code_payload(task.task_id,'toy',subtasks[0],
                                                  'child fixed_instance(.i(a), .o(y));')])
    agent=Stage5Agent(PlannerLLMClient(backend=backend),output_root=output)
    result=agent.run_module(task,inputs,'toy')
    assert result.status=='completed' and len(backend.calls)==1
    prompt=backend.calls[0]['user_prompt']
    from zerorepo.rtl_impl.module_planner.utils.prompt_context import SHARED_INPUT_MARKER, expand_shared_context
    wire, _ = json.JSONDecoder().raw_decode(prompt.split(SHARED_INPUT_MARKER, 1)[1])
    inputs = expand_shared_context(wire)
    assert inputs['FIXED_CHILD_CONNECTIONS'] and all(c['instance'] == 'fixed_instance' for c in inputs['FIXED_CHILD_CONNECTIONS'])
    assert any(p['name'] == 'o' and p['direction'] == 'output' for child in inputs['CHILD_INTERFACES'] for p in child['ports'])


def test_ast_concatenation_disambiguation_preserves_rhs_and_original_lines():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    code='''module packed(input [7:0] a, output [7:0] y);
    // 原文位置必须保留（包括 UTF-8）。
    assign y = {a[3:0],a[7:4]};
    endmodule'''
    observed=analyze_rtl(code,full_module=True)
    assert observed.complete, observed.diagnostics
    assignment,=observed.assignments
    assert assignment.expression=='{a[3:0],a[7:4]}' and assignment.line==3
    assert assignment.targets==['y'] and assignment.reads==['a']
    assert not analyze_rtl(code.replace('};','}'),full_module=True).complete
    lhs=analyze_rtl('module t(input [7:0] a,output [3:0] y,z); assign {y,z}=a; endmodule',full_module=True)
    assert lhs.complete and set(lhs.assignments[0].targets)=={'y','z'}


@pytest.mark.parametrize('expression', ['~({a[3:0],a[7:4]})', "({a[3:0],a[7:4]}) ^ 8'hff"])
def test_ast_unary_and_binary_concatenation_keep_original_faulty_rhs(expression):
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    code=f'module t(input [7:0] a,output [7:0] y); assign y={expression}; endmodule'
    observed=analyze_rtl(code,full_module=True)
    assert observed.complete, observed.diagnostics
    assignment,=observed.assignments
    assert assignment.targets==['y'] and assignment.expression==expression and assignment.reads==['a']
    assert not analyze_rtl(code.replace('; endmodule',' endmodule'),full_module=True).complete


def test_missing_owned_declaration_is_a_local_repair_failure_not_a_tool_error():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import check_observed
    b=ModuleContractBundle(module='t',source_fingerprint='s',
        tasks=[ExpectedFragmentContract(task_id='T',may_declare=['next_value'],may_write=['next_value'],binding_complete=True)],
        symbols=[SymbolBinding(name='a',width='4',direction='input'),
                 SymbolBinding(name='next_value',width='4',declaration_owner='T',driver_owner='T')])
    missing=analyze_rtl('assign next_value=a;')
    report=check_observed(b,missing,task_id='T')
    failure,=[i for i in report.failures if i.id=='missing_owned_declaration']
    assert failure.expected=='next_value width=4' and not report.tool_errors
    declared=analyze_rtl('wire [3:0] next_value; assign next_value=a;')
    assert not check_observed(b,declared,task_id='T').failures


def test_explicit_sized_input_connections_are_not_missing_dependencies_or_fake_reads():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    b=ModuleContractBundle(module='t',source_fingerprint='s',tasks=[ExpectedFragmentContract(task_id='I')],
        child_interfaces=[{'module':'child','ports':[{'name':'i','direction':'input','width':'8'}]}])
    state=RefinementWorkState(input_fingerprint='s')
    raw={'module':'child','port':'i','task_id':'I','signal':"8'h00",'instance':'u'}
    consume_bindings({'connections':[raw], 'tasks':[{'task_id':'I','binding_complete':True}]},state,b)
    assert not state.issues and len(state.accepted['connections'])==1
    wrong=RefinementWorkState(input_fingerprint='s')
    consume_bindings({'connections':[{**raw,'signal':"4'h0"}]},wrong,b)
    assert any('exactly matching width' in i.message for i in wrong.issues)
    b.child_interfaces[0]['ports'][0]['direction']='output'
    wrong=RefinementWorkState(input_fingerprint='s')
    consume_bindings({'connections':[raw]},wrong,b)
    assert any('Only input ports' in i.message for i in wrong.issues)
    observed=analyze_rtl("module t(output y); child u(.i(8'h00),.o(y)); endmodule",full_module=True,
        child_interfaces={'child':[{'name':'i','direction':'input','width':'8'}, {'name':'o','direction':'output','width':'1'}]})
    assert observed.complete and 'h00' not in observed.reads


def test_complete_saved_connection_can_be_revalidated_without_new_model_budget(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import run_work, issue
    from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    b=ModuleContractBundle(module='t',source_fingerprint='s',tasks=[ExpectedFragmentContract(task_id='I')],
        child_interfaces=[{'module':'child','ports':[{'name':'i','direction':'input','width':'8'}]}])
    raw={'module':'child','port':'i','task_id':'I','signal':"8'h00",'instance':'u'}
    key=fingerprint({'inputs':{},'instructions':'schema','work_version':1})
    state=RefinementWorkState(input_fingerprint=key,attempts=3,total_attempts=3,
        accepted={'tasks':{'I':{'task_id':'I','binding_complete':True,'unresolved':[]}}},pending={'symbols':{}},
        issues=[issue('child_connection','connections','old unsupported literal',raw)])
    path=ArtifactLayout(tmp_path).contract_refinement('t')/'bindings'/f'{key}.json'
    path.parent.mkdir(parents=True)
    payload=state.model_dump()
    path.write_text(json.dumps({**payload,'state_fingerprint':fingerprint(payload)}))
    def forbidden(**kw):
        pytest.fail('Revalidation must not request a model or reset the exhausted budget')
    restored=run_work(SimpleNamespace(complete=forbidden),tmp_path,'t','bindings',{},'schema',0,
        lambda p,s:consume_bindings(p,s,b))
    assert restored.finished and not restored.issues and restored.total_attempts==3 and restored.attempts==3


def test_coverage_only_completion_reuses_relations_and_their_existing_budget(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.contract_refinement import run_work
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    old={'task':{'task_id':'T','binding_complete':False},'symbols':[{'name':'a','width':'8'}]}
    calls=[]
    def complete(**kw):
        calls.append(kw)
        return {'relation':'already accepted'}
    def consume(payload,state):
        state.accepted=payload
        state.issues=[]
    original=run_work(SimpleNamespace(complete=complete),tmp_path,'t','task',old,'schema',0,consume)
    current=json.loads(json.dumps(old))
    current['task']['binding_complete']=True
    restored=run_work(SimpleNamespace(complete=complete),tmp_path,'t','task',current,'schema',0,consume,
                      compatible_inputs=[old])
    assert len(calls)==1 and restored.accepted==original.accepted and restored.total_attempts==1
    assert len(list(ArtifactLayout(tmp_path).contract_refinement('t').glob('task/*.json')))==1
    changed={**current,'symbols':[{'name':'a','width':'16'}]}
    with pytest.raises(ValueError,match='Incompatible refinement inputs'):
        run_work(SimpleNamespace(complete=complete),tmp_path,'t','task',changed,'schema',0,consume,compatible_inputs=[old])


def test_expected_dependencies_coordinate_consumers_without_candidate_rtl():
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import coordinate_expected_consumers
    b=ModuleContractBundle(module='t',source_fingerprint='s',symbols=[
        SymbolBinding(name='value',width='8',declaration_owner='P',driver_owner='P'),
        SymbolBinding(name='enable',declaration_owner='P',driver_owner='P'),
        SymbolBinding(name='q',width='8',declaration_owner='C',driver_owner='C')],
        tasks=[ExpectedFragmentContract(task_id='P'),ExpectedFragmentContract(task_id='C',relations=[
            BehaviorRelation(id='C::O::1',obligation_id='O',kind='state_update',target='q',
                expression='value',guard='enable',clock='clk',source_refs=['S1'])])])
    original=b.tasks[1].relations[0].model_dump()
    _seal(b)
    old=b.contract_fingerprint
    assert coordinate_expected_consumers(b)
    _seal(b)
    assert b.contract_fingerprint != old and b.binding_revision==1
    assert all(s.consumers==['C'] for s in b.symbols[:2])
    assert b.tasks[1].relations[0].model_dump()==original
    assert {e['symbol'] for e in b.expected_read_bindings}=={'value','enable'}
    assert all(e['relation_id']=='C::O::1' and e['source_refs']==['S1'] for e in b.expected_read_bindings)
    assert not coordinate_expected_consumers(b) and b.binding_revision==1
    assert [(s.declaration_owner,s.driver_owner) for s in b.symbols]==[('P','P'),('P','P'),('C','C')]


def test_consumer_coordination_cannot_grant_planned_state_access_or_partial_mutation():
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import coordinate_expected_consumers
    b=ModuleContractBundle(module='t',source_fingerprint='s',symbols=[
        SymbolBinding(name='a',declaration_owner='P',driver_owner='P'),
        SymbolBinding(name='z_state',state_id='STATE',declaration_owner='P',driver_owner='P')],
        tasks=[ExpectedFragmentContract(task_id='P'),ExpectedFragmentContract(task_id='C',relations=[
            BehaviorRelation(id='C::O::1',obligation_id='O',kind='invariant',expression='a == z_state')])])
    before=b.model_dump()
    with pytest.raises(ValueError,match='unauthorized planned state'):
        coordinate_expected_consumers(b)
    assert b.model_dump()==before


def test_consumer_binding_revision_preserves_previous_sealed_contract(tmp_path):
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import coordinate_expected_consumers, _persist_bundle
    b=ModuleContractBundle(module='t',source_fingerprint='s',symbols=[
        SymbolBinding(name='a',declaration_owner='P',driver_owner='P')],tasks=[
        ExpectedFragmentContract(task_id='P'),ExpectedFragmentContract(task_id='C',relations=[
            BehaviorRelation(id='C::O::1',obligation_id='O',kind='invariant',expression='a')])])
    layout=ArtifactLayout(tmp_path)
    _seal(b)
    old=b.model_dump()
    _persist_bundle(layout,b)
    coordinate_expected_consumers(b)
    _seal(b)
    _persist_bundle(layout,b)
    history=layout.contract_refinement('t')/'sealed_history'/f"{old['contract_fingerprint']}.json"
    assert json.loads(history.read_text())==old
    assert load_bundle(layout.generation_contract_bundle('t')).binding_revision==1
