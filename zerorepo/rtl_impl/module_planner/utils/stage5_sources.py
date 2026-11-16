"""Stable generation inputs and verifiable evidence for legacy checkpoints."""
from __future__ import annotations
from zerorepo.rtl_impl.compact_artifacts import read_artifact


from zerorepo.rtl_impl.artifact_layout import LAYOUT_VERSION, ArtifactLayout, artifact_path, artifact_dir

import copy
import json
from pathlib import Path
import re

from pydantic import BaseModel
from zerorepo.rtl_impl.port_contracts import ansi_module_ports, normalize_width

from .local_repair import fingerprint


SOURCE_VERSION = "stage5_source_v2"


def task_binding_view(bundle, task_id, *, child_interfaces=None):
    """Conservative dependency projection; unknown coverage keeps all bindings."""
    authority = bundle.child_interfaces if child_interfaces is None else child_interfaces
    if bundle.refinement_status != "complete":
        return [s.model_dump() for s in bundle.symbols], copy.deepcopy(authority)
    selected = [s for s in bundle.symbols if s.declaration_owner == task_id or s.driver_owner == task_id
                or task_id in s.consumers or s.direction != "internal"]
    task = next(t for t in bundle.tasks if t.task_id == task_id)
    text = json.dumps(task.model_dump(), ensure_ascii=False)
    names = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_$]*\b", text))
    selected = [s for s in bundle.symbols if s in selected or s.name in names]
    connections = [c for c in bundle.connections if c.task_id == task_id]
    children = {c.module for c in connections}
    if children - {c.get("module") for c in authority}:
        return [s.model_dump() for s in bundle.symbols], copy.deepcopy(authority)
    # An instance without fixed connections is not safely scopeable.
    interfaces = authority if task.process_kind == "instance" and not children else [
        c for c in authority if c.get("module") in children]
    return [s.model_dump() for s in selected], copy.deepcopy(interfaces)


def task_prompt_context(payload):
    """Share repeated obligation/state provenance in the model's reading view.

    Canonical tasks and source fingerprints continue to contain their complete
    SourceEvidence. All quotes remain present once under the existing EV IDs.
    """
    from .evidence import deduplicate_evidence
    value = deduplicate_evidence(payload)
    if value.get("evidence"):
        value["source_context"] = (
            "Resolve source_refs entries containing evidence_ref through the evidence dictionary by EV ID. "
            "These are reading references only; every complete original quote and location is retained there. "
            "Task effects, access roles and clock/reset/protocol/timing requirements remain mandatory.")
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) >= len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))):
        return copy.deepcopy(payload)
    return value


def json_value(value):
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return copy.deepcopy(value)


def stable_planning_context(context):
    value = copy.deepcopy(context or {})
    module = value.get("module", {})
    for key in ("actual_path", "implementation_status"):
        module.pop(key, None)
    value["code_interface"] = []
    children = []
    for child in value.get("child_code_interfaces") or []:
        ports = [{"name": port.get("name"), "direction": port.get("direction"),
                  "width": normalize_width(str(port.get("width") or "1"))}
                 for port in child.get("ports") or []]
        children.append({"module": child.get("module"), "ports": sorted(ports, key=lambda p: p.get("name", ""))})
    value["child_code_interfaces"] = sorted(children, key=lambda c: c.get("module") or "")
    return value


def stage5_prompt_context(context):
    """Keep unique KG relationships; authoritative spec bodies live in sidecars.

    Do this before the renderer budgets interfaces, so redundant provenance and
    relevance prose do not displace child ports. The original KG stays intact
    for legacy evidence; v2 fingerprints use complete structured sources.
    """
    value = stable_planning_context(context)
    for item in value.get("specs") or []:
        relation = item.get("relation") or {}
        item["relation"] = {"local_ref": relation["local_ref"]} if "local_ref" in relation else {}
        item["fragment"] = {}
    return value


def compact_stage5_interfaces(prompt_json, child_interfaces):
    """Encode complete authoritative ports compactly, without dropping names."""
    if not prompt_json:
        return ""
    try:
        payload = json.loads(prompt_json)
    except (TypeError, ValueError):
        return prompt_json  # Preserve injected custom renderers' existing format.
    if not isinstance(payload, dict) or payload.get("schema_version") != "stage5_planning_context_v1":
        return prompt_json
    payload["schema_version"] = "stage5_planning_context_v2"
    payload["port_fields"] = ["name", "direction", "width"]
    payload["child_code_interfaces"] = [{"module": child["module"],
        "ports": [[p["name"], p["direction"], p["width"]] for p in child["ports"]]}
        for child in child_interfaces]
    omitted = dict(payload.get("omitted_count") or {})
    for key in ("child_ports", "child_interfaces"):
        omitted.pop(key, None)  # These are restored from complete source contracts.
    if omitted:
        payload["omitted_count"] = omitted
    else:
        payload.pop("omitted_count", None)
        payload.pop("truncated", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def source_snapshot(*, legacy, responsibility, child_interfaces, skeleton_document=None):
    return {"fingerprint_version": SOURCE_VERSION, "layout_version": LAYOUT_VERSION,
            **{key: json_value(value) for key, value in legacy.items() if key != "planning_kg"},
            "responsibility": json_value(responsibility), "child_interfaces": json_value(child_interfaces),
            **({"skeleton_document": fingerprint(skeleton_document)} if skeleton_document is not None else {})}


def changed_components(before, after):
    return sorted(key for key in set(before or {}) | set(after) if (before or {}).get(key) != after.get(key))


class Stage5LogEvidence:
    """Read-only source evidence; never treats a partial response as an artifact."""

    def __init__(self, path):
        self.path = Path(path)
        self.records = {}
        self._child_evidence = {}
        if not self.path.is_file():
            return
        text = self.path.read_text(encoding="utf-8")
        pattern = r"========== stage5_codegen INPUT ==========(.*?)========== END stage5_codegen INPUT =========="
        for match in re.finditer(pattern, text, re.S):
            fields = {m.group(1): m.group(2).strip() for m in re.finditer(
                r"^\[([A-Z_]+)\]\n(.*?)(?=^\[[A-Z_]+\]\n|\Z)", match.group(1), re.M | re.S)}
            try:
                task = json.loads(fields["CURRENT_SUBTASK"])
                metadata = json.loads(fields["STAGE_CONTEXT"])
            except (ValueError, KeyError):
                continue
            self.records.setdefault((metadata.get("module"), task.get("id")), []).append(fields)

    def proves_legacy(self, entry, legacy, responsibility, child_interfaces):
        # Recompute the *old* hash with today's exact authoritative inputs.
        # Historical KG is usable only if its planning facts still match.
        contexts = [legacy.get("planning_kg", "")]
        contexts.extend(fields.get("PLANNING_KG_CONTEXT", "") for fields in
                        self.records.get((legacy["module"], entry.get("subtask_id")), []))
        for context in contexts:
            if context == "None":
                context = ""
            try:
                kg = json.loads(context) if context else {}
            except ValueError:
                continue
            historical_module = kg.get("module") or {}
            if responsibility.get("role") and historical_module.get("role") != responsibility["role"]:
                continue
            historical_children = stable_planning_context(kg).get("child_code_interfaces", [])
            if historical_children != child_interfaces:
                # Old prompts could truncate dependency ports. A historical
                # RTL tree is usable only when the old parent Stage6 hash binds
                # it to this exact source, and its full ports match today.
                if self._verified_stage6_children(legacy["module"]) != child_interfaces:
                    continue
            if fingerprint({**legacy, "planning_kg": context}) == entry.get("input_fingerprint"):
                return {"kind": "legacy_hash_verified", "log": str(self.path),
                        "legacy_input_fingerprint": entry["input_fingerprint"]}
        return None

    def proves_full_skeleton(self, module):
        from ..schemas import Stage4SpecBlocksArtifact
        root = self.path.parent
        output = root
        workspace = root
        try:
            specs = Stage4SpecBlocksArtifact.model_validate(read_artifact(artifact_path(output, "spec_blocks.json")))
            spec = next(s for s in specs.modules if s.module == module)
            repo = read_artifact(artifact_path(output, "repo_skeleton.json"))
            children = next(s for s in repo["modules"] if s["module"] == module).get("children", [])
            stage3 = read_artifact(artifact_path(output, "module_skeletons.json"))
            doc = next(s for s in stage3["module_records"] if s["module"] == module)["export_file"]
            key = fingerprint({"layout_version": LAYOUT_VERSION, "policy": "local_repair_v1", "module": module,
                "fragments": (artifact_dir(workspace, "fragments") / f"{module}_fragments.v").read_text(),
                "skeleton": (output / doc).read_text(), "spec": spec,
                "children": {child: (artifact_dir(workspace, "merged") / f"{child}.v").read_text() for child in children}})
            stamp = read_artifact(ArtifactLayout(workspace).merge_inputs(module))
            return key == stamp["input_fingerprint"] or self._verified_stage6_children(module) is not None
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            return False

    def _verified_stage6_children(self, module):
        if module in self._child_evidence:
            return self._child_evidence[module]
        self._child_evidence[module] = None
        from ..schemas import Stage4SpecBlocksArtifact
        root = self.path.parent
        workspace = root
        output = root
        try:
            specs = Stage4SpecBlocksArtifact.model_validate(read_artifact(artifact_path(output, "spec_blocks.json")))
            spec = next(s for s in specs.modules if s.module == module)
            repo = read_artifact(artifact_path(output, "repo_skeleton.json"))
            children = next(s for s in repo["modules"] if s["module"] == module).get("children", [])
            stage3 = read_artifact(artifact_path(output, "module_skeletons.json"))
            doc = next(s for s in stage3["module_records"] if s["module"] == module)["export_file"]
            skeleton = (output / doc).read_text()
            fragments = (artifact_dir(workspace, "fragments") / f"{module}_fragments.v").read_text()
            stamp = read_artifact(ArtifactLayout(workspace).merge_inputs(module))
            allowed_keys = {stamp["input_fingerprint"]}
            for archived in (ArtifactLayout(output).cache("stage6_history")).glob(f"{module}_*.json"):
                try:
                    allowed_keys.add(read_artifact(archived)["input_fingerprint"])
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            roots = list((artifact_dir(workspace, "debug_system")).glob("*/state/codex_private"))
            roots.extend((artifact_dir(workspace, "debug_system")).glob("*/state/history/*/codex_private"))
            for private in roots:
                try:
                    state = read_artifact(private / "session_state.json")
                    baseline = private / "accepted_baseline" / "merged"
                    texts = {child: (baseline / f"{child}.v").read_text() for child in children}
                    import hashlib
                    if any(hashlib.sha256((baseline / f"{child}.v").read_bytes()).hexdigest() != state["accepted_manifest"].get(f"{child}.v") for child in children):
                        continue
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                key = fingerprint({"layout_version": LAYOUT_VERSION, "policy": "local_repair_v1", "module": module, "fragments": fragments,
                                   "skeleton": skeleton, "spec": spec, "children": texts})
                if key not in allowed_keys:
                    continue
                interfaces = [{"module": child, "ports": sorted([
                    {"name": p.name, "direction": p.direction, "width": p.width} for p in ansi_module_ports(texts[child])],
                    key=lambda p: p["name"])} for child in sorted(children)]
                self._child_evidence[module] = interfaces
                return interfaces
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            return None
        return None
