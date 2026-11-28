"""An interrupted CLI bootstrap is not an already-generated sample."""
from pathlib import Path
import sqlite3

import pytest

from zerorepo.experiments.common import atomic_json, tree_fingerprint
from zerorepo.experiments.continuation import codex_bootstrap_only


def bootstrap(tmp_path):
    root = tmp_path / "attempt"
    for path in ("workspace/rtl", "logs", "runtime/codex_home", "verification/history"):
        (root / path).mkdir(parents=True)
    for name in ("stdout.log", "stderr.log"):
        (root / "logs" / name).touch()
    database = root / "runtime/codex_home/state_5.sqlite"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE threads (id TEXT)")
    connection.commit()
    connection.close()
    budget = tmp_path / "budget"
    atomic_json(budget / "budget.json", {"entries": [], "max_repairs": 15})
    state = {"directory": str(root), "agent_identity": {"pid": 123}, "session_id": None,
             "native_usage": [], "candidate_submissions": 0, "verification_calls": 0,
             "repair_budget_dir": str(budget)}
    return root, database, state


def test_spawned_but_sessionless_bootstrap_is_eligible_without_mutation(tmp_path):
    root, _, state = bootstrap(tmp_path)
    before = tree_fingerprint(root)
    assert codex_bootstrap_only(state)
    assert tree_fingerprint(root) == before


@pytest.mark.parametrize("evidence", ["stdout", "stderr", "rtl", "ledger", "native_usage", "session_id", "rollout", "thread", "bad_database"])
def test_missing_session_with_progress_must_not_restart(tmp_path, evidence):
    root, database, state = bootstrap(tmp_path)
    if evidence in {"stdout", "stderr"}:
        (root / "logs" / (evidence + ".log")).write_text("previous activity")
    elif evidence == "rtl":
        (root / "workspace/rtl/dut.v").write_text("module dut; endmodule")
    elif evidence == "ledger":
        atomic_json(Path(state["repair_budget_dir"]) / "budget.json", {"entries": [{"index": 0}]})
    elif evidence == "native_usage":
        state["native_usage"] = [{"input_tokens": 100}]
    elif evidence == "session_id":
        state["session_id"] = "lost-session"
    elif evidence == "rollout":
        directory = root / "runtime/codex_home/sessions"
        directory.mkdir()
        (directory / "damaged.jsonl").touch()
    elif evidence == "thread":
        with sqlite3.connect(database) as connection:
            connection.execute("INSERT INTO threads VALUES ('lost-session')")
    else:
        database.write_bytes(b"damaged database")
    before = tree_fingerprint(root)
    assert not codex_bootstrap_only(state)
    assert tree_fingerprint(root) == before


def test_thread_only_in_uncheckpointed_wal_prevents_fresh_launch(tmp_path):
    root, database, state = bootstrap(tmp_path)
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("INSERT INTO threads VALUES ('thread-in-wal')")
        connection.commit()
        assert database.with_name(database.name + "-wal").stat().st_size > 0
        before = tree_fingerprint(root)
        assert not codex_bootstrap_only(state)
        assert tree_fingerprint(root) == before
    finally:
        connection.close()
