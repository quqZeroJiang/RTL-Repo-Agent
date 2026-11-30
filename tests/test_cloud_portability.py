"""Portable resource discovery without the original workstation checkout."""
from pathlib import Path

from zerorepo.config import paths
from zerorepo.experiments.config import discover_tasks
from zerorepo.experiments.realbench import inspect
from zerorepo.experiments.verification import inspect_task


def dataset(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "benchmark_info.py").write_text("benchmark_info = {}\n")
    return root


def test_bundled_dataset_wins_and_legacy_checkout_is_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("ZEROREPO_REALBENCH_ROOT", raising=False)
    repo = tmp_path / "repo"
    monkeypatch.setattr(paths, "REPO_ROOT", repo)
    legacy = dataset(tmp_path / "RealBench")
    assert paths.realbench_root() == legacy
    bundled = dataset(repo / "RealBench")
    assert paths.realbench_root() == bundled


def test_explicit_dataset_override_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path / "repo")
    dataset(tmp_path / "repo/RealBench")
    override = tmp_path / "custom-data"
    monkeypatch.setenv("ZEROREPO_REALBENCH_ROOT", str(override))
    # Report a missing explicit path rather than silently using other data.
    assert paths.realbench_root() == override


def test_toolchain_configuration_wins_over_path(tmp_path, monkeypatch):
    monkeypatch.setattr(paths.shutil, "which", lambda _: "/path/bin/verilator")
    monkeypatch.setenv("ZEROREPO_RTL_DEBUG_TOOLCHAIN_BIN", str(tmp_path / "env-bin"))
    assert paths.verilator_bin(str(tmp_path / "explicit-bin")) == str(tmp_path / "explicit-bin")
    assert paths.verilator_bin() == str(tmp_path / "env-bin")
    monkeypatch.delenv("ZEROREPO_RTL_DEBUG_TOOLCHAIN_BIN")
    assert paths.verilator_bin() == "/path/bin"


def test_bundled_module_and_system_resources_are_complete():
    root = paths.REPO_ROOT / "RealBench"
    tasks = discover_tasks(root, "realbench")
    assert len(tasks) == 60
    for name, task in tasks.items():
        assert not inspect(task)["errors"], name
    for name, task in discover_tasks(paths.REPO_ROOT / "rtl_dataset").items():
        assert not inspect_task(task, {"reference_root": str(root)})["errors"], name
