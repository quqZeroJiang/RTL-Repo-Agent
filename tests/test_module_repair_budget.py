"""Budget boundaries, locking, restart and immutable final candidate selection."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time

import pytest

from zerorepo.experiments.common import atomic_json, read_json, tree_fingerprint
from zerorepo.experiments import repair_budget as budget


def source(root, version):
    root.mkdir(exist_ok=True)
    (root / "dut.v").write_text(f"module dut; endmodule // version {version}\n")
    return root


def verifier(calls):
    def run(rtl, output):
        calls.append((rtl / "dut.v").read_text())
        result = {"status": "fail", "passed": False, "failure_kind": "function",
                  "source_fingerprint": tree_fingerprint(rtl)}
        atomic_json(output / "evaluation.json", result)
        return result
    return run


def test_exactly_fifteen_revisions_and_immutable_final_snapshot(tmp_path):
    directory = tmp_path / "budget"
    budget.initialize(directory)
    calls = []
    rtl = tmp_path / "rtl"
    for i in range(16):
        result = budget.verify_submission(directory, source(rtl, i), tmp_path / f"check{i}", verifier(calls))
        assert result["candidate_index"] == i and result["repair_rounds_used"] == i
    assert budget.stop_required(directory)
    # A later repair cannot replace the last permitted RTL, even for final verification.
    source(rtl, 16)
    rejected = budget.verify_submission(directory, rtl, tmp_path / "rejected", verifier(calls))
    assert rejected["status"] == "repair_budget_exhausted" and len(calls) == 16
    final = budget.freeze_final(directory, rtl)
    assert "version 15" in (final / "dut.v").read_text()
    assert budget.summary(directory)["repair_rounds_used"] == 15
    output = tmp_path / "independent_final"
    output.mkdir()
    verifier(calls)(final, output)
    budget.record_final(directory, output)
    assert len(calls) == 17 and budget.summary(directory)["candidate_submissions"] == 16


def test_unchanged_rechecks_are_cached_but_reverting_consumes_a_revision(tmp_path):
    directory = tmp_path / "budget"
    budget.initialize(directory, limit=2)
    calls = []
    rtl = source(tmp_path / "rtl", 0)
    budget.verify_submission(directory, rtl, tmp_path / "first", verifier(calls))
    (rtl / "agent_notes.txt").write_text("not RTL")
    repeated = budget.verify_submission(directory, rtl, tmp_path / "repeat", verifier(calls))
    assert repeated["cached"] and len(calls) == 1
    assert budget.summary(directory)["repair_rounds_used"] == 0
    budget.verify_submission(directory, source(rtl, 1), tmp_path / "second", verifier(calls))
    budget.verify_submission(directory, source(rtl, 0), tmp_path / "revert", verifier(calls))
    assert budget.summary(directory)["repair_rounds_used"] == 2
    assert len(calls) == 3


def test_interrupted_validation_rechecks_same_snapshot_without_consuming_a_revision(tmp_path):
    directory = tmp_path / "budget"
    budget.initialize(directory)
    rtl = source(tmp_path / "rtl", 0)
    interrupted = lambda *_: {"status": "tool_error", "passed": False, "failure_kind": "verification_interrupted"}
    budget.verify_submission(directory, rtl, tmp_path / "interrupted", interrupted)
    calls = []
    result = budget.verify_submission(directory, rtl, tmp_path / "resumed", verifier(calls))
    assert result["status"] == "fail" and not result["cached"]
    assert len(calls) == 1 and result["candidate_index"] == 0
    assert budget.summary(directory)["repair_rounds_used"] == 0


def test_concurrent_submissions_cannot_exceed_the_cap(tmp_path):
    directory = tmp_path / "budget"
    budget.initialize(directory, limit=1)
    calls = []
    def submit(i):
        def slow_verifier(rtl, output):
            time.sleep(.03)
            return verifier(calls)(rtl, output)
        return budget.verify_submission(directory, source(tmp_path / f"rtl{i}", i),
                                        tmp_path / f"check{i}", slow_verifier)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(4)))
    assert len(calls) == 2
    assert sum(r["status"] == "repair_budget_exhausted" for r in results) == 2
    assert budget.summary(directory)["candidate_submissions"] == 2


def test_budget_persists_across_process_restart_and_resume_does_not_reset(tmp_path):
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    directory = tmp_path / "budget"
    budget.initialize(directory, limit=1)
    calls = []
    for i in range(2):
        budget.verify_submission(directory, source(tmp_path / "rtl", i), tmp_path / f"check{i}", verifier(calls))
    atomic_json(attempt / "experiment.json", {"repair_budget_dir": str(directory)})
    before = tree_fingerprint(directory)
    resumed = tmp_path / "resumed_budget"
    budget.initialize(resumed, resume_from=attempt)
    assert budget.stop_required(resumed)
    assert budget.summary(resumed)["repair_rounds_used"] == 1
    assert tree_fingerprint(directory) == before
    assert budget.freeze_final(resumed, tmp_path / "missing_source").is_dir()
    assert budget.verify_submission(resumed, source(tmp_path / "rtl", 2), tmp_path / "denied",
                                    verifier(calls))["status"] == "repair_budget_exhausted"
    assert len(calls) == 2
    fresh = tmp_path / "retry_budget"
    budget.initialize(fresh)
    assert budget.summary(fresh)["candidate_submissions"] == 0


def test_unsubmitted_final_version_consumes_a_slot_but_final_recheck_does_not(tmp_path):
    directory = tmp_path / "budget"
    budget.initialize(directory, limit=1)
    calls = []
    rtl = source(tmp_path / "rtl", 0)
    budget.verify_submission(directory, rtl, tmp_path / "initial", verifier(calls))
    source(rtl, 1)
    final = budget.freeze_final(directory, rtl)
    assert "version 1" in (final / "dut.v").read_text()
    assert budget.summary(directory)["repair_rounds_used"] == 1
    assert budget.freeze_final(directory, source(rtl, 2)) == final


def test_legacy_resume_cannot_silently_reset_existing_submission_history(tmp_path):
    attempt = tmp_path / "attempt"
    (attempt / "verification/history").mkdir(parents=True)
    (attempt / "verification/history/calls.jsonl").write_text('{"status":"fail"}\n')
    with pytest.raises(ValueError, match="no recoverable hard budget"):
        budget.initialize(tmp_path / "budget", resume_from=attempt)


def test_legacy_resume_without_submissions_publishes_to_new_history(tmp_path):
    attempt = tmp_path / "old_attempt"
    attempt.mkdir()
    directory, history = tmp_path / "budget", tmp_path / "new_history"
    budget.initialize(directory, resume_from=attempt, history=history)
    budget.verify_submission(directory, source(tmp_path / "rtl", 0), tmp_path / "check", verifier([]))
    assert len((history / "calls.jsonl").read_text().splitlines()) == 1
    assert not (attempt / "verification").exists()


def test_last_validation_and_history_finish_before_worker_stop(tmp_path):
    directory = tmp_path / "budget"
    history = tmp_path / "history"
    budget.initialize(directory, limit=0, history=history)
    entered, release = threading.Event(), threading.Event()
    def slow(rtl, output):
        entered.set()
        assert release.wait(5)
        return verifier([])(rtl, output)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(budget.verify_submission, directory, source(tmp_path / "rtl", 0),
                             tmp_path / "check", slow)
        assert entered.wait(5)
        assert not budget.stop_required(directory)
        release.set()
        future.result(timeout=5)
    assert budget.stop_required(directory)
    assert len((history / "calls.jsonl").read_text().splitlines()) == 1


def test_sandbox_client_uses_worker_queue_and_cannot_select_another_output(tmp_path):
    from zerorepo.experiments.verification_service import ModuleVerificationService, request_verify
    attempt = tmp_path / "attempt"
    history = attempt / "verification/history"
    history.mkdir(parents=True)
    queue = attempt / "verification/requests"
    directory = tmp_path / "private_budget"
    budget.initialize(directory, limit=1, history=history)
    descriptor = {"repair_budget_dir": str(directory), "verification_queue": str(queue)}
    atomic_json(directory / "descriptor.json", descriptor)
    state = {"directory": str(attempt), "repair_budget_dir": str(directory),
             "task_descriptor": str(directory / "descriptor.json")}
    calls = []
    service = ModuleVerificationService(state)
    service._verify = verifier(calls)
    service.start()
    try:
        for i in range(3):
            result = request_verify(descriptor, source(tmp_path / "rtl", i), history / f"check{i}")
            assert result["status"] == ("fail" if i < 2 else "repair_budget_exhausted")
        assert len(calls) == 2
        assert len((history / "calls.jsonl").read_text().splitlines()) == 3
        # An untrusted request may not make the worker write outside this attempt's history.
        outside = tmp_path / "outside"
        atomic_json(queue / "bad.json", {"source": str(outside / "submitted_rtl"), "output": str(outside)})
        deadline = time.monotonic() + 5
        while not (queue / "bad.done").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert read_json(queue / "bad.done")["status"] == "tool_error"
        assert not outside.exists()
    finally:
        service.close()


@pytest.mark.parametrize('flow', ['repo', 'module', 'native'])
def test_environment_error_stops_every_module_adapter_without_spending_revision(tmp_path, flow):
    from zerorepo.experiments.verification_service import ModuleVerificationService, request_verify
    attempt = tmp_path / 'attempt'
    history = attempt / 'verification/history';history.mkdir(parents=True)
    queue = attempt / 'verification/requests'
    directory = tmp_path / 'private_budget'
    budget.initialize(directory, limit=15, history=history)
    descriptor = {'repair_budget_dir': str(directory), 'verification_queue': str(queue)}
    atomic_json(directory / 'descriptor.json', descriptor)
    state = {'directory': str(attempt), 'repair_budget_dir': str(directory), 'task_level': 'module',
             'rtl_flow': flow, 'task_descriptor': str(directory / 'descriptor.json')}
    service = ModuleVerificationService(state)
    service._verify = lambda *args: {'status': 'tool_error', 'passed': False,
                                    'failure_kind': 'compile_timeout', 'message': 'compiler unavailable'}
    service.start()
    try:
        result = request_verify(descriptor, source(tmp_path / 'rtl', 0), history / 'check')
        assert result['status'] == 'tool_error'
        assert read_json(queue / 'environment_error.json')['failure_kind'] == 'compile_timeout'
        assert budget.summary(directory)['repair_rounds_used'] == 0
    finally:service.close()
