"""Offline acceptance of planning-owned boundaries and bounded composition."""
import json
import shutil
from types import SimpleNamespace

import pytest

from test_rtl_module_planner import QueueBackend
from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.module_planner.agents import Stage6MergeAgent
from zerorepo.rtl_impl.module_planner.schemas import ModulePlanArtifact, ModuleCodegenRecord, PlannerTaskInput
from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import GenerationContractConfig
from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
from zerorepo.rtl_impl.module_planner.utils.generation_contracts import (
    check_observed, check_module, refine_bundle, plan_composition,
)
from zerorepo.rtl_impl.module_planner.utils.lightweight_contracts import debug_coordination


FRAME = "module toy(input wire a, output wire y);\nendmodule\n"


def fixture(tmp_path):
    plan = ModulePlanArtifact.model_validate({"module": "toy", "subtasks": [
        {"id": "P", "target": "<block: P>", "description": "Produce tmp", "spec_refs": ["S1"],
         "fragment_contract": {"requires": ["a"], "provides": ["tmp"], "owns": ["tmp"], "declares": ["tmp"]}},
        {"id": "C", "target": "<block: C>", "description": "Drive y", "spec_refs": ["S1"],
         "obligation_ids": ["O"],
         "fragment_contract": {"requires": ["tmp"], "provides": ["y"], "owns": ["y"], "behavior": ["y reflects tmp"]}},
    ]})
    skeleton = {"module_frame": FRAME, "structural_blocks": [
        {"placeholder": t.target, "block_kind": "comb"} for t in plan.subtasks]}
    def forbidden(**_):
        raise AssertionError("contract preparation/planning must not call a model")
    bundle = refine_bundle(SimpleNamespace(complete=forbidden), tmp_path, "toy", plan, skeleton,
        {"blocks": [{"block_id": "S1", "text": "y reflects a through tmp"}]},
        config=GenerationContractConfig(mode="lightweight"))
    codes = ["wire tmp; assign tmp=a;", "assign y=tmp;"]
    entries = [{"subtask_id": t.task_id, "observed": analyze_rtl(c, module_frame=FRAME).model_dump(),
                "checks": {"items": []}} for t, c in zip(bundle.tasks, codes)]
    fragments = "\n".join(codes)
    return plan, skeleton, bundle, entries, fragments


def test_expected_is_built_from_planning_without_llm_and_is_mode_bound(tmp_path):
    plan, skeleton, bundle, _, _ = fixture(tmp_path)
    assert bundle.mode == "lightweight" and not any(t.relations for t in bundle.tasks)
    assert next(s for s in bundle.symbols if s.name == "tmp").driver_owner == "P"
    saved = refine_bundle(None, tmp_path, "toy", plan, skeleton,
        {"blocks": [{"block_id": "S1", "text": "y reflects a through tmp"}]}, reuse_only=True,
        config=GenerationContractConfig(mode="lightweight"))
    assert saved.contract_fingerprint == bundle.contract_fingerprint
    with pytest.raises(ValueError, match="stale"):
        refine_bundle(None, tmp_path, "toy", plan, skeleton,
            {"blocks": [{"block_id": "S1", "text": "y reflects a through tmp"}]}, reuse_only=True,
            config=GenerationContractConfig(mode="strict"))


def test_independent_observation_rejects_cross_fragment_write_and_missing_output(tmp_path):
    _, _, bundle, _, _ = fixture(tmp_path)
    wrong = check_observed(bundle, analyze_rtl("assign tmp=~a;", module_frame=FRAME), task_id="C")
    assert {i.id for i in wrong.failures} >= {"write_permission", "missing_provision"}
    right = check_observed(bundle, analyze_rtl("assign y=tmp;", module_frame=FRAME), task_id="C")
    assert not right.failures


def test_composition_maps_dependencies_and_missing_producer_without_model(tmp_path):
    _, _, bundle, entries, fragments = fixture(tmp_path)
    plan = plan_composition(None, tmp_path, bundle, entries, fragments)
    assert not plan.agent_planned
    assert any(r.get("symbol") == "tmp" and r.get("producers") == ["P"]
               and r.get("consumer") == "C" for r in plan.relations)
    assert not [i for i in plan.issues if i.status == "fail"]
    broken = plan_composition(None, tmp_path, bundle, entries[1:], "assign y=tmp;")
    assert {i.id for i in broken.issues if i.status == "fail"} >= {"missing_producer", "missing_provision"}


def test_wrong_polarity_and_multiple_drivers_are_still_rejected(tmp_path):
    _, _, bundle, _, _ = fixture(tmp_path)
    bundle.tasks[1].process_kind = "sequential"
    bundle.tasks[1].boundary.clock_events = ["posedge clk"]
    wrong = check_observed(bundle, analyze_rtl("always @(negedge clk) y<=a;", module_frame=FRAME), task_id="C")
    assert "clock_boundary" in {i.id for i in wrong.failures}
    missing_clock = check_observed(bundle, analyze_rtl("assign y=a;", module_frame=FRAME), task_id="C")
    assert "clock_boundary" in {i.id for i in missing_clock.failures}
    reflected = check_observed(bundle, analyze_rtl(
        "reg q; always @(posedge clk) q<=a; assign y=q;", module_frame=FRAME), task_id="C")
    assert "clock_boundary" not in {i.id for i in reflected.failures}
    wrong = check_observed(bundle, analyze_rtl("assign y=a; assign y=0;", module_frame=FRAME), task_id="C")
    assert "multiple_drivers" in {i.id for i in wrong.failures}


def merge_setup(tmp_path, monkeypatch, responses=(), compiler_pass=True):
    _, _, bundle, entries, fragments = fixture(tmp_path)
    backend = QueueBackend(list(responses))
    agent = Stage6MergeAgent(PlannerLLMClient(backend=backend), output_root=tmp_path,
                            generation_contracts={"mode": "lightweight"})
    monkeypatch.setattr(agent, "_lint_support_files", lambda *_: [])
    monkeypatch.setattr("zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent.check_syntax",
                        lambda *a, **kw: (compiler_pass, "compile evidence"))
    fragment_file = tmp_path / "generate/fragments/toy_fragments.v"
    fragment_file.parent.mkdir(parents=True)
    fragment_file.write_text(fragments)
    record = ModuleCodegenRecord(module="toy", workspace_file=str(fragment_file), completed_subtasks=["P", "C"])
    composition = plan_composition(None, tmp_path, bundle, entries, fragments)
    from zerorepo.rtl_impl.module_planner.schemas import ModuleSpecBlocks
    spec = ModuleSpecBlocks.model_validate({"module": "toy", "source_spec_file": "toy.md",
        "blocks": [{"block_id": "S1", "text": "y reflects a through tmp"}]})
    args = (PlannerTaskInput(task_id="toy", spec_md_files=["toy.md"]), {}, "toy", record,
            FRAME, fragments, fragment_file, spec, bundle, composition)
    return agent, backend, args


def test_compatible_composition_uses_zero_model_calls(tmp_path, monkeypatch):
    agent, backend, args = merge_setup(tmp_path, monkeypatch)
    record = agent._run_lightweight_merge(*args)
    assert not backend.calls
    assert "assign y=tmp;" in open(record.merged_file).read()
    diagnostic = json.loads((tmp_path / "generate/state/lightweight_merge/toy/result.json").read_text())
    assert diagnostic["strategy"] == "deterministic" and diagnostic["syntax_pass"]


def test_failed_assembly_uses_one_merge_call_and_no_retrieval_loop(tmp_path, monkeypatch):
    agent, backend, args = merge_setup(tmp_path, monkeypatch,
        ["module toy(input wire a, output wire y); wire tmp; assign tmp=a; assign y=tmp; endmodule"], False)
    record = agent._run_lightweight_merge(*args)
    assert len(backend.calls) == 1 and record.merged_file
    diagnostic = json.loads((tmp_path / "generate/state/lightweight_merge/toy/result.json").read_text())
    assert diagnostic["strategy"] == "single_model_merge"
    assert diagnostic["behavior_verification"] == "pending_module_or_system_tests"


def test_bad_merge_response_does_not_overwrite_existing_rtl(tmp_path, monkeypatch):
    agent, backend, args = merge_setup(tmp_path, monkeypatch, ["module wrong; endmodule"], False)
    destination = agent._merged_file("toy")
    destination.parent.mkdir(parents=True)
    destination.write_text("old accepted RTL")
    with pytest.raises(ValueError, match="target module"):
        agent._run_lightweight_merge(*args)
    assert len(backend.calls) == 1 and destination.read_text() == "old accepted RTL"


def test_module_checks_skip_executable_relation_generation_and_keep_behavior_unknown(tmp_path, monkeypatch):
    _, _, bundle, _, fragments = fixture(tmp_path)
    def forbidden(*_, **__):
        raise AssertionError("lightweight mode must not compile contract reference relations")
    monkeypatch.setattr("zerorepo.rtl_impl.module_planner.utils.generation_contracts.run_behavior_checks", forbidden)
    report = check_module(tmp_path, "toy", FRAME.replace("endmodule", fragments + "\nendmodule"), phase="final")
    assert not report.failures
    # Structural checking alone never creates a functional pass claim.
    assert not any(i.method == "simulation" and i.status == "pass" for i in report.items)
    assert any(i.obligation_id == "O" and i.status == "unknown" for i in report.items)


def test_debugger_receives_fragment_responsibilities_and_dependency_edges(tmp_path):
    _, _, bundle, entries, fragments = fixture(tmp_path)
    plan_composition(None, tmp_path, bundle, entries, fragments)
    context = debug_coordination(tmp_path, ["toy"])
    assert [t["task_id"] for t in context["modules"]["toy"]["fragments"]] == ["P", "C"]
    assert any(r.get("symbol") == "tmp" for r in context["modules"]["toy"]["dependencies"])


def test_stage5_lightweight_calls_only_codegen_and_reuses_checkpoint(tmp_path):
    from test_planner_local_repair import stage5_inputs
    from zerorepo.rtl_impl.compact_artifacts import read_artifact, write_artifact
    from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
    task, root, inputs, _ = stage5_inputs(tmp_path, count=2)
    path = ArtifactLayout(root).module(4, "toy", "plan.json")
    plan = read_artifact(path)
    plan["subtasks"][0]["fragment_contract"] = {"requires": ["a"], "provides": ["tmp"], "owns": ["tmp"], "declares": ["tmp"]}
    plan["subtasks"][1]["fragment_contract"] = {"requires": ["tmp"], "provides": ["y"], "owns": ["y"]}
    write_artifact(path, plan)
    backend = QueueBackend([{"code": "wire tmp; assign tmp=a;"}, {"code": "assign y=tmp;"}])
    agent = Stage5Agent(PlannerLLMClient(backend=backend), output_root=root,
                        generation_contracts={"mode": "lightweight"})
    record = agent.run_module(task, inputs, "toy")
    assert record.status == "completed" and len(backend.calls) == 2
    checkpoint = read_artifact(ArtifactLayout(root).stage5_contracts("toy"))
    assert checkpoint["contracts"][1]["expected"]["boundary"]["requires"] == ["tmp"]
    empty = QueueBackend([])
    resumed = Stage5Agent(PlannerLLMClient(backend=empty), output_root=root,
                          generation_contracts={"mode": "lightweight"})
    assert resumed.run_module(task, inputs, "toy", reuse_only=True).status == "completed"
    assert not empty.calls


def test_stage4_copies_boundary_and_rejects_postplanning_drift(tmp_path):
    from test_responsibility_refinement import scenario
    from zerorepo.rtl_impl.compact_artifacts import read_artifact
    from zerorepo.rtl_impl.module_planner.schemas import ModuleSkeletonExport, ModuleSpecBlocks
    from zerorepo.rtl_impl.module_planner.utils.responsibility_planning import task_metadata, task_errors
    from zerorepo.rtl_impl.module_planner.utils.task_assembly import assemble_plan
    from zerorepo.rtl_impl.module_planner.utils.evidence import evidence_id
    _, runner, _, _, stage3, _ = scenario(tmp_path)
    export = ModuleSkeletonExport.model_validate(read_artifact(runner.output_root / stage3.module_records[0].export_file))
    refs = [r for t in task_metadata(export).values() for o in t["task_contract"]["obligations"] for r in o["source_refs"]]
    assert refs
    export.structural_blocks[0].fragment_contract.declares = ["tmp"]
    module_spec = ModuleSpecBlocks.model_validate({"module": export.module, "source_spec_file": export.source_refs.module_spec_file,
        "blocks": [{"block_id": "S1", "text": "source", "declaration_support": True, "integration_support": True,
                    "source_evidence_ids": list({evidence_id(r) for r in refs})}]})
    plan, _ = assemble_plan(export, module_spec)
    assert plan.subtasks[0].fragment_contract.declares == ["tmp"]
    assert not task_errors(plan, export)
    plan.subtasks[0].fragment_contract.declares = []
    assert any("fragment_contract" in error for error in task_errors(plan, export))


def test_debug_semantics_filters_to_affected_fragments_and_upstream_providers(tmp_path):
    from test_repo_react_semantic_trace_tools import _make_tools, _write_sidecars
    root = tmp_path / "planning"
    _write_sidecars(root)
    tools = _make_tools(tmp_path, output_root=root)
    tools.state.input.contract_json = json.dumps({"fragment_coordination": {"modules": {"top": {
        "fragments": [{"task_id": "P", "boundary": {"provides": ["tmp"]}},
                      {"task_id": "C", "boundary": {"provides": ["y"]}},
                      {"task_id": "unrelated", "boundary": {"provides": ["z"]}}],
        "dependencies": [{"kind": "fragment_dependency", "symbol": "tmp", "producers": ["P"], "consumer": "C"}]}}}})
    result = tools.read_module_semantics("top", focus_signals=["y"])
    assert {f["task_id"] for f in result["fragment_coordination"]["fragments"]} == {"P", "C"}


@pytest.mark.skipif(not shutil.which("verilator"), reason="Verilator is not on PATH")
def test_real_compiler_accepts_deterministic_composition(tmp_path):
    from zerorepo.rtl_impl.debug_agent.sim_reviewer import check_syntax
    from zerorepo.rtl_impl.module_planner.utils.lightweight_contracts import assemble_fragments
    _, _, _, _, fragments = fixture(tmp_path)
    path = tmp_path / "toy.v"
    path.write_text(assemble_fragments(FRAME, fragments))
    passed, _ = check_syntax(str(path), top_module="toy", support_files=[])
    assert passed
