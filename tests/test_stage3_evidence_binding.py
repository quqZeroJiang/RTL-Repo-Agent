"""Evidence batches remain retryable and never publish partial validation results."""
from zerorepo.rtl_impl.compact_artifacts import read_artifact
from copy import deepcopy
import json

import pytest

from test_responsibility_refinement import scenario, report
from test_rtl_module_planner import QueueBackend
from zerorepo.rtl_impl.module_planner.agents import Stage3Agent
from zerorepo.rtl_impl.module_planner.schemas.skeleton_draft import EvidenceBindingRequest
from zerorepo.rtl_impl.module_planner.utils import PlannerLLMClient
from zerorepo.rtl_impl.module_planner.utils.evidence import EvidenceRegistry, evidence_id


@pytest.fixture(scope="module")
def planned(tmp_path_factory):
    return scenario(tmp_path_factory.mktemp("binding_fixture"))


@pytest.fixture
def binding(planned, tmp_path):
    inputs = planned[3]
    agent = Stage3Agent(PlannerLLMClient(backend=QueueBackend([])), output_root=tmp_path)
    agent._refinement_input = inputs["stage2_input"]
    agent._refinement_decomposition = inputs["stage2_decomposition"].model_copy(deep=True)
    registry = EvidenceRegistry(agent._refinement_input)
    registry.register_tree(agent._refinement_decomposition)
    ru = agent._refinement_decomposition.responsibilities[0]
    ru.source_refs = ru.source_refs[:1]
    original_ids = {registry.register(ref) for ref in ru.source_refs}
    extra_ids = [identity for identity in registry.entries if identity not in original_ids]
    assert len(extra_ids) >= 3
    commits = []
    agent.source_update_callback = lambda ledger: commits.append(ledger.model_dump())

    def request(ids, responsibility_id=None):
        return EvidenceBindingRequest(responsibility_id=responsibility_id or ru.responsibility_id,
            source_evidence_ids=ids, rationale="Additional verified specification evidence")

    def bind(requests):
        return agent._bind_evidence_requests(requests, registry=registry,
            allowed_ids={ru.responsibility_id}, module="aes_key_expand_128")

    return agent, ru, registry, extra_ids, commits, request, bind


def test_multiple_bindings_are_idempotent_and_allow_later_additions(binding):
    agent, ru, _, ids, commits, request, bind = binding
    original = deepcopy(ru.model_dump())
    requests = [request([ids[0], ids[0]]), request([ids[1]]), request([ids[0]])]
    assert bind(requests) == (True, [])
    assert len(commits) == 1
    bound = {evidence_id(ref) for ref in ru.source_refs}
    assert set(ids[:2]) <= bound and len(bound) == len(ru.source_refs)
    expected = {**original, "source_refs": ru.model_dump()["source_refs"]}
    assert ru.model_dump() == expected  # Ownership, state and all other fields stay fixed.

    before = agent._refinement_decomposition.model_dump()
    assert bind(requests) == (False, [])
    assert agent._refinement_decomposition.model_dump() == before and len(commits) == 1
    assert bind([request([ids[2]])]) == (True, [])
    assert len(commits) == 2 and ids[2] in {evidence_id(ref) for ref in ru.source_refs}


@pytest.mark.parametrize("failure,field", [
    ("unknown_evidence", "source_evidence_ids"),
    ("unknown_owner", "responsibility_id"),
    ("foreign_owner", "responsibility_id"),
])
def test_invalid_later_request_keeps_the_entire_batch_uncommitted(binding, failure, field):
    agent, _, _, ids, commits, request, bind = binding
    invalid = request(["EV_unknown"]) if failure == "unknown_evidence" else request([ids[1]],
        responsibility_id="RU_unknown" if failure == "unknown_owner" else
        agent._refinement_decomposition.responsibilities[1].responsibility_id)
    before = agent._refinement_decomposition.model_dump()
    changed, issues = bind([request([ids[0]]), invalid])
    assert not changed and len(issues) == 1
    assert issues[0].category == "source"
    assert issues[0].path == f"evidence_binding_requests[1].{field}"
    assert agent._refinement_decomposition.model_dump() == before and commits == []
    assert bind([request(ids[:2])]) == (True, [])
    assert len(commits) == 1


def test_ledger_rejection_publishes_no_sources(binding, monkeypatch):
    from zerorepo.rtl_impl.module_planner.agents import stage3_agent
    agent, _, _, ids, commits, request, bind = binding
    before = agent._refinement_decomposition.model_dump()
    with monkeypatch.context() as patch:
        patch.setattr(stage3_agent, "ledger_errors", lambda *_: ["Invalid source association"])
        changed, issues = bind([request(ids[:2])])
    assert not changed and issues[0].path == "evidence_binding_requests"
    assert agent._refinement_decomposition.model_dump() == before and commits == []
    assert bind([request(ids[:2])]) == (True, [])


def test_publish_failure_restores_memory_and_is_not_a_model_error(binding):
    agent, _, _, ids, commits, request, bind = binding
    before = agent._refinement_decomposition.model_dump()
    def fail(_):
        raise ValueError("Cannot publish source artifacts")
    agent.source_update_callback = fail
    with pytest.raises(RuntimeError, match="Failed to publish Stage3 evidence bindings"):
        bind([request(ids[:2])])
    assert agent._refinement_decomposition.model_dump() == before
    agent.source_update_callback = lambda ledger: commits.append(ledger.model_dump())
    assert bind([request(ids[:2])]) == (True, []) and len(commits) == 1


def test_binding_error_repairs_only_requests_and_preserves_design(tmp_path):
    saved = {}
    def inject(runner):
        backend = runner.llm_client.backend
        responses = backend.responses
        ru = responses[1]["responsibilities"][0]
        ids = ru["source_evidence_ids"][:]
        assert len(ids) > 1
        ru["source_evidence_ids"] = ids[:1]
        index = next(i for i, value in enumerate(responses)
                     if isinstance(value, dict) and "module_frame" in value)
        draft = responses[index]
        good = {"responsibility_id": ru["responsibility_id"], "source_evidence_ids": ids[1:],
                "rationale": "Evidence for unchanged module behavior"}
        draft["evidence_binding_requests"] = [good, {**good, "source_evidence_ids": ["EV_unknown"]}]
        saved["draft"] = deepcopy(draft)
        responses.insert(index + 1, {"evidence_binding_requests": [good,
            {**good, "source_evidence_ids": ids[:1]}]})

        complete = backend.complete_with_memory
        def observe(**kwargs):
            prompt = kwargs["memory"].last("user").content
            if "\nVALIDATION RESULT:\n" in prompt and '"invalid_evidence_binding"' in prompt:
                validation = json.loads(prompt.split("\nVALIDATION RESULT:\n")[1].split("\n", 1)[0])
                saved["scope"] = validation["repair_scope"]
                # The valid first request must not have leaked into the ledger
                # while waiting for the invalid second request to be repaired.
                ledger = read_artifact(runner.layout.artifact("stage2_decomposition.json"))
                parent = next(r for r in ledger["responsibilities"] if r["responsibility_id"] == ru["responsibility_id"])
                assert {evidence_id(ref) for ref in parent["source_refs"]} == set(ids[:1])
            return complete(**kwargs)
        backend.complete_with_memory = observe

    case = scenario(tmp_path, before_run=inject, artifacts={"retention": "full"})
    assert report(case)["status"] == "passed"
    assert saved["scope"] == {"obligation_ids": [], "responsibility_ids": [],
                              "block_ids": [], "sections": ["evidence_binding_requests"]}
    _, runner, backend, _, stage3, _ = case
    record = stage3.module_records[0]
    export = read_artifact(runner.output_root / record.export_file)
    draft = saved["draft"]
    assert export["module_frame"] == draft["module_frame"]
    assert [o["required_effect"] for o in export["behavioral_obligations"]] == [
        o["required_effect"] for o in draft["behavioral_obligations"]]
    assert [b["block_id"] for b in export["structural_blocks"]] == [
        b["block_id"] for b in draft["structural_blocks"]]
    assert not backend.responses


def test_completed_skeleton_rejection_precedes_source_publication(tmp_path):
    saved = {}
    def inject(runner):
        responses = runner.llm_client.backend.responses
        ru = responses[1]["responsibilities"][1]
        ids = ru["source_evidence_ids"][:]
        assert len(ids) > 1
        ru["source_evidence_ids"] = ids[:1]
        drafts = [value for value in responses if isinstance(value, dict) and "module_frame" in value]
        drafts[1]["evidence_binding_requests"] = [{"responsibility_id": ru["responsibility_id"],
            "source_evidence_ids": ids[1:], "rationale": "Complete the existing responsibility evidence"}]
        runner.stage3._record_is_reusable = lambda *args, **kwargs: False
        saved.update(runner=runner, responsibility_id=ru["responsibility_id"], original_ids=set(ids[:1]))

    with pytest.raises(RuntimeError, match="Failed to publish Stage3 evidence bindings"):
        scenario(tmp_path, before_run=inject, artifacts={"retention": "full"})
    runner = saved["runner"]
    disk = read_artifact(runner.layout.artifact("stage2_decomposition.json"))
    memory = runner._current_planning_inputs["stage2_decomposition"].model_dump()
    for ledger in (disk, memory):
        ru = next(r for r in ledger["responsibilities"] if r["responsibility_id"] == saved["responsibility_id"])
        assert {evidence_id(ref) for ref in ru["source_refs"]} == saved["original_ids"]
