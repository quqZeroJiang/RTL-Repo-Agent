"""Persistence, credential handling and Linux process identities."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import tempfile
import time

from zerorepo.config.environment import expand_environment as expand

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/run_rtl_experiments.py"
ACTIVE = {"starting", "running", "verifying"}
SECRET_FIELD = re.compile(r"api[_-]?key|password|secret|credential|authorization|auth_token|access_token|refresh_token|^token$", re.I)


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def config_fingerprint(value) -> str:
    def mask(item):
        if isinstance(item, dict):
            return {key: "<credential>" if SECRET_FIELD.search(str(key)) else mask(val) for key, val in item.items()}
        if isinstance(item, list):
            return [mask(val) for val in item]
        return item
    return digest(mask(value))


def slug(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._-")[:100] or "model"
    # Keep ordinary model names readable; transformed names cannot collide.
    return safe if safe == value else safe + "_" + digest(value)[:10]


def protect_config(value, path=(), secrets=None):
    """Replace credentials with run-only env references, never serialized values."""
    if secrets is None:
        secrets = {}
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            location = (*path, str(key))
            if SECRET_FIELD.search(str(key)) and item not in (None, "", {}, []):
                if not isinstance(item, (str, int, float)):
                    result[key] = protect_config(item, location, secrets)[0]
                    continue
                name = "RTL_EXPERIMENT_SECRET_" + digest(location)[:16].upper()
                secrets[name] = str(item)
                result[key] = "${" + name + "}"
            else:
                result[key] = protect_config(item, location, secrets)[0]
        return result, secrets
    if isinstance(value, list):
        return [protect_config(v, (*path, str(i)), secrets)[0] for i, v in enumerate(value)], secrets
    return value, secrets


def redact(text: str, secrets) -> str:
    for value in sorted(set(secrets), key=len, reverse=True):
        if value:
            text = text.replace(value, "<redacted>")
    return text


def tree_fingerprint(root: Path) -> str:
    entries = []
    for file in sorted(root.rglob("*")):
        if file.is_symlink():
            raise ValueError(f"Input snapshot must not contain symlinks: {file}")
        if file.is_file() and "__pycache__" not in file.parts:
            entries.append((str(file.relative_to(root)), hashlib.sha256(file.read_bytes()).hexdigest()))
    return digest(entries)


def process_identity(pid: int | None = None) -> dict:
    pid = pid or os.getpid()
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rindex(")") + 2:].split()
        return {"pid": pid, "start_ticks": fields[19], "host": socket.gethostname(),
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "state": fields[0]}
    except (OSError, ValueError, IndexError):
        return {"pid": pid, "start_ticks": None, "host": socket.gethostname(), "state": "missing"}


def is_alive(identity: dict | None) -> bool:
    if not identity or not identity.get("start_ticks"):
        return False
    current = process_identity(identity["pid"])
    return current.get("state") not in {"missing", "Z", "X"} and all(
        current.get(key) == identity.get(key) for key in ("host", "boot_id", "start_ticks"))


def descendants(pid: int) -> list[dict]:
    children = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = path.read_text()
            fields = text[text.rindex(")") + 2:].split()
            children.setdefault(int(fields[1]), []).append(int(path.parent.name))
        except (OSError, ValueError, IndexError):
            continue
    result, pending = [], [pid]
    while pending:
        for child in children.get(pending.pop(), []):
            result.append(process_identity(child))
            pending.append(child)
    return result


def terminate_tree(identity: dict, grace: float = 3) -> None:
    """Include descendants that start their own process sessions (e.g. Verilator)."""
    if not is_alive(identity):
        return
    targets = list(reversed(descendants(identity["pid"]))) + [identity]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for target in targets:
            if is_alive(target):
                try:
                    os.kill(target["pid"], sig)
                except ProcessLookupError:
                    pass
        if sig == signal.SIGTERM:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and any(is_alive(t) for t in targets):
                time.sleep(0.05)
