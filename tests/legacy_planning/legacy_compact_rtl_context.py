"""Lossless storage and bounded reading views must preserve authoritative evidence."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from zerorepo.rtl_impl.artifact_layout import ArtifactLayout
from zerorepo.rtl_impl.artifact_retention import ArtifactRetention
from zerorepo.rtl_impl.compact_artifacts import (
    STORAGE_VERSION, canonical, pack_artifact, read_artifact, storage_enabled, unpack_artifact, write_artifact,
)
from zerorepo.rtl_impl.module_planner.utils.local_repair import fingerprint


def repeated_payload():
    common = {"source_file": "spec.md", "quote": "证据 reset priority and timing\n" * 30, "start_line": 8}
    return {"tasks": [{"id": i, "source": deepcopy(common), "shared": [common, common]} for i in range(6)],
            "literal": {"$artifact_ref": "original data"}, "escaped": {"$artifact_literal": [1, 2]}}


def test_storage_roundtrip_preserves_values_and_semantic_fingerprint():
    value = repeated_payload()
    packed = pack_artifact(value)
    assert len(canonical(packed)) < len(canonical(value)) / 2
    assert unpack_artifact(packed) == value
    assert fingerprint(unpack_artifact(packed)) == fingerprint(value)
    assert value == repeated_payload()
    # A run marker opts in, but is not an encoded artifact.
    marker = {"artifact_storage": STORAGE_VERSION, "task_id": "test"}
    assert unpack_artifact(marker) == marker


@pytest.mark.parametrize("corruption", ["missing", "cycle", "content", "checksum", "version"])
def test_bad_references_and_checksums_fail_closed(corruption):
    packed = pack_artifact(repeated_payload())
    key = next(iter(packed["shared_values"]))
    if corruption == "missing":
        packed["shared_values"].pop(key)
    elif corruption == "cycle":
        packed["shared_values"][key] = {"$artifact_ref": key}
    elif corruption == "content":
        packed["shared_values"][key] = "altered"
    elif corruption == "checksum":
        packed["logical_checksum"] = "bad"
    else:
        packed["artifact_encoding"] = "future"
    with pytest.raises(ValueError):
        unpack_artifact(packed)


def test_old_read_new_write_and_resume_policy(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    marker = old / "run.json"
    marker.write_text(json.dumps({"layout_version": 1, "task_id": "old", "artifacts": {"retention": "full"}}))
    before = marker.read_bytes()
    ArtifactRetention(ArtifactLayout(old)).initialize("old")
    assert marker.read_bytes() == before
    assert not storage_enabled(old / "plan/test.json")
    write_artifact(old / "plan/test.json", repeated_payload())
    assert "artifact_encoding" not in json.loads((old / "plan/test.json").read_text())
    assert read_artifact(old / "plan/test.json") == repeated_payload()
    new = tmp_path / "new"
    retention = ArtifactRetention(ArtifactLayout(new))
    retention.initialize("new")
    assert storage_enabled(new / "plan/test.json")
    write_artifact(new / "plan/test.json", repeated_payload())
    assert json.loads((new / "plan/test.json").read_text())["artifact_encoding"] == STORAGE_VERSION
    assert read_artifact(new / "plan/test.json") == repeated_payload()
    retention.initialize("new")
    assert storage_enabled(new / "plan/test.json")


def test_checkpoint_pointer_recovery_and_path_integrity(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.stage5_store import Stage5Store
    layout = ArtifactLayout(tmp_path)
    ArtifactRetention(layout).initialize("task")
    store = Stage5Store(tmp_path)
    fragments, contracts = "assign y=a;", repeated_payload()
    checkpoint = {"module": "toy", "status": "completed", "subtasks": [repeated_payload()] * 4,
                  "fragment_fingerprint": fingerprint(fragments), "contracts_fingerprint": fingerprint(contracts)}
    marker = store.bundle(checkpoint, fragments, contracts)
    path = layout.stage5_checkpoint("toy")
    store.write_marker(path, marker)
    assert len(path.read_text()) < 600
    assert read_artifact(path) == marker
    store.restore_aliases(read_artifact(path))
    assert read_artifact(layout.stage5_contracts("toy")) == contracts
    assert store.validate(marker) == (fragments, contracts)
    layout.stage5_contracts("toy").write_text("{broken disposable alias")
    store.restore_aliases(marker)
    assert read_artifact(layout.stage5_contracts("toy")) == contracts
    physical = json.loads(path.read_text())
    path.write_text(json.dumps({**physical, "bundle_path": "../../outside"}))
    with pytest.raises(ValueError, match="escapes"):
        read_artifact(path)
    path.write_text(json.dumps(physical))
    target = tmp_path / marker["bundle_path"] / "toy_checkpoint.json"
    target.write_text(json.dumps({**checkpoint, "status": "changed"}))
    with pytest.raises(ValueError, match="checksum"):
        read_artifact(path)


def test_stage5_whole_request_dedup_is_lossless_and_has_stable_module_prefix():
    from zerorepo.rtl_impl.module_planner.prompts.stage5_subtask_codegen import build_prompt
    from zerorepo.rtl_impl.module_planner.utils.prompt_context import SHARED_INPUT_MARKER, expand_shared_context
    evidence = repeated_payload()["tasks"][0]["source"]
    prompt = build_prompt(task_id="case", module_name="toy", current_subtask=json.dumps({"id": "T", "source": evidence}),
        module_skeleton="module toy(input a, output y); endmodule", selected_spec_blocks="[]",
        module_interface_spec_blocks="[]", previous_module_snippets="assign q=a;",
        contract_inputs={"EXPECTED_CONTRACT": {"task_id": "T", "source": evidence}})
    wire = json.loads(prompt.split(SHARED_INPUT_MARKER, 1)[1])
    restored = expand_shared_context(wire)
    assert restored["CURRENT_SUBTASK"]["source"] == evidence
    assert restored["EXPECTED_CONTRACT"]["source"] == evidence
    assert prompt.count(evidence["quote"].replace("\n", "\\n")) == 1
    body = prompt.split(SHARED_INPUT_MARKER, 1)[1]
    assert body.index('"MODULE_SKELETON"') < body.index('"CURRENT_SUBTASK"')


def merge_tools(tmp_path, **values):
    from zerorepo.rtl_impl.module_planner.agents.stage6_semantic_merge import SemanticMergeState, Stage6MergeTools
    fragment = tmp_path / "fragments.v"
    fragment.write_text("assign y = a;\n" * 15)
    state = SemanticMergeState(artifact_layout=ArtifactLayout(tmp_path), module_name="toy",
        merged_file=tmp_path / "toy.v", draft_file=tmp_path / "draft.v", fragment_file=fragment,
        contracts_file=None, global_defines_manifest={}, required_includes=[], module_spec="spec evidence\n" * 40,
        **values)
    return Stage6MergeTools(state)


def test_merge_pages_have_no_gaps_and_only_complete_reads_satisfy_evidence(tmp_path):
    tools = merge_tools(tmp_path)
    index = tools.read_merge_context("spec", index_only=True)
    assert "content" not in index and not tools.state.observed_spec
    page = tools.read_merge_context("spec", max_chars=37)
    assert not page["complete"] and not tools.state.observed_spec
    chunks = [page["content"]]
    snapshot = page["snapshot"]
    while page["next_cursor"] is not None:
        page = tools.read_merge_context("spec", max_chars=37, cursor=page["next_cursor"], snapshot=snapshot)
        chunks.append(page["content"])
    assert "".join(chunks) == tools.state.module_spec
    assert tools.state.observed_spec
    tools.state.module_spec += "changed"
    assert tools.read_merge_context("spec", cursor=37, snapshot=snapshot)["status"] == "context_changed"
    fragments = tools.read_merge_context("fragments", max_chars=20, cursor=20)
    assert not fragments["complete"] and not tools.state.observed_fragments


def test_contract_index_is_not_fragment_evidence_and_id_selection_is_exact(tmp_path):
    from zerorepo.rtl_impl.module_planner.utils.prompt_context import expand_shared_context
    tools = merge_tools(tmp_path)
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"contracts": [{"subtask_id": "A", "value": "a"}, {"subtask_id": "B", "value": "b"}]}))
    tools.state.contracts_file = path
    index = tools.read_merge_context("fragment_contracts", index_only=True)
    assert index["entry_ids"] == ["A", "B"]
    assert not tools.state.observed_fragments
    selected = tools.read_merge_context("fragment_contracts", ids=["B"])
    assert expand_shared_context(selected["contracts"])["contracts"] == [{"subtask_id": "B", "value": "b"}]
    assert not tools.state.observed_fragments
    assert tools.read_merge_context("fragment_contracts", ids=["missing"])["status"] == "unknown_entry_ids"


def test_wave_view_preserves_short_pulse_xz_failure_neighbors_and_sampling_scope():
    from zerorepo.rtl_impl.debug_agent.wave_view import summarize_wave
    rows = [{"t": i, "clock": str(i % 2), "pulse": "x" if i == 25 else "z" if i == 26 else "0"} for i in range(80)]
    raw = {"status": "ok", "rows": rows, "truncated": True, "timescale": {"magnitude": 1, "unit": "ns"}}
    view = summarize_wave(raw, failure_time=60)
    restored = [dict(zip(view["columns"], row)) for row in view["rows"]]
    assert len(restored) <= 12
    assert {0, 79, 24, 25, 26, 27, 59, 60, 61} <= {r["t"] for r in restored}
    assert any(r["pulse"] == "x" for r in restored) and any(r["pulse"] == "z" for r in restored)
    assert view["summary_basis"] == {"scope": "returned_rows", "returned_row_count": 80,
        "source_truncated": True, "observed_time_range": [0, 79]}
    assert view["omitted_row_count"] + view["displayed_row_count"] == 80
    assert raw["rows"] == rows and len(raw["rows"]) == 80
    assert summarize_wave({"status": "missing_vcd"})["status"] == "missing_vcd"


def test_debug_summary_and_full_pages_retain_counts_and_revision(tmp_path):
    from zerorepo.rtl_impl.debug_agent.tool_evidence import compact_result, read_result
    original = {"status": "evaluated", "is_pass": False, "mismatch_count": 6, "first_fail_time": 621000,
                "result": {"rows": [{"signal": f"dut.s{i}", "code": "rtl" * 500} for i in range(80)]}}
    revision = {"candidate": "A"}
    result = compact_result(tmp_path, original, kind="test", revision=revision)
    assert result["mismatch_count"] == 6 and result["first_fail_time"] == 621000
    assert result["omitted"]["/result/rows"]["total_items"] == 80
    parts, offset = [], 0
    while True:
        page = read_result(tmp_path, result["evidence_id"], offset, 177, revision=revision)
        assert not page["stale"]
        parts.append(page["content"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert json.loads("".join(parts)) == original
    assert read_result(tmp_path, result["evidence_id"], revision={"candidate": "B"})["stale"]
    assert read_result(tmp_path, "../escape")["status"] == "invalid_evidence_id"
    assert len(canonical(result)) < len(canonical(original)) / 4


def test_stream_usage_recorded_once_from_final_snapshot_with_metadata():
    from agentscope.model import ChatModelBase
    from zerorepo.rtl_impl.debug_agent.model import UsageTrackingModel
    class Fake(ChatModelBase):
        def __init__(self):
            super().__init__("fake", True)
        async def __call__(self, *args, **kwargs):
            async def generate():
                for output in (3, 7):
                    yield SimpleNamespace(content=[{"type": "text", "text": "answer"}], usage=SimpleNamespace(
                        input_tokens=11, output_tokens=output, metadata={"prompt_tokens_details": {"cached_tokens": 5},
                        "completion_tokens_details": {"reasoning_tokens": 4}}))
            return generate()
    model = UsageTrackingModel(Fake())
    records = []
    model.request_recorder = records.append
    async def run():
        stream = await model(messages=[{"role": "user", "content": "question"}], tools=[])
        async for _ in stream:
            pass
    asyncio.run(run())
    assert len(records) == 1
    assert records[0]["usage"] == {"input_tokens": 11, "output_tokens": 7, "cache_read_input_tokens": 5, "reasoning_tokens": 4}
    assert model.total_input_tokens == 11 and model.total_output_tokens == 7


@pytest.mark.parametrize('patch,valid', [
    ({'actions': [{'task_id': 'T', 'action': 'rewrite', 'reason': 'Fix integration'}], 'renames': {}}, True),
    ({'actions': [{'task_id': 'missing', 'action': 'rewrite', 'reason': 'x'}]}, False),
    ({'actions': [{'task_id': 'T', 'action': 'retain', 'reason': 'x'}] * 2}, False),
    ({'actions': [], 'issues': []}, False),
])
def test_composition_patch_cannot_change_program_evidence(tmp_path, patch, valid):
    from test_generation_contracts import combinational_bundle, entry
    from zerorepo.rtl_impl.module_planner.utils.generation_contracts import compose, plan_composition
    bundle = combinational_bundle()
    entries = [entry('T', 'assign y=a;')]
    original = compose(bundle, entries, 'fragments')
    client = SimpleNamespace(complete=lambda **kwargs: patch)
    result = plan_composition(client, tmp_path, bundle, entries, 'fragments')
    assert result.agent_planned is valid
    for field in ('module', 'contract_fingerprint', 'fragments_fingerprint', 'issues', 'relations', 'missing_tasks'):
        assert getattr(result, field) == getattr(original, field)
    assert result.actions[0].obligation_ids == original.actions[0].obligation_ids
    if valid:
        assert result.actions[0].action == 'rewrite'
    else:
        assert result.actions == original.actions


def test_contiguous_merge_pages_share_one_read_budget(tmp_path, monkeypatch):
    from zerorepo.rtl_impl.module_planner.agents.stage6_semantic_merge import Stage6MergeRunner
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", inline)
    tools = merge_tools(tmp_path)
    runner = Stage6MergeRunner.__new__(Stage6MergeRunner)
    runner.tools, runner._state = tools, tools.state
    runner._readonly_calls_since_action, runner._max_readonly_calls = 0, 1
    runner._context_page_progress = {}
    async def read():
        cursor, snapshot = 0, None
        while True:
            response = await runner.read_merge_context('spec', max_chars=31, cursor=cursor, snapshot=snapshot)
            page = json.loads(response.content[0]['text'])
            assert page['status'] == 'ok'
            snapshot = page['snapshot']
            if page['next_cursor'] is None:
                break
            cursor = page['next_cursor']
    asyncio.run(read())
    assert runner._readonly_calls_since_action == 1
    assert tools.state.observed_spec


def test_binding_projection_falls_back_for_partial_ownership():
    from test_generation_contracts import combinational_bundle
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import SymbolBinding
    from zerorepo.rtl_impl.module_planner.utils.stage5_sources import task_binding_view
    bundle = combinational_bundle()
    bundle.symbols.extend([SymbolBinding(name='used', direction='internal', consumers=['T']),
                           SymbolBinding(name='other', direction='internal', consumers=['U'])])
    selected, _ = task_binding_view(bundle, 'T')
    assert {s['name'] for s in selected} == {'a', 'y', 'used'}
    bundle.refinement_status = 'partial'
    selected, _ = task_binding_view(bundle, 'T')
    assert {s['name'] for s in selected} == {'a', 'y', 'used', 'other'}


def test_transport_retry_usage_counts_actual_attempts_once():
    from agentscope.model import ChatModelBase
    from zerorepo.rtl_impl.debug_agent.model import UsageTrackingModel
    class Fake(ChatModelBase):
        def __init__(self):
            super().__init__('fake', False)
            self.client = SimpleNamespace(_client=SimpleNamespace(event_hooks={}))
        async def __call__(self, *args, **kwargs):
            hooks = self.client._client.event_hooks
            for status in (429, 200):
                request = SimpleNamespace(extensions={})
                for hook in hooks['request']:
                    await hook(request)
                response = SimpleNamespace(request=request, status_code=status)
                for hook in hooks['response']:
                    await hook(response)
            return SimpleNamespace(content=[], usage=SimpleNamespace(input_tokens=11, output_tokens=7, metadata=None))
    model = UsageTrackingModel(Fake())
    model.observe_transport_requests()
    model.observe_transport_requests()  # Idempotent hook registration.
    records = []
    model.request_recorder = records.append
    asyncio.run(model(messages=[{'role': 'user', 'content': 'question'}]))
    assert len(records) == 2 and records[0]['request_id'] == records[1]['request_id']
    assert [r['transport_attempt'] for r in records] == [1, 2]
    assert [r['http_status'] for r in records] == [429, 200]
    assert records[0]['usage'] is None
    assert records[1]['usage'] == {'input_tokens': 11, 'output_tokens': 7, 'cache_read_input_tokens': None, 'reasoning_tokens': None}
    assert model.total_output_tokens == 7


@pytest.mark.parametrize('fails', [False, True])
def test_merge_context_is_built_only_for_actual_fallback_or_contract_repair(tmp_path, monkeypatch, fails):
    from zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent import Stage6MergeAgent
    from zerorepo.rtl_impl.module_planner.schemas.generation_contracts import ContractCheckItem, ContractCheckReport
    from zerorepo.rtl_impl.module_planner.utils.prompt_context import SHARED_INPUT_MARKER, expand_shared_context
    code = 'module toy(input a, output y); assign y=a; endmodule'
    path = tmp_path / 'toy.v'
    path.write_text(code)
    calls, builds = [], []
    client = SimpleNamespace(request_options=lambda **kw: None, complete=lambda **kw: calls.append(kw) or code)
    def check(root, module, text, *, phase, **kw):
        items = [ContractCheckItem(id='R', method='simulation', status='fail', message='Wrong behavior')] if fails and not calls else []
        return ContractCheckReport(module=module, phase=phase, code_fingerprint=fingerprint(text),
            contract_fingerprint='frozen', checker_version='test', items=items)
    monkeypatch.setattr('zerorepo.rtl_impl.module_planner.agents.stage6_merge_agent.check_module', check)
    def context():
        builds.append(True)
        return {'source': repeated_payload(), 'same_source': repeated_payload()}
    agent = Stage6MergeAgent(client, output_root=tmp_path, workspace_root=tmp_path)
    result = agent.check_contracts('toy', path, phase='post_merge', repair_context=context)
    assert not result.failures
    assert len(calls) == len(builds) == int(fails)
    if fails:
        wire, _ = json.JSONDecoder().raw_decode(calls[0]['user_prompt'].split(SHARED_INPUT_MARKER, 1)[1])
        assert expand_shared_context(wire)['SOURCE_CONTEXT'] == context()
        assert 'Return only the full repaired Verilog module' in calls[0]['user_prompt']


def test_internal_stage_requests_are_collected_only_after_owner_commit(tmp_path):
    layout = ArtifactLayout(tmp_path)
    retention = ArtifactRetention(layout)
    retention.initialize('task')
    status = layout.traces('stage6_retrieval') / 'toy/request/status.json'
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({'status': 'completed'}))
    retention.compact({'stage5_codegen'})
    assert status.is_file()
    retention.compact({'stage6_merge'})
    assert not status.exists()


def test_retrieval_retains_assigned_sources_and_uses_metered_existing_output_budget(tmp_path):
    from zerorepo.rtl_impl.retrieval_agent.merge_context_retriever import MergeContextRetriever
    calls, options = [], []
    client = SimpleNamespace(request_options=lambda **kw: options.append(kw),
        complete=lambda **kw: calls.append(kw) or {'module': 'toy', 'selected_spec_refs': []})
    module_spec = {'module': 'toy', 'blocks': [{'block_id': 'S001', 'text': 'Required interface and behavior'}]}
    result = MergeContextRetriever(client, output_root=tmp_path).select_spec_refs(module_name='toy',
        module_spec=module_spec, module_skeleton='module toy(input a, output y); endmodule',
        generated_fragments='assign y=a;', module_plan={'subtasks': [{'id': 'T', 'spec_refs': ['S001']}]})
    assert not result.fallback_used and result.selected_spec_refs == ['S001']
    assert options[0]['stage'] == 'stage6_retrieval'
    assert not options[0].get('retrieval', False)  # Preserve the previously used model output cap.
    assert len(calls) == 1 and 'request_options' in calls[0]
    assert 'Required interface and behavior' not in calls[0]['user_prompt']  # Already assigned, not reselected.


def test_wire_section_metrics_cover_memory_based_stage5_requests(tmp_path):
    from zerorepo.rpg_gen.base.llm_client.request_policy import LLMRequestOptions
    from zerorepo.rtl_impl.module_planner.utils.execution import RequestExecutor
    from zerorepo.rtl_impl.module_planner.utils.prompt_context import shared_input_prompt
    executor = RequestExecutor(tmp_path)
    prompt = shared_input_prompt('Generate code', {'CURRENT_SUBTASK': {'id': 'T'}, 'MODULE_SKELETON': 'module toy; endmodule'})
    executor.execute(lambda **kw: 'result', {'messages': [{'role': 'user', 'content': prompt}]},
        LLMRequestOptions(stage='stage5_codegen', module='toy'))
    records = [json.loads(line) for line in (tmp_path / 'plan/state/request_usage.jsonl').read_text().splitlines()]
    assert len(records) == 1 and records[0]['transport_attempt'] == 1
    sections = records[0]['wire_context_section_chars']
    assert sections['CURRENT_SUBTASK'] > 0 and sections['MODULE_SKELETON'] > 0
    assert records[0]['usage'] is None  # Character metrics never invent provider tokens.


def test_cumulative_subtask_snapshots_store_previous_fragments_once():
    fragments = [f'// STAGE5_SUBTASK_BEGIN T{i}: task\n' + f'assign out{i}=a;\n' * 40 +
                 f'// STAGE5_SUBTASK_END T{i}\n' for i in range(5)]
    value = {'subtasks': [{'source_snapshot': {'previous_snippets': '\n'.join(fragments[:i])}}
                          for i in range(1, 6)], 'literal': {'$artifact_concat': ['original', 'data']}}
    packed = pack_artifact(value)
    assert unpack_artifact(packed) == value
    assert fingerprint(unpack_artifact(packed)) == fingerprint(value)
    assert canonical(packed).count('assign out0=a;') == 40
    assert len(canonical(packed)) < len(canonical(value)) * .6


def test_router_preserves_wave_table_columns_units_and_full_evidence_pages():
    from zerorepo.rtl_impl.repo_react.context import DebugContextRouter
    from zerorepo.rtl_impl.debug_agent.wave_view import summarize_wave
    router = DebugContextRouter.__new__(DebugContextRouter)
    raw = {'status': 'ok', 'rows': [{'t': 0, 'dut.wide': 'x' * 1000}, {'t': 1, 'dut.wide': 'z' * 1000}],
           'timescale': {'magnitude': 1, 'unit': 'ns'}, 'time_unit': 'VCD ticks', 'observation_id': 'observation_id'}
    summary = summarize_wave(raw)
    visible = router._visible_payload_for_investigator('probe_vcd', summary, max_chars=100)
    for key in ('columns', 'rows', 'row_encoding', 'timescale', 'time_unit', 'summary_basis'):
        assert visible[key] == summary[key]
    page = {'status': 'ok', 'content': 'x' * 8000, 'offset': 0, 'next_offset': 8000, 'stale': True}
    assert router._visible_payload_for_investigator('read_debug_evidence', page) == page
    assert router._visible_payload_for_investigator('read_wave_observation', raw) == raw
