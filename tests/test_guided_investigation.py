"""Graph-guided diagnostics are useful and revision-bound, never patch gates."""
import json
from pathlib import Path

import pytest

from test_codex_debug_mcp import run_descriptor, FakeReviewer, EDITED_RTL
from zerorepo.rtl_impl.codex_debug.session import CodexDebugSession
from zerorepo.rtl_impl.debug_agent.trace_report import _extract_topmodule_ports, build_first_divergence_report


def waveform():
    header = ('$timescale 1ns $end\n$scope module tb $end\n'
              '$var wire 1 ! clk $end\n$var wire 1 " out_dut $end\n'
              '$var wire 1 # out_ref $end\n$upscope $end\n$enddefinitions $end\n')
    return header + ''.join(f'#{t}\n{t % 2}!\n0"\n{int(t >= 10)}#\n' for t in range(40))


@pytest.fixture
def guided(run_descriptor, monkeypatch):
    wave = run_descriptor.private_root.parent / 'initial_wave.vcd'
    wave.write_text(waveform())
    descriptor = run_descriptor.model_copy(update={'diagnosis_policy': 'kg_guided', 'initial_wave_path': wave})
    monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (True, 'ok'))
    session = CodexDebugSession(descriptor, reviewer=FakeReviewer(descriptor.debug_workdir))
    yield session
    session.close()


@pytest.mark.parametrize('source,expected', [
    ("module t(input a,b, output reg [127:0] text_out = 128'd0, output done); endmodule", ['text_out', 'done']),
    ('module t(a,b,y,z); input a,b; output y,z; endmodule', ['y', 'z']),
    ('module t #(parameter W=8)(input a, output [W-1:0] y,z); endmodule', ['y', 'z']),
])
def test_shared_ast_port_declarations(source, expected):
    assert _extract_topmodule_ports(source)['outputs'] == expected


def test_logged_unmapped_failure_is_not_replaced_by_another_output(tmp_path):
    VCDVCD = pytest.importorskip('vcdvcd').VCDVCD
    rtl = tmp_path / 'top.v'
    rtl.write_text('module top(output out); assign out=0; endmodule')
    wave = tmp_path / 'wave.vcd'; wave.write_text(waveform())
    result = build_first_divergence_report(rtl_path=rtl, output_dir=tmp_path,
        vcd=VCDVCD(str(wave)), sim_log_json=json.dumps({'stdout': 'Hint: Output missing has 1 mismatches. First at time 20', 'stderr': ''}))
    assert result['status'] == 'failure_signal_unmapped'
    assert result['unmapped_fail_outputs'][0]['sig'] == 'missing'
    assert result['authoritative_fail_time'] == 20


def test_failure_vcd_pair_does_not_hide_missing_output_port(tmp_path):
    VCDVCD = pytest.importorskip('vcdvcd').VCDVCD
    rtl = tmp_path / 'top.v'
    rtl.write_text('module top(output another); assign another=0; endmodule')
    wave = tmp_path / 'wave.vcd'; wave.write_text(waveform())
    result = build_first_divergence_report(rtl_path=rtl, output_dir=tmp_path,
        vcd=VCDVCD(str(wave)), sim_log_json=json.dumps({'stdout': 'Hint: Output out has 1 mismatches. First at time 20', 'stderr': ''}))
    assert result['status'] == 'failure_signal_unmapped'
    assert result['unmapped_fail_outputs'][0]['mapping_issue'] == 'not_output_port'


def test_automatic_seed_and_frontier_continuation(guided):
    status = guided.get_debug_status()
    identifier = status['investigation']['investigation_id']
    assert identifier.startswith('investigation_')
    data = guided.get_signal_investigation(identifier)
    assert data['totals']['nodes'] > 0
    assert data['progress']['automatic_trace_calls'] == 1
    for _ in range(3):
        assert guided.get_debug_status()['investigation']['investigation_id'] == identifier
    traced = guided.trace_signal_cause('top', 'out', 10, investigation_id=identifier)
    assert traced['investigation_id'] == identifier
    data = guided.get_signal_investigation(identifier)
    assert data['progress']['automatic_trace_calls'] == 1
    assert data['progress']['agent_trace_calls'] == 1


def test_probe_summary_full_cache_and_no_hard_limit(guided):
    pytest.importorskip('vcdvcd')
    summary = guided.probe_vcd(['tb.clk'], time_range=[0, 39], max_rows=80)
    assert summary['status'] == 'ok'
    assert len(summary['rows']) == 12
    assert summary['summary_basis']['returned_row_count'] == 40
    assert summary['summary_basis']['scope'] == 'returned_rows'
    assert summary['signal_summary']['tb.clk']['observed_changes'] == 39
    for _ in range(3):
        duplicate = guided.probe_vcd(['tb.clk'], time_range=[0, 39], max_rows=80)
        assert duplicate['cache_hit'] is True
        assert duplicate['observation_id'] == summary['observation_id']
    assert 'guidance' in duplicate
    full = guided.probe_vcd(['tb.clk'], time_range=[0, 39], max_rows=80, detail='full')
    assert len(full['rows']) == 40
    assert full['observation_id'] == summary['observation_id']
    assert full['cache_hit'] is True


def test_optional_hypothesis_links_and_invalid_ids_do_not_block_probe(guided):
    pytest.importorskip('vcdvcd')
    identifier = guided.get_debug_status()['investigation']['investigation_id']
    node = guided.get_signal_investigation(identifier)['nodes'][0]['node_id']
    hypothesis = guided.record_debug_hypothesis(identifier, 'The output is stuck at zero', [node], 'Output remains zero after edge')
    hid = hypothesis['hypothesis']['hypothesis_id']
    observed = guided.probe_vcd(['tb.out_dut'], time=20, investigation_id=identifier, hypothesis_id=hid, purpose='Check stuck output')
    assert observed['hypothesis_linked'] is True
    update = guided.record_debug_hypothesis(identifier, assessment='supported', hypothesis_id=hid, observation_ids=[observed['observation_id']])
    assert update['hypothesis']['assessment_source'] == 'agent_interpretation'
    data = guided.get_signal_investigation(identifier)
    assert data['totals']['agent_hypotheses'] == 1
    assert data['observations'][0]['observation_id'] == observed['observation_id']
    for _ in range(4):
        invalid = guided.probe_vcd(['tb.out_dut'], time=20, investigation_id='../../secret', hypothesis_id=hid)
        assert invalid['status'] == 'ok'
        assert invalid['hypothesis_linked'] is False
        assert invalid['association_warnings']
    guided.record_debug_hypothesis(identifier, hypothesis_id=hid, assessment='inconclusive')
    result = guided.probe_vcd(['tb.out_dut'], time=20)
    assert 'guidance' not in result


def test_no_hypothesis_or_manual_trace_required_for_candidate(guided):
    baseline = guided.get_debug_status()['investigation']['investigation_id']
    guided.merged_root.joinpath('top.v').write_text(EDITED_RTL)
    result = guided.validate_rtl_changes('evaluate')
    assert result['status'] == 'evaluated'
    candidate = result['investigation']['investigation_id']
    assert candidate and candidate != baseline
    assert guided.get_signal_investigation(baseline)['stale'] is True
    guided.validate_rtl_changes('rollback', result['candidate_id'])
    assert guided.get_debug_status()['investigation']['investigation_id'] == baseline
    assert guided.get_signal_investigation(baseline)['stale'] is False
    assert guided.get_signal_investigation(candidate)['stale'] is True


def test_stale_probe_association_does_not_poison_current_revision(guided):
    baseline = guided.get_debug_status()['investigation']['investigation_id']
    before = guided.get_signal_investigation(baseline)['totals']['observation_ids']
    guided.merged_root.joinpath('top.v').write_text(EDITED_RTL)
    result = guided.validate_rtl_changes('evaluate')
    current = result['investigation']['investigation_id']
    observed = guided.probe_vcd(['tb.clk'], time=10, investigation_id=baseline)
    assert observed['status'] in {'ok', 'missing_vcd'}
    assert observed['association_warnings']
    assert guided.get_signal_investigation(baseline)['totals']['observation_ids'] == before
    assert guided.get_signal_investigation(current)['totals']['observation_ids'] == 0


def test_status_contains_no_private_storage_paths(guided):
    value = json.dumps(guided.get_debug_status())
    assert str(guided.private_root) not in value
    assert 'investigation_state' not in value


def test_policy_defaults_and_override(monkeypatch):
    from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
    monkeypatch.delenv('ZEROREPO_DIAGNOSIS_POLICY', raising=False)
    assert RtlDebugConfig.from_mapping({}).diagnosis_policy == 'free'
    assert RtlDebugConfig.from_mapping({'diagnosis_policy': 'kg_guided'}).diagnosis_policy == 'kg_guided'
    with pytest.raises(ValueError, match='diagnosis_policy'):
        RtlDebugConfig.from_mapping({'diagnosis_policy': 'mandatory'})
    monkeypatch.setenv('ZEROREPO_DIAGNOSIS_POLICY', 'free')
    assert RtlDebugConfig.from_mapping({'diagnosis_policy': 'kg_guided'}).diagnosis_policy == 'free'


def test_recorded_statistics_separate_automatic_and_agent_activity(guided):
    import importlib.util
    path = Path(__file__).resolve().parents[1] / 'scripts/analyze_rtl_investigation.py'
    spec = importlib.util.spec_from_file_location('investigation_analysis', path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    identifier = guided.get_debug_status()['investigation']['investigation_id']
    guided.trace_signal_cause('top', 'out', 10, investigation_id=identifier)
    for _ in range(2):
        guided.probe_vcd(['tb.out_dut'], time=20)
    result = module.analyze(guided.private_root, 'top.v:1')
    assert result['automatic_trace_calls'] == 1
    assert result['agent_trace_calls'] == 1
    assert result['probe_calls'] == 2
    assert result['cached_probes'] == 1
    assert result['hypothesis_linked_probes'] == 0
    assert result['probe_payload_characters'] > 0
    assert result['localization']['candidate_hit'] is True
    assert result['localization']['hits'][0]['module'] == 'top'


def test_observations_and_hypotheses_survive_same_baseline_restart(guided):
    identifier = guided.get_debug_status()['investigation']['investigation_id']
    hypothesis = guided.record_debug_hypothesis(identifier, 'Output remains zero')['hypothesis']
    kwargs = dict(investigation_id=identifier, hypothesis_id=hypothesis['hypothesis_id'], purpose='Check output')
    first = guided.probe_vcd(['tb.out_dut'], time=20, **kwargs)
    guided.close()
    restored = CodexDebugSession(guided.descriptor, reviewer=guided.reviewer)
    try:
        data = restored.get_signal_investigation(identifier)
        assert len(data['observations']) == 1
        assert data['agent_hypotheses'][0]['hypothesis_id'] == hypothesis['hypothesis_id']
        second = restored.probe_vcd(['tb.out_dut'], time=20, **kwargs)
        assert second['cache_hit'] is True
        assert second['observation_id'] == first['observation_id']
    finally:
        restored.close()


def test_baseline_rerun_seeds_new_failure_and_reuses_it(guided):
    original = guided.get_debug_status()['investigation']['investigation_id']
    checked = guided.run_check('top_sim')
    identifier = checked['investigation']['investigation_id']
    assert identifier and identifier != original
    assert checked['investigation']['failure_outputs'][0]['time'] == 20
    assert guided.get_debug_status()['investigation']['investigation_id'] == identifier
    assert guided.get_signal_investigation(original)['stale'] is True


def test_comparison_dry_run_does_not_create_an_experiment(run_descriptor, monkeypatch, capsys):
    import importlib.util
    import shutil
    import sys
    path = Path(__file__).resolve().parents[1] / 'scripts/compare_rtl_diagnosis.py'
    spec = importlib.util.spec_from_file_location('diagnosis_comparison', path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    source = run_descriptor.private_root / 'launcher_baseline/merged'
    shutil.copytree(run_descriptor.merged_root, source)
    descriptor = run_descriptor.private_root / 'run_descriptor.json'
    descriptor.write_text(run_descriptor.model_dump_json())
    output = run_descriptor.private_root.parent / 'experiment'
    monkeypatch.setattr(sys, 'argv', [str(path), '--descriptor', str(descriptor), '--output-root', str(output)])
    module.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan['policies'] == ['free', 'kg_guided']
    assert plan['model_calls_enabled'] is False
    assert not output.exists()


def test_legacy_guided_calls_are_not_forced_into_edits(tmp_path):
    from test_repo_react_trace_gate import _make_runner
    runner, tools = _make_runner(tmp_path)
    tools.state.input.diagnosis_policy = 'kg_guided'
    runner._readonly_calls_since_action = 100
    assert runner._readonly_budget_exceeded_response('probe_vcd') is None
    runner._initial_trace_completed = False
    runner._required_initial_trace_call = {'signal_name': 'out'}
    assert runner._initial_trace_gate_response('probe_vcd') is None


def test_accept_and_restart_use_new_baseline_identity(guided):
    guided.merged_root.joinpath('top.v').write_text(EDITED_RTL)
    evaluated = guided.validate_rtl_changes('evaluate')
    candidate = evaluated['investigation']['investigation_id']
    accepted = guided.validate_rtl_changes('accept', evaluated['candidate_id'])
    assert accepted['status'] == 'accepted' and not accepted['is_pass']
    baseline = accepted['investigation']['investigation_id']
    assert baseline != candidate
    assert guided.get_signal_investigation(candidate)['stale'] is True
    guided.close()
    restored = CodexDebugSession(guided.descriptor, reviewer=guided.reviewer)
    try:
        status = restored.get_debug_status()
        assert status['investigation']['investigation_id'] == baseline
        assert status['budgets']['validation_trials'] == 1
    finally:
        restored.close()


def test_timeout_only_degrades_diagnostics_not_existing_acceptance(guided):
    class TimeoutReviewer:
        def review(self):
            return False, 0, json.dumps({'stdout': '', 'stderr': 'Timeout 300s reached.'})
    guided.reviewer = TimeoutReviewer()
    guided.merged_root.joinpath('top.v').write_text(EDITED_RTL)
    result = guided.validate_rtl_changes('evaluate')
    assert result['status'] == 'evaluated'
    assert result['sim_completed'] is False
    assert result['mismatch_count'] is None
    assert result['verification_status'] == 'unavailable'
    assert guided.state.dynamic_evidence_available is False
    assert result['investigation']['method_status'] == 'degraded'
    data = guided.get_signal_investigation(result['investigation']['investigation_id'])
    assert data['failure_source'] == 'parent_failure_hint'
    assert all(n.get('observed_value') is None for n in data['nodes'])
    assert not (guided.debug_workdir / 'wave.vcd').exists()
    assert guided.validate_rtl_changes('accept', result['candidate_id'])['status'] == 'accepted'


def test_old_session_migration_does_not_reset_counters(run_descriptor):
    session = CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))
    session.get_debug_status(); session.close()
    upgraded = CodexDebugSession(run_descriptor.model_copy(update={'diagnosis_policy': 'kg_guided'}), reviewer=session.reviewer)
    try:
        status = upgraded.get_debug_status()
        assert status['investigation']['investigation_id']
        assert status['budgets']['readonly_calls'] == 2
    finally:
        upgraded.close()


def test_free_mode_probe_auto_summarizes_and_full_preserves_rows(guided):
    pytest.importorskip('vcdvcd')
    guided.state.input.diagnosis_policy = 'free'
    result = guided.probe_vcd(['tb.clk'], time_range=[0, 39])
    assert len(result['rows']) == 12
    assert result['row_encoding'] == 'columns'
    assert result['summary_basis']['returned_row_count'] == 40
    full = guided.probe_vcd(['tb.clk'], time_range=[0, 39], detail='full')
    assert len(full['rows']) == 40


def test_guided_three_level_path_contains_known_fault(run_descriptor):
    root = run_descriptor.merged_root
    (root / 'top.v').write_text('module top(input clk, output out); middle u_mid(out); endmodule')
    (root / 'middle.v').write_text('module middle(output out); leaf u_bad(out); endmodule')
    (root / 'leaf.v').write_text("module leaf(output out); wire faulty; assign out = faulty; assign faulty = 1'b0; endmodule")
    descriptor = run_descriptor.model_copy(update={'diagnosis_policy': 'kg_guided'})
    session = CodexDebugSession(descriptor, reviewer=FakeReviewer(descriptor.debug_workdir))
    try:
        identifier = session.get_debug_status()['investigation']['investigation_id']
        first = session.get_signal_investigation(identifier)
        target = next(n for n in first['frontier'] if n['module'] == 'leaf')
        traced = session.trace_signal_cause('leaf', target['signal'], target['time'], hierarchy_path='u_mid.u_bad', investigation_id=identifier)
        assert any(c['code_ref']['module_name'] == 'leaf' for c in traced['driver_candidates'])
        assert any(n['hierarchy_path'] == 'u_mid.u_bad' for n in session.get_signal_investigation(identifier)['nodes'])
    finally:
        session.close()


def test_wave_observation_pages_are_complete_and_revision_bound(guided):
    pytest.importorskip('vcdvcd')
    summary = guided.probe_vcd(['tb.clk'], time_range=[0, 39])
    identifier = summary['observation_id']
    pages, offset = [], 0
    while True:
        page = guided.read_wave_observation(identifier, offset, 7)
        assert page['status'] == 'ok'
        pages.extend(page['rows'])
        if page['next_offset'] is None:
            break
        offset = page['next_offset']
    full = guided.probe_vcd(['tb.clk'], time_range=[0, 39], detail='full')
    assert pages == full['rows']
    assert full['timescale'] and full['time_unit'].startswith('VCD ticks')
    guided.state.evidence_revision = {**guided.state.evidence_revision, 'candidate_id': 'new-revision'}
    # Exercise the shared primitive directly: Session intentionally synchronizes
    # its own revision before every public tool call.
    assert guided.tools.read_wave_observation(identifier)['status'] == 'observation_unavailable_for_revision'
