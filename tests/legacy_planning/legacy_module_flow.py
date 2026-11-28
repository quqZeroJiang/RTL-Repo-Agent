"""Module flow and infrastructure checks; never contact a model or Neo4j."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from zerorepo.rtl_impl.module_planner.planner_runner import PlannerRunner
from zerorepo.rtl_impl.module_planner.schemas import PlannerTaskInput, Stage1ContractsArtifact, ModuleSkeletonExport, ModulePlanArtifact
from zerorepo.rtl_impl.module_planner.schemas.module_flow import ModuleInternalPlan
from zerorepo.rtl_impl.module_planner.utils import module_flow as flow
from zerorepo.rtl_impl.compact_artifacts import read_artifact
from zerorepo.experiments.common import atomic_json, read_json
from test_rtl_module_planner import QueueBackend, make_stage5_code_payload
from test_realbench_experiments import module_case


def fixture(tmp_path):
    spec = tmp_path / "toy.md"
    spec.write_text("# toy\nCombinationally assign y from a. The table is a constant ROM.\n")
    task = PlannerTaskInput(task_id="toy", spec_md_files=[str(spec)], required_top_module="toy",
        rtl_flow="module", module_task_context={"task_level": "module", "top_module": "toy",
            "external_modules": [], "target_interface": "module toy(a,y); input a; output y; endmodule"})
    internal = {"module": "toy", "responsibilities": [
        {"id": "R1", "description": "Drive y from a", "module": "toy", "spec_refs": ["S001"]}],
        "storage": [{"name": "TABLE", "module": "toy", "kind": "rom"}]}
    boundary = {"requires": ["a"], "provides": ["y"], "owns": ["y"], "behavior": ["y reflects a"]}
    skeleton = {"module": "toy", "file_path": "toy.v",
        "source_refs": {"module_contract_ref": "plan/stage2/module_internal_plan.json",
            "repo_skeleton_ref": "plan/stage2/module_internal_plan.json", "module_spec_file": str(spec)},
        "module_frame": "module toy(input a, output y); endmodule",
        "structural_blocks": [{"block_id": "B1", "block_label": "PASS", "block_kind": "comb",
            "purpose": "Drive y", "code_shape": "assign y=a;", "placeholder": "<block: PASS>",
            "fragment_contract": boundary}], "module_behavior": {"control_style": "purely_combinational"},
        "block_behavior_overlays": [{"block_id": "B1", "responsibility_ids": ["R1"]}],
        "decision_ledger": {}}
    plan = {"module": "toy", "subtasks": [{"id": "P", "target": "<block: PASS>",
        "description": "Drive y from a", "spec_refs": ["S001"], "fragment_contract": boundary}]}
    plan["subtasks"][0]["responsibility_ids"] = ["R1"]
    return task, internal, skeleton, plan


def runner_fixture(tmp_path, monkeypatch, *, include_codegen=False):
    task, internal, skeleton, plan = fixture(tmp_path)
    responses = [json.dumps(x) for x in [internal, skeleton, plan]]
    if include_codegen:
        responses.append(json.dumps(make_stage5_code_payload(task.task_id, "toy", plan["subtasks"][0], "assign y=a;")))
    backend = QueueBackend(responses)
    runner = PlannerRunner(output_root=tmp_path / "case", llm_backend=backend,
        generation_contracts={"mode": "lightweight", "model_contract_required": False})
    stages = []
    def understand(*args, **kw):
        stages.append("stage1")
        return Stage1ContractsArtifact(task_id=task.task_id, stage1_status="contracts_completed")
    monkeypatch.setattr(runner.stage1, "run_incremental", understand)
    monkeypatch.setattr(runner.stage1, "validate_quality", lambda *_: [])
    def forbidden(*a, **kw):
        raise AssertionError("Repository architecture/syntax repair path must not run")
    monkeypatch.setattr(runner.stage2, "run", forbidden)
    monkeypatch.setattr(runner.stage3, "run_incremental", forbidden)
    monkeypatch.setattr(runner.stage4_module_plans, "run_incremental", forbidden)
    monkeypatch.setattr(runner, "_write_planning_kg_consistency_report", forbidden)
    monkeypatch.setattr(runner.debug_runner, "run_module_syntax_gate", forbidden)
    monkeypatch.setattr("zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent.check_syntax", lambda *a, **k: (True, ""))
    return runner, task, backend, stages


def test_module_plan_reuses_stages_without_repo_architecture_and_resumes(tmp_path, monkeypatch):
    runner, task, backend, stages = runner_fixture(tmp_path, monkeypatch)
    result = runner.run(task, end_stage="stage4")
    assert result.module_order == ["toy"] and stages == ["stage1"]
    assert len(backend.calls) == 3
    assert not runner.layout.artifact("repo_skeleton.json").exists()
    assert not runner.layout.artifact("stage2_decomposition.json").exists()
    assert read_artifact(runner.layout.artifact("planning_gate_report.json"))["rtl_flow"] == "module"
    assert (runner.output_root / "plan/stage2/module_internal_plan.json").is_file()
    runner.run(task, resume=True, end_stage="stage4")
    assert len(backend.calls) == 3 and stages == ["stage1"]
    assert any("Constant" in str(c) or "constant" in str(c) for c in backend.calls)


def rcon_replay(tmp_path, index):
    cases = read_json(Path(__file__).parent / "fixtures/module_flow/aes_rcon_stage3_repairs.json")["cases"]
    case = deepcopy(cases[index])
    spec = tmp_path / "aes_rcon.md"
    spec.write_text("# aes_rcon\nPreserve the fixed interface, round counter, constant lookup and registered output.\n")
    frame = "module aes_rcon(clk,kld,out); input clk; input kld; output [31:0] out; endmodule"
    task = PlannerTaskInput(task_id="aes_rcon", required_top_module="aes_rcon", spec_md_files=[str(spec)],
        rtl_flow="module", module_task_context={"top_module": "aes_rcon", "target_interface": frame, "external_modules": []})
    for reply in case["responses"]:
        reply["source_refs"]["module_spec_file"] = str(spec)
    return task, ModuleInternalPlan.model_validate(case["internal_plan"]), case["responses"]


@pytest.mark.parametrize("index", [0, 1])
def test_recorded_rcon_repairs_advance_past_the_third_response(tmp_path, index):
    task, internal, replies = rcon_replay(tmp_path, index)
    # The recorded replies remain invalid. A synthetic fourth response fixes
    # declaration/driver ownership, without accepting or rewriting old results.
    corrected = deepcopy(replies[-1])
    corrected["module_frame"] = "module aes_rcon(input clk,input kld,output reg [31:0] out); endmodule"
    removed = set()
    for block in corrected["structural_blocks"]:
        if block["block_kind"] == "decl":
            boundary = block["fragment_contract"]
            boundary.update(provides=[], owns=[])
            boundary["declares"] = [n for n in boundary["declares"] if n not in {"clk", "kld", "out"}]
            if not boundary["declares"]:
                removed.add(block["block_id"])
    corrected["structural_blocks"] = [b for b in corrected["structural_blocks"] if b["block_id"] not in removed]
    for block in corrected["structural_blocks"]:
        block["depends_on"] = [d for d in block.get("depends_on", []) if d not in removed]
    corrected["block_behavior_overlays"] = [b for b in corrected["block_behavior_overlays"] if b["block_id"] not in removed]
    assert not flow.validate_skeleton(ModuleSkeletonExport.model_validate(corrected), task, internal, "aes_rcon",
                                      task.module_task_context["target_interface"])
    backend = QueueBackend([*replies, corrected])
    runner = PlannerRunner(output_root=tmp_path / "case", llm_backend=backend)
    runner.llm_client.executor.begin_run(task, resume=False)
    runner.stage3.rtl_flow = "module"
    result = flow.stage3(runner.stage3, task, internal, [], "aes_rcon", task.module_task_context["target_interface"])
    assert result.module == "aes_rcon" and len(backend.calls) == 4
    fourth = backend.calls[3]["user_prompt"].split("VALIDATION RESULT:\n", 1)[1].split("\nReturn only", 1)[0]
    feedback = json.loads(fourth)
    assert feedback["candidate"] == replies[-1]  # Latest repaired proposal, not the initial draft.
    assert all(i["category"] == "hardware" for i in feedback["issues"])
    checkpoints = [read_json(p) for p in (runner.output_root / "plan/state/execution").glob("*.json")]
    assert checkpoints[-1]["api_attempts"] == 4


def test_module_schema_explains_identifier_lists_and_registered_outputs():
    fields = flow.module_stage_schema(ModuleSkeletonExport)["$defs"]["FragmentBoundary"]["properties"]
    for name in ("requires", "provides", "owns", "declares"):
        assert fields[name]["items"]["pattern"] == r"^[A-Za-z_][A-Za-z0-9_$]*$"
    assert "Declaration ownership is separate" in fields["owns"]["description"]
    assert "registered outputs" in fields["declares"]["description"]


def test_unchanged_invalid_module_plan_still_stops_early(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.agents.base import StageGenerationError
    runner, task, backend, _ = runner_fixture(tmp_path, monkeypatch)
    bad = json.loads(backend.responses[1])
    bad["structural_blocks"][0]["fragment_contract"]["declares"] = ["a"]
    backend.responses = [bad, bad, bad]
    runner.llm_client.executor.begin_run(task, resume=False)
    with pytest.raises(StageGenerationError, match="ports are declared only"):
        flow.run_stage(runner.stage3, task, model=ModuleSkeletonExport, context={}, validate=lambda _: [],
                       operation="module_internal_skeleton", module="toy")
    assert len(backend.calls) == 3


def test_failure_diagnostic_reports_planning_reason_instead_of_generic_banner(tmp_path):
    from zerorepo.experiments.runner import failure_diagnostic
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "stderr.log").write_text(
        "[ERROR] RTL pipeline failed; diagnostic and recovery artifacts retained\n"
        "[ERROR] ❌ ZeroRepo execution failed: Module planning needs repair: out: ports are declared only by module_frame\n"
        "[ERROR] ❌ ZeroRepo execution failed\n")
    assert "ports are declared only" in failure_diagnostic(tmp_path, [])


def test_module_kg_preflight_uses_real_query_scoping_with_empty_partition(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from zerorepo.config.checkpoint_config import CheckpointManager
    from zerorepo.rtl_impl.rtl_kg_service import RTLKgService

    runner, task, backend, stages = runner_fixture(tmp_path, monkeypatch)
    kg = RTLKgService(repo_path=runner.output_root,
        checkpoint_manager=CheckpointManager(tmp_path / "kg"), repo_data={},
        config={"enabled": True, "mode": "required"})
    kg._initialized = True
    calls = []
    def execute(cypher, **params):
        assert "MATCH (m:Module {repo_uid: $repo_uid})" in cypher
        assert params == {"repo_uid": kg.repo_uid}
        calls.append(cypher)
        return [SimpleNamespace(data=lambda: {"module_count": 0})]
    session = SimpleNamespace(run=execute)
    driver = SimpleNamespace(session=lambda: nullcontext(session))
    kg._ingestor = SimpleNamespace(conn=SimpleNamespace(driver=lambda: nullcontext(driver)))
    runner.kg_service = kg
    result = runner.run(task, end_stage="stage1")
    assert result.stage1_status == "contracts_completed" and stages == ["stage1"]
    assert len(calls) == 1 and not backend.calls
    # The fix must not weaken the query isolation guard.
    with pytest.raises(ValueError, match="could not automatically scope"):
        kg.query("RETURN 1 AS ok", {}, limit=1)


@pytest.mark.parametrize("mode", ["required", "optional"])
def test_module_kg_preflight_failure_policy_and_resume(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    runner, task, backend, stages = runner_fixture(tmp_path, monkeypatch)
    def unavailable(*args, **kwargs):
        raise ConnectionError("database unavailable")
    runner.kg_service = SimpleNamespace(is_enabled=lambda: True, mode=mode,
        repo_uid="this-experiment", query=unavailable)
    marker = runner.output_root / "plan/state/module_environment_error.json"
    if mode == "required":
        with pytest.raises(flow.ModuleInfrastructureError, match="database unavailable"):
            runner.run(task, end_stage="stage1")
        assert not backend.calls and not stages
        assert read_json(marker)["failure_kind"] == "knowledge_graph"
        runner.kg_service.query = lambda *a, **k: {"rows": [{"module_count": 0}]}
        result = runner.run(task, resume=True, end_stage="stage1")
    else:
        result = runner.run(task, end_stage="stage1")
    assert result.stage1_status == "contracts_completed" and stages == ["stage1"]
    assert not marker.exists() and not backend.calls


@pytest.mark.parametrize("non_ansi", [False, True])
@pytest.mark.parametrize("placeholders", [False, True])
def test_generation_uses_existing_stage5_and_deterministic_stage6(tmp_path, monkeypatch, non_ansi, placeholders):
    runner, task, backend, _ = runner_fixture(tmp_path, monkeypatch, include_codegen=True)
    skeleton = json.loads(backend.responses[1])
    if non_ansi:
        skeleton["module_frame"] = task.module_task_context["target_interface"]
    if placeholders:
        skeleton["module_frame"] = skeleton["module_frame"].replace("endmodule", "\n<block: PASS>\nendmodule")
    backend.responses[1] = json.dumps(skeleton)
    result = runner.run(task, end_stage="stage6", run_system_debug=False)
    assert result.status == "completed", result
    assert "assign y=a;" in (runner.layout.rtl / "toy.v").read_text()
    assert len(backend.calls) == 4
    assert result.debug_files[0].status == "skipped"
    runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert len(backend.calls) == 4


def test_non_ansi_contract_ports_keep_directions_widths_and_grouped_declarations():
    from zerorepo.rtl_impl.port_contracts import ansi_module_ports
    from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
    frame = """module legacy(a,b,en,y);
// input [31:0] y; must not override the real output
input [7:0] a,b; input en; output reg [7:0] y;
wire internal_only;
function [3:0] private_lookup; input [3:0] a; private_lookup=a; endfunction
endmodule"""
    assert [(p.name, p.direction, p.width) for p in ansi_module_ports(frame)] == [
        ("a", "input", "8"), ("b", "input", "8"), ("en", "input", "1"), ("y", "output", "8")]
    report = analyze_rtl(frame.replace("endmodule", "always @* y=en ? a : b;\nendmodule"), full_module=True)
    assert report.complete
    assert report.ports == [{"name": p.name, "direction": p.direction, "width": p.width}
                            for p in ansi_module_ports(frame)]


@pytest.mark.parametrize("markdown_table", [False, True])
def test_stage1_repairs_against_frozen_interface_during_extraction(tmp_path, markdown_table):
    from test_rtl_module_planner import _fact, QueueBackend
    from zerorepo.rtl_impl.module_planner.agents.stage1_agent import Stage1Agent
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient

    spec = tmp_path / "aes_rcon.md"
    text = "# aes_rcon\nTop module: aes_rcon\nThe load input is named ld in this description.\n"
    if markdown_table:
        text += "## Ports\n| Name | Direction | Width |\n| --- | --- | --- |\n| ld | input | 1 |\n| out | output | 32 |\n"
    spec.write_text(text)
    task = PlannerTaskInput(task_id="aes_rcon", spec_md_files=[str(spec)],
        required_top_module="aes_rcon", rtl_flow="module", module_task_context={
            "top_module": "aes_rcon", "target_interface": "module aes_rcon(kld,out); input kld; output [31:0] out; endmodule"})
    facts = {"fact_ledger": {"source_files": [str(spec)], "facts": [
        _fact(spec, module="aes_rcon", category="module_identity", subject="aes_rcon",
              predicate="is_top_module", obj={"module": "aes_rcon", "modules": ["aes_rcon"]}),
        _fact(spec, module="aes_rcon", category="interface", subject="ld", predicate="is_port",
              obj={"name": "ld", "direction": "input", "width": "1"})], "ambiguous_items": []}}
    def interface(name):
        return {"interface_contract": {"module": "aes_rcon", "ports": [
            {"name": name, "direction": "input", "width": "1"},
            {"name": "out", "direction": "output", "width": "32"}],
            "text_grounding": [{"source_md_file": str(spec), "section_path": "aes_rcon"}]}}
    backend = QueueBackend([facts, interface("ld"), interface("kld")])
    agent = Stage1Agent(PlannerLLMClient(backend=backend))
    agent.max_quality_attempts = 2
    result = agent.run(task, {})
    assert [p.name for p in result.interface_contracts[0].ports] == ["kld", "out"]
    assert len(backend.calls) == 3
    assert "frozen target interface" in backend.calls[1]["user_prompt"]


def test_resume_never_overwrites_modified_rtl_without_verified_debug_lineage(tmp_path, monkeypatch):
    runner, task, backend, _ = runner_fixture(tmp_path, monkeypatch, include_codegen=True)
    runner.run(task, end_stage="stage6", run_system_debug=False)
    target = runner.layout.rtl / "toy.v"
    changed = target.read_text().replace("assign y=a;", "assign y=~a;")
    target.write_text(changed)
    with pytest.raises(ValueError, match="refusing to reassemble"):
        runner.run(task, resume=True, end_stage="stage6", run_system_debug=False)
    assert target.read_text() == changed and len(backend.calls) == 4


def test_mode_and_boundary_cannot_be_changed_in_place(tmp_path, monkeypatch):
    runner, task, *_ = runner_fixture(tmp_path, monkeypatch)
    runner.run(task, end_stage="stage4")
    with pytest.raises(ValueError, match="Cannot switch"):
        runner.run(task.model_copy(update={"rtl_flow": "repo"}), resume=True, end_stage="stage4")
    changed = deepcopy(task)
    changed.module_task_context["external_modules"] = ["external"]
    with pytest.raises(ValueError, match="version changed"):
        runner.run(changed, resume=True, end_stage="stage4")


def test_compacted_understanding_does_not_trigger_replanning_on_resume(tmp_path, monkeypatch):
    from test_rtl_module_planner import make_stage1_contract_artifact
    runner, task, backend, _ = runner_fixture(tmp_path, monkeypatch)
    original = make_stage1_contract_artifact(Path(task.spec_md_files[0]), [])
    original.task_id = task.task_id
    monkeypatch.setattr(runner.stage1, "run_incremental", lambda *a, **k: original)
    runner.run(task, end_stage="stage4")
    calls = len(backend.calls)
    runner.run(task, resume=True, end_stage="stage4")
    assert len(backend.calls) == calls


def test_planning_artifact_tampering_is_rejected_without_model_calls(tmp_path, monkeypatch):
    runner, task, backend, _ = runner_fixture(tmp_path, monkeypatch)
    runner.run(task, end_stage="stage4")
    path = runner.layout.module(3, "toy", "skeleton.json")
    data = read_artifact(path);data["planning_note"] = "tampered"
    atomic_json(path, data)
    with pytest.raises(ValueError, match="artifact changed"):
        runner.run(task, resume=True, end_stage="stage4")
    assert len(backend.calls) == 3


def test_interface_uses_non_ansi_frozen_header_despite_markdown_typo(tmp_path):
    task, *_ = fixture(tmp_path)
    frame = "module aes_rcon(clk,kld,out); input clk; input kld; output [31:0] out; endmodule"
    assert [(p.name, p.direction, p.width) for p in flow.ports(frame)] == [
        ("clk", "input", "1"), ("kld", "input", "1"), ("out", "output", "[31:0]")]
    assert "input kld" in flow.canonical_frame(frame)


def test_rom_is_not_a_sequential_commit_obligation(tmp_path):
    task, internal, skeleton, plan = fixture(tmp_path)
    internal = ModuleInternalPlan.model_validate(internal)
    export = ModuleSkeletonExport.model_validate(skeleton)
    assert not flow.validate_skeleton(export, task, internal, "toy", task.module_task_context["target_interface"])
    assert not flow.validate_plan(ModulePlanArtifact.model_validate(plan), export, flow.module_spec_blocks(task))
    internal.storage[0].kind = "register"
    internal.storage[0].clock_events = ["posedge clk"]
    assert any("owning block" in m for m in flow.validate_skeleton(export, task, internal, "toy", task.module_task_context["target_interface"]))


def test_fixed_dependencies_are_not_generated_modules(tmp_path):
    task, internal, *_ = fixture(tmp_path)
    task.module_task_context["external_modules"] = ["aes_rcon", "aes_sbox"]
    internal["dependency_usage"] = {"aes_rcon": "round constant", "aes_sbox": "SubWord"}
    plan = ModuleInternalPlan.model_validate(internal)
    assert not flow.validate_stage2(plan, task, flow.module_spec_blocks(task))
    assert plan.module_order() == ["toy"]
    internal["helpers"] = [{"module": "aes_sbox", "module_frame": "module aes_sbox(input a,output y); endmodule"}]
    assert flow.validate_stage2(ModuleInternalPlan.model_validate(internal), task, flow.module_spec_blocks(task))


def test_module_graph_has_native_module_anchors_and_preserves_external_interfaces(tmp_path):
    from test_planning_kg import FakeKgService
    from zerorepo.rtl_impl.kg_agent.planning_graph import PlanningGraphWriter
    task, internal, *_ = fixture(tmp_path)
    task.module_task_context.update(external_modules=["dep"], dependency_interfaces={"dep": "module dep(input a, output y); endmodule"})
    kg = FakeKgService(tmp_path / "projection.json")
    writer = PlanningGraphWriter(kg, tmp_path)
    writer.upsert_module_scope(task, ModuleInternalPlan.model_validate(internal), task.module_task_context)
    nodes = read_json(kg.planning_projection_path)["nodes"]
    assert {n["name"] for n in nodes} == {"toy", "dep"}
    external = next(n for n in nodes if n["name"] == "dep")
    assert external["external"] and external["implementation_status"] == "external"
    count = len(kg.upserts)
    writer.upsert_module_scope(task, ModuleInternalPlan.model_validate(internal), task.module_task_context)
    assert len(kg.upserts) == count  # No full rebuild for unchanged scope.


@pytest.mark.parametrize("kind", ["compile_timeout", "verification_service", "verification_environment"])
def test_environment_recheck_does_not_cache_or_consume_revision(tmp_path, kind):
    from zerorepo.experiments import repair_budget as budget
    directory, source = tmp_path / "budget", tmp_path / "rtl"
    source.mkdir(); (source / "toy.v").write_text("module toy; endmodule")
    budget.initialize(directory)
    budget.verify_submission(directory, source, tmp_path / "failed", lambda *_: {"status": "tool_error", "failure_kind": kind})
    result = budget.verify_submission(directory, source, tmp_path / "again", lambda *_: {"status": "pass", "passed": True})
    assert not result["cached"] and result["candidate_index"] == 0 and result["repair_rounds_used"] == 0


def test_cli_default_and_module_parameter():
    from zerorepo.experiments.cli import parser
    assert parser().parse_args(["run", "--tasks", "x"]).rtl_flow == "repo"
    assert parser().parse_args(["run", "--tasks", "x", "--rtl-flow", "module"]).rtl_flow == "module"


def test_compilers_are_serialized_and_queue_wait_is_outside_deadline(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import sys
    from zerorepo.experiments.realbench import compile_command
    command = [sys.executable, "-c", "import time; time.sleep(.15)"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda n: compile_command(command, tmp_path, .8, tmp_path / f"compile{n}.log"), range(3)))
    assert all(r["exit_code"] == 0 and not r["timed_out"] for r in results)
    assert max(r["compile_queue_seconds"] for r in results) >= .25


def test_grouped_non_ansi_and_conditional_ports_are_preserved():
    frame = """module dut(clk,rst,y
`ifdef EXTRA
,x
`endif
); input clk,rst; output reg [7:0] y; input x; endmodule"""
    canonical = flow.canonical_frame(frame)
    assert "input clk,input rst" in canonical
    assert "output reg [7:0] y" in canonical
    assert "`ifdef EXTRA" in canonical and "`endif" in canonical
    assert flow.ports(frame) == flow.ports(canonical)
    ansi = """module dut(
`ifdef FIRST
input a,
`endif
output reg [7:0] y); endmodule"""
    assert flow.canonical_frame(ansi) == ansi
    assert [p.name for p in flow.ports(ansi)] == ["a", "y"]


def test_ansi_boundaries_skip_non_ansi_declaration_fallback(monkeypatch):
    frame = "module dut(input [7:0] a, output [7:0] y); endmodule"
    flow.ports(frame)  # Warm the AST boundary cache.
    original = flow.re.findall
    def no_body_scan(pattern, *args, **kwargs):
        assert not pattern.startswith(r"\b(input|output|inout)"), "ANSI interfaces must use parsed ports"
        return original(pattern, *args, **kwargs)
    monkeypatch.setattr(flow.re, "findall", no_body_scan)
    assert [p.name for p in flow.ports(frame)] == ["a", "y"]


def test_real_stage1_understanding_is_still_used_in_module_mode(tmp_path):
    from test_rtl_module_planner import make_task_input, make_stage1_fact_payload
    task, md, _ = make_task_input(tmp_path, image_count=0)
    task.rtl_flow = "module"
    task.required_top_module = "aes_cipher_top"
    task.module_task_context = {"task_level": "module", "top_module": "aes_cipher_top", "external_modules": [],
        "target_interface": "module aes_cipher_top(input clk,input rst,input ld,output done); endmodule"}
    backend = QueueBackend([make_stage1_fact_payload(md)])
    runner = PlannerRunner(output_root=tmp_path / "case", llm_backend=backend)
    result = runner.run(task, end_stage="stage1")
    assert result.stage1_status == "contracts_completed" and len(backend.calls) == 1
    assert any("MODULE FLOW" in str(message) for message in backend.calls[0].get("memory", {}).values())


@pytest.mark.parametrize("mode", ["required", "optional"])
def test_graph_failure_policy_and_resumable_infrastructure_marker(tmp_path, monkeypatch, mode):
    from test_planning_kg import FakeKgService
    from zerorepo.rtl_impl.kg_agent.planning_graph import PlanningGraphWriter
    runner, task, *_ = runner_fixture(tmp_path, monkeypatch)
    kg = FakeKgService(tmp_path / "projection.json");kg.mode = mode
    def fail(*_):
        raise ConnectionError("database unavailable")
    kg.upsert_planning_projection = fail
    runner.planning_graph_writer = PlanningGraphWriter(kg, runner.output_root)
    if mode == "required":
        with pytest.raises(flow.ModuleInfrastructureError):
            runner.run(task, end_stage="stage2")
        marker = runner.output_root / "plan/state/module_environment_error.json"
        assert read_json(marker)["failure_kind"] == "knowledge_graph"
    else:
        result = runner.run(task, end_stage="stage2")
        assert result.module == "toy" and not (runner.output_root / "plan/state/module_environment_error.json").exists()


def test_default_repo_task_keeps_legacy_execution_scope(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
    task, *_ = fixture(tmp_path);task.rtl_flow = "repo"
    client = PlannerLLMClient(backend=QueueBackend([]))
    client.configure_execution(tmp_path / "case", {})
    client.executor.begin_run(task, resume=True)
    assert "rtl_flow" not in client.executor.scope["task"]


def test_batch_adapters_and_resume_inherit_flow_without_affecting_native_agents(module_case, capsys):
    import sys
    from zerorepo.experiments.runner import create_batch, make_attempt
    from zerorepo.experiments.config import load_config
    from zerorepo.experiments.adapters import prepare
    from zerorepo.experiments.cli import main
    c = module_case;config = load_config(c["config"])
    agents = ["zerorepo", "codex", "claude_code"]
    report = {"agents": {a: {"errors": [], "executable": sys.executable, "version": "fixture"} for a in agents},
              "tasks": {n: {"errors": []} for n in c["tasks"]}, "toolchain_bin": str(c["tools"])}
    batch, _ = create_batch(c["config"], config, c["tasks"], agents, 1, 2, c["output"], report, .05, 100, None,
                            rtl_flow="module", max_active_runs=2)
    manifest = read_json(batch / "manifest.json")
    assert manifest["rtl_flow"] == "module"
    for record in manifest["runs"]:
        state = read_json(Path(record["directory"]) / "experiment.json")
        command = prepare(state, config, dry_run=True)["command"]
        assert state["rtl_flow"] == ("module" if record["agent"] == "zerorepo" else "native")
        assert ("--rtl-flow" in command) == (record["agent"] == "zerorepo")
    capsys.readouterr()
    assert main(["resume", "--batch", str(batch), "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["runs"]) == len(manifest["runs"])
    record = next(r for r in manifest["runs"] if r["agent"] == "zerorepo")
    make_attempt(batch, manifest, record, config, report)
    assert read_json(Path(record["directory"]) / "experiment.json")["rtl_flow"] == "module"


def test_parameter_default_is_fixed(tmp_path):
    task, internal, skeleton, _ = fixture(tmp_path)
    frame = "module toy #(parameter W=8)(input a,output y); endmodule"
    export = ModuleSkeletonExport.model_validate({**skeleton, "module_frame": frame.replace("W=8", "W=16")})
    assert any("parameter" in m for m in flow.validate_skeleton(export, task, ModuleInternalPlan.model_validate(internal), "toy", frame))


def test_fragment_plan_must_cover_responsibilities_and_dependencies(tmp_path):
    _, _, skeleton, plan = fixture(tmp_path)
    export = ModuleSkeletonExport.model_validate(skeleton)
    plan["subtasks"][0]["responsibility_ids"] = []
    assert any("responsibility" in m for m in flow.validate_plan(ModulePlanArtifact.model_validate(plan), export, [{"block_id": "S001"}]))


def test_private_helpers_have_a_dependency_order_and_cannot_form_cycles(tmp_path):
    _, internal, *_ = fixture(tmp_path)
    internal["helpers"] = [{"module": "h", "module_frame": "module h(input a,output y); endmodule"},
        {"module": "h2", "module_frame": "module h2(input a,output y); endmodule", "depends_on": ["h"]}]
    assert ModuleInternalPlan.model_validate(internal).module_order() == ["h", "h2", "toy"]
    internal["helpers"][0]["depends_on"] = ["h2"]
    with pytest.raises(ValueError, match="cycle"):
        ModuleInternalPlan.model_validate(internal)


def test_worker_environment_interruption_resumes_same_candidate_and_budget(module_case):
    import os, subprocess, sys, time, yaml
    from zerorepo.experiments.common import ROOT, SCRIPT
    from zerorepo.experiments.runner import create_batch
    from zerorepo.experiments.config import load_config
    from zerorepo.experiments.cli import main
    c = module_case
    ready = c['root'] / 'compiler_recovered'
    compiler = c['tools'] / 'verilator'
    compiler.write_text(compiler.read_text().replace("if 'STALL_COMPILE' in text:",
        "if 'STALL_COMPILE' in text and not pathlib.Path(" + repr(str(ready)) + ").exists():"))
    wrapper = c['root'] / 'module_agent'
    wrapper.write_text('#!' + sys.executable + '\n' + '''import os,sys,json,subprocess,time
from pathlib import Path
REAL = ''' + repr(sys.executable) + '''
if len(sys.argv)<2 or Path(sys.argv[1]).name!='main.py':
    os.execv(REAL,[REAL,*sys.argv[1:]])
assert '--rtl-flow' in sys.argv and sys.argv[sys.argv.index('--rtl-flow')+1]=='module'
workspace=Path.cwd();attempt=workspace.parent
rtl=workspace/'generate/rtl';rtl.mkdir(parents=True,exist_ok=True)
(workspace/'plan/state/kg').mkdir(parents=True,exist_ok=True)
target=rtl/'dut.v'
if not target.exists():target.write_text('module dut(input a,output y);assign y=a;endmodule //STALL_COMPILE')
result=subprocess.run([REAL,str(attempt/'input/verify.py'),str(rtl)])
if result.returncode==0:raise SystemExit(0)
# Framework must stop this agent on infrastructure failure, rather than
# request a speculative RTL repair or admit another candidate.
while True:time.sleep(1)
''')
    wrapper.chmod(0o755)
    raw = yaml.safe_load(c['config'].read_text());raw['experiments']['python'] = str(wrapper)
    c['config'].write_text(yaml.safe_dump(raw))
    config = load_config(c['config'])
    report = {'agents': {'zerorepo': {'errors': [], 'executable': str(wrapper), 'version': 'fixture'}},
              'tasks': {'dut': {'errors': []}}, 'toolchain_bin': str(c['tools'])}
    batch, credentials = create_batch(c['config'], config, {'dut': c['tasks']['dut']}, ['zerorepo'], 1, 1,
        c['output'], report, .05, 100, None, rtl_flow='module', max_active_runs=1)
    record = read_json(batch/'manifest.json')['runs'][0]
    directory = Path(record['directory']);path = directory/'experiment.json'
    state = read_json(path);state.update(started_at=time.time(),segment_started_at=time.time(),execution_status='running')
    desc = read_json(Path(state['final_task_descriptor']));desc['compile_timeout'] = 1
    atomic_json(Path(state['final_task_descriptor']),desc);atomic_json(path,state)
    result = subprocess.run([sys.executable,str(SCRIPT),'_worker',str(path)],cwd=ROOT,env={**os.environ, **credentials},
                            capture_output=True,text=True,timeout=60)
    interrupted = read_json(path)
    assert result.returncode == 1, result.stderr
    assert interrupted['execution_status'] == 'interrupted' and interrupted['evaluation_status'] == 'tool_error'
    assert interrupted['verification_environment_error']['failure_kind'] == 'compile_timeout'
    assert (directory/'verification/requests/heartbeat.json').is_file()
    assert not (directory/'verification/requests/heartbeat.done').exists()
    assert interrupted['candidate_submissions'] == 1 and interrupted['repair_rounds_used'] == 0
    source = (directory/'workspace/generate/rtl/dut.v').read_bytes()
    ready.touch()
    assert main(['resume','--batch',str(batch)]) == 0
    resumed = read_json(path)
    assert resumed['attempt'] == 1 and resumed['resume_count'] == 1 and resumed['evaluation_status'] == 'pass'
    assert resumed['candidate_submissions'] == 1 and resumed['repair_rounds_used'] == 0
    assert (directory/'workspace/generate/rtl/dut.v').read_bytes() == source


def test_initial_tool_error_does_not_start_debug_model(module_case, monkeypatch):
    import sys
    from zerorepo.experiments.runner import create_batch
    from zerorepo.experiments.config import load_config
    from zerorepo.experiments.adapters import prepare
    from zerorepo.experiments.verification_service import ModuleVerificationService
    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner
    from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
    from types import SimpleNamespace
    c = module_case;config = load_config(c['config'])
    report = {'agents': {'zerorepo': {'errors': [], 'executable': sys.executable, 'version': 'fixture'}},
              'tasks': {'dut': {'errors': []}}, 'toolchain_bin': str(c['tools'])}
    batch, _ = create_batch(c['config'], config, {'dut': c['tasks']['dut']}, ['zerorepo'], 1, 1,
        c['output'], report, .05, 100, None, rtl_flow='module')
    record = read_json(batch/'manifest.json')['runs'][0]
    directory = Path(record['directory']);state = read_json(directory/'experiment.json')
    desc = read_json(Path(state['final_task_descriptor']));desc['compile_timeout'] = 1
    atomic_json(Path(state['final_task_descriptor']),desc)
    prepare(state, config)
    workspace = directory/'workspace';rtl = workspace/'generate/rtl/dut.v'
    rtl.write_text('module dut(input a,output y);assign y=a;endmodule //STALL_COMPILE')
    context = read_json(directory/'input/rtl_dataset/dut/task_context.json')
    task = PlannerTaskInput(task_id='dut',spec_md_files=[str(directory/'input/rtl_dataset/dut/dut.md')],
        required_top_module='dut',rtl_flow='module',module_task_context=context)
    runner = SystemDebugRunner(config=RtlDebugConfig(enabled=True,backend='repo_react',oracle_root=str(directory/'runtime/oracle')),
        workspace_root=workspace,output_root=workspace,repo_root=Path(__file__).resolve().parents[1])
    def forbidden(**_):
        raise AssertionError('Must not start a debug model for infrastructure failure')
    monkeypatch.setattr(runner,'_run_repo_react',forbidden)
    service = ModuleVerificationService(state).start()
    try:
        result = runner.run_system(top_module='dut',task=task,spec_text='dut',contract_json='{}',
            merged_records=[SimpleNamespace(module='dut',merged_file=str(rtl))])
    finally:
        service.close()
    assert result.status == 'error' and 'environment error' in result.reason
