"""Lower Stage 5 overhead without relaxing shared boundaries or verification."""
from types import SimpleNamespace
import shutil

import pytest

from test_generation_contracts import combinational_bundle
from test_stage5_contract_repair import adapter_and_payload
from zerorepo.rtl_impl.module_planner.agents import Stage5Agent
from zerorepo.rtl_impl.module_planner.agents.base import StageGenerationError
from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ExpectedFragmentContract, RefinementIssue
from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
from zerorepo.rtl_impl.module_planner.utils.contract_analysis import analyze_rtl
from zerorepo.rtl_impl.module_planner.utils.contract_behavior import run_behavior_checks, lower_expression_selects
from zerorepo.rtl_impl.module_planner.utils.contract_harness import ContractHarness
from zerorepo.rtl_impl.module_planner.utils.contract_refinement import run_work
from zerorepo.rtl_impl.module_planner.utils.generation_contracts import check_observed, compose
from zerorepo.rpg_gen.base.llm_client.errors import LLMRequestTimeoutError
from zerorepo.rpg_gen.base.llm_client.request_policy import RequestProgress


def test_private_combinational_temporaries_do_not_require_preplanned_names():
    bundle = combinational_bundle()
    observed = analyze_rtl("wire [7:0] tmp = a ^ 8'hff; assign y=tmp;")
    assert not check_observed(bundle, observed, task_id="T").failures
    bundle.tasks.append(ExpectedFragmentContract(task_id="U", may_declare=["tmp"], may_write=["tmp"], binding_complete=True))
    failures = check_observed(bundle, observed, task_id="T").failures
    assert {i.id for i in failures} >= {"write_permission", "declaration_permission"}


@pytest.mark.parametrize("code", [
    "reg [7:0] tmp; always @(posedge clk) tmp <= a; assign y=tmp;",
    "reg [7:0] tmp=0; assign y=tmp;",
    "reg [7:0] tmp; always @(a or en) if (en) tmp=a; assign y=tmp;",
])
def test_private_allowance_does_not_authorize_new_storage(code):
    failures = check_observed(combinational_bundle(), analyze_rtl(code), task_id="T").failures
    assert any(i.id == "write_permission" for i in failures)


def test_private_name_collisions_still_fail_composition():
    bundle = combinational_bundle()
    entries = [{"subtask_id": name, "observed": analyze_rtl("wire tmp; assign tmp=a;").model_dump()}
               for name in ["T", "U"]]
    bundle.tasks.append(ExpectedFragmentContract(task_id="U"))
    assert any(i.id == "declaration_conflict" for i in compose(bundle, entries, "code").issues)


def test_advisory_contract_and_packaging_do_not_spend_model_retries():
    adapter, payload = adapter_and_payload()
    adapter.model_contract_required = False
    payload.pop("contract")
    payload["code"] = "```verilog\n// STAGE5_SUBTASK_BEGIN B1\nassign y=a;\n// STAGE5_SUBTASK_END B1\n```"
    inspection = adapter.inspect(payload)
    assert not inspection.issues and inspection.artifact.contract is None
    assert inspection.artifact.code.strip() == "assign y=a;"
    # Only wrapper comment lines are removed, never strings in actual RTL.
    payload["code"] = 'initial $display("STAGE5_SUBTASK_BEGIN");'
    assert adapter.inspect(payload).candidate["code"] == payload["code"]


def test_advisory_code_only_patch_gets_independently_reinspected():
    adapter, payload = adapter_and_payload()
    adapter.model_contract_required = False
    payload["code"] = "generate"
    inspection = adapter.inspect(payload)
    targets = adapter.targets(inspection)
    assert set(targets) == {"code"}
    repaired = adapter.merge(inspection, {"patches": [{"target": "code", "replacement": "assign y=a;"}]}, targets)
    assert not adapter.inspect(repaired).issues
    # A stale model claim does not hide actual unauthorized shared writes.
    assert check_observed(combinational_bundle(), analyze_rtl("assign unowned=a;"), task_id="T").failures


def test_default_stage5_accepts_code_only_and_persists_independent_evidence(tmp_path):
    from test_planner_local_repair import stage5_inputs
    from test_rtl_module_planner import QueueBackend
    from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
    from zerorepo.rtl_impl.compact_artifacts import read_artifact
    task, root, inputs, _ = stage5_inputs(tmp_path, count=1)
    backend = QueueBackend([{"code": "wire tmp = a; assign y=tmp;"}])
    record = Stage5Agent(PlannerLLMClient(backend=backend), output_root=root).run_module(task, inputs, "toy")
    assert record.status == "completed" and len(backend.calls) == 1
    entry = read_artifact(ArtifactLayout(root).stage5_contracts("toy"))["contracts"][0]
    assert entry["contract"] is None and entry["observed"]["writes"] == ["tmp", "y"]
    assert entry["expected"]["task_id"] == "B1" and entry["checks"]["items"]


def test_refinement_one_turn_budget_survives_resume(tmp_path):
    calls = []
    def complete(**_):
        calls.append(1)
        return {}
    def consume(payload, state):
        state.issues = [RefinementIssue(code="missing", path="relations", message="not established")]
    for _ in range(2):
        state = run_work(SimpleNamespace(complete=complete), tmp_path, "toy", "task", {}, "refine", 0,
                         consume, max_attempts=1)
    assert len(calls) == 1 and not state.finished and state.attempts == 1


def test_transport_failure_does_not_restart_contract_or_codegen(tmp_path, monkeypatch):
    calls = []
    def timeout(**_):
        calls.append(1)
        raise LLMRequestTimeoutError("reasoning limit", timeout_reason="reasoning_timeout")
    with pytest.raises(LLMRequestTimeoutError):
        ContractHarness(SimpleNamespace(complete=timeout), tmp_path, module="toy", stage="stage5_refine").run(
            instructions="refine", context={}, validate=lambda x: x)
    assert len(calls) == 1
    agent = Stage5Agent(PlannerLLMClient(backend=SimpleNamespace()), output_root=tmp_path)
    monkeypatch.setattr(agent, "_complete_public", timeout)
    adapter, _ = adapter_and_payload()
    with pytest.raises(StageGenerationError):
        agent._invoke_local_repair(prompt="generate", images=[], adapter=adapter, max_attempts=3)
    assert len(calls) == 2


def test_stage5_reasoning_progress_outlives_first_text_deadline_but_remains_bounded(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("zerorepo.rpg_gen.base.llm_client.request_policy.time.monotonic", lambda: now[0])
    client = PlannerLLMClient(backend=SimpleNamespace())
    for stage in ["stage5_codegen", "stage5_refine_bindings", "stage5_contract_repair"]:
        options = client.request_options(stage=stage, module="toy")
        assert options.reasoning_timeout_seconds == 480 and not options.retry_first_content_timeout
    progress = RequestProgress(options, log=False)
    progress.begin_attempt()
    now[0] = 230
    progress.content("", reasoning_chars=1)
    now[0] = 250
    assert progress.timeout() is None
    now[0] = 351
    assert progress.timeout() == "reasoning_idle_timeout"
    now[0] = 480
    progress.content("", reasoning_chars=1)
    assert progress.timeout() == "reasoning_timeout"


@pytest.mark.skipif(not shutil.which("verilator"), reason="Verilator unavailable")
def test_expression_slice_reference_compiles_and_distinguishes_wrong_rtl(tmp_path):
    bundle = combinational_bundle()
    bundle.tasks[0].relations[0].expression = "{(a + 8'd1)[7:4], (a + 8'd1)[3:0]}"
    assert "$unsigned(4'" in lower_expression_selects("(a + 8'd1)[7:4]")
    good = "module toy(input [7:0] a, output [7:0] y); assign y=a+8'd1; endmodule"
    for name, code, expected in [("good", good, "pass"), ("bad", good.replace("a+8'd1", "a"), "fail")]:
        items, errors = run_behavior_checks(bundle, code, tmp_path / name, phase="test", vectors=8)
        assert not errors and items[0].status == expected, (errors, items)


def test_unsupported_expression_slice_is_unknown_instead_of_aborting_batch(tmp_path):
    bundle = combinational_bundle()
    bundle.tasks[0].relations[0].expression = "(a+8'd1)[0:7]"
    items, errors = run_behavior_checks(bundle,
        "module toy(input [7:0] a,output [7:0] y); assign y=a; endmodule", tmp_path, phase="test")
    assert not errors and items[0].status == "unknown"
    assert "Ascending expression selects" in items[0].message
