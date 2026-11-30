"""Call the dataset's original verify_system contract in a separate process."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import traceback
import types

from .common import atomic_json, digest, read_json, tree_fingerprint


def load_verifier(path: Path):
    # Do not create __pycache__ in the input snapshot. Register during exec for
    # verifiers that use dataclasses/type annotations at module scope.
    name = "_rtl_experiment_verify_" + digest(str(path))[:16]
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    finally:
        sys.modules.pop(name, None)
    if not callable(getattr(module, "verify_system", None)):
        raise ValueError(f"Verifier must expose verify_system(generated_dir): {path}")
    return module


def inspect_task(task: dict, settings: dict) -> dict:
    """Read-only preflight. Capture external oracle paths before relocating input."""
    if task.get("benchmark") == "realbench":
        from .realbench import inspect, validate_snapshot
        if task.get("oracle_snapshot"):
            validate_snapshot(task)
            return {"errors": [], "calibration_status": "pending_revalidation",
                    "reference_dir": task["oracle_snapshot"], "reference_files": {}}
        return inspect(task)
    module = load_verifier(Path(task["verifier"]))
    required = []
    explicit_reference = settings.get("tasks", {}).get(task["name"], {}).get("reference_dir")
    reference = Path(explicit_reference or getattr(module, "SYSTEM_TEST_DIR", task["directory"])).resolve()
    external_names = list(getattr(module, "GOLDEN_REF_FILES", ()))
    external_names += list(getattr(module, "CANONICAL_HEADERS", ()))
    for field in ("CANONICAL_HEADER", "STIMULUS_FILE"):
        if getattr(module, field, None):
            external_names.append(getattr(module, field))
    if not explicit_reference and external_names and any(not (reference / name).is_file() for name in external_names):
        # Legacy dataset scripts derive REALBENCH_ROOT from __file__, which
        # changes when copied here. Rebase that same resource layout only when
        # the configured RealBench root contains every required oracle file.
        try:
            relative = reference.relative_to(Path(module.REALBENCH_ROOT).resolve())
            candidate = Path(settings["reference_root"]).expanduser().resolve() / relative
            if all((candidate / name).is_file() for name in external_names):
                reference = candidate
        except (AttributeError, KeyError, ValueError):
            pass
    required.extend(reference / name for name in external_names)
    if getattr(module, "TESTBENCH_FILE", None):
        base = Path(getattr(module, "SCRIPT_DIR", reference))
        required.append(base / module.TESTBENCH_FILE)
    if getattr(module, "TB", None):
        required.append(Path(task["verifier"]).parent / module.TB)
    missing = [str(path) for path in required if not path.is_file()]
    # Only genuinely external files belong here; public input is hashed as a tree.
    root = Path(task["directory"]).resolve()
    refs = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in required if path.is_file() and not path.resolve().is_relative_to(root)}
    return {"reference_dir": str(reference), "reference_files": refs,
            "errors": ["Missing verification resource: " + p for p in missing]}


def prepare_module(descriptor: dict):
    root = Path(descriptor["snapshot"])
    if tree_fingerprint(root) != descriptor["input_fingerprint"]:
        raise ValueError("Original verification input snapshot changed")
    for name, expected in descriptor.get("reference_files", {}).items():
        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"External verification resource changed: {name}")
    module = load_verifier(Path(descriptor["verifier"]))
    # Adapt paths/build parallelism only, never comparison logic or DUT sources.
    if hasattr(module, "SYSTEM_TEST_DIR"):
        module.SYSTEM_TEST_DIR = descriptor["reference_dir"]
    if descriptor.get("toolchain_bin") and hasattr(module, "CONDA_REALBENCH_BIN"):
        module.CONDA_REALBENCH_BIN = descriptor["toolchain_bin"]
    flags = list(getattr(module, "VERILATOR_FLAGS", []))
    for i, flag in enumerate(flags[:-1]):
        if flag == "-j":
            flags[i + 1] = "1"
    if flags:
        module.VERILATOR_FLAGS = flags
    return module


def verify(descriptor_path: Path, generated_dir: Path, output: Path) -> dict:
    descriptor = read_json(descriptor_path)
    if descriptor.get("verification_queue"):
        from .verification_service import request_verify
        return request_verify(descriptor, generated_dir, output)
    if descriptor.get("repair_budget_dir"):
        from .repair_budget import verify_submission
        return verify_submission(Path(descriptor["repair_budget_dir"]), generated_dir, output,
                                 lambda source, destination: _verify_unbudgeted(descriptor_path, source, destination))
    return _verify_unbudgeted(descriptor_path, generated_dir, output)


def _verify_unbudgeted(descriptor_path: Path, generated_dir: Path, output: Path) -> dict:
    """The caller sets cwd=output. No process-global chdir in the scheduler."""
    descriptor = read_json(descriptor_path)
    output.mkdir(parents=True, exist_ok=True)
    if descriptor.get("benchmark") == "realbench":
        from .realbench import simulate, finish
        try:
            calibration = descriptor.get("calibration", {})
            if calibration.get("status") != "pass":
                raise ValueError("RealBench original implementation calibration has not passed")
            return simulate(descriptor, generated_dir, output)
        except Exception as exc:
            return finish({"status": "tool_error", "passed": False, "failure_kind": "verification_environment",
                           "top_module": descriptor["top_module"], "message": f"{type(exc).__name__}: {exc}"}, output)
    result = {"status": "tool_error", "passed": False, "message": "",
              "input_fingerprint": descriptor["input_fingerprint"], "source_dir": str(generated_dir),
              "output_dir": str(output)}
    kept = []
    original_temp = tempfile.TemporaryDirectory

    class KeepTemporaryDirectory:
        def __init__(self, *args, **kwargs):
            # Old verifiers otherwise delete all useful build/log/wave evidence.
            kwargs["dir"] = str(output)
            self.name = tempfile.mkdtemp(*args, **kwargs)
            kept.append(Path(self.name))

        def __enter__(self):
            return self.name

        def __exit__(self, *args):
            return False

        def cleanup(self):
            pass

    with (output / "verifier_stdout.log").open("w", encoding="utf-8") as stdout, \
            (output / "verifier_stderr.log").open("w", encoding="utf-8") as stderr, \
            redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            if not generated_dir.is_dir() or not any(generated_dir.rglob("*.v")) and not any(generated_dir.rglob("*.sv")):
                result.update(status="fail", message="Agent produced no RTL files")
            else:
                module = prepare_module(descriptor)
                tempfile.TemporaryDirectory = KeepTemporaryDirectory
                answer = module.verify_system(str(generated_dir))
                if not isinstance(answer, tuple) or len(answer) != 2 or not isinstance(answer[0], bool):
                    raise ValueError("verify_system must return (bool, message)")
                passed, message = answer
                result.update(status="pass" if passed else "fail", passed=passed, message=str(message))
                # New dataset scripts expose structured tool-vs-design outcomes.
                detail = read_json(output / "result.json", {})
                if detail.get("status") in {"tool_error", "compile_timeout", "simulation_timeout"}:
                    result.update(status="tool_error", passed=False)
                result["verifier_status"] = detail.get("status")
                if not detail and not passed:
                    text = str(message).lower()
                    if any(marker in text for marker in ("not found", "file missing", "no such file", "timeout", "timed out")):
                        result["status"] = "tool_error"
        except Exception as exc:
            result.update(status="tool_error", message=f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
        finally:
            tempfile.TemporaryDirectory = original_temp
    for directory in kept:
        wave = next(directory.rglob("wave.vcd"), None)
        if wave and not (output / "wave.vcd").exists():
            shutil.copy2(wave, output / "wave.vcd")
    result["source_fingerprint"] = tree_fingerprint(generated_dir) if generated_dir.is_dir() else None
    atomic_json(output / "evaluation.json", result)
    return result


def write_launcher(path: Path, descriptor: Path, python: str, script: Path, history: Path) -> None:
    """Public CLI and ZeroRepo verify_system entrypoints share the same adapter."""
    source = f'''# Generated experiment verification entrypoint; do not edit.
import json
from pathlib import Path
import subprocess
import shutil
import tempfile
import time

def verify_system(generated_dir):
    output = Path(tempfile.mkdtemp(prefix="check-", dir={str(history)!r}))
    command = [{python!r}, {str(script)!r}, "_verify", {str(descriptor)!r}, str(Path(generated_dir).resolve()), str(output)]
    process = subprocess.run(command, cwd=output)
    result_path = output / "evaluation.json"
    result = json.loads(result_path.read_text()) if result_path.is_file() else {{"status": "tool_error", "message": "Verifier exited without a result"}}
    record = {{"time": time.time(), "status": result["status"], "output": str(output),
               "source_fingerprint": result.get("source_fingerprint"), "cached": result.get("cached", False),
               "candidate_index": result.get("candidate_index"), "repair_rounds_used": result.get("repair_rounds_used")}}
    if not result.get("budget_managed"):
        with (Path({str(history)!r}) / "calls.jsonl").open("a") as stream:
            stream.write(json.dumps(record) + "\\n")
    # Existing ZeroRepo reviewers consume evidence in their own working dir.
    work = Path.cwd().resolve()
    for name in ("wave.vcd", "trace_report.json", "result.json", "evaluation.json", "source_manifest.json", "tb.sv", "compile.log", "sim.log", "compile_output.json", "sim_output.json"):
        source = output / name
        if not source.is_file() and work != output:
            (work / name).unlink(missing_ok=True)
        if source.is_file() and work != output:
            shutil.copy2(source, work / name)
    return process.returncode == 0 and result["status"] == "pass", result.get("message", "") + "\\nArtifacts: " + str(output)

if __name__ == "__main__":
    import sys
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python verify.py <generated-rtl-directory>")
    passed, message = verify_system(sys.argv[1])
    print(message)
    print("PASS" if passed else "FAIL")
    raise SystemExit(0 if passed else 1)
'''
    path.parent.mkdir(parents=True, exist_ok=True)
    history.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
