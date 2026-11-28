"""Framework-owned module submission budgets, independent of agent reports."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import shutil
import tempfile
import time

from .common import atomic_json, is_alive, process_identity, read_json, tree_fingerprint

MODULE_REPAIR_LIMIT = 15
RTL_SUFFIXES = {".v", ".sv", ".vh", ".svh"}
ARTIFACTS = ("wave.vcd", "trace_report.json", "result.json", "evaluation.json", "source_manifest.json",
             "rtl.sv", "tb.sv", "compile.log", "sim.log", "compile_output.json", "sim_output.json")


@contextmanager
def locked(directory: Path):
    with (directory / "budget.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def initialize(directory: Path, *, resume_from: Path | None = None, limit: int = MODULE_REPAIR_LIMIT,
               history: Path | None = None):
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "budget.lock").touch()
    if resume_from:
        previous = read_json(resume_from / "experiment.json", {})
        source = previous.get("repair_budget_dir")
        if source:
            # Copy mutable state: resuming must never change an earlier attempt.
            with locked(Path(source)):
                shutil.copytree(source, directory, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("budget.lock", ".staging-*", "descriptor.json"))
            data = read_json(directory / "budget.json")
            data["history_dir"] = str(history) if history else None
            atomic_json(directory / "budget.json", data)
            return
        legacy_calls = resume_from / "verification/history/calls.jsonl"
        if legacy_calls.is_file() and legacy_calls.read_text().strip():
            raise ValueError("Legacy module attempt has verification history but no recoverable hard budget; "
                             "use retry for a new independent attempt instead of resetting resume's budget")
    atomic_json(directory / "budget.json", {"schema_version": 1, "max_repairs": limit, "entries": [],
                                           "history_dir": str(history) if history else None})


def summary(directory: Path) -> dict:
    data = read_json(directory / "budget.json")
    count = len(data["entries"])
    return {"max_repair_rounds": data["max_repairs"], "candidate_submissions": count,
            "repair_rounds_used": max(0, count - 1), "repair_budget_exhausted": count >= data["max_repairs"] + 1}


def stop_required(directory: Path) -> bool:
    data = read_json(directory / "budget.json")
    if len(data["entries"]) < data["max_repairs"] + 1:
        return False
    last = data["entries"][-1]
    # Let the last permitted validation finish before stopping its parent agent.
    return not last.get("checking") or not is_alive(last.get("verifier_identity"))


def capture(source: Path, destination: Path) -> str:
    tree_fingerprint(source)  # Reject aliases before copying submitted sources.
    destination.mkdir(parents=True)
    for path in sorted(source.rglob("*")):
        if path.is_file() and path.suffix in RTL_SUFFIXES:
            target = destination / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    return tree_fingerprint(destination)


def reserve(directory: Path, data: dict, staged: Path, fingerprint: str) -> dict | None:
    entries = data["entries"]
    if entries and entries[-1]["fingerprint"] == fingerprint:
        return entries[-1]
    if len(entries) >= data["max_repairs"] + 1:
        return None
    relative = f"candidates/{len(entries):03d}/rtl"
    destination = directory / relative
    destination.parent.mkdir(parents=True)
    shutil.move(str(staged), destination)
    entry = {"index": len(entries), "fingerprint": fingerprint, "snapshot": relative,
             "created_at": time.time(), "checking": False}
    entries.append(entry)
    return entry


def save_result(output: Path, result: dict):
    atomic_json(output / "evaluation.json", result)
    atomic_json(output / "result.json", result)


def publish(data: dict, output: Path, result: dict):
    history = data.get("history_dir")
    if history:
        path = Path(history)
        path.mkdir(parents=True, exist_ok=True)
        record = {"time": time.time(), "output": str(output), **{k: result.get(k) for k in
                  ("status", "source_fingerprint", "cached", "candidate_index", "repair_rounds_used")}}
        with (path / "calls.jsonl").open("a") as stream:
            stream.write(json.dumps(record) + "\n")


def verify_submission(directory: Path, source: Path, output: Path, verifier) -> dict:
    """Reserve before compilation; a flock serializes concurrent submissions."""
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=directory) as temporary:
        staged = Path(temporary) / "rtl"
        fingerprint = capture(source, staged)
        with locked(directory):
            data = read_json(directory / "budget.json")
            entry = reserve(directory, data, staged, fingerprint)
            if entry is None:
                result = {"status": "repair_budget_exhausted", "passed": False,
                          "failure_kind": "repair_budget_exhausted", "source_fingerprint": fingerprint,
                          "message": "Module repair budget exhausted: initial submission plus "
                                     f"{data['max_repairs']} revisions. No additional candidate was compiled."}
                result.update(summary(directory))
                result["budget_managed"] = True
                save_result(output, result)
                publish(data, output, result)
                return result
            previous_output = Path(entry["evidence_dir"]) if entry.get("evidence_dir") else None
            cached = read_json(previous_output / "evaluation.json", {}) if previous_output else {}
            if cached and cached.get("status") != "tool_error" and cached.get("failure_kind") != "verification_interrupted":
                for name in ARTIFACTS:
                    if (previous_output / name).is_file():
                        shutil.copy2(previous_output / name, output / name)
                result = {**cached, "cached": True, "reused_from": str(previous_output), "output_dir": str(output)}
            else:
                entry.update(checking=True, verifier_identity=process_identity())
                atomic_json(directory / "budget.json", data)
                try:
                    result = verifier(directory / entry["snapshot"], output)
                except Exception as exc:
                    result = {"status": "tool_error", "passed": False, "failure_kind": "verification_environment",
                              "message": f"{type(exc).__name__}: {exc}"}
                entry.update(evidence_dir=str(output), status=result["status"])
                result = {**result, "cached": False}
            result.update(candidate_index=entry["index"], budget_managed=True, **summary(directory))
            save_result(output, result)
            publish(data, output, result)
            entry["checking"] = False
            atomic_json(directory / "budget.json", data)
            return result


def freeze_final(directory: Path, source: Path) -> Path:
    """The independent final check cannot admit a seventeenth candidate."""
    with locked(directory):
        data = read_json(directory / "budget.json")
        if len(data["entries"]) >= data["max_repairs"] + 1:
            return directory / data["entries"][-1]["snapshot"]
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=directory) as temporary:
            staged = Path(temporary) / "rtl"
            fingerprint = capture(source, staged)
            entry = reserve(directory, data, staged, fingerprint)
        atomic_json(directory / "budget.json", data)
        return directory / entry["snapshot"]


def record_final(directory: Path, output: Path):
    with locked(directory):
        data = read_json(directory / "budget.json")
        entry = data["entries"][-1]
        result = read_json(output / "evaluation.json", {})
        data["final_evaluation"] = {"output": str(output), "status": result.get("status")}
        if not entry.get("evidence_dir") and result:
            entry.update(checking=False, evidence_dir=str(output), status=result["status"])
        atomic_json(directory / "budget.json", data)
