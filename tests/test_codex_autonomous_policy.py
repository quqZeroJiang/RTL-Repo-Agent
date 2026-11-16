"""Trusted-case decisions belong to Codex; limits and evidence remain objective."""
import importlib.util
import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from test_codex_debug_mcp import run_descriptor, FakeReviewer, INITIAL_RTL, EDITED_RTL, SECOND_EDIT
from zerorepo.rtl_impl.codex_debug.session import CodexDebugSession


@pytest.fixture
def session(run_descriptor, monkeypatch):
    monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (True, 'lint ok'))
    value = CodexDebugSession(run_descriptor.model_copy(update={'max_validation_trials': 30}),
                              reviewer=FakeReviewer(run_descriptor.debug_workdir))
    yield value
    value.close()


@pytest.mark.parametrize('failure', ['lint', 'timeout', 'missing_verifier', 'exception'])
def test_failed_working_version_can_be_accepted_and_restored(session, monkeypatch, failure):
    if failure == 'lint':
        monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (False, 'syntax error on line 1'))
    elif failure == 'missing_verifier':
        session.reviewer = None
    else:
        class Reviewer:
            def review(self):
                if failure == 'exception':
                    raise RuntimeError('verifier crashed')
                return False, 0, json.dumps({'stdout': '', 'stderr': 'Timeout 300s reached.'})
        session.reviewer = Reviewer()
    session.descriptor.top_rtl.write_text(EDITED_RTL)
    evaluated = session.validate_rtl_changes('evaluate')
    assert evaluated['mismatch_count'] is None
    assert evaluated['verification_status'] == ('fail' if failure == 'lint' else 'unavailable')
    assert not evaluated['metrics_available']
    assert session.get_debug_status()['latest']['mismatch_count'] is None
    # A failed simulation still allows static dependency tracing.
    assert session.trace_signal_cause('top', 'out')['status'] in {'static_only', 'ok'}
    accepted = session.validate_rtl_changes('accept', evaluated['candidate_id'])
    assert accepted['status'] == 'accepted' and accepted['mismatch_count'] is None
    session.close()
    restored = CodexDebugSession(session.descriptor, reviewer=FakeReviewer(session.debug_workdir))
    try:
        status = restored.get_debug_status()
        assert status['latest']['verification_status'] == accepted['verification_status']
        assert status['latest']['mismatch_count'] is None and not status['latest']['is_pass']
        assert restored.descriptor.top_rtl.read_text() == EDITED_RTL
        assert not (restored.debug_workdir / 'wave.vcd').exists()
        assert 'syntax error' in restored.state.last_sim_output if failure == 'lint' else restored.state.last_sim_output
        monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (True, 'fixed syntax'))
        restored.descriptor.top_rtl.write_text(SECOND_EDIT)
        following = restored.validate_rtl_changes('evaluate')
        assert following['metrics_available'] is True
        assert following['before']['mismatch_count'] is None
        restored.validate_rtl_changes('rollback', following['candidate_id'])
        assert restored.descriptor.top_rtl.read_text() == EDITED_RTL
        assert restored.get_debug_status()['latest']['mismatch_count'] is None
    finally:
        restored.close()


def test_metrics_never_decide_acceptance(session):
    session.reviewer = FakeReviewer(session.debug_workdir, [(False, 999,
        'Hint: Output out has 999 mismatches. First at time 1\nSummary:\n system_verify: FAIL\n')])
    for ordinal in range(4):
        session.descriptor.top_rtl.write_text(EDITED_RTL + f'// patch {ordinal}\n')
        result = session.validate_rtl_changes('evaluate')
        assert result['mismatch_count'] == 999
        assert session.validate_rtl_changes('accept', result['candidate_id'])['status'] == 'accepted'
    assert session.validation_trials == 4


def test_same_candidate_cache_and_failed_budget_count(session, monkeypatch):
    monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (False, 'syntax failure'))
    session.descriptor.top_rtl.write_text(EDITED_RTL)
    first = session.validate_rtl_changes('evaluate')
    cached = session.validate_rtl_changes('evaluate')
    assert cached['cached'] and first['candidate_id'] == cached['candidate_id']
    assert session.validation_trials == 1
    session.descriptor.top_rtl.write_text(SECOND_EDIT)
    session.validate_rtl_changes('evaluate')
    assert session.validation_trials == 2
    session.descriptor.top_rtl.write_text(INITIAL_RTL)
    assert session.validate_rtl_changes('evaluate')['status'] == 'no_changes'
    assert session.validation_trials == 2
    assert session.get_debug_status()['latest']['metrics_available']


def test_thirtieth_can_be_accepted_and_resume_never_extends_budget(run_descriptor, monkeypatch):
    monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (True, 'ok'))
    descriptor = run_descriptor.model_copy(update={'max_validation_trials': 50})
    current = CodexDebugSession(descriptor, reviewer=FakeReviewer(descriptor.debug_workdir))
    try:
        assert current.descriptor.max_validation_trials == 30
        current.validation_trials = 29
        current.descriptor.top_rtl.write_text(EDITED_RTL)
        result = current.validate_rtl_changes('evaluate')
        assert current.validation_trials == 30
        assert current.validate_rtl_changes('evaluate')['cached']
        assert current.validate_rtl_changes('accept', result['candidate_id'])['status'] == 'accepted'
    finally:
        current.close()
    resumed = CodexDebugSession(descriptor.model_copy(update={'max_validation_trials': 100}), reviewer=current.reviewer)
    try:
        assert resumed.descriptor.max_validation_trials == 30
        resumed.descriptor.top_rtl.write_text(SECOND_EDIT)
        assert resumed.validate_rtl_changes('evaluate')['status'] == 'validation_budget_exhausted'
        resumed.validate_rtl_changes('rollback')
        assert resumed.validation_trials == 30
    finally:
        resumed.close()


def test_old_overspent_session_is_preserved_without_reset(session):
    session.close()
    path = session.session_state_path
    saved = json.loads(path.read_text())
    saved.pop('max_validation_trials', None)
    saved.pop('accepted_verification', None)
    saved['counters']['validation_trials'] = 44
    path.write_text(json.dumps(saved))
    restored = CodexDebugSession(session.descriptor.model_copy(update={'max_validation_trials': 74}), reviewer=session.reviewer)
    try:
        status = restored.get_debug_status()
        assert restored.validation_trials == 44
        assert status['budgets']['max_validation_trials'] == 30
        assert status['budgets']['remaining_validation_trials'] == 0
        restored.descriptor.top_rtl.write_text(EDITED_RTL)
        assert restored.validate_rtl_changes('evaluate')['status'] == 'validation_budget_exhausted'
    finally:
        restored.close()


def test_custom_backend_still_rejects_lint_failed_accept(run_descriptor, monkeypatch):
    class CustomReviewer(FakeReviewer):
        def verification_context(self): return nullcontext()
        def for_candidate(self, root, output): return self
    descriptor = run_descriptor.model_copy(update={'verification_backend': 'custom_hdl'})
    monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (False, 'invalid'))
    value = CodexDebugSession(descriptor, reviewer=CustomReviewer(descriptor.debug_workdir))
    try:
        descriptor.top_rtl.write_text(EDITED_RTL)
        evaluated = value.validate_rtl_changes('evaluate')
        assert value.validate_rtl_changes('accept', evaluated['candidate_id'])['status'] == 'candidate_not_acceptable'
    finally:
        value.close()


def test_custom_unchanged_candidate_still_consumes_existing_budget(run_descriptor, monkeypatch):
    class CustomReviewer(FakeReviewer):
        last_report = {'execution_status': 'completed', 'scope': 'functional', 'simulation_completed': True}
        def verification_context(self): return nullcontext()
        def for_candidate(self, root, output): return self
    descriptor = run_descriptor.model_copy(update={'verification_backend': 'custom_hdl'})
    monkeypatch.setattr('zerorepo.rtl_impl.codex_debug.session.check_syntax', lambda *a, **k: (True, 'ok'))
    value = CodexDebugSession(descriptor, reviewer=CustomReviewer(descriptor.debug_workdir))
    try:
        descriptor.top_rtl.write_text(EDITED_RTL)
        value.validate_rtl_changes('evaluate'); value.validate_rtl_changes('evaluate')
        assert value.validation_trials == 2
    finally:
        value.close()


def test_accept_requires_spec_and_candidate_consistency(session):
    session.descriptor.top_rtl.write_text(EDITED_RTL)
    candidate = session.validate_rtl_changes('evaluate')
    session.descriptor.top_rtl.write_text(SECOND_EDIT)
    assert session.validate_rtl_changes('accept', candidate['candidate_id'])['status'] == 'stale_candidate'
    session.descriptor.top_rtl.write_text(EDITED_RTL)
    spec = session.spec_root / 'spec.md'
    before = spec.read_text(); spec.write_text('changed requirements')
    assert session.validate_rtl_changes('accept', candidate['candidate_id'])['status'] == 'security_violation'
    spec.write_text(before)


def test_real_lint_failure_can_be_kept_then_repaired(run_descriptor):
    import shutil
    if not shutil.which('verilator'):
        pytest.skip('Verilator unavailable')
    value = CodexDebugSession(run_descriptor, reviewer=FakeReviewer(run_descriptor.debug_workdir))
    broken = 'module top(input clk, output out); assign out = ; endmodule\n'
    try:
        run_descriptor.top_rtl.write_text(broken)
        failed = value.validate_rtl_changes('evaluate')
        assert failed['lint_pass'] is False and failed['mismatch_count'] is None
        assert value.validate_rtl_changes('accept', failed['candidate_id'])['status'] == 'accepted'
        run_descriptor.top_rtl.write_text(EDITED_RTL)
        fixed = value.validate_rtl_changes('evaluate')
        assert fixed['lint_pass'] is True and fixed['metrics_available']
        assert value.validate_rtl_changes('accept', fixed['candidate_id'])['status'] == 'accepted'
    finally:
        value.close()


def test_semantics_uses_active_focus_but_respects_explicit_selection(run_descriptor):
    from test_repo_react_semantic_trace_tools import _write_sidecars
    planning = run_descriptor.private_root / 'planning'
    planning.mkdir(); _write_sidecars(planning)
    run_descriptor.top_rtl.write_text('module top(input a, output y); assign y = a; endmodule')
    descriptor = run_descriptor.model_copy(update={'planning_output_root': planning})
    value = CodexDebugSession(descriptor, reviewer=FakeReviewer(descriptor.debug_workdir))
    try:
        brief = value.read_module_semantics('top')
        assert brief['focus_applied']['source'] == 'module_summary'
        value.trace_signal_cause('top', 'y', 10)
        focused = value.read_module_semantics('top')
        assert focused['focus_applied']['source'] == 'investigation'
        assert 'y' in focused['focus_applied']['signals']
        explicit = value.read_module_semantics('top', focus_signals=['status'])
        assert explicit['focus_applied']['source'] == 'explicit'
        assert explicit['focus_applied']['signals'] == ['status']
        assert set(p.name for p in descriptor.task_root.iterdir()) == {'spec', 'merged'}
        assert str(planning) not in json.dumps(focused)
    finally:
        value.close()


def test_statistics_uses_episode_logs_once_and_counts_native_separately(tmp_path):
    spec = importlib.util.spec_from_file_location('diagnosis_stats', Path(__file__).resolve().parents[1] / 'scripts/analyze_rtl_investigation.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    def completed(kind, **fields):
        return json.dumps({'type': 'item.completed', 'item': {'type': kind, **fields}}) + '\n'
    event = completed('mcp_tool_call', tool='probe_vcd')
    (tmp_path / 'codex_trace_episode_001.jsonl').write_text(event + completed('file_change'))
    (tmp_path / 'codex_trace_episode_002.jsonl').write_text(event + completed('command_execution'))
    (tmp_path / 'codex_events.jsonl').write_text(event * 2)
    result = module.analyze(tmp_path)
    assert result['tool_calls'] == {'probe_vcd': 2}
    assert result['native_events'] == {'file_change': 1, 'command_execution': 1}
    for p in tmp_path.glob('codex_trace_episode_*.jsonl'): p.unlink()
    assert module.analyze(tmp_path)['tool_calls'] == {'probe_vcd': 2}
