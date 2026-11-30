"""Checkpoint continuation: stable spec identity and independent attempt files."""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import shutil

from .common import config_fingerprint, is_alive, read_json, tree_fingerprint
from .config import load_config


def validate_resume_config(previous: Path, current: dict) -> None:
    """Allow execution-budget changes while preserving experimental identity."""
    old = load_config(previous)
    def identity(value):
        value = deepcopy(value)
        for key in ("generation_contracts", "request_policy", "execution_policy"):
            value.get("rtl_module_planner", {}).pop(key, None)
        if not value.get("rtl_module_planner"):
            value.pop("rtl_module_planner", None)
        return config_fingerprint(value)
    # config_fingerprint masks credential-looking fields, including token limits.
    # Compare LLM parameters explicitly so changing max_tokens is not hidden.
    old_llm, new_llm = deepcopy(old["llm"]), deepcopy(current["llm"])
    old_llm.pop("api_key", None)
    new_llm.pop("api_key", None)
    if old_llm != new_llm or identity(old) != identity(current):
        raise ValueError("Resume requires the same model, inputs and planning settings; only credentials and generation/request/execution budgets may change. Start a new batch for other changes.")


def resume_source(record: dict) -> dict:
    if record["agent"] != "zerorepo":
        raise ValueError("Checkpoint-copy mode supports zerorepo only; omit --checkpoint to continue the original batch")
    directory = Path(record["directory"]).resolve()
    if not (directory / "workspace").is_dir():
        raise ValueError(f"Resume workspace missing: {directory / 'workspace'}")
    state = read_json(directory / "experiment.json")
    if any(is_alive(identity) for identity in [state.get("worker_identity"), state.get("agent_identity"), *state.get("descendants", [])]):
        raise ValueError(f"Workspace still has live experiment processes: {directory / 'workspace'}")
    # Do not copy an in-progress workspace, including a manually launched main.py
    # whose PID was never registered with the batch scheduler.
    expected = str(directory / "workspace")
    for proc in Path("/proc").glob("[0-9]*/cmdline"):
        if proc.parent.name == str(os.getpid()):
            continue
        try:
            argv = proc.read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        if "--rtl-output-dir" in argv and any(Path(arg).name == "main.py" for arg in argv if arg):
            index = argv.index("--rtl-output-dir")
            if index + 1 < len(argv) and str(Path(argv[index+1]).resolve()) == expected:
                raise ValueError(f"Workspace is still running in PID {proc.parent.name}: {expected}")
    spec = Path(state.get("resume_spec_path") or directory / "input/rtl_dataset" / record["task"] / record["spec_name"]).resolve()
    allowed = {(Path(attempt) / "input/rtl_dataset" / record["task"]).resolve() for attempt in record["attempts"]}
    descriptor = read_json(Path(record["task_descriptor"]))
    if spec.name != record["spec_name"] or spec.parent not in allowed or tree_fingerprint(spec.parent) != descriptor["input_fingerprint"]:
        raise ValueError(f"Resume input snapshot changed or is outside this experiment: {spec}")
    return {"directory": str(directory), "spec": str(spec)}


def copy_resume_workspace(source: Path, destination: Path) -> None:
    def ignore(directory, names):
        ignored = {name for name in names if name in {"obj_dir", "__pycache__", ".pytest_cache"}}
        for name in set(names) - ignored:
            if (Path(directory) / name).is_symlink():
                raise ValueError(f"Resume workspace contains a symlink; refusing an alias to old files: {Path(directory) / name}")
        return ignored
    # Never hard-link mutable RTL/checkpoints back into the source attempt.
    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=ignore)
