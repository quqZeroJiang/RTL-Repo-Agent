"""Bounded model views backed by complete, private, addressable tool evidence."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def compact_result(root, result, *, kind, revision, journal=None):
    raw = encode(result)
    if len(raw) <= 8000:
        return result
    envelope = {"kind": kind, "revision": revision, "result": result}
    text = encode(envelope)
    identity = "tool_" + hashlib.sha256(text.encode()).hexdigest()
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{identity}.json"
    if path.is_symlink():
        raise ValueError("Tool evidence cannot be a symlink")
    if not path.exists():
        from zerorepo.rtl_impl.module_planner.utils.artifact_store import atomic_write_text
        atomic_write_text(path, text)
        path.chmod(0o600)
    omitted = {}
    def view(item, location=""):
        if isinstance(item, dict):
            return {k: view(v, location + "/" + k) for k, v in item.items()}
        if isinstance(item, list):
            if len(item) > 3:
                omitted[location] = {"total_items": len(item), "displayed_items": 3}
            return [view(v, location + f"/{i}") for i, v in enumerate(item[:3])]
        if isinstance(item, str) and len(item) > 600:
            omitted[location] = {"total_chars": len(item), "displayed_chars": 600}
            return item[:600]
        return deepcopy(item)
    projected = view(result)
    projected.update(evidence_id=identity, evidence_revision=revision, detail="summary",
                     omitted=omitted, raw_characters=len(raw),
                     expand_hint="read_debug_evidence(evidence_id, offset, max_chars) returns complete JSON pages.")
    if journal is not None:
        journal.append_jsonl("tool_view_usage.jsonl", {"kind": kind, "evidence_id": identity,
            "raw_characters": len(raw), "returned_characters": len(encode(projected))})
    return projected


def read_result(root, evidence_id, offset=0, max_chars=12000, *, revision=None):
    if not re.fullmatch(r"tool_[0-9a-f]{64}", evidence_id or ""):
        return {"status": "invalid_evidence_id"}
    path = Path(root) / f"{evidence_id}.json"
    if path.is_symlink() or not path.is_file():
        return {"status": "evidence_not_found"}
    text = path.read_text()
    if "tool_" + hashlib.sha256(text.encode()).hexdigest() != evidence_id:
        return {"status": "evidence_checksum_mismatch"}
    data = json.loads(text)
    raw = encode(data["result"])
    offset, max_chars = max(0, int(offset)), max(1, min(int(max_chars), 60000))
    end = min(len(raw), offset + max_chars)
    return {"status": "ok", "evidence_id": evidence_id, "evidence_revision": data["revision"],
            "stale": revision is not None and revision != data["revision"], "kind": data["kind"],
            "content": raw[offset:end], "offset": offset, "total_chars": len(raw),
            "next_offset": end if end < len(raw) else None}
