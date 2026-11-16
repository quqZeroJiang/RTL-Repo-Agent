"""Lossless, explicitly opted-in storage; hashes always describe logical JSON.

References are local to one file. Legacy documents are returned unchanged.
This is deliberately separate from atomic_write_json (journals and protocols).
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re


STORAGE_VERSION = "rtl_shared_json_v1"
_REF, _LITERAL, _CONCAT = "$artifact_ref", "$artifact_literal", "$artifact_concat"


def _fragment_chunks(text):
    """Losslessly factor cumulative Stage5 snapshots into immutable fragments."""
    if "STAGE5_SUBTASK_BEGIN" not in text:
        return []
    pattern = r"(?ms)^// STAGE5_SUBTASK_BEGIN [^\n]*\n.*?^// STAGE5_SUBTASK_END [^\n]*(?:\n|$)"
    chunks, start = [], 0
    for match in re.finditer(pattern, text):
        if match.start() > start:
            chunks.append(text[start:match.start()])
        chunks.append(match.group())
        start = match.end()
    if start < len(text):
        chunks.append(text[start:])
    return chunks if len(chunks) > 1 else []


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def checksum(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def pack_artifact(value):
    counts, objects = Counter(), {}

    def inventory(item):
        if isinstance(item, (dict, list, str)):
            encoded = canonical(item)
            if len(encoded) >= 256:
                key = hashlib.sha256(encoded.encode()).hexdigest()
                counts[key] += 1
                objects[key] = item
            for child in item.values() if isinstance(item, dict) else item if isinstance(item, list) else ():
                inventory(child)
            if isinstance(item, str):
                for chunk in _fragment_chunks(item):
                    inventory(chunk)
    inventory(value)
    shared = {}

    def visit(item, defining=None):
        if not isinstance(item, (dict, list, str)):
            return item
        encoded = canonical(item)
        key = hashlib.sha256(encoded.encode()).hexdigest() if len(encoded) >= 256 else None
        if key != defining and counts[key] > 1:
            if key not in shared:
                shared[key] = None
                shared[key] = visit(objects[key], defining=key)
            return {_REF: key}
        if isinstance(item, dict):
            if len(item) == 1 and next(iter(item), None) in {_REF, _LITERAL, _CONCAT}:
                return {_LITERAL: deepcopy(item)}
            return {k: visit(v) for k, v in item.items()}
        if isinstance(item, str):
            chunks = _fragment_chunks(item)
            if chunks and any(counts[checksum(chunk)] > 1 and len(canonical(chunk)) >= 256 for chunk in chunks):
                return {_CONCAT: [visit(chunk) for chunk in chunks]}
        return [visit(v) for v in item] if isinstance(item, list) else item

    payload = visit(value)
    return {"artifact_encoding": STORAGE_VERSION, "logical_checksum": checksum(value),
            "payload": payload, "shared_values": shared}


def unpack_artifact(document):
    if not isinstance(document, dict) or "artifact_encoding" not in document:
        return document
    if document["artifact_encoding"] != STORAGE_VERSION:
        raise ValueError("Unsupported artifact storage version")
    shared = document.get("shared_values")
    if not isinstance(shared, dict) or "payload" not in document:
        raise ValueError("Malformed compact artifact")
    expanded, active = {}, set()
    remaining = 2_000_000

    def visit(item, depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 200:
            raise ValueError("Artifact expansion limit exceeded")
        if isinstance(item, dict):
            if set(item) == {_LITERAL}:
                return deepcopy(item[_LITERAL])
            if set(item) == {_CONCAT}:
                if not isinstance(item[_CONCAT], list):
                    raise ValueError("Malformed artifact string fragments")
                chunks = [visit(chunk, depth + 1) for chunk in item[_CONCAT]]
                if any(not isinstance(chunk, str) for chunk in chunks):
                    raise ValueError("Artifact string fragments must resolve to text")
                return "".join(chunks)
            if set(item) == {_REF}:
                key = item[_REF]
                if not isinstance(key, str) or key not in shared or key in active:
                    raise ValueError("Missing or cyclic artifact reference")
                if key not in expanded:
                    active.add(key)
                    value = visit(shared[key], depth + 1)
                    active.remove(key)
                    if checksum(value) != key:
                        raise ValueError("Artifact shared value checksum mismatch")
                    expanded[key] = value
                # Count expanded occurrences too, including cached definitions.
                value = deepcopy(expanded[key])
                remaining -= len(canonical(value)) // 16
                return value
            return {k: visit(v, depth + 1) for k, v in item.items()}
        return [visit(v, depth + 1) for v in item] if isinstance(item, list) else item

    result = visit(document["payload"])
    if remaining < 0 or checksum(result) != document.get("logical_checksum"):
        raise ValueError("Artifact logical checksum mismatch or expansion limit exceeded")
    return result


def artifact_loads(text):
    return unpack_artifact(json.loads(text))


def read_artifact(path):
    path = Path(path)
    value = artifact_loads(path.read_text(encoding="utf-8"))
    if isinstance(value, dict) and value.get("schema_version") == "stage5_checkpoint_ref_v1":
        root = next((parent for parent in path.absolute().parents if (parent / "run.json").is_file()), None)
        if root is None:
            raise ValueError("Checkpoint reference has no case root")
        module = value.get("module", "")
        if not module or Path(module).name != module or module in {".", ".."}:
            raise ValueError("Invalid checkpoint module")
        if not isinstance(value.get("bundle_path"), str) or not value["bundle_path"]:
            raise ValueError("Invalid checkpoint bundle path")
        bundle = (root / value["bundle_path"]).resolve()
        # Use the layout's actual store location; never trust a marker path.
        from .artifact_layout import ArtifactLayout
        allowed = (ArtifactLayout(root).directory(".stage5_generations") / module).resolve()
        target = bundle / f"{module}_checkpoint.json"
        if (not allowed.is_relative_to(root.resolve()) or not bundle.is_relative_to(allowed)
                or not target.resolve().is_relative_to(bundle)):
            raise ValueError("Checkpoint reference escapes generation storage")
        logical = artifact_loads(target.read_text(encoding="utf-8"))
        logical = {**logical, "bundle_path": value["bundle_path"]}
        if checksum(logical) != value.get("logical_checksum"):
            raise ValueError("Checkpoint reference checksum mismatch")
        return logical
    return value


def artifact_text(path):
    """JSON text for legacy Pydantic APIs; never used as the physical checksum."""
    return canonical(read_artifact(path))


def storage_enabled(path):
    for parent in Path(path).absolute().parents:
        marker = parent / "run.json"
        if marker.is_file():
            return json.loads(marker.read_text()).get("artifact_storage") == STORAGE_VERSION
    return False


def write_artifact(path, payload):
    path = Path(path)
    # Small indexes remain readable without an envelope. Never rewrite old runs
    # into the new representation, including resumes with legacy run markers.
    if storage_enabled(path):
        packed = pack_artifact(payload)
        if len(canonical(packed)) < len(canonical(payload)):
            from .module_planner.utils.artifact_store import atomic_write_text
            atomic_write_text(path, canonical(packed) + "\n")
            return
    from .module_planner.utils.artifact_store import atomic_write_json
    atomic_write_json(path, payload)
