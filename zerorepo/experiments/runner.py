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


def copy_inputs(source: Path, destination: Path) -> None:
    tree_fingerprint(source)  # Reject symlink escapes before copytree follows one.
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def create_batch(config_path: Path, config: dict, tasks: dict, agents: list[str], repeats: int,
                 concurrency: int, output: Path, preflight: dict, interval: float,
                 stall_seconds: float, timeout: float | None) -> tuple[Path, dict]:
    batch_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    batch = output / "_batches" / batch_id
    batch.mkdir(parents=True)
    frozen, credentials = protect_config(config)
    (batch / "config.yaml").write_text(yaml.safe_dump(frozen, allow_unicode=True), encoding="utf-8")
    model = config["llm"]["model"]
    descriptors = {}
    for name, task in tasks.items():
        snapshot = batch / "inputs" / name
        copy_inputs(Path(task["directory"]), snapshot)
        desc = {**task, **preflight["tasks"][name], "snapshot": str(snapshot),
                "verifier": str(snapshot / "verify_test" / Path(task["verifier"]).name),
                "input_fingerprint": tree_fingerprint(snapshot), "toolchain_bin": preflight["toolchain_bin"]}
        descriptor_path = batch / "tasks" / (name + ".json")
        atomic_json(descriptor_path, desc)
        descriptors[name] = str(descriptor_path)
    manifest = {"schema_version": 1, "batch_id": batch_id, "created_at": time.time(),
                "output_root": str(output), "config_source": str(config_path), "config_fingerprint": config_fingerprint(config),
                "config": str(batch / "config.yaml"), "model": model, "model_directory": slug(model),
                "concurrency_per_task": concurrency, "poll_interval": interval, "stall_seconds": stall_seconds,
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
    atomic_json(batch / "manifest.json", manifest)
    return batch, credentials


def make_attempt(batch: Path, manifest: dict, record: dict, config: dict, preflight: dict) -> None:
    attempt = len(record["attempts"]) + 1
    directory = (Path(manifest["output_root"]) / manifest["model_directory"] / record["agent"] /
                 manifest["batch_id"] / record["task"] / f"run_{record['repeat']:03d}" / f"attempt_{attempt:03d}")
    directory.mkdir(parents=True, exist_ok=False)
    for name in ("workspace/rtl", "logs", "runtime", "input/rtl_dataset", "verification"):
        (directory / name).mkdir(parents=True, exist_ok=True)
    descriptor = read_json(Path(record["task_descriptor"]))
    copy_inputs(Path(descriptor["snapshot"]), directory / "input/rtl_dataset" / record["task"])
    errors = preflight["agents"][record["agent"]]["errors"] + preflight["tasks"][record["task"]]["errors"]
    state = {key: record[key] for key in ("run_id", "task", "agent", "repeat", "task_descriptor", "spec_name", "verifier_name")}
    state.update({"batch_id": manifest["batch_id"], "model": manifest["model"], "attempt": attempt,
                  "directory": str(directory), "config": str(batch / "config.yaml"),
                  "python": python_binary(config), "toolchain_bin": preflight["toolchain_bin"],
                  "input_fingerprint": descriptor["input_fingerprint"],
                  "cli_version": preflight["agents"][record["agent"]].get("version"),
                  "agent_binary": preflight["agents"][record["agent"]].get("executable"),
                  "execution_status": "blocked" if errors else "queued", "evaluation_status": "not_run",
                  "reason": "; ".join(errors), "created_at": time.time(), "heartbeat_at": None,
                  "verification_calls": 0, "reported_repair_rounds": None})
    atomic_json(directory / "experiment.json", state)
    (directory / "process.md").write_text(f"# {state['model']} / {state['agent']} / {state['task']}\n\n"
        f"Run: {state['repeat']}; attempt: {attempt}.\n\n", encoding="utf-8")
    record["directory"] = str(directory)
    record["attempts"].append(str(directory))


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
        states.append(observed_state(state, controller, time.time(), manifest["poll_interval"], manifest["stall_seconds"]))
    return manifest, states


def write_summary(batch: Path) -> list[dict]:
    manifest, states = batch_states(batch)
    summary = {"batch_id": manifest["batch_id"], "updated_at": time.time(), "total": len(states),
               "execution_counts": dict(Counter(s["execution_status"] for s in states)),
               "evaluation_counts": dict(Counter(s["evaluation_status"] for s in states)), "runs": states}
    atomic_json(batch / "summary.json", summary)
    fields = ["run_id", "model", "agent", "task", "repeat", "attempt", "execution_status", "evaluation_status",
              "duration_seconds", "exit_code", "reason", "verification_calls", "reported_repair_rounds", "directory"]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(states)
    fd, temporary = tempfile.mkstemp(prefix=".summary-", dir=batch)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(stream.getvalue())
    os.replace(temporary, batch / "summary.csv")
    return states


def schedule(batch: Path, credentials: dict, *, lock_held: bool = False) -> int:
    with nullcontext() if lock_held else controller_lock(batch):
        manifest = read_json(batch / "manifest.json")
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
            for record in manifest["runs"]:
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
                    for record in manifest["runs"]:
                        path = Path(record["directory"]) / "experiment.json"
                        state = read_json(path)
                        if state["execution_status"] == "queued":
                            state.update(execution_status="cancelled", reason="Cancelled before launch")
                            atomic_json(path, state)
                    break
                counts = Counter(read_json(path)["task"] for _, path, _ in active.values())
                pending = False
                for record in manifest["runs"]:
                    path = Path(record["directory"]) / "experiment.json"
                    state = read_json(path)
                    if state["execution_status"] != "queued":
                        continue
                    pending = True
                    if counts[state["task"]] >= manifest["concurrency_per_task"]:
                        continue
                    state.update(execution_status="starting", started_at=time.time(), last_activity_at=time.time())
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
        with target.open("w", encoding="utf-8") as stream:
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
    try:
        while process.poll() is None:
            for child in descendants(process.pid):
                known[(child["pid"], child.get("start_ticks"))] = child
            state.update(heartbeat_at=time.time(), last_activity_at=max(state.get("last_activity_at", 0), _activity(directory), stream_activity[0]),
                         descendants=list(known.values()))
            atomic_json(path, state)
            if stop.is_set() or timeout is not None and time.monotonic() - started >= timeout:
                reason = "interrupted" if stop.is_set() else "timed_out"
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
    state.update(native_status=status, reported_models=sorted(models), native_usage=usage)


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
        useful = [line for line in errors if line not in {"❌ ZeroRepo execution failed", "ZeroRepo execution failed"}]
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
    try:
        config = load_config(Path(state["config"]))
        _, credentials = protect_config(config)
        secrets = list(credentials.values())
        launch = adapters.prepare(state, config)
        state.update(command=launch["command"], unmapped_parameters=launch["unmapped_parameters"],
                     llm=protect_config(config["llm"])[0], execution_status="running")
        atomic_json(path, state)
        if stop.is_set():
            state.update(execution_status="interrupted", reason="Cancelled before agent launch")
            return 130
        budget = manifest["timeout_seconds"]
        remaining = None if budget is None else max(0, budget - (time.time() - state["started_at"]))
        if remaining == 0:
            state.update(execution_status="timed_out", reason="Time limit reached before agent launch")
            return 1
        code, reason = run_process(launch["command"], state=state, path=path, environment=launch["env"],
            stdin=launch["stdin"], stop=stop, timeout=remaining, prefix="", secrets=secrets)
        if stop.is_set() and not reason:
            reason = "interrupted"
        state.update(exit_code=code)
        native_result(state, secrets)
        if state["agent"] == "zerorepo":
            generated = directory / "workspace/generate/rtl"
            if generated.is_dir():
                shutil.copytree(generated, directory / "workspace/rtl", dirs_exist_ok=True)
        if reason or code < 0:
            state.update(execution_status=reason or "interrupted", reason=f"Agent stopped: exit={code}")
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
        has_rtl = any(p.is_file() for suffix in ("*.v", "*.sv") for p in rtl_dir.rglob(suffix))
        if not has_rtl:
            state["failure_phase"] = "startup" if code != 0 else "generation"
            if state["execution_status"] == "completed":
                state.update(execution_status="error", reason="Agent exited without producing RTL; verification was not run")
        if not reason and not stop.is_set() and has_rtl:
            final = directory / "verification/final"
            copy_inputs(directory / "workspace/rtl", final / "rtl")
            output = final / "result"
            output.mkdir()
            execution_status = state["execution_status"]
            state["execution_status"] = "verifying"
            atomic_json(path, state)
            remaining = None
            if manifest["timeout_seconds"] is not None:
                remaining = max(0, manifest["timeout_seconds"] - (time.time() - state["started_at"]))
            _, verification_reason = run_process([state["python"], str(SCRIPT), "_verify", state["task_descriptor"],
                str(final / "rtl"), str(output)], state=state, path=path, environment=launch["env"], stdin=None,
                stop=stop, timeout=remaining, prefix="verification_", secrets=secrets)
            evaluation = read_json(output / "evaluation.json", {})
            state.update(execution_status=verification_reason or execution_status,
                         evaluation_status=evaluation.get("status", "tool_error"),
                         evaluation_file=str(output / "evaluation.json"))
            if verification_reason:
                state["reason"] = "Final verification " + verification_reason
        history = directory / "verification/history/calls.jsonl"
        if history.is_file():
            state["verification_calls"] = len(history.read_text().splitlines())
    except Exception as exc:
        state.update(execution_status="interrupted" if stop.is_set() else "error",
                     reason=redact(f"{type(exc).__name__}: {exc}", secrets))
    finally:
        state.update(ended_at=time.time(), heartbeat_at=time.time())
        state["duration_seconds"] = round(state["ended_at"] - state["started_at"], 3)
        atomic_json(path, state)
        with (directory / "process.md").open("a", encoding="utf-8") as stream:
            stream.write(f"\n\nExecution: {state['execution_status']}; evaluation: {state['evaluation_status']}.\n"
                         f"Reason: {state.get('reason', '')}\nVerification calls: {state['verification_calls']}\n")
    return 0 if state["execution_status"] == "completed" else 1
