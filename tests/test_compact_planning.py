"""Compact pipeline regression tests. All model responses are local fixtures."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from zerorepo.rtl_impl.module_planner import PlannerRunner, PlannerTaskInput
from zerorepo.rtl_impl.module_planner.schemas.compact import Block, Skeleton, Requirement, PLANNING_VERSION
from zerorepo.rtl_impl.module_planner.utils.compact_planning import (
    Issue, SourceIndex, architecture_issues, skeleton_issues, order_graph, apply_replacements,
    repair_scope, PlanningEnvironmentError)
from zerorepo.rtl_impl.module_planner.agents.stage5_agent import fragment_issues
from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugResult
from zerorepo.rtl_impl.planning_version import require_batch_version


class FakeModel:
    def __init__(self, interrupt=None, broken=False, tools=False):
        self.calls, self.interrupt, self.broken, self.tools = [], interrupt, broken, tools
        self.tool_used = False

    def __call__(self, system_prompt, user_prompt, images=None):
        p = json.loads(user_prompt)
        self.calls.append(deepcopy(p))
        op, c = p['operation'], p.get('context', {})
        if op.startswith('requirements'):
            return {'requirements': [{'text': 'Invert the input, then drive y.', 'source_refs': [next(iter(c['original']))]}]}
        if op == 'internal_responsibilities':
            return {'responsibilities': [{'goal': 'Compute inversion', 'requirement_refs': ['R1']}]}
        if op == 'three_candidates':
            return {'candidates': [{'modules': [
                {'name': 'top', 'goal': 'connect child', 'requirement_refs': ['R1'], 'children': [f'leaf{i}']},
                {'name': f'leaf{i}', 'goal': 'invert', 'requirement_refs': ['R1']}]} for i in range(1, 4)]}
        if op.startswith('rank'):
            return {'order': ['C1', 'C2', 'C3'] if op == 'rank_1' else ['C2', 'C1', 'C3'], 'reason': 'Simpler hierarchy'}
        if op == 'arbitrate':return {'candidate': 'C2', 'reason': 'Use the simpler implementation'}
        if op == 'skeleton':
            name = c['module']['name']
            instance = bool(c['module']['children'])
            result = {'declarations': '',
                    'blocks': [{'id': 'compute', 'kind': 'instance' if instance else 'combinational',
                       'goal': 'Invert a', 'reads': ['a'], 'writes': ['y'], 'requirement_refs': ['R1']}]}
            if not c['fixed_interface']:result['header'] = f'module {name}(input a, output y);'
            return result
        if op.startswith('fragment'):
            if self.interrupt:self.interrupt = None;raise KeyboardInterrupt()
            if self.tools and not self.tool_used:
                self.tool_used = True
                return {'tool': 'read_spec', 'ids': ['S1']}
            child = next(iter(c['child_interfaces']), '')
            return {'code': f'{child} u(.a(a),.y(y));' if child else 'assign y = ~a;'}
        raise AssertionError(op)


def task_and_runner(tmp_path, model=None, *, flow='module', kg=None):
    spec = tmp_path / 'spec.md'
    spec.write_text('# Behavior\nInvert the input a to y.')
    name = 'dut' if flow == 'module' else 'top'
    task = PlannerTaskInput(task_id=name, required_top_module=name, spec_md_files=[str(spec)], rtl_flow=flow,
        module_task_context={'top_module': name, 'target_interface': f'module {name}(input a, output y); endmodule',
                             'external_modules': ['fixed'], 'dependency_interfaces': {}} if flow == 'module' else {})
    runner = PlannerRunner(output_root=tmp_path / 'out', llm_backend=model or FakeModel(), kg_service=kg,
                           debug_config=RtlDebugConfig(enabled=False))
    return task, runner


def test_invalid_frozen_interface_stops_before_any_model_request(tmp_path):
    model = FakeModel()
    task, runner = task_and_runner(tmp_path, model)
    context = {**task.module_task_context, 'target_interface':
        'module dut(input a, output y); parameter P=1; parameter P=2; endmodule'}
    task = task.model_copy(update={'module_task_context': context})
    with pytest.raises(PlanningEnvironmentError, match='Frozen module interface/dependency is invalid'):
        runner.run(task, end_stage='stage6')
    assert model.calls == []
    assert (tmp_path/'out/plan/state/module_environment_error.json').is_file()


def test_bad_shared_declaration_is_locally_repaired_before_fragment_generation(tmp_path):
    class BadFrame(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'replace_entities':
                self.calls.append(p)
                assert [e['path'] for e in p['entities']] == [['declarations']]
                assert 'blocks' not in p['context'] and 'internal_responsibilities' not in p['context']
                return {'replacements': [{'path': ['declarations'], 'value': 'wire [3:0] scratch;'}]}
            result = super().__call__(system_prompt, user_prompt, images)
            if p['operation'] == 'skeleton':
                result['declarations'] = 'wire [UNDEFINED_WIDTH-1:0] scratch;'
            return result
    model = BadFrame()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    assert [p['operation'] for p in model.calls] == ['requirements_1', 'internal_responsibilities',
        'skeleton', 'replace_entities', 'fragment_compute']
    saved = json.loads((tmp_path/'out/plan/stage3/modules/dut/skeleton.json').read_text())
    assert saved['declarations'] == 'wire [3:0] scratch;'
    assert not (tmp_path/'out/plan/state/module_environment_error.json').exists()


def test_sd_bd_macro_references_are_repaired_using_original_read_only_header(tmp_path):
    from zerorepo.rtl_impl.module_planner.agents.global_defines import write_global_defines_manifest
    bad = ('localparam WORDS_PER_BD = (RAM_MEM_WIDTH == 32) ? 2 : 4;\n'
           'localparam FREE_BD_INIT = (RAM_MEM_WIDTH == 32) ? (BD_SIZE / 2) : (BD_SIZE / 4);\n'
           'reg [`RAM_MEM_WIDTH-1:0] bd_mem [0:BD_SIZE-1];')
    fixed = bad.replace('(RAM_MEM_WIDTH', '(`RAM_MEM_WIDTH').replace('(BD_SIZE', '(`BD_SIZE').replace('0:BD_SIZE', '0:`BD_SIZE')
    contents = '`define RAM_MEM_WIDTH 16\n`define BD_SIZE 32\n'
    class MacroModel(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] in {'skeleton', 'replace_entities'}:
                assert p['context']['public_headers'] == {'sd_defines.v': contents}
            if p['operation'] == 'replace_entities':
                self.calls.append(p)
                assert [e['path'] for e in p['entities']] == [['declarations']]
                return {'replacements': [{'path': ['declarations'], 'value': fixed}]}
            result = super().__call__(system_prompt, user_prompt, images)
            if p['operation'] == 'skeleton':result['declarations'] = bad
            return result
    model = MacroModel()
    task, runner = task_and_runner(tmp_path, model)
    task = task.model_copy(update={'module_task_context': {**task.module_task_context, 'fixed_headers': ['sd_defines.v']}})
    header = tmp_path/'out/generate/rtl/sd_defines.v'
    header.parent.mkdir(parents=True)
    header.write_text(contents)
    write_global_defines_manifest(workspace_root=runner.output_root, output_root=runner.output_root, entries=[{
        'name': header.name, 'module': 'sd_defines', 'workspace_path': str(header),
        'mode': 'frozen_module_header', 'must_include': True}])
    first = runner.run(task, end_stage='stage6')
    assert Path(first.module_files[0].merged_file).read_text().startswith('`include "sd_defines.v"')
    assert header.read_text() == contents
    saved = json.loads((tmp_path/'out/plan/stage3/modules/dut/skeleton.json').read_text())
    assert saved['declarations'] == fixed
    assert len([p for p in model.calls if p['operation'] == 'replace_entities']) == 1
    assert len([p for p in model.calls if p['operation'].startswith('fragment')]) == 1
    count = len(model.calls)
    runner.run(task, resume=True, end_stage='stage6')
    assert len(model.calls) == count


def test_unrepaired_model_declarations_exhaust_original_budget_not_environment(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.execution import PlanningBudgetExceeded
    bad = 'wire [UNDEFINED_WIDTH-1:0] scratch;'
    class BadFrame(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'replace_entities':
                self.calls.append(p)
                return {'replacements': [{'path': ['declarations'], 'value': bad}]}
            result = super().__call__(system_prompt, user_prompt, images)
            if p['operation'] == 'skeleton':result['declarations'] = bad
            return result
    model = BadFrame()
    task, runner = task_and_runner(tmp_path, model)
    runner.llm_client.executor.max_attempts = 2
    with pytest.raises(PlanningBudgetExceeded):runner.run(task, end_stage='stage6')
    assert [p['operation'] for p in model.calls][-2:] == ['skeleton', 'replace_entities']
    assert not (tmp_path/'out/plan/stage3/modules/dut/skeleton.json').exists()
    assert not (tmp_path/'out/plan/state/module_environment_error.json').exists()
    count = len(model.calls)
    with pytest.raises(PlanningBudgetExceeded):runner.run(task, resume=True, end_stage='stage6')
    assert len(model.calls) == count


def test_required_headers_are_hoisted_before_macro_ports_without_model_merge(tmp_path):
    from zerorepo.rtl_impl.module_planner.agents.global_defines import ensure_header_prefix
    model = FakeModel()
    _, runner = task_and_runner(tmp_path, model)
    (tmp_path/'width.vh').write_text('`define WIDTH 4\n')
    skeleton = Skeleton(header='module dut(input [`WIDTH-1:0] a, output [`WIDTH-1:0] y);\n`include "width.vh"',
                        declarations='', blocks=[Block(id='compute', kind='combinational', goal='invert',
                        reads=['a'], writes=['y'], requirement_refs=['R1'])])
    index = runner.stage4_module_plans.run_module('dut', skeleton)
    code, issues, _ = runner.stage6.run_module('dut', skeleton,
        {'compute': {'code': 'assign y=~a;'}}, index,
        include_dirs=[tmp_path], headers=['width.vh'])
    assert not issues and code.startswith('`include "width.vh"\nmodule dut')
    assert code.count('`include "width.vh"') == 1
    assert ensure_header_prefix(code, ['width.vh']) == code
    assert model.calls == []


def test_codex_delivery_error_retains_candidate_and_interrupts(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner
    task, runner = task_and_runner(tmp_path)
    debug = runner.system_debug_runner
    debug.config = replace(debug.config, codex_use_llm_config=False, codex_profile='')
    generated = tmp_path/'generated'
    generated.mkdir()
    (generated/'dut.v').write_text('module dut(input a, output y); assign y=a; endmodule')
    workdir = tmp_path/'debug/simulation'
    workdir.mkdir(parents=True)
    verifier = tmp_path/'verify.py'
    verifier.write_text('# local fake verifier\n')
    repaired = 'module dut(input a, output y); assign y=~a; endmodule'
    def run(_self, descriptor):
        descriptor.top_rtl.write_text(repaired)
        return SimpleNamespace(status='error', reason='Codex modified files outside merged RTL',
            mismatch_count=0, sim_output_path='', patch_attempts=1, is_pass=False, model_dump=lambda **k: {})
    monkeypatch.setattr(CodexDebugRunner, 'run', run)
    with pytest.raises(PlanningEnvironmentError, match='delivery interrupted'):
        debug._run_codex_debug(planner_top_module='dut', runtime_top_module='dut', task=task,
            spec_text='Invert a', contract_json='{}', workdir=workdir, generated_dir=generated,
            verify_script=verifier, sim_output='FAIL', mismatch_count=1)
    assert (generated/'dut.v').read_text() == repaired


def test_module_stages_and_zero_model_stage4(tmp_path):
    model = FakeModel()
    task, runner = task_and_runner(tmp_path, model)
    result = runner.run(task, end_stage='stage6')
    ops = [p['operation'] for p in model.calls]
    assert ops == ['requirements_1', 'internal_responsibilities', 'skeleton', 'fragment_compute']
    # Specs are available once as original sections. Stage1 does not receive a
    # second copy of every frozen target/dependency interface in its boundary.
    assert model.calls[0]['context']['fixed_boundary'] == {'top_module': 'dut', 'external_modules': ['fixed']}
    assert result.schema_version == PLANNING_VERSION
    plan = json.loads((tmp_path / 'out/plan/stage4/modules/dut/tasks.json').read_text())
    assert plan == {'module': 'dut', 'block_ids': ['compute']}
    for p in model.calls:
        text = json.dumps(p)
        for removed in ['task_contract', 'behavioral_obligations', 'state_accesses', 'block_behavior_overlays', 'decision_ledger']:
            assert removed not in text
    before = len(model.calls)
    runner.run(task, resume=True, end_stage='stage6')
    assert len(model.calls) == before


def test_repo_three_candidates_two_rankings_arbitration_child_first(tmp_path):
    model = FakeModel()
    task, runner = task_and_runner(tmp_path, model, flow='repo')
    result = runner.run(task, end_stage='stage6')
    ops = [p['operation'] for p in model.calls]
    assert ops.count('three_candidates') == 1
    assert ops.count('rank_1') == ops.count('rank_2') == ops.count('arbitrate') == 1
    assert result.module_order == ['leaf2', 'top']
    skeleton_calls = [p for p in model.calls if p['operation'] == 'skeleton']
    assert skeleton_calls[1]['context']['child_interfaces']['leaf2'].startswith('module leaf2')
    assert not any(op.startswith('stage4') for op in ops)


def test_fragment_resume_retains_budget_and_does_not_regenerate(tmp_path):
    model = FakeModel(interrupt=True)
    task, runner = task_and_runner(tmp_path, model)
    with pytest.raises(KeyboardInterrupt):runner.run(task, end_stage='stage6')
    before = len(model.calls)
    runner.run(task, resume=True, end_stage='stage6')
    assert [p['operation'] for p in model.calls[before:]] == ['fragment_compute']
    usage = [json.loads(l) for l in (tmp_path / 'out/plan/state/request_usage.jsonl').read_text().splitlines()]
    assert len(usage) >= len(model.calls)


def test_debug_resume_never_reassembles_older_rtl(tmp_path):
    task, runner = task_and_runner(tmp_path)
    rtl = tmp_path / 'out/generate/rtl/dut.v'
    def debug(**kwargs):
        rtl.write_text(rtl.read_text() + '// accepted repaired version\n')
        return SystemDebugResult(top_module='dut', status='pass')
    runner.system_debug_runner.run_system = debug
    runner.run(task, end_stage='stage6')
    accepted = rtl.read_text()
    runner.run(task, resume=True, end_stage='stage6')
    assert rtl.read_text() == accepted


def test_sources_changed_or_fragment_tampered_are_not_regenerated(tmp_path):
    task, runner = task_and_runner(tmp_path)
    runner.run(task, end_stage='stage5')
    fragment = tmp_path / 'out/generate/fragments/dut/compute.v'
    fragment.write_text('assign y = a;')
    with pytest.raises(ValueError, match='modified'):runner.run(task, resume=True, end_stage='stage5')
    Path(task.spec_md_files[0]).write_text('changed spec')
    with pytest.raises(ValueError, match='changed'):runner.run(task, resume=True, end_stage='stage6')


def test_tools_can_read_original_on_demand(tmp_path):
    model = FakeModel(tools=True)
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    assert any('tool_result' in p and 'S1' in p['tool_result'] for p in model.calls)
    calls = [p for p in model.calls if p['operation'].startswith('fragment')]
    assert all('original' not in p['context'] for p in calls)
    assert all(p['context']['requirements'][0]['source_refs'] == ['S1'] for p in calls)
    evidence = next(p['tool_result']['S1'] for p in calls if 'tool_result' in p)
    assert evidence == '# Behavior\nInvert the input a to y.'


def test_large_original_is_not_repeated_for_each_fragment(tmp_path):
    model = FakeModel()
    task, runner = task_and_runner(tmp_path, model)
    text = '# Behavior\nInvert the input a to y.\n' + ('Unrelated module documentation.\n' * 500)
    Path(task.spec_md_files[0]).write_text(text)
    runner.run(task, end_stage='stage6')
    call = next(p for p in model.calls if p['operation'] == 'fragment_compute')
    assert len(json.dumps(call)) < 2000
    assert 'Unrelated module documentation.' not in json.dumps(call)
    assert runner._partial['sources'].read(['S1'])['S1'].startswith('# Behavior')


@pytest.mark.parametrize('kind,clocks,valid', [('constant', [], True), ('combinational', [], True),
    ('sequential', [], False), ('sequential', ['posedge clk'], True), ('constant', ['posedge clk'], False)])
def test_clocks_only_required_for_real_state(kind, clocks, valid):
    skeleton = Skeleton(header='module dut(input clk, input a, output y);',
        blocks=[Block(id='b', kind=kind, goal='compute', reads=['a'], writes=['y'], clock_events=clocks)])
    assert bool(skeleton_issues(skeleton, name='dut', requirement_ids=[])) != valid


def test_driver_conflicts_and_order():
    s = Skeleton(header='module dut(input a, output y);', blocks=[
        Block(id='a', kind='combinational', goal='one', writes=['y']),
        Block(id='b', kind='combinational', goal='two', writes=['y'])])
    issues = skeleton_issues(s, name='dut', requirement_ids=[])
    assert {i.path for i in issues} == {('blocks', 0), ('blocks', 1)}
    assert order_graph({'b': ['a'], 'a': []}) == ['a', 'b']
    with pytest.raises(ValueError, match='cycle'):order_graph({'a': ['b'], 'b': ['a']})


def test_non_ansi_frozen_interface_and_typo_diagnostic():
    s = Skeleton(header='module aes_rcon(clk, out); input clk; output [31:0] out;', blocks=[
        Block(id='lut', kind='combinational', goal='lookup', writes=['out'])])
    assert not skeleton_issues(s, name='aes_rcon', requirement_ids=[],
        interface='module aes_rcon(input clk, output [31:0] out); endmodule')
    assert skeleton_issues(s, name='aes_rcon', requirement_ids=[],
        interface='module aes_rcon(input clk, output [31:0] outt); endmodule')[0].path == ('header',)


def test_actual_aes_rcon_bad_read_is_repaired_as_one_entity(tmp_path):
    fixture = json.loads((Path(__file__).parent / 'fixtures/module_flow/aes_rcon_stage3_repairs.json').read_text())
    original = fixture['cases'][0]['responses'][0]['structural_blocks']
    prose = next(s for b in original for s in b.get('fragment_contract', {}).get('provides', []) if ' ' in s)
    class BadBlockModel(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'replace_entities':
                self.calls.append(p)
                assert [e['path'] for e in p['entities']] == [['blocks', 0]]
                assert 'candidates' not in json.dumps(p)
                b = deepcopy(p['entities'][0]['value']);b['reads'] = ['a']
                return {'replacements': [{'path': ['blocks', 0], 'value': b}]}
            result = super().__call__(system_prompt, user_prompt, images)
            if p['operation'] == 'skeleton':result['blocks'][0]['reads'] = [prose]
            return result
    model = BadBlockModel()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    assert sum(p['operation'] == 'replace_entities' for p in model.calls) == 1


class KG:
    def __init__(self, root, mode='required', fail=False):
        self.repo_uid, self.mode, self.fail = 'partition', mode, fail
        self.planning_projection_path = root / 'projection.json'
        self.projections, self.queries, self.deltas = [], [], []
    def is_enabled(self):return True
    def query(self, cypher, params=None, limit=5):
        self.queries.append((cypher, params))
        assert params['repo_uid'] == self.repo_uid
        if self.fail:raise OSError('database down')
        return {'rows': [{'module': {'name': params.get('module_name', '')}, 'requirements': [], 'blocks': []}]}
    def upsert_planning_projection(self, nodes, edges):
        if self.fail:raise OSError('database down')
        self.projections.append((deepcopy(nodes), deepcopy(edges)))
    def refresh_repo_files(self, **kwargs):
        if self.fail:raise OSError('database down')
    def upsert_planning_delta(self, nodes, edges):
        if self.fail:raise OSError('database down')
        self.deltas.append((deepcopy(nodes), deepcopy(edges)))


def test_kg_native_compact_schema_and_stage_sync(tmp_path):
    kg = KG(tmp_path)
    task, runner = task_and_runner(tmp_path, kg=kg)
    runner.run(task, end_stage='stage6')
    kinds = {n['kind'] for n in kg.projections[-1][0]}
    assert {'Requirement', 'Module', 'FunctionalBlock', 'Signal'} <= kinds
    assert 'ModuleSkeleton' not in kinds
    assert all(n['planning_version'] == PLANNING_VERSION for n in kg.projections[-1][0])
    assert len(kg.deltas) == 1
    assert kg.deltas[0][0][0]['static_status'] == 'parsed'
    assert kg.deltas[0][0][0]['observed_writes'] == ['y']
    assert runner._tool({'tool': 'query_rtl_kg', 'module': 'dut'})['module']['name'] == 'dut'


@pytest.mark.parametrize('mode', ['required', 'optional'])
def test_kg_failure_policy(tmp_path, mode):
    kg, model = KG(tmp_path, mode, True), FakeModel()
    task, runner = task_and_runner(tmp_path, model, kg=kg)
    if mode == 'required':
        with pytest.raises(PlanningEnvironmentError):runner.run(task, end_stage='stage6')
        assert model.calls == []
        assert (tmp_path / 'out/plan/state/module_environment_error.json').exists()
    else:assert runner.run(task, end_stage='stage6').status == 'completed'


def test_legacy_rejected_without_rewriting_checkpoint(tmp_path):
    task, runner = task_and_runner(tmp_path)
    old = tmp_path / 'out/plan/stage1/contracts.json';old.parent.mkdir(parents=True)
    old.write_text('{"schema_version":"contracts_v1"}')
    with pytest.raises(ValueError, match='Legacy'):runner.run(task, resume=True)
    assert old.read_text() == '{"schema_version":"contracts_v1"}'
    with pytest.raises(ValueError, match='Legacy'):require_batch_version({'runs': [{'agent': 'zerorepo'}]})
    require_batch_version({'runs': [{'agent': 'codex'}]})


def test_local_replacement_cannot_modify_other_entities():
    candidate = {'blocks': [{'id': 'one'}, {'id': 'two'}]}
    scope = repair_scope(candidate, [Issue(('blocks', 1, 'reads'), 'bad identifier')])
    assert scope == [('blocks', 1)]
    result = apply_replacements(candidate, {'replacements': [{'path': ['blocks', 1], 'value': {'id': 'fixed'}}]}, scope)
    assert result['blocks'][0] == candidate['blocks'][0]
    with pytest.raises(ValueError):apply_replacements(candidate, {'replacements': [{'path': ['blocks', 0], 'value': {}}]}, scope)


def test_frozen_source_and_node_corruption_are_not_silently_repaired(tmp_path):
    model = FakeModel()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage1')
    before = len(model.calls)
    frozen = tmp_path / 'out/plan/sources/D1.md'
    saved = frozen.read_bytes()
    frozen.write_text('tampered frozen source')
    with pytest.raises(ValueError, match='Frozen source modified'):runner.run(task, resume=True)
    assert len(model.calls) == before
    frozen.write_bytes(saved)
    checkpoint = next((tmp_path / 'out/plan/state/execution').glob('*.json'))
    value = json.loads(checkpoint.read_text());value['api_attempts'] = 0
    checkpoint.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='Invalid planning checkpoint'):runner.run(task, resume=True)
    assert len(model.calls) == before


def test_ignored_metadata_does_not_trigger_generation_retry(tmp_path):
    class Extra(FakeModel):
        def __call__(self, *args, **kwargs):
            result = super().__call__(*args, **kwargs)
            result.update(schema_version='unnecessary', confidence='very high')
            return result
    model = Extra()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    assert len(model.calls) == 4
    for path in (tmp_path / 'out/plan/stage3').rglob('*.json'):
        assert 'confidence' not in path.read_text()
    assert 'header' not in next(p for p in model.calls if p['operation'] == 'skeleton')['schema']['properties']


def test_non_ansi_register_output_is_valid_without_model_merge():
    from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import assembly_issues
    s = Skeleton(header='module dut(clk, a, y); input clk,a; output y;', declarations='reg y;',
                 blocks=[Block(id='ff', kind='sequential', goal='register input',
                               reads=['a'], writes=['y'], clock_events=['posedge clk'])])
    code = s.header + '\n' + s.declarations + '\nalways @(posedge clk) y <= a;\nendmodule'
    assert assembly_issues(code, s, 'dut')[0] == []
    wrong = code.replace('posedge clk', 'negedge clk')
    assert any('Clock/reset' in i for i in assembly_issues(wrong, s, 'dut')[0])


def test_disjoint_bit_assignments_have_one_block_owner():
    from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import assembly_issues
    s = Skeleton(header='module dut(input [7:0] a, output [7:0] y);',
                 blocks=[Block(id='b', kind='combinational', goal='wire', reads=['a'], writes=['y'])])
    code = s.header + '\nassign y[3:0] = a[3:0]; assign y[7:4] = a[7:4];\nendmodule'
    assert assembly_issues(code, s, 'dut')[0] == []


def test_invalid_tool_reference_is_returned_as_feedback(tmp_path):
    class BadTool(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'fragment_compute' and not self.tool_used:
                self.tool_used = True;self.calls.append(p)
                return {'tool': 'read_spec', 'ids': ['S999']}
            return super().__call__(system_prompt, user_prompt, images)
    model = BadTool()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    assert any('Unknown source ID' in p.get('tool_result', {}).get('error', '') for p in model.calls)
    usage = json.loads((tmp_path / 'out/plan/payload_metrics.json').read_text())
    assert usage['categories']['tool_followup'] == 1
    assert usage['repeated_component_chars'] > 0


def test_required_fragment_kg_failure_resumes_without_model_regeneration(tmp_path):
    class FailingDelta(KG):
        fail_once = True
        def upsert_planning_delta(self, nodes, edges):
            if self.fail_once:
                self.fail_once = False
                raise OSError('fragment graph temporarily unavailable')
            return super().upsert_planning_delta(nodes, edges)
    kg, model = FailingDelta(tmp_path), FakeModel()
    task, runner = task_and_runner(tmp_path, model, kg=kg)
    with pytest.raises(PlanningEnvironmentError, match='fragment KG'):
        runner.run(task, end_stage='stage6')
    assert len(model.calls) == 4
    assert (tmp_path / 'out/generate/fragments/dut/compute.v').is_file()
    result = runner.run(task, resume=True, end_stage='stage6')
    assert result.status == 'completed'
    assert len(model.calls) == 4
    assert len(kg.deltas) == 1


def test_frozen_top_is_independent_of_runtime_task_identity(tmp_path):
    task, runner = task_and_runner(tmp_path)
    task = task.model_copy(update={'task_id': 'sample_identity', 'required_top_module': ''})
    result = runner.run(task, end_stage='stage6')
    assert result.task_id == 'sample_identity' and result.module_order == ['dut']
    assert task.required_top_module == ''


def test_reserved_module_name_is_a_local_architecture_issue():
    from zerorepo.rtl_impl.module_planner.schemas.compact import Architecture, Module
    candidate = Architecture(modules=[Module(name='module', goal='invalid name', requirement_refs=[])])
    issues = architecture_issues(candidate, top='module', requirements=[])
    assert issues[0].path == ('modules', 0)
    assert 'Invalid Verilog module name' in issues[0].message


def test_directory_input_resolves_hardware_top_instead_of_task_label(tmp_path):
    class DirectoryModel(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'resolve_top':
                self.calls.append(p)
                return {'top_module': 'top'}
            return super().__call__(system_prompt, user_prompt, images)
    specs = tmp_path / 'specs';specs.mkdir()
    (specs / 'leaf.md').write_text('Invert input a to output y.')
    (specs / 'main.md').write_text('The top module instantiates one leaf.')
    task = PlannerTaskInput(task_id='runtime_label', spec_md_files=[str(specs)], rtl_flow='repo')
    backend = DirectoryModel()
    runner = PlannerRunner(output_root=tmp_path / 'out', llm_backend=backend,
                           debug_config=RtlDebugConfig(enabled=False))
    result = runner.run(task, end_stage='stage4')
    assert list(result) == ['leaf2', 'top']
    assert (tmp_path / 'out/plan/sources/D2.md').is_file()
    assert sum(p['operation'] == 'resolve_top' for p in backend.calls) == 1
    assert not any('runtime_label' in json.dumps(p) for p in backend.calls)


def test_transport_attempt_budget_is_cumulative_across_resume(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.execution import RequestExecutor, PlanningBudgetExceeded
    spec = tmp_path / 'budget.md'
    spec.write_text('A minimal combinational module.')
    task = PlannerTaskInput(task_id='budget', spec_md_files=[str(spec)])
    executor = RequestExecutor(tmp_path, policy={'max_api_attempts': 2})
    executor.begin_run(task, resume=False)
    with executor.node('stage3_module_skeletons', 'dut', 'skeleton', {}) as node:
        node.consume()
    restored = RequestExecutor(tmp_path, policy={'max_api_attempts': 2})
    restored.begin_run(task, resume=True)
    with restored.node('stage3_module_skeletons', 'dut', 'skeleton', {}) as node:
        node.consume()
        with pytest.raises(PlanningBudgetExceeded):node.consume()
        assert node.state.api_attempts == 2


def test_resume_keeps_accepted_fragments_and_sends_only_direct_dependency(tmp_path):
    class ThreeBlocks(FakeModel):
        interrupted = False
        def __call__(self, system_prompt, user_prompt, images=None):
            payload = json.loads(user_prompt)
            operation = payload['operation']
            if operation == 'skeleton':
                self.calls.append(payload)
                return {'declarations': 'wire x, t;', 'blocks': [
                    {'id': 'invert', 'kind': 'combinational', 'goal': 'Invert input',
                     'reads': ['a'], 'writes': ['x'], 'requirement_refs': ['R1']},
                    {'id': 'buffer', 'kind': 'combinational', 'goal': 'Forward inversion',
                     'reads': ['x'], 'writes': ['t'], 'depends_on': ['invert'], 'requirement_refs': ['R1']},
                    {'id': 'output', 'kind': 'combinational', 'goal': 'Drive output',
                     'reads': ['t'], 'writes': ['y'], 'depends_on': ['buffer'], 'requirement_refs': ['R1']}]}
            if operation.startswith('fragment_'):
                self.calls.append(payload)
                if operation == 'fragment_output' and not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt()
                return {'code': {'fragment_invert': 'assign x = ~a;',
                    'fragment_buffer': 'assign t = x;', 'fragment_output': 'assign y = t;'}[operation]}
            return super().__call__(system_prompt, user_prompt, images)
    model = ThreeBlocks()
    task, runner = task_and_runner(tmp_path, model)
    with pytest.raises(KeyboardInterrupt):runner.run(task, end_stage='stage6')
    before = len(model.calls)
    result = runner.run(task, resume=True, end_stage='stage6')
    assert result.status == 'completed'
    assert [p['operation'] for p in model.calls[before:]] == ['fragment_output']
    context = model.calls[-1]['context']
    assert list(context['direct_dependencies']) == ['buffer']
    assert 'assign x = ~a;' not in json.dumps(context)
    assert 'assign t = x;' in context['direct_dependencies']['buffer']['code']


@pytest.mark.parametrize('flow', ['repo', 'module'])
def test_kg_bootstrap_state_does_not_count_as_legacy_plan(tmp_path, flow):
    from zerorepo.rtl_impl.planning_version import require_case_version
    task, runner = task_and_runner(tmp_path, flow=flow)
    state = tmp_path / 'out/plan/state/kg/rtl_kg_state.json'
    state.parent.mkdir(parents=True)
    state.write_text('{"initialized":true}')
    require_case_version(tmp_path / 'out')
    runner.run(task, end_stage='stage4')
    require_case_version(tmp_path / 'out')
    assert (tmp_path / 'out/plan/state/planning_version.json').is_file()
    assert state.read_text() == '{"initialized":true}'


@pytest.mark.parametrize('artifact', ['stage1/contracts.json', 'state/execution/old.json',
                                     'state/kg/planning_kg_projection.json'])
def test_kg_bootstrap_exception_does_not_allow_old_planning_artifacts(tmp_path, artifact):
    from zerorepo.rtl_impl.planning_version import require_case_version
    task, runner = task_and_runner(tmp_path)
    state = tmp_path / 'out/plan/state/kg/rtl_kg_state.json'
    state.parent.mkdir(parents=True)
    state.write_text('{"initialized":true}')
    old = tmp_path / 'out/plan' / artifact
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text('{"legacy":true}')
    before = {p: p.read_bytes() for p in (tmp_path / 'out').rglob('*') if p.is_file()}
    with pytest.raises(ValueError, match='Legacy'):require_case_version(tmp_path / 'out')
    with pytest.raises(ValueError, match='Legacy'):runner.run(task, resume=True)
    assert before == {p: p.read_bytes() for p in (tmp_path / 'out').rglob('*') if p.is_file()}


def test_real_main_initializes_kg_before_compact_planning_and_resumes(tmp_path, monkeypatch):
    import importlib.util
    import logging
    from types import SimpleNamespace
    import yaml
    import zerorepo.rtl_impl.module_planner as planner
    from zerorepo.rtl_impl.rtl_kg_service import RTLKgService

    root = Path(__file__).resolve().parents[1]
    module = importlib.util.spec_from_file_location('compact_main_kg_startup', root / 'main.py')
    entry = importlib.util.module_from_spec(module)
    module.loader.exec_module(entry)
    public = tmp_path / 'input';public.mkdir()
    source = public / 'spec.md';source.write_text('# Behavior\nInvert input a to y.')
    boundary = {'task_level': 'module', 'top_module': 'dut',
                'target_interface': 'module dut(input a, output y); endmodule',
                'external_modules': [], 'dependency_interfaces': {}}
    context = public / 'task_context.json';context.write_text(json.dumps(boundary))
    descriptor = tmp_path / 'descriptor.json';descriptor.write_text(json.dumps({'snapshot': str(public)}))
    monkeypatch.setenv('ZEROREPO_RTL_MODULE_DESCRIPTOR', str(descriptor))
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'llm': {'provider': 'openai', 'model': 'offline-test',
        'api_key': 'test-only-credential'}, 'rtl_kg': {'enabled': True, 'mode': 'required'},
        'rtl_debug': {'enabled': False}}))
    initialized = []
    def initialize(service):
        # Use the real service state writer and real checkpoint path. Only the
        # database transport is stubbed; main and PlannerRunner are unchanged.
        service._save_state({'initialized': True, 'repo_uid': service.repo_uid})
        initialized.append(service.state_path)
    monkeypatch.setattr(RTLKgService, 'initialize', initialize)
    monkeypatch.setattr(RTLKgService, 'query', lambda *args, **kwargs: {'rows': []})
    monkeypatch.setattr(RTLKgService, 'upsert_planning_projection', lambda *args, **kwargs: {})
    backend, runner_class = FakeModel(), planner.PlannerRunner
    def runner_factory(**kwargs):
        kwargs['llm_backend'] = backend
        return runner_class(**kwargs)
    monkeypatch.setattr(planner, 'PlannerRunner', runner_factory)
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / 'workspace'
    args = SimpleNamespace(config=str(config), checkpoint=str(tmp_path / 'checkpoint'),
        repo=str(workspace), phase='rtl_planner', rtl_spec=str(source), rtl_output_dir=str(workspace),
        llm_config=None, log_file=None, rtl_task_context=str(context), rtl_flow='module',
        rtl_stop_after='plan', resume=False, force_rebuild=False)
    logger = logging.getLogger('compact-main-kg-startup')
    try:
        assert entry.run_zerorepo(args, logger)
        assert initialized == [workspace / 'plan/state/kg/rtl_kg_state.json']
        assert [p['operation'] for p in backend.calls] == ['requirements_1', 'internal_responsibilities', 'skeleton']
        assert (workspace / 'plan/stage4/modules/dut/tasks.json').is_file()
        before = len(backend.calls)
        args.resume = True
        assert entry.run_zerorepo(args, logger)
        assert len(backend.calls) == before
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


@pytest.mark.parametrize('wrapper', ['tool_call', 'tool_calls'])
def test_vendor_xml_read_spec_executes_without_format_repair(tmp_path, wrapper):
    class XMLModel(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            payload = json.loads(user_prompt)
            if payload['operation'].startswith('fragment_') and not self.tool_used:
                self.calls.append(payload)
                self.tool_used = True
                return f'<{wrapper}>\n<invoke name="read_spec"><parameter name="ids">["S1"]</parameter></invoke>\n</{wrapper}>'
            return super().__call__(system_prompt, user_prompt, images)
    model = XMLModel()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    followup = model.calls[-1]
    assert 'S1' in followup['tool_result'] and 'errors' not in followup
    rows = [json.loads(line) for line in (tmp_path / 'out/plan/payload_usage.jsonl').read_text().splitlines()]
    assert rows[-1]['category'] == 'tool_followup'
    assert len(model.calls) == 5


def test_valid_tool_call_clears_a_prior_format_error(tmp_path):
    class Model(FakeModel):
        phase = 0
        def __call__(self, system_prompt, user_prompt, images=None):
            payload = json.loads(user_prompt)
            if payload['operation'].startswith('fragment_') and self.phase < 2:
                self.calls.append(payload)
                self.phase += 1
                return 'invalid JSON' if self.phase == 1 else {'tool': 'read_spec', 'ids': ['S1']}
            return super().__call__(system_prompt, user_prompt, images)
    model = Model()
    task, runner = task_and_runner(tmp_path, model)
    runner.run(task, end_stage='stage6')
    assert 'errors' not in model.calls[-1]
    assert 'S1' in model.calls[-1]['tool_result']


def test_xml_normalization_does_not_relax_artifact_json_or_execute_unknown_tools():
    from zerorepo.rtl_impl.module_planner.utils.compact_planning import planning_response
    assert planning_response('<tool_call><invoke name="read_context"><parameter name="module">dut</parameter></invoke></tool_call>') == {'tool': 'read_context', 'module': 'dut'}
    for invalid in ['<top_module>dut</top_module>', '<tool_call><invoke name="shell"/></tool_call>',
                    '<tool_calls><invoke name="read_spec"/><invoke name="read_spec"/></tool_calls>',
                    '{"requirements": [{"text": "truncated"']:
        with pytest.raises(ValueError):planning_response(invalid)


def test_real_aes_public_testbench_supplies_canonical_top_without_model_request():
    from zerorepo.rtl_spec_reader import public_testbench_top
    root = Path(__file__).resolve().parents[1]
    spec = root / 'rtl_dataset/aes_cipher_top/aes_cipher_top.md'
    assert 'aes_cipher_top' not in spec.read_text()
    assert public_testbench_top(spec) == 'aes_cipher_top'


def test_public_testbench_top_is_not_inferred_from_runtime_or_filename(tmp_path):
    from zerorepo.rtl_spec_reader import public_testbench_top
    spec = tmp_path / 'unrelated_runtime_name.md';spec.write_text('AES behavior')
    assert public_testbench_top(spec) is None
    verify = tmp_path / 'verify_test';verify.mkdir()
    tb = verify / 'public_testbench.sv'
    tb.write_text('module tb; ref_chip good1(); expected_top dut(); endmodule')
    assert public_testbench_top(spec) == 'expected_top'
    tb.write_text('module tb; first dut(); second u_dut(); endmodule')
    assert public_testbench_top(spec) is None


def test_real_main_repo_flow_uses_public_tb_top_without_resolve_top(tmp_path, monkeypatch):
    import importlib.util
    import logging
    from types import SimpleNamespace
    import yaml
    import zerorepo.rtl_impl.module_planner as planner
    root = Path(__file__).resolve().parents[1]
    module = importlib.util.spec_from_file_location('compact_main_repo_top', root / 'main.py')
    entry = importlib.util.module_from_spec(module);module.loader.exec_module(entry)
    public = tmp_path / 'input';public.mkdir()
    source = public / 'unrelated_case_label.md';source.write_text('Invert a to y through a leaf module.')
    verify = public / 'verify_test';verify.mkdir()
    (verify / 'public_testbench.sv').write_text('module tb; ref_top good1(); top top_module1(); endmodule')
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'llm': {'provider': 'openai', 'model': 'offline-test',
        'api_key': 'test-only-credential'}, 'rtl_kg': {'enabled': False}, 'rtl_debug': {'enabled': False}}))
    backend, real_runner = FakeModel(), planner.PlannerRunner
    def factory(**kwargs):
        kwargs['llm_backend'] = backend
        return real_runner(**kwargs)
    monkeypatch.setattr(planner, 'PlannerRunner', factory)
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / 'workspace'
    args = SimpleNamespace(config=str(config), checkpoint=str(tmp_path / 'checkpoint'), repo=str(workspace),
        phase='rtl_planner', rtl_spec=str(source), rtl_output_dir=str(workspace), llm_config=None, log_file=None,
        rtl_task_context=None, rtl_flow='repo', rtl_stop_after='plan', resume=False, force_rebuild=False)
    logger = logging.getLogger('compact-main-public-tb-top')
    try:
        assert entry.run_zerorepo(args, logger)
        assert not any(p['operation'] == 'resolve_top' for p in backend.calls)
        assert json.loads((workspace / 'plan/stage1/target.json').read_text()) == {'top_module': 'top'}
        assert (workspace / 'plan/stage4/modules/top/tasks.json').is_file()
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler);handler.close()


def register_fixture():
    skeleton = Skeleton(header='module control_fsm(input clk, rst, input [2:0] next_state, input enable, output reg [2:0] state_r);',
        declarations="localparam [2:0] ST_IDLE=3'd0, ST_ACTIVE=3'd1;",
        blocks=[Block(id='state_register', kind='sequential', goal='Update or reset state register',
                      reads=['next_state'], writes=['state_r'], clock_events=['posedge clk', 'negedge rst'])])
    code = '''always @(posedge clk or negedge rst) begin
    if (!rst) state_r <= ST_IDLE;
    else state_r <= next_state;
end'''
    return skeleton, skeleton.blocks[0], code


def test_state_register_accepts_implicit_reset_and_parameter_reads():
    skeleton, block, code = register_fixture()
    assert fragment_issues(code, skeleton, block)[0] == []
    assert fragment_issues(code.replace('ST_IDLE', 'ST_ACTIVE'), skeleton, block)[0] == []


def test_implicit_reads_keep_data_and_clock_boundaries_enforced():
    skeleton, block, code = register_fixture()
    errors = fragment_issues(code.replace('else state_r', 'else if (enable) state_r'), skeleton, block)[0]
    assert any(e.message == 'Unplanned shared reads: enable' for e in errors)
    errors = fragment_issues(code.replace('negedge rst', 'posedge rst'), skeleton, block)[0]
    assert any('clock/reset events differ' in e.message for e in errors)
    errors = fragment_issues(code.replace('state_r <= ST_IDLE', 'enable <= ST_IDLE'), skeleton, block)[0]
    assert any('drives another block shared signal' in e.message for e in errors)


def test_header_and_comma_separated_parameters_are_immutable_shared_context():
    from zerorepo.rtl_impl.module_planner.utils.compact_planning import frame_constants, frame_symbols
    frame = 'module dut #(parameter W=8, parameter N=2)(output [W-1:0] y); localparam A=1, B=2; endmodule'
    assert frame_constants(frame) == {'W', 'N', 'A', 'B'}
    assert {'W', 'N', 'A', 'B', 'y'} <= frame_symbols(frame)
    skeleton, block, _ = register_fixture()
    block.writes = ['ST_ACTIVE']
    assert any('Cannot drive parameter constant' in e.message for e in skeleton_issues(
        skeleton, name='control_fsm', requirement_ids=[]))


def test_correct_register_candidate_needs_no_fragment_repair_request(tmp_path):
    class Model(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            payload = json.loads(user_prompt)
            if payload['operation'] == 'skeleton':
                self.calls.append(payload)
                return {'declarations': "localparam LOW=1'b0, HIGH=1'b1;", 'blocks': [
                    {'id': 'state_register', 'kind': 'sequential', 'goal': 'Capture a, reset y low',
                     'reads': ['a'], 'writes': ['y'], 'clock_events': ['posedge clk', 'negedge rst'],
                     'requirement_refs': ['R1']}]}
            if payload['operation'] == 'fragment_state_register':
                self.calls.append(payload)
                return {'code': 'always @(posedge clk or negedge rst) if (!rst) y <= LOW; else y <= a;'}
            return super().__call__(system_prompt, user_prompt, images)
    model = Model()
    task, runner = task_and_runner(tmp_path, model)
    task.module_task_context['target_interface'] = 'module dut(input clk, rst, a, output reg y); endmodule'
    runner.llm_client.executor.max_attempts = 1
    result = runner.run(task, end_stage='stage6')
    assert result.status == 'completed'
    assert sum(p['operation'] == 'fragment_state_register' for p in model.calls) == 1
    assert not any(p['operation'] == 'replace_entities' for p in model.calls)


@pytest.mark.parametrize('declarations,invalid', [
    ('localparam [7:0] SBOX [0:255];', True),
    ('localparam A=1, B;', True),
    ('localparam A=1, B=2;', False),
    ('reg [7:0] table_data [0:255];', False),
])
def test_shared_localparams_cannot_be_deferred_to_fragments(declarations, invalid):
    skeleton = Skeleton(header='module dut(input a, output y);', declarations=declarations,
        blocks=[Block(id='lookup', kind='combinational', goal='Lookup', reads=['a'], writes=['y'])])
    issues = skeleton_issues(skeleton, name='dut', requirement_ids=[])
    assert bool(issues) == invalid
    if invalid:
        assert all(i.path == ('declarations',) and 'needs its value' in i.message for i in issues)


@pytest.mark.parametrize('interrupt_correction', [False, True])
def test_saved_sbox_code_only_correction_is_accepted_and_resumable(tmp_path, interrupt_correction):
    fixture = json.loads((Path(__file__).parent / 'fixtures/module_flow/aes_sbox_codegen_repair.json').read_text())
    class Model(FakeModel):
        def __init__(self):
            super().__init__()
            self.interrupt_correction = interrupt_correction

        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'skeleton':
                self.calls.append(p)
                return {'declarations': '', 'blocks': [
                    {'id': 'sbox_rom', 'kind': 'function', 'goal': 'AES lookup', 'reads': ['a'],
                     'writes': [], 'requirement_refs': ['R1']},
                    {'id': 'lookup', 'kind': 'combinational', 'goal': 'Drive b', 'reads': ['a'],
                     'writes': ['b'], 'depends_on': ['sbox_rom'], 'requirement_refs': ['R1']}]}
            if p['operation'] == 'fragment_sbox_rom':
                self.calls.append(p)
                if 'errors' not in p:return fixture['invalid']
                assert 'candidate' in p and 'replacements' not in p
                if self.interrupt_correction:
                    self.interrupt_correction = False
                    raise KeyboardInterrupt()
                return fixture['corrected']
            if p['operation'] == 'fragment_lookup':
                self.calls.append(p)
                assert p['context']['direct_dependencies']['sbox_rom']['code'] == fixture['corrected']['code']
                return {'code': 'assign b = sbox_rom(a);'}
            return super().__call__(system_prompt, user_prompt, images)
    model = Model()
    task, runner = task_and_runner(tmp_path, model)
    task.module_task_context['target_interface'] = 'module dut(input [7:0] a, output [7:0] b); endmodule'
    if interrupt_correction:
        with pytest.raises(KeyboardInterrupt):runner.run(task, end_stage='stage6')
    result = runner.run(task, resume=interrupt_correction, end_stage='stage6')
    assert result.status == 'completed'
    assert not any(p['operation'] in {'replace_entities', 'integration_once'} for p in model.calls)
    fragment = tmp_path / 'out/generate/fragments/dut/sbox_rom.v'
    assert fragment.read_text() == fixture['corrected']['code']
    assert sum(p['operation'] == 'fragment_sbox_rom' for p in model.calls) == 2 + int(interrupt_correction)
    node = next(json.loads(f.read_text()) for f in (tmp_path / 'out/plan/state/execution').glob('*.json')
                if json.loads(f.read_text()).get('operation') == 'fragment_sbox_rom')
    assert node['api_attempts'] == 2 + int(interrupt_correction)


def test_code_only_correction_still_rejects_shared_driver_violation(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.execution import PlanningBudgetExceeded
    class Model(FakeModel):
        def __call__(self, system_prompt, user_prompt, images=None):
            p = json.loads(user_prompt)
            if p['operation'] == 'fragment_compute':
                self.calls.append(p)
                return {'code': 'assign a = y;'}
            return super().__call__(system_prompt, user_prompt, images)
    model = Model()
    task, runner = task_and_runner(tmp_path, model)
    runner.llm_client.executor.max_attempts = 2
    with pytest.raises(PlanningBudgetExceeded):runner.run(task, end_stage='stage5')
    calls = [p for p in model.calls if p['operation'] == 'fragment_compute']
    assert len(calls) == 2
    assert any('drives another block' in e['message'] for e in calls[-1]['errors'])
    assert not (tmp_path / 'out/generate/fragments/dut/compute.v').exists()


def test_saved_key_store_array_writes_and_case_reads_are_recognized():
    fixture = json.loads((Path(__file__).parent / 'fixtures/module_flow/aes_inv_key_store_write.json').read_text())
    skeleton = Skeleton.model_validate(fixture['skeleton'])
    block = skeleton.blocks[0]
    issues, report = fragment_issues(fixture['candidate'], skeleton, block)
    assert issues == []
    assert report.writes == ['kb']
    assert len(report.assignments) == 11
    assert {a.operator for a in report.assignments} == {'<='}
    assert all(a.clock_events == ['posedge clk'] for a in report.assignments)
    assert {'state', 'kcnt', 'key', 'wk0', 'wk1', 'wk2', 'wk3'} <= set(report.reads)
    block.reads.remove('kcnt')
    assert any(i.message == 'Unplanned shared reads: kcnt' for i in fragment_issues(
        fixture['candidate'], skeleton, block)[0])


@pytest.mark.parametrize('target', ['mem[idx]', 'mem[2]', 'mem[idx][3:0]'])
def test_indexed_nonblocking_assignment_preserves_boundaries(target):
    skeleton = Skeleton(header='module dut(input clk, gate, input [3:0] idx, input [7:0] data);',
        declarations='reg [7:0] mem[0:15]; reg [7:0] other[0:15];',
        blocks=[Block(id='store', kind='sequential', goal='Store data', reads=['gate','idx','data'],
                      writes=['mem'], clock_events=['posedge clk'])])
    block = skeleton.blocks[0]
    code = f'always @(posedge clk) if (gate) {target} <= data;'
    issues, report = fragment_issues(code, skeleton, block)
    assert issues == []
    assert report.writes == ['mem']
    assert report.assignments[0].targets == [target]
    if 'idx' in target:assert 'idx' in report.reads
    assert any('drives another block' in i.message for i in fragment_issues(code.replace('mem[','other['),skeleton,block)[0])
    assert any('clock/reset events differ' in i.message for i in fragment_issues(code.replace('posedge','negedge'),skeleton,block)[0])


def test_array_write_drivers_remain_checked_after_assembly():
    from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import assembly_issues
    skeleton = Skeleton(header='module dut(input clk, input [7:0] d);', declarations='reg [7:0] mem[0:3];',
        blocks=[Block(id='store', kind='sequential', goal='Store', reads=['d'],writes=['mem'],clock_events=['posedge clk'])])
    code = skeleton.header + skeleton.declarations + 'always @(posedge clk) mem[0] <= d;'
    assert assembly_issues(code+'always @(posedge clk) mem[1] <= d; endmodule',skeleton,'dut')[0] == []
    issues, _ = assembly_issues(code+'always @(posedge clk) mem[0] <= d; endmodule',skeleton,'dut')
    assert 'Multiple drivers: mem' in issues


def test_real_clocking_block_drive_is_not_an_ordinary_array_assignment():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    code = 'module dut(input clk, d); logic q; clocking cb @(posedge clk); output q; endclocking initial cb.q <= d; endmodule'
    report = analyze_rtl(code,full_module=True)
    assert report.writes == []
    assert 'Clocking-block drive requires elaboration' in report.diagnostics


def init_round_fixture():
    fixture = json.loads((Path(__file__).parent / 'fixtures/module_flow/aes_inv_init_round_array.json').read_text())
    block = Block(id='init_round', kind='combinational', goal='Initial round',
                  reads=['text_in_r', 'w0', 'w1', 'w2', 'w3'], writes=['sa_init'])
    return fixture, Skeleton(header=fixture['frame'].splitlines()[0],
        declarations='\n'.join(fixture['frame'].splitlines()[1:-1]), blocks=[block]), block


def test_real_init_round_compiler_and_structural_checks(tmp_path):
    from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import assembly_issues
    fixture, skeleton, block = init_round_fixture()
    issues, report = fragment_issues(fixture['candidate'], skeleton, block, evidence_dir=tmp_path)
    assert issues == []
    assert report.syntax_check['status'] == 'pass' and report.structural_status == 'checked'
    assert report.writes == ['sa_init'] and len(report.assignments) == 16
    assert len(report.syntax_check['net_select_groups']) == 16
    assert report.assignments[0].targets == ['sa_init[0][0]']
    assert set(report.reads) == set(block.reads)
    assert (Path(report.syntax_check['evidence_directory'])/'candidate.sv').read_text().endswith(
        fixture['candidate']+'\nendmodule\n')
    full = skeleton.header+'\n'+skeleton.declarations+'\n'+fixture['candidate']+'\nendmodule\n'
    assert assembly_issues(full,skeleton,'aes_inv_cipher_top')[0] == []
    duplicate = full.replace('endmodule', 'assign sa_init[0][0] = 8\'h0;\nendmodule')
    assert 'Multiple drivers: sa_init' in assembly_issues(duplicate,skeleton,'aes_inv_cipher_top')[0]


@pytest.mark.parametrize('mutation, expected', [
    ('write', 'drives another block'), ('read', 'Unplanned shared reads'),
    ('clock', 'clock/reset events differ')])
def test_compiler_disambiguation_retains_module_boundaries(mutation, expected):
    fixture,skeleton,block = init_round_fixture()
    code=fixture['candidate']
    if mutation=='write':code=code.replace('sa_init[','sa_sr[')
    elif mutation=='read':block.reads.remove('w0')
    else:block.clock_events=['posedge clk']
    assert any(expected in i.message for i in fragment_issues(code,skeleton,block)[0])


def test_compiler_error_is_not_a_tree_sitter_verdict(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import check_compiler
    result=check_compiler('module dut(input a,output y); assign y = ; endmodule',evidence_dir=tmp_path)
    assert result['status']=='fail' and result['errors']
    assert all('AST' not in e for e in result['errors'])
    warning=check_compiler('module dut(input [7:0] a,output y); assign y=a; endmodule',evidence_dir=tmp_path)
    assert warning['status']=='pass'
    assert 'Warning' in warning['execution']['stderr']


@pytest.mark.parametrize('failure', ['timeout','crash','unknown_exit','no_xml','invalid_xml'])
def test_compiler_infrastructure_failure_is_recoverable(tmp_path,monkeypatch,failure):
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import check_compiler
    import zerorepo.experiments.realbench as rb
    def command(*args,**kwargs):
        if failure=='invalid_xml':
            cmd=args[0]
            Path(cmd[cmd.index('--xml-output')+1]).write_text('<verilator_xml><netlist/></verilator_xml>')
        return {'timed_out':failure=='timeout','exit_code':-9 if failure=='crash' else 2 if failure=='unknown_exit' else 0,
                'stdout':'','stderr':''}
    monkeypatch.setattr(rb,'compile_command',command)
    with pytest.raises(PlanningEnvironmentError):
        check_compiler('module dut; endmodule',evidence_dir=tmp_path)
    result=json.loads(next(tmp_path.glob('*/result.json')).read_text())
    assert result['status']=='tool_error' and result['environment_error']


@pytest.mark.parametrize('corrected', [False, True])
def test_unsupported_structure_retains_candidate_and_resumes_without_paid_correction(tmp_path,monkeypatch,corrected):
    import zerorepo.rtl_impl.module_planner.utils.contract_analysis as analysis
    original=analysis.analyze_rtl
    def unavailable(code,**kwargs):
        report=original(code,**kwargs)
        if code.strip()=='assign y = ~a;':report.diagnostics.append('AST contains ERROR injected parser limitation')
        return report
    class Model(FakeModel):
        def __call__(self,system_prompt,user_prompt,images=None):
            p=json.loads(user_prompt)
            if corrected and p['operation']=='fragment_compute' and 'errors' not in p:
                self.calls.append(p)
                return {'code':'assign a = y;'}
            return super().__call__(system_prompt,user_prompt,images)
    model=Model()
    task,runner=task_and_runner(tmp_path,model)
    monkeypatch.setattr(analysis,'analyze_rtl',unavailable)
    with pytest.raises(PlanningEnvironmentError,match='Compiler accepted RTL'):
        runner.run(task,end_stage='stage6')
    files=tmp_path/'out/plan/state/execution'
    node=next(json.loads(p.read_text()) for p in files.glob('*.json') if json.loads(p.read_text())['operation']=='fragment_compute')
    assert node['candidate']=={'code':'assign y = ~a;'}
    assert node['status']=='interrupted' and node['api_attempts']==1+int(corrected)
    assert not (tmp_path/'out/generate/fragments/dut/compute.v').exists()
    reports=[json.loads(p.read_text()) for p in (tmp_path/'out/generate/metadata/compiler/dut/compute').glob('*/analysis.json')]
    assert any(r['syntax_check']['status']=='pass' and r['structural_status']=='unavailable' for r in reports)
    monkeypatch.setattr(analysis,'analyze_rtl',original)
    runner.run(task,resume=True,end_stage='stage6')
    assert sum(p['operation']=='fragment_compute' for p in model.calls)==1+int(corrected)


def test_ast_failure_in_assembly_never_spends_merge_call(tmp_path,monkeypatch):
    import zerorepo.rtl_impl.module_planner.utils.contract_analysis as analysis
    original=analysis.analyze_rtl
    def unavailable(code,**kwargs):
        report=original(code,**kwargs)
        if kwargs.get('full_module') and 'assign y = ~a;' in code:
            report.diagnostics.append('AST contains ERROR injected assembly limitation')
        return report
    model=FakeModel()
    task,runner=task_and_runner(tmp_path,model)
    monkeypatch.setattr(analysis,'analyze_rtl',unavailable)
    with pytest.raises(PlanningEnvironmentError):runner.run(task,end_stage='stage6')
    assert not any(p['operation']=='integration_once' for p in model.calls)
    nodes=[json.loads(p.read_text()) for p in (tmp_path/'out/plan/state/execution').glob('*.json')]
    assert not any(n['operation']=='integration_once' for n in nodes)
    assert (tmp_path/'out/generate/fragments/dut/compute.v').is_file()


def test_compiler_checks_use_headers_and_interface_stubs(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import checked_analysis
    (tmp_path/'width.vh').write_text('`define WIDTH 8\n')
    code='module dut(input [`WIDTH-1:0] a,output [`WIDTH-1:0] y); child u(.a(a),.y(y)); endmodule'
    result=checked_analysis(code,full_module=True,include_dirs=[tmp_path],headers=['width.vh'],
        interfaces={'child':'module child(input [`WIDTH-1:0] a,output [`WIDTH-1:0] y); endmodule'},
        child_interfaces={'child':[{'name':'a','direction':'input','width':'7:0'},{'name':'y','direction':'output','width':'7:0'}]})
    assert result.syntax_check['status']=='pass'
    assert result.structural_status=='checked'
    assert len(result.instances)==1
