"""Behavioral acceptance of partial refinement, durable budgets and dependency checks."""
import json
from types import SimpleNamespace

import pytest

from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import (
    ExpectedFragmentContract, ModuleContractBundle, RefinementWorkState, SymbolBinding,
)
from zerorepo.rtl_impl.module_planner.utils.contract_refinement import (
    consume_bindings, consume_relations, apply_bindings, run_work,
)
from zerorepo.rtl_impl.module_planner.utils.contract_behavior import run_behavior_checks


def toy():
    task = ExpectedFragmentContract(task_id="T", obligation_ids=["O"], may_write=["y"],
                                    process_kind="combinational")
    bundle = ModuleContractBundle(module="toy", source_fingerprint="s", tasks=[task], symbols=[
        SymbolBinding(name="a", width="8", direction="input"),
        SymbolBinding(name="y", width="8", direction="output", driver_owner="T")])
    return bundle, task, SimpleNamespace(spec_refs=["S001"]), {"blocks": [{"block_id": "S001", "text": "y is a xor 255"}]}


def relation(key=1, **kw):
    return {"key": key, "kind": "combinational", "target": "y", "expression": "a ^ 8'hff",
            "source_refs": ["S001"], "evidence": [{"block_id": "S001", "quote": "y is a xor 255"}], **kw}


def test_bad_source_does_not_discard_valid_relation_and_missing_repair_is_retained():
    b, t, p, specs = toy()
    s = RefinementWorkState(input_fingerprint="k")
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [relation(), relation(2, source_refs=["WRONG"])]}]}, s, b, t, p, specs)
    assert len(s.accepted["relations"]) == 1 and len(s.pending["relations"]) == 1
    consume_relations({"obligations": []}, s, b, t, p, specs)
    assert s.issues and len(s.accepted["relations"]) == 1
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [relation(2)]}]}, s, b, t, p, specs)
    assert not s.issues and len(s.accepted["relations"]) == 2


def test_reset_literal_normalization_and_explicit_semantics():
    b, t, p, specs = toy()
    b.symbols += [SymbolBinding(name="clk", direction="input"), SymbolBinding(name="rst", direction="input")]
    s = RefinementWorkState(input_fingerprint="k")
    raw = relation(kind="state_update", expression="a", clock="clk", edge="posedge", reset_kind="asynchronous", applies_when="1'b1",
                   reset="rst", reset_active="1'b0", reset_value="8'h00")
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [raw]}]}, s, b, t, p, specs)
    assert not s.issues
    assert next(iter(s.accepted["relations"].values()))["reset_active"] == 0
    assert any(e.get("normalization") == "reset_active" for e in s.events)
    s = RefinementWorkState(input_fingerprint="k")
    raw.pop("reset_kind")
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [raw]}]}, s, b, t, p, specs)
    assert not s.accepted["relations"] and s.issues


def test_only_relations_using_unresolved_bindings_are_deferred():
    b, t, p, specs = toy()
    b.symbols.append(SymbolBinding(name="pending_output", width="8", direction="output"))
    state = RefinementWorkState(input_fingerprint="k")
    payload = {"obligations": [{"obligation_id": "O", "relations": [relation(),
        relation(2, expression="pending_output")]}]}
    consume_relations(payload, state, b, t, p, specs)
    assert len(state.accepted["relations"]) == 1 and len(state.pending["relations"]) == 1
    assert "unresolved bindings" in state.issues[0].message
    b.symbols[-1].driver_owner = "U"
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [
        relation(2, expression="pending_output")]}]}, state, b, t, p, specs)
    assert not state.issues and len(state.accepted["relations"]) == 2


def test_support_only_task_cannot_claim_primary_and_accepted_relation_is_frozen():
    b, t, p, specs = toy()
    s = RefinementWorkState(input_fingerprint="k")
    t.obligation_ids = []
    t.supporting_obligation_ids = ["O"]
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [relation()]}]}, s, b, t, p, specs)
    assert not s.accepted["relations"]
    t.obligation_ids = ["O"]
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [relation()]}]}, s, b, t, p, specs)
    consume_relations({"obligations": [{"obligation_id": "O", "relations": [relation(expression="a")]}]}, s, b, t, p, specs)
    assert next(iter(s.accepted["relations"].values()))["expression"] == "a ^ 8'hff"
    assert s.issues


def test_binding_partial_owner_error_preserves_legal_symbols_and_output_is_repairable():
    b, t, _, _ = toy()
    b.symbols[1].driver_owner = ""
    s = RefinementWorkState(input_fingerprint="k")
    good = {"name": "x", "width": "8", "direction": "internal", "driver_owner": "T", "declaration_owner": "T"}
    bad = {**good, "name": "z", "driver_owner": "BAD"}
    consume_bindings({"symbols": [good, bad], "tasks": [{"task_id": "T", "binding_complete": True}]}, s, b)
    assert "x" in s.accepted["symbols"] and "z" in s.pending["symbols"]
    assert "y" not in s.accepted["symbols"]
    consume_bindings({"symbols": [{**bad, "driver_owner": "T"},
                                  {"name": "y", "width": "8", "direction": "output", "driver_owner": "T"}]}, s, b)
    apply_bindings(b, s)
    assert not s.issues and t.binding_complete
    assert set(t.may_write) == {"x", "z", "y"}
    assert "y" not in t.may_declare


def test_duplicate_binding_is_rejected_as_a_group():
    b, _, _, _ = toy()
    b.tasks.append(ExpectedFragmentContract(task_id="U"))
    s = RefinementWorkState(input_fingerprint="k")
    a = {"name": "q", "width": "8", "direction": "internal", "declaration_owner": "T", "driver_owner": "T"}
    consume_bindings({"symbols": [a, {**a, "driver_owner": "U"}]}, s, b)
    assert "q" not in s.accepted["symbols"] and "q" in s.pending["symbols"]


def test_malformed_task_confirmation_keeps_independent_symbol_acceptance():
    b, _, _, _ = toy()
    state = RefinementWorkState(input_fingerprint="k")
    symbol = {"name": "q", "width": "8", "direction": "internal", "declaration_owner": "T", "driver_owner": "T"}
    consume_bindings({"symbols": [symbol], "tasks": [
        {"task_id": "T", "binding_complete": True, "may_declare": None}]}, state, b)
    assert "q" in state.accepted["symbols"]
    assert any(i.code == "structure" for i in state.issues)


def test_binding_issue_does_not_clear_unrelated_task_completeness():
    b, t, _, _ = toy()
    other = ExpectedFragmentContract(task_id="U")
    b.tasks.append(other)
    state = RefinementWorkState(input_fingerprint="k")
    consume_bindings({"symbols": [
        {"name": "y", "width": "8", "direction": "output", "driver_owner": "T"},
        {"name": "bad", "width": "8", "direction": "internal", "declaration_owner": "U", "driver_owner": "UNKNOWN"}],
        "tasks": [{"task_id": name, "binding_complete": True} for name in ("T", "U")]}, state, b)
    apply_bindings(b, state)
    assert t.binding_complete and not other.binding_complete
    assert t.may_write == ["y"] and state.pending["symbols"]["bad"]


def test_partial_binding_never_grants_fragment_port_declaration_rights():
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import check_observed
    b, _, _, _ = toy()
    fragment = analyze_rtl("wire [7:0] y; assign y=a;")
    report = check_observed(b, fragment, task_id="T")
    assert any(i.id == "declaration_permission" and i.status == "fail" for i in report.items)
    module = analyze_rtl("module toy(input [7:0] a, output [7:0] y); assign y=a; endmodule", full_module=True)
    assert not any(i.id == "declaration_permission" for i in check_observed(b, module).items)


def test_retry_epoch_does_not_reactivate_work_from_replaced_planning(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import GenerationContractConfig
    from zerorepo.rtl_impl.module_planner.utils import generation_contracts as contracts
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json
    b, _, _, _ = toy()
    contracts._seal(b)
    layout = ArtifactLayout(tmp_path)
    atomic_write_json(layout.generation_contract_bundle("toy"), b.model_dump())
    atomic_write_json(layout.contract_refinement("toy") / "bindings" / "old.json", {
        "schema_version": "contract_refinement_work_v1", "source_fingerprint": "old-planning",
        "retry_epoch": 0, "finished": False, "issues": ["unresolved"]})
    monkeypatch.setattr(contracts, "inherited_bundle", lambda *args: b)
    assert contracts.refine_bundle(None, tmp_path, "toy", None, {}, {}, reuse_only=True,
        config=GenerationContractConfig(refinement_retry_epoch=1)).contract_fingerprint == b.contract_fingerprint


def test_tool_error_cannot_be_summarized_as_verified(tmp_path):
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ContractCheckReport
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import _seal, write_summary
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json
    from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint
    layout = ArtifactLayout(tmp_path)
    layout.rtl.mkdir(parents=True)
    code = "module toy(input [7:0] a, output [7:0] y); assign y = a; endmodule"
    (layout.rtl / "toy.v").write_text(code)
    b, _, _, _ = toy()
    _seal(b)
    atomic_write_json(layout.generation_contract_bundle("toy"), b.model_dump())
    report = ContractCheckReport(module="toy", phase="final", code_fingerprint=fingerprint(code),
        contract_fingerprint=b.contract_fingerprint, checker_version="test", tool_errors=["tool timed out"])
    atomic_write_json(layout.contract_checks("toy"), report.model_dump())
    result = write_summary(tmp_path, ["toy"])
    assert result["verification_status"] == "incomplete"
    assert result["modules"][0]["tool_errors"] == ["tool timed out"]


def test_post_syntax_refresh_preserves_repair_consumption(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import _seal, check_module
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json
    b, _, _, _ = toy()
    _seal(b)
    layout = ArtifactLayout(tmp_path)
    atomic_write_json(layout.generation_contract_bundle("toy"), b.model_dump())
    code = "module toy(input [7:0] a,output [7:0] y); assign y=a; endmodule"
    report = check_module(tmp_path, "toy", code, phase="post_merge", simulate=False)
    report.repair_attempts = 2
    atomic_write_json(layout.contract_checks("toy"), report.model_dump())
    refreshed = check_module(tmp_path, "toy", code.replace("y=a", "y=~a"), phase="post_syntax", simulate=False)
    assert refreshed.code_fingerprint != report.code_fingerprint
    assert refreshed.repair_attempts == 2


def test_merge_repair_budget_survives_phases_and_imports_interrupted_request(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import Stage6MergeAgent
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ContractCheckItem, ContractCheckReport
    from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json
    from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint
    layout = ArtifactLayout(tmp_path)
    bundle = layout.generation_contract_bundle('toy')
    atomic_write_json(bundle, {'retained': 'fixture'})
    atomic_write_json(tmp_path / 'generate/traces/requests/stage6_contract_repair/toy/previous/status.json',
        {'updated_at_ns': bundle.stat().st_mtime_ns + 1, 'status': 'completed'})
    code = 'module toy(input a,output y); assign y=a; endmodule'
    path = tmp_path / 'toy.v'
    path.write_text(code)
    calls = []
    client = SimpleNamespace(request_options=lambda **kw: None,
                             complete=lambda **kw: calls.append(kw) or code)
    def check(root, module, text, *, phase, **kw):
        return ContractCheckReport(module=module, phase=phase, code_fingerprint=fingerprint(text),
            contract_fingerprint='frozen', checker_version='test', items=[ContractCheckItem(
                id='behavior', method='simulation', status='fail', message='Known deviation')])
    monkeypatch.setattr('zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent.check_module', check)
    first = Stage6MergeAgent(client, output_root=tmp_path, workspace_root=tmp_path)
    result = first.check_contracts('toy', path, phase='post_merge', repair_context='Frozen spec')
    assert len(calls) == 1 and result.repair_attempts == 2
    restored = Stage6MergeAgent(client, output_root=tmp_path, workspace_root=tmp_path)
    result = restored.check_contracts('toy', path, phase='post_syntax', repair_context='Frozen spec')
    assert len(calls) == 1 and result.repair_attempts == 2
    budget = next(layout.contract_refinement('toy').glob('merge_repairs/*.json'))
    damaged = json.loads(budget.read_text())
    damaged['attempts'] = 0
    budget.write_text(json.dumps(damaged))
    result = restored.check_contracts('toy', path, phase='final', repair_context='Frozen spec')
    assert result is None and len(calls) == 1


def test_work_resume_keeps_accepted_entries_and_budget_epoch_only_retries_unresolved(tmp_path):
    b, t, p, specs = toy()
    calls = []
    replies = [{"obligations": [{"obligation_id": "O", "relations": [relation(), relation(2, source_refs=["BAD"])]}]}] + [
        {"obligations": []}] * 2
    def complete(**kw):
        calls.append(kw)
        return replies.pop(0)
    client = SimpleNamespace(complete=complete)
    def consume(raw, state):
        consume_relations(raw, state, b, t, p, specs)
    work = run_work(client, tmp_path, "toy", "task", {"source": "s"}, "schema", 0, consume)
    assert work.total_attempts == 3 and len(work.accepted["relations"]) == 1
    assert run_work(client, tmp_path, "toy", "task", {"source": "s"}, "schema", 0, consume).total_attempts == 3
    assert len(calls) == 3
    replies.append({"obligations": [{"obligation_id": "O", "relations": [relation(2)]}]})
    work = run_work(client, tmp_path, "toy", "task", {"source": "s"}, "schema", 1, consume)
    assert work.total_attempts == 4 and work.finished and not work.issues
    assert len(work.accepted["relations"]) == 2


def test_cancel_is_not_swallowed_and_replays_inflight_turn(tmp_path):
    def cancel(**kw):
        raise KeyboardInterrupt()
    client = SimpleNamespace(complete=cancel)
    with pytest.raises(KeyboardInterrupt):
        run_work(client, tmp_path, "toy", "task", {}, "schema", 0, lambda raw, state: None)
    path = next(ArtifactLayout(tmp_path).contract_refinement("toy").rglob("*.json"))
    assert json.loads(path.read_text())["inflight"]
    def consume(raw, state):
        state.accepted = raw
        state.issues = []
    state = run_work(SimpleNamespace(complete=lambda **kw: {"ok": True}), tmp_path, "toy", "task", {}, "schema", 0, consume)
    assert state.attempts == 1 and state.accepted == {"ok": True}


def test_response_persisted_before_cancel_does_not_grant_an_extra_model_turn(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.contract_harness import ContractHarness
    calls = []
    client = SimpleNamespace(complete=lambda **kw: calls.append(kw) or {"wrong": True})
    def interrupt_after_response(raw):
        raise KeyboardInterrupt()
    args = dict(instructions="schema", context={"input": "same"})
    with pytest.raises(KeyboardInterrupt):
        ContractHarness(client, tmp_path, module="toy", stage="repair", max_repairs=0).run(
            **args, validate=interrupt_after_response)
    def reject(raw):
        raise ValueError("wrong response")
    with pytest.raises(ValueError, match="budget exhausted"):
        ContractHarness(client, tmp_path, module="toy", stage="repair", max_repairs=0).run(
            **args, validate=reject)
    assert len(calls) == 1


def test_real_partial_contract_checks_dependencies_and_injected_mapping(tmp_path):
    import shutil
    if not shutil.which("verilator"):
        pytest.skip("Verilator unavailable")
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import BehaviorRelation
    b, t, p, specs = toy()
    t.relations = [BehaviorRelation(id="R", obligation_id="O", kind="combinational", target="y", expression="a ^ 8'hff")]
    assert not t.binding_complete
    code = "module toy(input [7:0] a, output [7:0] y); assign y = a ^ 8'hff; endmodule"
    unrelated = tmp_path / "broken_unrelated.v"
    unrelated.write_text("module broken_unrelated; assign = ; endmodule")
    items, errors = run_behavior_checks(b, code, tmp_path / "good", phase="fragment", vectors=8,
                                       support_files=[str(unrelated)])
    assert not errors and items[0].status == "pass"
    items, _ = run_behavior_checks(b, code.replace("a ^ 8'hff", "a"), tmp_path / "bad", phase="fragment", vectors=8)
    assert items[0].status == "fail"
    t.relations[0].expression = "x"
    b.symbols.append(SymbolBinding(name="x", width="8"))
    items, _ = run_behavior_checks(b, code, tmp_path / "missing", phase="fragment", vectors=8)
    assert items[0].status == "unknown" and "not-yet-generated" in items[0].message
    code = code.replace("assign y = a ^ 8'hff;", "wire [7:0] x; assign x=a^8'hff; assign y=x;")
    items, errors = run_behavior_checks(b, code, tmp_path / "ready", phase="fragment", vectors=8)
    assert not errors and items[0].status == "pass"


def test_support_selection_keeps_transitive_instances_and_ignores_unrelated_errors(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    from zerorepo.rtl_impl.module_planner.utils.contract_behavior import _support_dependencies
    child = tmp_path / "child.v"
    grandchild = tmp_path / "grandchild.v"
    broken = tmp_path / "unrelated.v"
    child.write_text("module child(input a, output y); grandchild u(.a(a),.y(y)); endmodule")
    grandchild.write_text("module grandchild(input a, output y); assign y=a; endmodule")
    broken.write_text("module unrelated; this is broken; endmodule")
    root = analyze_rtl("module root(input a,output y); child u(.a(a),.y(y)); endmodule", full_module=True)
    assert set(_support_dependencies(root, [child, grandchild, broken])) == {child, grandchild}


@pytest.mark.parametrize("mutation", ["reset", "delay"])
def test_real_temporal_mutations_have_attributed_failures(tmp_path, mutation):
    import shutil
    if not shutil.which("verilator"):
        pytest.skip("Verilator unavailable")
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import BehaviorRelation
    symbols = [SymbolBinding(name=n, width=w, direction=d) for n, w, d in [
        ("clk", "1", "input"), ("rst", "1", "input"), ("en", "1", "input"),
        ("d", "8", "input"), ("q", "8", "output")]]
    reference = BehaviorRelation(id="T::O::1", obligation_id="O", kind="state_update", target="q",
        expression="d", guard="en", clock="clk", edge="posedge", reset="rst", reset_active=0,
        reset_kind="asynchronous", reset_value="8'ha5", source_refs=["S1"])
    task = ExpectedFragmentContract(task_id="T", obligation_ids=["O"], may_write=["q"], relations=[reference])
    bundle = ModuleContractBundle(module="storage", source_fingerprint="spec", symbols=symbols, tasks=[task])
    code = "module storage(input clk,rst,en,input [7:0] d,output reg [7:0] q);\n"
    if mutation == "reset":
        code += "always @(posedge clk or negedge rst) if(!rst) q<=8'h00; else if(en) q<=d;\n"
    else:
        code += "reg [7:0] delayed; always @(posedge clk or negedge rst) begin\n"
        code += "if(!rst) begin q<=8'ha5; delayed<=0; end else if(en) begin delayed<=d; q<=delayed; end end\n"
    items, errors = run_behavior_checks(bundle, code + "endmodule", tmp_path, phase="mutation", vectors=8, cycles=32)
    assert not errors
    result = items[0]
    assert result.status == "fail" and result.task_id == "T" and result.obligation_id == "O"
    assert result.line and result.source_refs == ["S1"] and result.expected and result.actual


def test_stage5_deferred_dependency_failure_repairs_and_resume_does_not_reissue(tmp_path, monkeypatch):
    from test_planner_local_repair import stage5_inputs
    from test_rtl_module_planner import QueueBackend, make_stage5_code_payload
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import BehaviorRelation, ContractCheckItem
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import _seal
    import zerorepo.rtl_impl.module_planner.agents.stage5_agent as stage5
    task, root, inputs, subtasks = stage5_inputs(tmp_path, count=2)
    first, producer = subtasks
    frame = 'module toy(input a, output y);\nendmodule'
    skeleton = root / 'skeleton.json'
    skeleton.write_text(json.dumps({'module_frame': frame, 'structural_blocks': []}))
    expected = ExpectedFragmentContract(task_id=first['id'], obligation_ids=['O'], may_write=['y'],
        process_kind='combinational', relations=[BehaviorRelation(id='R', obligation_id='O', kind='combinational', target='y', expression='x')])
    bundle = _seal(ModuleContractBundle(module='toy', source_fingerprint='s', tasks=[expected,
        ExpectedFragmentContract(task_id=producer['id'], may_write=['x'], may_declare=['x'])], symbols=[
            SymbolBinding(name='a', direction='input'), SymbolBinding(name='y', direction='output', driver_owner=first['id']),
            SymbolBinding(name='x', driver_owner=producer['id'], declaration_owner=producer['id'], consumers=[first['id']])]))
    monkeypatch.setattr(stage5, 'refine_bundle', lambda *a, **kw: bundle)
    code1 = make_stage5_code_payload(task.task_id, 'toy', first, 'assign y = ~x;')
    code2 = make_stage5_code_payload(task.task_id, 'toy', producer, 'wire x; assign x = a;')
    repaired = make_stage5_code_payload(task.task_id, 'toy', first, 'assign y = x;')
    backend = QueueBackend([code1, code2, repaired])
    agent = Stage5Agent(PlannerLLMClient(backend=backend), output_root=root)
    monkeypatch.setattr(agent, '_read_module_skeleton_context', lambda _: (frame, str(skeleton)))
    checks = []
    def finite_probe(local, code, trace, **kwargs):
        checks.append(code)
        ready = 'assign x = a;' in code
        status = 'unknown' if not ready else 'fail' if 'assign y = ~x;' in code else 'pass'
        return [ContractCheckItem(id='R', obligation_id='O', task_id=first['id'], method='simulation',
                                  status=status, message='dependency' if not ready else status)], []
    monkeypatch.setattr(stage5, 'run_behavior_checks', finite_probe)
    result = agent.run_module(task, inputs, 'toy')
    assert result.status == 'completed'
    assert 'assign y = ~x;' not in __import__('pathlib').Path(result.workspace_file).read_text()
    evidence = json.loads(ArtifactLayout(root).stage5_contracts('toy').read_text())['contracts'][0]['checks']
    assert evidence['repair_attempts'] == 1
    assert any(i['method'] == 'simulation' and i['status'] == 'pass' for i in evidence['items'])
    # Default mode avoids compiling incomplete prefixes; only completed contexts
    # are simulated, including the failed candidate and its corrected version.
    assert all('assign x = a;' in code for code in checks)
    assert any('assign x = a;' in code and 'assign y = ~x;' in code for code in checks)
    assert not backend.responses
    assert 'assign x = a;' in backend.calls[-1]['user_prompt']


def test_fragment_repair_exhaustion_is_durable_across_agent_instances(tmp_path, monkeypatch):
    from test_planner_local_repair import stage5_inputs
    from test_rtl_module_planner import QueueBackend, make_stage5_code_payload
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    from zerorepo.rtl_impl.module_planner.schemas import SubtaskCodeArtifact
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import _seal
    task, root, inputs, subtasks = stage5_inputs(tmp_path, count=1)
    from zerorepo.rtl_impl.module_planner.schemas import ModulePlanArtifact
    plan_path = root / inputs['stage4']['module_plan_files'][0]['plan_file']
    plan = ModulePlanArtifact.model_validate_json(plan_path.read_text())
    subtask = plan.subtasks[0]
    expected = ExpectedFragmentContract(task_id=subtask.id, may_write=['y'], process_kind='combinational')
    bundle = _seal(ModuleContractBundle(module='toy', source_fingerprint='s', tasks=[expected], symbols=[
        SymbolBinding(name='a', direction='input'), SymbolBinding(name='y', direction='output', driver_owner=subtask.id)]))
    raw = make_stage5_code_payload(task.task_id, 'toy', subtasks[0], 'always @(posedge a) y <= a;')
    candidate = SubtaskCodeArtifact.model_validate(raw)
    backend = QueueBackend([raw, raw])
    agent = Stage5Agent(PlannerLLMClient(backend=backend), output_root=root,
                        generation_contracts={"fragment_repair_attempts": 2})
    _, first = agent._check_and_repair_fragment(candidate, expected, bundle, subtask, 'context', '', task)
    assert first['checks']['repair_attempts'] == 2 and len(backend.calls) == 2
    backend2 = QueueBackend([])
    agent2 = Stage5Agent(PlannerLLMClient(backend=backend2), output_root=root,
                         generation_contracts={"fragment_repair_attempts": 2})
    _, second = agent2._check_and_repair_fragment(candidate, expected, bundle, subtask, 'context', '', task)
    assert second['checks']['repair_attempts'] == 2 and not backend2.calls


def test_evidence_must_match_primary_obligation_and_exact_original_quote():
    from zerorepo.rtl_impl.module_planner.schemas.planning import BehaviorObligation, SourceEvidence
    b, t, p, specs = toy()
    t.planning.obligations = [BehaviorObligation(obligation_id='O', parent_responsibility_id='RU',
        behavior_kind='functional', required_effect='invert a', implementation_block_id='B',
        source_refs=[SourceEvidence(source_file='spec.md', quote='y is a xor 255')])]
    specs['blocks'].append({'block_id': 'S002', 'text': 'unrelated reset statement'})
    p.spec_refs.append('S002')
    state = RefinementWorkState(input_fingerprint='s')
    wrong = relation(source_refs=['S002'], evidence=[{'block_id': 'S002', 'quote': 'unrelated reset statement'}])
    consume_relations({'obligations': [{'obligation_id': 'O', 'relations': [wrong]}]}, state, b, t, p, specs)
    assert not state.accepted['relations'] and state.issues
    wrong = relation(evidence=[{'block_id': 'S001', 'quote': 'fabricated quote'}])
    consume_relations({'obligations': [{'obligation_id': 'O', 'relations': [wrong]}]}, state, b, t, p, specs)
    assert not state.accepted['relations']
    consume_relations({'obligations': [{'obligation_id': 'O', 'relations': [relation()]}]}, state, b, t, p, specs)
    assert len(state.accepted['relations']) == 1 and not state.issues


def test_corrupt_work_state_never_grants_a_fresh_budget(tmp_path):
    calls = []
    client = SimpleNamespace(complete=lambda **kw: calls.append(kw) or {'ok': True})
    def consume(raw, state):
        state.accepted = raw
    run_work(client, tmp_path, 'toy', 'task', {}, 'schema', 0, consume)
    path = next(ArtifactLayout(tmp_path).contract_refinement('toy').rglob('*.json'))
    raw = json.loads(path.read_text())
    raw['attempts'] = 0
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='budget was not reset'):
        run_work(client, tmp_path, 'toy', 'task', {}, 'schema', 0, consume)
    assert len(calls) == 1


def test_harness_emits_reference_once_instead_of_per_vector(tmp_path, monkeypatch):
    import zerorepo.rtl_impl.module_planner.utils.contract_behavior as behavior
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import BehaviorRelation
    b, t, _, _ = toy()
    t.relations = [BehaviorRelation(id='R', obligation_id='O', kind='combinational', target='y', expression="a ^ 8'hff")]
    monkeypatch.setattr(behavior.shutil, 'which', lambda _: '/test/verilator')
    def fake_tool(*args, **kwargs):
        return SimpleNamespace(returncode=0, stdout='CONTRACT_RESULT 0 132 0\n')
    monkeypatch.setattr(behavior, '_run_tool', fake_tool)
    behavior.run_behavior_checks(b, "module toy(input [7:0] a, output [7:0] y); assign y=a^8'hff; endmodule",
                                 tmp_path, phase='test')
    tb = (tmp_path / 'contract_tb.sv').read_text()
    assert tb.count("dut.a ^ 8'hff") == 1
    assert 'for (integer step = 0; step < 132; step++)' in tb
    assert len(tb) < 20000


def test_duplicate_relation_key_is_not_resolved_by_encounter_order():
    b, t, p, specs = toy()
    state = RefinementWorkState(input_fingerprint='s')
    consume_relations({'obligations': [{'obligation_id': 'O', 'relations': [relation(), relation(expression='a')]}]},
                      state, b, t, p, specs)
    assert not state.accepted['relations'] and state.pending['relations']
    consume_relations({'obligations': [{'obligation_id': 'O', 'relations': [relation()]}]}, state, b, t, p, specs)
    assert len(state.accepted['relations']) == 1 and not state.issues


def test_external_state_input_does_not_invent_a_local_commit_owner():
    from zerorepo.rtl_impl.module_planner.schemas.planning import StateObject, StateAccess
    b, t, _, _ = toy()
    t.planning.state_objects = [StateObject(state_id='ST', name='upstream', owner_responsibility_id='RU')]
    t.planning.state_accesses = [StateAccess(state_id='ST', role='read')]
    state = RefinementWorkState(input_fingerprint='s')
    consume_bindings({'symbols': [
        {'name': 'a', 'width': '8', 'direction': 'input', 'state_id': 'ST', 'consumers': ['T']},
        {'name': 'y', 'width': '8', 'direction': 'output', 'driver_owner': 'T'}],
        'tasks': [{'task_id': 'T', 'binding_complete': True}]}, state, b)
    apply_bindings(b, state)
    assert not state.issues and t.binding_complete
    assert next(s for s in b.symbols if s.name == 'a').driver_owner == ''
    t.planning.state_accesses.append(StateAccess(state_id='ST', role='commit'))
    state = RefinementWorkState(input_fingerprint='s')
    consume_bindings({'symbols': [{'name': 'a', 'width': '8', 'direction': 'input', 'state_id': 'ST'}]}, state, b)
    assert 'a' in state.pending['symbols']
