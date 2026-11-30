"""Durable experiment workers, per-task scheduling and independent monitoring."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, nullcontext
import csv
import codecs
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import uuid

import yaml

from . import adapters
from .common import (ACTIVE, ROOT, SCRIPT, atomic_json, config_fingerprint, descendants, digest, is_alive,
                     process_identity, protect_config, read_json, redact, slug, terminate_tree, tree_fingerprint)
from .config import load_config, python_binary
from .verification import verify


from zerorepo.rtl_impl.planning_version import PLANNING_VERSION


def copy_inputs(source: Path, destination: Path) -> None:
    tree_fingerprint(source)  # Reject symlink escapes before copytree follows one.
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def create_batch(config_path: Path, config: dict, tasks: dict, agents: list[str], repeats: int,
                 concurrency: int, output: Path, preflight: dict, interval: float,
                 stall_seconds: float, timeout: float | None, max_active_runs: int | None = None,
                 task_order: list[str] | None = None, rtl_flow: str = "repo") -> tuple[Path, dict]:
    if rtl_flow not in {"repo", "module"}:
        raise ValueError("Unknown RTL flow")
    if rtl_flow == "module" and any(t.get("benchmark") != "realbench" for t in tasks.values()):
        raise ValueError("Module flow requires RealBench module tasks")
    if task_order is not None and (len(task_order) != len(tasks) or set(task_order) != set(tasks)):
        raise ValueError("Sequential task order must contain each selected task exactly once")
    batch_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    batch = output / "_batches" / batch_id
    batch.mkdir(parents=True)
    frozen, credentials = protect_config(config)
    (batch / "config.yaml").write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
    model = config["llm"]["model"]
    descriptors = {}
    benchmarks = {task.get("benchmark", "rtl_dataset") for task in tasks.values()}
    if len(benchmarks) != 1:
        raise ValueError("A batch must use one benchmark")
    benchmark = next(iter(benchmarks))
    for name, task in tasks.items():
        snapshot = batch / "inputs" / name
        module_data = {}
        if benchmark == "realbench":
            from .realbench import snapshot as snapshot_module, calibrate
            try:
                module_data = snapshot_module(task, snapshot, batch / "oracles" / name)
            except (OSError, ValueError) as exc:
                preflight["tasks"][name]["errors"].append(f"RealBench snapshot failed: {exc}")
                snapshot.mkdir(parents=True, exist_ok=True)
                (snapshot / Path(task["spec"]).name).touch(exist_ok=True)
        else:
            copy_inputs(Path(task["directory"]), snapshot)
        desc = {**task, **preflight["tasks"][name], **module_data, "snapshot": str(snapshot),
                "verifier": str(snapshot / "verify_test" / Path(task["verifier"]).name),
                "input_fingerprint": tree_fingerprint(snapshot), "toolchain_bin": preflight["toolchain_bin"]}
        if benchmark == "realbench" and not preflight["tasks"][name]["errors"]:
            print(f"[原版校准] {name}", flush=True)
            try:
                desc["calibration"] = calibrate(desc, output / "_calibrations/realbench")
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                desc["calibration"] = {"status": "tool_error", "message": str(exc)}
            if desc["calibration"]["status"] != "pass":
                preflight["tasks"][name]["errors"].append("RealBench original baseline blocked: " + desc["calibration"].get("message", ""))
            preflight["tasks"][name]["calibration"] = desc["calibration"]
        descriptor_path = batch / "tasks" / (name + ".json")
        atomic_json(descriptor_path, desc)
        descriptors[name] = str(descriptor_path)
    manifest = {"schema_version": 1, "batch_id": batch_id, "created_at": time.time(),
                "planning_version": PLANNING_VERSION, "rtl_flow": rtl_flow, "rtl_flow_version": "module_flow_v1" if rtl_flow == "module" else "repo",
                "output_root": str(output), "config_source": str(config_path), "config_fingerprint": config_fingerprint(config),
                "config": str(batch / "config.yaml"), "model": model, "model_directory": slug(model),
                "concurrency_per_task": concurrency, "poll_interval": interval, "stall_seconds": stall_seconds,
                "benchmark": benchmark, "task_level": "module" if benchmark == "realbench" else "system",
                "task_order": task_order,
                "max_active_runs": max_active_runs if max_active_runs is not None else (5 if benchmark == "realbench" else None),
                "timeout_seconds": timeout, "preflight": preflight, "runs": []}
    # Interleave agents/repeats within each task; the scheduler scans every task
    # rather than letting a full task's semaphore block the rest of the queue.
    for repeat in range(1, repeats + 1):
        for agent in agents:
            for name, task in tasks.items():
                record = {"run_id": f"{name}--{agent}--{repeat:03d}", "task": name, "agent": agent,
                          "repeat": repeat, "attempts": [], "task_descriptor": descriptors[name],
                          "spec_name": Path(task["spec"]).name, "verifier_name": Path(task["verifier"]).name}
                make_attempt(batch, manifest, record, config, preflight)
                manifest["runs"].append(record)
    if task_order:
        rank = {name: i for i, name in enumerate(task_order)}
        manifest["runs"].sort(key=lambda record: rank[record["task"]])
    atomic_json(batch / "manifest.json", manifest)
    return batch, credentials


def make_attempt(batch: Path, manifest: dict, record: dict, config: dict, preflight: dict,
                 *, resume_from: dict | None = None, config_file: Path | None = None) -> None:
    attempt = len(record["attempts"]) + 1
    directory = (Path(manifest["output_root"]) / manifest["model_directory"] / record["agent"] /
                 manifest["batch_id"] / record["task"] / f"run_{record['repeat']:03d}" / f"attempt_{attempt:03d}")
    directory.mkdir(parents=True, exist_ok=False)
    for name in ("workspace/rtl", "logs", "runtime", "input/rtl_dataset", "verification"):
        (directory / name).mkdir(parents=True, exist_ok=True)
    descriptor = read_json(Path(record["task_descriptor"]))
    copy_inputs(Path(descriptor["snapshot"]), directory / "input/rtl_dataset" / record["task"])
    if resume_from:
        from .resuming import copy_resume_workspace
        try:
            copy_resume_workspace(Path(resume_from["directory"]) / "workspace", directory / "workspace")
        except BaseException:
            shutil.rmtree(directory)
            raise
    errors = preflight["agents"][record["agent"]]["errors"] + preflight["tasks"][record["task"]]["errors"]
    state = {key: record[key] for key in ("run_id", "task", "agent", "repeat", "task_descriptor", "spec_name", "verifier_name")}
    state.update({"batch_id": manifest["batch_id"], "model": manifest["model"], "attempt": attempt,
                  "planning_version": manifest.get("planning_version", "legacy") if record["agent"] == "zerorepo" else "native",
                  "rtl_flow": manifest.get("rtl_flow", "repo") if record["agent"] == "zerorepo" else "native",
                  "rtl_flow_version": manifest.get("rtl_flow_version", "repo") if record["agent"] == "zerorepo" else "native",
                  "benchmark": descriptor.get("benchmark", "rtl_dataset"), "task_level": descriptor.get("task_level", "system"),
                  "family": descriptor.get("family", ""), "top_module": descriptor.get("top_module", ""),
                  "directory": str(directory), "config": str(config_file or batch / "config.yaml"),
                  "config_fingerprint": config_fingerprint(config),
                  "python": python_binary(config), "toolchain_bin": preflight["toolchain_bin"],
                  "input_fingerprint": descriptor["input_fingerprint"],
                  "cli_version": preflight["agents"][record["agent"]].get("version"),
                  "agent_binary": preflight["agents"][record["agent"]].get("executable"),
                  "execution_status": "blocked" if errors else "queued", "evaluation_status": "not_run",
                  "reason": "; ".join(errors), "created_at": time.time(), "heartbeat_at": None,
                  "verification_calls": 0, "reported_repair_rounds": None})
    if resume_from:
        state.update(resume_from=resume_from["directory"], resume_spec_path=resume_from["spec"])
    if descriptor.get("task_level") == "module":
        budget_dir = batch / "repair_budgets" / record["run_id"] / f"attempt_{attempt:03d}"
        try:
            attach_module_budget(state, batch)
        except Exception:
            shutil.rmtree(directory)
            shutil.rmtree(budget_dir, ignore_errors=True)
            raise
    atomic_json(directory / "experiment.json", state)
    (directory / "process.md").write_text(f"# {state['model']} / {state['agent']} / {state['task']}\n\n"
        f"Run: {state['repeat']}; attempt: {attempt}.\n\n", encoding="utf-8")
    if resume_from:
        with (directory / "process.md").open("a", encoding="utf-8") as stream:
            stream.write(f"Checkpoint continuation from `{resume_from['directory']}`. Sources are revalidated under the current code and recorded configuration.\n\n")
    record["directory"] = str(directory)
    record["attempts"].append(str(directory))


def attach_module_budget(state: dict, batch: Path):
    """Also bind not-yet-launched attempts from batches created before this policy."""
    from .repair_budget import initialize, summary
    directory = Path(state["directory"])
    budget_dir = batch / "repair_budgets" / state["run_id"] / f"attempt_{state['attempt']:03d}"
    history = directory / "verification/history"
    if not (budget_dir / "budget.json").is_file():
        calls = history / "calls.jsonl"
        if calls.is_file() and calls.read_text().strip():
            raise ValueError("Existing module verification history has no recoverable hard budget; use retry")
        initialize(budget_dir, resume_from=Path(state["resume_from"]) if state.get("resume_from") else None,
                   history=history)
    base = state.get("final_task_descriptor", state["task_descriptor"])
    descriptor = read_json(Path(base))
    budget_descriptor = budget_dir / "descriptor.json"
    queue = directory / "verification/requests"
    queue.mkdir(exist_ok=True)
    atomic_json(budget_descriptor, {**descriptor, "repair_budget_dir": str(budget_dir),
                                   "verification_queue": str(queue)})
    state.update(task_descriptor=str(budget_descriptor), final_task_descriptor=base,
                 repair_budget_dir=str(budget_dir), **summary(budget_dir))


@contextmanager
def controller_lock(batch: Path):
    with (batch / "controller.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("This batch already has an active scheduler") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def event(batch: Path, kind: str, state: dict | None, message: str) -> None:
    row = {"time": time.time(), "kind": kind, "message": message}
    if state:
        row.update({key: state[key] for key in ("run_id", "model", "task", "agent", "repeat", "attempt")})
    with (batch / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    label = f"model={state['model']} task={state['task']} agent={state['agent']} repeat={state['repeat']} attempt={state['attempt']} " if state else ""
    print(f"[{kind}] {label}{message}", flush=True)


def observed_state(state: dict, controller: dict, now: float, interval: float, stall_seconds: float) -> dict:
    observed = dict(state)
    warnings = []
    if state["execution_status"] in ACTIVE:
        identity = state.get("worker_identity")
        # A starting record without a worker id gets one heartbeat grace period.
        missing = not is_alive(identity) if identity else now - state.get("started_at", now) > max(15, interval * 3)
        if missing:
            observed.update(execution_status="interrupted", reason="Worker process disappeared; persisted result is incomplete")
        elif now - (state.get("heartbeat_at") or state.get("started_at", now)) > max(15, interval * 3):
            warnings.append("worker_heartbeat_stale")
        if now - state.get("last_activity_at", state.get("started_at", now)) >= stall_seconds:
            warnings.append("stalled")
    pending = observed["execution_status"] in ACTIVE | {"queued"}
    if pending and controller:
        if not is_alive(controller.get("identity")):
            warnings.append("controller_lost")
        elif now - controller.get("heartbeat_at", now) > max(15, interval * 3):
            warnings.append("controller_heartbeat_stale")
    observed["warnings"] = warnings
    return observed


def batch_states(batch: Path) -> tuple[dict, list[dict]]:
    manifest = read_json(batch / "manifest.json")
    if not manifest:
        raise ValueError(f"Not an experiment batch: {batch}")
    controller = read_json(batch / "controller.json", {})
    states = []
    for record in manifest["runs"]:
        path = Path(record["directory"]) / "experiment.json"
        state = read_json(path)
        if not state:
            state = {**record, "model": manifest["model"], "attempt": len(record["attempts"]),
                     "execution_status": "error", "evaluation_status": "not_run", "reason": "Missing experiment.json"}
        state.setdefault("rtl_flow", manifest.get("rtl_flow", "repo") if record["agent"] == "zerorepo" else "native")
        state.setdefault("rtl_flow_version", manifest.get("rtl_flow_version", "repo") if record["agent"] == "zerorepo" else "native")
        states.append(observed_state(state, controller, time.time(), manifest["poll_interval"], manifest["stall_seconds"]))
    return manifest, states


def write_summary(batch: Path) -> list[dict]:
    manifest, states = batch_states(batch)
    summary = {"batch_id": manifest["batch_id"], "updated_at": time.time(), "total": len(states),
               "planning_version": manifest.get("planning_version", "legacy"),
               "rtl_flow": manifest.get("rtl_flow", "repo"), "rtl_flow_version": manifest.get("rtl_flow_version", "repo"),
               "execution_counts": dict(Counter(s["execution_status"] for s in states)),
               "evaluation_counts": dict(Counter(s["evaluation_status"] for s in states)), "runs": states}
    atomic_json(batch / "summary.json", summary)
    fields = ["run_id", "model", "agent", "task", "benchmark", "task_level", "planning_version", "rtl_flow", "rtl_flow_version", "family", "repeat", "attempt", "execution_status", "initial_evaluation_status", "evaluation_status",
              "stop_reason", "max_repair_rounds", "repair_rounds_used", "candidate_submissions", "repair_budget_exhausted",
              "duration_seconds", "exit_code", "reason", "verification_calls", "reported_repair_rounds",
              "planning_api_attempts", "planning_repair_requests", "generation_api_attempts", "fragment_repair_requests", "directory"]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(states)
    fd, temporary = tempfile.mkstemp(prefix=".summary-", dir=batch)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(stream.getvalue())
    os.replace(temporary, batch / "summary.csv")
    return states


def schedule(batch: Path, credentials: dict, *, lock_held: bool = False, run_ids: set[str] | None = None) -> int:
    with nullcontext() if lock_held else controller_lock(batch):
        manifest = read_json(batch / "manifest.json")
        records = [record for record in manifest["runs"] if run_ids is None or record["run_id"] in run_ids]
        interval = manifest["poll_interval"]
        stop = threading.Event()
        previous = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
        controller = {"identity": process_identity(), "heartbeat_at": time.time(), "status": "running"}
        atomic_json(batch / "controller.json", controller)
        active = {}
        warned = set()
        try:
            for record in records:
                state = read_json(Path(record["directory"]) / "experiment.json")
                if state["execution_status"] == "blocked":
                    event(batch, "启动阻塞", state, state["reason"])
            while True:
                controller["heartbeat_at"] = time.time()
                atomic_json(batch / "controller.json", controller)
                for run_id, (process, path, log) in list(active.items()):
                    state = read_json(path)
                    if process.poll() is not None:
                        log.close()
                        if state["execution_status"] in ACTIVE:
                            for identity in [state.get("agent_identity"), *state.get("descendants", [])]:
                                if identity:
                                    terminate_tree(identity, grace=0.2)
                            state.update(execution_status="interrupted" if process.returncode < 0 else "error",
                                         reason=f"Worker exited unexpectedly: {process.returncode}", ended_at=time.time())
                            atomic_json(path, state)
                        kind = "实验中断" if state["execution_status"] in {"interrupted", "timed_out", "error"} else "实验结束"
                        event(batch, kind, state, f"execution={state['execution_status']} evaluation={state['evaluation_status']} "
                              f"{state.get('reason', '')} logs={path.parent / 'logs'}")
                        del active[run_id]
                    elif time.time() - state.get("last_activity_at", state.get("started_at", time.time())) >= manifest["stall_seconds"]:
                        key = (run_id, state.get("last_activity_at"))
                        if key not in warned:
                            event(batch, "疑似停滞", state, f"No activity; worker still monitored. logs={path.parent / 'logs'}")
                            warned.add(key)
                if stop.is_set():
                    for process, path, _ in active.values():
                        if process.poll() is None:
                            process.send_signal(signal.SIGTERM)
                    for process, path, log in active.values():
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            terminate_tree(process_identity(process.pid))
                            process.wait()
                        log.close()
                        state = read_json(path)
                        if state["execution_status"] in ACTIVE:
                            state.update(execution_status="interrupted", reason="Scheduler cancelled", ended_at=time.time())
                            atomic_json(path, state)
                        event(batch, "实验中断", state, f"Scheduler cancelled; logs={path.parent / 'logs'}")
                    for record in records:
                        path = Path(record["directory"]) / "experiment.json"
                        state = read_json(path)
                        if state["execution_status"] == "queued":
                            state.update(execution_status="cancelled", reason="Cancelled before launch")
                            atomic_json(path, state)
                    break
                counts = Counter(read_json(path)["task"] for _, path, _ in active.values())
                ordered_task = None
                if manifest.get("task_order"):
                    unfinished = set(counts) | {record["task"] for record in records
                                               if read_json(Path(record["directory"]) / "experiment.json")["execution_status"] in ACTIVE | {"queued"}}
                    ordered_task = next((name for name in manifest["task_order"] if name in unfinished), None)
                pending = False
                for record in records:
                    path = Path(record["directory"]) / "experiment.json"
                    state = read_json(path)
                    if state["execution_status"] != "queued":
                        continue
                    pending = True
                    if manifest.get("task_order") and state["task"] != ordered_task:
                        continue
                    if manifest.get("max_active_runs") is not None and len(active) >= manifest["max_active_runs"]:
                        continue
                    if counts[state["task"]] >= manifest["concurrency_per_task"]:
                        continue
                    now = time.time()
                    state.update(execution_status="starting", started_at=state.get("started_at") or now,
                                 segment_started_at=now, last_activity_at=now)
                    atomic_json(path, state)
                    log = (path.parent / "logs/worker.log").open("ab")
                    environment = adapters.clean_environment()
                    environment.update(credentials)
                    environment.update({"PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1"})
                    try:
                        process = subprocess.Popen([state["python"], str(SCRIPT), "_worker", str(path)],
                            cwd=path.parent / "workspace", env=environment, stdin=subprocess.DEVNULL,
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                    except OSError as exc:
                        log.close()
                        state.update(execution_status="error", reason=f"Worker launch failed: {exc}")
                        atomic_json(path, state)
                        event(batch, "实验中断", state, state["reason"])
                        continue
                    active[state["run_id"]] = (process, path, log)
                    counts[state["task"]] += 1
                    event(batch, "实验启动", state, f"workspace={path.parent / 'workspace'}")
                write_summary(batch)
                if not active and not pending:
                    break
                stop.wait(interval)
        except BaseException:
            stop.set()
            for process, _, log in active.values():
                if process.poll() is None:
                    terminate_tree(process_identity(process.pid), grace=1)
                    process.wait()
                log.close()
            raise
        finally:
            controller.update(status="cancelled" if stop.is_set() else "finished", heartbeat_at=time.time())
            atomic_json(batch / "controller.json", controller)
            states = write_summary(batch)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if stop.is_set():
            return 130
        return 0 if all(s["execution_status"] == "completed" and s["evaluation_status"] == "pass" for s in states) else 1


def _activity(directory: Path) -> float:
    paths = [directory / "process.md", *list((directory / "logs").glob("*"))]
    for extension in ("*.v", "*.sv", "*.vh", "*.svh"):
        paths.extend((directory / "workspace").rglob(extension))
    latest = 0.0
    for path in paths:
        try:
            latest = max(latest, path.stat().st_mtime)
        except FileNotFoundError:
            pass
    return latest


def run_process(command: list[str], *, state: dict, path: Path, environment: dict, stdin: str | None,
                stop: threading.Event, timeout: float | None, prefix: str, secrets: list[str]) -> tuple[int, str]:
    directory = Path(state["directory"])
    process = subprocess.Popen(command, cwd=directory / "workspace", env=environment, start_new_session=True,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    state["agent_identity"] = process_identity(process.pid)
    atomic_json(path, state)
    threads = []
    stream_activity = [time.time()]

    def tee(source, target):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        carry = ""
        longest = max((len(secret) for secret in secrets), default=1)
        with target.open("a" if state.get("resume_count") else "w", encoding="utf-8") as stream:
            while True:
                chunk = os.read(source.fileno(), 8192)
                if not chunk:
                    break
                stream_activity[0] = time.time()
                carry += decoder.decode(chunk)
                cut = max(0, len(carry) - longest + 1)
                # Retain a complete secret that overlaps the chunk boundary.
                for secret in secrets:
                    start = carry.find(secret) if secret else -1
                    while 0 <= start < cut:
                        if start + len(secret) > cut:
                            cut = start
                            break
                        start = carry.find(secret, start + 1)
                stream.write(redact(carry[:cut], secrets))
                carry = carry[cut:]
                stream.flush()
            stream.write(redact(carry + decoder.decode(b"", final=True), secrets))
        source.close()

    for source, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        thread = threading.Thread(target=tee, args=(source, directory / "logs" / f"{prefix}{name}.log"), daemon=True)
        thread.start()
        threads.append(thread)
    if stdin is not None:
        try:
            process.stdin.write(stdin.encode("utf-8"))
            process.stdin.close()
        except BrokenPipeError:
            pass
    started = time.monotonic()
    reason = ""
    known = {}
    budget_dir = Path(state["repair_budget_dir"]) if state.get("repair_budget_dir") and not prefix else None
    try:
        while process.poll() is None:
            for child in descendants(process.pid):
                known[(child["pid"], child.get("start_ticks"))] = child
            state.update(heartbeat_at=time.time(), last_activity_at=max(state.get("last_activity_at", 0), _activity(directory), stream_activity[0]),
                         descendants=list(known.values()))
            if budget_dir:
                from .repair_budget import summary as budget_summary, stop_required
                state.update(budget_summary(budget_dir))
            atomic_json(path, state)
            environment_error = read_json(directory / "verification/requests/environment_error.json", {}) if state.get("task_level") == "module" else {}
            if environment_error:
                state["verification_environment_error"] = environment_error
                reason = "interrupted"
                terminate_tree(state["agent_identity"])
                break
            if stop.is_set() or timeout is not None and time.monotonic() - started >= timeout:
                reason = "interrupted" if stop.is_set() else "timed_out"
                terminate_tree(state["agent_identity"])
                break
            if budget_dir and stop_required(budget_dir):
                reason = "repair_budget_exhausted"
                terminate_tree(state["agent_identity"])
                break
            stop.wait(min(1, state["poll_interval"]))
        process.wait()
    finally:
        if process.poll() is None:
            terminate_tree(state["agent_identity"])
            process.wait()
        for identity in known.values():
            if is_alive(identity):
                terminate_tree(identity, grace=0.2)
        for thread in threads:
            thread.join(timeout=5)
    if budget_dir:
        from .repair_budget import summary as budget_summary, stop_required
        state.update(budget_summary(budget_dir))
        if not reason and stop_required(budget_dir):
            reason = "repair_budget_exhausted"
    return process.returncode, reason


def native_result(state: dict, secrets: list[str]) -> None:
    """Preserve final replies/usage and distinguish an API error from completion."""
    directory = Path(state["directory"])
    final_path = directory / "logs/final_message.txt"
    message = final_path.read_text(encoding="utf-8", errors="replace") if final_path.is_file() else ""
    models, usage, status = set(), [], None
    log = directory / "logs/stdout.log"
    if state["agent"] in {"codex", "claude_code"} and log.is_file():
        with log.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "thread.started":
                    state["session_id"] = event.get("thread_id")
                if kind in {"turn.completed", "turn.failed"}:
                    status = "success" if kind == "turn.completed" else "error"
                    if event.get("usage"):
                        usage.append(event["usage"])
                if kind == "result":
                    message = str(event.get("result", message))
                    status = "error" if event.get("is_error") or event.get("subtype", "success") != "success" else "success"
                    if event.get("usage"):
                        usage.append(event["usage"])
                    models.update(event.get("modelUsage", {}))
                model = event.get("message", {}).get("model") if isinstance(event.get("message"), dict) else None
                if model:
                    models.add(model)
    if message:
        message = redact(message, secrets)
        final_path.write_text(message, encoding="utf-8")
        import re
        rounds = re.search(r"(?:修复轮数|修复次数|repair[_ ]rounds)\s*[:：=]\s*(\d+)", message.replace("*", ""), re.I)
        if rounds:
            state["reported_repair_rounds"] = int(rounds[1])
    if state["agent"] == "codex":
        from .continuation import codex_usage
        usage = codex_usage(state) or usage
    state.update(native_status=status, reported_models=sorted(models), native_usage=usage)
    if state.get("rtl_flow") == "module" or state.get("planning_version") == PLANNING_VERSION:
        metrics_path = Path(state["directory"]) / "workspace/plan/metrics.json"
        metrics = read_json(metrics_path, {}).get("stages", {})
        planning = [v for k, v in metrics.items() if k.startswith(("stage1", "stage2", "stage3", "stage4"))]
        generation = [v for k, v in metrics.items() if k.startswith(("stage5", "stage6"))]
        state.update(stage_metrics_file=str(metrics_path),
            planning_api_attempts=sum(v.get("api_attempts", 0) for v in planning),
            planning_repair_requests=sum(v.get("content_repair_requests", 0) for v in planning),
            generation_api_attempts=sum(v.get("api_attempts", 0) for v in generation),
            fragment_repair_requests=metrics.get("stage5_codegen", {}).get("content_repair_requests", 0))


def elapsed_seconds(state: dict) -> float:
    """Count active segments, retaining time already spent before interruption."""
    return state.get("elapsed_before_resume", 0) + max(
        0, time.time() - state.get("segment_started_at", state["started_at"]))


def failure_diagnostic(directory: Path, secrets: list[str]) -> str:
    """Put a useful child error in the terminal/summary instead of only exit=1."""
    for name in ("stderr.log", "stdout.log"):
        path = directory / "logs" / name
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 32768))
            lines = stream.read().decode("utf-8", "replace").splitlines()
        errors = [line.split("[ERROR]", 1)[1].strip() for line in lines if "[ERROR]" in line]
        useful = [line for line in errors if line not in {
            "❌ ZeroRepo execution failed", "ZeroRepo execution failed",
            "RTL pipeline failed; diagnostic and recovery artifacts retained",
        }]
        if useful:
            return redact(useful[0], secrets)[:1000]
        exceptions = [line for line in lines if "Error:" in line or "Exception:" in line]
        if exceptions:
            return redact(exceptions[-1], secrets)[:1000]
    return ""


def worker(path: Path) -> int:
    state = read_json(path)
    directory = Path(state["directory"])
    manifest = read_json(Path(state["config"]).parent / "manifest.json")
    state.update(worker_identity=process_identity(), heartbeat_at=time.time(), poll_interval=manifest["poll_interval"])
    atomic_json(path, state)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    secrets = []
    verification_service = None
    try:
        config = load_config(Path(state["config"]))
        _, credentials = protect_config(config)
        secrets = list(credentials.values())
        if state.get("task_level") == "module" and not state.get("repair_budget_dir"):
            attach_module_budget(state, Path(state["config"]).parent)
            atomic_json(path, state)
        launch = adapters.prepare(state, config)
        resume_final = state.get("resume_phase") == "final_verification"
        state.update(command=launch["command"], unmapped_parameters=launch["unmapped_parameters"],
                     llm=protect_config(config["llm"])[0], execution_status="running",
                     phase="final_verification" if resume_final else "agent")
        atomic_json(path, state)
        if stop.is_set():
            state.update(execution_status="interrupted", reason="Cancelled before agent launch")
            return 130
        budget = manifest["timeout_seconds"]
        remaining = None if budget is None else max(0, budget - elapsed_seconds(state))
        if remaining == 0:
            state.update(execution_status="timed_out", reason="Time limit reached before agent launch")
            return 1
        if state.get("repair_budget_dir"):
            from .verification_service import ModuleVerificationService
            verification_service = ModuleVerificationService(state, launch["env"]).start()
        from .repair_budget import stop_required
        if resume_final:
            code, reason = state.get("exit_code", 0), ""
        elif state.get("repair_budget_dir") and stop_required(Path(state["repair_budget_dir"])):
            code, reason = 0, "repair_budget_exhausted"
        else:
            code, reason = run_process(launch["command"], state=state, path=path, environment=launch["env"],
                stdin=launch["stdin"], stop=stop, timeout=remaining, prefix="", secrets=secrets)
        if verification_service:
            verification_service.close()
            verification_service = None
            if not reason and stop_required(Path(state["repair_budget_dir"])):
                reason = "repair_budget_exhausted"
        if stop.is_set() and not reason:
            reason = "interrupted"
        if state.get("task_level") == "module" or state.get("planning_version") == PLANNING_VERSION:
            infrastructure = (read_json(directory / "workspace/plan/state/module_environment_error.json", {}) or
                              read_json(directory / "verification/requests/environment_error.json", {}))
            if infrastructure:
                reason = "interrupted"
                state["verification_environment_error"] = infrastructure
        state.update(exit_code=code)
        native_result(state, secrets)
        if state["agent"] == "zerorepo":
            generated = directory / "workspace/generate/rtl"
            if generated.is_dir():
                shutil.copytree(generated, directory / "workspace/rtl", dirs_exist_ok=True)
        budget_stop = reason == "repair_budget_exhausted"
        if budget_stop:
            state.update(execution_status="repair_budget_exhausted", stop_reason=reason,
                         reason="Module repair budget exhausted; independently verifying the last permitted candidate")
        elif reason or code < 0:
            state.update(execution_status=reason or "interrupted", reason=f"Agent stopped: exit={code}")
            if state.get("verification_environment_error"):
                state.update(evaluation_status="tool_error", reason="Verification environment interrupted: " +
                             state["verification_environment_error"].get("message", "unknown environment error"))
        else:
            state.update(execution_status="completed" if code == 0 else "error", reason="" if code == 0 else f"Agent exited with code {code}")
            if code != 0:
                diagnostic = failure_diagnostic(directory, secrets)
                if diagnostic:
                    state["reason"] += ": " + diagnostic
            if state.get("native_status") == "error":
                state.update(execution_status="error", reason="CLI reported a failed model turn; see logs/final_message.txt and stdout.log")
        # Never turn a normal CLI exit into a functional PASS without a fresh,
        # independent original-oracle check of a frozen final RTL snapshot.
        rtl_dir = directory / "workspace/rtl"
        if resume_final:
            previous_final = Path(state.get("final_verification_directory", str(directory / "verification/final"))) / "rtl"
            if previous_final.is_dir():
                rtl_dir = previous_final
        if budget_stop:
            from .repair_budget import freeze_final
            rtl_dir = freeze_final(Path(state["repair_budget_dir"]), rtl_dir)
        has_rtl = any(p.is_file() for suffix in ("*.v", "*.sv") for p in rtl_dir.rglob(suffix))
        if not has_rtl:
            state["failure_phase"] = "startup" if code != 0 else "generation"
            if state["execution_status"] == "completed":
                state.update(execution_status="error", reason="Agent exited without producing RTL; verification was not run")
        if (not reason or budget_stop) and not stop.is_set() and has_rtl:
            state["phase"] = "final_verification"
            final = directory / "verification/final"
            final_source = rtl_dir
            if resume_final:
                previous_final = Path(state.get("final_verification_directory", str(final))) / "rtl"
                if previous_final.is_dir():
                    final_source = previous_final
            if state.get("repair_budget_dir"):
                from .repair_budget import freeze_final
                final_source = freeze_final(Path(state["repair_budget_dir"]), final_source)
            if final.exists():
                final = Path(tempfile.mkdtemp(prefix="final-resume-", dir=directory / "verification"))
            state["final_verification_directory"] = str(final)
            copy_inputs(final_source, final / "rtl")
            output = final / "result"
            output.mkdir()
            execution_status = state["execution_status"]
            state["execution_status"] = "verifying"
            atomic_json(path, state)
            remaining = None
            if manifest["timeout_seconds"] is not None:
                remaining = max(0, manifest["timeout_seconds"] - elapsed_seconds(state))
            _, verification_reason = run_process([state["python"], str(SCRIPT), "_verify", state.get("final_task_descriptor", state["task_descriptor"]),
                str(final / "rtl"), str(output)], state=state, path=path, environment=launch["env"], stdin=None,
                stop=stop, timeout=remaining, prefix="verification_", secrets=secrets)
            evaluation = read_json(output / "evaluation.json", {})
            state.update(execution_status=verification_reason or execution_status,
                         evaluation_status=evaluation.get("status", "tool_error"),
                         evaluation_file=str(output / "evaluation.json"))
            if state.get("task_level") == "module" and evaluation.get("status") == "tool_error":
                state.update(execution_status="interrupted", reason="Final verification environment error: " + evaluation.get("message", ""))
            if verification_reason:
                state["reason"] = "Final verification " + verification_reason
            if state.get("repair_budget_dir"):
                from .repair_budget import record_final, summary as budget_summary
                record_final(Path(state["repair_budget_dir"]), output)
                state.update(budget_summary(Path(state["repair_budget_dir"])))
                if state["repair_budget_exhausted"] and not verification_reason and state["execution_status"] in {"completed", "repair_budget_exhausted"}:
                    passed = evaluation.get("status") == "pass"
                    state.update(execution_status="completed" if passed else "repair_budget_exhausted",
                                 stop_reason="repair_budget_exhausted",
                                 reason="Last permitted candidate passed independent verification" if passed
                                        else "Module repair budget exhausted; last permitted candidate did not pass independent verification")
        history = directory / "verification/history/calls.jsonl"
        if history.is_file():
            calls = history.read_text().splitlines()
            state["verification_calls"] = len(calls)
            if calls:
                state["initial_evaluation_status"] = json.loads(calls[0]).get("status")
                if state.get("task_level") == "module":
                    initial = [json.loads(line) for line in calls if json.loads(line).get("candidate_index") == 0]
                    state["initial_evaluation_status"] = next((r["status"] for r in initial if r.get("status") in {"pass", "fail"}),
                                                              state["initial_evaluation_status"])
    except Exception as exc:
        state.update(execution_status="interrupted" if stop.is_set() else "error",
                     reason=redact(f"{type(exc).__name__}: {exc}", secrets))
    finally:
        if verification_service:
            verification_service.close()
        state.update(ended_at=time.time(), heartbeat_at=time.time())
        state["duration_seconds"] = round(elapsed_seconds(state), 3)
        if state["execution_status"] not in ACTIVE | {"interrupted"}:
            state["phase"] = "finished"
        atomic_json(path, state)
        with (directory / "process.md").open("a", encoding="utf-8") as stream:
            stream.write(f"\n\nExecution: {state['execution_status']}; evaluation: {state['evaluation_status']}.\n"
                         f"Reason: {state.get('reason', '')}\nVerification calls: {state['verification_calls']}\n")
    return 0 if state["execution_status"] == "completed" else 1
