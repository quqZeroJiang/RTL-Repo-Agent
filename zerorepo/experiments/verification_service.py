"""A file-queue bridge from sandboxed agents to the worker-owned verifier.

Only the worker writes the external budget ledger. Agent children submit frozen
RTL in their writable history directory; no network access is required.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import threading
import time
import uuid

from .common import SCRIPT, atomic_json, process_identity, read_json, terminate_tree
from .repair_budget import capture, save_result, verify_submission


def request_verify(descriptor: dict, source: Path, output: Path) -> dict:
    queue = Path(descriptor["verification_queue"])
    output.mkdir(parents=True, exist_ok=True)
    submitted = output / "submitted_rtl"
    capture(source, submitted)
    request = queue / (uuid.uuid4().hex + ".json")
    atomic_json(request, {"source": str(submitted.resolve()), "output": str(output.resolve())})
    started = time.time()
    while True:
        response = read_json(request.with_suffix(".done"), {})
        if response:
            return read_json(output / "evaluation.json", response)
        if (queue / "stopped.json").is_file():
            break
        heartbeat = read_json(queue / "heartbeat.json", {}).get("time", started)
        if time.time() - heartbeat > 120:
            break
        time.sleep(.05)
    result = {"status": "tool_error", "passed": False, "failure_kind": "verification_service",
              "message": "Framework verification service stopped or timed out"}
    save_result(output, result)
    return result


class ModuleVerificationService:
    def __init__(self, state: dict, environment: dict | None = None):
        self.state = state
        self.environment = environment
        descriptor = read_json(Path(state["task_descriptor"]))
        self.queue = Path(descriptor["verification_queue"])
        self.history = (Path(state["directory"]) / "verification/history").resolve()
        self.budget = Path(state["repair_budget_dir"])
        self.stop = threading.Event()
        self.process_lock = threading.Lock()
        self.process = None
        self.last_heartbeat = 0.0
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.queue.mkdir(parents=True, exist_ok=True)
        (self.queue / "stopped.json").unlink(missing_ok=True)
        (self.queue / "environment_error.json").unlink(missing_ok=True)
        atomic_json(self.queue / "heartbeat.json", {"time": time.time()})
        self.thread.start()
        return self

    def _heartbeat(self):
        # A 120s liveness window does not need an fsync on every queue poll.
        # Slow WSL disks otherwise turn five idle verifiers into heavy I/O.
        now = time.monotonic()
        if now - self.last_heartbeat >= 5:
            atomic_json(self.queue / "heartbeat.json", {"time": time.time()})
            self.last_heartbeat = now

    def close(self):
        self.stop.set()
        with self.process_lock:
            if self.process and self.process.poll() is None:
                terminate_tree(process_identity(self.process.pid), grace=.2)
        self.thread.join(timeout=10)
        atomic_json(self.queue / "stopped.json", {"stopped": True})

    def _verify(self, source: Path, output: Path) -> dict:
        argv = [self.state["python"], str(SCRIPT), "_verify", self.state["final_task_descriptor"],
                str(source), str(output)]
        with (output / "service_stdout.log").open("w") as stdout, (output / "service_stderr.log").open("w") as stderr:
            with self.process_lock:
                if self.stop.is_set():
                    return {"status": "tool_error", "passed": False, "message": "Verification service stopped"}
                self.process = subprocess.Popen(argv, stdout=stdout, stderr=stderr, start_new_session=True,
                                                env=self.environment)
                process = self.process
            try:
                while process.poll() is None:
                    self._heartbeat()
                    self.stop.wait(.25)
            finally:
                with self.process_lock:
                    self.process = None
        if self.stop.is_set():
            return {"status": "tool_error", "passed": False, "failure_kind": "verification_interrupted",
                    "message": "Verification interrupted by worker shutdown; resume may recheck the same candidate"}
        return read_json(output / "evaluation.json", {"status": "tool_error", "passed": False,
                         "message": "Framework verifier exited without a result"})

    def _serve(self):
        while not self.stop.is_set():
            self._heartbeat()
            for request in sorted(self.queue.glob("*.json")):
                if request.name in {"heartbeat.json", "environment_error.json", "stopped.json"}:
                    continue
                if self.stop.is_set():
                    break
                if request.name == "stopped.json" or request.is_symlink():
                    continue
                output = None
                try:
                    data = read_json(request)
                    output, source = Path(data["output"]).resolve(), Path(data["source"]).resolve()
                    if output.parent != self.history or source != output / "submitted_rtl":
                        output = None
                        raise ValueError("Verification requests must use this attempt's history and submitted RTL")
                    result = verify_submission(self.budget, source, output, self._verify)
                except Exception as exc:
                    result = {"status": "tool_error", "passed": False, "failure_kind": "verification_service",
                              "message": f"{type(exc).__name__}: {exc}"}
                    if output is not None:
                        save_result(output, result)
                if self.state.get("task_level") == "module" and result.get("status") == "tool_error":
                    atomic_json(self.queue / "environment_error.json", result)
                atomic_json(request.with_suffix(".done"), {"status": result["status"], "message": result.get("message", "")})
                request.unlink(missing_ok=True)
            self.stop.wait(.05)
