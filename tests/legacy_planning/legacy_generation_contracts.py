"""Independent evidence, bounded continuation, and finite behavior checks."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.module_planner.schemas import ModulePlanArtifact
from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import (
    BehaviorRelation, ContractAssumption, ExpectedFragmentContract, GenerationContractConfig,
    ModuleContractBundle, SymbolBinding,
)
from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl, has_combinational_cycle
from zerorepo.rtl_impl.module_planner.utils.contract_behavior import run_behavior_checks, validate_expression
from zerorepo.rtl_impl.module_planner.utils.contract_harness import ContractHarness
from zerorepo.rtl_impl.module_planner.utils.generation_contracts import (
    _seal, check_module, check_observed, compose, inherited_bundle,
)
from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_json


def combinational_bundle():
    return _seal(ModuleContractBundle(module="toy", source_fingerprint="source", refinement_status="complete",
        symbols=[SymbolBinding(name="a", width="8", direction="input"),
                 SymbolBinding(name="y", width="8", direction="output", driver_owner="T")],
        tasks=[ExpectedFragmentContract(task_id="T", obligation_ids=["O"], may_write=["y"],
            binding_complete=True, process_kind="combinational", relations=[BehaviorRelation(
                id="R", obligation_id="O", kind="combinational", target="y", expression="a ^ 8'hff", source_refs=["S"])])]))


def test_ast_scope_self_reads_concat_control_and_precise_fragment_lines():
    code = """wire [7:0] q;
function [7:0] f;
  input [7:0] a;
  begin f = a; end
endfunction
always @(posedge clk or negedge rst)
  if (!rst) q <= 0;
  else if (en) q <= q + a;
assign {x[3:0], y[7:4]} = q;
"""
    result = analyze_rtl(code, module_frame="module toy(input clk, rst, en, input [7:0] a);\nendmodule")
    assert result.complete
    assert result.writes == ["q", "x", "y"]
    assert "f" not in result.writes
    update = next(a for a in result.assignments if "q + a" in a.expression)
    assert "q" in update.reads and "en" in update.control_reads
    assert update.line == 8 and update.clock_events == ["posedge clk", "negedge rst"]
    assert result.assignments[-1].targets == ["x[3:0]", "y[7:4]"]
    assert result.declarations == {"q": "7:0"}


def test_ast_does_not_treat_comparison_as_write_and_handles_net_initializer():
    observed = analyze_rtl("wire y = a; always @(a or b) if (a <= b) z = a;")
    assert observed.writes == ["y", "z"]
    assert "a" not in observed.writes
    assert observed.assignments[0].targets == ["y"]


def test_child_outputs_are_observed_drivers_from_authoritative_port_directions():
    result = analyze_rtl("child u (.a(a), .y(out));", child_interfaces={"child": [
        {"name": "a", "direction": "input", "width": "1"},
        {"name": "y", "direction": "output", "width": "1"}]})
    assert result.complete
    assert result.writes == ["out"] and "a" in result.reads
    assert not analyze_rtl("child u (.a(a), .y(out));").complete


def test_partial_parse_and_unsupported_elaboration_never_claim_complete():
    for code in ["assign x = ;", "always @(*) case (a) 0: y=1; default:y=0; endcase", "`FOO(x)"]:
        observed = analyze_rtl(code)
        assert not observed.complete
        report = check_observed(combinational_bundle(), observed, task_id="T")
        assert next(i for i in report.items if i.id == "ast_coverage").status == "unknown"


def test_permissions_overlap_width_and_additional_latency_are_detected():
    bundle = combinational_bundle()
    observed = analyze_rtl("wire [3:0] y; assign y[3:0] = a[3:0]; assign y[2:0] = 0; always @(posedge clk) extra <= a;")
    report = check_observed(bundle, observed, task_id="T")
    ids = {i.id for i in report.failures}
    assert {"width", "multiple_drivers", "unexpected_state", "write_permission"} <= ids
    report = check_observed(bundle, analyze_rtl("always @(posedge clk) y <= a;"), task_id="T")
    assert any(i.id == "extra_latency" for i in report.failures)
    disjoint = check_observed(bundle, analyze_rtl("assign y[7:4]=a[7:4]; assign y[3:0]=a[3:0];"), task_id="T")
    assert not any(i.id == "multiple_drivers" for i in disjoint.failures)


def test_sensitivity_uses_rhs_and_control_reads():
    report = check_observed(combinational_bundle(), analyze_rtl("always @(a) if (en) y=a; else y=b;"), task_id="T")
    assert any(i.id == "sensitivity" and "en" in i.message and "b" in i.message for i in report.failures)


def test_blocking_temporary_updates_are_not_combinational_feedback():
    observed = analyze_rtl("always @(a) begin y=0; y=y|a; end")
    assert observed.complete and not has_combinational_cycle(observed.assignments)
    assert has_combinational_cycle(analyze_rtl("assign y=q; assign q=y;").assignments)


def test_helper_free_reads_are_included_in_the_callers_dependencies():
    observed = analyze_rtl("function f; input a; begin f = a & mode; end endfunction\nassign y = f(a);")
    assert observed.complete
    assert set(observed.reads) == {"a", "mode"}
    assert "f" not in observed.writes
    side_effect = analyze_rtl("function f; input a; begin q=a; f=a; end endfunction\nassign y=f(a);")
    assert not side_effect.complete and side_effect.potential_writes == ["q"]
    report = check_observed(combinational_bundle(), side_effect, task_id="T")
    assert any(i.id == "function_shared_write" for i in report.failures)


def test_state_read_permissions_and_planned_clock_domain_are_checked():
    from zerorepo.rtl_impl.module_planner.schemas.planning import StateAccess, StateObject
    bundle = combinational_bundle()
    bundle.symbols.extend([SymbolBinding(name="q", width="8", state_id="ST", driver_owner="U"),
                           SymbolBinding(name="clk", direction="input")])
    bundle.tasks.append(ExpectedFragmentContract(task_id="U", may_write=["q"], binding_complete=True))
    bundle.tasks[1].planning.state_objects = [StateObject(state_id="ST", name="q", owner_responsibility_id="RU", clock_domain="clk")]
    bundle.tasks[1].planning.state_accesses = [StateAccess(state_id="ST", role="commit")]
    report = check_observed(bundle, analyze_rtl("assign y = q;"), task_id="T")
    assert any(i.id == "state_read_permission" for i in report.failures)
    report = check_observed(bundle, analyze_rtl("assign q = a;"), task_id="U")
    assert any(i.id == "state_clock" for i in report.failures)


def test_synchronous_reset_contract_rejects_an_added_asynchronous_event():
    bundle = combinational_bundle()
    bundle.symbols.extend([SymbolBinding(name="clk", direction="input"), SymbolBinding(name="rst", direction="input")])
    task = bundle.tasks[0]
    task.process_kind = "sequential"
    task.relations[0] = BehaviorRelation(id="R", obligation_id="O", kind="state_update", target="y",
        expression="a", clock="clk", reset="rst", reset_kind="synchronous", reset_value="8'h00")
    observed = analyze_rtl("always @(posedge clk or negedge rst) if(!rst) y<=0; else y<=a;")
    report = check_observed(bundle, observed, task_id="T")
    assert any(i.id == "clock_reset_events" for i in report.failures)


def entry(task_id, code):
    return {"subtask_id": task_id, "observed": analyze_rtl(code).model_dump(), "checks": {"items": []}}


def test_composition_detects_overlapping_writers_but_accepts_registered_feedback():
    bundle = combinational_bundle()
    bundle.tasks.append(ExpectedFragmentContract(task_id="U"))
    plan = compose(bundle, [entry("T", "assign y[7:2] = a[7:2];"), entry("U", "assign y[3:0] = 0;")], "fragments")
    assert any(i.id == "ownership_conflict" for i in plan.issues)
    plan = compose(bundle, [entry("T", "assign d = q + 1;"), entry("U", "always @(posedge clk) q <= d;")], "feedback")
    assert not any(i.id == "comb_cycle" for i in plan.issues)
    plan = compose(bundle, [entry("T", "assign d = q + 1;"), entry("U", "assign q = d;")], "badfeedback")
    assert any(i.id == "comb_cycle" for i in plan.issues)


def test_composition_does_not_discharge_an_assumption_from_model_claims():
    bundle = combinational_bundle()
    bundle.tasks[0].assumptions = [ContractAssumption(id="A", description="enables are exclusive", provider_task_id="U", provider_relation_id="P")]
    plan = compose(bundle, [entry("T", "assign y=a;")], "x")
    assert next(i for i in plan.issues if i.id == "A").status == "unknown"


@pytest.mark.parametrize("expression", ["a; assign y=0", "$random", "a /* hidden */", "f(a)", "unbound+1", "a\n"])
def test_expression_templates_reject_calls_injection_and_unbound_names(expression):
    with pytest.raises(ValueError):
        validate_expression(expression, {"a"})


def test_harness_errors_become_feedback_and_complete_results_are_revalidated(tmp_path):
    calls = []
    def complete(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise TimeoutError("transient")
        return {"answer": 42}
    def validate(value):
        if value != {"answer": 42}:
            raise ValueError("bad")
        return value
    client = SimpleNamespace(complete=complete)
    assert ContractHarness(client, tmp_path, module="toy", stage="refine").run(
        instructions="schema", context={"source": "spec"}, validate=validate) == {"answer": 42}
    assert "transient" in calls[1]["user_prompt"]
    ContractHarness(client, tmp_path, module="toy", stage="refine").run(
        instructions="schema", context={"source": "spec"}, validate=validate)
    assert len(calls) == 2


def test_harness_does_not_swallow_cancellation(tmp_path):
    def complete(**_):
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        ContractHarness(SimpleNamespace(complete=complete), tmp_path, module="toy", stage="refine").run(
            instructions="x", context={}, validate=lambda x: x)


def test_aes_existing_plan_inputs_are_accepted_without_replanning(tmp_path):
    from test_rtl_module_planner import QueueBackend
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    agent = Stage5Agent(PlannerLLMClient(backend=QueueBackend([])), output_root=tmp_path)
    root = Path(__file__).resolve().parents[1] / "rtl_outputs/aes_cipher_top/plan"
    if not root.is_dir():
        pytest.skip("Local AES artifacts are not shipped in every checkout")
    for name, count in [("aes_round_datapath", 7), ("aes_state_matrix", 3)]:
        plan = ModulePlanArtifact.model_validate_json((root / f"stage4/modules/{name}/plan.json").read_text())
        skeleton = json.loads((root / f"stage3/modules/{name}/skeleton.json").read_text())
        original = json.dumps(skeleton, sort_keys=True)
        bundle = inherited_bundle(name, plan, skeleton, {})
        assert len(bundle.tasks) == count
        assert json.dumps(skeleton, sort_keys=True) == original
        assert [t.planning for t in bundle.tasks] == [t.task_contract for t in plan.subtasks]
        fragments = ""
        for index, task in enumerate(plan.subtasks):
            fragments = agent._upsert_subtask_section(fragments, task, f"assign marker_{index} = 1'b0;")
        assert list(agent._fragment_sections(fragments)) == [t.id for t in plan.subtasks]
        replaced = agent._upsert_subtask_section(fragments, plan.subtasks[0], "assign replaced = 1'b1;")
        assert list(agent._fragment_sections(replaced)) == [t.id for t in plan.subtasks]


@pytest.mark.skipif(not shutil.which("verilator"), reason="Verilator unavailable")
def test_real_simulation_catches_wrong_mapping_and_extra_latency(tmp_path):
    bundle = combinational_bundle()
    code = "module toy(input [7:0] a, output [7:0] y); assign y=a ^ 8'hff; endmodule"
    good, errors = run_behavior_checks(bundle, code, tmp_path / "good", phase="test", vectors=8)
    assert not errors and good[0].status == "pass", errors
    bad, errors = run_behavior_checks(bundle, code.replace("a ^ 8'hff", "{a[3:0],a[7:4]}"), tmp_path / "bad", phase="test", vectors=8)
    assert not errors and bad[0].status == "fail", errors


@pytest.mark.skipif(not shutil.which("verilator"), reason="Verilator unavailable")
def test_real_sequential_reset_update_priority_and_hold(tmp_path):
    bundle = _seal(ModuleContractBundle(module="storage", source_fingerprint="s", refinement_status="complete",
        symbols=[SymbolBinding(name=n, width=w, direction=d, driver_owner="T" if n == "q" else "")
                 for n, w, d in [("clk","1","input"),("rst","1","input"),("en","1","input"),("d","8","input"),("q","8","output")]],
        tasks=[ExpectedFragmentContract(task_id="T", obligation_ids=["O"], may_write=["q"], binding_complete=True,
            relations=[BehaviorRelation(id="R", obligation_id="O", kind="state_update", target="q", expression="d",
                guard="en", clock="clk", reset="rst", reset_kind="asynchronous", reset_value="8'ha5", source_refs=["S"])])]))
    code = "module storage(input clk,rst,en,input [7:0] d,output reg [7:0] q); always @(posedge clk or negedge rst) if(!rst) q<=8'ha5; else if(en) q<=d; endmodule"
    good, errors = run_behavior_checks(bundle, code, tmp_path / "good", phase="test", vectors=4, cycles=8)
    assert not errors and good[0].status == "pass", (errors, good)
    bad, errors = run_behavior_checks(bundle, code.replace("else if(en) q<=d;", "else q<=d;"), tmp_path / "bad", phase="test", vectors=4, cycles=8)
    assert not errors and bad[0].status == "fail", (errors, bad)


def test_missing_tools_unfulfilled_assumptions_and_undriven_dependencies_are_not_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    bundle = combinational_bundle()
    code = "module toy(input [7:0] a,output [7:0] y); assign y=a; endmodule"
    items, _ = run_behavior_checks(bundle, code, tmp_path, phase="test")
    assert items[0].status == "skipped"
    bundle.tasks[0].relations[0].assumptions = ["unresolved"]
    items, _ = run_behavior_checks(bundle, code, tmp_path, phase="test")
    assert items[0].status == "unknown" and "assumptions" in items[0].message


def test_check_cache_binds_code_expected_checker_and_dependency_content(tmp_path, monkeypatch):
    bundle = combinational_bundle()
    atomic_write_json(ArtifactLayout(tmp_path).generation_contract_bundle("toy"), bundle.model_dump())
    calls = []
    def simulate(*args, **kwargs):
        from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ContractCheckItem
        calls.append(kwargs)
        return [ContractCheckItem(id="R", task_id="T", obligation_id="O", method="simulation", status="pass", message="fake tool")], []
    monkeypatch.setattr("zerorepo.rtl_impl.module_planner.utils.generation_contracts.run_behavior_checks", simulate)
    code = "module toy(input [7:0] a,output [7:0] y); assign y=a; endmodule"
    for phase in ["merge", "final"]:
        check_module(tmp_path, "toy", code, phase=phase)
    assert len(calls) == 1
    check_module(tmp_path, "toy", code.replace("=a", "=~a"), phase="final")
    assert len(calls) == 2
    check_module(tmp_path, "toy", code, phase="final", config=GenerationContractConfig(simulation_seed=3))
    assert len(calls) == 3
    support = tmp_path / "helper.v"
    header = tmp_path / "values.vh"
    support.write_text('`include "values.vh"\nmodule helper; endmodule')
    header.write_text('`define VALUE 1\n')
    check_module(tmp_path, "toy", code, phase="final", support_files=[str(support)])
    check_module(tmp_path, "toy", code, phase="final", support_files=[str(support)])
    assert len(calls) == 4
    header.write_text('`define VALUE 2\n')
    check_module(tmp_path, "toy", code, phase="final", support_files=[str(support)])
    assert len(calls) == 5
    report_path = ArtifactLayout(tmp_path).contract_checks("toy")
    incomplete = json.loads(report_path.read_text())
    incomplete['items'] = [i for i in incomplete['items'] if i['method'] != 'simulation']
    atomic_write_json(report_path, incomplete)
    check_module(tmp_path, "toy", code, phase="final", support_files=[str(support)])
    assert len(calls) == 6


def test_stage5_refines_before_codegen_repairs_actual_code_and_plans_composition(tmp_path, monkeypatch):
    from test_planner_local_repair import stage5_inputs
    from test_rtl_module_planner import QueueBackend, make_stage5_code_payload
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import plan_composition
    task, root, inputs, subtasks = stage5_inputs(tmp_path, count=1)
    subtask = subtasks[0]
    frame = "module toy(input a, output y);\nendmodule"
    skeleton = root / "skeleton.json"
    skeleton.write_text(json.dumps({"module_frame": frame, "structural_blocks": [
        {"placeholder": subtask["target"], "block_kind": "comb"}]}))
    refined = {"symbols": [{"name": "a", "direction": "input", "width": "1"},
                           {"name": "y", "direction": "output", "width": "1", "driver_owner": subtask["id"]}],
        "tasks": [{"task_id": subtask["id"], "may_write": ["y"], "binding_complete": True}]}
    wrong = make_stage5_code_payload(task.task_id, "toy", subtask, "always @(posedge a) y <= a;")
    good = make_stage5_code_payload(task.task_id, "toy", subtask, "assign y = a;")
    backend = QueueBackend([refined, wrong, good])
    client = PlannerLLMClient(backend=backend)
    agent = Stage5Agent(client, output_root=root)
    monkeypatch.setattr(agent, "_read_module_skeleton_context", lambda _: (frame, str(skeleton)))
    result = agent.run_module(task, inputs, "toy")
    assert result.status == "completed" and "always" not in Path(result.workspace_file).read_text()
    assert backend.calls[0]["user_prompt"].startswith("Refine generation contracts")
    sidecar = json.loads(ArtifactLayout(root).stage5_contracts("toy").read_text())
    evidence = sidecar["contracts"][0]
    assert sidecar["expected_bundle"]["refinement_status"] == "complete"
    assert evidence["checks"]["repair_attempts"] == 1
    assert not any(i["status"] == "fail" for i in evidence["checks"]["items"])
    bundle = agent._generation_bundles["toy"]
    fragments = Path(result.workspace_file).read_text()
    deterministic = compose(bundle, sidecar["contracts"], fragments)
    backend.responses.append({"actions": [], "renames": {}})
    planned = plan_composition(client, root, bundle, sidecar["contracts"], fragments)
    assert planned.agent_planned
    final = frame.rsplit("endmodule", 1)[0] + "assign y=a;\nendmodule\n"
    passed = check_module(root, "toy", final, phase="post_merge", simulate=False)
    assert not passed.failures
    changed = final.replace("assign y=a;", "always @(posedge a) y<=a;")
    failed = check_module(root, "toy", changed, phase="final", simulate=False)
    assert failed.code_fingerprint != passed.code_fingerprint
    assert any(i.id == "unexpected_state" for i in failed.failures)


def test_assumption_discharge_requires_matching_invariant_not_a_functional_relation():
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import assumption_matches
    assumption = ContractAssumption(id="A", description="exclusive", expression="!(a && b)")
    functional = BehaviorRelation(id="R", obligation_id="O", kind="combinational", target="flag", expression="!(a && b)")
    invariant = functional.model_copy(update={"kind": "invariant", "target": ""})
    assert not assumption_matches(assumption, functional)
    assert assumption_matches(assumption, invariant)
    assert not assumption_matches(assumption, invariant.model_copy(update={"guard": "en"}))
    assert not assumption_matches(assumption.model_copy(update={"external": True}), invariant)


def test_checker_only_upgrade_refreshes_evidence_without_regenerating_code(tmp_path, monkeypatch):
    from test_planner_local_repair import stage5_inputs
    from test_rtl_module_planner import QueueBackend, make_stage5_code_payload
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    from zerorepo.rtl_impl.module_planner.utils import generation_contracts
    task, root, inputs, subtasks = stage5_inputs(tmp_path, count=1)
    backend = QueueBackend([make_stage5_code_payload(task.task_id, "toy", subtasks[0], "assign y=a;")])
    agent = Stage5Agent(PlannerLLMClient(backend=backend), output_root=root)
    agent.run_module(task, inputs, "toy")
    before = agent._workspace_file("toy").read_text()
    monkeypatch.setattr(generation_contracts, "CHECKER_VERSION", "contract_checker_test_upgrade")
    assert agent.run_module(task, inputs, "toy", reuse_only=True).status == "completed"
    assert len(backend.calls) == 1 and agent._workspace_file("toy").read_text() == before
    payload = json.loads(agent._contracts_file("toy").read_text())
    assert payload["contracts"][0]["checks"]["checker_version"] == "contract_checker_test_upgrade"


def test_expected_contract_tampering_does_not_reuse_passing_evidence(tmp_path):
    bundle = combinational_bundle()
    path = ArtifactLayout(tmp_path).generation_contract_bundle("toy")
    payload = bundle.model_dump()
    payload["tasks"][0]["relations"][0]["expression"] = "a"
    atomic_write_json(path, payload)
    with pytest.raises(ValueError, match="fingerprint"):
        check_module(tmp_path, "toy", "module toy; endmodule", phase="test")


def test_shared_rename_preserves_logical_contract_and_invalidates_merge_binding(tmp_path):
    from test_rtl_module_planner import QueueBackend
    from zerorepo.rtl_impl.module_planner.planner_runner import PlannerRunner
    from zerorepo.rtl_impl.module_planner.schemas import ModuleCodegenRecord
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import CompositionPlan
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import binding_view, validate_shared_renames
    bundle = combinational_bundle()
    bundle.symbols.append(SymbolBinding(name="tmp", width="8", declaration_owner="T", driver_owner="T", consumers=["T"]))
    bundle.tasks[0].may_declare = ["tmp"]
    bundle.tasks[0].may_write.append("tmp")
    bundle.tasks[0].relations[0].expression = "tmp"
    _seal(bundle)
    layout = ArtifactLayout(tmp_path)
    atomic_write_json(layout.generation_contract_bundle("toy"), bundle.model_dump())
    plan = CompositionPlan(module="toy", contract_fingerprint=bundle.contract_fingerprint,
                           fragments_fingerprint="fragments")
    atomic_write_json(layout.composition_plan("toy"), plan.model_dump())
    runner = PlannerRunner(output_root=tmp_path, llm_backend=QueueBackend([]))
    fragment = layout.directory("fragments") / "toy_fragments.v"
    fragment.parent.mkdir(parents=True, exist_ok=True)
    fragment.write_text("assign y=a;\n")
    record = ModuleCodegenRecord(module="toy", workspace_file=str(fragment))
    before = runner._stage6_reuse_key("toy", record, {})
    plan.renames = {"tmp": "renamed_tmp"}
    atomic_write_json(layout.composition_plan("toy"), plan.model_dump())
    assert before != runner._stage6_reuse_key("toy", record, {})
    physical, aliases = binding_view(layout, bundle)
    assert aliases == plan.renames and physical.tasks[0].relations[0].expression == "renamed_tmp"
    assert bundle.tasks[0].relations[0].expression == "tmp"
    code = "module toy(input [7:0] a,output [7:0] y); wire [7:0] renamed_tmp; assign renamed_tmp=a; assign y=renamed_tmp; endmodule"
    assert not check_module(tmp_path, "toy", code, phase="test", simulate=False).failures
    stale = check_module(tmp_path, "toy", code.replace("renamed_tmp", "tmp"), phase="test", simulate=False)
    assert any(i.id == "write_permission" for i in stale.failures)
    for invalid in [{"y": "another_y"}, {"tmp": "a"}, {"tmp": "function_arg"}, {"tmp": "wire"}]:
        with pytest.raises(ValueError):
            validate_shared_renames(bundle, invalid, extra_names={"function_arg"})
